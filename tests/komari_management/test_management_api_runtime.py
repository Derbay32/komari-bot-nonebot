"""Komari Management 运行期装配与挂载测试（TSK-269 声明式装配入口）。

TSK-269 起装配只有两个公开入口：:func:`mount_management_api`（对任意 FastAPI
应用挂载完整管理面）与 :func:`register_management_api_for_driver`（驱动级启停
门禁）。全部断言只穿过这两个入口与真实 HTTP 状态码，不再构造组件传参袋。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import httpx
import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from komari_bot.management.management_mounting import mounted_management_prefixes
from komari_bot.plugins.komari_management.api_runtime import (
    MANAGED_CONFIG_SPECS,
    MANAGEMENT_ROUTE_SPECS,
    ManagementRouteContext,
    ManagementRouteMountSpec,
    mount_management_api,
    register_management_api_for_driver,
)
from komari_bot.plugins.komari_management.config_schema import ManagementConfig
from tests.management.management_mounting_support import (
    MANAGEMENT_PREFIXES,
    install_in_memory_config_managers,
)

if TYPE_CHECKING:
    from nonebug import App


class _FakeDriver:
    def __init__(self, driver_type: str, server_app: FastAPI | None = None) -> None:
        self.type = driver_type
        self.server_app = server_app


class _FakeLogger:
    def __init__(self) -> None:
        self.info_messages: list[str] = []
        self.warning_messages: list[str] = []

    @staticmethod
    def _render(message: str, args: tuple[object, ...]) -> str:
        if not args:
            return message
        try:
            return message.format(*args)
        except Exception:
            try:
                return message % args
            except Exception:
                return " ".join([message, *(str(arg) for arg in args)])

    def info(self, message: str, *args: object) -> None:
        self.info_messages.append(self._render(message, args))

    def warning(self, message: str, *args: object) -> None:
        self.warning_messages.append(self._render(message, args))


class _FakeConfigSchema(BaseModel):
    plugin_enable: bool = True


class _FakeConfigManager:
    @property
    def config_source(self) -> str:
        return "postgres:komari_plugin_configs/komari_management"

    @property
    def config_schema(self) -> type[BaseModel]:
        return _FakeConfigSchema

    def get_cached_versioned_snapshot_or_none(self) -> Any:
        from datetime import UTC, datetime

        from komari_bot.plugins.config_manager import ConfigSnapshot

        return ConfigSnapshot(
            value=_FakeConfigSchema(),
            revision=1,
            updated_at=datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC),
        )

    async def get_fresh_snapshot_async(self) -> Any:
        return self.get_cached_versioned_snapshot_or_none()

    async def update_field_strict_async(
        self,
        field_name: str,
        value: object,
        *,
        expected_revision: int,
    ) -> Any:
        del field_name, value, expected_revision
        return self.get_cached_versioned_snapshot_or_none()

    async def reload_snapshot_async(self) -> Any:
        return self.get_cached_versioned_snapshot_or_none()


def _build_api_app() -> FastAPI:
    return FastAPI(
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
        redoc_url=None,
    )


def _credentials(
    token: str = "secret-token-00000000",
    *,
    permissions: list[str] | None = None,
) -> list[dict[str, object]]:
    return [
        {
            "credential_id": "test-operator",
            "token": token,
            "permissions": permissions or ["*"],
        }
    ]


def _config(
    *,
    enabled: bool = True,
    token: str = "secret-token-00000000",
    permissions: list[str] | None = None,
    origins: list[str] | None = None,
) -> ManagementConfig:
    return ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": enabled,
            "komari_management_api_credentials": _credentials(
                token,
                permissions=permissions,
            ),
            "komari_management_api_allowed_origins": origins or [],
        }
    )


def test_managed_config_manifest_declares_the_fourteen_production_resources() -> None:
    """声明式受管资源清单是 14 个业务配置表，且绝不含管理插件自身。"""
    assert len(MANAGED_CONFIG_SPECS) == 14
    resource_ids = [spec.resource_id for spec in MANAGED_CONFIG_SPECS]
    assert len(set(resource_ids)) == 14
    assert "komari_management" not in resource_ids
    assert resource_ids == [
        "komari_context",
        "komari_memory",
        "komari_chat",
        "komari_knowledge",
        "komari_help",
        "embedding_provider",
        "group_history_summary",
        "komari_decision",
        "komari_sentry",
        "sr",
        "komari_roulette",
        "user_data",
        "komari_search",
        "komari_custom",
    ]


def test_route_manifest_declares_the_twelve_adapters_in_production_order() -> None:
    """声明式路由清单覆盖十二个适配器，顺序与生产挂载顺序一致。"""
    assert len(MANAGEMENT_ROUTE_SPECS) == 12
    assert [spec.mount_id for spec in MANAGEMENT_ROUTE_SPECS] == [
        "knowledge",
        "help",
        "search",
        "user_ban",
        "group_admission",
        "character_binding",
        "roulette",
        "decision",
        "config",
        "prompt",
        "dsh",
        "announce",
    ]
    assert all(callable(spec.mount) for spec in MANAGEMENT_ROUTE_SPECS)


def test_route_manifest_declares_every_plugin_its_mount_requires() -> None:
    """每条声明都登记它 require() 的插件；受管资源声明也必须如实登记。"""
    requirements = {spec.mount_id: spec.required_plugins for spec in MANAGEMENT_ROUTE_SPECS}

    assert requirements["announce"] == ("group_admission",)
    assert requirements["config"] == ("komari_chat",)
    assert requirements["prompt"] == ("komari_decision",)


def test_narrowed_route_specs_never_build_default_managed_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """未挂载 config/prompt 时不得构造受管资源（仅在对应声明内按需构造）。"""
    from komari_bot.plugins.komari_management import api_runtime

    built: list[str] = []

    def _unexpected_config() -> Any:
        built.append("config")
        raise AssertionError("未挂载 config 时不得构造受管配置资源")  # noqa: TRY003

    def _unexpected_prompt() -> Any:
        built.append("prompt")
        raise AssertionError("未挂载 prompt 时不得构造受管 Prompt 资源")  # noqa: TRY003

    monkeypatch.setattr(
        api_runtime, "build_managed_config_resources", _unexpected_config
    )
    monkeypatch.setattr(
        api_runtime, "build_managed_prompt_resources", _unexpected_prompt
    )

    def _probe(_context: ManagementRouteContext) -> None:
        return None

    api_app = _build_api_app()
    mounted = mount_management_api(
        api_app,
        config=_config(),
        logger=_FakeLogger(),
        route_specs=(
            ManagementRouteMountSpec(
                mount_id="probe",
                required_plugins=(),
                mount=_probe,
            ),
        ),
    )

    assert mounted is True
    assert built == []


def test_managed_resources_built_after_their_route_spec_requires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受管资源必须在对应路由声明的 ``require()`` 之后才按需构造。"""
    from komari_bot.plugins.komari_management import api_runtime

    order: list[str] = []
    real_config = api_runtime.build_managed_config_resources
    real_prompt = api_runtime.build_managed_prompt_resources

    def _require(plugin_name: str) -> None:
        order.append(f"require:{plugin_name}")

    def _build_config() -> Any:
        order.append("build:config")
        return real_config()

    def _build_prompt() -> Any:
        order.append("build:prompt")
        return real_prompt()

    monkeypatch.setattr(api_runtime, "_require_plugin", _require)
    monkeypatch.setattr(api_runtime, "build_managed_config_resources", _build_config)
    monkeypatch.setattr(api_runtime, "build_managed_prompt_resources", _build_prompt)
    install_in_memory_config_managers(monkeypatch)

    api_app = _build_api_app()
    assert mount_management_api(api_app, config=_config(), logger=_FakeLogger()) is True

    assert order.count("build:config") == 1
    assert order.count("build:prompt") == 1
    assert order.index("require:komari_chat") < order.index("build:config")
    # 取最后一次 komari_decision 的 require：prompt 声明自己也要装载它。
    last_decision_require = len(order) - 1 - order[::-1].index("require:komari_decision")
    assert last_decision_require < order.index("build:prompt")
    assert set(mounted_management_prefixes(api_app)) == set(MANAGEMENT_PREFIXES)


