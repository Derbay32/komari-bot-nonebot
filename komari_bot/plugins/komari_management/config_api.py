"""Komari Management 配置 REST API。"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Path,
    Request,
    Response,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from nonebot import logger
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette import status

from komari_bot.config.typed_config import (
    ConfigSectionMetadata,
    get_config_section_metadata,
    public_config_model_field_names,
)
from komari_bot.management.management_api import (
    ManagementPrincipal,
    create_bearer_auth_dependency,
)
from komari_bot.management.management_audit import (
    hash_management_target,
    management_audit_span,
    require_management_change_reason,
    resolve_management_request_id,
)
from komari_bot.management.management_mounting import (
    mount_management_router,
    resolve_management_audit_recorder,
)
from komari_bot.plugins.config_manager import (
    ConfigSnapshot,
    StoredConfigCorruptedError,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine, Sequence

    from komari_bot.management.management_api import ManagementTokenSource
    from komari_bot.management.management_audit import ManagementAuditRecorder

    from .managed_resources import ConfigManagerProtocol, ManagedConfigResource

API_PREFIX = "/api/v2/komari-management-config"
_MASKED_CONFIG_VALUE = "******"
_STRONG_ETAG_RE = re.compile(r'^"([1-9][0-9]*)"$')

ConfigApplyMode = Literal["immediate", "rebuild", "restart"]
EffectiveValueSource = Literal[
    "dynamic_config",
    "service_snapshot",
    "process_startup_snapshot",
]
_DEFAULT_APPLY_MODE: ConfigApplyMode = "restart"

ConfigErrorCode = Literal[
    "resource_not_found",
    "precondition_required",
    "invalid_if_match",
    "revision_conflict",
    "unknown_field",
    "invalid_request",
    "invalid_field_value",
    "storage_unavailable",
    "internal_error",
]

_ERROR_STATUS_BY_CODE: dict[ConfigErrorCode, int] = {
    "resource_not_found": status.HTTP_404_NOT_FOUND,
    "precondition_required": status.HTTP_428_PRECONDITION_REQUIRED,
    "invalid_if_match": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "revision_conflict": status.HTTP_409_CONFLICT,
    "unknown_field": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "invalid_request": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "invalid_field_value": status.HTTP_422_UNPROCESSABLE_CONTENT,
    "storage_unavailable": status.HTTP_503_SERVICE_UNAVAILABLE,
    "internal_error": status.HTTP_500_INTERNAL_SERVER_ERROR,
}

_SAFE_ERROR_MESSAGES: dict[ConfigErrorCode, str] = {
    "resource_not_found": "未找到指定的配置资源",
    "precondition_required": "写操作必须提供 If-Match 请求头",
    "invalid_if_match": "If-Match 必须是双引号包裹的正整数强 ETag",
    "revision_conflict": "配置修订冲突，请刷新后重试",
    "unknown_field": "目标配置资源不存在指定字段",
    "invalid_request": "配置管理请求格式或公共请求头无效",
    "invalid_field_value": "字段值校验失败",
    "storage_unavailable": "配置持久化存储当前不可用",
    "internal_error": "配置管理接口内部错误",
}


class ConfigErrorDetail(BaseModel):
    """通用配置接口的封闭错误详情。"""

    code: ConfigErrorCode
    message: str


class ConfigErrorResponse(BaseModel):
    """通用配置接口的统一错误响应外壳。"""

    detail: ConfigErrorDetail


class ConfigFieldMetadata(BaseModel):
    """配置字段的安全与生效方式元数据。"""

    secret: bool
    apply_mode: ConfigApplyMode
    section_id: str | None


class ConfigFieldState(BaseModel):
    """配置字段的持久化值与当前可确认生效状态。

    不继承 ``ConfigFieldMetadata``，避免把纯布局字段 ``section_id`` 混入既有
    ``field_states`` wire 契约。
    """

    secret: bool
    apply_mode: ConfigApplyMode
    configured_value: Any
    effective_value: Any
    source: str
    effective_source: EffectiveValueSource
    restart_required: bool


class ConfigSectionDescriptor(BaseModel):
    """配置资源的视觉分区描述。"""

    section_id: str
    display_name: str
    order: int


class ConfigResourceSummary(BaseModel):
    """配置资源摘要。"""

    resource_id: str
    display_name: str
    config_source: str
    fields: list[str]
    field_descriptions: dict[str, str]
    field_metadata: dict[str, ConfigFieldMetadata]
    sections: list[ConfigSectionDescriptor]


class ConfigResourceDetail(ConfigResourceSummary):
    """配置资源详情（绑定同一持久化快照的修订号与更新时间）。"""

    revision: int = Field(ge=1)
    updated_at: datetime
    values: dict[str, Any]
    field_states: dict[str, ConfigFieldState]


class ConfigResourceListResponse(BaseModel):
    """配置资源列表响应。"""

    items: list[ConfigResourceSummary]
    total: int


class ConfigFieldUpdateRequest(BaseModel):
    """配置字段更新请求。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    value: Any = Field(description="新的字段值")


