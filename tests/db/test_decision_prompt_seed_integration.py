"""可选 Jev 初始数据的真实数据库验收。

覆盖新建、只补空字段、保留管理员文案、幂等、缺失/畸形资产、事务失败
与提交后租约归还失败。失败只输出固定安全诊断，不把未确认初始化报告为成功。
"""

from __future__ import annotations

import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import asyncpg
import pytest
import yaml

from komari_bot.config.typed_config import ensure_typed_prompt_model
from komari_bot.db.seed_bootstrap import (
    DEFAULT_DECISION_SEED_FILE,
    seed_decision_prompt_database,
)
from tests.db.tsk197_gate_support import (
    POSTGRES_URL,
    SKIP_NO_POSTGRES,
    SQLALCHEMY_URL,
    drop_scratch_database,
    recreate_scratch_database,
    run_bootstrap,
    scratch_url,
)
from tests.pg_support import same_database

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CLI_MODULE = "komari_bot.db.seed_bootstrap"

DECISION_RESOURCE_ID = "komari_decision"

#: 可选资源不可用/未能确认完成时的唯一固定安全诊断（与单元测试同一冻结
#: 文案；提交后发生的归还失败不等同于写入被撤销，因此文案不作回滚断言）。
OPTIONAL_UNAVAILABLE_MESSAGE = "判定 Prompt 初始化未能确认完成。"

#: 放进可选资产正文里的哨兵：诊断与回溯绝不能回显它。
SENTINEL = "TSK182-DECISION-BODY-SENTINEL-91a4"

#: 合成“连接归还失败”异常里的哨兵：失败路径不得将它回显给用户。
RELEASE_SENTINEL = "TSK182-RELEASE-SENTINEL-4c1d"

#: 当前迁移 head（``0001`` 基线 + ``0002`` 履约退役）。
TSK182_HEAD_REVISION = "0002"

#: 预置判定行的历史时间戳（验证未被改写）。
LEGACY_UPDATED_AT = datetime(2024, 1, 1, tzinfo=UTC)

#: Prompt 强类型表继承自 ``TypedPromptModel`` 的存储专用字段（非正文）。
PROMPT_STORAGE_FIELDS = frozenset({"id", "revision", "updated_at"})

pytestmark = [
    SKIP_NO_POSTGRES,
    pytest.mark.skipif(
        not same_database(POSTGRES_URL, SQLALCHEMY_URL),
        reason="KOMARI_TEST_POSTGRES_URL 与 SQLALCHEMY_DATABASE_URL 不一致",
    ),
]


def _decision_schema_fields() -> set[str]:
    """``komari_decision`` Prompt 正文列（真实 Schema，非复制 oracle）。"""
    model = ensure_typed_prompt_model(DECISION_RESOURCE_ID)
    assert model is not None, "无法加载 komari_decision Prompt 强类型 Schema"
    return set(model.model_fields) - PROMPT_STORAGE_FIELDS


def _decision_table_name() -> str:
    """判定 Prompt 强类型表名（来自 Schema，不硬编码）。"""
    model = ensure_typed_prompt_model(DECISION_RESOURCE_ID)
    assert model is not None, "无法加载 komari_decision Prompt 强类型 Schema"
    return str(model.__tablename__)


DECISION_TABLE = _decision_table_name()


def _decision_asset_values() -> dict[str, str]:
    """打包可选资产中的判定正文（契约固定形状的显式 ``decision_prompt`` 键）。"""
    raw = yaml.safe_load(DEFAULT_DECISION_SEED_FILE.read_text(encoding="utf-8")) or {}
    section = raw.get("decision_prompt")
    assert isinstance(section, dict), "判定初始数据必须包含 decision_prompt 对象块"
    return {str(field): str(value) for field, value in section.items()}


