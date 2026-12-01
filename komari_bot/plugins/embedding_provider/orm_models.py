"""embedding_provider 托管向量状态表的 SQLModel 模型定义。

本模块是无副作用的纯模型模块，只导入 SQLModel/SQLAlchemy，供 Alembic
迁移环境通过 ``load_all_plugin_orm_models`` 发现并校验元数据零漂移。
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar

from sqlalchemy import CheckConstraint, Column, DateTime, Integer, Table, Text, text
from sqlmodel import Field, SQLModel


def _utcnow() -> datetime:
    """返回带时区的当前时间（ORM 构造默认值用）。"""
    return datetime.now(UTC)


class _VectorStateModelBase(SQLModel):
    """非表基类：为 ``__tablename__`` 与 ``__table__`` 提供类型声明。"""

    __tablename__: ClassVar[str]  # pyright: ignore[reportIncompatibleVariableOverride]
    __table__: ClassVar[Table]


class VectorIndexStateRow(_VectorStateModelBase, table=True):
    """托管向量表当前已落地的模型、维度与索引状态记录。"""

    __tablename__ = "komari_vector_index_state"

    table_name: str = Field(
        sa_column=Column(Text, primary_key=True, nullable=False),
    )
    embedding_model: str = Field(
        default="",
        sa_column=Column(
            Text,
            nullable=False,
            server_default=text("''"),
        ),
    )
    embedding_dimension: int = Field(
        sa_column=Column(Integer, nullable=False),
    )
    index_kind: str = Field(
        default="none",
        sa_column=Column(
            Text,
            nullable=False,
            server_default=text("'none'"),
        ),
    )
    updated_at: datetime = Field(
        default_factory=_utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            nullable=False,
            server_default=text("CURRENT_TIMESTAMP"),
        ),
    )

    __table_args__ = (
        CheckConstraint(
            "embedding_dimension >= 1 AND embedding_dimension <= 16000",
            name="komari_vector_index_state_embedding_dimension_check",
        ),
        CheckConstraint(
            "index_kind IN ('hnsw', 'diskann', 'none')",
            name="komari_vector_index_state_index_kind_check",
        ),
    )


__all__ = ["VectorIndexStateRow"]
