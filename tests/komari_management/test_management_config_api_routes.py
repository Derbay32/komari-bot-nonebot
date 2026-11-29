"""Komari Management 配置接口路由测试。"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import pytest
from fastapi import FastAPI

from komari_bot.config.typed_config import (
    Field as ConfigField,
)
from komari_bot.config.typed_config import (
    TypedConfigModel,
    ensure_typed_config_model,
    typed_model_config,
)
from komari_bot.plugins.config_manager import ConfigSnapshot
from komari_bot.plugins.komari_management.config_api import (
    API_PREFIX,
    register_config_api,
)
from komari_bot.plugins.komari_management.managed_resources import ManagedConfigResource
from tests.db.tsk190_legacy_config_support import (
    RETIRED_DECISION_CONFIG_FIELDS,
)

if TYPE_CHECKING:
    from nonebug import App
    from pydantic import BaseModel

    from komari_bot.management.management_audit import ManagementAuditEvent
    from komari_bot.plugins.komari_management.managed_resources import (
        ConfigManagerProtocol,
    )


class _ConfigSchema(TypedConfigModel):
    model_config = typed_model_config(
        json_schema_extra={
            "default_apply_mode": "immediate",
            "sections": [
                {
                    "section_id": "runtime",
                    "display_name": "运行控制",
                    "order": 20,
                },
                {
                    "section_id": "access",
                    "display_name": "访问凭据",
                    "order": 10,
                },
                {
                    "section_id": "advanced",
                    "display_name": "高级设置",
                    "order": 10,
                },
            ],
        },
    )

    plugin_enable: bool = ConfigField(
        default=True,
        description="插件启用状态",
        json_schema_extra={"section_id": "runtime"},
    )
    api_credentials: list[dict[str, object]] = ConfigField(
        default_factory=lambda: [{"credential_id": "管理后台"}],
        description="具名管理凭据列表",
        json_schema_extra={"secret": True, "section_id": "access"},
    )
    embedding_api_key: str = ConfigField(
        default="embedding-secret",
        description="嵌入 API 密钥",
        json_schema_extra={"secret": True, "section_id": "access"},
    )
    db_password: str = ConfigField(
        default="database-secret",
        description="数据库密码",
        json_schema_extra={"secret": True, "section_id": "access"},
    )
    dsn: str = ConfigField(
        default="https://sentry-canary@example.invalid/1",
        description="Sentry DSN",
        json_schema_extra={"secret": True, "section_id": "access"},
    )
    monkey_mode: str = ConfigField(
        default="visible",
        description="名称含 key 但不是秘密的普通字段",
    )
    api_allowed_origins: list[str] = ConfigField(
        default_factory=lambda: ["https://old.example.com"],
        description="管理接口 CORS Origin",
        json_schema_extra={"apply_mode": "restart", "section_id": "runtime"},
    )
    last_updated: str = ConfigField(
        default="2026-04-14T00:00:00+08:00",
        description="最后更新时间",
    )


class _LegacyConfigSchema(TypedConfigModel):
    model_config = typed_model_config(
        json_schema_extra={"default_apply_mode": "immediate"},
    )

    plugin_enable: bool = ConfigField(default=True, description="插件启用状态")


class _FakeConfigManager:
    def __init__(self) -> None:
        self.config = _ConfigSchema()
        self.config_source = "postgres:komari_plugin_configs/komari_management"
        self.reload_count = 0
        self.revision = 1
        self.updated_at = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)

    @property
    def config_schema(self) -> type[BaseModel]:
        return _ConfigSchema

    def get_cached_versioned_snapshot_or_none(self) -> ConfigSnapshot | None:
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )

    async def get_fresh_snapshot_async(self) -> ConfigSnapshot:
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )

    async def update_field_strict_async(
        self,
        field_name: str,
        value: object,
        *,
        expected_revision: int,
    ) -> ConfigSnapshot | None:
        if expected_revision != self.revision:
            return None
        data = self.config.model_dump()
        if field_name not in data:
            detail = f"未知的配置字段: {field_name}"
            raise ValueError(detail)
        data[field_name] = value
        self.config = _ConfigSchema(**data)
        self.revision += 1
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )

    async def reload_snapshot_async(self) -> ConfigSnapshot:
        self.reload_count += 1
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )


class _ConflictConfigManager(_FakeConfigManager):
    async def update_field_strict_async(
        self,
        field_name: str,
        value: object,
        *,
        expected_revision: int,
    ) -> ConfigSnapshot | None:
        del field_name, value, expected_revision
        return None


class _StaticConfigManager:
    def __init__(self, config: BaseModel) -> None:
        self.config = config
        self.config_source = "postgresql:test_config:static"
        self.revision = 1
        self.updated_at = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)

    @property
    def config_schema(self) -> type[BaseModel]:
        return type(self.config)

    def get_cached_versioned_snapshot_or_none(self) -> ConfigSnapshot | None:
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )

    async def get_fresh_snapshot_async(self) -> ConfigSnapshot:
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )

    async def update_field_strict_async(
        self,
        field_name: str,
        value: object,
        *,
        expected_revision: int,
    ) -> ConfigSnapshot | None:
        del field_name, value, expected_revision
        return self.get_cached_versioned_snapshot_or_none()

    async def reload_snapshot_async(self) -> ConfigSnapshot:
        return ConfigSnapshot(
            value=self.config,
            revision=self.revision,
            updated_at=self.updated_at,
        )


def _write_headers(request_id: str, *, if_match: str | None = None) -> dict[str, str]:
    headers = {
        "Authorization": "Bearer secret-token-00000000",
        "X-Komari-Change-Reason": "验证配置变更",
        "X-Request-ID": request_id,
    }
    if if_match is not None:
        headers["If-Match"] = if_match
    return headers


def _build_app(
    manager: ConfigManagerProtocol,
    audit_events: list[ManagementAuditEvent] | None = None,
) -> FastAPI:
    async def _record_audit(event: ManagementAuditEvent) -> None:
        if audit_events is not None:
            audit_events.append(event)

    api_app = FastAPI()
    register_config_api(
        api_app,
        api_token=[
            {
                "credential_id": "config-api-operator",
                "token": "secret-token-00000000",
                "permissions": ["*"],
            }
        ],
        allowed_origins=["https://ui.example.com"],
        resources=(
            ManagedConfigResource(
                resource_id="komari_management",
                display_name="Komari Management",
                manager_getter=lambda: manager,
            ),
        ),
        audit_recorder=_record_audit,
    )
    return api_app


@pytest.mark.asyncio
async def test_config_routes_require_token_and_list_resources(app: App) -> None:
    manager = _FakeConfigManager()
    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        client = ctx.get_client()
        unauthorized = await client.get(f"{API_PREFIX}/resources")
        listed = await client.get(
            f"{API_PREFIX}/resources",
            headers={"Authorization": "Bearer secret-token-00000000"},
        )

    assert unauthorized.status_code == 401
    assert listed.status_code == 200
    payload = listed.json()
    assert payload["total"] == 1
    assert payload["items"][0]["resource_id"] == "komari_management"
    assert payload["items"][0]["config_source"] == manager.config_source
    assert payload["items"][0]["sections"] == [
        {
            "section_id": "access",
            "display_name": "访问凭据",
            "order": 10,
        },
        {
            "section_id": "advanced",
            "display_name": "高级设置",
            "order": 10,
        },
        {
            "section_id": "runtime",
            "display_name": "运行控制",
            "order": 20,
        },
    ]
    assert payload["items"][0]["field_descriptions"] == {
        "api_allowed_origins": "管理接口 CORS Origin",
        "api_credentials": "具名管理凭据列表",
        "db_password": "数据库密码",
        "dsn": "Sentry DSN",
        "embedding_api_key": "嵌入 API 密钥",
        "last_updated": "最后更新时间",
        "monkey_mode": "名称含 key 但不是秘密的普通字段",
        "plugin_enable": "插件启用状态",
    }
    assert payload["items"][0]["field_metadata"]["dsn"] == {
        "secret": True,
        "apply_mode": "immediate",
        "section_id": "access",
    }
    assert payload["items"][0]["field_metadata"]["api_allowed_origins"] == {
        "secret": False,
        "apply_mode": "restart",
        "section_id": "runtime",
    }
    assert payload["items"][0]["field_metadata"]["monkey_mode"]["section_id"] is None


@pytest.mark.asyncio
async def test_config_routes_support_detail_reload_and_field_update(app: App) -> None:
    manager = _FakeConfigManager()
    audit_events: list[ManagementAuditEvent] = []
    read_headers = {"Authorization": "Bearer secret-token-00000000"}

    async with app.test_server(
        asgi=cast("Any", _build_app(manager, audit_events))
    ) as ctx:
        client = ctx.get_client()
        detail = await client.get(
            f"{API_PREFIX}/resources/komari_management", headers=read_headers
        )
        updated = await client.patch(
            f"{API_PREFIX}/resources/komari_management/fields/api_credentials",
            json={"value": [{"credential_id": "updated-operator"}]},
            headers=_write_headers(
                "config-credentials-update",
                if_match=detail.headers["etag"],
            ),
        )
        restart_updated = await client.patch(
            f"{API_PREFIX}/resources/komari_management/fields/api_allowed_origins",
            json={"value": ["https://new.example.com"]},
            headers=_write_headers(
                "config-origin-update",
                if_match=updated.headers["etag"],
            ),
        )
        reloaded = await client.post(
            f"{API_PREFIX}/resources/komari_management/reload",
            headers=_write_headers("config-reload"),
        )

    assert detail.status_code == 200
    assert detail.headers["etag"] == '"1"'
    assert detail.json()["revision"] == 1
    assert detail.json()["sections"] == [
        {
            "section_id": "access",
            "display_name": "访问凭据",
            "order": 10,
        },
        {
            "section_id": "advanced",
            "display_name": "高级设置",
            "order": 10,
        },
        {
            "section_id": "runtime",
            "display_name": "运行控制",
            "order": 20,
        },
    ]
    assert detail.json()["values"]["api_credentials"] == "******"
    assert detail.json()["values"]["embedding_api_key"] == "******"
    assert detail.json()["values"]["db_password"] == "******"
    assert detail.json()["values"]["dsn"] == "******"
    assert detail.json()["values"]["monkey_mode"] == "visible"
    assert detail.json()["values"]["plugin_enable"] is True
    assert detail.json()["values"]["last_updated"] == "2026-04-14T00:00:00+08:00"
    assert detail.json()["config_source"] == manager.config_source
    assert (
        detail.json()["field_descriptions"]["api_credentials"]
        == "具名管理凭据列表"
    )
    assert updated.status_code == 200
    assert updated.json()["values"]["api_credentials"] == "******"
    assert (
        updated.json()["field_descriptions"]["api_credentials"]
        == "具名管理凭据列表"
    )
    assert updated.json()["field_states"]["api_credentials"] == {
        "secret": True,
        "apply_mode": "immediate",
        "configured_value": "******",
        "effective_value": "******",
        "source": manager.config_source,
        "effective_source": "dynamic_config",
        "restart_required": False,
    }
    assert restart_updated.status_code == 200
    assert restart_updated.json()["field_states"]["api_allowed_origins"] == {
        "secret": False,
        "apply_mode": "restart",
        "configured_value": ["https://new.example.com"],
        "effective_value": None,
        "source": manager.config_source,
        "effective_source": "process_startup_snapshot",
        "restart_required": True,
    }
    assert reloaded.status_code == 200
    assert reloaded.json()["values"]["api_credentials"] == "******"
    assert reloaded.json()["field_descriptions"]["plugin_enable"] == "插件启用状态"
    assert manager.reload_count == 1
    assert [event.outcome for event in audit_events] == [
        "started",
        "succeeded",
        "started",
        "succeeded",
        "started",
        "succeeded",
    ]
    credential_events = [
        event
        for event in audit_events
        if event.request_id == "config-credentials-update"
    ]
    assert {event.operator_id for event in credential_events} == {
        "config-api-operator"
    }
    assert {event.resource for event in credential_events} == {"komari_management"}
    assert {event.field_name for event in credential_events} == {"api_credentials"}
    serialized_events = json.dumps(
        [event.to_dict() for event in audit_events],
        ensure_ascii=False,
    )
    assert "updated-operator" not in serialized_events


@pytest.mark.asyncio
async def test_config_routes_keep_legacy_resources_unsectioned(app: App) -> None:
    manager = _StaticConfigManager(_LegacyConfigSchema())

    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        client = ctx.get_client()
        headers = {"Authorization": "Bearer secret-token-00000000"}
        listed = await client.get(f"{API_PREFIX}/resources", headers=headers)
        detail = await client.get(
            f"{API_PREFIX}/resources/komari_management",
            headers=headers,
        )

    assert listed.status_code == 200
    assert listed.json()["items"][0]["sections"] == []
    assert listed.json()["items"][0]["field_metadata"]["plugin_enable"] == {
        "secret": False,
        "apply_mode": "immediate",
        "section_id": None,
    }
    assert detail.status_code == 200
    assert detail.json()["sections"] == []
    assert detail.json()["field_metadata"]["plugin_enable"]["section_id"] is None


@pytest.mark.asyncio
async def test_config_routes_expose_komari_decision_sections(app: App) -> None:
    """真实判定配置只暴露 Jev 两个分区，退役字段不再进入投影。"""
    schema = ensure_typed_config_model("komari_decision")
    assert schema is not None
    manager = _StaticConfigManager(schema())

    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        client = ctx.get_client()
        headers = {"Authorization": "Bearer secret-token-00000000"}
        listed = await client.get(f"{API_PREFIX}/resources", headers=headers)
        detail = await client.get(
            f"{API_PREFIX}/resources/komari_management",
            headers=headers,
        )

    expected_sections = [
        {"section_id": "jev_request", "display_name": "Jev 请求", "order": 30},
        {"section_id": "jev_execution", "display_name": "Jev 执行", "order": 40},
    ]
    assert listed.status_code == 200
    assert listed.json()["items"][0]["sections"] == expected_sections
    assert detail.status_code == 200
    payload = detail.json()
    assert payload["sections"] == expected_sections
    assert payload["field_metadata"]["jev_base_url"]["section_id"] == "jev_request"
    assert payload["field_metadata"]["decision_log_retention_days"] == {
        "secret": False,
        "apply_mode": "immediate",
        "section_id": "jev_execution",
    }
    # 保留字段的字段态投影不变（未被分区移除影响）
    assert payload["field_states"]["decision_log_retention_days"] == {
        "secret": False,
        "apply_mode": "immediate",
        "configured_value": 7,
        "effective_value": 7,
        "source": manager.config_source,
        "effective_source": "dynamic_config",
        "restart_required": False,
    }
    # 38 个退役字段与其分区不再出现在读取投影中
    for retired in RETIRED_DECISION_CONFIG_FIELDS:
        assert retired not in payload["values"], retired
        assert retired not in payload["field_metadata"], retired
        assert retired not in payload["field_states"], retired
    for retired_section in ("chat_scene", "summary_classification"):
        assert retired_section not in {
            section["section_id"] for section in payload["sections"]
        }


@pytest.mark.asyncio
async def test_config_openapi_models_section_contract(app: App) -> None:
    manager = _FakeConfigManager()

    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        response = await ctx.get_client().get("/openapi.json")

    assert response.status_code == 200
    schemas = response.json()["components"]["schemas"]
    summary_properties = schemas["ConfigResourceSummary"]["properties"]
    section_ref = summary_properties["sections"]["items"]["$ref"]
    section_schema_name = section_ref.rsplit("/", 1)[1]
    assert set(schemas[section_schema_name]["properties"]) == {
        "section_id",
        "display_name",
        "order",
    }
    assert "section_id" in schemas["ConfigFieldMetadata"]["properties"]


@pytest.mark.asyncio
async def test_config_routes_report_validation_and_not_found(app: App) -> None:
    manager = _FakeConfigManager()
    read_headers = {"Authorization": "Bearer secret-token-00000000"}

    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        client = ctx.get_client()
        missing_resource = await client.get(
            f"{API_PREFIX}/resources/missing",
            headers=read_headers,
        )
        missing_field = await client.patch(
            f"{API_PREFIX}/resources/komari_management/fields/missing_field",
            json={"value": "anything"},
            headers=_write_headers("config-missing-field", if_match='"1"'),
        )

    assert missing_resource.status_code == 404
    assert missing_resource.json()["detail"]["code"] == "resource_not_found"
    assert missing_field.status_code == 422
    assert missing_field.json()["detail"]["code"] == "unknown_field"


@pytest.mark.asyncio
async def test_config_route_reports_revision_conflict_as_409(app: App) -> None:
    manager = _ConflictConfigManager()
    audit_events: list[ManagementAuditEvent] = []

    async with app.test_server(
        asgi=cast("Any", _build_app(manager, audit_events))
    ) as ctx:
        response = await ctx.get_client().patch(
            f"{API_PREFIX}/resources/komari_management/fields/plugin_enable",
            json={"value": False},
            headers=_write_headers("config-conflict", if_match='"1"'),
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "revision_conflict"
    assert [event.outcome for event in audit_events] == ["started", "failed"]
    assert audit_events[-1].status_code == 409
    assert audit_events[-1].request_id == "config-conflict"


@pytest.mark.asyncio
async def test_config_write_requires_change_reason(app: App) -> None:
    manager = _FakeConfigManager()

    async with app.test_server(asgi=cast("Any", _build_app(manager))) as ctx:
        response = await ctx.get_client().patch(
            f"{API_PREFIX}/resources/komari_management/fields/plugin_enable",
            json={"value": False},
            headers={
                "Authorization": "Bearer secret-token-00000000",
                "If-Match": '"1"',
            },
        )

    assert response.status_code == 400
    assert manager.config.plugin_enable is True
