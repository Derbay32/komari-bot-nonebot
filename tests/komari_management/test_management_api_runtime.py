"""Komari Management API 挂载测试。"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from komari_bot.plugins.character_binding.management_api import (
    register_character_binding_repair_api,
)
from komari_bot.plugins.group_admission import register_group_admission_api
from komari_bot.plugins.komari_decision import register_decision_api
from komari_bot.plugins.komari_help.api import register_help_api
from komari_bot.plugins.komari_knowledge.api import register_knowledge_api
from komari_bot.plugins.komari_management.api_runtime import (
    ManagementApiComponents,
    register_management_api_for_driver,
)
from komari_bot.plugins.komari_management.config_schema import ManagementConfig
from komari_bot.plugins.komari_management.managed_resources import (
    ManagedConfigResource,
)
from komari_bot.plugins.komari_search.api import register_search_api
from komari_bot.plugins.user_ban.api import register_user_ban_api
from tests.config.prompt_field_contract import (
    make_managed_prompt_resource,
    prompt_display_name,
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


def _noop_roulette_registrar(*_args: object, **_kwargs: object) -> None:
    """Dummy roulette management registrar for the shared DI matrix."""


def _noop_roulette_observation_getter() -> None:
    """Dummy roulette observation getter for the shared DI matrix."""


def _build_components() -> ManagementApiComponents:
    return ManagementApiComponents(
        register_group_admission_api=register_group_admission_api,
        register_knowledge_api=register_knowledge_api,
        knowledge_engine_getter=lambda: None,
        register_help_api=register_help_api,
        help_engine_getter=lambda: None,
        register_search_api=register_search_api,
        register_user_ban_api=register_user_ban_api,
        user_ban_service_getter=lambda: None,
        register_character_binding_repair_api=register_character_binding_repair_api,
        character_binding_repair_service_getter=lambda: None,
        register_roulette_management_api=_noop_roulette_registrar,
        roulette_observation_getter=_noop_roulette_observation_getter,
        register_decision_api=register_decision_api,
        config_resources=(
            ManagedConfigResource(
                resource_id="komari_management",
                display_name="Komari Management",
                manager_getter=lambda: _FakeConfigManager(),
            ),
        ),
        prompt_resources=(
            make_managed_prompt_resource(
                "komari_decision",
                prompt_display_name("komari_decision"),
            ),
        ),
    )


def test_management_components_require_binding_repair_fields() -> None:
    """TSK-280 两个组件字段必填：不得用 _noop 注册默认兼容旧构造。"""
    parameters = inspect.signature(ManagementApiComponents).parameters
    for name in (
        "register_character_binding_repair_api",
        "character_binding_repair_service_getter",
    ):
        assert name in parameters, name
        assert parameters[name].default is inspect.Parameter.empty, name


def test_management_components_require_roulette_fields() -> None:
    """TSK-279 C2 两个组件字段必填：不得用 _noop 注册默认兼容旧构造。"""
    parameters = inspect.signature(ManagementApiComponents).parameters
    for name in (
        "register_roulette_management_api",
        "roulette_observation_getter",
    ):
        assert name in parameters, name
        assert parameters[name].default is inspect.Parameter.empty, name


@pytest.mark.asyncio
async def test_register_management_api_for_fastapi_driver(app: App) -> None:
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": _credentials(),
            "komari_management_api_allowed_origins": ["https://ui.example.com"],
        }
    )

    registered = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        component_loader=_build_components,
        logger=logger,
    )

    assert registered is True

    async with app.test_server(asgi=cast("Any", api_app)) as ctx:
        client = ctx.get_client()
        docs = await client.get("/api/docs")
        schema_response = await client.get("/api/openapi.json")
        retired_scene_list = await client.get("/api/v2/komari-decision-scenes/scenes")
        retired_scene_sync = await client.post("/api/v2/komari-decision-scenes/sync")
        retired_fulfillment_list = await client.get(
            "/api/v2/reply-fulfillments/fulfillments"
        )
        retired_fulfillment_confirm = await client.post(
            "/api/v2/reply-fulfillments/fulfillments/reply-1/confirm-delivered"
        )

    assert docs.status_code == 200
    assert schema_response.status_code == 200
    schema = schema_response.json()
    assert not [
        path
        for path in schema["paths"]
        if path.startswith("/api/v2/komari-decision-scenes")
    ]
    assert retired_scene_list.status_code == 404
    assert retired_scene_sync.status_code == 404
    assert retired_fulfillment_list.status_code == 404
    assert retired_fulfillment_confirm.status_code == 404
    assert "/api/v2/komari-knowledge/knowledge" in schema["paths"]
    assert "/api/v2/komari-help/help" in schema["paths"]
    assert "/api/v2/agent-run-logs/runs" not in schema["paths"]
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
    assert not [
        path for path in schema["paths"] if "reply-fulfillment" in path
    ], "回复履约对账端点已随 TSK-227 退役，不得出现在 OpenAPI"
    assert "/api/v2/character-bindings/repair/diagnose" in schema["paths"]
    assert "/api/llm-provider/v1/reply-logs" not in schema["paths"]
    security_schemes = schema["components"]["securitySchemes"]
    assert any(
        item.get("type") == "http" and item.get("scheme") == "bearer"
        for item in security_schemes.values()
    )
    assert logger.info_messages[-2] == (
        "[Komari Management] 管理 API 已注册: "
        "/api/v2/komari-knowledge, /api/v2/komari-help, "
        "/api/v2/komari-search, "
        "/api/v2/komari-management-config, /api/v2/komari-management-prompt, "
        "/api/v2/komari-announce, "
        "/api/v2/komari-agent, "
        "/api/v2/komari-user-bans, /api/v2/group-admission"
    )
    assert logger.info_messages[-1] == (
        "[Komari Management] 管理文档入口: docs=/api/docs, openapi=/api/openapi.json"
    )
    assert logger.warning_messages == []


@pytest.mark.asyncio
async def test_registered_api_keeps_startup_credentials_until_restart(app: App) -> None:
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": _credentials("old-token-00000000"),
            "komari_management_api_allowed_origins": [],
        }
    )

    registered = register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        component_loader=_build_components,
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
        component_loader=_build_components,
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
    config = ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": [
                {
                    "credential_id": "dashboard-reader",
                    "token": "read-only-token-000000",
                    "permissions": [
                        "knowledge:read",
                        "help:read",
                        "search:read",
                        "config:read",
                        "prompt:read",
                        "announce:read",
                        "user_ban:read",
                    ],
                }
            ],
            "komari_management_api_allowed_origins": [],
        }
    )
    assert register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        component_loader=_build_components,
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
                "/api/v2/komari-management-config/resources/komari_management/fields/plugin_enable",
                headers=headers,
                json={"value": False},
            ),
            await client.patch(
                "/api/v2/komari-management-prompt/resources/komari_decision/fields/role_description",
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
        config=ManagementConfig.model_validate(
            {
                "komari_management_api_enabled": False,
                "komari_management_api_credentials": _credentials(),
                "komari_management_api_allowed_origins": [],
            }
        ),
        component_loader=_build_components,
        logger=logger,
    )

    assert registered is False
    assert logger.info_messages == ["[Komari Management] 管理 API 未启用，跳过注册"]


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
        component_loader=_build_components,
        logger=logger,
    )
    assert registered_missing_token is False
    assert "未配置有效管理凭据" in logger.warning_messages[0]

    non_fastapi_logger = _FakeLogger()
    registered_non_fastapi = register_management_api_for_driver(
        driver=_FakeDriver("aiohttp"),
        config=ManagementConfig.model_validate(
            {
                "komari_management_api_enabled": True,
                "komari_management_api_credentials": _credentials(),
                "komari_management_api_allowed_origins": [],
            }
        ),
        component_loader=_build_components,
        logger=non_fastapi_logger,
    )
    assert registered_non_fastapi is False
    assert any(
        "当前驱动不是 FastAPI" in message
        for message in non_fastapi_logger.warning_messages
    )


@pytest.mark.parametrize("server_app", [None, object()])
def test_driver_type_label_cannot_substitute_for_fastapi_app(server_app: object) -> None:
    logger = _FakeLogger()

    def unexpected_component_load() -> ManagementApiComponents:
        pytest.fail("unsupported server applications must not load management components")

    registered = register_management_api_for_driver(
        driver=SimpleNamespace(type="fastapi", server_app=server_app),
        config=ManagementConfig.model_validate({
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": _credentials(),
        }),
        component_loader=unexpected_component_load,
        logger=logger,
    )
    assert registered is False
    assert any("当前驱动不是 FastAPI" in message for message in logger.warning_messages)
