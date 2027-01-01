"""TSK-231 / TSK-256 管理面维护公告 (announce) 目标准入验收。

驱动真实 ``register_announce_api`` + 内存或真实 PostgreSQL 幂等账本 + fake
Bot，安装脚本化 ``adjudicate``。逐 AC 断言：

- 单目标受限 -> 403，不发送；
- 批量逐目标返回结果，拒绝目标不阻塞获准目标、不计业务失败/重试（AC4）；
- 相同 request/payload 幂等回放不重发；delivery unknown 永不重发（AC6）。

TSK-256 起准入裁决在批量发送循环内、紧邻每个目标群的平台发送之前同步执行
（ADR-0012「裁决是效果前的最后一个同步步骤」）：发送间隔期间收紧为受限的
目标群静默跳过、不进入结果集也不计成功或失败；第一条平台消息发出前的
403 / 503 与在线群路由探测异常一律先释放未开始的幂等占坑，使同一 request
ID 可正常重试；已有目标群开始发送后再遇准入 503 时立即中止剩余发送、把
账本置为需要人工对账并返回 503，禁止重放造成重复发送。
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import pytest
from fastapi import FastAPI
from sqlalchemy import delete, select

from komari_bot.plugins.group_admission import AdmissionIntent
from komari_bot.plugins.komari_management.announce_api import (
    API_PREFIX,
    register_announce_api,
)
from komari_bot.plugins.komari_management.announcement_repository import (
    AnnouncementDispatchRepository,
    InMemoryAnnouncementDispatchRepository,
)
from komari_bot.plugins.komari_management.orm_models import AnnouncementDispatchRow
from tests.group_admission.chat_admission_support import ScriptedAdjudicate
from tests.group_admission.management_admission_support import (
    ALLOWED_GROUP_ID,
    MANAGEMENT_CREDENTIALS,
    RESTRICTED_GROUP_ID,
    FakeBot,
    asgi_client,
    auth_headers,
    install_scripted,
)
from tests.pg_support import (
    POSTGRES_URL,
    require_postgres,
    reset_shared_orm_engine,
)

pytestmark = pytest.mark.group_admission_acceptance

ANNOUNCE_OPERATOR = "announce-send-token-000000"
AUDIT: list[Any] = []
_D = AnnouncementDispatchRow.__table__


def _build_app(
    repo: InMemoryAnnouncementDispatchRepository | AnnouncementDispatchRepository,
    *,
    send_interval_seconds: float = 0.0,
) -> "FastAPI":
    async def _record(event: Any) -> None:
        AUDIT.append(event)

    app = FastAPI()
    register_announce_api(
        app,
        api_token=MANAGEMENT_CREDENTIALS,
        allowed_origins=["https://ui.example.com"],
        status_page_url="https://status.example.com/komari",
        announce_send_interval_seconds=send_interval_seconds,
        announce_request_cooldown_seconds=0.0,
        audit_recorder=_record,
        dispatch_repository=repo,
    )
    return app


def _headers(request_id: str) -> dict[str, str]:
    return auth_headers(ANNOUNCE_OPERATOR, request_id=request_id)


def _payload(group_ids: list[int]) -> dict[str, Any]:
    return {
        "title": "数据库维护",
        "content": "- 更新索引",
        "scheduled_time": "2026-04-24 02:00",
        "group_ids": group_ids,
    }


def _sent_group_ids(bot: FakeBot) -> list[int]:
    return [int(message["group_id"]) for message in bot.sent_messages]


def _open_session() -> Any:
    from nonebot_plugin_orm import get_session

    return get_session(expire_on_commit=False)


async def _read_dispatch_row(request_id: str) -> AnnouncementDispatchRow | None:
    session = _open_session()
    try:
        return (
            await session.execute(
                select(AnnouncementDispatchRow).where(
                    _D.c.request_id == request_id
                )
            )
        ).scalar_one_or_none()
    finally:
        await session.close()


async def _cleanup_dispatch_rows(request_ids: list[str]) -> None:
    session = _open_session()
    try:
        await session.execute(delete(_D).where(_D.c.request_id.in_(request_ids)))
        await session.commit()
    finally:
        await session.close()


async def test_announce_single_restricted_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC1 single-restricted: 公告单目标受限 -> 403，不发送。"""
    scripted = ScriptedAdjudicate("restricted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        resp = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-restricted-single"),
            json=_payload([int(RESTRICTED_GROUP_ID)]),
        )
    assert resp.status_code == 403, "受限目标公告必须被拒绝"
    assert bot.sent_messages == [], "受限目标仍发送了公告"
    assert scripted.calls, "公告发送前未裁决"


