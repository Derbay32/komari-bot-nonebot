"""Embedding 模型身份与连接的 dotenv 启动配置及调优配置合并。"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import dotenv_values
from nonebot.config import Env
from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

EMBEDDING_DIMENSION_MIN = 1
EMBEDDING_DIMENSION_MAX = 16_000

_STARTUP_FIELD_KEYS = frozenset(
    {
        "embedding_model",
        "embedding_api_url",
        "embedding_dimension",
        "embedding_api_key",
    }
)


class EmbeddingStartupConfig(BaseModel):
    """Embedding 模型身份与连接启动配置（仅从 dotenv / 环境变量读取）。"""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    embedding_model: str = Field(
        ...,
        validation_alias=AliasChoices("embedding_model", "EMBEDDING_MODEL"),
        description="Embedding 模型名称",
    )
    embedding_api_url: str = Field(
        ...,
        validation_alias=AliasChoices("embedding_api_url", "EMBEDDING_API_URL"),
        description="Embedding OpenAI 兼容完整接口地址",
    )
    embedding_dimension: int = Field(
        ...,
        ge=EMBEDDING_DIMENSION_MIN,
        le=EMBEDDING_DIMENSION_MAX,
        validation_alias=AliasChoices("embedding_dimension", "EMBEDDING_DIMENSION"),
        description="向量维度（1..16000）",
    )
    embedding_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("embedding_api_key", "EMBEDDING_API_KEY"),
        description="Embedding API 密钥（选填）",
        repr=False,
        json_schema_extra={"secret": True},
    )

    @field_validator("embedding_model")
    @classmethod
    def _validate_embedding_model(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            msg = "EMBEDDING_MODEL 不能为空"
            raise ValueError(msg)
        return normalized

    @field_validator("embedding_api_url")
    @classmethod
    def _validate_embedding_api_url(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            msg = "EMBEDDING_API_URL 不能为空"
            raise ValueError(msg)
        if any(char.isspace() for char in normalized):
            msg = "EMBEDDING_API_URL 不能包含空白字符"
            raise ValueError(msg)
        parsed = urlsplit(normalized)
        if (
            parsed.scheme.lower() not in {"http", "https"}
            or not parsed.netloc
            or not parsed.hostname
        ):
            msg = "EMBEDDING_API_URL 必须是合法的 HTTP/HTTPS 完整地址"
            raise ValueError(msg)
        return normalized

    @field_validator("embedding_dimension", mode="before")
    @classmethod
    def _validate_embedding_dimension(cls, value: object) -> object:
        if isinstance(value, bool):
            msg = "EMBEDDING_DIMENSION 必须是整数，不能是布尔值"
            raise ValueError(msg)  # noqa: TRY004 Pydantic validator 仅把 ValueError 转为 ValidationError
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                msg = "EMBEDDING_DIMENSION 不能为空"
                raise ValueError(msg)
            return stripped
        return value

    @field_validator("embedding_api_key", mode="before")
    @classmethod
    def _normalize_embedding_api_key(cls, value: object) -> object:
        if value is None:
            return ""
        if isinstance(value, str):
            return value.strip()
        return value


class EmbeddingTuningConfig(BaseModel):
    """Embedding 远程请求网络传输调优参数默认值与强校验快照。"""

    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)

    request_connect_timeout_seconds: float = Field(default=5.0, ge=0.1, le=60.0)
    request_read_timeout_seconds: float = Field(default=30.0, ge=0.1, le=300.0)
    request_total_timeout_seconds: float = Field(default=45.0, ge=0.1, le=600.0)
    request_retry_attempts: int = Field(default=2, ge=1, le=3)
    request_retry_backoff_seconds: float = Field(default=0.25, ge=0.0, le=5.0)
    response_max_bytes: int = Field(
        default=16 * 1024 * 1024,
        ge=1024,
        le=64 * 1024 * 1024,
    )


class ResolvedEmbeddingConfig(BaseModel):
    """合并 dotenv 连接身份与 PostgreSQL 网络调优参数后的运行时配置。"""

    model_config = ConfigDict(frozen=True, hide_input_in_errors=True)

    embedding_model: str
    embedding_api_url: str
    embedding_dimension: int
    embedding_api_key: str = Field(
        default="",
        repr=False,
        json_schema_extra={"secret": True},
    )
    request_connect_timeout_seconds: float
    request_read_timeout_seconds: float
    request_total_timeout_seconds: float
    request_retry_attempts: int
    request_retry_backoff_seconds: float
    response_max_bytes: int


def merge_embedding_config(
    startup: EmbeddingStartupConfig,
    tuning: Any,
) -> ResolvedEmbeddingConfig:
    """把 dotenv 启动配置与 PostgreSQL 网络调优配置合并为不可变运行时配置。"""
    return ResolvedEmbeddingConfig(
        embedding_model=startup.embedding_model,
        embedding_api_url=startup.embedding_api_url,
        embedding_dimension=startup.embedding_dimension,
        embedding_api_key=startup.embedding_api_key,
        request_connect_timeout_seconds=float(tuning.request_connect_timeout_seconds),
        request_read_timeout_seconds=float(tuning.request_read_timeout_seconds),
        request_total_timeout_seconds=float(tuning.request_total_timeout_seconds),
        request_retry_attempts=int(tuning.request_retry_attempts),
        request_retry_backoff_seconds=float(tuning.request_retry_backoff_seconds),
        response_max_bytes=int(tuning.response_max_bytes),
    )


def _load_standalone_startup_values(
    env_file: Path | str | None,
) -> dict[str, object]:
    values: dict[str, object] = {}
    if env_file is not None:
        env_paths: tuple[Path, ...] = (Path(env_file),)
    else:
        environment = Env().environment
        env_paths = (Path(".env"), Path(f".env.{environment}"))

    for path in env_paths:
        if not path.is_file():
            continue
        parsed = dotenv_values(path)
        for key, raw_value in parsed.items():
            normalized_key = key.lower()
            if normalized_key not in _STARTUP_FIELD_KEYS:
                continue
            if raw_value is None:
                if normalized_key == "embedding_api_key":
                    values[normalized_key] = ""
                continue
            values[normalized_key] = raw_value

    for key, raw_value in os.environ.items():
        normalized_key = key.lower()
        if normalized_key in _STARTUP_FIELD_KEYS:
            values[normalized_key] = raw_value

    return values


def load_embedding_startup_config(
    *,
    env_file: Path | str | None = None,
) -> EmbeddingStartupConfig:
    """加载并强校验 Embedding dotenv/环境变量启动配置。

    NoneBot 运行时优先走 ``nonebot.get_plugin_config``；独立脚本或未初始化
    Driver 时直接读取 dotenv 与环境变量（环境变量覆盖 dotenv）。
    """
    if env_file is None:
        try:
            import nonebot
        except ImportError:
            pass
        else:
            try:
                return nonebot.get_plugin_config(EmbeddingStartupConfig)
            except ValidationError:
                raise
            except ValueError:
                pass

    values = _load_standalone_startup_values(env_file)
    return EmbeddingStartupConfig.model_validate(values)


async def load_embedding_tuning_from_connection(conn: Any) -> EmbeddingTuningConfig:
    """从既有数据库连接读取 6 项 Embedding 网络调优参数，缺失时回退默认值。"""
    table_exists = bool(
        await conn.fetchval(
            "SELECT to_regclass('komari_embedding_provider_config') IS NOT NULL"
        )
    )
    if not table_exists:
        return EmbeddingTuningConfig()
    row = await conn.fetchrow(
        """
        SELECT
            request_connect_timeout_seconds,
            request_read_timeout_seconds,
            request_total_timeout_seconds,
            request_retry_attempts,
            request_retry_backoff_seconds,
            response_max_bytes
        FROM komari_embedding_provider_config
        WHERE id = 1
        """
    )
    if row is None:
        return EmbeddingTuningConfig()
    return EmbeddingTuningConfig.model_validate(dict(row))


async def load_embedding_tuning_from_pool(
    pool: Any | None,
    *,
    label: str = "EmbeddingConfig",
) -> EmbeddingTuningConfig:
    """通过连接池异步读取 6 项网络调优参数；池不可用或查询失败时回退默认值。"""
    if pool is None:
        return EmbeddingTuningConfig()
    try:
        async with pool.acquire() as conn:
            return await load_embedding_tuning_from_connection(conn)
    except Exception as exc:
        from nonebot import logger

        logger.warning(
            "[{}] embedding PG 调优配置读取失败: {}，使用默认网络参数",
            label,
            exc,
        )
        return EmbeddingTuningConfig()


__all__ = [
    "EMBEDDING_DIMENSION_MAX",
    "EMBEDDING_DIMENSION_MIN",
    "EmbeddingStartupConfig",
    "EmbeddingTuningConfig",
    "ResolvedEmbeddingConfig",
    "load_embedding_startup_config",
    "load_embedding_tuning_from_connection",
    "load_embedding_tuning_from_pool",
    "merge_embedding_config",
]
