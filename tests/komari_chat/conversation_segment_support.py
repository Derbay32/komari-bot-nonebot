"""TSK-223 支持件：脚本语义级 Redis 替身与 Hindsight 传输替身。

``LuaSemanticRedis`` 是「最外围 Redis 协议层」的替身：只实现
``execute_command("EVAL", ...)``，并按 ``-- komari_memory_segment`` 行首标记
复刻 ``conversation_segment_store._SEGMENT_SCRIPT`` 的行为语义（键布局、
原子性、FIFO 裁剪、CAS 弹出/退避、清空）。脚本本体的真实 Redis 等价性由
``test_conversation_segment_redis_gated.py`` 在 ``KOMARI_TEST_REDIS_URL`` 门控
下验收；缓冲区逻辑与渲染逻辑本身在测试中一律使用真实实现。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

from hindsight_client import RecallResponse
from hindsight_client_api.exceptions import NotFoundException
from hindsight_client_api.models.retain_response import RetainResponse

from komari_bot.plugins.komari_memory.services import hindsight_service
from komari_bot.plugins.komari_memory.services.hindsight_service import (
    HindsightMemoryService,
)

if TYPE_CHECKING:
    from collections.abc import Callable

SEGMENT_SCRIPT_MARKER = "-- komari_memory_segment"
BANK_ID = "shared-bank-1"
TARGET_FINGERPRINT = "a" * 64


def _num(value: float) -> str:
    """与生产侧相同的定长浮点文本，便于哈希字段比较。"""
    return format(float(value), ".6f")


class LuaSemanticRedis:
    """In-memory Redis that executes the segment script semantics in Python."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.script_ops: list[str] = []

    @property
    def keys(self) -> set[str]:
        return (
            set(self.lists)
            | set(self.hashes)
            | set(self.sets)
            | set(self.zsets)
            | set(self.strings)
            | set(self.ttls)
        )

    async def execute_command(self, command: str, *args: object) -> object:
        assert command == "EVAL", command
        script = str(args[0])
        assert SEGMENT_SCRIPT_MARKER in script, "未模拟的 Lua 脚本"
        key_count = int(cast("int | str", args[1]))
        rest = list(args[2:])
        keys = [str(item) for item in rest[:key_count]]
        argv = [str(item) for item in rest[key_count:]]
        assert len(keys) == 7, "片段脚本固定七个键"
        active, meta, seen, active_index, sealed, sealed_index, seq = keys
        op = argv[0]
        group = argv[1]
        self.script_ops.append(op)
        handlers: dict[str, Callable[[], object]] = {
            "append": lambda: self._append(
                (active, meta, seen, active_index, sealed, sealed_index, seq),
                group,
                argv,
            ),
            "seal": lambda: self._seal(
                (active, meta, seen, active_index, sealed, sealed_index, seq),
                group,
                argv,
            ),
            "head": lambda: self._head(sealed, sealed_index, group),
            "pop": lambda: self._pop(sealed, sealed_index, group, argv),
            "defer": lambda: self._defer(sealed, sealed_index, group, argv),
            "purge": lambda: self._purge(
                (active, meta, seen, sealed, seq), (active_index, sealed_index), group
            ),
            "active": lambda: list(self.lists.get(active, [])),
            "queue_length": lambda: len(self.lists.get(sealed, [])),
            "active_groups": lambda: list(self.sets.get(active_index, set())),
            "sealed_groups": lambda: list(self.sets.get(sealed_index, set())),
        }
        handler = handlers.get(op)
        assert handler is not None, f"未模拟的片段操作: {op}"
        return handler()

    # -- primitive emulation -------------------------------------------------

    def _touch(self, key: str) -> None:
        self.ttls.setdefault(key, 0)

    def _delete(self, key: str) -> None:
        self.lists.pop(key, None)
        self.hashes.pop(key, None)
        self.sets.pop(key, None)
        self.zsets.pop(key, None)
        self.strings.pop(key, None)
        self.ttls.pop(key, None)

    def _sadd(self, key: str, member: str) -> int:
        bucket = self.sets.setdefault(key, set())
        if member in bucket:
            return 0
        bucket.add(member)
        self._touch(key)
        return 1

    def _srem(self, key: str, member: str) -> int:
        bucket = self.sets.get(key)
        if bucket is None or member not in bucket:
            return 0
        bucket.discard(member)
        if not bucket:
            self.sets.pop(key, None)
        return 1

    def _hset(self, key: str, field_name: str, value: int | str) -> None:
        self.hashes.setdefault(key, {})[field_name] = str(value)
        self._touch(key)

    def _hget(self, key: str, field_name: str) -> str | None:
        return self.hashes.get(key, {}).get(field_name)

    def _incr(self, key: str) -> int:
        value = int(self.strings.get(key, "0")) + 1
        self.strings[key] = str(value)
        self._touch(key)
        return value

    def _zadd(self, key: str, score: float, member: str) -> int:
        bucket = self.zsets.setdefault(key, {})
        existed = member in bucket
        bucket[member] = float(score)
        self._touch(key)
        return 0 if existed else 1

    def _zscore(self, key: str, member: str) -> float | None:
        return self.zsets.get(key, {}).get(member)

    @staticmethod
    def _score_bound(raw: str) -> float:
        if raw in {"-inf", "+inf", "inf"}:
            return float(raw.replace("inf", "Infinity"))
        return float(raw.removeprefix("("))

    def _zremrangebyscore(self, key: str, minimum: str, maximum: str) -> int:
        bucket = self.zsets.get(key)
        if not bucket:
            return 0
        low = self._score_bound(minimum)
        high = self._score_bound(maximum)
        low_inclusive = not minimum.startswith("(")
        high_inclusive = not maximum.startswith("(")
        expired = [
            member
            for member, score in bucket.items()
            if (score >= low if low_inclusive else score > low)
            and (score <= high if high_inclusive else score < high)
        ]
        for member in expired:
            bucket.pop(member, None)
        if not bucket:
            self.zsets.pop(key, None)
        return len(expired)

    def _expire(self, key: str, seconds: int) -> None:
        self.ttls[key] = seconds

    # -- script semantics ---------------------------------------------------

    def _prune_seen(self, seen: str, now: float, retention: int) -> None:
        """与 Lua ``prune_seen`` 等价：保留期内成员留下，其余原子裁剪。"""
        self._zremrangebyscore(seen, "-inf", f"({now - retention}")
        self._expire(seen, retention)

    def _seal_window(
        self,
        *,
        group: str,
        active: str,
        meta: str,
        seen: str,
        active_index: str,
        sealed: str,
        sealed_index: str,
        seq: str,
        now: str,
        max_sealed: int,
        retention: int,
    ) -> int:
        if int(self._hget(meta, "count") or "0") <= 0:
            self._delete(active)
            self._delete(meta)
            self._srem(active_index, group)
            return 0
        self._prune_seen(seen, float(now), retention)
        entries = list(self.lists.get(active, []))
        segment_id = f"{group}:{self._incr(seq)}"
        payload = (
            '{"segment_id":"'
            + segment_id
            + '","sealed_at":'
            + now
            + ',"next_attempt_at":'
            + now
            + ',"attempt_count":0,"entries":['
            + ",".join(entries)
            + "]}"
        )
        self.lists.setdefault(sealed, []).append(payload)
        self._touch(sealed)
        overflow = len(self.lists[sealed]) - max_sealed
        if overflow > 0:
            del self.lists[sealed][:overflow]
        self._expire(sealed, retention)
        self._sadd(sealed_index, group)
        self._delete(active)
        self._delete(meta)
        self._srem(active_index, group)
        return 1

    def _append(
        self,
        keys: tuple[str, str, str, str, str, str, str],
        group: str,
        argv: list[str],
    ) -> list[int]:
        active, meta, seen, active_index, sealed, sealed_index, seq = keys
        entry, line_bytes, event_key = argv[2:5]
        now = float(argv[5])
        max_entries = int(argv[6])
        max_bytes = int(argv[7])
        retention = int(argv[8])
        max_sealed = int(argv[9])
        if self._zscore(seen, event_key) is not None:
            return [0, 0, int(self._hget(meta, "count") or "0")]
        self._zadd(seen, now, event_key)
        self._prune_seen(seen, now, retention)
        count = int(self._hget(meta, "count") or "0")
        bytes_used = int(self._hget(meta, "bytes") or "0")
        sealed_now = 0
        if count > 0 and (bytes_used + int(line_bytes) + count) >= max_bytes:
            sealed_now = self._seal_window(
                group=group,
                active=active,
                meta=meta,
                seen=seen,
                active_index=active_index,
                sealed=sealed,
                sealed_index=sealed_index,
                seq=seq,
                now=argv[5],
                max_sealed=max_sealed,
                retention=retention,
            )
            count = 0
            bytes_used = 0
        if count == 0:
            self._hset(meta, "first_ts", _num(now))
            self._hset(meta, "last_ts", _num(now))
        else:
            last_ts = float(self._hget(meta, "last_ts") or "0")
            if now > last_ts:
                self._hset(meta, "last_ts", _num(now))
        self._hset(meta, "count", count + 1)
        self._hset(meta, "bytes", bytes_used + int(line_bytes))
        self.lists.setdefault(active, []).append(entry)
        self._sadd(active_index, group)
        self._expire(active, retention)
        self._expire(meta, retention)
        new_count = count + 1
        content_bytes = bytes_used + int(line_bytes) + new_count - 1
        if new_count >= max_entries or content_bytes >= max_bytes:
            sealed_now = self._seal_window(
                group=group,
                active=active,
                meta=meta,
                seen=seen,
                active_index=active_index,
                sealed=sealed,
                sealed_index=sealed_index,
                seq=seq,
                now=argv[5],
                max_sealed=max_sealed,
                retention=retention,
            )
        return [1, sealed_now, new_count]

    def _seal(
        self,
        keys: tuple[str, str, str, str, str, str, str],
        group: str,
        argv: list[str],
    ) -> int:
        active, meta, seen, active_index, sealed, sealed_index, seq = keys
        now = argv[2]
        max_sealed = int(argv[3])
        retention = int(argv[4])
        silence = float(argv[5])
        residence = float(argv[6])
        force = argv[7] == "1"
        count = int(self._hget(meta, "count") or "0")
        if count <= 0:
            self._delete(active)
            self._delete(meta)
            self._srem(active_index, group)
            return 0
        if not force:
            last_ts = float(self._hget(meta, "last_ts") or "0")
            first_ts = float(self._hget(meta, "first_ts") or "0")
            now_num = float(now)
            if (now_num - last_ts) < silence and (now_num - first_ts) < residence:
                return 0
        return self._seal_window(
            group=group,
            active=active,
            meta=meta,
            seen=seen,
            active_index=active_index,
            sealed=sealed,
            sealed_index=sealed_index,
            seq=seq,
            now=now,
            max_sealed=max_sealed,
            retention=retention,
        )

    def _head(self, sealed: str, sealed_index: str, group: str) -> str | None:
        queue = self.lists.get(sealed) or []
        if not queue:
            self._srem(sealed_index, group)
            return None
        return queue[0]

    def _pop(self, sealed: str, sealed_index: str, group: str, argv: list[str]) -> int:
        expected = argv[2]
        queue = self.lists.get(sealed) or []
        if not queue:
            self._srem(sealed_index, group)
            return 0
        if queue[0] != expected:
            return 0
        queue.pop(0)
        if not queue:
            self.lists.pop(sealed, None)
            self._srem(sealed_index, group)
        return 1

    def _defer(
        self, sealed: str, sealed_index: str, group: str, argv: list[str]
    ) -> int:
        expected = argv[2]
        queue = self.lists.get(sealed) or []
        if not queue:
            self._srem(sealed_index, group)
            return 0
        if queue[0] != expected:
            return 0
        queue[0] = argv[3]
        return 1

    def _purge(
        self,
        keys: tuple[str, str, str, str, str],
        indexes: tuple[str, str],
        group: str,
    ) -> int:
        for key in keys:
            self._delete(key)
        active_index, sealed_index = indexes
        self._srem(active_index, group)
        self._srem(sealed_index, group)
        return 1


