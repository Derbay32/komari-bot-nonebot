"""v2.0.0 单一最终态基线迁移。

迁移 ID: 0001
父迁移: None

依据 ADR-0021，将未发布的 v2.0.0-rc.1 演进链整合为唯一基线，直接创建当前
版本仍在使用的全部现役 PostgreSQL 对象（强类型配置单行表、判定 Prompt 表、
业务关系 ORM 表、回复履约父子表、知识库与帮助向量表、索引、触发器、CHECK
约束及全新库必需的初始种子行），不创建任何已退役历史表或列。

约定：

- 向量维度从环境变量 ``EMBEDDING_DIMENSION`` 读取（默认 512），必须为
  ``1..16000`` 整数；维度小于等于 2000 时创建 pgvector HNSW 索引，超过
  2000 时跳过 HNSW 索引（由启动前 ``komari_bot.db.vector_sync`` 统一对齐）。
- 本文件自包含，不导入任何 ``komari_bot`` 运行时代码。
"""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from alembic import op
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PGVECTOR_VECTOR_HNSW_MAX_DIMENSIONS = 2000
_EMBEDDING_DIMENSION_MIN = 1
_EMBEDDING_DIMENSION_MAX = 16000
_DEFAULT_ADMISSION_POLICY = '{"mode": "blacklist", "group_ids": []}'


def _read_embedding_dimension() -> int:
    """读取并校验环境变量中的向量维度（默认 512）。"""
    raw = os.environ.get("EMBEDDING_DIMENSION", "512")
    try:
        dimension = int(raw)
    except ValueError as exc:
        msg = f"EMBEDDING_DIMENSION 必须是正整数，实际值: {raw!r}"
        raise ValueError(msg) from exc
    if dimension < _EMBEDDING_DIMENSION_MIN or dimension > _EMBEDDING_DIMENSION_MAX:
        msg = f"非法 embedding 维度: {raw!r}"
        raise ValueError(msg)
    return dimension