def _error_detail_payload(
    code: ConfigErrorCode,
    message: str | None = None,
) -> dict[str, str]:
    return {
        "code": code,
        "message": message or _SAFE_ERROR_MESSAGES[code],
    }


def _config_error(
    code: ConfigErrorCode,
    *,
    message: str | None = None,
) -> HTTPException:
    return HTTPException(
        status_code=_ERROR_STATUS_BY_CODE[code],
        detail=_error_detail_payload(code, message),
    )


def _config_error_response(
    code: ConfigErrorCode,
    *,
    message: str | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=_ERROR_STATUS_BY_CODE[code],
        content={"detail": _error_detail_payload(code, message)},
    )


def _is_missing_if_match_validation_error(exc: RequestValidationError) -> bool:
    for error in exc.errors():
        if error.get("type") != "missing":
            continue
        loc = error.get("loc", ())
        if (
            len(loc) == 2
            and loc[0] == "header"
            and str(loc[1]).lower() == "if-match"
        ):
            return True
    return False


class _ConfigAPIRoute(APIRoute):
    """路由级校验与异常边界：彻底阻断原始输入与未分类异常回显。"""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def sanitized(request: Request) -> Response:
            try:
                return await original(request)
            except HTTPException:
                raise
            except RequestValidationError as exc:
                if _is_missing_if_match_validation_error(exc):
                    return _config_error_response("precondition_required")
                return _config_error_response("invalid_request")
            except Exception as exc:
                logger.warning(
                    "[Komari Management] 配置接口发生未分类内部错误: error_type={}",
                    type(exc).__name__,
                )
                return _config_error_response("internal_error")

        return sanitized


def _resolve_audit_header(
    resolver: Callable[[str | None], str],
    value: str | None,
) -> str:
    try:
        return resolver(value)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT:
            raise _config_error("invalid_request") from None
        raise


def _require_config_change_reason(
    value: Annotated[
        str | None,
        Header(alias="X-Komari-Change-Reason"),
    ] = None,
) -> str:
    return _resolve_audit_header(require_management_change_reason, value)


def _resolve_config_request_id(
    value: Annotated[
        str | None,
        Header(alias="X-Request-ID"),
    ] = None,
) -> str:
    return _resolve_audit_header(resolve_management_request_id, value)


def _parse_strong_revision_etag(request: Request, if_match: str) -> int:
    if len(request.headers.getlist("if-match")) > 1:
        raise _config_error("invalid_if_match")
    match = _STRONG_ETAG_RE.fullmatch(if_match.strip())
    if match is None:
        raise _config_error("invalid_if_match")
    return int(match.group(1))


