"""Recursive traceback-canary coverage for native image failures."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib.util
import io
import os
import sys
import types
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment
from nonebot.adapters.onebot.v11.event import Reply, Sender
from PIL import Image, PngImagePlugin

from komari_bot.agent import AgentTaskError
from komari_bot.plugins.komari_chat.services.reply_context import ReplyContext
from tests.komari_chat.handler_test_support import (
    NullRecentContext,
    build_handler,
)
from tests.komari_chat.hindsight_recall_support import (
    FakeHindsightMemory,
    FakeRecallSession,
    recall_response,
)
from tests.komari_chat.test_native_image_transport import (
    _config,
    _context_config,
    _FakeDownloader,
    _image,
    _ImageHost,
    _service,
)

failure_module = import_module(
    "komari_bot.plugins.komari_chat.services.image_failure"
)
message_handler_module = import_module(
    "komari_bot.plugins.komari_chat.handlers.message_handler"
)

_URL = "https://evil.example.native/private/photo.png?token=supersecret#frag"
_URL_B = "https://evil2.example.native/private/second.png?token=anothersecret"
_RAW_BYTE_CANARY = "private-native-raw-bytes-canary-7e1c"


def _source_with_raw_byte_canary() -> bytes:
    """A real PNG carrying the raw-byte canary verbatim in its payload."""
    info = PngImagePlugin.PngInfo()
    info.add_text("canary", _RAW_BYTE_CANARY)
    buffer = io.BytesIO()
    Image.new("RGB", (2, 2), (10, 20, 30)).save(buffer, format="PNG", pnginfo=info)
    return buffer.getvalue()


_SOURCE = _source_with_raw_byte_canary()
_SOURCE_REPR = repr(_SOURCE)
_BASE64 = base64.b64encode(_SOURCE).decode("ascii")
_DATA_URI = f"data:image/png;base64,{_BASE64}"
_BODY = "private-native-body-canary-9d6a"
_VISION = "private-native-vision-canary-4c2f"


def _iter_komari_chat_frames(exc: BaseException) -> list[types.FrameType]:
    frames: list[types.FrameType] = []
    tb = exc.__traceback__
    while tb is not None:
        filename = (tb.tb_frame.f_code.co_filename or "").replace(os.sep, "/")
        if "komari_bot/plugins/komari_chat" in filename:
            frames.append(tb.tb_frame)
        tb = tb.tb_next
    return frames


def _render_frame_locals(frame: types.FrameType) -> str:
    """Bounded recursive projection of frame locals, including slots."""
    visited: set[int] = set()
    parts: list[str] = []

    def _render(value: object, depth: int) -> None:
        if depth > 6:
            parts.append("<depth>")
            return
        if value is None or isinstance(value, (bool, int, float, str, bytes)):
            parts.append(repr(value))
            return
        if isinstance(
            value,
            (
                types.FrameType,
                types.FunctionType,
                types.BuiltinFunctionType,
                types.MethodType,
                types.ModuleType,
                types.CodeType,
                types.CoroutineType,
                types.GeneratorType,
                type,
            ),
        ):
            parts.append(repr(value))
            return
        value_id = id(value)
        if value_id in visited:
            parts.append("<cycle>")
            return
        visited.add(value_id)
        try:
            if isinstance(value, dict):
                parts.append("{")
                for key, item in value.items():
                    parts.append(repr(key) + ":")
                    _render(item, depth + 1)
                parts.append("}")
            elif isinstance(value, (list, tuple, set, frozenset)):
                parts.append("[")
                for item in value:
                    _render(item, depth + 1)
                parts.append("]")
            elif dataclasses.is_dataclass(value) and not isinstance(value, type):
                parts.append(type(value).__name__ + "(")
                for field in dataclasses.fields(value):
                    try:
                        _render(getattr(value, field.name), depth + 1)
                    except Exception:
                        parts.append("<unreadable>")
                parts.append(")")
            elif hasattr(value, "__dict__"):
                parts.append(type(value).__name__ + "{")
                for key, item in vars(value).items():
                    parts.append(repr(key) + ":")
                    _render(item, depth + 1)
                parts.append("}")
            elif hasattr(value, "__slots__"):
                parts.append(type(value).__name__ + "{")
                for slot in getattr(value, "__slots__", []):
                    if isinstance(slot, str):
                        try:
                            _render(getattr(value, slot), depth + 1)
                        except Exception:
                            parts.append("<unreadable>")
                parts.append("}")
            else:
                parts.append(repr(value))
        finally:
            visited.discard(value_id)

    _render(frame.f_locals, 0)
    return "".join(parts)


def _assert_frames_safe(exc: BaseException) -> list[types.FrameType]:
    frames = _iter_komari_chat_frames(exc)
    assert frames
    for frame in frames:
        rendered = _render_frame_locals(frame)
        for canary in (
            _URL,
            _URL_B,
            _BASE64,
            _DATA_URI,
            _SOURCE_REPR,
            _RAW_BYTE_CANARY,
            _BODY,
            _VISION,
        ):
            assert canary not in rendered, (
                f"frame {frame.f_code.co_name} retained canary {canary[:24]!r}"
            )
    return frames


def _patch_no_store_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _recall(_self: FakeRecallSession, _query: str) -> object:
        return recall_response()

    monkeypatch.setattr(FakeRecallSession, "recall", _recall)


def _debug_handler(host: _ImageHost, downloader: Any) -> Any:
    return build_handler(
        redis=NullRecentContext(),
        hindsight_memory=FakeHindsightMemory(response=recall_response()),
        dsh_chat=_service(host, downloader),
    )


def _quote() -> ReplyContext:
    return ReplyContext(
        source_side="user",
        message_id="quoted-native",
        user_id="u-quoted",
        user_nickname="Quoted",
        text=_BODY,
        image_sources=(_URL,),
        image_count=1,
        has_visible_image=True,
    )


def _debug_call(handler: Any) -> Any:
    return handler.generate_debug_reply(
        group_id="g-native-trace",
        user_id="u-native-trace",
        user_nickname="Debug",
        content="native traceback",
        image_urls=[_URL_B],
        reply_context=_quote(),
        request_trace_id="debug-native-trace",
    )


def test_all_download_failure_and_debug_frames_have_no_canaries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        message_handler_module,
        "get_config",
        lambda: _config(),
    )
    monkeypatch.setattr(
        message_handler_module,
        "get_context_config",
        lambda: _context_config(),
    )
    _patch_no_store_recall(monkeypatch)
    downloader = _FakeDownloader({_URL: None, _URL_B: None})
    host = _ImageHost()
    handler = _debug_handler(host, downloader)

    with pytest.raises(failure_module.ImageUnderstandingFailureError) as excinfo:
        asyncio.run(_debug_call(handler))

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    frames = _assert_frames_safe(excinfo.value)
    wrapper = next(frame for frame in frames if frame.f_code.co_name == "_generate_reply_core")
    core = next(frame for frame in frames if frame.f_code.co_name == "_generate_reply_with_session")
    debug_frame = next(frame for frame in frames if frame.f_code.co_name == "generate_debug_reply")
    assert wrapper.f_locals.get("image_urls") is None
    assert wrapper.f_locals.get("reply_context") is None
    assert core.f_locals.get("image_urls") is None
    assert core.f_locals.get("reply_context") is None
    assert debug_frame.f_locals.get("image_urls") is None
    assert debug_frame.f_locals.get("reply_context") is None
    assert debug_frame.f_locals.get("refetched_context") is None


def _build_debug_event() -> Any:
    """原始入站群事件替身：自身字典携带当前图片 URL 与引用正文/图片 URL。"""
    reply = Reply.model_construct(
        time=1,
        message_type="group",
        message_id=321,
        real_id=321,
        sender=Sender.model_construct(user_id=42, nickname="引用用户", card=""),
        message=Message(
            [
                MessageSegment("text", {"text": _BODY}),
                MessageSegment("image", {"url": _URL}),
            ]
        ),
    )
    return SimpleNamespace(
        message=[{"type": "image", "data": {"url": _URL_B}}],
        original_message=[{"type": "image", "data": {"url": _URL_B}}],
        reply=reply,
        self_id=669293859,
        group_id="g-native-event",
        user_id="42",
        message_id="m-native-event",
        raw_message="native traceback",
    )


def _load_chat_entry_module() -> Any:
    """按 test_plugin_entry 模式独立加载聊天插件入口（避开 NoneBot 装载）。

    ``komari_chat/__init__.py`` 的路径形如包初始化文件，``spec_from_file_location``
    默认会把它当成独立包，使相对 import 派生出第二份 ``services`` 模块副本。
    显式取消 ``submodule_search_locations``，让 ``__package__`` 回到真实的
    ``komari_bot.plugins.komari_chat``，因此入口抛出的安全异常与生产类是
    同一个对象。
    """
    module_name = "komari_bot.plugins.komari_chat._trace_entry_under_test"
    module_path = (
        Path(__file__).resolve().parents[2]
        / "komari_bot"
        / "plugins"
        / "komari_chat"
        / "__init__.py"
    )
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    assert spec is not None
    assert spec.loader is not None
    spec.submodule_search_locations = None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _patch_service_favorability_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    monkeypatch.setattr(
        service_module,
        "_user_data_config",
        lambda: SimpleNamespace(max_favorability_delta_per_reply=3),
    )


@pytest.mark.parametrize("failure_kind", ["understanding", "transport"])
def test_debug_event_entry_scrubs_resolved_and_top_level_event(
    monkeypatch: pytest.MonkeyPatch,
    failure_kind: str,
) -> None:
    """事件驱动 debug 图片失败：递归 traceback 帧不得保留引用/事件载荷。

    顶层 ``komari_chat.generate_debug_reply`` 与 ``MessageHandler.generate_debug_reply``
    都必须重绑自身的载荷 locals（``event`` / ``resolved``），否则安全异常会把
    原始入站事件与被引用正文/图片 URL 带出 traceback（AGENTS.md §6）。
    """
    monkeypatch.setattr(
        message_handler_module,
        "get_config",
        lambda: _config(),
    )
    monkeypatch.setattr(
        message_handler_module,
        "get_context_config",
        lambda: _context_config(),
    )
    _patch_no_store_recall(monkeypatch)
    _patch_service_favorability_cap(monkeypatch)
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    if failure_kind == "understanding":
        downloader = _FakeDownloader({_URL: None, _URL_B: None})
        expected: type[BaseException] = failure_module.ImageUnderstandingFailureError
        host = _ImageHost()
    else:
        downloader = _FakeDownloader(
            {_URL: _image(_SOURCE), _URL_B: _image(_SOURCE)}
        )
        expected = service_module.ImageTransportTaskError
        host = _ImageHost(
            error=AgentTaskError("invalid_image_input", "unsafe transport body")
        )
    handler = _debug_handler(host, downloader)
    entry = _load_chat_entry_module()
    monkeypatch.setattr(entry, "_get_or_build_handler", lambda: handler)

    with pytest.raises(expected) as excinfo:
        asyncio.run(
            entry.generate_debug_reply(
                group_id="g-native-event",
                user_id="42",
                user_nickname="Debug",
                content="native traceback",
                bot=SimpleNamespace(self_id="669293859"),
                event=_build_debug_event(),
                request_trace_id="debug-native-event",
            )
        )

    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    frames = _assert_frames_safe(excinfo.value)
    debug_frames = [
        frame
        for frame in frames
        if frame.f_code.co_name == "generate_debug_reply"
    ]
    assert len(debug_frames) == 2, "顶层入口与处理器帧都必须出现在 traceback 中"
    for frame in debug_frames:
        assert frame.f_locals.get("event") is None
    handler_frame = next(
        frame
        for frame in debug_frames
        if "handlers/message_handler.py"
        in frame.f_code.co_filename.replace(os.sep, "/")
    )
    assert handler_frame.f_locals.get("resolved") is None
    assert handler_frame.f_locals.get("image_urls") is None
    assert handler_frame.f_locals.get("reply_context") is None


def test_terminal_provider_failure_and_projection_failure_frames_are_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        message_handler_module,
        "get_config",
        lambda: _config(),
    )
    monkeypatch.setattr(
        message_handler_module,
        "get_context_config",
        lambda: _context_config(),
    )
    monkeypatch.setattr(
        message_handler_module,
        "GroupTaskFailureNotifier",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("debug must not notify")),
    )
    _patch_no_store_recall(monkeypatch)
    downloader = _FakeDownloader(
        {_URL: _image(_SOURCE), _URL_B: _image(_SOURCE)}
    )
    service_module = import_module(
        "komari_bot.plugins.komari_chat.services.dsh_chat_service"
    )
    monkeypatch.setattr(
        service_module,
        "_user_data_config",
        lambda: type("Config", (), {"max_favorability_delta_per_reply": 3})(),
    )

    provider_host = _ImageHost(
        error=AgentTaskError("image_model_failed", "unsafe provider body")
    )
    with pytest.raises(failure_module.ImageUnderstandingFailureError) as excinfo:
        asyncio.run(_debug_call(_debug_handler(provider_host, downloader)))
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    _assert_frames_safe(excinfo.value)

    transport_host = _ImageHost(
        error=AgentTaskError("invalid_image_input", "unsafe transport body")
    )
    with pytest.raises(service_module.ImageTransportTaskError) as excinfo:
        asyncio.run(_debug_call(_debug_handler(transport_host, downloader)))
    assert excinfo.value.__cause__ is None
    assert excinfo.value.__context__ is None
    _assert_frames_safe(excinfo.value)

    projection_host = _ImageHost(
        error=AgentTaskError("image_input_failed", f"unsafe projection body {_VISION}")
    )
    with pytest.raises(failure_module.ImageUnderstandingFailureError) as projection:
        asyncio.run(_debug_call(_debug_handler(projection_host, downloader)))
    assert projection.value.__cause__ is None
    assert projection.value.__context__ is None
    _assert_frames_safe(projection.value)


def test_raw_byte_canaries_would_detect_a_leaked_payload_local() -> None:
    """Guard: a raw-byte local must be visible to the payload canaries."""

    def _leak(payload: bytes) -> None:
        _leaked = payload
        raise RuntimeError("leak")

    with pytest.raises(RuntimeError) as excinfo:
        _leak(_SOURCE)
    frames: list[types.FrameType] = []
    tb = excinfo.tb
    while tb is not None:
        frames.append(tb.tb_frame)
        tb = tb.tb_next
    leak_frame = next(frame for frame in frames if frame.f_code.co_name == "_leak")
    rendered = _render_frame_locals(leak_frame)
    assert _RAW_BYTE_CANARY in rendered
    assert _SOURCE_REPR in rendered
