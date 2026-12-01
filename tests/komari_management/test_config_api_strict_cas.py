"""TSK-211 验收（Seam 1）—— 受控存储替身下的通用动态配置严格 CAS 控制面测试。

通过公开 ``register_config_api`` 装配真实 FastAPI 应用、真实 ``ConfigManager``、
真实插件强类型配置 Schema（含秘密字段与跨字段约束）、真实 CORS 中间件与真实审计
跨度，仅替换最底层存储门面以确定性验证：

- OpenAPI 契约（必填 ``If-Match``、``revision``/``updated_at``、9 个封闭错误码）与
  CORS ``Access-Control-Expose-Headers: ETag``；
- 列表接口静态零 DB 访问；详情接口实时读取、空表初始化、存储异常/损坏 503 故障关闭；
- 同基线双客户端竞争（409）、缺失/非法 ``If-Match``（428/422）、空表直写拒绝（409）；
- 提交后响应归属不被更高并发提交篡改；
- 连续多字段保存、跨字段约束与同值/同密钥递增 ``revision``；
- 持久化成功与本地缓存落后解耦（``immediate`` 字段 ``effective_value = null``）；
- 多插件秘密字段与畸形请求全链路零回显及安全审计元数据；
- ``POST /reload`` 无 ``If-Match`` 重载与未分类异常 500 封闭外壳。
"""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
import pytest
from fastapi import FastAPI
from nonebot import logger as nonebot_logger