async def test_announce_batch_restricted_not_blocking_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC4: 批量逐目标裁决；受限目标不阻塞合法目标、不计业务失败/重试。"""
    scripted = ScriptedAdjudicate("admitted")
    scripted.set_sequence("admitted", "restricted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        resp = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-batch"),
            json=_payload([int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]),
        )
    assert resp.status_code == 200
    body = resp.json()
    sent_ids = [int(msg.get("group_id") or 0) for msg in bot.sent_messages]
    assert int(ALLOWED_GROUP_ID) in sent_ids, "合法目标应被发送"
    assert int(RESTRICTED_GROUP_ID) not in sent_ids, "受限目标仍被发送"
    result_ids = {item["group_id"] for item in body["results"]}
    assert int(RESTRICTED_GROUP_ID) not in result_ids, "受限目标泄漏进结果集"
    assert body["success_count"] == 1, "受限目标不应计为业务成功"
    assert body["failed_count"] == 0, "受限目标不应计为业务失败/重试"
    assert len(scripted.calls) == 2, "每个目标各需一次裁决"


async def test_announce_replay_same_payload_never_resends(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6: 相同 request/payload 幂等回放不重发；adjudicate 只裁决一次发送。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        first = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-idem"),
            json=_payload([int(ALLOWED_GROUP_ID)]),
        )
        replay = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-idem"),
            json=_payload([int(ALLOWED_GROUP_ID)]),
        )
    assert first.status_code == 200 and replay.status_code == 200
    assert replay.json() == first.json(), "幂等回放应返回存储结果"
    assert len(bot.sent_messages) == 1, "幂等回放不得重发"


async def test_announce_delivery_unknown_never_resends(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC6: delivery unknown 永不重发；受限/unknown 终态不随恢复复活。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)

    async def _fail_delivery(api: str, **kwargs: Any) -> Any:
        del kwargs
        if api == "get_group_list":
            return [{"group_id": int(ALLOWED_GROUP_ID), "group_name": "可获准群", "member_count": 1}]
        if api == "send_group_msg":
            raise TimeoutError("平台可能已接收")  # delivery unknown
        raise AssertionError

    bot = FakeBot(groups=[{"group_id": int(ALLOWED_GROUP_ID), "member_name": "x", "member_count": 1}])
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    bot.call_api = _fail_delivery  # type: ignore[method-assign]
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        resp = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-unknown"),
            json=_payload([int(ALLOWED_GROUP_ID)]),
        )
    assert resp.status_code == 200
    result = resp.json()["results"][0]
    assert result["error_code"] == "delivery_unknown", "送达结果未知应分类为 delivery_unknown"
    assert bot.sent_messages == [], "unknown 终态不得再次补发（同一请求内）"
    assert scripted.calls, "送达路径前未裁决"


async def test_announce_all_restricted_releases_claim_for_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: 全部目标受限 -> 403，且先释放未开始占坑，同一 request ID 可重试。"""
    scripted = ScriptedAdjudicate("restricted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    request_id = "announce-all-restricted-release"
    group_ids = [int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]

    async with asgi_client(_build_app(repo)) as client:
        forbidden = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["detail"] == "全部目标群处于受限状态"
        assert bot.sent_messages == [], "全部受限时不得发出任何消息"

        scripted.set_state("admitted")
        retried = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert retried.status_code == 200, "未开始占坑未释放，重试被卡死"
    assert _sent_group_ids(bot) == group_ids


async def test_announce_admission_unavailable_before_send_releases_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2: 发送前准入运行时不可用 -> 503，先释放未开始占坑并允许重试。"""
    scripted = ScriptedAdjudicate("failed")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    request_id = "announce-admission-unavailable-release"
    group_ids = [int(ALLOWED_GROUP_ID)]

    async with asgi_client(_build_app(repo)) as client:
        unavailable = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"] == "群准入运行时不可用"
        assert bot.sent_messages == [], "准入不可用时不得发出任何消息"

        scripted.set_state("admitted")
        retried = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert retried.status_code == 200, "未开始占坑未释放，重试被卡死"
    assert _sent_group_ids(bot) == group_ids


async def test_announce_probe_error_releases_claim(monkeypatch: pytest.MonkeyPatch) -> None:
    """AC2: 在线群路由探测异常 -> 503，先释放未开始占坑并允许重试。"""
    from komari_bot.plugins.komari_management import announce_api

    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    request_id = "announce-probe-error-release"
    group_ids = [int(ALLOWED_GROUP_ID)]

    original_probe = announce_api._discover_bot_group_routes
    fail_probe = {"enabled": True}

    async def _probe(bots: Any) -> Any:
        if fail_probe["enabled"]:
            raise RuntimeError("在线群路由探测失败")
        return await original_probe(bots)

    monkeypatch.setattr(announce_api, "_discover_bot_group_routes", _probe)

    async with asgi_client(_build_app(repo)) as client:
        failed = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )
        assert failed.status_code == 503
        assert "探测失败" in failed.json()["detail"]
        assert bot.sent_messages == [], "探测失败时不得发出任何消息"

        fail_probe["enabled"] = False
        retried = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert retried.status_code == 200, "未开始占坑未释放，重试被卡死"
    assert _sent_group_ids(bot) == group_ids


async def test_announce_interval_tightening_skips_restricted_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC3: 发送间隔期间群策略收紧为受限的目标静默跳过，不计结果。"""
    from komari_bot.plugins.komari_management import announce_api

    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    sleep_calls: list[float] = []
    first_group = int(ALLOWED_GROUP_ID)
    tightened_group = int(RESTRICTED_GROUP_ID)

    async def _tightening_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        # 发送间隔期间群策略收紧：下一个目标在发送前必须重新裁决。
        scripted.set_state("restricted")

    monkeypatch.setattr(announce_api.asyncio, "sleep", _tightening_sleep)

    async with asgi_client(_build_app(repo, send_interval_seconds=2.5)) as client:
        response = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-interval-tighten"),
            json=_payload([first_group, tightened_group]),
        )

    assert response.status_code == 200
    body = response.json()
    assert [item["group_id"] for item in body["results"]] == [first_group]
    assert body["total"] == 1
    assert body["success_count"] == 1
    assert body["failed_count"] == 0, "受限目标不应计为业务失败"
    assert body["unreachable_count"] == 0
    assert _sent_group_ids(bot) == [first_group], "收紧为受限的目标仍被发送"
    assert sleep_calls == [2.5]
    assert len(scripted.calls) == 2, "每个目标在发送前各需一次裁决"