def test_repeat_mount_does_not_duplicate_startup_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """幂等重复挂载零新增路由时不重复输出启动日志。"""
    install_in_memory_config_managers(monkeypatch)
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = _config(origins=["https://ui.example.com"])

    assert mount_management_api(api_app, config=config, logger=logger) is True
    first_logs = list(logger.info_messages)
    assert any("管理 API 已注册" in message for message in first_logs)

    assert mount_management_api(api_app, config=config, logger=logger) is True

    assert logger.info_messages == first_logs


@pytest.mark.asyncio
async def test_mount_management_api_serves_every_prefix_and_managed_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """直接挂载任意 FastAPI 应用即得到全部十二个前缀与受管资源。"""
    registry = install_in_memory_config_managers(monkeypatch)
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = _config(origins=["https://ui.example.com"])

    assert mount_management_api(api_app, config=config, logger=logger) is True
    assert set(mounted_management_prefixes(api_app)) == set(MANAGEMENT_PREFIXES)
    assert logger.warning_messages == []

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app),
        base_url="http://management.test",
    ) as client:
        docs = await client.get("/api/docs")
        schema_response = await client.get("/api/openapi.json")
        resources = await client.get(
            "/api/v2/komari-management-config/resources",
            headers={"Authorization": "Bearer secret-token-00000000"},
        )
        prompts = await client.get(
            "/api/v2/komari-management-prompt/resources",
            headers={"Authorization": "Bearer secret-token-00000000"},
        )

    assert docs.status_code == 200
    assert schema_response.status_code == 200
    schema = schema_response.json()
    assert "/api/v2/komari-knowledge/knowledge" in schema["paths"]
    assert "/api/v2/komari-help/help" in schema["paths"]
    assert "/api/v2/komari-search/provider-descriptors" in schema["paths"]
    assert "/api/v2/komari-management-config/resources" in schema["paths"]
    assert "/api/v2/komari-management-prompt/resources" in schema["paths"]
    assert "/api/v2/komari-agent/providers" in schema["paths"]
    assert "/api/v2/komari-agent/providers/{provider}" in schema["paths"]
    assert "/api/v2/komari-agent/providers/{provider}/credential" in schema["paths"]
    assert "/api/v2/komari-agent/bindings/{kind}" in schema["paths"]
    assert "/api/v2/komari-agent/prompts/{kind}" in schema["paths"]
    assert "/api/v2/komari-announce/groups" in schema["paths"]
    assert "/api/v2/komari-announce/maintenance" in schema["paths"]
    assert "/api/v2/komari-decision/health" in schema["paths"]
    assert "/api/v2/komari-decision/decisions" in schema["paths"]
    assert "/api/v2/komari-user-bans/bans" in schema["paths"]
    assert "/api/v2/character-bindings/repair/diagnose" in schema["paths"]
    assert "/api/v2/komari-roulette/status" in schema["paths"]
    assert "/api/v2/group-admission/policy" in schema["paths"]
    security_schemes = schema["components"]["securitySchemes"]
    assert any(
        item.get("type") == "http" and item.get("scheme") == "bearer"
        for item in security_schemes.values()
    )

    assert resources.status_code == 200, resources.text
    listed = resources.json()
    assert [item["resource_id"] for item in listed["items"]] == [
        spec.resource_id for spec in MANAGED_CONFIG_SPECS
    ]
    assert listed["total"] == 14
    # 清单必须把每个资源标识绑到它自己的强类型 Schema（无重复、无管理插件自身）。
    assert registry.factory_calls == [
        (spec.resource_id, spec.schema_cls) for spec in MANAGED_CONFIG_SPECS
    ]
    assert prompts.status_code == 200, prompts.text
    assert [item["resource_id"] for item in prompts.json()["items"]] == [
        "komari_decision"
    ]