from komari_bot.config.typed_config import ensure_typed_config_model
from komari_bot.plugins.config_manager import manager as manager_module
from komari_bot.plugins.config_manager.manager import ConfigManager
from komari_bot.plugins.config_manager.storage import StoredConfig
from komari_bot.plugins.komari_management.config_api import (
    API_PREFIX,
    register_config_api,
)
from komari_bot.plugins.komari_management.managed_resources import (
    ManagedConfigResource,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel

    from komari_bot.management.management_audit import ManagementAuditEvent

_BASE_TIME = datetime(2026, 11, 29, 4, 0, 0, tzinfo=UTC)
_OPERATOR_TOKEN = "strict-cas-operator-token-0001"
_READONLY_TOKEN = "strict-cas-readonly-token-0001"
_ORIGIN = "https://console.example.com"

_CLOSED_ERROR_CODES = frozenset(
    {
        "resource_not_found",
        "precondition_required",
        "invalid_if_match",
        "revision_conflict",
        "unknown_field",
        "invalid_request",
        "invalid_field_value",
        "storage_unavailable",
        "internal_error",
    }
)


class _ControlledConfigStorage:
    """受控底层存储替身：模拟真实 PostgreSQL 单行表行锁、版本递增与故障注入。"""

    def __init__(self) -> None:
        self.rows: dict[str, StoredConfig] = {}
        self.fetch_calls: list[str] = []
        self.insert_calls: list[str] = []
        self.tx_calls: list[tuple[str, str, int]] = []
        self.fail_on_fetch: Exception | None = None
        self.fail_on_tx: Exception | None = None
        self.after_commit_hook: Callable[[str, StoredConfig], None] | None = None
        self.watchers: dict[str, Callable[[StoredConfig], None]] = {}

    def register_watcher(
        self,
        plugin_name: str,
        callback: Callable[[StoredConfig], None],
        *,
        max_staleness_seconds: float,
    ) -> None:
        del max_staleness_seconds
        self.watchers[plugin_name] = callback

    def seed(
        self,
        plugin_name: str,
        config_data: dict[str, Any],
        *,
        revision: int = 1,
        updated_at: datetime | None = None,
        raw: bool = False,
    ) -> StoredConfig:
        merged: dict[str, Any]
        if raw:
            merged = deepcopy(config_data)
        else:
            schema = ensure_typed_config_model(plugin_name)
            merged = schema().model_dump(mode="json") if schema is not None else {}
            merged.update(deepcopy(config_data))
        stored = StoredConfig(
            plugin_name=plugin_name,
            config_data=merged,
            revision=revision,
            updated_at=updated_at or (_BASE_TIME + timedelta(seconds=revision)),
        )
        self.rows[plugin_name] = stored
        return stored

    def fetch(self, plugin_name: str) -> StoredConfig | None:
        self.fetch_calls.append(plugin_name)
        if self.fail_on_fetch is not None:
            raise self.fail_on_fetch
        return self.rows.get(plugin_name)

    async def fetch_async(self, plugin_name: str) -> StoredConfig | None:
        return self.fetch(plugin_name)

    async def insert_if_absent_async(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
    ) -> StoredConfig:
        self.insert_calls.append(plugin_name)
        existing = self.rows.get(plugin_name)
        if existing is not None:
            return existing
        stored = StoredConfig(
            plugin_name=plugin_name,
            config_data=config.model_dump(mode="json"),
            revision=1,
            updated_at=_BASE_TIME + timedelta(seconds=1),
        )
        self.rows[plugin_name] = stored
        return stored

    async def update_if_unchanged_async(
        self,
        *,
        plugin_name: str,
        config: BaseModel,
        expected_updated_at: datetime,
    ) -> StoredConfig | None:
        current = self.rows.get(plugin_name)
        if current is None or current.updated_at != expected_updated_at:
            return None
        next_revision = current.revision + 1
        updated = StoredConfig(
            plugin_name=plugin_name,
            config_data=config.model_dump(mode="json"),
            revision=next_revision,
            updated_at=_BASE_TIME + timedelta(seconds=next_revision),
        )
        self.rows[plugin_name] = updated
        return updated

    async def update_field_transactional_if_revision_async(
        self,
        *,
        plugin_name: str,
        field_name: str,
        expected_revision: int,
        validator: Callable[[StoredConfig], BaseModel],
    ) -> StoredConfig | None:
        self.tx_calls.append((plugin_name, field_name, expected_revision))
        if self.fail_on_tx is not None:
            raise self.fail_on_tx
        current = self.rows.get(plugin_name)
        if current is None or current.revision != expected_revision:
            return None
        new_config = validator(current)
        next_revision = expected_revision + 1
        committed = StoredConfig(
            plugin_name=plugin_name,
            config_data=new_config.model_dump(mode="json"),
            revision=next_revision,
            updated_at=_BASE_TIME + timedelta(seconds=next_revision),
        )
        self.rows[plugin_name] = committed
        if self.after_commit_hook is not None:
            self.after_commit_hook(plugin_name, committed)
        return committed


def _auth_headers(
    *,
    token: str = _OPERATOR_TOKEN,
    reason: str | None = None,
    request_id: str | None = None,
    if_match: str | None = None,
    origin: str | None = None,
) -> dict[str, str]:
    headers = {"Authorization": f"Bearer {token}"}
    if reason is not None:
        headers["X-Komari-Change-Reason"] = reason
    if request_id is not None:
        headers["X-Request-ID"] = request_id
    if if_match is not None:
        headers["If-Match"] = if_match
    if origin is not None:
        headers["Origin"] = origin
    return headers


def _build_real_config_app(
    monkeypatch: pytest.MonkeyPatch,
    *,
    resource_ids: tuple[str, ...] = (
        "komari_search",
        "komari_decision",
        "komari_sentry",
        "embedding_provider",
        "group_history_summary",
    ),
    audit_events: list[ManagementAuditEvent] | None = None,
    audit_recorder_override: Any | None = None,
) -> tuple[FastAPI, _ControlledConfigStorage, dict[str, ConfigManager]]:
    storage = _ControlledConfigStorage()
    monkeypatch.setattr(manager_module, "get_config_storage", lambda: storage)

    managers: dict[str, ConfigManager] = {}
    resources: list[ManagedConfigResource] = []
    for resource_id in resource_ids:
        schema = ensure_typed_config_model(resource_id)
        assert schema is not None, f"{resource_id} schema 必须存在"
        manager = ConfigManager(resource_id, schema)
        managers[resource_id] = manager
        resources.append(
            ManagedConfigResource(
                resource_id=resource_id,
                display_name=resource_id.replace("_", " ").title(),
                manager_getter=lambda m=manager: m,
            )
        )

    async def _default_audit(event: ManagementAuditEvent) -> None:
        if audit_events is not None:
            audit_events.append(event)

    api_app = FastAPI()
    register_config_api(
        api_app,
        api_token=[
            {
                "credential_id": "strict-operator",
                "token": _OPERATOR_TOKEN,
                "permissions": ["*"],
            },
            {
                "credential_id": "strict-reader",
                "token": _READONLY_TOKEN,
                "permissions": ["config:read"],
            },
        ],
        allowed_origins=[_ORIGIN],
        resources=tuple(resources),
        audit_recorder=audit_recorder_override or _default_audit,
    )
    return api_app, storage, managers


def _client(api_app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api_app),
        base_url="http://management.test",
    )


