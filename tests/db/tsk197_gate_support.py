"""隔离 PostgreSQL 数据库引导与迁移验收共享测试支持（test-support，不收集为用例）。

提供解析门控 DSN、重建/删除一次性隔离库（``recreate_scratch_database`` 接受
唯一后缀，支持参数化/并行/重复运行安全）、运行 ``orm_bootstrap`` 与
``seed_bootstrap``、seed 资产定位与 Prompt 行读取、门控 skip 标记与 head
版本常量等稳定测试基础设施。

隔离纪律：用例在门控库派生的一次性隔离库（库名 = 门控库 + suffix）内执行，
由调用方 finally DROP；共享门控库始终保持 head。无
``KOMARI_TEST_POSTGRES_URL`` 或与 ``SQLALCHEMY_DATABASE_URL`` 不同库时按既有
约定 skip，不硬编码凭据。
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

import asyncpg
import pytest
import yaml
from asyncpg.exceptions import InsufficientPrivilegeError

PROJECT_ROOT = Path(__file__).resolve().parents[2]

POSTGRES_URL = os.getenv("KOMARI_TEST_POSTGRES_URL", "")
SQLALCHEMY_URL = os.getenv("SQLALCHEMY_DATABASE_URL", "")

#: 无门控数据库时跳过集成测试（两个 gate 共用同一守卫）。
SKIP_NO_POSTGRES = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="未设置 KOMARI_TEST_POSTGRES_URL，跳过集成测试",
)

HEAD_REVISION = "0001"


def same_database(left: str, right: str) -> bool:
    """两个连接串是否指向同一个数据库（主机/端口/库名一致）。"""
    left_parsed = urlparse(left)
    right_parsed = urlparse(right)
    return (
        left_parsed.hostname == right_parsed.hostname
        and (left_parsed.port or 5432) == (right_parsed.port or 5432)
        and left_parsed.path == right_parsed.path
    )


def parse_dsn(url: str) -> dict[str, Any]:
    """把 asyncpg/SQLAlchemy 连接串解析为 asyncpg 连接参数。"""
    parsed = urlparse(url.replace("postgresql+asyncpg://", "postgresql://"))
    return {
        "host": parsed.hostname,
        "port": parsed.port or 5432,
        "database": parsed.path.lstrip("/"),
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
    }


def run_bootstrap(url: str, *args: str) -> subprocess.CompletedProcess[str]:
    """在仓库根目录执行 orm_bootstrap 迁移命令（隔离库 URL 覆盖环境变量）。"""
    env = os.environ.copy()
    env["SQLALCHEMY_DATABASE_URL"] = url
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "komari_bot.db.orm_bootstrap", *args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def run_seed(url: str) -> subprocess.CompletedProcess[str]:
    """以公开 CLI 形式执行播种命令（与 prestart / 本地 / CI 同一命令）。"""
    env = os.environ.copy()
    env["SQLALCHEMY_DATABASE_URL"] = url
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return subprocess.run(
        [sys.executable, "-m", "komari_bot.db.seed_bootstrap"],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def scratch_url(database: str) -> str:
    """把门控 DSN 的库名替换为隔离库名，其余连接参数保持不变。"""
    return urlparse(POSTGRES_URL)._replace(path=f"/{database}").geturl()


async def _drop_database_if_exists(
    connection: asyncpg.Connection,
    name: str,
) -> None:
    """DROP DATABASE IF EXISTS（FORCE），带 stale 后端回收退避。

    FORCE 需要终止目标库所有活动后端；门控角色（CREATEDB、非 superuser）
    只能终止自己/同角色后端，遇到其他角色残留后端（如子进程退出后尚未被
    服务端回收的连接）会偶发 InsufficientPrivilegeError。这里对该特定错误
    短退避重试（1s/2s），等服务端处理完残留后端的 socket 关闭后再删；重试
    仍失败则原样上抛，绝不静默吞掉清理失败。无残留后端时 FORCE 首次即成功。
    """
    statement = f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
    for attempt in range(3):
        try:
            await connection.execute(statement)
        except InsufficientPrivilegeError:
            if attempt == 2:
                raise
            await asyncio.sleep(1.0 * (attempt + 1))
        else:
            return


async def recreate_scratch_database(suffix: str) -> dict[str, Any]:
    """重建后缀唯一的一次性隔离库并返回其 asyncpg 连接参数。

    隔离库名 = 门控库名 + ``suffix``；先 DROP（FORCE 断开残留连接）再
    CREATE，重复执行与参数化并行运行安全。suffix 必须由调用方保证唯一
    （每个用例一个，绝不共用 5432/6379 默认服务）。
    """
    base = parse_dsn(POSTGRES_URL)
    scratch = {**base, "database": f"{base['database']}{suffix}"}
    connection = await asyncpg.connect(**base)
    try:
        name = str(scratch["database"]).replace('"', '""')
        await _drop_database_if_exists(connection, name)
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()
    return scratch


async def drop_scratch_database(database: str) -> None:
    """删除一次性隔离库（finally 清理，重复删除安全）。"""
    base = parse_dsn(POSTGRES_URL)
    connection = await asyncpg.connect(**base)
    try:
        name = database.replace('"', '""')
        await _drop_database_if_exists(connection, name)
    finally:
        await connection.close()


def asset_values(resource_id: str) -> dict[str, str]:
    """从默认 seed 资产读取指定 Prompt 资源的初始值（通用定位，不锁定布局）。"""
    from komari_bot.db.seed_bootstrap import DEFAULT_DECISION_SEED_FILE
    from tests.config.prompt_field_contract import find_prompt_mapping

    seed_file = DEFAULT_DECISION_SEED_FILE
    raw = yaml.safe_load(seed_file.read_text(encoding="utf-8")) or {}
    mapping = find_prompt_mapping(raw, resource_id)
    assert mapping is not None, f"默认 seed 资产缺少 {resource_id} Prompt 初始数据块"
    return {str(field): str(value) for field, value in mapping.items()}


async def fetch_prompt_row(
    connection: asyncpg.Connection,
    resource_id: str,
) -> dict[str, Any] | None:
    """读取指定 Prompt 资源 id=1 单行；无行返回 ``None``。"""
    from tests.config.prompt_field_contract import prompt_table_name

    table = prompt_table_name(resource_id)
    row = await connection.fetchrow(f"SELECT * FROM {table} WHERE id = 1")
    return None if row is None else dict(row)
