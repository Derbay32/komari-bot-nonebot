"""TSK-226: source census for the retired reply-fulfillment surface.

ADR-0026 removed the durable reply-fulfillment workflow: the platform send is
now a synchronous two-state attempt and the three post-send actions are
best-effort.  Behavioural evidence for the new send path lives in the
komari_chat suites and the PostgreSQL migration acceptance tests; this file is
deliberately static and proves that no retired runtime entry point, module,
symbol, dedicated configuration field or downstream idempotency artefact is
still advertised by the shipped tree.

Scope discipline: ``migrations/`` permanently names every dropped object
(``0001`` creates them, ``0002`` drops them) and the ADRs legitimately discuss
the removed concept, so only ``komari_bot/`` and ``scripts/`` are scanned.
"""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
PACKAGE_ROOT = PROJECT_ROOT / "komari_bot"
PLUGINS_ROOT = PACKAGE_ROOT / "plugins"
SCRIPT_ROOT = PROJECT_ROOT / "scripts"
MIGRATIONS_ROOT = PROJECT_ROOT / "migrations"

CHAT_PLUGIN_ROOT = PLUGINS_ROOT / "komari_chat"
MANAGEMENT_PLUGIN_ROOT = PLUGINS_ROOT / "komari_management"

RETIRED_RUNTIME_PATHS = (
    CHAT_PLUGIN_ROOT / "reply_fulfillment_domain.py",
    CHAT_PLUGIN_ROOT / "reply_fulfillment_ops_errors.py",
    CHAT_PLUGIN_ROOT / "repositories",
    CHAT_PLUGIN_ROOT / "services" / "reply_commitment_workflow.py",
    CHAT_PLUGIN_ROOT / "services" / "reply_fulfillment_alert.py",
    CHAT_PLUGIN_ROOT / "services" / "reply_fulfillment_ops.py",
    CHAT_PLUGIN_ROOT / "services" / "reply_fulfillment_workflow.py",
    CHAT_PLUGIN_ROOT / "services" / "error_notify.py",
    MANAGEMENT_PLUGIN_ROOT / "reply_fulfillment_api.py",
)

#: Module stems of the deleted reply-fulfillment runtime modules.  Importing any
#: of them must never come back; the census reads production sources as text so
#: the check also catches lazy imports inside function bodies.
RETIRED_MODULE_STEMS = (
    "reply_fulfillment_domain",
    "reply_fulfillment_ops_errors",
    "reply_commitment_workflow",
    "reply_fulfillment_alert",
    "reply_fulfillment_ops",
    "reply_fulfillment_workflow",
    "reply_fulfillment_repository",
    "reply_fulfillment_api",
)

RETIRED_RUNTIME_SYMBOLS = (
    *RETIRED_MODULE_STEMS,
    # 已退役的回复履约表名与管理权限：迁移与 ADR 可以提及，但生产源码
    # （``komari_bot/``、``scripts/``）不得再引用。
    "komari_chat_reply_fulfillments",
    "komari_chat_reply_fulfillment_commitments",
    "reply_fulfillment:read",
    "reply_fulfillment:manage",
    "ReservationHandoff",
    "ReplyFulfillmentDraft",
    "COMMITMENT_TYPES",
    "build_reply_fulfillment_id",
    "build_reply_fulfillment_payload_hash",
    "derive_reply_fulfillment_status",
    "get_reply_fulfillment_ops_service",
    "register_reply_fulfillment_api",
    "CHAT_COMMIT_STEP",
    "chat_commit_step",
    "push_message_once",
    "delete_chat_commit_evidence",
    "chat_commit_message_once",
    "UserFavorabilityAdjustmentLedgerRow",
    "user_favorability_adjustment_ledger",
    "FavorabilityIdempotencyConflictError",
    "delete_favorability_operation",
    "cleanup_favorability_operations",
    "cleanup_adjustment_ledger",
)

#: The eight ``reply_fulfillment_*`` fields of ``KomariChatConfigSchema`` and the
#: CHECK constraint that pinned the freshness field.  ``0002`` drops all nine.
RETIRED_CHAT_CONFIG_FIELDS = frozenset(
    {
        "reply_fulfillment_worker_interval_seconds",
        "reply_fulfillment_batch_size",
        "reply_fulfillment_lease_seconds",
        "reply_fulfillment_max_attempts",
        "reply_fulfillment_retry_base_seconds",
        "reply_fulfillment_retry_max_seconds",
        "reply_fulfillment_tombstone_retention_days",
        "reply_fulfillment_freshness_seconds",
    }
)

RETIRED_CHECK_CONSTRAINTS = (
    "ck_komari_chat_config_reply_fulfillment_freshness",
)