def test_mount_management_api_is_idempotent() -> None:
    """重复挂载不复制路由、不重建 CORS，前缀集合保持稳定。"""
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = _config(origins=["https://ui.example.com"])

    assert mount_management_api(api_app, config=config, logger=logger) is True
    routes_after_first = list(api_app.routes)
    prefixes_after_first = mounted_management_prefixes(api_app)
    cors_layers = sum(
        1 for layer in api_app.user_middleware if layer.cls is CORSMiddleware
    )
    assert cors_layers == 1

    assert mount_management_api(api_app, config=config, logger=logger) is True
    assert list(api_app.routes) == routes_after_first
    assert mounted_management_prefixes(api_app) == prefixes_after_first
    assert (
        sum(1 for layer in api_app.user_middleware if layer.cls is CORSMiddleware) == 1
    )


@pytest.mark.asyncio
async def test_register_management_api_for_fastapi_driver(app: App) -> None:
    api_app = _build_api_app()
    logger = _FakeLogger()

    registered = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=_config(origins=["https://ui.example.com"]),
        logger=logger,
    )

    assert registered is True

    async with app.test_server(asgi=cast("Any", api_app)) as ctx:
        client = ctx.get_client()
        docs = await client.get("/api/docs")
        schema_response = await client.get("/api/openapi.json")

    assert docs.status_code == 200
    assert schema_response.status_code == 200
    assert logger.warning_messages == []


