"""TSK-211 验收（Seam 2）—— 真实 PostgreSQL 下的通用动态配置严格 CAS 控制面测试。

门控约定与既有 PostgreSQL 配置集成测试一致：``KOMARI_TEST_POSTGRES_URL`` 为
opt-in 开关，且库地址必须与 nonebot 配置的 ``sqlalchemy_database_url`` 同库，
否则跳过。全程经公开 ``register_config_api`` + 真实 ``ConfigManager`` +
真实 ``ConfigStorage`` + 真实 PostgreSQL 配置表（``komari_search`` 与
``group_history_summary``）端到端验证。
"""

from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from urllib.parse import urlparse

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import delete

from komari_bot.config.typed_config import ensure_typed_config_model
from komari_bot.plugins.config_manager import storage as storage_module
from komari_bot.plugins.config_manager.manager import ConfigManager
from komari_bot.plugins.komari_management.config_api import (
    API_PREFIX,
    register_config_api,
)
from komari_bot.plugins.komari_management.managed_resources import (
    ManagedConfigResource,
)

POSTGRES_URL = os.getenv("KOMARI_TEST_POSTGRES_URL", "")
_OPERATOR_TOKEN = "pg-strict-cas-operator-token-01"
_PLUGINS = ("komari_search", "group_history_summary")


def _configured_database_url() -> str:
    from nonebot import get_driver

    return str(getattr(get_driver().config, "sqlalchemy_database_url", "") or "")


def _same_database(left: str, right: str) -> bool:
    left_parsed = urlparse(left)
    right_parsed = urlparse(right)
    return (
        left_parsed.hostname == right_parsed.hostname
        and (left_parsed.port or 5432) == (right_parsed.port or 5432)
        and left_parsed.path == right_parsed.path
    )


async def _reset_shared_orm_engine() -> None:
    """清空 nonebot-plugin-orm 共享引擎连接池（每个测试独立事件循环）。"""
    from nonebot import require

    require("nonebot_plugin_orm")
    import nonebot_plugin_orm as orm_module

    engines = getattr(orm_module, "_engines", None)
    if not engines:
        return
    for engine in list(engines.values()):
        with suppress(Exception):
            await engine.dispose()


async def _reset_tables() -> None:
    from nonebot import require

    require("nonebot_plugin_orm")
    from nonebot_plugin_orm import get_session

    async with get_session() as session:
        for plugin_name in _PLUGINS:
            model_cls = storage_module.ensure_typed_config_model(plugin_name)
            assert model_cls is not None
            await session.execute(delete(model_cls))
        await session.commit()


def _headers(*, reason: str | None = None, request_id: str | None = None, if_match: str | None = None) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {_OPERATOR_TOKEN}"}
    if reason is not None:
        headers["X-Komari-Change-Reason"] = reason
    if request_id is not None:
        headers["X-Request-ID"] = request_id
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


