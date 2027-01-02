"""TSK-264 管理面单次 Bearer 凭据求值验收（ADR-0002）。

``create_bearer_auth_dependency`` 每次求值都会重新解析凭据源并逐凭据做
``secrets.compare_digest``。因此"同一请求被求值两次"等于真正的双重凭据匹配与
双重权限校验——TSK-247 要求写接口每次请求只执行一次。

本文件把凭据源替换为可计数的异步工厂：一次求值即一次计数。据此断言

- 全部 25 个写路由恰好 1 次（``POST /leaderboards/inspect`` 是只读操作，不计入）；
- 全部 28 个读路由同样恰好 1 次（读鉴权逐端点声明后不得缺失或重复）；
- 只读取凭据对全部写路由仍恒 403、对读路由不被拒绝；
- 计数器灵敏度自检：人为叠加读鉴权的路由必然测得 2 次。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI

from komari_bot.management.management_api import create_bearer_auth_dependency
from komari_bot.management.management_mounting import mount_management_router
from tests.management.management_mounting_support import (
    OPERATOR_TOKEN,
    READ_ROUTES,
    READER_TOKEN,
    WRITE_ROUTES,
    credentials,
    mount_all_management_adapters,
    reader_credentials,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from komari_bot.management.management_audit import (
        ManagementAuditEvent,
        ManagementAuditRecorder,
    )


class _CountingTokenSource:
    """在求值时计数的凭据工厂（一次求值 == 一次 Bearer 凭据匹配）。"""

    def __init__(self, raw_credentials: Sequence[object]) -> None:
        self._raw_credentials = list(raw_credentials)
        self.evaluations = 0

    async def __call__(self) -> list[object]:
        self.evaluations += 1
        return list(self._raw_credentials)


def _recorder_sink(sink: list[ManagementAuditEvent]) -> ManagementAuditRecorder:
    async def _record(event: ManagementAuditEvent) -> None:
        sink.append(event)

    return _record


def _app(*, raw_credentials: Sequence[object]) -> tuple[FastAPI, _CountingTokenSource]:
    """装配完整十二路由管理面，凭据源换成本次测试的计数工厂。"""
    app = FastAPI()
    source = _CountingTokenSource(raw_credentials)
    sink: list[ManagementAuditEvent] = []
    mount_all_management_adapters(
        app,
        api_token=source,
        audit_recorder=_recorder_sink(sink),
    )
    return app, source


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://management.test",
    )


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.parametrize(
    ("method", "path"),
    [*WRITE_ROUTES, *READ_ROUTES],
    ids=[f"{method} {path}" for method, path in (*WRITE_ROUTES, *READ_ROUTES)],
)
async def test_every_management_route_evaluates_credentials_exactly_once(
    method: str,
    path: str,
) -> None:
    """每个受权路由（读与写）每次请求只做一次凭据匹配与权限校验。"""
    app, source = _app(raw_credentials=credentials(OPERATOR_TOKEN))

    async with _client(app) as client:
        source.evaluations = 0
        response = await client.request(method, path, headers=_headers(OPERATOR_TOKEN))

    assert source.evaluations == 1, f"{method} {path} 求值 {source.evaluations} 次"
    assert response.status_code not in (401, 403), (method, path, response.text)


@pytest.mark.parametrize(
    ("method", "path"),
    WRITE_ROUTES,
    ids=[f"{method} {path}" for method, path in WRITE_ROUTES],
)
async def test_read_only_credential_is_forbidden_on_every_write_route(
    method: str,
    path: str,
) -> None:
    """只读取凭据对全部 25 个写路由恒 403（读权限不蕴含写权限）。"""
    app, source = _app(raw_credentials=reader_credentials())

    async with _client(app) as client:
        source.evaluations = 0
        response = await client.request(method, path, headers=_headers(READER_TOKEN))

    assert response.status_code == 403, (method, path, response.text)
    assert source.evaluations == 1


@pytest.mark.parametrize(
    ("method", "path"),
    READ_ROUTES,
    ids=[f"{method} {path}" for method, path in READ_ROUTES],
)
async def test_read_only_credential_is_accepted_on_every_read_route(
    method: str,
    path: str,
) -> None:
    """读鉴权搬到端点后，只读取凭据在全部读路由上仍被接受。"""
    app, source = _app(raw_credentials=reader_credentials())

    async with _client(app) as client:
        source.evaluations = 0
        response = await client.request(method, path, headers=_headers(READER_TOKEN))

    assert response.status_code not in (401, 403), (method, path, response.text)
    assert source.evaluations == 1


async def test_counting_probe_detects_a_duplicated_evaluation() -> None:
    """灵敏度自检：同一请求叠加两个不同鉴权闭包必然测得 2 次求值。"""
    app = FastAPI()
    source = _CountingTokenSource(credentials(OPERATOR_TOKEN))
    read_auth = create_bearer_auth_dependency(
        source, required_permission="config:read"
    )
    write_auth = create_bearer_auth_dependency(
        source, required_permission="config:write"
    )
    router = APIRouter()

    @router.put(
        "/api/v2/probe/policy",
        dependencies=[Depends(read_auth), Depends(write_auth)],
    )
    async def probe_put() -> dict[str, str]:
        return {"status": "ok"}

    mount_management_router(
        app,
        registration_id="double-auth-probe",
        allowed_origins=[],
        router=router,
    )

    async with _client(app) as client:
        source.evaluations = 0
        response = await client.put(
            "/api/v2/probe/policy", headers=_headers(OPERATOR_TOKEN)
        )

    assert response.status_code == 200, response.text
    assert source.evaluations == 2
