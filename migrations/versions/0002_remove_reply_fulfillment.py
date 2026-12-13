"""退役回复履约 schema（ADR-0026 / TSK-229）。

迁移 ID: 0002
父迁移: 0001

ADR-0026 把平台发送改为同步两态尝试，送达后的三项承诺改为尽力而为，回复
履约的持久化父记录、子承诺与下游好感度幂等账本因此不再有运行时读写者。
本迁移删除以下 ``0001`` 创建、现已无人使用的对象：

- 表 ``komari_chat_reply_fulfillment_commitments``（子表，先删）
- 表 ``komari_chat_reply_fulfillments``（父表）
- 表 ``user_favorability_adjustment_ledger``
- ``komari_chat_config`` 上 8 个 ``reply_fulfillment_*`` 列
- CHECK 约束 ``ck_komari_chat_config_reply_fulfillment_freshness``

约定：

- 本文件自包含，不导入任何 ``komari_bot`` 运行时代码（与 ``0001`` 一致）。
- ``downgrade`` 逐字重建 ``0001`` 的三张表、六个索引、八个列（含原始
  ``NOT NULL`` / ``DEFAULT``）与 CHECK 约束，使 ``downgrade base`` 与
  ``0002 -> 0001 -> 0002`` 都能干净往返。
- 六个在 ``0001`` 中「无默认值且 NOT NULL」的列在重建时先带占位默认值，
  再立即 ``DROP DEFAULT``：这样既有行不会被 NOT NULL 拒绝，落地形态仍与
  ``0001`` 完全一致。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from alembic import op

if TYPE_CHECKING:
    from collections.abc import Sequence

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FULFILLMENT_CHECK_CONSTRAINT = "ck_komari_chat_config_reply_fulfillment_freshness"

#: ``komari_chat_config`` 上待删除的 8 个列（顺序与 ``0001`` 一致）。
FULFILLMENT_COLUMNS: tuple[str, ...] = (
    "reply_fulfillment_worker_interval_seconds",
    "reply_fulfillment_batch_size",
    "reply_fulfillment_lease_seconds",
    "reply_fulfillment_max_attempts",
    "reply_fulfillment_retry_base_seconds",
    "reply_fulfillment_retry_max_seconds",
    "reply_fulfillment_tombstone_retention_days",
    "reply_fulfillment_freshness_seconds",
)

#: 重建时带占位默认值、落地后立即清空默认值的六个列。
_COLUMNS_WITHOUT_ORIGINAL_DEFAULT: tuple[str, ...] = (
    "reply_fulfillment_worker_interval_seconds",
    "reply_fulfillment_batch_size",
    "reply_fulfillment_lease_seconds",
    "reply_fulfillment_max_attempts",
    "reply_fulfillment_retry_base_seconds",
    "reply_fulfillment_tombstone_retention_days",
)

_UPGRADE_STATEMENTS: tuple[str, ...] = (
    f"ALTER TABLE komari_chat_config DROP CONSTRAINT IF EXISTS {FULFILLMENT_CHECK_CONSTRAINT}",
    *(
        f"ALTER TABLE komari_chat_config DROP COLUMN IF EXISTS {column}"
        for column in FULFILLMENT_COLUMNS
    ),
    "DROP TABLE IF EXISTS komari_chat_reply_fulfillment_commitments",
    "DROP TABLE IF EXISTS komari_chat_reply_fulfillments",
    "DROP TABLE IF EXISTS user_favorability_adjustment_ledger",
)

_CREATE_LEDGER_TABLE = """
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
"""

_CREATE_FULFILLMENTS_TABLE = """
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
"""

_CREATE_COMMITMENTS_TABLE = """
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
"""

_CREATE_INDEX_STATEMENTS: tuple[str, ...] = (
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
)

_ADD_COLUMN_STATEMENTS: tuple[str, ...] = (
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_worker_interval_seconds INTEGER NOT NULL DEFAULT 5
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_batch_size INTEGER NOT NULL DEFAULT 20
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_lease_seconds INTEGER NOT NULL DEFAULT 120
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_max_attempts INTEGER NOT NULL DEFAULT 20
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_retry_base_seconds INTEGER NOT NULL DEFAULT 5
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_tombstone_retention_days INTEGER NOT NULL DEFAULT 30
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_retry_max_seconds INTEGER NOT NULL DEFAULT 3600
    """,
    """
    ALTER TABLE komari_chat_config
    ADD COLUMN reply_fulfillment_freshness_seconds INTEGER NOT NULL DEFAULT 120
    """,
    *(
        "ALTER TABLE komari_chat_config "
        f"ALTER COLUMN {column} DROP DEFAULT"
        for column in _COLUMNS_WITHOUT_ORIGINAL_DEFAULT
    ),
    f"""
    ALTER TABLE komari_chat_config
    ADD CONSTRAINT {FULFILLMENT_CHECK_CONSTRAINT}
        CHECK (reply_fulfillment_freshness_seconds >= 30
               AND reply_fulfillment_freshness_seconds <= 300)
    """,
)


def _build_downgrade_statements() -> tuple[str, ...]:
    return (
        _CREATE_LEDGER_TABLE,
        _CREATE_FULFILLMENTS_TABLE,
        *_CREATE_INDEX_STATEMENTS[:3],
        _CREATE_COMMITMENTS_TABLE,
        *_CREATE_INDEX_STATEMENTS[3:],
        *_ADD_COLUMN_STATEMENTS,
    )


def upgrade(name: str = "") -> None:
    if name:
        return

    for statement in _UPGRADE_STATEMENTS:
        op.execute(statement)


def downgrade(name: str = "") -> None:
    if name:
        return

    for statement in _build_downgrade_statements():
        op.execute(statement)
