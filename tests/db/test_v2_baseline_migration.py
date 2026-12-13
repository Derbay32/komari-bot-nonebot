"""v2.0 Alembic 迁移链（``0001`` 基线 + ``0002`` 履约退役）验收测试。"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from uuid import uuid4

import asyncpg
import pytest

from tests.db.tsk197_gate_support import (
    SKIP_NO_POSTGRES,
    drop_scratch_database,
    recreate_scratch_database,
    run_bootstrap,
    scratch_url,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
VERSIONS_DIR = PROJECT_ROOT / "migrations" / "versions"
BASELINE_FILE = VERSIONS_DIR / "0001_v2_baseline.py"
RETIREMENT_FILE = VERSIONS_DIR / "0002_remove_reply_fulfillment.py"

#: ``0001`` creates these three tables; ``0002`` (ADR-0026) drops them again.
FULFILLMENT_TABLES = (
    "komari_chat_reply_fulfillments",
    "komari_chat_reply_fulfillment_commitments",
    "user_favorability_adjustment_ledger",
)

#: The eight ``reply_fulfillment_*`` columns of ``komari_chat_config``.
FULFILLMENT_COLUMNS = frozenset(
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

FULFILLMENT_CHECK_CONSTRAINT = (
    "ck_komari_chat_config_reply_fulfillment_freshness"
)

EXPECTED_ACTIVE_TABLES = frozenset(
    {
        "alembic_version",
        "komari_announcement_dispatches",
        "komari_character_binding_groups",
        "komari_character_binding_members",
        "komari_character_bindings",
        "komari_chat_config",
        "komari_context_config",
        "komari_custom_config",
        "komari_custom_proposals",
        "komari_decision_config",
        "komari_decision_dispatches",
        "komari_decision_groups",
        "komari_decision_logs",
        "komari_decision_processes",
        "komari_decision_scheduler",
        "komari_embedding_provider_config",
        "komari_group_admission_config",
        "komari_group_history_summary_config",
        "komari_help",
        "komari_help_config",
        "komari_help_scan_leases",
        "komari_knowledge",
        "komari_knowledge_config",
        "komari_memory_config",
        "komari_prompt_komari_decision",
        "komari_roulette_command_receipts",
        "komari_roulette_config",
        "komari_roulette_fulfillments",
        "komari_roulette_games",
        "komari_roulette_leaderboard",
        "komari_roulette_players",
        "komari_roulette_result_players",
        "komari_roulette_results",
        "komari_search_config",
        "komari_search_index_versions",
        "komari_sentry_config",
        "komari_sr_config",
        "komari_user_ban_cache_state",
        "komari_user_ban_notification_outbox",
        "komari_user_bans",
        "komari_user_data_config",
        "komari_vector_index_state",
        "user_favorability",
    }
)

RETIRED_TABLES = frozenset(
    {
        "komari_plugin_configs",
        "komari_prompt_configs",
        "komari_memory_scene_set",
        "komari_decision_scenes",
        "komari_memory_scene_item",
        "komari_memory_scene_runtime",
        "komari_memory_conversations",
        "komari_memory_conversation_embeddings",
        "komari_memory_jobs",
        "komari_memory_user_profile",
        "komari_memory_interaction_history",
        "komari_memory_interaction_embeddings",
        "komari_agent_run_log_index",
        "komari_agent_run_logger_config",
        "komari_llm_provider_config",
        "komari_prompt_komari_chat",
        "komari_prompt_group_history_summary",
        "komari_prompt_memory_summary",
        "komari_management_config",
        "komari_group_admission_gate",
        "komari_reply_reservation_cleanup_ledger",
        "komari_admission_quarantine_ledger",
        "komari_chat_reply_commit_outbox",
        "komari_chat_reply_fulfillment_commitments",
        "komari_chat_reply_fulfillments",
        "user_favorability_adjustment_ledger",
    }
)

EXPECTED_EMBEDDING_CONFIG_COLUMNS = frozenset(
    {
        "id",
        "revision",
        "updated_at",
        "request_connect_timeout_seconds",
        "request_read_timeout_seconds",
        "request_total_timeout_seconds",
        "request_retry_attempts",
        "request_retry_backoff_seconds",
        "response_max_bytes",
    }
)

EXPECTED_DECISION_PROMPT_COLUMNS = frozenset(
    {
        "id",
        "revision",
        "updated_at",
        "role_description",
        "reply_eligibility_instruction",
        "reply_eligibility_criteria_required",
        "reply_eligibility_criteria_optional",
        "reply_eligibility_criteria_silent",
        "retention_purpose_instruction",
        "retention_purpose_criteria_candidate",
        "retention_purpose_criteria_noise",
        "summary_request_instruction",
        "summary_request_criteria_true",
        "summary_request_criteria_false",
    }
)


def test_only_the_two_v2_migrations_exist_and_are_self_contained() -> None:
    migration_files = sorted(
        path.name
        for path in VERSIONS_DIR.glob("*.py")
        if path.name != "__init__.py"
    )
    assert migration_files == ["0001_v2_baseline.py", "0002_remove_reply_fulfillment.py"]

    for path, expected_revision, expected_down_revision in (
        (BASELINE_FILE, "0001", None),
        (RETIREMENT_FILE, "0002", "0001"),
    ):
        source = path.read_text(encoding="utf-8")
        tree = ast.parse(source)

        imported_modules: set[str] = set()
        assignments: dict[str, object] = {}
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                if node.value is not None and isinstance(node.value, ast.Constant):
                    assignments[node.target.id] = node.value.value
            elif isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and isinstance(
                        node.value, ast.Constant
                    ):
                        assignments[target.id] = node.value.value
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                imported_modules.add(node.module)
            elif isinstance(node, ast.Import):
                imported_modules.update(alias.name for alias in node.names)

        assert assignments.get("revision") == expected_revision
        assert assignments.get("down_revision") == expected_down_revision
        forbidden = [
            module
            for module in sorted(imported_modules)
            if module == "komari_bot" or module.startswith("komari_bot.")
        ]
        assert forbidden == []


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_single_baseline_upgrade_check_downgrade_and_rebuild() -> None:
    suffix = f"_tsk217_{uuid4().hex[:8]}"
    scratch = await recreate_scratch_database(suffix)
    database = str(scratch["database"])
    url = scratch_url(database)

    try:
        heads = run_bootstrap(url, "heads")
        assert heads.returncode == 0, heads.stderr + heads.stdout
        assert "0002 (head)" in heads.stdout

        upgrade = run_bootstrap(url, "upgrade", "head")
        assert upgrade.returncode == 0, upgrade.stderr + upgrade.stdout

        check = run_bootstrap(url, "check")
        assert check.returncode == 0, check.stderr + check.stdout

        conn = await asyncpg.connect(**scratch)
        try:
            tables = {
                str(row["tablename"])
                for row in await conn.fetch(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
            assert tables == EXPECTED_ACTIVE_TABLES
            assert tables.isdisjoint(RETIRED_TABLES)

            embedding_cols = {
                str(row["column_name"])
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "  AND table_name = 'komari_embedding_provider_config'"
                )
            }
            assert embedding_cols == EXPECTED_EMBEDDING_CONFIG_COLUMNS

            decision_prompt_cols = {
                str(row["column_name"])
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "  AND table_name = 'komari_prompt_komari_decision'"
                )
            }
            assert decision_prompt_cols == EXPECTED_DECISION_PROMPT_COLUMNS

            chat_config_cols = {
                str(row["column_name"])
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' "
                    "  AND table_name = 'komari_chat_config'"
                )
            }
            assert chat_config_cols.isdisjoint(FULFILLMENT_COLUMNS)
            # Surviving proactive throttling and task budgets must remain.
            assert {
                "proactive_enabled",
                "proactive_cooldown",
                "proactive_max_per_hour",
                "proactive_reservation_ttl_seconds",
                "agent_max_rounds",
            } <= chat_config_cols

            indexes = {
                str(row["indexname"])
                for row in await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                )
            }
            for expected_idx in (
                "idx_komari_knowledge_keywords",
                "idx_komari_knowledge_embedding",
                "idx_komari_knowledge_source_key",
                "idx_komari_help_keywords",
                "idx_komari_help_embedding",
                "uq_komari_help_auto_plugin",
                "uq_komari_roulette_games_active_slot",
            ):
                assert expected_idx in indexes

            triggers = {
                str(row["tgname"])
                for row in await conn.fetch(
                    "SELECT tgname FROM pg_trigger t "
                    "JOIN pg_class c ON c.oid = t.tgrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public' AND NOT t.tgisinternal"
                )
            }
            assert triggers == {
                "trigger_komari_knowledge_updated_at",
                "trigger_komari_help_updated_at",
                "trigger_komari_knowledge_index_version",
                "trigger_komari_help_index_version",
            }

            constraints = {
                str(row["conname"])
                for row in await conn.fetch(
                    "SELECT con.conname FROM pg_constraint con "
                    "JOIN pg_class c ON c.oid = con.conrelid "
                    "JOIN pg_namespace n ON n.oid = c.relnamespace "
                    "WHERE n.nspname = 'public'"
                )
            }
            for expected_con in (
                "ck_komari_chat_config_agent_budget",
                "ck_komari_chat_config_image_budget_bytes",
                "ck_komari_chat_config_image_budget_timeout",
                "user_favorability_favorability_check",
                "komari_vector_index_state_embedding_dimension_check",
                "komari_vector_index_state_index_kind_check",
            ):
                assert expected_con in constraints
            # ADR-0026 / TSK-229: the fulfillment CHECK is gone at head.
            assert FULFILLMENT_CHECK_CONSTRAINT not in constraints
            assert "user_favorability_adjustment_ledger_check" not in constraints

            policy_raw = await conn.fetchval(
                "SELECT policy::text FROM komari_group_admission_config WHERE id = 1"
            )
            assert policy_raw is not None
            assert json.loads(str(policy_raw)) == {
                "mode": "blacklist",
                "group_ids": [],
            }
            assert (
                await conn.fetchval(
                    "SELECT revision FROM komari_user_ban_cache_state WHERE singleton_id = 1"
                )
                == 1
            )
            version_rows = {
                str(row["index_name"]): int(row["version"])
                for row in await conn.fetch(
                    "SELECT index_name, version FROM komari_search_index_versions"
                )
            }
            assert version_rows == {"komari_knowledge": 0, "komari_help": 0}
            vector_state_rows = {
                str(row["table_name"]): (
                    str(row["embedding_model"]),
                    int(row["embedding_dimension"]),
                    str(row["index_kind"]),
                )
                for row in await conn.fetch(
                    "SELECT table_name, embedding_model, embedding_dimension, index_kind "
                    "FROM komari_vector_index_state"
                )
            }
            assert vector_state_rows == {
                "komari_knowledge": ("", 512, "hnsw"),
                "komari_help": ("", 512, "hnsw"),
            }
        finally:
            await conn.close()

        downgrade = run_bootstrap(url, "downgrade", "base")
        assert downgrade.returncode == 0, downgrade.stderr + downgrade.stdout

        conn = await asyncpg.connect(**scratch)
        try:
            leftover_tables = {
                str(row["tablename"])
                for row in await conn.fetch(
                    "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
                )
            }
            assert leftover_tables == {"alembic_version"}

            leftover_funcs = await conn.fetchval(
                "SELECT COUNT(*) FROM pg_proc p "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE n.nspname = 'public'"
            )
            assert leftover_funcs == 0
        finally:
            await conn.close()

        reupgrade = run_bootstrap(url, "upgrade", "head")
        assert reupgrade.returncode == 0, reupgrade.stderr + reupgrade.stdout

        recheck = run_bootstrap(url, "check")
        assert recheck.returncode == 0, recheck.stderr + recheck.stdout
    finally:
        await drop_scratch_database(database)


async def _fulfillment_schema_present(conn: asyncpg.Connection) -> tuple[bool, bool, bool]:
    """Report whether ``0001``'s retired fulfillment objects exist."""
    tables_present = [
        await conn.fetchval(f"SELECT to_regclass('public.{table}')") is not None
        for table in FULFILLMENT_TABLES
    ]
    columns = {
        str(row["column_name"])
        for row in await conn.fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = 'komari_chat_config'"
        )
    }
    constraints = {
        str(row["conname"])
        for row in await conn.fetch(
            "SELECT con.conname FROM pg_constraint con "
            "JOIN pg_class c ON c.oid = con.conrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = 'public'"
        )
    }
    return (
        all(tables_present),
        columns >= FULFILLMENT_COLUMNS,
        FULFILLMENT_CHECK_CONSTRAINT in constraints,
    )


