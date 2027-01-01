"""Komari Management 与 NoneBot FastAPI 驱动集成测试（TSK-269 真实装配）。

本文件只经两个运行期装配入口验证生产行为：:func:`mount_management_api`（对任意
FastAPI 应用挂载完整管理面）与 :func:`register_management_api_for_driver`（驱动级
启停门禁）。不再手工按路径加载生产模块、也不再构造组件传参袋。

``test_importing_management_plugin_mounts_no_routes_and_lifespan_mounts_all``
执行真实 ``komari_management/__init__.py``，并用真实 ``FastAPIDriver`` 走完整
ASGI lifespan：导入期零路由挂载 + 非空 Origin 白名单下 CORS 正常登记（
``add_middleware`` 在 ``lifespan.startup`` 之后会抛 ``RuntimeError``），启动后
十二个前缀全部生效、``Access-Control-Expose-Headers`` 携带 ``ETag``。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from typing import TYPE_CHECKING, Any

import httpx
import nonebot
import nonebot.plugin
import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from nonebot.config import Config, Env
from nonebot.drivers import combine_driver
from nonebot.drivers.fastapi import Driver as FastAPIDriver
from nonebot.drivers.httpx import Mixin as HttpxMixin
from nonebot.drivers.websockets import Mixin as WebsocketsMixin

from komari_bot.management.management_mounting import mounted_management_prefixes
from komari_bot.plugins.komari_management.api_runtime import (
    MANAGED_CONFIG_SPECS,
    MANAGEMENT_ROUTE_SPECS,
    build_managed_config_resources,
    build_managed_prompt_resources,
    mount_management_api,
    prepare_management_cors_for_driver,
    register_management_api_for_driver,
)
from komari_bot.plugins.komari_management.config_schema import ManagementConfig
from komari_bot.plugins.komari_search.config_schema import (
    DynamicConfigSchema as SearchConfigSchema,
)
from tests.config.prompt_field_contract import prompt_display_name
from tests.management.management_mounting_support import (
    MANAGEMENT_PREFIXES,
    InMemoryConfigManagerRegistry,
    install_in_memory_config_managers,
)

if TYPE_CHECKING:
    from types import ModuleType
    from typing import Self

    from komari_bot.management.management_audit import ManagementAuditEvent

_TEST_TOKEN = "test-startup-token-0123456789"
_TEST_ORIGIN = "https://ui.example.com"
_CUSTOM_IMMEDIATE_FIELDS = (
    "knowledge_proposals_enabled",
    "required_votes",
    "vote_emoji_id",
    "proposal_expire_hours",
    "list_chunk_size",
    "max_proposals_per_user",
)
_SENTINEL_SEARCH_API_KEY = "sentinel-search-key-0123456789"


class _FakeLogger:
    def __init__(self) -> None:
        self.info_messages: list[str] = []
        self.warning_messages: list[str] = []

    def info(self, message: str, *args: object) -> None:
        self.info_messages.append(message % args if args else message)

    def warning(self, message: str, *args: object) -> None:
        self.warning_messages.append(message % args if args else message)


def _credentials() -> list[dict[str, object]]:
    return [
        {
            "credential_id": "startup-test",
            "token": _TEST_TOKEN,
            "permissions": ["*"],
        }
    ]


def _management_config(*, origins: list[str] | None = None) -> ManagementConfig:
    return ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": _credentials(),
            "komari_management_api_allowed_origins": origins or [],
        }
    )


def _driver(
    *,
    combined: bool = False,
) -> FastAPIDriver:
    driver_class = (
        combine_driver(FastAPIDriver, HttpxMixin, WebsocketsMixin)
        if combined
        else FastAPIDriver
    )
    settings = {
        "fastapi_docs_url": "/api/docs",
        "fastapi_openapi_url": "/api/openapi.json",
        "fastapi_redoc_url": None,
        "fastapi_include_adapter_schema": False,
    }
    driver = driver_class(
        Env.model_construct(environment="dev"),
        Config(_env_file=None, **settings),
    )
    assert isinstance(driver, FastAPIDriver)
    return driver


def _cors_layer_count(app: FastAPI) -> int:
    return sum(1 for layer in app.user_middleware if layer.cls is CORSMiddleware)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "combined",
    [False, True],
    ids=["fastapi", "fastapi-httpx-websockets"],
)
async def test_nonebot_fastapi_driver_exposes_docs_and_management_routes(
    *,
    combined: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_in_memory_config_managers(monkeypatch)
    driver = _driver(combined=combined)
    assert driver.type == ("fastapi+httpx+websockets" if combined else "fastapi")
    logger = _FakeLogger()

    registered = register_management_api_for_driver(
        driver=driver,
        config=_management_config(),
        logger=logger,
    )

    assert registered is True
    assert set(mounted_management_prefixes(driver.server_app)) == set(
        MANAGEMENT_PREFIXES
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=driver.server_app),
        base_url="http://management.test",
    ) as client:
        docs = await client.get("/api/docs")
        schema_response = await client.get("/api/openapi.json")

    assert docs.status_code == 200
    assert schema_response.status_code == 200

    schema = schema_response.json()
    assert "/api/v2/komari-knowledge/knowledge" in schema["paths"]
    assert "/api/v2/komari-help/help" in schema["paths"]
    assert "/api/v2/komari-search/provider-descriptors" in schema["paths"]
    assert "/api/v2/komari-management-config/resources" in schema["paths"]
    assert "/api/v2/komari-management-prompt/resources" in schema["paths"]
    assert "/api/v2/komari-agent/providers" in schema["paths"]
    assert "/api/v2/komari-agent/bindings/{kind}" in schema["paths"]
    assert "/api/v2/komari-agent/prompts/{kind}" in schema["paths"]
    assert "/api/v2/komari-user-bans/bans" in schema["paths"]
    assert "/api/v2/character-bindings/repair/diagnose" in schema["paths"]
    assert "/api/v2/komari-roulette/status" in schema["paths"]
    assert "/api/v2/group-admission/policy" in schema["paths"]
    tag_names = {
        tag
        for operations in schema["paths"].values()
        for operation in operations.values()
        for tag in operation.get("tags", [])
    }
    assert {
        "komari-knowledge",
        "komari-help",
        "komari-search",
        "komari-management-config",
        "komari-management-prompt",
        "komari-agent",
        "komari-user-bans",
        "character-binding-repair",
    } <= tag_names


# ---------------------------------------------------------------------------
# TSK-269：导入期解耦 + ASGI lifespan 全量挂载（含非空 CORS 白名单）。
# ---------------------------------------------------------------------------


class _LifecycleRecorder:
    """记录管理面绑定修复服务生命周期的调用顺序。"""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def start(self) -> None:
        self.calls.append("start")

    async def stop(self) -> None:
        self.calls.append("stop")


class _AsgiLifespanSession:
    """驱动一次真实的 Starlette ASGI lifespan 协议（startup → shutdown）。"""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        self._task = asyncio.create_task(
            self._app(
                {
                    "type": "lifespan",
                    "asgi": {"version": "3.0", "spec_version": "2.0"},
                },
                self._receive,
                self._send,
            )
        )
        await self._inbox.put({"type": "lifespan.startup"})
        await self._expect("lifespan.startup.complete")
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self._inbox.put({"type": "lifespan.shutdown"})
        await self._expect("lifespan.shutdown.complete")
        assert self._task is not None
        await self._task

    async def _receive(self) -> dict[str, Any]:
        return await self._inbox.get()

    async def _send(self, message: dict[str, Any]) -> None:
        await self._sent.put(message)

    async def _expect(self, message_type: str) -> dict[str, Any]:
        message = await asyncio.wait_for(self._sent.get(), timeout=10)
        assert message["type"] == message_type, message
        return message


def _warm_managed_plugins() -> None:
    """预热全部下游插件模块。

    生产启动钩子执行时全部插件都已加载；预热保证本用例劫持 ``get_driver()`` 之后
    不会在 lifespan 中途导入并注册新的插件启动钩子。
    """
    for plugin_name in {
        plugin for spec in MANAGEMENT_ROUTE_SPECS for plugin in spec.required_plugins
    }:
        importlib.import_module(f"komari_bot.plugins.{plugin_name}")
    for spec in MANAGED_CONFIG_SPECS:
        importlib.import_module(spec.schema_module)
    importlib.import_module("komari_bot.plugins.komari_decision.prompt_schema")


def _load_real_management_init(
    monkeypatch: pytest.MonkeyPatch,
    *,
    driver: FastAPIDriver,
    origins: list[str],
    lifecycle: _LifecycleRecorder,
) -> ModuleType:
    """执行生产 ``komari_bot.plugins.komari_management`` 包入口（标准 import）。"""
    monkeypatch.setenv("KOMARI_MANAGEMENT_API_ENABLED", "true")
    monkeypatch.setenv(
        "KOMARI_MANAGEMENT_API_CREDENTIALS",
        json.dumps(_credentials()),
    )
    monkeypatch.setenv(
        "KOMARI_MANAGEMENT_API_ALLOWED_ORIGINS",
        json.dumps(origins),
    )
    monkeypatch.setattr(nonebot, "get_driver", lambda: driver)
    monkeypatch.setattr(nonebot.plugin, "get_driver", lambda: driver)

    from komari_bot.plugins.komari_management import binding_repair_lifecycle

    monkeypatch.setattr(
        binding_repair_lifecycle,
        "start_binding_repair_service",
        lifecycle.start,
    )
    monkeypatch.setattr(
        binding_repair_lifecycle,
        "stop_binding_repair_service",
        lifecycle.stop,
    )

    _warm_managed_plugins()

    # 生产包入口必须能被标准 import 直接执行：只移除 conftest 注入的包 shim。
    monkeypatch.delitem(sys.modules, "komari_bot.plugins.komari_management")
    return importlib.import_module("komari_bot.plugins.komari_management")


async def test_importing_management_plugin_mounts_no_routes_and_lifespan_mounts_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """导入期零路由挂载；真实 ASGI lifespan 启动后全部入口与 CORS 生效。"""
    lifecycle = _LifecycleRecorder()
    driver = _driver()
    server_app = driver.server_app
    module = _load_real_management_init(
        monkeypatch,
        driver=driver,
        origins=[_TEST_ORIGIN],
        lifecycle=lifecycle,
    )

    # (a) 导入期不产生任何挂载副作用，只登记一次 CORS 中间件。
    assert mounted_management_prefixes(server_app) == ()
    assert module.state.api_registered is False
    assert module.driver is driver
    assert _cors_layer_count(server_app) == 1
    assert server_app.state.komari_management_cors_origins == (_TEST_ORIGIN,)
    assert lifecycle.calls == []

    async with _AsgiLifespanSession(server_app):
        # (b) lifespan.startup 之后：全部十二个前缀生效、绑定修复服务已创建。
        assert module.state.api_registered is True
        assert set(mounted_management_prefixes(server_app)) == set(MANAGEMENT_PREFIXES)
        assert _cors_layer_count(server_app) == 1
        assert lifecycle.calls == ["start"]

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=server_app),
            base_url="http://management.test",
        ) as client:
            docs = await client.get("/api/docs")
            schema_response = await client.get(
                "/api/openapi.json",
                headers={"Origin": _TEST_ORIGIN},
            )
            unauthorized = await client.get(
                "/api/v2/komari-management-config/resources",
                headers={"Origin": _TEST_ORIGIN},
            )

        assert docs.status_code == 200
        assert schema_response.status_code == 200
        assert schema_response.headers["access-control-allow-origin"] == _TEST_ORIGIN
        assert "ETag" in schema_response.headers["access-control-expose-headers"]
        assert unauthorized.status_code == 401
        assert unauthorized.headers["access-control-allow-origin"] == _TEST_ORIGIN
        assert set(schema_response.json()["paths"]) >= {
            "/api/v2/komari-knowledge/knowledge",
            "/api/v2/komari-help/help",
            "/api/v2/komari-search/provider-descriptors",
            "/api/v2/komari-user-bans/bans",
            "/api/v2/group-admission/policy",
            "/api/v2/character-bindings/repair/diagnose",
            "/api/v2/komari-roulette/status",
            "/api/v2/komari-decision/health",
            "/api/v2/komari-management-config/resources",
            "/api/v2/komari-management-prompt/resources",
            "/api/v2/komari-agent/providers",
            "/api/v2/komari-announce/groups",
        }

    # (c) shutdown 对称关闭绑定修复服务，路由保持挂载（进程内不再变更文档）。
    assert lifecycle.calls == ["start", "stop"]
    assert set(mounted_management_prefixes(server_app)) == set(MANAGEMENT_PREFIXES)


@pytest.mark.parametrize(
    "credentials",
    [
        [{"credential_id": "weak", "token": "short", "permissions": ["*"]}],
        [
            {
                "credential_id": "bad-permission",
                "token": _TEST_TOKEN,
                "permissions": ["Not A Permission"],
            }
        ],
    ],
    ids=["weak-token", "malformed-permission"],
)
def test_prepare_management_cors_ignores_invalid_credentials(
    credentials: list[dict[str, object]],
) -> None:
    """凭据未通过规范化时不登记 CORS，且整个过程保持完全静默。"""
    driver = _driver()
    invalid = ManagementConfig.model_construct(
        komari_management_api_enabled=True,
        komari_management_api_credentials=credentials,
        komari_management_api_allowed_origins=[_TEST_ORIGIN],
    )

    prepare_management_cors_for_driver(driver=driver, config=invalid)

    assert _cors_layer_count(driver.server_app) == 0
    assert not hasattr(driver.server_app.state, "komari_management_cors_origins")

    valid_driver = _driver()
    prepare_management_cors_for_driver(
        driver=valid_driver,
        config=_management_config(origins=[_TEST_ORIGIN]),
    )

    assert _cors_layer_count(valid_driver.server_app) == 1


def test_managed_prompt_manifest_is_the_single_jev_resource() -> None:
    prompt_resources = build_managed_prompt_resources()
    assert len(prompt_resources) == 1
    assert prompt_resources[0].resource_id == "komari_decision"
    assert prompt_resources[0].display_name == prompt_display_name("komari_decision")


def test_managed_config_manifest_binds_each_resource_to_its_own_schema() -> None:
    resources = build_managed_config_resources()
    assert [resource.resource_id for resource in resources] == [
        spec.resource_id for spec in MANAGED_CONFIG_SPECS
    ]
    assert all(resource.resource_id != "komari_management" for resource in resources)
    assert len({spec.schema_cls for spec in MANAGED_CONFIG_SPECS}) == 14


@pytest.mark.asyncio
async def test_production_config_routes_do_not_expose_management_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    install_in_memory_config_managers(monkeypatch)
    api_app = FastAPI()
    config = _management_config()
    assert mount_management_api(api_app, config=config, logger=_FakeLogger()) is True
    headers = {
        "Authorization": f"Bearer {_TEST_TOKEN}",
        "X-Komari-Change-Reason": "test-retired-resource",
        "If-Match": '"1"',
    }
    base = "/api/v2/komari-management-config/resources/komari_management"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app),
        base_url="http://management.test",
    ) as client:
        detail = await client.get(base, headers=headers)
        write = await client.patch(
            f"{base}/fields/api_credentials",
            headers=headers,
            json={"value": []},
        )
        reload_response = await client.post(f"{base}/reload", headers=headers)
    assert detail.status_code == 404
    assert write.status_code == 404
    assert reload_response.status_code == 404


# ---------------------------------------------------------------------------
# FIX-SEARCH-CUSTOM-CONFIG: 生产清单必须暴露 search / custom 配置资源，且真实
# 路由能端到端管理它们。唯一被替换的接缝是配置管理器工厂；Schema 全部是生产
# 类，因此默认构造与 PATCH 校验都是真实的。
# ---------------------------------------------------------------------------


def _config_headers(
    *,
    request_id: str | None = None,
    if_match: str | None = None,
) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {_TEST_TOKEN}"}
    if request_id is not None:
        headers["X-Komari-Change-Reason"] = "verify config resource registration"
        headers["X-Request-ID"] = request_id
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


@pytest.mark.asyncio
async def test_production_config_routes_manage_search_and_custom_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两个资源必须可列、可读、可写、可重载，且秘密值全程只露掩码。"""
    registry: InMemoryConfigManagerRegistry = install_in_memory_config_managers(
        monkeypatch
    )
    audit_events: list[ManagementAuditEvent] = []

    async def _record_audit(event: ManagementAuditEvent) -> None:
        audit_events.append(event)

    # 只替换缺省落盘审计的写入接缝：事件内容与两阶段语义全部走生产实现。
    monkeypatch.setattr(
        "komari_bot.management.management_mounting.record_management_audit_event",
        _record_audit,
    )
    api_app = FastAPI()
    config = _management_config()
    assert mount_management_api(api_app, config=config, logger=_FakeLogger()) is True

    prefix = "/api/v2/komari-management-config/resources"
    search_base = f"{prefix}/komari_search"
    custom_base = f"{prefix}/komari_custom"

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app),
        base_url="http://management.test",
    ) as client:
        listed = await client.get(prefix, headers=_config_headers())
        search_detail = await client.get(search_base, headers=_config_headers())
        custom_detail = await client.get(custom_base, headers=_config_headers())
        search_updated = await client.patch(
            f"{search_base}/fields/max_results",
            headers=_config_headers(
                request_id="search-field-update",
                if_match=search_detail.headers["etag"],
            ),
            json={"value": 7},
        )
        custom_updated = await client.patch(
            f"{custom_base}/fields/list_chunk_size",
            headers=_config_headers(
                request_id="custom-field-update",
                if_match=custom_detail.headers["etag"],
            ),
            json={"value": 37},
        )
        search_refetched = await client.get(search_base, headers=_config_headers())
        custom_refetched = await client.get(custom_base, headers=_config_headers())
        key_updated = await client.patch(
            f"{search_base}/fields/search_api_key",
            headers=_config_headers(
                request_id="search-secret-update",
                if_match=search_refetched.headers["etag"],
            ),
            json={"value": _SENTINEL_SEARCH_API_KEY},
        )
        key_refetched = await client.get(search_base, headers=_config_headers())
        search_reload = await client.post(
            f"{search_base}/reload",
            headers=_config_headers(request_id="search-reload"),
        )
        custom_reload = await client.post(
            f"{custom_base}/reload",
            headers=_config_headers(request_id="custom-reload"),
        )

    assert listed.status_code == 200
    items = {item["resource_id"]: item for item in listed.json()["items"]}
    assert items["komari_search"]["display_name"] == "Komari Search"
    assert items["komari_custom"]["display_name"] == "Komari Custom"
    assert set(items) == {spec.resource_id for spec in MANAGED_CONFIG_SPECS}

    # 清单必须把每个资源标识绑到它自己的生产 Schema。
    assert ("komari_search", SearchConfigSchema) in registry.factory_calls
    assert search_detail.status_code == 200
    assert custom_detail.status_code == 200
    assert search_detail.json()["config_source"] == "memory:komari_search"
    assert custom_detail.json()["config_source"] == "memory:komari_custom"

    assert search_updated.status_code == 200
    assert search_updated.json()["values"]["max_results"] == 7
    assert search_refetched.json()["values"]["max_results"] == 7
    assert custom_updated.status_code == 200
    assert custom_updated.json()["values"]["list_chunk_size"] == 37
    assert custom_refetched.json()["values"]["list_chunk_size"] == 37

    assert key_updated.status_code == 200
    assert ("search_api_key", _SENTINEL_SEARCH_API_KEY) in (
        registry.managers["komari_search"].update_calls
    )
    assert key_updated.json()["values"]["search_api_key"] == "******"
    key_state = key_updated.json()["field_states"]["search_api_key"]
    assert key_state["configured_value"] == "******"
    assert key_state["effective_value"] == "******"
    assert key_refetched.json()["values"]["search_api_key"] == "******"

    custom_states = custom_detail.json()["field_states"]
    for field_name in _CUSTOM_IMMEDIATE_FIELDS:
        assert custom_states[field_name]["apply_mode"] == "immediate"
        assert custom_states[field_name]["effective_source"] == "dynamic_config"
        assert custom_states[field_name]["restart_required"] is False
    assert custom_states["redis_db"]["apply_mode"] == "restart"
    assert custom_states["redis_db"]["effective_value"] is None
    assert custom_states["redis_db"]["effective_source"] == "process_startup_snapshot"
    assert custom_states["redis_db"]["restart_required"] is True

    assert search_reload.status_code == 200
    assert custom_reload.status_code == 200
    assert registry.managers["komari_search"].reload_count == 1
    assert registry.managers["komari_custom"].reload_count == 1

    # 审计要真实记录本次秘密字段写入，且绝不回显秘密正文。
    audited_fields = [event.field_name for event in audit_events]
    assert "search_api_key" in audited_fields, audited_fields
    serialized_audit = json.dumps(
        [event.to_dict() for event in audit_events],
        ensure_ascii=False,
    )
    assert _SENTINEL_SEARCH_API_KEY not in serialized_audit


def test_management_config_schema_is_not_a_managed_resource() -> None:
    """ADR-0017：管理插件自身只读 dotenv，绝不出现在受管资源里。"""
    assert "komari_management" not in {
        spec.resource_id for spec in MANAGED_CONFIG_SPECS
    }
    assert isinstance(build_managed_config_resources(), tuple)