@dataclass
class RetainBackend:
    """Observable Hindsight SDK transport double."""

    bank_id: str = BANK_ID
    version: str = "1.1.0"
    document: object | None = None
    retain_error: BaseException | None = None
    document_error: BaseException | None = None
    retain_handler: Callable[[dict[str, Any]], Any] | None = None
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    on_document: Callable[[], None] | None = None

    @property
    def retain_calls(self) -> list[dict[str, Any]]:
        return [payload for name, payload in self.calls if name == "retain"]


class FakeHindsightClient:
    """Minimal official-SDK surface used by ``HindsightMemoryService``."""

    def __init__(self, backend: RetainBackend) -> None:
        self.backend = backend
        self.closed = 0

    async def aget_version(self) -> object:
        self.backend.calls.append(("version", {}))
        return SimpleNamespace(api_version=self.backend.version)

    async def arecall(
        self,
        *,
        bank_id: str,
        query: str,
        budget: str = "mid",
        max_tokens: int = 4096,
    ) -> RecallResponse:
        self.backend.calls.append(
            (
                "recall",
                {
                    "bank_id": bank_id,
                    "query": query,
                    "budget": budget,
                    "max_tokens": max_tokens,
                },
            )
        )
        return RecallResponse.model_validate({"results": []})

    async def aretain_batch(self, **kwargs: Any) -> Any:
        self.backend.calls.append(("retain", dict(kwargs)))
        if self.backend.retain_handler is not None:
            return await self.backend.retain_handler(dict(kwargs))
        if self.backend.retain_error is not None:
            raise self.backend.retain_error
        return RetainResponse.model_validate(
            {
                "success": True,
                "bank_id": self.backend.bank_id,
                "items_count": 1,
                "async": True,
                "operation_id": kwargs["operation_id"],
            }
        )

    async def aclose(self) -> None:
        self.closed += 1

    @property
    def banks(self) -> Any:
        async def _get_bank_config(
            bank_id: str, *, _request_timeout: float | None = None
        ) -> object:
            self.backend.calls.append(
                ("bank", {"bank_id": bank_id, "timeout": _request_timeout})
            )
            return SimpleNamespace(bank_id=self.backend.bank_id)

        return SimpleNamespace(get_bank_config=_get_bank_config)

    @property
    def documents(self) -> Any:
        async def _get_document(
            bank_id: str,
            document_id: str,
            *,
            _request_timeout: float | None = None,
        ) -> object:
            self.backend.calls.append(
                (
                    "document",
                    {
                        "bank_id": bank_id,
                        "document_id": document_id,
                        "timeout": _request_timeout,
                    },
                )
            )
            if self.backend.on_document is not None:
                self.backend.on_document()
            if self.backend.document_error is not None:
                raise self.backend.document_error
            if self.backend.document is None:
                raise NotFoundException(status=404)
            return self.backend.document

        return SimpleNamespace(get_document=_get_document)