@pytest.mark.asyncio
async def test_openapi_and_cors_expose_strict_cas_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.seed("komari_search", {})

    async with _client(api_app) as client:
        openapi_resp = await client.get("/openapi.json")
        detail_resp = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(origin=_ORIGIN),
        )

    assert openapi_resp.status_code == 200
    spec = openapi_resp.json()
    schemas = spec["components"]["schemas"]

    detail_schema = schemas["ConfigResourceDetail"]
    assert {"revision", "updated_at"} <= set(detail_schema["required"])
    assert detail_schema["properties"]["revision"]["minimum"] == 1
    assert detail_schema["properties"]["updated_at"]["format"] == "date-time"

    summary_schema = schemas["ConfigResourceSummary"]
    assert "revision" not in summary_schema["properties"]
    assert "updated_at" not in summary_schema["properties"]

    error_code_enum = schemas["ConfigErrorDetail"]["properties"]["code"]["enum"]
    assert set(error_code_enum) == _CLOSED_ERROR_CODES

    patch_op = spec["paths"][f"{API_PREFIX}/resources/{{resource_id}}/fields/{{field_name}}"]["patch"]
    if_match_params = [
        param
        for param in patch_op["parameters"]
        if param["in"] == "header" and param["name"].lower() == "if-match"
    ]
    assert len(if_match_params) == 1
    assert if_match_params[0]["required"] is True

    for status_code in ("404", "409", "422", "428", "500", "503"):
        resp_schema = patch_op["responses"][status_code]["content"]["application/json"]["schema"]
        assert resp_schema["$ref"].endswith("/ConfigErrorResponse"), status_code

    assert detail_resp.status_code == 200
    assert detail_resp.headers.get("access-control-allow-origin") == _ORIGIN
    exposed = {
        item.strip().lower()
        for item in detail_resp.headers.get("access-control-expose-headers", "").split(",")
        if item.strip()
    }
    assert "etag" in exposed


@pytest.mark.asyncio
async def test_list_is_static_and_detail_reads_fresh_storage_or_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.fail_on_fetch = OSError("pg down")

    async with _client(api_app) as client:
        # 1. 存储不可用时，静态列表仍返回 200 且不触发 DB 读取、不含 revision
        listed = await client.get(f"{API_PREFIX}/resources", headers=_auth_headers())
        assert listed.status_code == 200
        assert storage.fetch_calls == []
        for item in listed.json()["items"]:
            assert "revision" not in item
            assert "updated_at" not in item

        # 2. 空表首次读取自动初始化 revision=1
        storage.fail_on_fetch = None
        first_detail = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert first_detail.status_code == 200
        assert first_detail.headers["etag"] == '"1"'
        first_body = first_detail.json()
        assert first_body["revision"] == 1
        assert first_body["updated_at"].endswith("Z")
        assert first_body["values"]["max_results"] == 5
        assert first_body["field_states"]["max_results"]["effective_value"] == 5

        # 3. 外部直接推进数据库至 revision=2，紧接着 GET 绕过 1s 缓存立即读到新修订
        storage.seed("komari_search", {"max_results": 9}, revision=2)
        second_detail = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert second_detail.status_code == 200
        assert second_detail.headers["etag"] == '"2"'
        assert second_detail.json()["revision"] == 2
        assert second_detail.json()["values"]["max_results"] == 9

        # 4. 数据库不可用时返回 503 storage_unavailable，绝不退回内存缓存
        storage.fail_on_fetch = OSError("connection lost")
        unavailable = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert unavailable.status_code == 503
        assert unavailable.json()["detail"]["code"] == "storage_unavailable"

        # 5. 数据库行损坏（非法值或非法 revision <= 0）时均返回 503 storage_unavailable
        storage.fail_on_fetch = None
        storage.seed("komari_search", {"max_results": -999}, revision=3, raw=True)
        corrupted = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert corrupted.status_code == 503
        assert corrupted.json()["detail"]["code"] == "storage_unavailable"
        assert "-999" not in corrupted.text

        storage.seed("komari_search", {}, revision=0)
        corrupted_revision = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert corrupted_revision.status_code == 503
        assert corrupted_revision.json()["detail"]["code"] == "storage_unavailable"

        # 6. 空表首次读取遭遇并发插入未归一化行时仍执行缺省字段同步并正常返回
        storage.rows.pop("komari_search", None)

        async def _concurrent_insert_partial(
            *,
            plugin_name: str,
            config: BaseModel,
        ) -> StoredConfig:
            del config
            return storage.seed(plugin_name, {"max_results": 8}, revision=1, raw=True)

        storage.insert_if_absent_async = _concurrent_insert_partial  # type: ignore[method-assign]
        synced_detail = await client.get(
            f"{API_PREFIX}/resources/komari_search",
            headers=_auth_headers(),
        )
        assert synced_detail.status_code == 200
        assert synced_detail.json()["revision"] == 2
        assert synced_detail.headers["etag"] == '"2"'
        assert synced_detail.json()["values"]["max_results"] == 8