def test_startup_log_lists_all_mounted_management_prefixes() -> None:
    """启动日志如实列出全部已挂载前缀，不再遗漏三个已生效入口。"""
    api_app = _build_api_app()
    logger = _FakeLogger()

    assert (
        register_management_api_for_driver(
            driver=_FakeDriver("fastapi", api_app),
            config=_config(),
            logger=logger,
        )
        is True
    )

    registered_lines = [
        message for message in logger.info_messages if "管理 API 已注册" in message
    ]
    assert len(registered_lines) == 1, logger.info_messages
    line = registered_lines[0]
    for prefix in MANAGEMENT_PREFIXES:
        assert prefix in line, f"启动日志遗漏前缀: {prefix}"
    assert line.count("/api/v2/") == len(MANAGEMENT_PREFIXES), line
    assert any("管理文档入口" in message for message in logger.info_messages)


@pytest.mark.asyncio
async def test_registered_api_keeps_startup_credentials_until_restart(app: App) -> None:
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = _config(token="old-token-00000000")

    registered = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        logger=logger,
    )

    assert registered is True
    async with app.test_server(asgi=cast("Any", api_app)) as ctx:
        client = ctx.get_client()
        before_rotation = await client.get(
            "/api/v2/komari-knowledge/knowledge",
            headers={"Authorization": "Bearer old-token-00000000"},
        )

        config.komari_management_api_credentials = ManagementConfig.model_validate(
            {
                "komari_management_api_credentials": _credentials("new-token-00000000"),
            }
        ).komari_management_api_credentials
        old_token_after_rotation = await client.get(
            "/api/v2/komari-knowledge/knowledge",
            headers={"Authorization": "Bearer old-token-00000000"},
        )
        new_token_after_rotation = await client.get(
            "/api/v2/komari-knowledge/knowledge",
            headers={"Authorization": "Bearer new-token-00000000"},
        )

    assert before_rotation.status_code == 503
    assert old_token_after_rotation.status_code == 503
    assert new_token_after_rotation.status_code == 401

    restarted_app = _build_api_app()
    assert register_management_api_for_driver(
        driver=_FakeDriver("fastapi", restarted_app),
        config=config,
        logger=logger,
    )
    async with app.test_server(asgi=cast("Any", restarted_app)) as ctx:
        client = ctx.get_client()
        old_after_restart = await client.get(
            "/api/v2/komari-knowledge/knowledge",
            headers={"Authorization": "Bearer old-token-00000000"},
        )
        new_after_restart = await client.get(
            "/api/v2/komari-knowledge/knowledge",
            headers={"Authorization": "Bearer new-token-00000000"},
        )
    assert old_after_restart.status_code == 401
    assert new_after_restart.status_code == 503


