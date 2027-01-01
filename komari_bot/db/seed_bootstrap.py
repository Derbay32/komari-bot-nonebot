"""Optional prompt bootstrap for the container prestart path.

This module is the offline deployment entry point for versioned initial prompt
assets:

    python -m komari_bot.db.seed_bootstrap [--decision-seed-file PATH] [--agent-seed-file PATH]

Two independent optional assets are supported:

1. Jev decision prompt (PostgreSQL): ``komari_bot/db/initial_data/decision_prompt.yaml``
   — inserts the missing ``komari_prompt_komari_decision`` singleton or fills
   empty fields without overwriting non-empty administrator text.
2. DSH chat and group-summary prompts (DSH profile):
   ``komari_bot/db/initial_data/agent_prompts.yaml`` — starts a short-lived
   ``AgentHost`` and uses the official DSH management control surface
   (``prompt.get`` / ``prompt.put``) to fill empty ``chat`` / ``summary``
   prompts without overwriting non-empty administrator text or touching model
   bindings and credentials.

Both assets enforce a strict closed YAML shape, reject duplicate keys and
validate every text field as non-empty valid UTF-8.  Each path is
strictly isolated: missing, malformed or failed optional initialization emits
one fixed safe diagnostic and exits successfully without blocking the other
path or independent services.  Cancellation and process signals continue to
propagate.  Alembic failure remains fatal in ``prestart.sh``.

The runtime never reads any seed file as a prompt fallback.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from collections.abc import Hashable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml
from yaml.constructor import ConstructorError

from komari_bot.config.typed_config import ensure_typed_prompt_model
from komari_bot.llm.content_budget import validate_utf8_text

from .orm_bootstrap import bootstrap_nonebot

if TYPE_CHECKING:
    from collections.abc import Sequence

#: Optional Jev decision prompt asset (PostgreSQL).
DEFAULT_DECISION_SEED_FILE = (
    Path(__file__).resolve().parent / "initial_data" / "decision_prompt.yaml"
)

#: Optional DSH chat/summary prompt asset (ADR-0023).
DEFAULT_AGENT_SEED_FILE = (
    Path(__file__).resolve().parent / "initial_data" / "agent_prompts.yaml"
)

#: Storage-only fields inherited from ``TypedPromptModel``.
_PROMPT_STORAGE_FIELDS: frozenset[str] = frozenset({"id", "revision", "updated_at"})

_DECISION_PROMPT_RESOURCE_ID = "komari_decision"
_DECISION_PROMPT_SECTION_KEY = "decision_prompt"
_DECISION_SEED_ROOT_KEYS: frozenset[str] = frozenset(
    {"version", _DECISION_PROMPT_SECTION_KEY}
)

_AGENT_PROMPT_SECTION_KEY = "agent_prompts"
_AGENT_SEED_ROOT_KEYS: frozenset[str] = frozenset(
    {"version", _AGENT_PROMPT_SECTION_KEY}
)
_AGENT_PROMPT_KINDS: tuple[str, ...] = ("chat", "summary")

#: Fixed safe diagnostics. They never contain prompt text, paths, exception
#: messages or tracebacks, and never claim that a write was rolled back.
_DECISION_SEED_UNAVAILABLE_MESSAGE = "判定 Prompt 初始化未能确认完成。"
_AGENT_SEED_UNAVAILABLE_MESSAGE = "DSH 预设 Prompt 初始化未能确认完成。"

_MAPPING_INTERNAL_TAGS: frozenset[str] = frozenset(
    {
        "tag:yaml.org,2002:merge",
        "tag:yaml.org,2002:value",
    }
)


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """Local SafeLoader that rejects duplicate mapping keys."""

    def construct_mapping(
        self,
        node: yaml.MappingNode,
        deep: bool = False,  # noqa: FBT001, FBT002
    ) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _value_node in node.value:
            if key_node.tag in _MAPPING_INTERNAL_TAGS:
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, Hashable):
                continue
            if key in seen:
                raise ConstructorError(  # noqa: TRY003
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


class SeedValidationError(RuntimeError):
    """The optional Jev prompt asset failed validation."""


def _load_yaml_document(path: Path) -> dict[str, Any]:
    """Read a strict YAML mapping and reject duplicate keys."""
    try:
        raw = yaml.load(
            path.read_text(encoding="utf-8"),
            Loader=_UniqueKeySafeLoader,
        ) or {}
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"读取初始数据文件失败: {path}（{exc}）"
        raise SeedValidationError(msg) from exc
    except yaml.YAMLError as exc:
        msg = f"初始数据 YAML 解析失败: {path}（{exc}）"
        raise SeedValidationError(msg) from exc

    if not isinstance(raw, dict):
        msg = f"初始数据根节点必须是对象: {path}"
        raise SeedValidationError(msg)
    return raw


def _prompt_model(resource_id: str) -> Any:
    model_cls = ensure_typed_prompt_model(resource_id)
    if model_cls is None:
        msg = f"无法加载 Prompt 强类型 Schema（{resource_id}.prompt_schema）"
        raise SeedValidationError(msg)
    return model_cls


def _prompt_schema_fields(resource_id: str) -> set[str]:
    return set(_prompt_model(resource_id).model_fields) - _PROMPT_STORAGE_FIELDS


def _prompt_table_name(resource_id: str) -> str:
    return str(_prompt_model(resource_id).__tablename__)


def _validate_mapping_fields(
    mapping: object,
    *,
    expected_fields: set[str],
    label: str,
    path: Path,
) -> dict[str, str]:
    """Validate one closed non-empty UTF-8 string-valued prompt mapping."""
    if not isinstance(mapping, dict):
        msg = f"{label}初始数据必须是对象: {path}"
        raise SeedValidationError(msg)

    provided = {key for key in mapping if isinstance(key, str)}
    missing = sorted(expected_fields - provided)
    if missing:
        msg = f"{label}初始数据缺少字段: {', '.join(missing)}（{path}）"
        raise SeedValidationError(msg)
    extra = sorted(str(key) for key in set(mapping) - expected_fields)
    if extra:
        msg = f"{label}初始数据包含未知字段: {', '.join(extra)}（{path}）"
        raise SeedValidationError(msg)

    normalized: dict[str, str] = {}
    for field in sorted(expected_fields):
        value = mapping[field]
        if not isinstance(value, str) or not value.strip():
            msg = f"{label}字段 {field} 的初始值必须是非空字符串（{path}）"
            raise SeedValidationError(msg)
        try:
            validate_utf8_text(
                value,
                label=f"{label}初始数据字段 {field}",
            )
        except ValueError as exc:
            msg = f"{exc}（{path}）"
            raise SeedValidationError(msg) from exc
        normalized[field] = value
    return normalized


def _validate_prompt_values(
    mapping: object,
    resource_id: str,
    path: Path,
) -> dict[str, str]:
    """Validate one closed prompt block against its typed schema."""
    return _validate_mapping_fields(
        mapping,
        expected_fields=_prompt_schema_fields(resource_id),
        label=f"{resource_id} Prompt ",
        path=path,
    )


def _extract_seed_section(
    path: Path,
    *,
    section_key: str,
    root_keys: frozenset[str],
    label: str,
) -> tuple[Path, dict[str, Any]]:
    resolved = path if path.is_absolute() else path.resolve()
    raw = _load_yaml_document(resolved)

    version = raw.get("version")
    if not isinstance(version, str) or not version.strip():
        msg = f"{label}初始数据的 version 必须是非空字符串: {resolved}"
        raise SeedValidationError(msg)

    section = raw.get(section_key)
    if section is None:
        msg = f"{label}初始数据缺少 {section_key} 块: {resolved}"
        raise SeedValidationError(msg)
    if not isinstance(section, dict):
        msg = f"{label}初始数据的 {section_key} 必须是对象: {resolved}"
        raise SeedValidationError(msg)

    unexpected_root = sorted(str(key) for key in set(raw) - root_keys)
    if unexpected_root:
        msg = (
            f"{label}初始数据包含未知顶层键: "
            f"{', '.join(unexpected_root)}（{resolved}）"
        )
        raise SeedValidationError(msg)

    return resolved, section


def load_decision_prompt_seed(path: Path) -> dict[str, str]:
    """Read and validate the optional Jev prompt asset.

    The asset shape is exactly ``{version: non-empty string,
    decision_prompt: {typed fields}}``.  The parser error text may contain
    asset fragments; the CLI boundary reduces all failures to one fixed
    diagnostic.
    """
    resolved, section = _extract_seed_section(
        path,
        section_key=_DECISION_PROMPT_SECTION_KEY,
        root_keys=_DECISION_SEED_ROOT_KEYS,
        label="判定 Prompt ",
    )
    return _validate_prompt_values(section, _DECISION_PROMPT_RESOURCE_ID, resolved)


def load_agent_prompt_seed(path: Path) -> dict[str, str]:
    """Read and validate the optional DSH chat/summary prompt asset.

    The asset shape is exactly ``{version: non-empty string,
    agent_prompts: {chat: non-empty string, summary: non-empty string}}``.
    The parser error text may contain asset fragments; the CLI boundary
    reduces all failures to one fixed diagnostic.
    """
    resolved, section = _extract_seed_section(
        path,
        section_key=_AGENT_PROMPT_SECTION_KEY,
        root_keys=_AGENT_SEED_ROOT_KEYS,
        label="DSH 预设 Prompt ",
    )
    return _validate_mapping_fields(
        section,
        expected_fields=set(_AGENT_PROMPT_KINDS),
        label="DSH 预设 Prompt ",
        path=resolved,
    )


async def _seed_prompt_row(
    conn: Any,
    resource_id: str,
    prompt_values: dict[str, str],
) -> tuple[int, int]:
    """Insert a missing singleton or fill only its empty fields."""
    table = _prompt_table_name(resource_id)
    fields = sorted(prompt_values)
    row = await conn.fetchrow(f"SELECT * FROM {table} WHERE id = 1")
    if row is None:
        columns = ", ".join(fields)
        placeholders = ", ".join(f"${index}" for index in range(2, 2 + len(fields)))
        await conn.execute(
            f"INSERT INTO {table}"
            " (id, revision, updated_at, "
            + columns
            + ") VALUES (1, 1, $1, "
            + placeholders
            + ")",
            datetime.now(UTC),
            *(prompt_values[field] for field in fields),
        )
        return 1, 0

    updates = {
        field: prompt_values[field]
        for field in fields
        if row[field] is None or not str(row[field]).strip()
    }
    if not updates:
        return 0, 0
    ordered = sorted(updates)
    set_clause = ", ".join(
        f'"{field}" = ${index}' for index, field in enumerate(ordered, start=2)
    )
    await conn.execute(
        f"UPDATE {table} SET "
        + set_clause
        + ", revision = revision + 1, updated_at = $1 WHERE id = 1",
        datetime.now(UTC),
        *(updates[field] for field in ordered),
    )
    return 0, len(updates)


async def _verify_prompt_cold_start(conn: Any, resource_id: str) -> None:
    """Verify the optional Jev singleton has no empty text field."""
    fields = _prompt_schema_fields(resource_id)
    table = _prompt_table_name(resource_id)
    row = await conn.fetchrow(f"SELECT * FROM {table} WHERE id = 1")
    if row is None:
        msg = f"{resource_id} Prompt 初始数据未写入数据库（{table} 缺行）"
        raise RuntimeError(msg)
    empty = [
        field
        for field in sorted(fields)
        if row[field] is None or not str(row[field]).strip()
    ]
    if empty:
        msg = f"{resource_id} Prompt 初始数据字段为空: {', '.join(empty)}"
        raise RuntimeError(msg)


async def _seed_optional_decision_prompt(
    pool: Any,
    prompt_values: dict[str, str],
) -> tuple[int, int] | None:
    """Seed Jev in its own lease/transaction, isolating every optional failure."""
    counts: tuple[int, int] | None = None
    try:
        async with pool.acquire() as conn, conn.transaction():
            counts = await _seed_prompt_row(
                conn,
                _DECISION_PROMPT_RESOURCE_ID,
                prompt_values,
            )
            await _verify_prompt_cold_start(conn, _DECISION_PROMPT_RESOURCE_ID)
    except Exception:
        # Do not catch BaseException: cancellation and signals must propagate.
        print(_DECISION_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return None
    return counts


async def seed_decision_prompt_database(
    prompt_values: dict[str, str],
    *,
    pool: Any | None = None,
) -> tuple[int, int] | None:
    """在独立事务中播种可选判定 Prompt；失败只记一条固定诊断。

    Args:
        prompt_values: 已校验的十一个正文值。
        pool: 可注入的连接池（测试专用接缝）；缺省使用共享 ORM 连接池，
            并在 ``finally`` 中释放共享引擎，确保 CLI 事件循环退出前
            连接池已被确定性销毁。

    Returns:
        命中行数与补齐字段数；可选阶段失败（已输出固定诊断）返回 ``None``。
    """
    if pool is not None:
        return await _seed_optional_decision_prompt(pool, prompt_values)

    from komari_bot.db.orm_connection import (
        dispose_shared_orm_engine,
        get_shared_orm_connection_pool,
    )

    try:
        return await _seed_optional_decision_prompt(
            get_shared_orm_connection_pool(),
            prompt_values,
        )
    finally:
        # 释放失败不得把已隔离的可选失败升级成第二条诊断或退出码变化。
        with contextlib.suppress(Exception):
            await dispose_shared_orm_engine()


async def _seed_agent_prompts_with_client(
    client: Any,
    prompt_values: dict[str, str],
) -> tuple[int, int]:
    """Read and backfill empty DSH chat/summary prompts via control client."""
    seeded = 0
    preserved = 0
    for kind in _AGENT_PROMPT_KINDS:
        current = await client.get_prompt(kind)
        if current.value.strip():
            preserved += 1
            continue
        saved = await client.put_prompt(kind, prompt_values[kind], current.etag)
        if saved.value != prompt_values[kind] or not saved.value.strip():
            msg = f"DSH 预设 Prompt ({kind}) 写入后读回校验失败"
            raise RuntimeError(msg)
        seeded += 1
    return seeded, preserved


async def _seed_agent_prompts(
    prompt_values: dict[str, str],
    *,
    data_dir: Path | None = None,
) -> tuple[int, int] | None:
    """Seed missing DSH chat/summary prompts via a short-lived AgentHost."""
    from komari_bot.agent import AgentHost
    from komari_bot.agent.management import DshManagementClient

    host = AgentHost(data_dir=data_dir)
    client = DshManagementClient(lambda: host)
    started = False
    try:
        await host.start()
        started = True
        counts = await _seed_agent_prompts_with_client(client, prompt_values)
        await host.close()
        started = False
    except Exception:
        # Do not catch BaseException: cancellation and signals must propagate.
        if started:
            with contextlib.suppress(Exception):
                await host.close()
        print(_AGENT_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return None
    except BaseException:
        if started:
            with contextlib.suppress(Exception):
                await host.close()
        raise
    return counts


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m komari_bot.db.seed_bootstrap",
        description=(
            "可选的 Prompt 初始数据离线播种（PostgreSQL 判定 + DSH 预设）："
            "只补插缺失项或补齐空字段，不覆盖已有管理员文案。"
        ),
    )
    parser.add_argument(
        "--decision-seed-file",
        type=Path,
        default=DEFAULT_DECISION_SEED_FILE,
        help=(
            "判定 Prompt 初始数据文件路径（可选资源；"
            f"默认: {DEFAULT_DECISION_SEED_FILE}）"
        ),
    )
    parser.add_argument(
        "--agent-seed-file",
        type=Path,
        default=DEFAULT_AGENT_SEED_FILE,
        help=(
            "DSH 预设 Prompt 初始数据文件路径（可选资源；"
            f"默认: {DEFAULT_AGENT_SEED_FILE}）"
        ),
    )
    parser.add_argument(
        "--agent-data-dir",
        type=Path,
        default=None,
        help="DSH 持久化数据根目录（默认使用项目 DATA_DIR）",
    )
    return parser.parse_args(argv)


def _run_decision_seed(seed_file: Path) -> None:
    try:
        prompt_values = load_decision_prompt_seed(seed_file)
    except SeedValidationError:
        print(_DECISION_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return

    try:
        bootstrap_nonebot()
    except Exception:
        print(_DECISION_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return

    try:
        counts = asyncio.run(seed_decision_prompt_database(prompt_values))
    except Exception:
        print(_DECISION_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return

    if counts is None:
        return

    print(  # noqa: T201
        "[seed_bootstrap] 可选判定 Prompt 初始化完成: "
        f"新建 {counts[0]} 行，补齐 {counts[1]} 个字段"
    )


def _run_agent_seed(seed_file: Path, *, data_dir: Path | None) -> None:
    try:
        prompt_values = load_agent_prompt_seed(seed_file)
    except SeedValidationError:
        print(_AGENT_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return

    try:
        counts = asyncio.run(_seed_agent_prompts(prompt_values, data_dir=data_dir))
    except Exception:
        print(_AGENT_SEED_UNAVAILABLE_MESSAGE, file=sys.stderr)  # noqa: T201
        return

    if counts is None:
        return

    print(  # noqa: T201
        "[seed_bootstrap] 可选 DSH 预设 Prompt 初始化完成: "
        f"补齐 {counts[0]} 项，保留 {counts[1]} 项"
    )


def main(argv: Sequence[str] | None = None) -> None:
    """Validate and optionally seed Jev and DSH prompts independently."""
    args = _parse_args(argv)
    _run_decision_seed(args.decision_seed_file)
    _run_agent_seed(args.agent_seed_file, data_dir=args.agent_data_dir)


if __name__ == "__main__":
    main()