def _build_upgrade_statements(
    embedding_dimension: int,
    *,
    create_hnsw: bool,
) -> tuple[str, ...]:
    statements: list[str] = [
        "CREATE EXTENSION IF NOT EXISTS vector",
        """
        CREATE TABLE komari_user_bans (
            user_id TEXT NOT NULL,
            ban_scope TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            reason TEXT,
            expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_user_bans_pkey PRIMARY KEY (user_id, ban_scope),
            CONSTRAINT komari_user_bans_ban_scope_check CHECK (ban_scope IN ('chat', 'command'))
        )
        """,
        "CREATE INDEX idx_komari_user_bans_updated_at ON komari_user_bans (updated_at DESC)",
        """
        CREATE INDEX idx_komari_user_bans_expires_at
        ON komari_user_bans (expires_at)
        WHERE expires_at IS NOT NULL
        """,
        """
        CREATE TABLE komari_user_ban_cache_state (
            singleton_id SMALLINT NOT NULL,
            revision BIGINT NOT NULL DEFAULT 1,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_user_ban_cache_state_pkey PRIMARY KEY (singleton_id),
            CONSTRAINT komari_user_ban_cache_state_singleton_id_check CHECK (singleton_id = 1)
        )
        """,
        """
        CREATE TABLE komari_user_ban_notification_outbox (
            notification_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            notification_kind TEXT NOT NULL,
            records JSONB,
            status TEXT NOT NULL DEFAULT 'pending',
            owner_token TEXT,
            lease_expires_at TIMESTAMPTZ,
            available_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            last_error_code TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            sent_at TIMESTAMPTZ,
            CONSTRAINT komari_user_ban_notification_outbox_pkey PRIMARY KEY (notification_id),
            CONSTRAINT komari_user_ban_notification_outbox_notification_kind_check
                CHECK (notification_kind = 'natural_expiry'),
            CONSTRAINT komari_user_ban_notification_outbox_status_check
                CHECK (status IN ('pending', 'processing', 'sent'))
        )
        """,
        """
        CREATE INDEX idx_komari_user_ban_notification_outbox_claim
        ON komari_user_ban_notification_outbox (available_at, created_at)
        WHERE status IN ('pending', 'processing')
        """,
        """
        CREATE TABLE komari_character_bindings (
            user_id TEXT NOT NULL,
            character_name TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT komari_character_bindings_pkey PRIMARY KEY (user_id)
        )
        """,
        """
        CREATE TABLE komari_character_binding_groups (
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            group_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_character_binding_groups_pkey PRIMARY KEY (app_id, group_openid),
            CONSTRAINT uq_komari_character_binding_groups_app_group_id UNIQUE (app_id, group_id)
        )
        """,
        """
        CREATE TABLE komari_character_binding_members (
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            member_openid TEXT NOT NULL,
            member_qq TEXT NOT NULL,
            character_name TEXT,
            character_name_key TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_character_binding_members_pkey
                PRIMARY KEY (app_id, group_openid, member_openid),
            CONSTRAINT uq_komari_character_binding_members_qq
                UNIQUE (app_id, group_openid, member_qq),
            CONSTRAINT uq_komari_character_binding_members_name
                UNIQUE (app_id, group_openid, character_name_key),
            CONSTRAINT fk_komari_character_binding_members_group
                FOREIGN KEY (app_id, group_openid)
                REFERENCES komari_character_binding_groups(app_id, group_openid)
                ON DELETE CASCADE
        )
        """,
        """
        CREATE TABLE user_favorability (
            user_id TEXT NOT NULL,
            favorability INTEGER NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT user_favorability_pkey PRIMARY KEY (user_id),
            CONSTRAINT user_favorability_favorability_check
                CHECK (favorability >= 0 AND favorability <= 400)
        )
        """,
        """
        CREATE TABLE user_favorability_adjustment_ledger (
            operation_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            requested_delta INTEGER NOT NULL,
            before_value INTEGER,
            after_value INTEGER,
            result_updated_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT user_favorability_adjustment_ledger_pkey PRIMARY KEY (operation_id),
            CONSTRAINT user_favorability_adjustment_ledger_check CHECK (
                (before_value IS NULL AND after_value IS NULL AND result_updated_at IS NULL)
                OR (before_value IS NOT NULL AND after_value IS NOT NULL AND result_updated_at IS NOT NULL)
            )
        )
        """,
        """
        CREATE TABLE komari_custom_proposals (
            id SERIAL NOT NULL,
            group_id BIGINT NOT NULL,
            proposer_id BIGINT NOT NULL,
            proposer_name TEXT,
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'publishing',
            publication_key TEXT NOT NULL,
            publication_token TEXT,
            publication_started_at TIMESTAMPTZ,
            publication_attempts INTEGER NOT NULL DEFAULT 0,
            publication_error_code TEXT,
            approval_token TEXT,
            approval_started_at TIMESTAMPTZ,
            vote_message_id BIGINT,
            vote_count INTEGER NOT NULL DEFAULT 0,
            required_votes INTEGER NOT NULL,
            voted_users TEXT[] NOT NULL DEFAULT '{}'::text[],
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            approved_at TIMESTAMPTZ,
            knowledge_id INTEGER,
            expired_at TIMESTAMPTZ,
            admission_state TEXT NOT NULL DEFAULT 'ACTIVE',
            execution_hold_code TEXT,
            admission_deferred_revision INTEGER,
            admission_deferred_at TIMESTAMPTZ,
            vote_epoch INTEGER NOT NULL DEFAULT 1,
            vote_baseline_voters TEXT[] NOT NULL DEFAULT '{}'::text[],
            dormant_seen BOOLEAN NOT NULL DEFAULT FALSE,
            CONSTRAINT komari_custom_proposals_pkey PRIMARY KEY (id)
        )
        """,
        "CREATE UNIQUE INDEX idx_custom_proposals_publication_key ON komari_custom_proposals (publication_key)",
        "CREATE INDEX idx_custom_proposals_status ON komari_custom_proposals (status)",
        "CREATE INDEX idx_custom_proposals_group_id ON komari_custom_proposals (group_id)",
        """
        CREATE INDEX idx_custom_proposals_vote_message_id
        ON komari_custom_proposals (vote_message_id)
        WHERE vote_message_id IS NOT NULL
        """,
        """
        CREATE INDEX idx_custom_proposals_proposer_status
        ON komari_custom_proposals (proposer_id, status)
        """,
        """
        CREATE TABLE komari_announcement_dispatches (
            request_id TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            owner_token TEXT,
            lease_expires_at TIMESTAMPTZ,
            response_payload JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMPTZ,
            reconciliation_code TEXT,
            CONSTRAINT komari_announcement_dispatches_pkey PRIMARY KEY (request_id),
            CONSTRAINT komari_announcement_dispatches_status_check
                CHECK (status IN ('processing', 'completed', 'reconciliation_required', 'done'))
        )
        """,
        """
        CREATE INDEX idx_komari_announcement_dispatches_created_at
        ON komari_announcement_dispatches (created_at DESC)
        """,
        """
        CREATE TABLE komari_decision_processes (
            id SERIAL NOT NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            stopped_at TIMESTAMPTZ,
            CONSTRAINT komari_decision_processes_pkey PRIMARY KEY (id),
            CONSTRAINT ck_decision_process_id_positive CHECK (id > 0)
        )
        """,
        "CREATE INDEX idx_decision_processes_active ON komari_decision_processes (stopped_at)",
        """
        CREATE TABLE komari_decision_scheduler (
            id SERIAL NOT NULL,
            pseudonym_salt BYTEA NOT NULL,
            next_grant_sequence BIGINT NOT NULL DEFAULT 0,
            generation BIGINT NOT NULL DEFAULT 0,
            CONSTRAINT komari_decision_scheduler_pkey PRIMARY KEY (id),
            CONSTRAINT ck_decision_scheduler_singleton CHECK (id = 1),
            CONSTRAINT ck_decision_salt_length CHECK (octet_length(pseudonym_salt) = 32),
            CONSTRAINT ck_decision_grant_sequence CHECK (next_grant_sequence >= 0),
            CONSTRAINT ck_decision_generation CHECK (generation >= 0)
        )
        """,
        """
        CREATE TABLE komari_decision_groups (
            protocol TEXT NOT NULL,
            account_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            last_grant_sequence BIGINT NOT NULL DEFAULT 0,
            CONSTRAINT komari_decision_groups_pkey PRIMARY KEY (protocol, account_id, group_id),
            CONSTRAINT ck_decision_group_sequence CHECK (last_grant_sequence >= 0)
        )
        """,
        """
        CREATE TABLE komari_decision_dispatches (
            id BIGSERIAL NOT NULL,
            decision_id UUID NOT NULL,
            protocol TEXT NOT NULL,
            account_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            owner_process_id INTEGER NOT NULL,
            dispatch_id UUID NOT NULL,
            generation BIGINT NOT NULL,
            state TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            enqueued_at TIMESTAMPTZ NOT NULL,
            queue_deadline TIMESTAMPTZ NOT NULL,
            granted_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ,
            slot_held BOOLEAN NOT NULL DEFAULT FALSE,
            business_route TEXT NOT NULL DEFAULT 'none',
            handed_off_at TIMESTAMPTZ,
            notification_eligible BOOLEAN NOT NULL DEFAULT FALSE,
            notified_at TIMESTAMPTZ,
            recent_retained BOOLEAN,
            CONSTRAINT komari_decision_dispatches_pkey PRIMARY KEY (id),
            CONSTRAINT uq_decision_dispatch_id UNIQUE (decision_id),
            CONSTRAINT uq_decision_event_identity
                UNIQUE (protocol, account_id, group_id, message_id),
            CONSTRAINT komari_decision_dispatches_owner_process_id_fkey
                FOREIGN KEY (owner_process_id)
                REFERENCES komari_decision_processes(id),
            CONSTRAINT ck_decision_dispatch_generation CHECK (generation >= 0),
            CONSTRAINT ck_decision_dispatch_state CHECK (
                state IN ('queued', 'running', 'success', 'filtered', 'bypass', 'failed', 'cancelled')
            ),
            CONSTRAINT ck_decision_slot_state CHECK (
                NOT slot_held OR state IN ('running', 'cancelled')
            ),
            CONSTRAINT ck_decision_business_route CHECK (
                business_route IN ('none', 'chat', 'summary')
            )
        )
        """,
        """
        CREATE INDEX idx_decision_dispatch_group
        ON komari_decision_dispatches (protocol, account_id, group_id, id)
        """,
        """
        CREATE INDEX idx_decision_dispatch_queue
        ON komari_decision_dispatches (state, queue_deadline)
        """,
        """
        CREATE INDEX idx_decision_dispatch_owner
        ON komari_decision_dispatches (owner_process_id, state)
        """,
        """
        CREATE TABLE komari_decision_logs (
            id UUID NOT NULL,
            dispatch_row_id BIGINT,
            protocol TEXT NOT NULL,
            account_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            message_id TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            finished_at TIMESTAMPTZ NOT NULL,
            status TEXT NOT NULL,
            reason_code TEXT NOT NULL,
            config_revision BIGINT,
            prompt_revision BIGINT,
            requested_model TEXT,
            actual_model TEXT,
            details JSONB NOT NULL DEFAULT '{}'::jsonb,
            body JSONB,
            CONSTRAINT komari_decision_logs_pkey PRIMARY KEY (id),
            CONSTRAINT komari_decision_logs_dispatch_row_id_fkey
                FOREIGN KEY (dispatch_row_id)
                REFERENCES komari_decision_dispatches(id),
            CONSTRAINT ck_decision_log_status CHECK (
                status IN ('success', 'filtered', 'bypass', 'failed', 'cancelled', 'duplicate')
            )
        )
        """,
        "CREATE INDEX idx_decision_logs_created ON komari_decision_logs (created_at)",
        "CREATE INDEX idx_decision_logs_status ON komari_decision_logs (status, created_at)",
        """
        CREATE INDEX idx_decision_logs_requested_model
        ON komari_decision_logs (requested_model, created_at)
        """,
        """
        CREATE INDEX idx_decision_logs_actual_model
        ON komari_decision_logs (actual_model, created_at)
        """,
        f"""
        CREATE TABLE komari_knowledge (
            id SERIAL NOT NULL,
            category VARCHAR(50) DEFAULT 'general'::character varying,
            keywords TEXT[],
            content TEXT NOT NULL,
            embedding vector({embedding_dimension}),
            created_at TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP WITHOUT TIME ZONE DEFAULT CURRENT_TIMESTAMP,
            notes TEXT,
            source_key TEXT,
            CONSTRAINT komari_knowledge_pkey PRIMARY KEY (id)
        )
        """,
        *(
            (
                """
                CREATE INDEX idx_komari_knowledge_embedding
                ON komari_knowledge
                USING hnsw (embedding vector_cosine_ops)
                WITH (m = 16, ef_construction = 64)
                """,
            )
            if create_hnsw
            else ()
        ),
        "CREATE INDEX idx_komari_knowledge_keywords ON komari_knowledge USING gin (keywords)",
        """
        CREATE UNIQUE INDEX idx_komari_knowledge_source_key
        ON komari_knowledge (source_key)
        WHERE source_key IS NOT NULL
        """,
        "CREATE INDEX idx_komari_knowledge_category ON komari_knowledge (category)",
        "CREATE INDEX idx_komari_knowledge_created_at ON komari_knowledge (created_at DESC)",
        f"""
        CREATE TABLE komari_help (
            id SERIAL NOT NULL,
            category TEXT NOT NULL DEFAULT 'other',
            plugin_name TEXT,
            keywords TEXT[] NOT NULL DEFAULT '{{}}'::text[],
            title TEXT NOT NULL,
            content TEXT NOT NULL,
            notes TEXT,
            is_auto_generated BOOLEAN NOT NULL DEFAULT FALSE,
            embedding vector({embedding_dimension}),
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_help_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_help_scan_leases (
            lease_name TEXT NOT NULL,
            owner_token TEXT NOT NULL,
            lease_expires_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_help_scan_leases_pkey PRIMARY KEY (lease_name)
        )
        """,
        """
        CREATE UNIQUE INDEX uq_komari_help_auto_plugin
        ON komari_help (plugin_name)
        WHERE is_auto_generated = TRUE AND plugin_name IS NOT NULL
        """,
        *(
            (
                """
                CREATE INDEX idx_komari_help_embedding
                ON komari_help
                USING hnsw (embedding vector_cosine_ops)
                WITH (m = 16, ef_construction = 64)
                """,
            )
            if create_hnsw
            else ()
        ),
        "CREATE INDEX idx_komari_help_keywords ON komari_help USING gin (keywords)",
        "CREATE INDEX idx_komari_help_category ON komari_help (category)",
        "CREATE INDEX idx_komari_help_plugin_name ON komari_help (plugin_name)",
        "CREATE INDEX idx_komari_help_created_at ON komari_help (created_at DESC)",
        """
        CREATE TABLE komari_search_index_versions (
            index_name TEXT NOT NULL,
            version BIGINT NOT NULL DEFAULT 0,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_search_index_versions_pkey PRIMARY KEY (index_name),
            CONSTRAINT komari_search_index_versions_version_check CHECK (version >= 0)
        )
        """,
        """
        CREATE OR REPLACE FUNCTION update_updated_at_column()
        RETURNS TRIGGER AS $$
        BEGIN
            NEW.updated_at = CURRENT_TIMESTAMP;
            RETURN NEW;
        END;
        $$ LANGUAGE plpgsql
        """,
        """
        CREATE TRIGGER trigger_komari_knowledge_updated_at
        BEFORE UPDATE ON komari_knowledge
        FOR EACH ROW
        EXECUTE FUNCTION update_updated_at_column()
        """,
        """
        CREATE TRIGGER trigger_komari_help_updated_at
        BEFORE UPDATE ON komari_help
        FOR EACH ROW
        EXECUTE FUNCTION update_updated_at_column()
        """,
        """
        CREATE OR REPLACE FUNCTION bump_komari_search_index_version()
        RETURNS TRIGGER AS $$
        BEGIN
            INSERT INTO komari_search_index_versions (
                index_name,
                version,
                updated_at
            )
            VALUES (TG_ARGV[0], 1, CURRENT_TIMESTAMP)
            ON CONFLICT (index_name) DO UPDATE
            SET version = komari_search_index_versions.version + 1,
                updated_at = CURRENT_TIMESTAMP;
            RETURN NULL;
        END;
        $$ LANGUAGE plpgsql
        """,
        """
        CREATE TRIGGER trigger_komari_knowledge_index_version
        AFTER INSERT OR UPDATE OR DELETE ON komari_knowledge
        FOR EACH STATEMENT
        EXECUTE FUNCTION bump_komari_search_index_version('komari_knowledge')
        """,
        """
        CREATE TRIGGER trigger_komari_help_index_version
        AFTER INSERT OR UPDATE OR DELETE ON komari_help
        FOR EACH STATEMENT
        EXECUTE FUNCTION bump_komari_search_index_version('komari_help')
        """,
        """
        CREATE TABLE komari_vector_index_state (
            table_name TEXT NOT NULL,
            embedding_model TEXT NOT NULL DEFAULT '',
            embedding_dimension INTEGER NOT NULL,
            index_kind TEXT NOT NULL DEFAULT 'none',
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_vector_index_state_pkey PRIMARY KEY (table_name),
            CONSTRAINT komari_vector_index_state_embedding_dimension_check
                CHECK (embedding_dimension >= 1 AND embedding_dimension <= 16000),
            CONSTRAINT komari_vector_index_state_index_kind_check
                CHECK (index_kind IN ('hnsw', 'diskann', 'none'))
        )
        """,
        """
        CREATE TABLE komari_chat_reply_fulfillments (
            fulfillment_id TEXT NOT NULL,
            payload_hash TEXT NOT NULL,
            request_trace_id TEXT NOT NULL,
            trigger_message_id TEXT NOT NULL,
            trigger_user_id TEXT NOT NULL,
            group_id TEXT NOT NULL,
            bot_self_id TEXT NOT NULL,
            adapter_name TEXT NOT NULL,
            reply_target_message_id TEXT NOT NULL,
            reply_content TEXT,
            delivery_state TEXT NOT NULL,
            platform_message_id TEXT,
            prepared_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            send_started_at TIMESTAMPTZ,
            delivered_at TIMESTAMPTZ,
            not_delivered_at TIMESTAMPTZ,
            lease_owner TEXT,
            lease_expires_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            idempotency_evidence_cleared_at TIMESTAMPTZ,
            pending_confirmation_alerted_at TIMESTAMPTZ,
            CONSTRAINT komari_chat_reply_fulfillments_pkey PRIMARY KEY (fulfillment_id),
            CONSTRAINT komari_chat_reply_fulfillments_delivery_state_check CHECK (
                delivery_state IN ('NOT_STARTED', 'PENDING_CONFIRMATION', 'DELIVERED', 'NOT_DELIVERED')
            ),
            CONSTRAINT ck_reply_fulfillment_lease_pair
                CHECK ((lease_owner IS NULL) = (lease_expires_at IS NULL)),
            CONSTRAINT ck_reply_fulfillment_delivery_timestamps CHECK (
                (delivery_state = 'NOT_STARTED'
                    AND send_started_at IS NULL
                    AND delivered_at IS NULL
                    AND not_delivered_at IS NULL)
                OR (delivery_state = 'PENDING_CONFIRMATION'
                    AND delivered_at IS NULL
                    AND not_delivered_at IS NULL)
                OR (delivery_state = 'DELIVERED'
                    AND not_delivered_at IS NULL)
                OR (delivery_state = 'NOT_DELIVERED'
                    AND delivered_at IS NULL)
            )
        )
        """,
        """
        CREATE INDEX idx_reply_fulfillment_claim
        ON komari_chat_reply_fulfillments (
            delivery_state,
            lease_expires_at,
            delivered_at,
            prepared_at
        )
        """,
        """
        CREATE INDEX idx_reply_fulfillment_terminal_cleanup
        ON komari_chat_reply_fulfillments (
            delivery_state,
            completed_at,
            not_delivered_at,
            lease_expires_at
        )
        """,
        """
        CREATE INDEX idx_reply_fulfillment_pending_alert
        ON komari_chat_reply_fulfillments (prepared_at, fulfillment_id)
        WHERE delivery_state = 'PENDING_CONFIRMATION'
          AND pending_confirmation_alerted_at IS NULL
        """,
        """
        CREATE TABLE komari_chat_reply_fulfillment_commitments (
            fulfillment_id TEXT NOT NULL,
            commitment_type TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'PENDING',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_retry_at TIMESTAMPTZ,
            last_error_code TEXT,
            payload JSONB,
            completed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            disposition_alerted_at TIMESTAMPTZ,
            CONSTRAINT komari_chat_reply_fulfillment_commitments_pkey
                PRIMARY KEY (fulfillment_id, commitment_type),
            CONSTRAINT fk_reply_fulfillment_commitment_parent
                FOREIGN KEY (fulfillment_id)
                REFERENCES komari_chat_reply_fulfillments(fulfillment_id)
                ON DELETE CASCADE,
            CONSTRAINT komari_chat_reply_fulfillment_commitments_state_check
                CHECK (state IN ('PENDING', 'RETRY_WAIT', 'COMPLETED', 'FAILED')),
            CONSTRAINT komari_chat_reply_fulfillment_commitments_attempt_count_check
                CHECK (attempt_count >= 0),
            CONSTRAINT ck_reply_fulfillment_commitment_type CHECK (
                commitment_type IN (
                    'proactive_reply_confirmation',
                    'favorability_adjustment',
                    'assistant_reply_history',
                    'hindsight_memory',
                    'interaction_history'
                )
            ),
            CONSTRAINT ck_reply_fulfillment_commitment_retry_fields CHECK (
                (state = 'RETRY_WAIT' AND next_retry_at IS NOT NULL)
                OR (state <> 'RETRY_WAIT' AND next_retry_at IS NULL)
            ),
            CONSTRAINT ck_reply_fulfillment_commitment_completion_fields CHECK (
                (state = 'COMPLETED' AND completed_at IS NOT NULL)
                OR (state <> 'COMPLETED' AND completed_at IS NULL)
            ),
            CONSTRAINT ck_reply_fulfillment_historical_payload CHECK (
                commitment_type <> 'interaction_history' OR payload IS NULL
            )
        )
        """,
        """
        CREATE INDEX idx_reply_fulfillment_commitment_retry
        ON komari_chat_reply_fulfillment_commitments (state, next_retry_at, fulfillment_id)
        """,
        """
        CREATE INDEX idx_reply_fulfillment_commitment_parent_state
        ON komari_chat_reply_fulfillment_commitments (fulfillment_id, state)
        """,
        """
        CREATE INDEX idx_reply_fulfillment_disposition_alert
        ON komari_chat_reply_fulfillment_commitments (fulfillment_id, commitment_type)
        WHERE state = 'FAILED' AND disposition_alerted_at IS NULL
        """,
        """
        CREATE TABLE komari_roulette_games (
            game_id TEXT NOT NULL,
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            lifecycle TEXT NOT NULL DEFAULT 'waiting',
            host_seq INTEGER,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            started_at TIMESTAMPTZ,
            ended_at TIMESTAMPTZ,
            waiting_expires_at TIMESTAMPTZ,
            turn_deadline_at TIMESTAMPTZ,
            state_revision INTEGER NOT NULL DEFAULT 1,
            chamber_revision INTEGER NOT NULL DEFAULT 0,
            turn_seq INTEGER NOT NULL DEFAULT 0,
            current_player_seq INTEGER,
            phase TEXT,
            ordered_chamber TEXT[] NOT NULL DEFAULT '{}'::text[],
            pending_rewards TEXT[] NOT NULL DEFAULT '{}'::text[],
            pending_burst BOOLEAN NOT NULL DEFAULT FALSE,
            pending_locks INTEGER[] NOT NULL DEFAULT '{}'::integer[],
            item_weights JSON NOT NULL DEFAULT '{}'::json,
            next_join_seq INTEGER NOT NULL DEFAULT 1,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_roulette_games_pkey PRIMARY KEY (game_id),
            CONSTRAINT ck_komari_roulette_games_lifecycle
                CHECK (lifecycle IN ('waiting', 'active', 'completed', 'cancelled', 'expired', 'failed')),
            CONSTRAINT ck_komari_roulette_games_revisions_nonnegative
                CHECK (state_revision >= 0 AND chamber_revision >= 0 AND turn_seq >= 0),
            CONSTRAINT ck_komari_roulette_games_next_join_seq_positive
                CHECK (next_join_seq > 0),
            CONSTRAINT ck_komari_roulette_games_ordered_chamber
                CHECK (cardinality(ordered_chamber) <= 6 AND ordered_chamber <@ ARRAY['live', 'blank']::text[]),
            CONSTRAINT ck_komari_roulette_games_pending_rewards
                CHECK (cardinality(pending_rewards) <= 4 AND pending_rewards <@ ARRAY['magnifier', 'beer', 'burst', 'lock']::text[])
        )
        """,
        """
        CREATE INDEX idx_komari_roulette_games_scope_lifecycle
        ON komari_roulette_games (app_id, group_openid, lifecycle)
        """,
        """
        CREATE UNIQUE INDEX uq_komari_roulette_games_active_slot
        ON komari_roulette_games (app_id, group_openid)
        WHERE lifecycle IN ('waiting', 'active')
        """,
        """
        CREATE TABLE komari_roulette_players (
            game_id TEXT NOT NULL,
            join_seq INTEGER NOT NULL,
            member_openid TEXT NOT NULL,
            display_name TEXT NOT NULL,
            alive BOOLEAN NOT NULL DEFAULT TRUE,
            magnifier_count INTEGER NOT NULL DEFAULT 0,
            beer_count INTEGER NOT NULL DEFAULT 0,
            burst_count INTEGER NOT NULL DEFAULT 0,
            lock_count INTEGER NOT NULL DEFAULT 0,
            eliminated_order INTEGER,
            eliminated_reason TEXT,
            eliminated_at TIMESTAMPTZ,
            CONSTRAINT pk_komari_roulette_players PRIMARY KEY (game_id, join_seq),
            CONSTRAINT fk_komari_roulette_players_game
                FOREIGN KEY (game_id)
                REFERENCES komari_roulette_games(game_id)
                ON DELETE CASCADE,
            CONSTRAINT uq_komari_roulette_players_member UNIQUE (game_id, member_openid),
            CONSTRAINT ck_komari_roulette_players_join_seq_positive CHECK (join_seq > 0),
            CONSTRAINT ck_komari_roulette_players_inventory_nonnegative
                CHECK (magnifier_count >= 0 AND beer_count >= 0 AND burst_count >= 0 AND lock_count >= 0),
            CONSTRAINT ck_komari_roulette_players_inventory_capacity
                CHECK (magnifier_count + beer_count + burst_count + lock_count <= 4)
        )
        """,
        """
        CREATE TABLE komari_roulette_results (
            game_id TEXT NOT NULL,
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            lifecycle TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            started_at TIMESTAMPTZ,
            ended_at TIMESTAMPTZ NOT NULL,
            terminal_revision INTEGER NOT NULL,
            winner_seq INTEGER,
            winner_member_openid TEXT,
            winner_display_name TEXT,
            CONSTRAINT pk_komari_roulette_results PRIMARY KEY (game_id),
            CONSTRAINT fk_komari_roulette_results_game
                FOREIGN KEY (game_id)
                REFERENCES komari_roulette_games(game_id)
                ON DELETE RESTRICT,
            CONSTRAINT uq_komari_roulette_results_scope UNIQUE (game_id, app_id, group_openid),
            CONSTRAINT ck_komari_roulette_results_lifecycle
                CHECK (lifecycle IN ('completed', 'cancelled', 'expired', 'failed'))
        )
        """,
        """
        CREATE TABLE komari_roulette_result_players (
            game_id TEXT NOT NULL,
            join_seq INTEGER NOT NULL,
            member_openid TEXT NOT NULL,
            display_name TEXT NOT NULL,
            alive BOOLEAN NOT NULL,
            eliminated_order INTEGER,
            eliminated_reason TEXT,
            eliminated_at TIMESTAMPTZ,
            CONSTRAINT pk_komari_roulette_result_players PRIMARY KEY (game_id, join_seq),
            CONSTRAINT fk_komari_roulette_result_players_result
                FOREIGN KEY (game_id)
                REFERENCES komari_roulette_results(game_id)
                ON DELETE RESTRICT,
            CONSTRAINT uq_komari_roulette_result_players_member UNIQUE (game_id, member_openid),
            CONSTRAINT ck_komari_roulette_result_players_join_seq_positive CHECK (join_seq > 0)
        )
        """,
        """
        CREATE TABLE komari_roulette_leaderboard (
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            member_openid TEXT NOT NULL,
            display_name TEXT NOT NULL,
            wins INTEGER NOT NULL DEFAULT 1,
            last_won_at TIMESTAMPTZ NOT NULL,
            CONSTRAINT pk_komari_roulette_leaderboard PRIMARY KEY (app_id, group_openid, member_openid),
            CONSTRAINT ck_komari_roulette_leaderboard_wins_positive CHECK (wins >= 1)
        )
        """,
        """
        CREATE TABLE komari_roulette_command_receipts (
            receipt_id TEXT NOT NULL,
            app_id TEXT NOT NULL,
            group_openid TEXT NOT NULL,
            inbound_msg_id TEXT NOT NULL,
            fingerprint JSONB NOT NULL,
            result_code TEXT NOT NULL,
            game_id TEXT,
            state_revision INTEGER,
            turn_seq INTEGER,
            reply_projection JSONB NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_roulette_command_receipts_pkey PRIMARY KEY (receipt_id),
            CONSTRAINT uq_komari_roulette_command_receipts_message
                UNIQUE (app_id, group_openid, inbound_msg_id),
            CONSTRAINT ck_komari_roulette_command_receipts_revision
                CHECK (state_revision IS NULL OR state_revision >= 0),
            CONSTRAINT ck_komari_roulette_command_receipts_turn
                CHECK (turn_seq IS NULL OR turn_seq >= 0)
        )
        """,
        """
        CREATE TABLE komari_roulette_fulfillments (
            receipt_id TEXT NOT NULL,
            state TEXT NOT NULL DEFAULT 'NOT_STARTED',
            platform_message_id TEXT,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT komari_roulette_fulfillments_pkey PRIMARY KEY (receipt_id),
            CONSTRAINT fk_komari_roulette_fulfillments_receipt
                FOREIGN KEY (receipt_id)
                REFERENCES komari_roulette_command_receipts(receipt_id)
                ON DELETE CASCADE,
            CONSTRAINT ck_komari_roulette_fulfillments_state
                CHECK (state IN ('NOT_STARTED', 'PENDING_CONFIRMATION', 'DELIVERED', 'NOT_DELIVERED')),
            CONSTRAINT ck_komari_roulette_fulfillments_platform_id
                CHECK (state <> 'DELIVERED' OR platform_message_id IS NOT NULL)
        )
        """,
        """
        CREATE TABLE komari_embedding_provider_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            request_connect_timeout_seconds DOUBLE PRECISION NOT NULL,
            request_read_timeout_seconds DOUBLE PRECISION NOT NULL,
            request_total_timeout_seconds DOUBLE PRECISION NOT NULL,
            request_retry_attempts INTEGER NOT NULL,
            request_retry_backoff_seconds DOUBLE PRECISION NOT NULL,
            response_max_bytes INTEGER NOT NULL,
            CONSTRAINT komari_embedding_provider_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_group_history_summary_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            summary_enabled BOOLEAN NOT NULL,
            redis_db INTEGER NOT NULL,
            summary_lock_ttl_seconds INTEGER NOT NULL,
            history_min_coverage_ratio DOUBLE PRECISION NOT NULL,
            min_summary_count INTEGER NOT NULL,
            max_summary_count INTEGER NOT NULL,
            fetch_batch_size INTEGER NOT NULL,
            summary_default_count INTEGER NOT NULL,
            summary_planning_round_limit INTEGER NOT NULL,
            summary_tool_scan_limit INTEGER NOT NULL,
            layout_params JSONB NOT NULL,
            CONSTRAINT komari_group_history_summary_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_custom_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            knowledge_proposals_enabled BOOLEAN NOT NULL,
            required_votes INTEGER NOT NULL,
            vote_emoji_id VARCHAR NOT NULL,
            proposal_expire_hours INTEGER NOT NULL,
            list_chunk_size INTEGER NOT NULL,
            max_proposals_per_user INTEGER NOT NULL,
            redis_db INTEGER NOT NULL,
            CONSTRAINT komari_custom_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_decision_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            bot_aliases JSONB NOT NULL,
            jev_base_url VARCHAR NOT NULL,
            jev_api_key VARCHAR NOT NULL,
            jev_model VARCHAR NOT NULL,
            jev_http_timeout_seconds DOUBLE PRECISION NOT NULL,
            jev_request_timeout_seconds DOUBLE PRECISION NOT NULL,
            max_concurrent_decisions INTEGER NOT NULL,
            max_queued_messages_per_group INTEGER NOT NULL,
            queue_timeout_seconds DOUBLE PRECISION NOT NULL,
            reference_timeout_seconds DOUBLE PRECISION NOT NULL,
            optional_reply_probability DOUBLE PRECISION NOT NULL,
            decision_log_retention_days INTEGER NOT NULL,
            CONSTRAINT komari_decision_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_help_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            help_enabled BOOLEAN NOT NULL,
            similarity_threshold DOUBLE PRECISION NOT NULL,
            layer1_limit INTEGER NOT NULL,
            layer2_limit INTEGER NOT NULL,
            total_limit INTEGER NOT NULL,
            default_result_limit INTEGER NOT NULL,
            max_reply_result_count INTEGER NOT NULL,
            query_rewrite_rules JSONB NOT NULL,
            auto_scan_on_startup BOOLEAN NOT NULL,
            disabled_auto_help_plugins JSONB NOT NULL,
            show_category_emoji BOOLEAN NOT NULL,
            max_content_preview_length INTEGER NOT NULL,
            CONSTRAINT komari_help_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_knowledge_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            knowledge_enabled BOOLEAN NOT NULL,
            similarity_threshold DOUBLE PRECISION NOT NULL,
            query_rewrite_rules JSONB NOT NULL,
            layer1_limit INTEGER NOT NULL,
            layer2_limit INTEGER NOT NULL,
            total_limit INTEGER NOT NULL,
            CONSTRAINT komari_knowledge_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_memory_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            hindsight_base_url VARCHAR NOT NULL DEFAULT ''::character varying,
            hindsight_api_key VARCHAR NOT NULL DEFAULT ''::character varying,
            hindsight_bank_id VARCHAR NOT NULL DEFAULT ''::character varying,
            hindsight_request_timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 10.0,
            hindsight_recovery_interval_seconds DOUBLE PRECISION NOT NULL DEFAULT 30.0,
            CONSTRAINT komari_memory_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_search_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            search_provider VARCHAR(16) NOT NULL,
            search_api_key VARCHAR NOT NULL,
            search_enabled BOOLEAN NOT NULL,
            max_results INTEGER NOT NULL,
            result_content_limit INTEGER NOT NULL,
            search_timeout_seconds DOUBLE PRECISION NOT NULL,
            fetch_enabled BOOLEAN NOT NULL,
            fetch_max_urls INTEGER NOT NULL,
            fetch_content_limit INTEGER NOT NULL,
            fetch_timeout_seconds DOUBLE PRECISION NOT NULL,
            tavily_search_depth VARCHAR(16) NOT NULL,
            tavily_include_answer BOOLEAN NOT NULL,
            exa_search_type VARCHAR(16) NOT NULL,
            exa_fetch_format VARCHAR(16) NOT NULL,
            circuit_breaker_failure_threshold INTEGER NOT NULL,
            circuit_breaker_recovery_seconds DOUBLE PRECISION NOT NULL,
            CONSTRAINT komari_search_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_sentry_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            sentry_enabled BOOLEAN NOT NULL,
            dsn VARCHAR NOT NULL,
            environment VARCHAR NOT NULL,
            release VARCHAR NOT NULL,
            debug BOOLEAN NOT NULL,
            error_sample_rate DOUBLE PRECISION NOT NULL,
            traces_sample_rate DOUBLE PRECISION NOT NULL,
            profiles_sample_rate DOUBLE PRECISION NOT NULL,
            attach_stacktrace BOOLEAN NOT NULL,
            send_default_pii BOOLEAN NOT NULL,
            max_breadcrumbs INTEGER NOT NULL,
            shutdown_timeout DOUBLE PRECISION NOT NULL,
            breadcrumb_level VARCHAR NOT NULL,
            sentry_logs_level VARCHAR NOT NULL,
            event_level VARCHAR NOT NULL,
            CONSTRAINT komari_sentry_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_sr_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            sr_enabled BOOLEAN NOT NULL,
            sr_list JSONB NOT NULL,
            list_chunk_size INTEGER NOT NULL,
            redis_db INTEGER NOT NULL,
            CONSTRAINT komari_sr_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_user_data_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            initial_favorability INTEGER NOT NULL,
            max_favorability_delta_per_reply INTEGER NOT NULL,
            CONSTRAINT komari_user_data_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_chat_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            proactive_enabled BOOLEAN NOT NULL,
            proactive_cooldown INTEGER NOT NULL,
            proactive_max_per_hour INTEGER NOT NULL,
            proactive_reservation_ttl_seconds INTEGER NOT NULL,
            reply_fulfillment_worker_interval_seconds INTEGER NOT NULL,
            reply_fulfillment_batch_size INTEGER NOT NULL,
            reply_fulfillment_lease_seconds INTEGER NOT NULL,
            reply_fulfillment_max_attempts INTEGER NOT NULL,
            reply_fulfillment_retry_base_seconds INTEGER NOT NULL,
            reply_fulfillment_tombstone_retention_days INTEGER NOT NULL,
            reply_fulfillment_freshness_seconds INTEGER NOT NULL DEFAULT 120,
            reply_fulfillment_retry_max_seconds INTEGER NOT NULL DEFAULT 3600,
            agent_max_rounds INTEGER NOT NULL DEFAULT 10,
            agent_max_tool_calls_per_round INTEGER NOT NULL DEFAULT 4,
            agent_max_total_tool_calls INTEGER NOT NULL DEFAULT 20,
            vision_image_download_max_count INTEGER NOT NULL DEFAULT 4,
            vision_image_download_max_bytes INTEGER NOT NULL DEFAULT 8388608,
            vision_image_download_total_max_bytes INTEGER NOT NULL DEFAULT 20971520,
            vision_image_download_max_pixels INTEGER NOT NULL DEFAULT 40000000,
            vision_image_download_concurrency INTEGER NOT NULL DEFAULT 2,
            vision_image_download_connect_timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 5.0,
            vision_image_download_read_timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 30.0,
            vision_image_download_total_timeout_seconds DOUBLE PRECISION NOT NULL DEFAULT 45.0,
            chat_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            knowledge_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            knowledge_limit INTEGER NOT NULL DEFAULT 3,
            context_messages_limit INTEGER NOT NULL DEFAULT 10,
            context_max_utf8_bytes INTEGER NOT NULL DEFAULT 24000,
            context_max_estimated_tokens INTEGER NOT NULL DEFAULT 6000,
            face_reaction_enabled BOOLEAN NOT NULL DEFAULT FALSE,
            face_reaction_id VARCHAR NOT NULL DEFAULT '76'::character varying,
            CONSTRAINT komari_chat_config_pkey PRIMARY KEY (id),
            CONSTRAINT ck_komari_chat_config_reply_fulfillment_freshness
                CHECK (reply_fulfillment_freshness_seconds >= 30 AND reply_fulfillment_freshness_seconds <= 300),
            CONSTRAINT ck_komari_chat_config_agent_budget CHECK (
                agent_max_tool_calls_per_round <= agent_max_total_tool_calls
                AND agent_max_total_tool_calls <= agent_max_rounds * agent_max_tool_calls_per_round
            ),
            CONSTRAINT ck_komari_chat_config_image_budget_bytes
                CHECK (vision_image_download_total_max_bytes >= vision_image_download_max_bytes),
            CONSTRAINT ck_komari_chat_config_image_budget_timeout
                CHECK (vision_image_download_total_timeout_seconds >= vision_image_download_connect_timeout_seconds)
        )
        """,
        """
        CREATE TABLE komari_group_admission_config (
            id INTEGER NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            policy JSONB NOT NULL,
            CONSTRAINT komari_group_admission_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_roulette_config (
            id SERIAL NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            roulette_enabled BOOLEAN NOT NULL,
            item_weight_magnifier INTEGER NOT NULL,
            item_weight_beer INTEGER NOT NULL,
            item_weight_burst INTEGER NOT NULL,
            item_weight_lock INTEGER NOT NULL,
            action_copy_pool JSONB NOT NULL,
            final_copy_pool JSONB NOT NULL,
            CONSTRAINT komari_roulette_config_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_prompt_komari_decision (
            id SERIAL NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            role_description TEXT NOT NULL,
            reply_eligibility_instruction TEXT NOT NULL,
            reply_eligibility_criteria_required TEXT NOT NULL,
            reply_eligibility_criteria_optional TEXT NOT NULL,
            reply_eligibility_criteria_silent TEXT NOT NULL,
            retention_purpose_instruction TEXT NOT NULL,
            retention_purpose_criteria_candidate TEXT NOT NULL,
            retention_purpose_criteria_noise TEXT NOT NULL,
            summary_request_instruction TEXT NOT NULL,
            summary_request_criteria_true TEXT NOT NULL,
            summary_request_criteria_false TEXT NOT NULL,
            CONSTRAINT komari_prompt_komari_decision_pkey PRIMARY KEY (id)
        )
        """,
        """
        CREATE TABLE komari_context_config (
            id SERIAL NOT NULL,
            revision INTEGER NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL,
            redis_db INTEGER NOT NULL,
            bot_nickname VARCHAR NOT NULL DEFAULT '小鞠知花'::character varying,
            error_notify_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            CONSTRAINT komari_context_config_pkey PRIMARY KEY (id)
        )
        """,
    ]
    return tuple(statements)