def _run_seed_cli(
    url: str,
    *args: str,
) -> subprocess.CompletedProcess[str]:
    """以公开 CLI 形式执行播种命令（与 prestart / 本地 / CI 同一命令）。"""
    env = os.environ.copy()
    env["SQLALCHEMY_DATABASE_URL"] = url
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    cli_args = list(args)
    if "--agent-seed-file" not in cli_args:
        cli_args.extend(["--agent-seed-file", str(PROJECT_ROOT / ".nonexistent-agent-seed.yaml")])
    return subprocess.run(
        [sys.executable, "-m", CLI_MODULE, *cli_args],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


def _combined(result: subprocess.CompletedProcess[str]) -> str:
    return f"{result.stdout}\n{result.stderr}"


async def _prepare_head_scratch(
    suffix: str,
) -> tuple[dict[str, Any], str]:
    """重建唯一后缀的隔离库并 upgrade head；返回 (asyncpg 连接参数, URL)。"""
    scratch = await recreate_scratch_database(suffix)
    url = scratch_url(str(scratch["database"]))
    result = run_bootstrap(url, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    return scratch, url


async def _fetch_decision_row(
    connection: asyncpg.Connection,
) -> dict[str, Any] | None:
    row = await connection.fetchrow(f"SELECT * FROM {DECISION_TABLE} WHERE id = 1")
    return None if row is None else dict(row)


async def _insert_decision_row(
    connection: asyncpg.Connection,
    values: dict[str, str],
    *,
    revision: int,
) -> None:
    """按强类型 Schema 当前字段集插入判定单行（列集合运行时推导）。"""
    fields = sorted(values)
    columns_sql = ", ".join(["id", "revision", "updated_at", *fields])
    placeholders = ", ".join(f"${index}" for index in range(1, 4 + len(fields)))
    await connection.execute(
        f"INSERT INTO {DECISION_TABLE} ({columns_sql}) VALUES ({placeholders})",
        1,
        revision,
        LEGACY_UPDATED_AT,
        *[values[field] for field in fields],
    )


def _write_decision_seed_file(
    path: Path,
    values: dict[str, str],
) -> Path:
    """把测试自有的判定正文写成契约固定形状的可选资产文件。"""
    document = {"version": "1", "decision_prompt": values}
    path.write_text(
        yaml.safe_dump(document, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return path


def _sentinel_values() -> dict[str, str]:
    """测试自有的完整判定正文 marker（含哨兵，不复制生产正文）。"""
    return {
        field: f"marker-{field}-{SENTINEL}"
        for field in sorted(_decision_schema_fields())
    }


async def test_fresh_database_seeds_required_and_decision_prompt() -> None:
    """head 新库：真实播种写入可选判定单行，值等于打包资产。"""
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_fresh")
    try:
        result = _run_seed_cli(url)
        output = _combined(result)
        assert result.returncode == 0, output
        assert OPTIONAL_UNAVAILABLE_MESSAGE not in output, (
            "打包的可选判定资产合法，不得产生跳过诊断"
        )

        connection = await asyncpg.connect(**scratch)
        try:
            version = await connection.fetchval(
                "SELECT version_num FROM alembic_version"
            )
            assert version == TSK182_HEAD_REVISION, (
                f"隔离库必须位于迁移 head {TSK182_HEAD_REVISION}，实际 {version}"
            )

            asset = _decision_asset_values()
            schema_fields = _decision_schema_fields()
            row = await _fetch_decision_row(connection)
            assert row is not None, "seed 后判定 Prompt 单行必须存在"
            assert set(row) - PROMPT_STORAGE_FIELDS == schema_fields
            for field in sorted(schema_fields):
                assert str(row[field] or "").strip(), (
                    f"判定 Prompt 字段 {field} 初始值不得为空"
                )
                assert row[field] == asset[field], (
                    f"判定 Prompt 字段 {field} 必须等于打包资产值"
                )
            assert row["revision"] == 1
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


async def test_repeat_initialization_keeps_decision_prompt_unchanged() -> None:
    """重复初始化：判定 Prompt 正文、revision 与时间戳都不变化。"""
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_repeat")
    try:
        result = _run_seed_cli(url)
        assert result.returncode == 0, _combined(result)

        connection = await asyncpg.connect(**scratch)
        try:
            before = await _fetch_decision_row(connection)
            assert before is not None

            result = _run_seed_cli(url)
            assert result.returncode == 0, _combined(result)

            after = await _fetch_decision_row(connection)
            assert after == before, (
                "重复播种不得改写判定 Prompt 正文、revision 或 updated_at"
            )
            assert after is not None
            assert after["revision"] == 1
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


async def test_initialization_preserves_custom_field_and_fills_blank_only() -> None:
    """部分已有：非空自定义字段保留，只补齐空/空白的判定字段（共享 helper）。"""
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_partial")
    try:
        fields = sorted(_decision_schema_fields())
        custom_field = fields[0]
        blank_field = fields[1]
        empty_fields = fields[2:]
        custom_text = f"custom-{custom_field}-{SENTINEL}"
        values = {
            field: (
                custom_text
                if field == custom_field
                else ("   " if field == blank_field else "")
            )
            for field in fields
        }

        connection = await asyncpg.connect(**scratch)
        try:
            await _insert_decision_row(connection, values, revision=7)

            result = _run_seed_cli(url)
            assert result.returncode == 0, _combined(result)

            row = await _fetch_decision_row(connection)
            assert row is not None
            assert row[custom_field] == custom_text, "种子绝不覆盖非空自定义判定字段"
            asset = _decision_asset_values()
            for field in [blank_field, *empty_fields]:
                assert row[field] == asset[field], (
                    f"种子应按共享 helper 补齐空的判定字段 {field}"
                )
            assert row["revision"] == 8, "补齐空字段应只递增一次 revision"
            assert row["updated_at"] > LEGACY_UPDATED_AT

            before = dict(row)
            result = _run_seed_cli(url)
            assert result.returncode == 0, _combined(result)
            after = await _fetch_decision_row(connection)
            assert after == before, "补齐后重复播种不得产生任何变化"
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


async def test_missing_or_invalid_decision_file_keeps_existing_custom_row(
    tmp_path: Path,
) -> None:
    """可选资产缺失/畸形：既有非空自定义判定行原样保留，旧提示词表保持不存在。"""
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_keepcustom")
    try:
        custom_values = {
            field: f"custom-{field}-{SENTINEL}"
            for field in sorted(_decision_schema_fields())
        }
        connection = await asyncpg.connect(**scratch)
        try:
            await _insert_decision_row(connection, custom_values, revision=5)
            before = await _fetch_decision_row(connection)
            assert before is not None

            missing_path = tmp_path / "absent-decision.yaml"
            result = _run_seed_cli(
                url,
                "--decision-seed-file",
                str(missing_path),
            )
            output = _combined(result)
            assert result.returncode == 0, output
            assert output.count(OPTIONAL_UNAVAILABLE_MESSAGE) == 1, output
            assert SENTINEL not in output, "诊断不得回显判定正文"
            assert await _fetch_decision_row(connection) == before, (
                "可选资产缺失不得改动既有自定义判定行"
            )

            malformed_path = tmp_path / "malformed-decision.yaml"
            malformed_path.write_text(
                f'version: "1"\ndecision_prompt: ["{SENTINEL}", unclosed\n',
                encoding="utf-8",
            )
            result = _run_seed_cli(
                url,
                "--decision-seed-file",
                str(malformed_path),
            )
            output = _combined(result)
            assert result.returncode == 0, output
            assert output.count(OPTIONAL_UNAVAILABLE_MESSAGE) == 1, output
            assert SENTINEL not in output, "诊断不得回显畸形可选资产内容"
            assert "Traceback" not in output, output
            assert await _fetch_decision_row(connection) == before, (
                "畸形可选资产不得改动既有自定义判定行"
            )
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


async def test_missing_decision_file_on_fresh_database_still_seeds_required(
    tmp_path: Path,
) -> None:
    """全新库 + 可选资产缺失：旧提示词表保持不存在，判定行不写入。"""
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_missing")
    try:
        missing_path = tmp_path / "absent-decision.yaml"
        result = _run_seed_cli(
            url,
            "--decision-seed-file",
            str(missing_path),
        )
        output = _combined(result)
        assert result.returncode == 0, output
        assert output.count(OPTIONAL_UNAVAILABLE_MESSAGE) == 1, output

        connection = await asyncpg.connect(**scratch)
        try:
            assert await _fetch_decision_row(connection) is None, (
                "可选资产缺失时不得写入判定 Prompt 行"
            )
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


async def test_optional_write_failure_rolls_back_only_optional_work(
    tmp_path: Path,
) -> None:
    """可选写入后的真实 SQL 层失败：可选事务回滚、命令不阻止独立服务。

    触发器在 INSERT 时把首个正文字段置空，让写入后的共享校验失败：这会
    撤掉同一独立事务里已经写入的可选行，且不得重建旧提示词表。
    """
    scratch, url = await _prepare_head_scratch("_tsk182_decision_seed_rollback")
    try:
        fields = sorted(_decision_schema_fields())
        blanked_field = fields[0]
        decision_path = _write_decision_seed_file(
            tmp_path / "decision-with-sentinel.yaml",
            _sentinel_values(),
        )

        connection = await asyncpg.connect(**scratch)
        try:
            await connection.execute(
                f"""
                CREATE FUNCTION tsk182_blank_decision_prompt()
                RETURNS trigger AS $$
                BEGIN
                    NEW.{blanked_field} := '';
                    RETURN NEW;
                END;
                $$ LANGUAGE plpgsql;
                """
            )
            await connection.execute(
                f"""
                CREATE TRIGGER tsk182_blank_decision_prompt_trigger
                BEFORE INSERT ON {DECISION_TABLE}
                FOR EACH ROW EXECUTE FUNCTION tsk182_blank_decision_prompt();
                """
            )

            result = _run_seed_cli(
                url,
                "--decision-seed-file",
                str(decision_path),
            )
            output = _combined(result)
            assert result.returncode == 0, output
            assert output.count(OPTIONAL_UNAVAILABLE_MESSAGE) == 1, output
            assert SENTINEL not in output, "可选失败诊断不得回显判定正文"
            assert "Traceback" not in output, output
            assert blanked_field not in output, "可选失败诊断不得回显字段级校验细节"

            assert await _fetch_decision_row(connection) is None, (
                "可选独立事务必须回滚：失败后不得留下部分写入的判定行"
            )
        finally:
            await connection.close()
    finally:
        await drop_scratch_database(str(scratch["database"]))


class _SyntheticReleaseError(RuntimeError):
    """模拟可选租约归还（release）阶段的外部故障。"""


class _ReleaseProbePool:
    """最小归还故障注入池：真实 ``acquire`` 上下文退出后才抛合成异常。"""

    def __init__(self, real: asyncpg.Pool) -> None:
        self._real = real
        self.acquire_calls = 0
        self.release_failures = 0

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[Any]:
        async with self._real.acquire() as connection:
            self.acquire_calls += 1
            yield connection
        # 底层真实 acquire 已退出（连接已归还真实池）之后才注入故障。
        self.release_failures += 1
        raise _SyntheticReleaseError(RELEASE_SENTINEL)

    async def close(self) -> None:
        await self._real.close()


async def test_optional_lease_release_failure_after_mandatory_commit_is_isolated(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """可选租约归还失败（提交后）：诊断固定、无异常外泄、写入不被撤销。

    真实隔离库 + 真实播种 seam：把一条真实 ``asyncpg`` 连接池包进最小探针
    池，只在该次租约的底层 ``acquire`` 上下文退出之后抛出带哨兵的合成归还
    异常（真实 SQL 与事务不变）。可选阶段属于可选错误边界，因此不得让独立
    服务的启动变成失败，也不得把原始异常回显给用户。
    """
    scratch, _url = await _prepare_head_scratch("_tsk182_decision_seed_release")
    values = _sentinel_values()
    real_pool = await asyncpg.create_pool(**scratch, min_size=1, max_size=2)
    probe_pool = _ReleaseProbePool(real_pool)
    try:
        counts = await seed_decision_prompt_database(values, pool=probe_pool)
        captured = capsys.readouterr()

        assert counts is None
        assert probe_pool.acquire_calls == 1
        assert probe_pool.release_failures == 1
        assert captured.out == ""
        assert captured.err.count(OPTIONAL_UNAVAILABLE_MESSAGE) == 1, captured.err
        assert RELEASE_SENTINEL not in captured.err, "归还失败的原始异常不得外泄"
        assert SENTINEL not in captured.err, "可选失败诊断不得回显判定正文"
        assert "Traceback" not in captured.err, captured.err

        # 提交后发生的归还失败不证明可选写入被撤销：行必须已经持久化。
        connection = await asyncpg.connect(**scratch)
        try:
            row = await _fetch_decision_row(connection)
        finally:
            await connection.close()
        assert row is not None, "提交后的归还失败不得回滚已写入的判定行"
        for field, text in values.items():
            assert row[field] == text
    finally:
        await probe_pool.close()
        await drop_scratch_database(str(scratch["database"]))