def _format_validation_error_message(
    exc: ValidationError,
    *,
    field_name: str,
    is_secret: bool,
) -> str:
    """只提取字段路径与规则描述，绝不暴露输入值或秘密片段。"""
    parts: list[str] = []
    seen: set[str] = set()
    for error in exc.errors(include_input=False, include_url=False):
        rule_msg = str(error.get("msg", "")).strip() or _SAFE_ERROR_MESSAGES[
            "invalid_field_value"
        ]
        if is_secret:
            entry = f"{field_name}: {rule_msg}"
        else:
            raw_loc = error.get("loc", ())
            loc_path = ".".join(str(segment) for segment in raw_loc) or field_name
            entry = f"{loc_path}: {rule_msg}"
        if entry not in seen:
            seen.add(entry)
            parts.append(entry)
    return "; ".join(parts) if parts else _SAFE_ERROR_MESSAGES["invalid_field_value"]


def _get_resource_map(
    resources: Sequence[ManagedConfigResource],
) -> dict[str, ManagedConfigResource]:
    return {resource.resource_id: resource for resource in resources}


def _get_fields(schema: type[BaseModel]) -> list[str]:
    return sorted(public_config_model_field_names(schema))


def _get_field_descriptions(schema: type[BaseModel]) -> dict[str, str]:
    public_fields = public_config_model_field_names(schema)
    return {
        field_name: (field_info.description or "")
        for field_name, field_info in sorted(schema.model_fields.items())
        if field_name in public_fields
    }


def _parse_apply_mode(value: object) -> ConfigApplyMode:
    """解析生效模式；无效或缺失声明按需重启处理。"""
    match value:
        case "immediate":
            return "immediate"
        case "rebuild":
            return "rebuild"
        case "restart":
            return "restart"
        case _:
            return _DEFAULT_APPLY_MODE


def _get_default_apply_mode(schema: type[BaseModel]) -> ConfigApplyMode:
    schema_extra = schema.model_config.get("json_schema_extra")
    if not isinstance(schema_extra, dict):
        return _DEFAULT_APPLY_MODE
    return _parse_apply_mode(schema_extra.get("default_apply_mode"))


def _get_field_metadata(
    schema: type[BaseModel],
    section_metadata: ConfigSectionMetadata,
) -> dict[str, ConfigFieldMetadata]:
    default_apply_mode = _get_default_apply_mode(schema)
    public_fields = public_config_model_field_names(schema)
    metadata: dict[str, ConfigFieldMetadata] = {}
    for field_name, field_info in schema.model_fields.items():
        if field_name not in public_fields:
            continue
        field_extra = field_info.json_schema_extra
        extra = field_extra if isinstance(field_extra, dict) else {}
        metadata[field_name] = ConfigFieldMetadata(
            secret=extra.get("secret") is True,
            apply_mode=_parse_apply_mode(
                extra.get("apply_mode", default_apply_mode),
            ),
            section_id=section_metadata.field_section_ids[field_name],
        )
    return metadata


def _get_section_descriptors(
    section_metadata: ConfigSectionMetadata,
) -> list[ConfigSectionDescriptor]:
    return [
        ConfigSectionDescriptor(
            section_id=section.section_id,
            display_name=section.display_name,
            order=section.order,
        )
        for section in section_metadata.sections
    ]


def _mask_config_values(
    values: dict[str, Any],
    field_metadata: dict[str, ConfigFieldMetadata],
) -> dict[str, Any]:
    return {
        field_name: (
            _MASKED_CONFIG_VALUE
            if field_metadata[field_name].secret
            else value
        )
        for field_name, value in values.items()
    }