_DOWNGRADE_STATEMENTS: tuple[str, ...] = (
    "DROP TABLE komari_context_config",
    "DROP TABLE komari_prompt_komari_decision",
    "DROP TABLE komari_roulette_config",
    "DROP TABLE komari_group_admission_config",
    "DROP TABLE komari_chat_config",
    "DROP TABLE komari_user_data_config",
    "DROP TABLE komari_sr_config",
    "DROP TABLE komari_sentry_config",
    "DROP TABLE komari_search_config",
    "DROP TABLE komari_memory_config",
    "DROP TABLE komari_knowledge_config",
    "DROP TABLE komari_help_config",
    "DROP TABLE komari_decision_config",
    "DROP TABLE komari_custom_config",
    "DROP TABLE komari_group_history_summary_config",
    "DROP TABLE komari_embedding_provider_config",
    "DROP TABLE komari_roulette_fulfillments",
    "DROP TABLE komari_roulette_command_receipts",
    "DROP TABLE komari_roulette_leaderboard",
    "DROP TABLE komari_roulette_result_players",
    "DROP TABLE komari_roulette_results",
    "DROP TABLE komari_roulette_players",
    "DROP TABLE komari_roulette_games",
    "DROP TABLE komari_chat_reply_fulfillment_commitments",
    "DROP TABLE komari_chat_reply_fulfillments",
    "DROP TABLE komari_vector_index_state",
    "DROP TRIGGER IF EXISTS trigger_komari_help_index_version ON komari_help",
    "DROP TRIGGER IF EXISTS trigger_komari_knowledge_index_version ON komari_knowledge",
    "DROP FUNCTION IF EXISTS bump_komari_search_index_version()",
    "DROP TRIGGER IF EXISTS trigger_komari_help_updated_at ON komari_help",
    "DROP TRIGGER IF EXISTS trigger_komari_knowledge_updated_at ON komari_knowledge",
    "DROP FUNCTION IF EXISTS update_updated_at_column()",
    "DROP TABLE komari_search_index_versions",
    "DROP TABLE komari_help_scan_leases",
    "DROP TABLE komari_help",
    "DROP TABLE komari_knowledge",
    "DROP TABLE komari_decision_logs",
    "DROP TABLE komari_decision_dispatches",
    "DROP TABLE komari_decision_groups",
    "DROP TABLE komari_decision_scheduler",
    "DROP TABLE komari_decision_processes",
    "DROP TABLE komari_announcement_dispatches",
    "DROP TABLE komari_custom_proposals",
    "DROP TABLE user_favorability_adjustment_ledger",
    "DROP TABLE user_favorability",
    "DROP TABLE komari_character_binding_members",
    "DROP TABLE komari_character_binding_groups",
    "DROP TABLE komari_character_bindings",
    "DROP TABLE komari_user_ban_notification_outbox",
    "DROP TABLE komari_user_ban_cache_state",
    "DROP TABLE komari_user_bans",
    "DROP EXTENSION IF EXISTS vector",
)


