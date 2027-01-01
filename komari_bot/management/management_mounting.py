"""共享管理路由挂载协调入口（ADR-0002 / ADR-0012）。

全部管理面 HTTP 适配器的顶层 ``register_*_api`` 入口都委托本模块完成挂载，
使四条不变式只有一处实现：

1. **单次 CORS 登记** —— 复用 :func:`ensure_management_cors` 的白名单归一化、
   集合比较与冲突拒绝语义；
2. **按注册标识幂等** —— 同一 ``registration_id`` 只挂载一次，重复调用既不
   追加路由、也不重建依赖、也不产生第二条 CORS 中间件；
3. **强制缺省落盘审计注入** —— 审计记录器在挂载时解析一次并交给
   ``router_factory``，适配器无法再回退到空操作记录器；
4. **标准附着 + OpenAPI 缓存失效** —— 统一 ``include_router`` 并无条件清空
   ``app.openapi_schema``，晚挂载不再让 ``/api/openapi.json`` 陈旧。

此外 :func:`mounted_management_prefixes` 从真实挂载结果派生前缀列表，供启动
日志如实输出，避免各处重复维护前缀字面量。

本模块只依赖共享管理件，绝不反向依赖任何业务插件（ADR-0005）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from .management_api import ensure_management_cors
from .management_audit import record_management_audit_event

if TYPE_CHECKING:
    from fastapi import APIRouter, FastAPI

    from .management_audit import ManagementAuditRecorder

#: 挂载工厂：由挂载接缝注入已完成缺省解析的审计记录器。
type ManagementRouterFactory = Callable[[ManagementAuditRecorder], APIRouter]

_REGISTRY_ATTRIBUTE = "komari_management_mount_registry"


def resolve_management_audit_recorder(
    audit_recorder: ManagementAuditRecorder | None,
) -> ManagementAuditRecorder:
    """解析本次挂载生效的审计记录器。

    缺省固定为共享持久化落盘记录器：调用方漏传审计参数时绝不会静默丢弃审计
    事件（ADR-0012「管理凭据、CORS 与审计装配参数」）。
    """
    return (
        audit_recorder
        if audit_recorder is not None
        else record_management_audit_event
    )


def mount_management_router(
    app: FastAPI,
    *,
    registration_id: str,
    allowed_origins: Sequence[str],
    router: APIRouter | None = None,
    router_factory: ManagementRouterFactory | None = None,
    audit_recorder: ManagementAuditRecorder | None = None,
) -> tuple[str, ...]:
    """把一个管理路由适配器挂到 ``app`` 上，返回其挂载前缀。

    ``router`` 与 ``router_factory`` 必须且只能提供一个：只有工厂形态才能接住
    挂载接缝解析出的审计记录器（空操作回退在结构上不可表达）。因此 ``router``
    形态同时传 ``audit_recorder`` 是自相矛盾的装配错误，挂载前即拒绝。
    已挂载时直接返回空元组，不做任何重复工作。
    """
    if not registration_id:
        msg = "管理路由注册标识不能为空"
        raise ValueError(msg)
    if (router is None) == (router_factory is None):
        msg = "router 与 router_factory 必须且只能提供一个"
        raise ValueError(msg)
    if router is not None and audit_recorder is not None:
        msg = "router 形态无法接收 audit_recorder，请改用 router_factory"
        raise ValueError(msg)

    registry = _mutable_registry(app)
    if registration_id in registry:
        return ()

    ensure_management_cors(app, list(allowed_origins))

    mounted_router: APIRouter | None = (
        router_factory(resolve_management_audit_recorder(audit_recorder))
        if router_factory is not None
        else router
    )
    if mounted_router is None:  # pragma: no cover - 上面的分支已完全覆盖
        msg = "router 与 router_factory 必须且只能提供一个"
        raise ValueError(msg)

    prefixes = _derive_prefixes(mounted_router)
    app.include_router(mounted_router)
    # FastAPI 的 include_router 不会失效已缓存的 OpenAPI 文档。
    app.openapi_schema = None
    registry[registration_id] = prefixes
    return prefixes


def mounted_management_prefixes(app: FastAPI) -> tuple[str, ...]:
    """按挂载顺序返回已挂载的管理路由前缀（去重）。"""
    prefixes: list[str] = []
    for registered in _read_registry(app).values():
        for prefix in registered:
            if prefix not in prefixes:
                prefixes.append(prefix)
    return tuple(prefixes)


def _read_registry(app: FastAPI) -> dict[str, tuple[str, ...]]:
    registry = getattr(app.state, _REGISTRY_ATTRIBUTE, None)
    return registry if isinstance(registry, dict) else {}


def _mutable_registry(app: FastAPI) -> dict[str, tuple[str, ...]]:
    registry = getattr(app.state, _REGISTRY_ATTRIBUTE, None)
    if isinstance(registry, dict):
        return registry
    created: dict[str, tuple[str, ...]] = {}
    setattr(app.state, _REGISTRY_ATTRIBUTE, created)
    return created


def _derive_prefixes(router: APIRouter) -> tuple[str, ...]:
    """派生路由器对外暴露的前缀。

    显式 ``prefix`` 优先；否则取全部路由路径的**段级**最长公共前缀，从而支持
    ``group_admission`` 这类把完整路径写在路由上的适配器而无需新增插件导出。
    注意：无前缀且只有单一路由的 router 无法区分前缀与端点路径，此情形下派生
    结果是该路由自身的路径（故无前缀适配器应保持至少两个端点）。
    """
    explicit = str(router.prefix or "").rstrip("/")
    if explicit:
        return (explicit,)
    common = _common_path_segments(
        [path for path in map(_route_path, router.routes) if path]
    )
    if not common:
        return ()
    return ("/" + "/".join(common),)


def _route_path(route: Any) -> str:
    path = getattr(route, "path", None)
    return path if isinstance(path, str) else ""


def _common_path_segments(paths: Sequence[str]) -> tuple[str, ...]:
    if not paths:
        return ()
    segments = [tuple(path.strip("/").split("/")) for path in paths]
    common: list[str] = []
    for index in range(min(len(item) for item in segments)):
        candidate = segments[0][index]
        # 路径参数段（如 "{group_id}"）不是稳定前缀，遇到即止。
        if not candidate or "{" in candidate:
            break
        if all(candidate == item[index] for item in segments):
            common.append(candidate)
        else:
            break
    return tuple(common)


__all__ = [
    "ManagementRouterFactory",
    "mount_management_router",
    "mounted_management_prefixes",
    "resolve_management_audit_recorder",
]
