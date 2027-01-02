"""TSK-264 共享管理路由挂载模块验收（ADR-0002 / ADR-0005 / ADR-0012）。

``komari_bot.management.management_mounting`` 是全部十二个管理面 HTTP 适配器
唯一的挂载接缝。本文件只经各插件顶层 ``register_*_api`` 入口与共享挂载模块
的公开函数断言外部可观测行为：

- 已挂载前缀从真实路由派生，恰为十二个 ``/api/v2/*`` 前缀（含角色名绑定修
  复、俄罗斯轮盘与判定诊断三个历史遗漏项），且路由面与 OpenAPI 面同时成立；
- 同一注册标识二次挂载为零新增（路由对象、前缀顺序、CORS 中间件都不重复）；
- 晚挂载无条件失效 FastAPI OpenAPI 缓存，文档不再陈旧；
- 缺省审计记录器解析为共享持久化落盘记录器，空操作回退不可表达；
- 无前缀 ``APIRouter`` 以前缀段最长公共路径派生挂载前缀，``group_admission``
  因此不需要新增插件导出。
"""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import APIRouter, FastAPI

from komari_bot.management.management_audit import (
    ManagementAuditEvent,
    record_management_audit_event,
)
from komari_bot.management.management_mounting import (
    mount_management_router,
    mounted_management_prefixes,
    resolve_management_audit_recorder,
)
from komari_bot.plugins.character_binding.management_api import (
    register_character_binding_repair_api,
)
from komari_bot.plugins.group_admission import register_group_admission_api
from komari_bot.plugins.komari_help.api import register_help_api
from komari_bot.plugins.komari_knowledge.api import register_knowledge_api
from komari_bot.plugins.komari_management.announce_api import register_announce_api
from komari_bot.plugins.komari_roulette.management_api import (
    register_roulette_management_api,
)
from komari_bot.plugins.komari_search.api import register_search_api
from tests.management.management_mounting_support import (
    MANAGEMENT_PREFIXES,
    STATUS_PAGE_URL,
    cors_middleware_count,
    credentials,
    mount_all_management_adapters,
)

#: 十二个前缀下的 distinct OpenAPI 路径总数（回归锚点，不是路由条目数）。
EXPECTED_OPENAPI_PATH_COUNT = 37


def test_mounted_prefixes_cover_all_twelve_management_adapters() -> None:
    """十二个适配器挂载后，派生前缀集合与公开契约逐字一致。"""
    app = FastAPI()
    mount_all_management_adapters(app, api_token=credentials())

    prefixes = mounted_management_prefixes(app)

    assert len(prefixes) == len(MANAGEMENT_PREFIXES), prefixes
    assert set(prefixes) == set(MANAGEMENT_PREFIXES), prefixes
    assert prefixes == MANAGEMENT_PREFIXES, "挂载顺序必须稳定且可复述"


def test_mounted_routes_and_openapi_paths_cover_every_prefix() -> None:
    """每个派生前缀都真实可达（OpenAPI 路径集）且路径总数不漂移。"""
    app = FastAPI()
    mount_all_management_adapters(app, api_token=credentials())

    openapi_paths = set(app.openapi()["paths"])

    for prefix in MANAGEMENT_PREFIXES:
        assert any(path.startswith(f"{prefix}/") for path in openapi_paths), prefix
    assert len(openapi_paths) == EXPECTED_OPENAPI_PATH_COUNT, sorted(openapi_paths)


def test_second_full_mount_adds_no_routes_and_one_cors_middleware() -> None:
    """同一注册标识二次挂载零新增：路由对象、前缀、CORS 中间件都不重复。"""
    app = FastAPI()
    origins = ["https://ui.example.com"]
    mount_all_management_adapters(
        app,
        api_token=credentials(),
        allowed_origins=origins,
    )

    routes_after_first = list(app.routes)
    prefixes_after_first = mounted_management_prefixes(app)

    mount_all_management_adapters(
        app,
        api_token=credentials(),
        allowed_origins=origins,
    )

    assert list(app.routes) == routes_after_first
    assert mounted_management_prefixes(app) == prefixes_after_first
    assert cors_middleware_count(app) == 1
    assert app.state.komari_management_cors_origins == tuple(origins)


def test_late_mount_refreshes_cached_openapi_schema() -> None:
    """晚挂载必须失效已缓存的 OpenAPI 文档，后挂载前缀不得缺席。"""
    app = FastAPI()
    token = credentials()
    register_search_api(app, api_token=token, allowed_origins=[])

    cached_before_late_mount = app.openapi()

    assert "/api/v2/komari-search/provider-descriptors" in cached_before_late_mount[
        "paths"
    ]
    assert not any(
        path.startswith("/api/v2/komari-announce")
        for path in cached_before_late_mount["paths"]
    )

    register_announce_api(
        app,
        api_token=token,
        allowed_origins=[],
        status_page_url=STATUS_PAGE_URL,
    )
    refreshed = app.openapi()

    assert "/api/v2/komari-announce/maintenance" in refreshed["paths"]
    assert "/api/v2/komari-search/provider-descriptors" in refreshed["paths"]


