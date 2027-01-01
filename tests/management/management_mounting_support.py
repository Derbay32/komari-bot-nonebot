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

    from fastapi import FastAPI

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