RETIRED_TABLES = frozenset(
    {
        "komari_chat_reply_fulfillments",
        "komari_chat_reply_fulfillment_commitments",
        "user_favorability_adjustment_ledger",
    }
)


def _production_python_files() -> list[Path]:
    return sorted(
        path
        for root in (PACKAGE_ROOT, SCRIPT_ROOT)
        for path in root.rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _scan_for(needles: tuple[str, ...] | frozenset[str]) -> list[str]:
    offenders: list[str] = []
    for path in _production_python_files():
        text = path.read_text(encoding="utf-8")
        offenders.extend(
            f"{path.relative_to(PROJECT_ROOT)}: {needle}"
            for needle in sorted(needles)
            if needle in text
        )
    return offenders


#: 从 ``dev`` 切分支后在开发检出里可能残留的 gitignored 字节码。
_STALE_BYTECODE_DIR = "__pycache__"
_STALE_BYTECODE_SUFFIXES = frozenset({".pyc", ".pyo"})


def _is_stale_bytecode(relative: Path) -> bool:
    """判断相对路径是否只属于可重建的字节码产物。"""
    return (
        _STALE_BYTECODE_DIR in relative.parts
        or relative.suffix in _STALE_BYTECODE_SUFFIXES
    )


def _retired_path_violations(path: Path) -> list[str]:
    """返回已退役路径下仍然存在的真实源码条目（忽略残留字节码）。

    已删除的模块/包在开发检出里可能只剩 gitignored 的 ``__pycache__`` /
    ``*.pyc``（从 ``dev`` 切分支后未清理）；这些不是已发布的源码，不能
    让普查在干净克隆与开发检出之间得出不同结论。任何非字节码条目（包括
    重新出现的 ``.py`` 文件或目录）都是违规。
    """
    if not path.exists():
        return []
    if path.is_file():
        return [] if _is_stale_bytecode(Path(path.name)) else [str(path)]
    violations: list[str] = []
    for entry in sorted(path.rglob("*")):
        relative = entry.relative_to(path)
        if _is_stale_bytecode(relative):
            continue
        violations.append(str(entry))
    return violations


def test_retired_runtime_paths_are_deleted() -> None:
    present = [
        str(Path(offender).relative_to(PROJECT_ROOT))
        for path in RETIRED_RUNTIME_PATHS
        for offender in _retired_path_violations(path)
    ]
    assert present == [], f"retired reply-fulfillment paths still exist: {present}"


def test_retired_path_guard_ignores_stale_bytecode(tmp_path: Path) -> None:
    """仅剩 gitignored 字节码的已删目录不得被判为“仍然存在”。"""
    deleted_dir = tmp_path / "repositories"
    cache = deleted_dir / _STALE_BYTECODE_DIR
    cache.mkdir(parents=True)
    (cache / "reply_fulfillment_repository.cpython-313.pyc").write_bytes(b"stale")

    assert _retired_path_violations(deleted_dir) == []
    assert _retired_path_violations(tmp_path / "never_existed") == []


def test_retired_path_guard_still_fails_on_real_source(tmp_path: Path) -> None:
    """残留字节码之外的条目（尤其是 ``.py``）仍然必须让普查失败。"""
    resurrected_dir = tmp_path / "repositories"
    (resurrected_dir / _STALE_BYTECODE_DIR).mkdir(parents=True)
    resurrected = resurrected_dir / "reply_fulfillment_repository.py"
    resurrected.write_text("", encoding="utf-8")

    assert _retired_path_violations(resurrected_dir) == [str(resurrected)]

    resurrected_module = tmp_path / "reply_fulfillment_domain.py"
    resurrected_module.write_text("", encoding="utf-8")
    assert _retired_path_violations(resurrected_module) == [str(resurrected_module)]


def test_retired_symbols_cover_retired_tables_and_permissions() -> None:
    """退役表名与管理权限必须进入生产源码扫描面（不只靠迁移与 ADR）。"""
    for needle in (
        "komari_chat_reply_fulfillments",
        "komari_chat_reply_fulfillment_commitments",
        "reply_fulfillment:read",
        "reply_fulfillment:manage",
    ):
        assert needle in RETIRED_RUNTIME_SYMBOLS, needle


def test_no_production_reference_to_retired_fulfillment_symbols() -> None:
    offenders = _scan_for(RETIRED_RUNTIME_SYMBOLS)
    assert offenders == [], (
        "retired reply-fulfillment surface is still referenced:\n"
        + "\n".join(offenders)
    )


def test_chat_config_schema_no_longer_declares_fulfillment_fields() -> None:
    from komari_bot.plugins.komari_chat.config_schema import KomariChatConfigSchema

    chat_fields = set(KomariChatConfigSchema.model_fields)

    assert RETIRED_CHAT_CONFIG_FIELDS.isdisjoint(chat_fields)
    assert not any(field.startswith("reply_fulfillment") for field in chat_fields)

    # Surviving proactive throttling and task budgets must remain.
    assert {
        "proactive_enabled",
        "proactive_cooldown",
        "proactive_max_per_hour",
        "proactive_reservation_ttl_seconds",
        "agent_max_rounds",
        "agent_max_tool_calls_per_round",
        "agent_max_total_tool_calls",
    } <= chat_fields


def test_chat_config_table_keeps_only_the_surviving_check_constraints() -> None:
    from komari_bot.plugins.komari_chat.config_schema import KomariChatConfigSchema

    table = KomariChatConfigSchema.__table__
    constraint_names = {
        str(constraint.name)
        for constraint in table.constraints
        if constraint.name is not None
    }

    for retired in RETIRED_CHECK_CONSTRAINTS:
        assert retired not in constraint_names
    assert {
        "ck_komari_chat_config_agent_budget",
        "ck_komari_chat_config_image_budget_bytes",
        "ck_komari_chat_config_image_budget_timeout",
    } <= constraint_names


def test_retired_fulfillment_column_names_have_no_runtime_reader() -> None:
    offenders = _scan_for(RETIRED_CHAT_CONFIG_FIELDS | frozenset(RETIRED_CHECK_CONSTRAINTS))
    assert offenders == [], (
        "retired reply-fulfillment configuration is still read at runtime:\n"
        + "\n".join(offenders)
    )


def test_user_data_ledger_is_gone_from_runtime_sources() -> None:
    from komari_bot.plugins.user_data import orm_models

    assert not hasattr(orm_models, "UserFavorabilityAdjustmentLedgerRow")
    assert "UserFavorabilityRow" in orm_models.__all__
    assert "UserFavorabilityAdjustmentLedgerRow" not in orm_models.__all__

    from komari_bot.plugins.user_data import errors

    assert not hasattr(errors, "FavorabilityIdempotencyConflictError")

    from komari_bot.plugins.user_data import database

    for retired in (
        "delete_favorability_operation",
        "cleanup_adjustment_ledger",
    ):
        assert not hasattr(database.UserDataDB, retired), retired
    assert not hasattr(database, "UserFavorabilityAdjustmentLedgerRow")

    # The plugin entry's ``__all__`` must no longer advertise the retired seam.
    # The package is shimmed for tests, so the shipped source is the evidence.
    entry_source = (PLUGINS_ROOT / "user_data" / "__init__.py").read_text(
        encoding="utf-8"
    )
    for retired in (
        "FavorabilityIdempotencyConflictError",
        "delete_favorability_operation",
        "cleanup_favorability_operations",
    ):
        assert retired not in entry_source, retired


def test_context_store_no_longer_exposes_fulfillment_evidence() -> None:
    from komari_bot.context import redis_keys, redis_store

    for retired in ("CHAT_COMMIT_STEP", "chat_commit_step"):
        assert not hasattr(redis_keys.RedisKeys, retired), retired

    store = redis_store.RecentContextStore
    for retired in (
        "push_message_once",
        "delete_chat_commit_evidence",
        "_CHAT_COMMIT_MESSAGE_ONCE_SCRIPT",
    ):
        assert not hasattr(store, retired), retired
        assert not hasattr(redis_store, retired), retired

    # The single surviving buffer key must stay byte-for-byte stable.
    assert redis_keys.RedisKeys.buffer("g1") == "komari_memory:buffer:g1"


def test_v2_migrations_retire_the_fulfillment_schema() -> None:
    """``0001`` creates the retired objects; ``0002`` drops all of them."""
    versions = sorted(
        path.name for path in (MIGRATIONS_ROOT / "versions").glob("*.py")
    )
    assert versions == ["0001_v2_baseline.py", "0002_remove_reply_fulfillment.py"]

    baseline = (MIGRATIONS_ROOT / "versions" / "0001_v2_baseline.py").read_text(
        encoding="utf-8"
    )
    for table in RETIRED_TABLES:
        assert table in baseline

    retirement = (
        MIGRATIONS_ROOT / "versions" / "0002_remove_reply_fulfillment.py"
    ).read_text(encoding="utf-8")
    for table in RETIRED_TABLES:
        assert table in retirement
    for column in RETIRED_CHAT_CONFIG_FIELDS:
        assert column in retirement
    for constraint in RETIRED_CHECK_CONSTRAINTS:
        assert constraint in retirement
    # The child table must be dropped before its parent (FK holder last).
    assert retirement.index(
        "DROP TABLE IF EXISTS komari_chat_reply_fulfillment_commitments"
    ) < retirement.index("DROP TABLE IF EXISTS komari_chat_reply_fulfillments")
