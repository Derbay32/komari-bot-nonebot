"""
Komari Bot Embedding Provider。

提供统一的向量嵌入服务，支持 OpenAI 兼容在线 API 格式。
"""

from typing import Any

from nonebot import get_driver, logger
from nonebot.plugin import require

from komari_bot.config.embedding_config import (
    EmbeddingStartupConfig,
    ResolvedEmbeddingConfig,
    load_embedding_startup_config,
    merge_embedding_config,
)
from komari_bot.db.orm_config import is_orm_database_url_configured
from komari_bot.db.orm_connection import get_shared_orm_connection_pool

# 这些导入需要放在 require 之上或者按需加载以防止循环依赖
from .config_schema import DynamicConfigSchema
from .embedding_service import EmbeddingResponseValidationError, EmbeddingService
from .request_safety import (
    RemoteResponseDecodeError,
    RemoteResponseTooLargeError,
    RemoteServiceFailureKind,
    RemoteServiceRequestError,
    content_fingerprint,
)

try:
    driver = get_driver()
except ValueError:
    driver = None
    config_manager: Any | None = None
else:
    try:
        require("config_manager")
        from komari_bot.plugins import config_manager as config_manager_plugin

        config_manager = config_manager_plugin.get_config_manager(
            "embedding_provider", DynamicConfigSchema
        )
    except (ImportError, RuntimeError):
        config_manager = None


class ProviderState:
    def __init__(self) -> None:
        self.startup_config: EmbeddingStartupConfig | None = None
        self.embedding_service: EmbeddingService | None = None


# 全局状态实例
state = ProviderState()


async def _startup() -> None:
    """初始化服务。"""
    if config_manager is None:
        msg = "EmbeddingProvider 只能在 NoneBot 环境中自动初始化"
        raise RuntimeError(msg)

    startup_config = load_embedding_startup_config()
    tuning_config = await config_manager.get_async()

    # base URL 未标记 secret，与 api key 一并显式登记为 Sentry 敏感值
    from komari_bot.core.sentry_support import register_sensitive_value

    register_sensitive_value(startup_config.embedding_api_url)
    if startup_config.embedding_api_key:
        register_sensitive_value(startup_config.embedding_api_key)

    resolved = merge_embedding_config(startup_config, tuning_config)
    service = EmbeddingService(resolved)
    if is_orm_database_url_configured():
        from komari_bot.db.vector_sync import sync_managed_vector_tables

        try:
            await sync_managed_vector_tables(
                pool=get_shared_orm_connection_pool(),
                startup_config=startup_config,
                embedding_service=service,
                dry_run=False,
            )
        except Exception:
            await service.cleanup()
            raise

    state.startup_config = startup_config
    state.embedding_service = service

    logger.info("[EmbeddingProvider] 插件启动完成")


async def _shutdown() -> None:
    """清理服务。"""
    if state.embedding_service:
        await state.embedding_service.cleanup()
        state.embedding_service = None
    state.startup_config = None

    logger.info("[EmbeddingProvider] 插件已关闭")


if driver is not None and config_manager is not None:

    @driver.on_startup
    async def on_startup() -> None:
        await _startup()

    @driver.on_shutdown
    async def on_shutdown() -> None:
        await _shutdown()


# --- 公共 API ---


async def embed(text: str, instruction: str = "") -> list[float]:
    """生成单条文本嵌入。"""
    if state.embedding_service is None:
        raise RuntimeError("EmbeddingProvider 尚未初始化")  # noqa: TRY003
    return await state.embedding_service.embed(text, instruction=instruction)


async def embed_batch(texts: list[str], instruction: str = "") -> list[list[float]]:
    """批量生成文本嵌入。"""
    if state.embedding_service is None:
        raise RuntimeError("EmbeddingProvider 尚未初始化")  # noqa: TRY003
    return await state.embedding_service.embed_batch(texts, instruction=instruction)


async def create_standalone_embedding_service(label: str) -> EmbeddingService:
    """为独立运行模式构造 EmbeddingService（dotenv 连接 + PG/默认调优参数）。"""
    startup_config = load_embedding_startup_config()
    tuning_config = DynamicConfigSchema()
    try:
        from komari_bot.plugins.config_manager.storage import get_config_storage

        stored = await get_config_storage().fetch_async("embedding_provider")
        if stored is not None:
            tuning_config = DynamicConfigSchema.model_validate(stored.config_data)
    except Exception as exc:
        logger.warning(
            "[{}] embedding PG 调优配置读取失败: {}，使用默认网络参数",
            label,
            exc,
        )
    return EmbeddingService(merge_embedding_config(startup_config, tuning_config))


def is_embedding_ready() -> bool:
    """检查 embedding service 是否已初始化。"""
    return state.embedding_service is not None


def get_embedding_model() -> str:
    """获取当前生效的 embedding 模型名。"""
    if state.embedding_service is not None:
        return state.embedding_service.config.embedding_model
    if state.startup_config is not None:
        return state.startup_config.embedding_model
    return load_embedding_startup_config().embedding_model


def get_embedding_dimension() -> int:
    """获取当前生效的 embedding 维度配置。"""
    if state.embedding_service is not None:
        return int(state.embedding_service.config.embedding_dimension)
    if state.startup_config is not None:
        return int(state.startup_config.embedding_dimension)
    return int(load_embedding_startup_config().embedding_dimension)


__all__ = [
    "DynamicConfigSchema",
    "EmbeddingResponseValidationError",
    "EmbeddingService",
    "EmbeddingStartupConfig",
    "RemoteResponseDecodeError",
    "RemoteResponseTooLargeError",
    "RemoteServiceFailureKind",
    "RemoteServiceRequestError",
    "ResolvedEmbeddingConfig",
    "content_fingerprint",
    "create_standalone_embedding_service",
    "embed",
    "embed_batch",
    "get_embedding_dimension",
    "get_embedding_model",
    "is_embedding_ready",
    "load_embedding_startup_config",
    "merge_embedding_config",
]