@pytest.mark.skipif(
    not POSTGRES_URL, reason="未设置 KOMARI_TEST_POSTGRES_URL，跳过集成测试"
)
@pytest.mark.asyncio
async def test_config_api_strict_cas_end_to_end_over_real_postgres() -> None:
    if not _same_database(POSTGRES_URL, _configured_database_url()):
        pytest.skip(
            "KOMARI_TEST_POSTGRES_URL 与 nonebot sqlalchemy_database_url 不一致"
        )

    loop = asyncio.get_running_loop()
    await storage_module.close_config_storage_if_created()
    await _reset_shared_orm_engine()

    search_schema = ensure_typed_config_model("komari_search")
    summary_schema = ensure_typed_config_model("group_history_summary")
    assert search_schema is not None and summary_schema is not None

    search_manager = ConfigManager("komari_search", search_schema)
    summary_manager = ConfigManager("group_history_summary", summary_schema)

    api_app = FastAPI()
    register_config_api(
        api_app,
        api_token=[
            {
                "credential_id": "pg-operator",
                "token": _OPERATOR_TOKEN,
                "permissions": ["*"],
            }
        ],
        allowed_origins=["https://console.example.com"],
        resources=(
            ManagedConfigResource(
                resource_id="komari_search",
                display_name="Komari Search",
                manager_getter=lambda: search_manager,
            ),
            ManagedConfigResource(
                resource_id="group_history_summary",
                display_name="Group History Summary",
                manager_getter=lambda: summary_manager,
            ),
        ),
    )

    try:
        await _reset_tables()
        storage_module.get_config_storage().bind_app_loop(loop)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app),
            base_url="http://management.test",
        ) as client:
            # 1. 空表直接 PATCH -> 409 revision_conflict，不隐式插行
            empty_patch = await client.patch(
                f"{API_PREFIX}/resources/komari_search/fields/max_results",
                headers=_headers(
                    reason="empty patch", request_id="pg-empty-patch", if_match='"1"'
                ),
                json={"value": 8},
            )
            assert empty_patch.status_code == 409
            assert empty_patch.json()["detail"]["code"] == "revision_conflict"

            # 2. 空表首次 GET -> 自动初始化 revision=1 + ETag: "1"
            initial_get = await client.get(
                f"{API_PREFIX}/resources/komari_search", headers=_headers()
            )
            assert initial_get.status_code == 200
            assert initial_get.headers["etag"] == '"1"'
            assert initial_get.json()["revision"] == 1
            assert initial_get.json()["updated_at"].endswith("Z")

            # 3. 并发 PATCH 同基线 "1" -> 仅 1 次 200（revision=2），另 1 次 409
            resp_a, resp_b = await asyncio.gather(
                client.patch(
                    f"{API_PREFIX}/resources/komari_search/fields/max_results",
                    headers=_headers(
                        reason="concurrent A", request_id="pg-race-a", if_match='"1"'
                    ),
                    json={"value": 7},
                ),
                client.patch(
                    f"{API_PREFIX}/resources/komari_search/fields/max_results",
                    headers=_headers(
                        reason="concurrent B", request_id="pg-race-b", if_match='"1"'
                    ),
                    json={"value": 9},
                ),
            )
            statuses = sorted([resp_a.status_code, resp_b.status_code])
            assert statuses == [200, 409]
            winner = resp_a if resp_a.status_code == 200 else resp_b
            loser = resp_b if resp_a.status_code == 200 else resp_a
            assert winner.headers["etag"] == '"2"'
            assert winner.json()["revision"] == 2
            assert loser.json()["detail"]["code"] == "revision_conflict"

            winner_val = winner.json()["values"]["max_results"]
            # 4. 同值写入与秘密同值写入均逐次递增 revision
            same_val = await client.patch(
                f"{API_PREFIX}/resources/komari_search/fields/max_results",
                headers=_headers(
                    reason="same val",
                    request_id="pg-same-val",
                    if_match=winner.headers["etag"],
                ),
                json={"value": winner_val},
            )
            assert same_val.status_code == 200
            assert same_val.json()["revision"] == 3

            set_secret = await client.patch(
                f"{API_PREFIX}/resources/komari_search/fields/search_api_key",
                headers=_headers(
                    reason="set secret",
                    request_id="pg-secret-1",
                    if_match=same_val.headers["etag"],
                ),
                json={"value": "pg-secret-canary-value"},
            )
            assert set_secret.status_code == 200
            assert set_secret.json()["revision"] == 4
            assert set_secret.json()["values"]["search_api_key"] == "******"
            assert "pg-secret-canary-value" not in set_secret.text

            same_secret = await client.patch(
                f"{API_PREFIX}/resources/komari_search/fields/search_api_key",
                headers=_headers(
                    reason="same secret",
                    request_id="pg-secret-2",
                    if_match=set_secret.headers["etag"],
                ),
                json={"value": "pg-secret-canary-value"},
            )
            assert same_secret.status_code == 200
            assert same_secret.json()["revision"] == 5

            # 5. 跨字段约束连续推进与旧基线冲突优先于 422
            summary_init = await client.get(
                f"{API_PREFIX}/resources/group_history_summary", headers=_headers()
            )
            assert summary_init.status_code == 200
            assert summary_init.json()["revision"] == 1

            upd_scan = await client.patch(
                f"{API_PREFIX}/resources/group_history_summary/fields/summary_tool_scan_limit",
                headers=_headers(
                    reason="bump scan",
                    request_id="pg-summary-1",
                    if_match=summary_init.headers["etag"],
                ),
                json={"value": 350},
            )
            assert upd_scan.status_code == 200 and upd_scan.json()["revision"] == 2

            upd_max = await client.patch(
                f"{API_PREFIX}/resources/group_history_summary/fields/max_summary_count",
                headers=_headers(
                    reason="lower max",
                    request_id="pg-summary-2",
                    if_match=upd_scan.headers["etag"],
                ),
                json={"value": 50},
            )
            assert upd_max.status_code == 200 and upd_max.json()["revision"] == 3

            # 用旧基线 "2"（此时 max 还是 200）提交 min=80，在 rev=3 下会违反 min <= default=50，
            # 必须返回 409 revision_conflict 而非 422
            stale_cross = await client.patch(
                f"{API_PREFIX}/resources/group_history_summary/fields/min_summary_count",
                headers=_headers(
                    reason="stale cross",
                    request_id="pg-summary-stale",
                    if_match='"2"',
                ),
                json={"value": 80},
            )
            assert stale_cross.status_code == 409
            assert stale_cross.json()["detail"]["code"] == "revision_conflict"

            # 用当前基线 "3" 提交 min=80（> default=50）-> 422 invalid_field_value，库保持 rev=3
            bad_cross = await client.patch(
                f"{API_PREFIX}/resources/group_history_summary/fields/min_summary_count",
                headers=_headers(
                    reason="bad cross",
                    request_id="pg-summary-bad",
                    if_match=upd_max.headers["etag"],
                ),
                json={"value": 80},
            )
            assert bad_cross.status_code == 422
            assert bad_cross.json()["detail"]["code"] == "invalid_field_value"

            after_summary = await client.get(
                f"{API_PREFIX}/resources/group_history_summary", headers=_headers()
            )
            assert after_summary.status_code == 200
            assert after_summary.json()["revision"] == 3
            assert after_summary.json()["values"]["min_summary_count"] == 10
    finally:
        await storage_module.close_config_storage_if_created()
        await _reset_tables()
        await _reset_shared_orm_engine()
