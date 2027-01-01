"""Komari Management API 挂载测试。"""

from __future__ import annotations

from dataclasses import replace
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
from komari_bot.plugins.komari_roulette.management_api import (
    register_roulette_management_api,
)
from komari_bot.plugins.komari_search.api import register_search_api
from komari_bot.plugins.user_ban.api import register_user_ban_api
from tests.config.prompt_field_contract import (
    make_managed_prompt_resource,
    prompt_display_name,
)
from tests.management.management_mounting_support import MANAGEMENT_PREFIXES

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


def _build_full_components() -> ManagementApiComponents:
    """含真实轮盘控制面注册器的组件集合（十二个根本齐备）。"""
    return replace(
        _build_components(),
        register_roulette_management_api=register_roulette_management_api,
        roulette_observation_getter=_noop_roulette_observation_getter,
    )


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
    security_schemes = schema["components"]["securitySchemes"]
    assert any(
        item.get("type") == "http" and item.get("scheme") == "bearer"
        for item in security_schemes.values()
    )
    assert logger.warning_messages == []


@pytest.mark.asyncio
async def test_startup_log_lists_all_mounted_management_prefixes() -> None:
    """启动日志如实列出全部已挂载前缀，不再遗漏三个已生效入口。"""
    api_app = _build_api_app()
    logger = _FakeLogger()
    config = ManagementConfig.model_validate(
        {
            "komari_management_api_enabled": True,
            "komari_management_api_credentials": _credentials(),
            "komari_management_api_allowed_origins": [],
        }
    )

    assert register_management_api_for_driver(
        driver=_FakeDriver("fastapi", api_app),
        config=config,
        component_loader=_build_full_components,
        logger=logger,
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