async def test_announce_partial_send_then_unavailable_marks_reconciliation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4: 已发出部分目标后突发准入 503 -> 中止剩余、标记对账、禁止重放。"""
    scripted = ScriptedAdjudicate("admitted")
    scripted.set_sequence("admitted", "failed")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    request_id = "announce-partial-send-unavailable"
    group_ids = [int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]

    async with asgi_client(_build_app(repo)) as client:
        aborted = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )
        assert aborted.status_code == 503
        assert "人工对账" in aborted.json()["detail"]
        assert _sent_group_ids(bot) == [group_ids[0]], "中止后不得发送剩余目标"

        replayed = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert replayed.status_code == 409, "部分已发后重放必须被拒绝"
    assert _sent_group_ids(bot) == [group_ids[0]], "重放不得造成重复发送"


class _RecordingDispatchRepository(InMemoryAnnouncementDispatchRepository):
    """记录占坑释放与对账写入的内存账本（可脚本化释放结果）。"""

    def __init__(
        self,
        *,
        release_result: bool = True,
        release_error: Exception | None = None,
    ) -> None:
        super().__init__()
        self.release_result = release_result
        self.release_error = release_error
        self.cancel_calls: list[str] = []
        self.reconciliation_calls: list[str] = []

    async def cancel_unstarted(
        self,
        *,
        request_id: str,
        owner_token: str,
    ) -> bool:
        self.cancel_calls.append(request_id)
        if self.release_error is not None:
            raise self.release_error
        if not self.release_result:
            return False
        return await super().cancel_unstarted(
            request_id=request_id,
            owner_token=owner_token,
        )

    async def mark_reconciliation_required(
        self,
        *,
        request_id: str,
        owner_token: str,
    ) -> None:
        self.reconciliation_calls.append(request_id)
        await super().mark_reconciliation_required(
            request_id=request_id,
            owner_token=owner_token,
        )


async def test_announce_bot_lookup_error_releases_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bot 集合读取异常发生在发送前，同样先释放未开始占坑以便重试。

    未预期的内部异常仍原样上抛（500），但不得让幂等占坑永久卡在 409。
    """
    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    repo = _RecordingDispatchRepository()
    request_id = "announce-bot-lookup-error"
    group_ids = [int(ALLOWED_GROUP_ID)]
    lookup = {"fails": True}

    def _bots() -> dict[str, FakeBot]:
        if lookup["fails"]:
            raise RuntimeError("Bot 集合不可用")  # noqa: TRY003
        return {"bot": bot}

    monkeypatch.setattr("nonebot.get_bots", _bots)
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        with pytest.raises(RuntimeError, match="Bot 集合不可用"):
            await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
        assert repo.reconciliation_calls == [], "未开始占坑不应标记人工对账"
        assert repo.cancel_calls == [request_id], "未开始占坑未被释放"
        assert bot.sent_messages == []

        lookup["fails"] = False
        retried = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert retried.status_code == 200, "未开始占坑未释放，重试被卡死"
    assert _sent_group_ids(bot) == group_ids