@pytest.mark.asyncio
async def test_dual_client_same_baseline_race_rejects_stale_with_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.seed("komari_search", {"max_results": 5}, revision=42)

    async with _client(api_app) as client:
        view_a = await client.get(
            f"{API_PREFIX}/resources/komari_search", headers=_auth_headers()
        )
        view_b = await client.get(
            f"{API_PREFIX}/resources/komari_search", headers=_auth_headers()
        )
        assert view_a.headers["etag"] == '"42"'
        assert view_b.headers["etag"] == '"42"'

        commit_a = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="client A update",
                request_id="race-a",
                if_match=view_a.headers["etag"],
            ),
            json={"value": 8},
        )
        commit_b = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="client B stale update",
                request_id="race-b",
                if_match=view_b.headers["etag"],
            ),
            json={"value": 3},
        )
        after = await client.get(
            f"{API_PREFIX}/resources/komari_search", headers=_auth_headers()
        )

    assert commit_a.status_code == 200
    assert commit_a.headers["etag"] == '"43"'
    assert commit_a.json()["revision"] == 43
    assert commit_a.json()["values"]["max_results"] == 8

    assert commit_b.status_code == 409
    assert commit_b.json()["detail"]["code"] == "revision_conflict"

    assert after.status_code == 200
    assert after.json()["revision"] == 43
    assert after.json()["values"]["max_results"] == 8


@pytest.mark.parametrize(
    "bad_if_match",
    [
        "",
        "   ",
        "*",
        'W/"1"',
        "1",
        '"0"',
        '"-1"',
        '"01"',
        '"abc"',
        '"1", "2"',
    ],
)
@pytest.mark.asyncio
async def test_invalid_if_match_matrix_rejected_with_422_and_zero_audit(
    monkeypatch: pytest.MonkeyPatch,
    bad_if_match: str,
) -> None:
    audit_events: list[ManagementAuditEvent] = []
    api_app, storage, _ = _build_real_config_app(monkeypatch, audit_events=audit_events)
    storage.seed("komari_search", {"max_results": 5}, revision=1)

    async with _client(api_app) as client:
        resp = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="invalid if-match",
                request_id="invalid-if-match",
                if_match=bad_if_match,
            ),
            json={"value": 7},
        )

    assert resp.status_code == 422
    assert resp.json()["detail"]["code"] == "invalid_if_match"
    assert storage.tx_calls == []
    assert audit_events == []
    assert storage.rows["komari_search"].revision == 1


@pytest.mark.asyncio
async def test_missing_duplicate_if_match_and_empty_table_patch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_events: list[ManagementAuditEvent] = []
    api_app, storage, _ = _build_real_config_app(monkeypatch, audit_events=audit_events)

    async with _client(api_app) as client:
        # 1. 缺失 If-Match -> 428 precondition_required，零审计
        missing_hdr = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(reason="missing if-match", request_id="missing-if-match"),
            json={"value": 7},
        )
        # 2. 重复 If-Match 请求头 -> 422 invalid_if_match，零审计
        dup_hdr = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=[
                ("Authorization", f"Bearer {_OPERATOR_TOKEN}"),
                ("X-Komari-Change-Reason", "duplicate header"),
                ("X-Request-ID", "dup-if-match"),
                ("If-Match", '"1"'),
                ("If-Match", '"2"'),
            ],
            json={"value": 7},
        )
        # 3. 空表直接 PATCH -> 409 revision_conflict，不隐式建行
        empty_patch = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="patch empty row",
                request_id="empty-patch",
                if_match=' "1" ',
            ),
            json={"value": 7},
        )

    assert missing_hdr.status_code == 428
    assert missing_hdr.json()["detail"]["code"] == "precondition_required"
    assert dup_hdr.status_code == 422
    assert dup_hdr.json()["detail"]["code"] == "invalid_if_match"

    assert empty_patch.status_code == 409
    assert empty_patch.json()["detail"]["code"] == "revision_conflict"
    assert "komari_search" not in storage.rows
    assert storage.insert_calls == []
    assert [e.outcome for e in audit_events] == ["started", "failed"]
    assert audit_events[-1].metadata == {
        "expected_revision": 1,
        "new_revision": None,
        "result_code": "revision_conflict",
    }


