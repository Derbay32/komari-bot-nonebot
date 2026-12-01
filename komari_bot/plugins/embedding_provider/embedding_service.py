"""向后兼容导出：向量嵌入客户端已下沉至 ``komari_bot.llm.embedding_service``。"""

from komari_bot.llm.embedding_service import (
    EmbeddingConfigProtocol,
    EmbeddingResponseValidationError,
    EmbeddingService,
)

__all__ = [
    "EmbeddingConfigProtocol",
    "EmbeddingResponseValidationError",
    "EmbeddingService",
]