async def test_announce_cancel_during_interval_releases_unstarted_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """发送前取消（首个目标不可达）必须释放未开始占坑，而非标记人工对账。"""
    from komari_bot.plugins.komari_management import announce_api

    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    # 目标群都不在 Bot 的群列表里：首个目标只记为 unreachable，未开始发送。
    bot = FakeBot(groups=[{"group_id": 10999, "group_name": "旁人群", "member_count": 1}])
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = _RecordingDispatchRepository()
    request_id = "announce-cancel-during-interval"
    group_ids = [int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]
    cancelled = {"armed": True}

    async def _sleep(_delay: float) -> None:
        if cancelled["armed"]:
            raise asyncio.CancelledError

    monkeypatch.setattr(announce_api.asyncio, "sleep", _sleep)
    AUDIT.clear()

    async with asgi_client(_build_app(repo, send_interval_seconds=2.5)) as client:
        with pytest.raises(asyncio.CancelledError):
            await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
        assert bot.sent_messages == [], "取消前不得发出任何消息"
        assert repo.cancel_calls == [request_id], "未开始占坑未被释放"
        assert repo.reconciliation_calls == [], "未开始占坑不应标记人工对账"

        cancelled["armed"] = False
        retried = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert retried.status_code == 200, "未开始占坑未释放，重试被卡死"


_DEPLOYED_PRE_SEND_PATHS = ("offline", "probe_error", "all_restricted")
_RELEASE_FAILURES = ("returns_false", "raises")


def _install_pre_send_failure(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> FakeBot:
    """按发送前失败点装配脚本化准入、Bot 与路由探测。"""
    from komari_bot.plugins.komari_management import announce_api

    bot = FakeBot()
    if path == "offline":
        install_scripted(monkeypatch, ScriptedAdjudicate("admitted"))
        monkeypatch.setattr("nonebot.get_bots", dict)
        return bot

    install_scripted(
        monkeypatch,
        ScriptedAdjudicate("restricted" if path == "all_restricted" else "admitted"),
    )
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    if path == "probe_error":
        async def _probe(_bots: Any) -> Any:
            raise RuntimeError("在线群路由探测失败")

        monkeypatch.setattr(announce_api, "_discover_bot_group_routes", _probe)
    return bot


@pytest.mark.parametrize("release_failure", _RELEASE_FAILURES)
@pytest.mark.parametrize("path", _DEPLOYED_PRE_SEND_PATHS)
async def test_announce_failed_release_marks_reconciliation_uniformly(
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    release_failure: str,
) -> None:
    """发送前各路径的占坑释放失败一律回落到人工对账，重放被拒绝。"""
    bot = _install_pre_send_failure(monkeypatch, path)
    repo = _RecordingDispatchRepository(
        release_result=release_failure != "returns_false",
        release_error=(
            RuntimeError("账本不可写") if release_failure == "raises" else None
        ),
    )
    request_id = f"announce-release-failure-{path}-{release_failure}"
    group_ids = [int(ALLOWED_GROUP_ID)]
    AUDIT.clear()

    async with asgi_client(_build_app(repo)) as client:
        failed = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )
        assert failed.status_code == 503
        assert "公告账本释放失败" in failed.json()["detail"]
        assert bot.sent_messages == [], "释放失败路径不得发出任何消息"
        assert repo.reconciliation_calls == [request_id]
        assert repo.cancel_calls, "释放失败前必须先尝试释放未开始占坑"

        replayed = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers(request_id),
            json=_payload(group_ids),
        )

    assert replayed.status_code == 409, "释放失败的占坑必须转为人工对账并拒绝重放"


