"""EmbeddingProvider 启动配置、远程协议、超时、重试与日志边界测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import aiohttp
import nonebot.plugin
import pytest
from nonebot.config import Config
from pydantic import ValidationError

from komari_bot.config.embedding_config import (
    EMBEDDING_DIMENSION_MAX,
    EMBEDDING_DIMENSION_MIN,
    EmbeddingStartupConfig,
    ResolvedEmbeddingConfig,
    load_embedding_startup_config,
    merge_embedding_config,
)
from komari_bot.plugins.embedding_provider.config_schema import DynamicConfigSchema
from komari_bot.plugins.embedding_provider.embedding_service import (
    EmbeddingResponseValidationError,
    EmbeddingService,
)
from komari_bot.plugins.embedding_provider.request_safety import (
    RemoteResponseDecodeError,
    RemoteResponseTooLargeError,
    RemoteServiceRequestError,
    build_request_timeout,
    read_bounded_json_response,
    request_with_retry,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path


class _Session:
    closed = False

    async def close(self) -> None:
        self.closed = True


class _ChunkedContent:
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, _size: int) -> Any:
        for chunk in self._chunks:
            yield chunk


class _Response:
    def __init__(
        self,
        chunks: list[bytes],
        *,
        content_length: int | None = None,
    ) -> None:
        self.content = _ChunkedContent(chunks)
        self.content_length = content_length


class _LogCapture:
    def __init__(self) -> None:
        self.records: list[tuple[object, ...]] = []

    def _record(self, *args: object, **kwargs: object) -> None:
        self.records.append((*args, kwargs))

    debug = _record
    error = _record
    info = _record
    warning = _record

    def joined(self) -> str:
        return repr(self.records)


def _startup_config(**overrides: Any) -> EmbeddingStartupConfig:
    values: dict[str, Any] = {
        "embedding_model": "BAAI/bge-small-zh-v1.5",
        "embedding_api_url": "https://embedding.invalid/v1/embeddings",
        "embedding_dimension": 3,
        "embedding_api_key": "",
    }
    values.update(overrides)
    return EmbeddingStartupConfig(**values)


def _config(**overrides: Any) -> ResolvedEmbeddingConfig:
    startup_keys = {
        "embedding_model",
        "embedding_api_url",
        "embedding_dimension",
        "embedding_api_key",
    }
    startup_overrides = {k: v for k, v in overrides.items() if k in startup_keys}
    tuning_overrides = {
        "request_retry_attempts": 2,
        "request_retry_backoff_seconds": 0,
        **{k: v for k, v in overrides.items() if k not in startup_keys},
    }
    return merge_embedding_config(
        _startup_config(**startup_overrides),
        DynamicConfigSchema(**tuning_overrides),
    )


def _install_post_json(
    monkeypatch: pytest.MonkeyPatch,
    service: object,
    operation: Callable[..., Awaitable[object]],
) -> None:
    monkeypatch.setattr(service, "_post_json", operation)
    monkeypatch.setattr(service, "_http_session", cast("Any", _Session()))


def test_dynamic_config_schema_only_exposes_six_network_tuning_fields() -> None:
    expected = {
        "request_connect_timeout_seconds",
        "request_read_timeout_seconds",
        "request_total_timeout_seconds",
        "request_retry_attempts",
        "request_retry_backoff_seconds",
        "response_max_bytes",
    }
    assert set(DynamicConfigSchema().model_dump()) == expected


def test_rerank_symbols_and_module_are_retired() -> None:
    import komari_bot.plugins.embedding_provider as plugin_module

    for symbol in (
        "RerankService",
        "RerankResult",
        "RerankConfigurationError",
        "RerankResponseValidationError",
        "rerank",
        "is_rerank_enabled",
        "get_rerank_provider_fingerprint",
    ):
        assert not hasattr(plugin_module, symbol), symbol
        assert symbol not in plugin_module.__all__

    with pytest.raises(ModuleNotFoundError):
        __import__("komari_bot.plugins.embedding_provider.rerank_service")


def test_startup_config_loads_dotenv_and_env_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dotenv = tmp_path / ".env"
    secret = "sk-embed-secret-0123456789"
    dotenv.write_text(
        "EMBEDDING_MODEL=text-embedding-from-dotenv\n"
        "EMBEDDING_API_URL=https://api.example.com/v1/embeddings\n"
        "EMBEDDING_DIMENSION=1024\n"
        f"EMBEDDING_API_KEY={secret}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("EMBEDDING_MODEL", "text-embedding-from-env")
    driver = SimpleNamespace(config=Config(_env_file=dotenv))
    monkeypatch.setattr(nonebot.plugin, "get_driver", lambda: driver)

    config = load_embedding_startup_config()

    assert config.embedding_model == "text-embedding-from-env"
    assert config.embedding_api_url == "https://api.example.com/v1/embeddings"
    assert config.embedding_dimension == 1024
    assert config.embedding_api_key == secret
    assert secret not in repr(config)
    assert secret not in repr(merge_embedding_config(config, DynamicConfigSchema()))


@pytest.mark.parametrize(
    ("overrides", "secret_canary"),
    [
        ({"embedding_model": ""}, None),
        ({"embedding_model": "   "}, None),
        ({"embedding_api_url": ""}, None),
        ({"embedding_api_url": "ftp://embedding.invalid/v1/embeddings"}, None),
        ({"embedding_api_url": "https:///v1/embeddings"}, None),
        ({"embedding_api_url": "https://embedding.invalid/v1/emb eddings"}, None),
        ({"embedding_dimension": EMBEDDING_DIMENSION_MIN - 1}, None),
        ({"embedding_dimension": -1}, None),
        ({"embedding_dimension": EMBEDDING_DIMENSION_MAX + 1}, None),
        ({"embedding_dimension": True}, None),
        ({"embedding_dimension": ""}, None),
        (
            {
                "embedding_dimension": 0,
                "embedding_api_key": "canary-secret-never-echo",
            },
            "canary-secret-never-echo",
        ),
    ],
)
def test_startup_config_rejects_invalid_values(
    overrides: dict[str, Any],
    secret_canary: str | None,
) -> None:
    base: dict[str, Any] = {
        "embedding_model": "bge-m3",
        "embedding_api_url": "https://embedding.invalid/v1/embeddings",
        "embedding_dimension": 1024,
    }
    base.update(overrides)
    with pytest.raises(ValidationError) as exc_info:
        EmbeddingStartupConfig.model_validate(base)
    if secret_canary is not None:
        assert secret_canary not in str(exc_info.value)


def test_startup_config_requires_mandatory_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "EMBEDDING_MODEL",
        "EMBEDDING_API_URL",
        "EMBEDDING_DIMENSION",
        "EMBEDDING_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    empty_dotenv = tmp_path / ".env"
    empty_dotenv.write_text("", encoding="utf-8")

    with pytest.raises(ValidationError):
        load_embedding_startup_config(env_file=empty_dotenv)


def test_startup_config_allows_empty_api_key_in_standalone_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for var in (
        "EMBEDDING_MODEL",
        "EMBEDDING_API_URL",
        "EMBEDDING_DIMENSION",
        "EMBEDDING_API_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "EMBEDDING_MODEL=nomic-embed-text\n"
        "EMBEDDING_API_URL=http://127.0.0.1:11434/v1/embeddings\n"
        "EMBEDDING_DIMENSION=768\n",
        encoding="utf-8",
    )

    config = load_embedding_startup_config(env_file=dotenv)
    assert config.embedding_model == "nomic-embed-text"
    assert config.embedding_dimension == 768
    assert config.embedding_api_key == ""


def test_request_timeout_limits_connect_read_and_total() -> None:
    timeout = build_request_timeout(
        _config(
            request_connect_timeout_seconds=4.0,
            request_read_timeout_seconds=12.0,
            request_total_timeout_seconds=20.0,
        )
    )

    assert timeout.connect == 4.0
    assert timeout.sock_connect == 4.0
    assert timeout.sock_read == 12.0
    assert timeout.total == 20.0


@pytest.mark.asyncio
async def test_plugin_startup_uses_dotenv_and_pg_tuning_initialization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.plugins.embedding_provider as plugin_module

    class _Manager:
        def __init__(self) -> None:
            self.async_calls = 0

        def get(self) -> object:
            raise AssertionError

        async def get_async(self) -> DynamicConfigSchema:
            self.async_calls += 1
            return DynamicConfigSchema(request_connect_timeout_seconds=7.5)

    services: list[object] = []

    class _Service:
        def __init__(self, config: ResolvedEmbeddingConfig) -> None:
            self.config = config
            self.cleaned = False
            services.append(self)

        async def cleanup(self) -> None:
            self.cleaned = True

    manager = _Manager()
    monkeypatch.setattr(plugin_module, "config_manager", manager)
    monkeypatch.setattr(plugin_module, "EmbeddingService", _Service)
    monkeypatch.setattr(plugin_module, "is_orm_database_url_configured", lambda: False)
    monkeypatch.setattr(
        plugin_module,
        "load_embedding_startup_config",
        lambda: _startup_config(
            embedding_model="bge-m3",
            embedding_dimension=1024,
            embedding_api_key="sk-secret",
        ),
    )
    plugin_module.state.embedding_service = None
    plugin_module.state.startup_config = None

    try:
        await plugin_module._startup()

        assert manager.async_calls == 1
        assert len(services) == 1
        assert plugin_module.get_embedding_model() == "bge-m3"
        assert plugin_module.get_embedding_dimension() == 1024
        assert cast("Any", services[0]).config.request_connect_timeout_seconds == 7.5
    finally:
        await plugin_module._shutdown()

    assert cast("Any", services[0]).cleaned is True
    assert plugin_module.state.startup_config is None


@pytest.mark.asyncio
async def test_plugin_startup_fails_fast_when_dotenv_config_invalid(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.plugins.embedding_provider as plugin_module

    class _NeverCalledManager:
        async def get_async(self) -> DynamicConfigSchema:
            raise AssertionError("静态校验失败前不应读取数据库配置")

    for var in ("EMBEDDING_MODEL", "EMBEDDING_API_URL", "EMBEDDING_DIMENSION"):
        monkeypatch.delenv(var, raising=False)
    driver = SimpleNamespace(config=Config(_env_file=None))
    monkeypatch.setattr(nonebot.plugin, "get_driver", lambda: driver)
    monkeypatch.setattr(plugin_module, "config_manager", _NeverCalledManager())

    plugin_module.state.embedding_service = None
    plugin_module.state.startup_config = None
    with pytest.raises(ValidationError):
        await plugin_module._startup()


@pytest.mark.asyncio
async def test_bounded_json_reader_accepts_streamed_response() -> None:
    response = cast(
        "aiohttp.ClientResponse",
        _Response([b'{"data":', b"[1,2,3]}"], content_length=16),
    )

    payload = await read_bounded_json_response(response, max_bytes=32)

    assert payload == {"data": [1, 2, 3]}


@pytest.mark.asyncio
async def test_bounded_json_reader_rejects_declared_and_streamed_oversize() -> None:
    declared = cast(
        "aiohttp.ClientResponse",
        _Response([], content_length=33),
    )
    streamed = cast(
        "aiohttp.ClientResponse",
        _Response([b"12345678", b"9"], content_length=None),
    )

    with pytest.raises(RemoteResponseTooLargeError, match="字节上限"):
        await read_bounded_json_response(declared, max_bytes=32)
    with pytest.raises(RemoteResponseTooLargeError, match="字节上限"):
        await read_bounded_json_response(streamed, max_bytes=8)


@pytest.mark.asyncio
async def test_bounded_json_reader_rejects_invalid_json_without_echoing_body() -> None:
    canary = b"UPSTREAM-RESPONSE-CANARY"
    response = cast(
        "aiohttp.ClientResponse",
        _Response([canary], content_length=len(canary)),
    )

    with pytest.raises(RemoteResponseDecodeError) as exc_info:
        await read_bounded_json_response(response, max_bytes=128)

    assert canary.decode() not in str(exc_info.value)


@pytest.mark.asyncio
async def test_retry_chain_obeys_business_total_deadline() -> None:
    async def _slow_operation() -> object:
        await asyncio.sleep(1)
        return object()

    with pytest.raises(RemoteServiceRequestError, match="请求超时"):
        await request_with_retry(
            _slow_operation,
            service_name="embedding_api",
            request_hash="deadline-test",
            config=_config(request_total_timeout_seconds=0.1),
        )


def test_embedding_response_accepts_ordered_finite_vectors() -> None:
    vectors = EmbeddingService._validate_embedding_response(
        {
            "data": [
                {"index": 0, "embedding": [1, 2.5, 3]},
                {"index": 1, "embedding": [4.0, 5, 6]},
            ]
        },
        expected_count=2,
        expected_dimension=3,
    )

    assert vectors == [[1.0, 2.5, 3.0], [4.0, 5.0, 6.0]]


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        ({"data": []}, "数量不匹配"),
        (
            {
                "data": [
                    {"index": 1, "embedding": [1, 2, 3]},
                    {"index": 0, "embedding": [4, 5, 6]},
                ]
            },
            "按输入顺序",
        ),
        (
            {"data": [{"index": 0, "embedding": [1, 2]}]},
            "维度不匹配",
        ),
        (
            {"data": [{"index": 0, "embedding": [1, float("nan"), 3]}]},
            "有限数",
        ),
        (
            {"data": [{"index": 0, "embedding": [1, float("inf"), 3]}]},
            "有限数",
        ),
    ],
)
def test_embedding_response_rejects_protocol_mismatches(
    payload: object,
    reason: str,
) -> None:
    expected_count = 2 if reason == "按输入顺序" else 1
    with pytest.raises(EmbeddingResponseValidationError, match=reason):
        EmbeddingService._validate_embedding_response(
            payload,
            expected_count=expected_count,
            expected_dimension=3,
        )


@pytest.mark.asyncio
async def test_embedding_omits_authorization_header_when_api_key_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = EmbeddingService(_config(embedding_api_key=""))
    captured_headers: list[dict[str, str]] = []

    async def _post_json(*_args: object, **kwargs: object) -> object:
        captured_headers.append(cast("dict[str, str]", kwargs["headers"]))
        return {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}

    _install_post_json(monkeypatch, service, _post_json)

    result = await service.embed("测试输入")

    assert result == [0.1, 0.2, 0.3]
    assert captured_headers == [{}]


@pytest.mark.asyncio
async def test_embedding_retries_transient_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = EmbeddingService(_config())
    calls = 0

    async def _post_json(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise aiohttp.ServerTimeoutError
        return {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}

    _install_post_json(monkeypatch, service, _post_json)

    result = await service.embed("测试输入")

    assert calls == 2
    assert result == [0.1, 0.2, 0.3]


@pytest.mark.asyncio
async def test_embedding_does_not_retry_oversized_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = EmbeddingService(_config(request_retry_attempts=3))
    calls = 0

    async def _post_json(*_args: object, **_kwargs: object) -> object:
        nonlocal calls
        calls += 1
        raise RemoteResponseTooLargeError("远程响应超过字节上限")

    _install_post_json(monkeypatch, service, _post_json)

    with pytest.raises(RemoteServiceRequestError):
        await service.embed("测试输入")

    assert calls == 1


@pytest.mark.asyncio
async def test_embedding_instruction_fallback_is_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = EmbeddingService(_config())
    payloads: list[dict[str, object]] = []

    async def _post_json(*_args: object, **kwargs: object) -> object:
        payload = cast("dict[str, object]", kwargs["payload"])
        payloads.append(payload)
        if "instruction" in payload:
            raise aiohttp.ClientResponseError(
                request_info=cast("Any", None),
                history=(),
                status=422,
            )
        return {"data": [{"index": 0, "embedding": [0.1, 0.2, 0.3]}]}

    _install_post_json(monkeypatch, service, _post_json)

    result = await service.embed("测试输入", instruction="查询指令")

    assert result == [0.1, 0.2, 0.3]
    assert len(payloads) == 2
    assert "instruction" in payloads[0]
    assert "instruction" not in payloads[1]


@pytest.mark.asyncio
async def test_failure_logs_do_not_contain_embedding_input(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import komari_bot.plugins.embedding_provider.embedding_service as service_module
    import komari_bot.plugins.embedding_provider.request_safety as safety_module

    canary = "EMBEDDING-CANARY-DO-NOT-LOG"
    service = EmbeddingService(_config(request_retry_attempts=1))
    logs = _LogCapture()

    async def _post_json(*_args: object, **_kwargs: object) -> object:
        msg = f"上游异常包含 {canary}"
        raise RuntimeError(msg)

    _install_post_json(monkeypatch, service, _post_json)
    monkeypatch.setattr(service_module, "logger", logs)
    monkeypatch.setattr(safety_module, "logger", logs)

    with pytest.raises(RemoteServiceRequestError) as exc_info:
        await service.embed(canary)

    assert canary not in str(exc_info.value)
    assert canary not in logs.joined()