@pytest.mark.asyncio
async def test_read_only_credential_cannot_mutate_any_management_resource(
    app: App,
) -> None:
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = _config(
        token="read-only-token-000000",
        permissions=[
            "knowledge:read",
            "help:read",
            "search:read",
            "config:read",
            "prompt:read",
            "announce:read",
            "user_ban:read",
            "character_binding:read",
            "roulette:read",
            "decision:read",
        ],
    )
    assert register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        logger=logger,
    )
    headers = {
        "Authorization": "Bearer read-only-token-000000",
        "X-Komari-Change-Reason": "权限边界验证",
        "X-Request-ID": "read-only-boundary",
    }

    async with app.test_server(asgi=cast("Any", api_app)) as ctx:
        client = ctx.get_client()
        responses = [
            await client.post(
                "/api/v2/komari-knowledge/knowledge",
                headers=headers,
                json={"content": "测试", "keywords": ["测试"]},
            ),
            await client.post(
                "/api/v2/komari-help/help",
                headers=headers,
                json={"title": "测试", "content": "测试"},
            ),
            await client.patch(
                "/api/v2/komari-management-config/resources/komari_search"
                "/fields/max_results",
                headers=headers,
                json={"value": 7},
            ),
            await client.patch(
                "/api/v2/komari-management-prompt/resources/komari_decision"
                "/fields/role_description",
                headers=headers,
                json={"value": "测试"},
            ),
            await client.post(
                "/api/v2/komari-announce/maintenance",
                headers=headers,
                json={
                    "title": "测试",
                    "content": "测试",
                    "scheduled_time": "2026-07-17 03:00",
                    "group_ids": [1],
                },
            ),
            await client.post(
                "/api/v2/komari-user-bans/bans",
                headers=headers,
                json={"user_id": "10086", "scope": "chat"},
            ),
        ]

    assert [response.status_code for response in responses] == [403] * len(responses)


def test_register_management_api_skips_disabled_config() -> None:
    logger = _FakeLogger()

    registered = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", _build_api_app()),
        config=_config(enabled=False),
        logger=logger,
    )

    assert registered is False


def test_register_management_api_skips_missing_token_and_non_fastapi() -> None:
    logger = _FakeLogger()

    registered_missing_token = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", _build_api_app()),
        config=ManagementConfig.model_validate(
            {
                "komari_management_api_enabled": True,
                "komari_management_api_credentials": [],
                "komari_management_api_allowed_origins": [],
            }
        ),
        logger=logger,
    )
    assert registered_missing_token is False

    non_fastapi_logger = _FakeLogger()
    registered_non_fastapi = register_management_api_for_driver(
        driver=_FakeDriver("aiohttp"),
        config=_config(),
        logger=non_fastapi_logger,
    )
    assert registered_non_fastapi is False


@pytest.mark.parametrize("server_app", [None, object()])
def test_driver_type_label_cannot_substitute_for_fastapi_app(
    server_app: object,
) -> None:
    """非 FastAPI 应用绝不加载业务插件，也不执行任何挂载声明。"""
    logger = _FakeLogger()
    mounted: list[str] = []

    def unexpected_mount(_context: Any) -> None:
        mounted.append("unexpected")

    probe_specs = (
        ManagementRouteMountSpec(
            mount_id="probe",
            required_plugins=(),
            mount=unexpected_mount,
        ),
    )
    registered = register_management_api_for_driver(
        driver=SimpleNamespace(type="fastapi", server_app=server_app),
        config=_config(),
        route_specs=probe_specs,
        logger=logger,
    )
    assert registered is False
    assert mounted == []