def upgrade(name: str = "") -> None:
    if name:
        return

    dimension = _read_embedding_dimension()
    create_hnsw = dimension <= _PGVECTOR_VECTOR_HNSW_MAX_DIMENSIONS
    for statement in _build_upgrade_statements(dimension, create_hnsw=create_hnsw):
        op.execute(statement)

    bind = op.get_bind()
    bind.execute(
        text(
            "INSERT INTO komari_user_ban_cache_state (singleton_id, revision) "
            "VALUES (1, 1) ON CONFLICT (singleton_id) DO NOTHING"
        )
    )
    bind.execute(
        text(
            "INSERT INTO komari_search_index_versions (index_name, version) "
            "VALUES ('komari_knowledge', 0), ('komari_help', 0) "
            "ON CONFLICT (index_name) DO NOTHING"
        )
    )
    index_kind = "hnsw" if create_hnsw else "none"
    for table_name in ("komari_knowledge", "komari_help"):
        bind.execute(
            text(
                "INSERT INTO komari_vector_index_state ("
                "    table_name, embedding_model, embedding_dimension, index_kind, updated_at"
                ") VALUES (:table_name, '', :dimension, :index_kind, CURRENT_TIMESTAMP) "
                "ON CONFLICT (table_name) DO NOTHING"
            ),
            {
                "table_name": table_name,
                "dimension": dimension,
                "index_kind": index_kind,
            },
        )
    bind.execute(
        text(
            "INSERT INTO komari_group_admission_config (id, revision, updated_at, policy) "
            "VALUES (1, 1, NOW(), CAST(:policy AS JSONB)) "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"policy": _DEFAULT_ADMISSION_POLICY},
    )


def downgrade(name: str = "") -> None:
    if name:
        return

    for statement in _DOWNGRADE_STATEMENTS:
        op.execute(statement)