@pytest.mark.asyncio
async def test_request_validation_auth_reason_and_unknown_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_events: list[ManagementAuditEvent] = []
    api_app, storage, _ = _build_real_config_app(monkeypatch, audit_events=audit_events)
    storage.seed("komari_search", {"max_results": 5}, revision=1)
    canary = "canary-extra-key-secret-value-001"

    async with _client(api_app) as client:
        unauth = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            json={"value": 7},
        )
        forbidden = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                token=_READONLY_TOKEN,
                reason="readonly",
                if_match='"1"',
            ),
            json={"value": 7},
        )
        no_reason = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(if_match='"1"'),
            json={"value": 7},
        )
        bad_reason = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(reason="x" * 201, if_match='"1"'),
            json={"value": 7},
        )
        bad_req_id = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="ok", request_id="invalid req id!", if_match='"1"'
            ),
            json={"value": 7},
        )
        bad_json = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers={
                **_auth_headers(reason="ok", request_id="bad-json", if_match='"1"'),
                "Content-Type": "application/json",
            },
            content=f'{{"value": {canary}',
        )
        extra_key = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(reason="ok", request_id="extra-key", if_match='"1"'),
            json={"value": 7, "extra": canary},
        )
        unknown_res = await client.patch(
            f"{API_PREFIX}/resources/nonexistent/fields/max_results",
            headers=_auth_headers(reason="ok", request_id="unknown-res", if_match='"1"'),
            json={"value": 7},
        )
        unknown_field = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/no_such_field",
            headers=_auth_headers(reason="ok", request_id="unknown-field", if_match='"1"'),
            json={"value": 7},
        )
        internal_field = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/revision",
            headers=_auth_headers(
                reason="ok", request_id="internal-field", if_match='"1"'
            ),
            json={"value": 99},
        )

    assert unauth.status_code == 401
    assert forbidden.status_code == 403
    assert no_reason.status_code == 400
    for invalid_resp in (bad_reason, bad_req_id, bad_json, extra_key):
        assert invalid_resp.status_code == 422
        assert invalid_resp.json()["detail"]["code"] == "invalid_request"
        assert canary not in invalid_resp.text
    assert unknown_res.status_code == 404
    assert unknown_res.json()["detail"]["code"] == "resource_not_found"
    assert unknown_field.status_code == 422
    assert unknown_field.json()["detail"]["code"] == "unknown_field"
    assert internal_field.status_code == 422
    assert internal_field.json()["detail"]["code"] == "unknown_field"
    assert audit_events == []
    assert storage.tx_calls == []


@pytest.mark.asyncio
async def test_commit_to_response_interleaving_preserves_committed_revision_and_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.seed("komari_search", {"max_results": 5}, revision=42)

    def _inject_concurrent_commit(plugin_name: str, committed: StoredConfig) -> None:
        if plugin_name == "komari_search" and committed.revision == 43:
            newer = storage.seed("komari_search", {"max_results": 9}, revision=44)
            storage.watchers["komari_search"](newer)

    storage.after_commit_hook = _inject_concurrent_commit

    async with _client(api_app) as client:
        resp_43 = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="interleaved update",
                request_id="interleave-43",
                if_match='"42"',
            ),
            json={"value": 6},
        )
        latest = await client.get(
            f"{API_PREFIX}/resources/komari_search", headers=_auth_headers()
        )

    assert resp_43.status_code == 200
    assert resp_43.headers["etag"] == '"43"'
    body_43 = resp_43.json()
    assert body_43["revision"] == 43
    assert body_43["values"]["max_results"] == 6
    assert body_43["field_states"]["max_results"]["effective_value"] == 6

    assert latest.status_code == 200
    assert latest.headers["etag"] == '"44"'
    assert latest.json()["revision"] == 44
    assert latest.json()["values"]["max_results"] == 9


@pytest.mark.asyncio
async def test_sequential_save_cross_field_constraints_and_same_value_secret_increment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.seed(
        "group_history_summary",
        {
            "min_summary_count": 20,
            "summary_default_count": 50,
            "max_summary_count": 100,
            "summary_tool_scan_limit": 100,
        },
        revision=1,
    )
    storage.seed(
        "komari_search",
        {"search_api_key": "same-secret-value-001"},
        revision=1,
    )

    async with _client(api_app) as client:
        # 1. 连续多字段推进 + 同值写入递增 revision
        step_1 = await client.patch(
            f"{API_PREFIX}/resources/group_history_summary/fields/summary_tool_scan_limit",
            headers=_auth_headers(reason="step 1", request_id="seq-1", if_match='"1"'),
            json={"value": 150},
        )
        step_2 = await client.patch(
            f"{API_PREFIX}/resources/group_history_summary/fields/max_summary_count",
            headers=_auth_headers(
                reason="step 2", request_id="seq-2", if_match=step_1.headers["etag"]
            ),
            json={"value": 120},
        )
        step_3_same = await client.patch(
            f"{API_PREFIX}/resources/group_history_summary/fields/max_summary_count",
            headers=_auth_headers(
                reason="step 3 same value",
                request_id="seq-3",
                if_match=step_2.headers["etag"],
            ),
            json={"value": 120},
        )
        assert step_1.status_code == 200 and step_1.json()["revision"] == 2
        assert step_2.status_code == 200 and step_2.json()["revision"] == 3
        assert step_3_same.status_code == 200 and step_3_same.json()["revision"] == 4

        # 2. 外部把 max_summary_count 改小为 30（revision=5）；旧基线 "4" 提交 min=40
        # 必须优先返回 409 revision_conflict，而不是基于新版兄弟字段误报 422
        storage.seed(
            "group_history_summary",
            {
                "min_summary_count": 20,
                "summary_default_count": 30,
                "max_summary_count": 30,
                "summary_tool_scan_limit": 150,
            },
            revision=5,
        )
        stale_cross = await client.patch(
            f"{API_PREFIX}/resources/group_history_summary/fields/min_summary_count",
            headers=_auth_headers(
                reason="stale cross-field", request_id="stale-cross", if_match='"4"'
            ),
            json={"value": 40},
        )
        assert stale_cross.status_code == 409
        assert stale_cross.json()["detail"]["code"] == "revision_conflict"

        # 3. 使用最新基线 "5" 提交违反跨字段约束的值 -> 422 invalid_field_value
        invalid_cross = await client.patch(
            f"{API_PREFIX}/resources/group_history_summary/fields/min_summary_count",
            headers=_auth_headers(
                reason="invalid cross-field", request_id="invalid-cross", if_match='"5"'
            ),
            json={"value": 40},
        )
        assert invalid_cross.status_code == 422
        assert invalid_cross.json()["detail"]["code"] == "invalid_field_value"
        assert "min_summary_count" in invalid_cross.json()["detail"]["message"]
        assert storage.rows["group_history_summary"].revision == 5

        # 4. 秘密字段同值写入仍然正常递增 revision（防相等性探测侧信道）
        same_secret = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/search_api_key",
            headers=_auth_headers(
                reason="same secret write", request_id="same-secret", if_match='"1"'
            ),
            json={"value": "same-secret-value-001"},
        )
        assert same_secret.status_code == 200
        assert same_secret.headers["etag"] == '"2"'
        assert same_secret.json()["revision"] == 2
        assert same_secret.json()["values"]["search_api_key"] == "******"
        assert "same-secret-value-001" not in same_secret.text