def service_config(**overrides: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "chat_enabled": True,
        "hindsight_base_url": "https://hindsight.example.invalid",
        "hindsight_api_key": "secret-value",
        "hindsight_bank_id": BANK_ID,
        "hindsight_request_timeout_seconds": 0.5,
        "hindsight_recovery_interval_seconds": 30.0,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def build_hindsight_service(
    monkeypatch: Any,
    backend: RetainBackend,
    *,
    config_getter: Callable[[], Any] | None = None,
) -> HindsightMemoryService:
    """Build a real service whose only double is the SDK transport."""
    monkeypatch.setattr(
        hindsight_service,
        "Hindsight",
        lambda **_kwargs: FakeHindsightClient(backend),
    )

    async def _config_getter() -> Any:
        if config_getter is not None:
            return config_getter()
        return service_config()

    return HindsightMemoryService(config_getter=_config_getter)


def current_target_fingerprint(config: SimpleNamespace) -> str:
    return hindsight_service.derive_target_fingerprint(
        base_url=config.hindsight_base_url,
        bank_id=config.hindsight_bank_id,
    )


__all__ = [
    "BANK_ID",
    "TARGET_FINGERPRINT",
    "FakeHindsightClient",
    "LuaSemanticRedis",
    "RetainBackend",
    "build_hindsight_service",
    "current_target_fingerprint",
    "service_config",
]