def test_group_admission_prefix_is_derived_without_new_plugin_export() -> None:
    """无 ``API_PREFIX`` 导出的适配器同样派生出正确的挂载前缀。"""
    import komari_bot.plugins.group_admission as admission_package

    assert not hasattr(admission_package, "API_PREFIX"), (
        "group_admission 的顶层导出面由 ADR-0012 冻结，不得新增前缀常量"
    )

    app = FastAPI()
    register_group_admission_api(app, api_token=credentials(), allowed_origins=[])

    assert mounted_management_prefixes(app) == ("/api/v2/group-admission",)


def test_unprefixed_router_prefix_is_derived_from_common_path_segments() -> None:
    """无前缀 router 以前缀段最长公共路径派生，路径参数段不参与。"""
    app = FastAPI()
    router = APIRouter()

    @router.get("/api/v2/example/one")
    async def example_one() -> dict[str, str]:
        return {"status": "one"}

    @router.get("/api/v2/example/two/{item}")
    async def example_two(item: str) -> dict[str, str]:
        return {"status": item}

    mounted = mount_management_router(
        app,
        registration_id="example-derived",
        allowed_origins=[],
        router=router,
    )

    assert mounted == ("/api/v2/example",)
    assert mounted_management_prefixes(app) == ("/api/v2/example",)


def test_mount_rejects_missing_or_ambiguous_router_source() -> None:
    """既不提供 router 又提供两者都是装配错误，必须在挂载前失败。"""
    app = FastAPI()
    router = APIRouter()

    with pytest.raises(ValueError, match="router"):
        mount_management_router(
            app,
            registration_id="missing-source",
            allowed_origins=[],
        )
    with pytest.raises(ValueError, match="router"):
        mount_management_router(
            app,
            registration_id="ambiguous-source",
            allowed_origins=[],
            router=router,
            router_factory=lambda _recorder: router,
        )
    assert mounted_management_prefixes(app) == ()


def test_mount_rejects_router_with_audit_recorder() -> None:
    """``router`` 形态无法接收审计记录器，同时传入必须当场拒绝。"""
    app = FastAPI()
    router = APIRouter()

    async def _recorder(event: ManagementAuditEvent) -> None:
        del event

    with pytest.raises(ValueError, match="audit_recorder"):
        mount_management_router(
            app,
            registration_id="router-with-recorder",
            allowed_origins=[],
            router=router,
            audit_recorder=_recorder,
        )
    assert mounted_management_prefixes(app) == ()


def test_repeat_registration_constructs_no_router_or_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """幂等重复注册不得重建路由器或鉴权依赖（零装配工作）。"""
    from komari_bot.plugins.character_binding import management_api as binding_api
    from komari_bot.plugins.group_admission import management_api as admission_api
    from komari_bot.plugins.komari_help import api as help_api
    from komari_bot.plugins.komari_knowledge import api as knowledge_api
    from komari_bot.plugins.komari_roulette import management_api as roulette_api
    from komari_bot.plugins.komari_search import api as search_api

    token = credentials()
    app = FastAPI()

    def _register_all() -> None:
        register_help_api(
            app,
            api_token=token,
            allowed_origins=[],
            engine_getter=lambda: None,
        )
        register_knowledge_api(
            app,
            api_token=token,
            allowed_origins=[],
            engine_getter=lambda: None,
        )
        register_search_api(app, api_token=token, allowed_origins=[])
        register_group_admission_api(app, api_token=token, allowed_origins=[])
        register_character_binding_repair_api(
            app,
            api_token=token,
            allowed_origins=[],
            service_getter=lambda: None,
        )
        register_roulette_management_api(
            app,
            api_token=token,
            allowed_origins=[],
            observation_getter=lambda: None,
        )

    _register_all()
    routes_after_first = list(app.routes)

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("重复注册不得重建路由器或鉴权依赖")

    for module, attribute in (
        (help_api, "create_help_router"),
        (knowledge_api, "create_knowledge_router"),
        (search_api, "create_search_router"),
        (binding_api, "create_bearer_auth_dependency"),
        (admission_api, "create_bearer_auth_dependency"),
        (roulette_api, "create_bearer_auth_dependency"),
    ):
        monkeypatch.setattr(module, attribute, _forbidden)

    _register_all()

    assert list(app.routes) == routes_after_first
    assert len(mounted_management_prefixes(app)) == 6


def test_resolver_defaults_to_the_persisted_recorder() -> None:
    """缺省解析结果是共享持久化落盘记录器；显式记录器原样透传。"""
    assert resolve_management_audit_recorder(None) is record_management_audit_event

    recorded: list[ManagementAuditEvent] = []

    async def _custom_recorder(event: ManagementAuditEvent) -> None:
        recorded.append(event)

    assert resolve_management_audit_recorder(_custom_recorder) is _custom_recorder


def test_router_factory_receives_the_fully_resolved_recorder() -> None:
    """工厂形态让缺省审计在结构上不可空：挂载即注入可用记录器。"""
    app = FastAPI()
    received: list[Any] = []

    def _factory(recorder: Any) -> APIRouter:
        received.append(recorder)
        router = APIRouter()

        @router.get("/api/v2/factory-probe/status")
        async def probe() -> dict[str, str]:
            return {"status": "ok"}

        @router.get("/api/v2/factory-probe/mounted")
        async def mounted() -> dict[str, str]:
            return {"status": "mounted"}

        return router

    mount_management_router(
        app,
        registration_id="factory-probe",
        allowed_origins=[],
        router_factory=_factory,
    )

    assert received == [record_management_audit_event]
    assert mounted_management_prefixes(app) == ("/api/v2/factory-probe",)
