"""TSK-264 管理面挂载验收支撑：经十二个插件顶层入口装配完整管理面。

本模块只做装配与清单，不含断言。``WRITE_ROUTES`` / ``READ_ROUTES`` 是 ADR-0002
公开路由契约的规格副本身份（不是从生产代码推导出来的），因此"每个写接口恰好
一次凭据求值""只读凭据对写接口全部 403""读接口仍要求读权限"这三类断言都和实
现结构解耦。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from fastapi.middleware.cors import CORSMiddleware

from komari_bot.plugins.character_binding.management_api import (
    register_character_binding_repair_api,
)
from komari_bot.plugins.group_admission import register_group_admission_api
from komari_bot.plugins.komari_decision import register_decision_api
from komari_bot.plugins.komari_help.api import register_help_api
from komari_bot.plugins.komari_knowledge.api import register_knowledge_api
from komari_bot.plugins.komari_management.announce_api import register_announce_api
from komari_bot.plugins.komari_management.config_api import register_config_api
from komari_bot.plugins.komari_management.dsh_api import register_dsh_management_api
from komari_bot.plugins.komari_management.prompt_api import register_prompt_api
from komari_bot.plugins.komari_roulette.management_api import (
    register_roulette_management_api,
)
from komari_bot.plugins.komari_search.api import register_search_api
from komari_bot.plugins.user_ban.api import register_user_ban_api

if TYPE_CHECKING:
    from collections.abc import Sequence

    import pytest
    from fastapi import FastAPI
    from pydantic import BaseModel

    from komari_bot.management.management_api import ManagementTokenSource
    from komari_bot.management.management_audit import ManagementAuditRecorder

OPERATOR_TOKEN = "management-operator-token-0"
READER_TOKEN = "management-reader-token-00"
STATUS_PAGE_URL = "https://status.komari.invalid/"
DECISION_LOG_ID = "7f3d1ff0-6c63-4f28-9d7f-2b19f2e4c111"

#: 十二个管理面路由前缀（ADR-0002 冻结的公开契约）。
MANAGEMENT_PREFIXES: tuple[str, ...] = (
    "/api/v2/komari-knowledge",
    "/api/v2/komari-help",
    "/api/v2/komari-search",
    "/api/v2/komari-user-bans",
    "/api/v2/group-admission",
    "/api/v2/character-bindings/repair",
    "/api/v2/komari-roulette",
    "/api/v2/komari-decision",
    "/api/v2/komari-management-config",
    "/api/v2/komari-management-prompt",
    "/api/v2/komari-agent",
    "/api/v2/komari-announce",
)

#: 全部写路由（不含任何 GET；``POST /leaderboards/inspect`` 是只读操作）。
WRITE_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/api/v2/komari-knowledge/knowledge"),
    ("PATCH", "/api/v2/komari-knowledge/knowledge/1"),
    ("DELETE", "/api/v2/komari-knowledge/knowledge/1"),
    ("POST", "/api/v2/komari-help/help"),
    ("PATCH", "/api/v2/komari-help/help/1"),
    ("DELETE", "/api/v2/komari-help/help/1"),
    ("POST", "/api/v2/komari-help/scan"),
    ("POST", "/api/v2/komari-user-bans/bans"),
    ("DELETE", "/api/v2/komari-user-bans/bans/10086/chat"),
    ("PUT", "/api/v2/group-admission/policy"),
    ("POST", "/api/v2/character-bindings/repair/preview"),
    ("POST", "/api/v2/character-bindings/repair/confirm"),
    ("POST", "/api/v2/komari-roulette/leaderboards/rebuild"),
    (
        "PATCH",
        "/api/v2/komari-management-config/resources/komari_search/fields/max_results",
    ),
    ("POST", "/api/v2/komari-management-config/resources/komari_search/reload"),
    ("PUT", "/api/v2/komari-management-prompt/resources/komari_decision"),
    (
        "PATCH",
        "/api/v2/komari-management-prompt/resources/komari_decision"
        "/fields/role_description",
    ),
    ("PUT", "/api/v2/komari-agent/providers/example"),
    ("DELETE", "/api/v2/komari-agent/providers/example"),
    ("PUT", "/api/v2/komari-agent/providers/example/credential"),
    ("DELETE", "/api/v2/komari-agent/providers/example/credential"),
    ("PUT", "/api/v2/komari-agent/bindings/chat"),
    ("DELETE", "/api/v2/komari-agent/bindings/chat"),
    ("PUT", "/api/v2/komari-agent/prompts/chat"),
    ("POST", "/api/v2/komari-announce/maintenance"),
)

#: 全部读路由（含 ``POST /leaderboards/inspect`` 这一只读 POST）。
READ_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/api/v2/komari-knowledge/knowledge"),
    ("GET", "/api/v2/komari-knowledge/knowledge/1"),
    ("POST", "/api/v2/komari-knowledge/search"),
    ("GET", "/api/v2/komari-help/help"),
    ("GET", "/api/v2/komari-help/help/1"),
    ("POST", "/api/v2/komari-help/search"),
    ("GET", "/api/v2/komari-search/provider-descriptors"),
    ("GET", "/api/v2/komari-user-bans/bans"),
    ("GET", "/api/v2/komari-user-bans/bans/10086"),
    ("GET", "/api/v2/group-admission/policy"),
    ("GET", "/api/v2/group-admission/status"),
    (
        "GET",
        "/api/v2/character-bindings/repair/diagnose"
        "?app_id=100000000&group_openid=group-openid",
    ),
    ("GET", "/api/v2/komari-roulette/status"),
    ("POST", "/api/v2/komari-roulette/leaderboards/inspect"),
    ("GET", "/api/v2/komari-decision/health"),
    ("GET", "/api/v2/komari-decision/decisions"),
    ("GET", f"/api/v2/komari-decision/decisions/{DECISION_LOG_ID}"),
    ("GET", f"/api/v2/komari-decision/decisions/{DECISION_LOG_ID}/body"),
    ("GET", "/api/v2/komari-management-config/resources"),
    ("GET", "/api/v2/komari-management-config/resources/komari_search"),
    ("GET", "/api/v2/komari-management-prompt/resources"),
    ("GET", "/api/v2/komari-management-prompt/resources/komari_decision"),
    ("GET", "/api/v2/komari-agent/providers"),
    ("GET", "/api/v2/komari-agent/providers/example"),
    ("GET", "/api/v2/komari-agent/providers/example/credential"),
    ("GET", "/api/v2/komari-agent/bindings/chat"),
    ("GET", "/api/v2/komari-agent/prompts/chat"),
    ("GET", "/api/v2/komari-announce/groups"),
)

#: 只读凭据覆盖全部资源的读权限（无任何写/管理权限）。
READ_ONLY_PERMISSIONS: tuple[str, ...] = (
    "knowledge:read",
    "help:read",
    "search:read",
    "user_ban:read",
    "config:read",
    "character_binding:read",
    "roulette:read",
    "decision:read",
    "decision_logs:read",
    "prompt:read",
    "announce:read",
)


def credentials(
    token: str = OPERATOR_TOKEN,
    permissions: Sequence[str] = ("*",),
) -> list[dict[str, object]]:
    """构造单凭据管理凭据序列。"""
    return [
        {
            "credential_id": "mounting-operator",
            "token": token,
            "permissions": list(permissions),
        }
    ]


def reader_credentials() -> list[dict[str, object]]:
    """构造只读凭据（全部资源的读权限，零写权限）。"""
    return credentials(READER_TOKEN, READ_ONLY_PERMISSIONS)


def unavailable_user_ban_service() -> Any:
    """挂载验收不接真实封禁存储；请求期取用即按既有 503 语义失败。"""
    from komari_bot.plugins.user_ban.service import BanServiceUnavailableError

    raise BanServiceUnavailableError


def mount_all_management_adapters(
    app: FastAPI,
    *,
    api_token: ManagementTokenSource,
    allowed_origins: Sequence[str] = (),
    audit_recorder: ManagementAuditRecorder | None = None,
) -> None:
    """经十二个插件的顶层入口把全部管理路由适配器挂到同一应用。"""
    origins = list(allowed_origins)
    register_knowledge_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        engine_getter=lambda: None,
    )
    register_help_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        engine_getter=lambda: None,
    )
    register_search_api(app, api_token=api_token, allowed_origins=origins)
    register_user_ban_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        service_getter=unavailable_user_ban_service,
        audit_recorder=audit_recorder,
    )
    register_group_admission_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        audit_recorder=audit_recorder,
    )
    register_character_binding_repair_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        service_getter=lambda: None,
        audit_recorder=audit_recorder,
    )
    register_roulette_management_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        observation_getter=lambda: None,
        audit_recorder=audit_recorder,
    )
    register_decision_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        audit_recorder=audit_recorder,
    )
    register_config_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        resources=(),
        audit_recorder=audit_recorder,
    )
    register_prompt_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        resources=(),
        audit_recorder=audit_recorder,
    )
    register_dsh_management_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        client_getter=lambda: None,
        audit_recorder=audit_recorder,
    )
    register_announce_api(
        app,
        api_token=api_token,
        allowed_origins=origins,
        status_page_url=STATUS_PAGE_URL,
        audit_recorder=audit_recorder,
    )


def cors_middleware_count(app: FastAPI) -> int:
    """共享管理 CORS 中间件挂载次数（必须恒为 0 或 1）。"""
    return sum(
        1 for middleware in app.user_middleware if middleware.cls is CORSMiddleware
    )


class InMemoryConfigManager:
    """用真实 Schema 实例校验写入的内存配置管理器，不访问存储。

    TSK-269：受管配置资源清单由声明式 ``MANAGED_CONFIG_SPECS`` 驱动，测试只需
    替换唯一存储接缝 ``get_config_manager``，因此断言仍能覆盖"清单里是哪个 Schema、
    哪个资源标识"。
    """

    def __init__(self, schema: type[BaseModel], *, source: str) -> None:
        from datetime import UTC, datetime

        self._schema = schema
        self._config = schema()
        self._source = source
        self.revision = 1
        self.updated_at = datetime(2026, 11, 29, 0, 0, 0, tzinfo=UTC)
        self.update_calls: list[tuple[str, object]] = []
        self.reload_count = 0

    @property
    def config_source(self) -> str:
        return self._source

    @property
    def config_schema(self) -> type[BaseModel]:
        return self._schema

    def get_cached_versioned_snapshot_or_none(self) -> Any:
        from komari_bot.plugins.config_manager import ConfigSnapshot

        return ConfigSnapshot(
            value=self._config,
            revision=self.revision,
            updated_at=self.updated_at,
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
        if expected_revision != self.revision:
            return None
        data = self._config.model_dump()
        if field_name not in data:
            msg = f"未知的配置字段: {field_name}"
            raise ValueError(msg)
        data[field_name] = value
        self._config = self._schema.model_validate(data)
        self.revision += 1
        self.update_calls.append((field_name, value))
        return self.get_cached_versioned_snapshot_or_none()

    async def reload_snapshot_async(self) -> Any:
        self.reload_count += 1
        return self.get_cached_versioned_snapshot_or_none()


class InMemoryConfigManagerRegistry:
    """替换 ``get_config_manager`` 的注册表：按资源标识返回同一内存管理器。"""

    def __init__(self) -> None:
        self.factory_calls: list[tuple[str, type[BaseModel]]] = []
        self.managers: dict[str, InMemoryConfigManager] = {}

    def __call__(self, name: str, schema: type[BaseModel]) -> InMemoryConfigManager:
        self.factory_calls.append((name, schema))
        manager = self.managers.get(name)
        if manager is None:
            manager = InMemoryConfigManager(schema, source=f"memory:{name}")
            self.managers[name] = manager
        return manager


def install_in_memory_config_managers(
    monkeypatch: pytest.MonkeyPatch,
) -> InMemoryConfigManagerRegistry:
    """把共享配置管理器工厂替换为内存实现（唯一被替换的存储接缝）。

    先预热清单中的 Schema 模块：生产启动时全部插件已加载，管理面挂载不再触发
    插件导入。预热后注册表只记录管理接口真正发起的工厂调用。
    """
    import importlib as _importlib

    from komari_bot.plugins.komari_management.api_runtime import MANAGED_CONFIG_SPECS

    for spec in MANAGED_CONFIG_SPECS:
        _importlib.import_module(spec.schema_module)

    import komari_bot.plugins.config_manager as manager_plugin

    registry = InMemoryConfigManagerRegistry()
    monkeypatch.setattr(manager_plugin, "get_config_manager", registry)
    return registry
