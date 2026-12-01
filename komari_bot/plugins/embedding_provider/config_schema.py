"""Komari Bot Embedding Provider 动态配置 Schema。"""

from typing import ClassVar

from komari_bot.config.typed_config import Field, TypedConfigModel, typed_model_config


class DynamicConfigSchema(TypedConfigModel, table=True):
    """Embedding Provider 网络传输调优配置 Schema。"""

    plugin_name: ClassVar[str] = "embedding_provider"
    __tablename__ = "komari_embedding_provider_config"

    model_config = typed_model_config(
        json_schema_extra={"default_apply_mode": "restart"},
    )

    request_connect_timeout_seconds: float = Field(
        default=5.0,
        ge=0.1,
        le=60.0,
        description="Embedding API 连接超时（秒）",
    )
    request_read_timeout_seconds: float = Field(
        default=30.0,
        ge=0.1,
        le=300.0,
        description="Embedding API 单次读取超时（秒）",
    )
    request_total_timeout_seconds: float = Field(
        default=45.0,
        ge=0.1,
        le=600.0,
        description="Embedding API 单次请求总超时（秒）",
    )
    request_retry_attempts: int = Field(
        default=2,
        ge=1,
        le=3,
        description="瞬时网络、限流和服务端故障的最大尝试次数",
    )
    request_retry_backoff_seconds: float = Field(
        default=0.25,
        ge=0.0,
        le=5.0,
        description="远程请求指数退避基准秒数",
    )
    response_max_bytes: int = Field(
        default=16 * 1024 * 1024,
        ge=1024,
        le=64 * 1024 * 1024,
        description="Embedding 响应解压后的最大字节数",
    )