def _build_field_states(
    *,
    values: dict[str, Any],
    field_metadata: dict[str, ConfigFieldMetadata],
    config_source: str,
    immediate_effective: bool,
) -> dict[str, ConfigFieldState]:
    masked_values = _mask_config_values(values, field_metadata)
    states: dict[str, ConfigFieldState] = {}
    for field_name, configured_value in masked_values.items():
        metadata = field_metadata[field_name]
        match metadata.apply_mode:
            case "immediate":
                effective_value = configured_value if immediate_effective else None
                effective_source: EffectiveValueSource = "dynamic_config"
            case "rebuild":
                effective_value = None
                effective_source = "service_snapshot"
            case "restart":
                effective_value = None
                effective_source = "process_startup_snapshot"
        states[field_name] = ConfigFieldState(
            configured_value=configured_value,
            effective_value=effective_value,
            source=config_source,
            effective_source=effective_source,
            secret=metadata.secret,
            apply_mode=metadata.apply_mode,
            restart_required=metadata.apply_mode == "restart",
        )
    return states


def _normalize_utc_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _build_resource_summary(
    resource: ManagedConfigResource,
) -> ConfigResourceSummary:
    """静态提取已注册配置类的字段与分区元数据（零数据库访问）。"""
    manager = resource.manager_getter()
    schema = manager.config_schema
    section_metadata = get_config_section_metadata(schema)
    field_metadata = _get_field_metadata(schema, section_metadata)
    return ConfigResourceSummary(
        resource_id=resource.resource_id,
        display_name=resource.display_name,
        config_source=manager.config_source,
        fields=_get_fields(schema),
        field_descriptions=_get_field_descriptions(schema),
        field_metadata=field_metadata,
        sections=_get_section_descriptors(section_metadata),
    )


def _build_resource_detail_from_snapshot(
    resource: ManagedConfigResource,
    manager: ConfigManagerProtocol,
    snapshot: ConfigSnapshot,
) -> ConfigResourceDetail:
    schema = manager.config_schema
    values = snapshot.value.model_dump()
    section_metadata = get_config_section_metadata(schema)
    field_metadata = _get_field_metadata(schema, section_metadata)
    cached_snapshot = manager.get_cached_versioned_snapshot_or_none()
    immediate_effective = (
        cached_snapshot is not None
        and cached_snapshot.revision >= snapshot.revision
    )
    return ConfigResourceDetail(
        resource_id=resource.resource_id,
        display_name=resource.display_name,
        config_source=manager.config_source,
        fields=_get_fields(schema),
        field_descriptions=_get_field_descriptions(schema),
        field_metadata=field_metadata,
        sections=_get_section_descriptors(section_metadata),
        revision=snapshot.revision,
        updated_at=_normalize_utc_datetime(snapshot.updated_at),
        values=_mask_config_values(values, field_metadata),
        field_states=_build_field_states(
            values=values,
            field_metadata=field_metadata,
            config_source=manager.config_source,
            immediate_effective=immediate_effective,
        ),
    )


def _resolve_resource(
    resource_id: str,
    resource_map: dict[str, ManagedConfigResource],
) -> ManagedConfigResource:
    resource = resource_map.get(resource_id)
    if resource is None:
        raise _config_error("resource_not_found")
    return resource


def _is_secret_field(schema: type[BaseModel], field_name: str) -> bool:
    field_info = schema.model_fields.get(field_name)
    if field_info is None:
        return False
    extra = field_info.json_schema_extra
    return isinstance(extra, dict) and extra.get("secret") is True