@pytest.mark.asyncio
async def test_persisted_success_decoupled_from_lagging_local_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    storage = _ControlledConfigStorage()
    monkeypatch.setattr(manager_module, "get_config_storage", lambda: storage)

    search_schema = ensure_typed_config_model("komari_search")
    sentry_schema = ensure_typed_config_model("komari_sentry")
    assert search_schema is not None and sentry_schema is not None
    real_search_manager = ConfigManager("komari_search", search_schema)
    real_sentry_manager = ConfigManager("komari_sentry", sentry_schema)
    storage.seed("komari_search", {"max_results": 5}, revision=1)
    storage.seed("komari_sentry", {"sentry_enabled": False}, revision=1)
    await real_search_manager.get_fresh_snapshot_async()
    lagging_snapshot = real_search_manager.get_cached_versioned_snapshot()

    class _LaggingCacheProxy:
        """包装真实 ConfigManager：保留真实持久化，仅暴露滞后至 rev=1 的本地缓存视图。"""

        def __init__(self, inner: ConfigManager) -> None:
            self._inner = inner

        @property
        def config_source(self) -> str:
            return self._inner.config_source

        @property
        def config_schema(self) -> type[BaseModel]:
            return self._inner.config_schema

        def get_cached_versioned_snapshot_or_none(self) -> Any:
            return lagging_snapshot

        async def get_fresh_snapshot_async(self) -> Any:
            return await self._inner.get_fresh_snapshot_async()

        async def reload_snapshot_async(self) -> Any:
            return await self._inner.reload_snapshot_async()

        async def update_field_strict_async(
            self,
            field_name: str,
            value: object,
            *,
            expected_revision: int,
        ) -> Any:
            return await self._inner.update_field_strict_async(
                field_name,
                value,
                expected_revision=expected_revision,
            )

    api_app = FastAPI()
    register_config_api(
        api_app,
        api_token=[
            {
                "credential_id": "strict-operator",
                "token": _OPERATOR_TOKEN,
                "permissions": ["*"],
            }
        ],
        allowed_origins=[_ORIGIN],
        resources=(
            ManagedConfigResource(
                resource_id="komari_search",
                display_name="Komari Search",
                manager_getter=lambda: _LaggingCacheProxy(real_search_manager),
            ),
            ManagedConfigResource(
                resource_id="komari_sentry",
                display_name="Komari Sentry",
                manager_getter=lambda: real_sentry_manager,
            ),
        ),
    )

    async with _client(api_app) as client:
        lagged_resp = await client.patch(
            f"{API_PREFIX}/resources/komari_search/fields/max_results",
            headers=_auth_headers(
                reason="cache lags commit", request_id="lagged-cache", if_match='"1"'
            ),
            json={"value": 8},
        )
        restart_resp = await client.patch(
            f"{API_PREFIX}/resources/komari_sentry/fields/sentry_enabled",
            headers=_auth_headers(
                reason="restart field", request_id="restart-field", if_match='"1"'
            ),
            json={"value": True},
        )

    assert lagged_resp.status_code == 200
    assert lagged_resp.headers["etag"] == '"2"'
    assert lagged_resp.json()["revision"] == 2
    assert lagged_resp.json()["field_states"]["max_results"]["configured_value"] == 8
    assert lagged_resp.json()["field_states"]["max_results"]["effective_value"] is None

    assert restart_resp.status_code == 200
    assert restart_resp.json()["field_states"]["sentry_enabled"]["configured_value"] is True
    assert restart_resp.json()["field_states"]["sentry_enabled"]["effective_value"] is None
    assert restart_resp.json()["field_states"]["sentry_enabled"]["restart_required"] is True