@SKIP_NO_POSTGRES
@pytest.mark.asyncio
async def test_0002_drops_every_reply_fulfillment_object_created_by_0001() -> None:
    """``upgrade 0001`` keeps the retired schema; ``upgrade head`` removes it all."""
    suffix = f"_tsk229_{uuid4().hex[:8]}"
    scratch = await recreate_scratch_database(suffix)
    database = str(scratch["database"])
    url = scratch_url(database)

    try:
        upgrade_0001 = run_bootstrap(url, "upgrade", "0001")
        assert upgrade_0001.returncode == 0, upgrade_0001.stderr + upgrade_0001.stdout

        conn = await asyncpg.connect(**scratch)
        try:
            tables_present, columns_present, constraint_present = (
                await _fulfillment_schema_present(conn)
            )
        finally:
            await conn.close()
        assert tables_present is True
        assert columns_present is True
        assert constraint_present is True

        upgrade_head = run_bootstrap(url, "upgrade", "head")
        assert upgrade_head.returncode == 0, upgrade_head.stderr + upgrade_head.stdout

        conn = await asyncpg.connect(**scratch)
        try:
            tables_present, columns_present, constraint_present = (
                await _fulfillment_schema_present(conn)
            )
        finally:
            await conn.close()
        assert tables_present is False
        assert columns_present is False
        assert constraint_present is False

        # ``alembic check`` must report zero drift against the SQLModel metadata,
        # which now only declares the surrogate ``user_favorability`` table.
        check = run_bootstrap(url, "check")
        assert check.returncode == 0, check.stderr + check.stdout

        # ``0002 -> 0001 -> 0002`` must round-trip cleanly.
        downgrade_0001 = run_bootstrap(url, "downgrade", "0001")
        assert downgrade_0001.returncode == 0, (
            downgrade_0001.stderr + downgrade_0001.stdout
        )

        conn = await asyncpg.connect(**scratch)
        try:
            tables_present, columns_present, constraint_present = (
                await _fulfillment_schema_present(conn)
            )
            indexes = {
                str(row["indexname"])
                for row in await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"
                )
            }
        finally:
            await conn.close()
        assert tables_present is True
        assert columns_present is True
        assert constraint_present is True
        for expected_idx in (
            "idx_reply_fulfillment_claim",
            "idx_reply_fulfillment_terminal_cleanup",
            "idx_reply_fulfillment_pending_alert",
            "idx_reply_fulfillment_commitment_retry",
            "idx_reply_fulfillment_commitment_parent_state",
            "idx_reply_fulfillment_disposition_alert",
        ):
            assert expected_idx in indexes, expected_idx

        reupgrade = run_bootstrap(url, "upgrade", "head")
        assert reupgrade.returncode == 0, reupgrade.stderr + reupgrade.stdout

        conn = await asyncpg.connect(**scratch)
        try:
            tables_present, columns_present, constraint_present = (
                await _fulfillment_schema_present(conn)
            )
        finally:
            await conn.close()
        assert tables_present is False
        assert columns_present is False
        assert constraint_present is False

        recheck = run_bootstrap(url, "check")
        assert recheck.returncode == 0, recheck.stderr + recheck.stdout
    finally:
        await drop_scratch_database(database)