def create_config_router(
    *,
    api_token: ManagementTokenSource,
    resources: Sequence[ManagedConfigResource],
    audit_recorder: ManagementAuditRecorder | None = None,
) -> APIRouter:
    """创建配置文件管理路由。"""
    auth_dependency = create_bearer_auth_dependency(
        api_token,
        detail="未授权访问 Komari Management 配置接口",
        required_permission="config:read",
    )
    write_auth_dependency = create_bearer_auth_dependency(
        api_token,
        detail="未授权修改 Komari Management 配置",
        required_permission="config:write",
    )
    recorder = resolve_management_audit_recorder(audit_recorder)
    resource_map = _get_resource_map(resources)
    # 读鉴权逐端点声明：写端点只执行一次写鉴权（不再叠加路由级读鉴权）。
    router = APIRouter(
        prefix=API_PREFIX,
        tags=["komari-management-config"],
        route_class=_ConfigAPIRoute,
    )
    read_dependencies = [Depends(auth_dependency)]

    @router.get(
        "/resources",
        response_model=ConfigResourceListResponse,
        dependencies=read_dependencies,
        responses={
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ConfigErrorResponse},
        },
    )
    async def list_config_resources() -> ConfigResourceListResponse:
        items = [_build_resource_summary(resource) for resource in resources]
        return ConfigResourceListResponse(items=items, total=len(items))

    @router.get(
        "/resources/{resource_id}",
        response_model=ConfigResourceDetail,
        dependencies=read_dependencies,
        responses={
            status.HTTP_404_NOT_FOUND: {"model": ConfigErrorResponse},
            status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ConfigErrorResponse},
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ConfigErrorResponse},
            status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ConfigErrorResponse},
        },
    )
    async def get_config_resource(
        resource_id: Annotated[str, Path(min_length=1)],
        response: Response,
    ) -> ConfigResourceDetail:
        resource = _resolve_resource(resource_id, resource_map)
        manager = resource.manager_getter()
        try:
            snapshot = await manager.get_fresh_snapshot_async()
        except StoredConfigCorruptedError:
            logger.warning(
                "[Komari Management] 读取配置资源失败，持久化数据损坏: resource={}",
                resource_id,
            )
            raise _config_error("storage_unavailable") from None
        except Exception as exc:
            logger.warning(
                "[Komari Management] 读取配置资源失败: resource={}, error_type={}",
                resource_id,
                type(exc).__name__,
            )
            raise _config_error("storage_unavailable") from None
        response.headers["ETag"] = f'"{snapshot.revision}"'
        return _build_resource_detail_from_snapshot(resource, manager, snapshot)

    @router.post(
        "/resources/{resource_id}/reload",
        response_model=ConfigResourceDetail,
        responses={
            status.HTTP_404_NOT_FOUND: {"model": ConfigErrorResponse},
            status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ConfigErrorResponse},
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ConfigErrorResponse},
            status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ConfigErrorResponse},
        },
    )
    async def reload_config_resource(
        resource_id: Annotated[str, Path(min_length=1)],
        response: Response,
        principal: ManagementPrincipal = Depends(write_auth_dependency),  # noqa: FAST002
        reason: str = Depends(_require_config_change_reason),  # noqa: FAST002
        request_id: str = Depends(_resolve_config_request_id),  # noqa: FAST002
    ) -> ConfigResourceDetail:
        resource = _resolve_resource(resource_id, resource_map)
        async with management_audit_span(
            principal=principal,
            request_id=request_id,
            reason=reason,
            action="config.reload",
            resource=resource_id,
            target_hash=hash_management_target(resource_id),
            recorder=recorder,
        ) as span:
            manager = resource.manager_getter()
            try:
                snapshot = await manager.reload_snapshot_async()
            except StoredConfigCorruptedError:
                logger.warning(
                    "[Komari Management] 重载配置资源失败，持久化数据损坏: resource={}",
                    resource_id,
                )
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "storage_unavailable"
                raise _config_error("storage_unavailable") from None
            except Exception as exc:
                logger.warning(
                    "[Komari Management] 重载配置资源失败: resource={}, error_type={}",
                    resource_id,
                    type(exc).__name__,
                )
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "storage_unavailable"
                raise _config_error("storage_unavailable") from None

            span.metadata["new_revision"] = snapshot.revision
            span.metadata["result_code"] = "succeeded"
            response.headers["ETag"] = f'"{snapshot.revision}"'
            return _build_resource_detail_from_snapshot(resource, manager, snapshot)

    @router.patch(
        "/resources/{resource_id}/fields/{field_name}",
        response_model=ConfigResourceDetail,
        responses={
            status.HTTP_404_NOT_FOUND: {"model": ConfigErrorResponse},
            status.HTTP_409_CONFLICT: {"model": ConfigErrorResponse},
            status.HTTP_422_UNPROCESSABLE_CONTENT: {"model": ConfigErrorResponse},
            status.HTTP_428_PRECONDITION_REQUIRED: {"model": ConfigErrorResponse},
            status.HTTP_500_INTERNAL_SERVER_ERROR: {"model": ConfigErrorResponse},
            status.HTTP_503_SERVICE_UNAVAILABLE: {"model": ConfigErrorResponse},
        },
    )
    async def update_config_field(
        request: Request,
        response: Response,
        resource_id: Annotated[str, Path(min_length=1)],
        field_name: Annotated[str, Path(min_length=1)],
        payload: Annotated[ConfigFieldUpdateRequest, Body()],
        if_match: Annotated[str, Header(alias="If-Match")],
        principal: ManagementPrincipal = Depends(write_auth_dependency),  # noqa: FAST002
        reason: str = Depends(_require_config_change_reason),  # noqa: FAST002
        request_id: str = Depends(_resolve_config_request_id),  # noqa: FAST002
    ) -> ConfigResourceDetail:
        expected_revision = _parse_strong_revision_etag(request, if_match)
        resource = _resolve_resource(resource_id, resource_map)
        manager = resource.manager_getter()
        if field_name not in public_config_model_field_names(manager.config_schema):
            raise _config_error("unknown_field")

        async with management_audit_span(
            principal=principal,
            request_id=request_id,
            reason=reason,
            action="config.update_field",
            resource=resource_id,
            field_name=field_name,
            target_hash=hash_management_target(resource_id, field_name),
            recorder=recorder,
            initial_metadata={"expected_revision": expected_revision},
        ) as span:
            try:
                committed = await manager.update_field_strict_async(
                    field_name,
                    payload.value,
                    expected_revision=expected_revision,
                )
            except ValidationError as exc:
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "invalid_field_value"
                raise _config_error(
                    "invalid_field_value",
                    message=_format_validation_error_message(
                        exc,
                        field_name=field_name,
                        is_secret=_is_secret_field(
                            manager.config_schema, field_name
                        ),
                    ),
                ) from None
            except StoredConfigCorruptedError:
                logger.warning(
                    "[Komari Management] 更新配置失败，持久化数据损坏: resource={}, field={}",
                    resource_id,
                    field_name,
                )
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "storage_unavailable"
                raise _config_error("storage_unavailable") from None
            except Exception as exc:
                logger.warning(
                    "[Komari Management] 更新配置失败: resource={}, field={}, error_type={}",
                    resource_id,
                    field_name,
                    type(exc).__name__,
                )
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "storage_unavailable"
                raise _config_error("storage_unavailable") from None

            if committed is None:
                span.metadata["new_revision"] = None
                span.metadata["result_code"] = "revision_conflict"
                raise _config_error("revision_conflict")

            span.metadata["new_revision"] = committed.revision
            span.metadata["result_code"] = "succeeded"
            response.headers["ETag"] = f'"{committed.revision}"'
            return _build_resource_detail_from_snapshot(resource, manager, committed)

    return router


def register_config_api(
    app: FastAPI,
    *,
    api_token: ManagementTokenSource,
    allowed_origins: Sequence[str],
    resources: Sequence[ManagedConfigResource],
    audit_recorder: ManagementAuditRecorder | None = None,
) -> None:
    """注册配置管理 API（幂等，经共享挂载接缝）。"""
    mount_management_router(
        app,
        registration_id="komari-management-config",
        allowed_origins=allowed_origins,
        audit_recorder=audit_recorder,
        router_factory=lambda recorder: create_config_router(
            api_token=api_token,
            resources=resources,
            audit_recorder=recorder,
        ),
    )