@pytest.mark.asyncio
async def test_multi_plugin_secrets_and_rejected_inputs_never_echo_in_response_logs_or_audit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_events: list[ManagementAuditEvent] = []
    api_app, storage, _ = _build_real_config_app(monkeypatch, audit_events=audit_events)
    storage.seed("komari_decision", {}, revision=1)
    storage.seed("komari_search", {}, revision=1)
    storage.seed("komari_sentry", {}, revision=1)
    storage.seed("embedding_provider", {}, revision=1)

    captured_logs: list[str] = []
    sink_id = nonebot_logger.add(lambda msg: captured_logs.append(str(msg)), level="DEBUG")
    logging_records: list[str] = []

    class _ListHandler(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            logging_records.append(self.format(record))

    std_handler = _ListHandler()
    root_logger = logging.getLogger()
    root_logger.addHandler(std_handler)

    secret_cases = [
        ("komari_decision", "jev_api_key", "canary-jev-secret-001", "******"),
        ("komari_search", "search_api_key", "canary-search-secret-002", "******"),
        ("komari_sentry", "dsn", "https://canary-dsn-003@sentry.invalid/1", None),
    ]
    bad_jev_key_canary = "canary invalid secret with spaces 005"
    bad_search_dict_canary = "canary-search-dict-key-006"
    bad_sentry_dict_canary = "canary-sentry-dict-key-007"

    try:
        async with _client(api_app) as client:
            for resource_id, field_name, secret_val, expected_effective in secret_cases:
                ok = await client.patch(
                    f"{API_PREFIX}/resources/{resource_id}/fields/{field_name}",
                    headers=_auth_headers(
                        reason="set secret",
                        request_id=f"set-{resource_id}",
                        if_match='"1"',
                    ),
                    json={"value": secret_val},
                )
                assert ok.status_code == 200
                assert ok.json()["values"][field_name] == "******"
                assert (
                    ok.json()["field_states"][field_name]["effective_value"]
                    == expected_effective
                )
                assert secret_val not in ok.text

            bad_secret = await client.patch(
                f"{API_PREFIX}/resources/komari_decision/fields/jev_api_key",
                headers=_auth_headers(
                    reason="bad secret",
                    request_id="bad-jev-secret",
                    if_match='"2"',
                ),
                json={"value": bad_jev_key_canary},
            )
            assert bad_secret.status_code == 422
            assert bad_secret.json()["detail"]["code"] == "invalid_field_value"
            assert "jev_api_key" in bad_secret.json()["detail"]["message"]
            assert bad_jev_key_canary not in bad_secret.text
            assert "input_value" not in bad_secret.text

            bad_search_dict = await client.patch(
                f"{API_PREFIX}/resources/komari_search/fields/search_api_key",
                headers=_auth_headers(
                    reason="bad search dict",
                    request_id="bad-search-dict",
                    if_match='"2"',
                ),
                json={"value": {bad_search_dict_canary: 123}},
            )
            assert bad_search_dict.status_code == 422
            assert bad_search_dict.json()["detail"]["code"] == "invalid_field_value"
            assert "search_api_key" in bad_search_dict.json()["detail"]["message"]
            assert bad_search_dict_canary not in bad_search_dict.text
            assert "input_value" not in bad_search_dict.text

            bad_sentry_dict = await client.patch(
                f"{API_PREFIX}/resources/komari_sentry/fields/dsn",
                headers=_auth_headers(
                    reason="bad sentry dict",
                    request_id="bad-sentry-dict",
                    if_match='"2"',
                ),
                json={"value": {bad_sentry_dict_canary: 456}},
            )
            assert bad_sentry_dict.status_code == 422
            assert bad_sentry_dict.json()["detail"]["code"] == "invalid_field_value"
            assert "dsn" in bad_sentry_dict.json()["detail"]["message"]
            assert bad_sentry_dict_canary not in bad_sentry_dict.text
            assert "input_value" not in bad_sentry_dict.text
    finally:
        nonebot_logger.remove(sink_id)
        root_logger.removeHandler(std_handler)

    serialized_audit = json.dumps(
        [event.to_dict() for event in audit_events], ensure_ascii=False
    )
    all_logs = "\n".join(captured_logs + logging_records)
    for _, _, secret_val, _ in secret_cases:
        assert secret_val not in serialized_audit
        assert secret_val not in all_logs
    for canary in (
        bad_jev_key_canary,
        bad_search_dict_canary,
        bad_sentry_dict_canary,
    ):
        assert canary not in serialized_audit
        assert canary not in all_logs

    # 校验 PATCH 审计精确包含 expected_revision / new_revision / result_code
    patch_results = [
        event for event in audit_events if event.outcome in {"succeeded", "failed"}
    ]
    assert patch_results[-1].metadata == {
        "expected_revision": 2,
        "new_revision": None,
        "result_code": "invalid_field_value",
    }
    assert patch_results[0].metadata == {
        "expected_revision": 1,
        "new_revision": 2,
        "result_code": "succeeded",
    }


@pytest.mark.asyncio
async def test_reload_compatibility_storage_error_and_internal_error_envelope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    audit_events: list[ManagementAuditEvent] = []
    api_app, storage, _ = _build_real_config_app(monkeypatch, audit_events=audit_events)
    storage.seed("komari_search", {"max_results": 7}, revision=10)

    async with _client(api_app) as client:
        reloaded = await client.post(
            f"{API_PREFIX}/resources/komari_search/reload",
            headers=_auth_headers(reason="ops reload", request_id="ops-reload-ok"),
        )
        assert reloaded.status_code == 200
        assert reloaded.headers["etag"] == '"10"'
        assert reloaded.json()["revision"] == 10
        assert reloaded.json()["values"]["max_results"] == 7

        storage.fail_on_fetch = OSError("pg down")
        reload_err = await client.post(
            f"{API_PREFIX}/resources/komari_search/reload",
            headers=_auth_headers(reason="ops reload fail", request_id="ops-reload-err"),
        )
        assert reload_err.status_code == 503
        assert reload_err.json()["detail"]["code"] == "storage_unavailable"

    assert audit_events[1].metadata == {
        "new_revision": 10,
        "result_code": "succeeded",
    }
    assert audit_events[3].metadata == {
        "new_revision": None,
        "result_code": "storage_unavailable",
    }

    # 未分类异常统一落入 500 internal_error，不回显异常原文
    async def _exploding_audit(_event: ManagementAuditEvent) -> None:
        msg = "audit-sink-canary-boom"
        raise RuntimeError(msg)

    boom_app, boom_storage, _ = _build_real_config_app(
        monkeypatch, audit_recorder_override=_exploding_audit
    )
    boom_storage.seed("komari_search", {}, revision=1)
    async with _client(boom_app) as client:
        boom_resp = await client.post(
            f"{API_PREFIX}/resources/komari_search/reload",
            headers=_auth_headers(reason="boom", request_id="boom-500"),
        )
    assert boom_resp.status_code == 500
    assert boom_resp.json()["detail"]["code"] == "internal_error"
    assert "audit-sink-canary-boom" not in boom_resp.text


@pytest.mark.asyncio
async def test_embedding_provider_resource_exposes_only_tuning_fields_and_rejects_retired_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api_app, storage, _ = _build_real_config_app(monkeypatch)
    storage.seed("embedding_provider", {}, revision=1)

    async with _client(api_app) as client:
        detail = await client.get(
            f"{API_PREFIX}/resources/embedding_provider",
            headers=_auth_headers(token=_READONLY_TOKEN),
        )
        assert detail.status_code == 200
        assert set(detail.json()["values"]) == {
            "request_connect_timeout_seconds",
            "request_read_timeout_seconds",
            "request_total_timeout_seconds",
            "request_retry_attempts",
            "request_retry_backoff_seconds",
            "response_max_bytes",
        }

        for retired_field, value in (
            ("embedding_model", "bge-m3"),
            ("embedding_api_url", "https://example.com/v1/embeddings"),
            ("embedding_api_key", "secret"),
            ("embedding_dimension", 1024),
            ("rerank_enabled", True),
            ("rerank_model", "rerank"),
        ):
            rejected = await client.patch(
                f"{API_PREFIX}/resources/embedding_provider/fields/{retired_field}",
                headers=_auth_headers(
                    reason="reject retired",
                    request_id=f"reject-{retired_field}",
                    if_match='"1"',
                ),
                json={"value": value},
            )
            assert rejected.status_code == 422, retired_field
            assert rejected.json()["detail"]["code"] == "unknown_field", retired_field

        updated = await client.patch(
            f"{API_PREFIX}/resources/embedding_provider/fields/request_connect_timeout_seconds",
            headers=_auth_headers(
                reason="update tuning",
                request_id="update-connect-timeout",
                if_match='"1"',
            ),
            json={"value": 7.5},
        )
        assert updated.status_code == 200
        assert updated.json()["revision"] == 2
        assert updated.json()["values"]["request_connect_timeout_seconds"] == 7.5