async def test_announce_each_target_adjudicated_with_business_intent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC5: 逐目标各一次 BUSINESS 裁决，单元素正整群集合且保持请求顺序。"""
    scripted = ScriptedAdjudicate("admitted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot(
        groups=[
            {"group_id": 10001, "group_name": "群一", "member_count": 3},
            {"group_id": 10002, "group_name": "群二", "member_count": 3},
            {"group_id": 10003, "group_name": "群三", "member_count": 3},
        ]
    )
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = InMemoryAnnouncementDispatchRepository()
    AUDIT.clear()
    group_ids = [10003, 10001, 10002]

    async with asgi_client(_build_app(repo)) as client:
        response = await client.post(
            f"{API_PREFIX}/maintenance",
            headers=_headers("announce-business-intent"),
            json=_payload(group_ids),
        )

    assert response.status_code == 200
    assert scripted.calls == [
        ([10003], AdmissionIntent.BUSINESS),
        ([10001], AdmissionIntent.BUSINESS),
        ([10002], AdmissionIntent.BUSINESS),
    ]
    assert _sent_group_ids(bot) == group_ids


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
async def test_pg_announce_all_restricted_deletes_claim_and_allows_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC2（真实库）: 403 释放未开始占坑后，同一 request ID 可直接重试并完成。"""
    require_postgres()
    await reset_shared_orm_engine()
    request_id = f"announce-pg-restricted-{uuid4().hex}"
    scripted = ScriptedAdjudicate("restricted")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = AnnouncementDispatchRepository()
    group_ids = [int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]
    try:
        async with asgi_client(_build_app(repo)) as client:
            forbidden = await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
            assert forbidden.status_code == 403
            assert await _read_dispatch_row(request_id) is None, "未开始占坑未被删除"
            assert bot.sent_messages == []

            scripted.set_state("admitted")
            retried = await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
            assert retried.status_code == 200

        row = await _read_dispatch_row(request_id)
        assert row is not None
        assert row.status == "completed"
        assert _sent_group_ids(bot) == group_ids
    finally:
        await _cleanup_dispatch_rows([request_id])
        await reset_shared_orm_engine()


@pytest.mark.skipif(not POSTGRES_URL, reason="未配置真实 PostgreSQL 测试连接")
async def test_pg_announce_partial_send_marks_reconciliation_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC4（真实库）: 已发部分目标后准入 503 -> 账本需人工对账，重放 409。"""
    require_postgres()
    await reset_shared_orm_engine()
    request_id = f"announce-pg-partial-{uuid4().hex}"
    scripted = ScriptedAdjudicate("admitted")
    scripted.set_sequence("admitted", "failed")
    install_scripted(monkeypatch, scripted)
    bot = FakeBot()
    monkeypatch.setattr("nonebot.get_bots", lambda: {"bot": bot})
    repo = AnnouncementDispatchRepository()
    group_ids = [int(ALLOWED_GROUP_ID), int(RESTRICTED_GROUP_ID)]
    try:
        async with asgi_client(_build_app(repo)) as client:
            aborted = await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
            assert aborted.status_code == 503
            assert _sent_group_ids(bot) == [group_ids[0]]

            row = await _read_dispatch_row(request_id)
            assert row is not None
            assert row.status == "reconciliation_required"
            assert row.owner_token is None
            assert row.lease_expires_at is None

            replayed = await client.post(
                f"{API_PREFIX}/maintenance",
                headers=_headers(request_id),
                json=_payload(group_ids),
            )
            assert replayed.status_code == 409

        assert _sent_group_ids(bot) == [group_ids[0]], "重放不得造成重复发送"
    finally:
        await _cleanup_dispatch_rows([request_id])
        await reset_shared_orm_engine()
