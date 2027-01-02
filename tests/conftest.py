"""测试公共初始化。"""

from __future__ import annotations

import importlib
import os
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from collections.abc import Iterator

import nonebot.plugin
import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent

if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from komari_bot.core.nonebot_compat import (
    install_nonebot_forwardref_compatibility,
)

install_nonebot_forwardref_compatibility()

from nonebug import NONEBOT_INIT_KWARGS


class _PytestConfigWithStash(Protocol):
    stash: dict[object, object]


def pytest_configure(config: object) -> None:
    """在 NoneBug 初始化前写入 NoneBot 启动参数。"""
    pytest_config = cast("_PytestConfigWithStash", config)
    init_kwargs: dict[str, object] = {
        "driver": "~fastapi",
        "command_start": ["。", "."],
        "command_sep": [" "],
        "superusers": {"42", "669293859"},
        "fastapi_docs_url": "/api/docs",
        "fastapi_openapi_url": "/api/openapi.json",
        "fastapi_redoc_url": None,
        "fastapi_include_adapter_schema": False,
    }
    test_database_url = os.environ.get("SQLALCHEMY_DATABASE_URL")
    if test_database_url:
        init_kwargs["sqlalchemy_database_url"] = test_database_url
    pytest_config.stash[NONEBOT_INIT_KWARGS] = init_kwargs


class _DummyScheduler:
    def add_job(self, *_args: object, **_kwargs: object) -> None:
        return None

    def remove_job(self, *_args: object, **_kwargs: object) -> None:
        return None


apscheduler_module = cast("Any", types.ModuleType("nonebot_plugin_apscheduler"))
apscheduler_module.scheduler = _DummyScheduler()
sys.modules.setdefault("nonebot_plugin_apscheduler", apscheduler_module)


def _ensure_package_shim(plugin_name: str) -> None:
    """为插件包注入 shim，避免测试导入触发插件入口副作用。"""
    package_name = f"komari_bot.plugins.{plugin_name}"
    if package_name in sys.modules:
        return

    package_path = PROJECT_ROOT / "komari_bot" / "plugins" / plugin_name

    shim = types.ModuleType(package_name)
    shim.__path__ = [str(package_path)]  # type: ignore[attr-defined]
    sys.modules[package_name] = shim


_ensure_package_shim("komari_context")
_ensure_package_shim("komari_memory")
_ensure_package_shim("komari_knowledge")
_ensure_package_shim("komari_management")
_ensure_package_shim("character_binding")
_ensure_package_shim("komari_chat")
_ensure_package_shim("user_data")
_ensure_package_shim("user_ban")
_ensure_package_shim("komari_custom")
_ensure_package_shim("config_manager")


def _inject_package_exports(plugin_name: str, exports: dict[str, object]) -> None:
    """向已 shim 化的包模块注入导出以供测试使用。"""
    package_name = f"komari_bot.plugins.{plugin_name}"
    mod = sys.modules.get(package_name)
    if mod is not None:
        for name, val in exports.items():
            setattr(mod, name, val)


class _DummyConfigManager:
    def get(self) -> object:
        # ADR-0018：按业务能力命名的开关替身，默认全部启用。
        return SimpleNamespace(
            chat_enabled=True,
            summary_enabled=True,
            knowledge_enabled=True,
            help_enabled=True,
            knowledge_proposals_enabled=True,
            sentry_enabled=True,
            sr_enabled=True,
            roulette_enabled=True,
            search_enabled=True,
            fetch_enabled=True,
            llm_model="deepseek-chat",
            llm_temperature=1.0,
            llm_max_tokens=8192,
        )

    async def get_async(self) -> object:
        return self.get()


class _DummyConfigManagerPlugin:
    @staticmethod
    def get_config_manager(
        name: str,
        schema: object,
        *,
        env_config_schema: object | None = None,
    ) -> _DummyConfigManager:
        del name, schema, env_config_schema
        return _DummyConfigManager()



class _DummyUserDataPlugin:
    @staticmethod
    def get_config() -> object:
        return SimpleNamespace(
            max_favorability_delta_per_reply=5,
        )

    @staticmethod
    async def get_user_favorability(user_id: str) -> object:
        return SimpleNamespace(
            user_id=user_id,
            favorability=0,
            stage_index=1,
            stage_name="疏离戒备",
            stage_prompt="当前关系偏疏离和戒备，回复应克制、保持距离，不主动表现亲昵。",
            updated_at="2026-06-07T00:00:00+00:00",
        )

    @staticmethod
    async def adjust_user_favorability(user_id: str, delta: int) -> object:
        return SimpleNamespace(
            user_id=user_id,
            before=0,
            delta=delta,
            after=max(0, min(400, delta)),
            stage_index=1,
            stage_name="疏离戒备",
            updated_at="2026-06-07T00:00:00+00:00",
        )

    @staticmethod
    async def set_user_favorability(user_id: str, value: int) -> object:
        return SimpleNamespace(
            user_id=user_id,
            before=0,
            after=value,
            stage_index=1 if value < 100 else 2,
            stage_name="疏离戒备" if value < 100 else "普通熟人",
            updated_at="2026-06-07T00:00:00+00:00",
        )

    @staticmethod
    async def get_user_count() -> int:
        return 0


class _DummyUserBanPlugin:
    class BanServiceUnavailableError(RuntimeError):
        pass

    @staticmethod
    async def is_event_banned(
        _bot: object,
        _event: object,
        _scope: object,
    ) -> bool:
        return False


class _DummyMemoryPlugin:
    @staticmethod
    def get_hindsight_memory() -> object | None:
        return None


class _DummyContextPlugin:
    @staticmethod
    def get_context_store() -> object | None:
        return None

    @staticmethod
    def get_context_config() -> object:
        return SimpleNamespace(
            bot_nickname="小鞠知花",
            error_notify_enabled=True,
            global_interaction_enabled=True,
            global_interaction_trigger_size=20,
        )

    @staticmethod
    async def set_error_notify_enabled(*, enabled: bool) -> bool:
        return enabled


class _DummyKnowledgePlugin:
    @staticmethod
    async def search_knowledge(**_kwargs: object) -> list[object]:
        return []

    @staticmethod
    async def search_by_keyword(*_args: object, **_kwargs: object) -> list[object]:
        return []


class _DummyCharacterBindingPlugin:
    @staticmethod
    def get_character_name(
        *,
        group_id: str,
        user_id: str,
        fallback_nickname: str | None = None,
    ) -> str:
        del group_id
        return fallback_nickname or user_id

    @staticmethod
    def get_qq_character_name(
        *,
        app_id: str,
        group_openid: str,
        member_openid: str,
        fallback_nickname: str | None = None,
    ) -> str:
        del app_id, group_openid
        return fallback_nickname or member_openid

    @staticmethod
    def get_binding_manager() -> object:
        return _DummyBindingManager()


class _DummyBindingManager:
    def __init__(self) -> None:
        self._bindings: dict[tuple[str, str], str] = {}

    def get_character_name(
        self,
        *,
        group_id: str,
        user_id: str,
        fallback_nickname: str | None = None,
    ) -> str:
        if (group_id, user_id) in self._bindings:
            return self._bindings[(group_id, user_id)]
        if fallback_nickname:
            return fallback_nickname
        return user_id

    async def set_group_character_name(
        self,
        group_id: str,
        user_id: str,
        character_name: str,
    ) -> None:
        self._bindings[(group_id, user_id)] = character_name

    async def clear_group_character_name(self, group_id: str, user_id: str) -> bool:
        if (group_id, user_id) not in self._bindings:
            return False
        del self._bindings[(group_id, user_id)]
        return True

    def list_onebot_group_bindings(self, *, group_id: str) -> dict[str, str]:
        return {
            user_id: name
            for (stored_group_id, user_id), name in self._bindings.items()
            if stored_group_id == group_id
        }


class _DummyChatPlugin:
    @staticmethod
    async def generate_debug_reply(**kwargs: object) -> object:
        request_trace_id = kwargs.get("request_trace_id")
        return SimpleNamespace(
            reply="测试回复内容",
            reply_to_message_id=None,
            favorability_delta=5,
            favorability_reason="测试好感度变化",
            interaction_history=None,
            request_id=request_trace_id or "test-debug",
            image_failure_summary=None,
            admission_denied=False,
        )


class _DummyGroupHistorySummaryPlugin:
    class SummaryBusyError(Exception):
        pass

    class CapabilityNotSupportedError(Exception):
        pass


class _DummySearchPlugin:
    @staticmethod
    def is_search_available(**_kwargs: object) -> bool:
        return False

    @staticmethod
    def is_fetch_available(**_kwargs: object) -> bool:
        return True

    @staticmethod
    async def search_web(_query: str, **_kwargs: object) -> str:
        return "[测试搜索未启用]"

    @staticmethod
    async def fetch_page(_urls: list[str], **_kwargs: object) -> str:
        return "[测试抓取结果]"


class _DummyEmbeddingPlugin:
    @staticmethod
    async def embed(_text: str, instruction: str = "") -> list[float]:
        del instruction
        return [0.1, 0.2, 0.3]


class _DummyDecisionPlugin:
    pass


class _DummyAgentPlugin:
    """require("komari_agent") load declaration for handler imports."""

    @staticmethod
    def get_agent_host() -> object:
        msg = "tests must inject a DSH chat service or host"
        raise RuntimeError(msg)


class _DummyGroupAdmissionPlugin:
    """require("group_admission") 只作加载声明，返回值不承载业务符号。

    业务裁决/状态符号一律由真实顶层包暴露面提供（ADR-0006），本票不对
    该包注入 shim，保证测试能验证真实顶层 ``__all__``。
    """


class _DummyHelpPlugin:
    """require("komari_help") 只作加载声明；顶层符号来自真实包。"""


class _DummyRoulettePlugin:
    """require("komari_roulette") 只作加载声明；顶层符号来自真实包。"""


class _DummyApschedulerPlugin:
    """require("nonebot_plugin_apscheduler") 只作加载声明。

    TSK-248 起 group_admission 作为首个未 shim 的真实插件在包入口声明该硬
    依赖；实际 scheduler 对象由本文件顶部 ``sys.modules`` 的
    ``nonebot_plugin_apscheduler`` shim（``_DummyScheduler``）提供，
    ``lifecycle_context`` 会把它替换为可记录 fake。
    """


_REQUIRE_REGISTRY: dict[str, object] = {
    "config_manager": _DummyConfigManagerPlugin(),
    "group_admission": _DummyGroupAdmissionPlugin(),
    "nonebot_plugin_apscheduler": _DummyApschedulerPlugin(),
    "embedding_provider": _DummyEmbeddingPlugin(),
    "user_data": _DummyUserDataPlugin(),
    "user_ban": _DummyUserBanPlugin(),
    "komari_context": _DummyContextPlugin(),
    "komari_memory": _DummyMemoryPlugin(),
    "komari_knowledge": _DummyKnowledgePlugin(),
    "character_binding": _DummyCharacterBindingPlugin(),
    "komari_search": _DummySearchPlugin(),
    "komari_decision": _DummyDecisionPlugin(),
    "komari_agent": _DummyAgentPlugin(),
    "komari_chat": _DummyChatPlugin(),
    "komari_help": _DummyHelpPlugin(),
    "komari_roulette": _DummyRoulettePlugin(),
    "group_history_summary": _DummyGroupHistorySummaryPlugin(),
}


def _fake_require(name: str) -> object:
    """测试阶段替换 nonebot.require，避免真实插件加载。"""
    plugin = _REQUIRE_REGISTRY.get(name)
    if plugin is not None:
        return plugin
    msg = f"Unsupported plugin require in tests: {name}"
    raise RuntimeError(msg)


nonebot.plugin.require = _fake_require


# 为 komari_debug 测试注入包级导出到 shim；group_admission 按 ADR-0006 从
# config_manager 顶层 import 版本化快照类型，因此注入真实类型身份（来自 .manager
# 子模块），dummy get_config_manager 保留且不获得新业务行为。
from komari_bot.plugins.config_manager.manager import (
    ConfigManager as _RealConfigManager,
)
from komari_bot.plugins.config_manager.manager import (
    ConfigSnapshot as _RealConfigSnapshot,
)
from komari_bot.plugins.config_manager.manager import (
    StoredConfigCorruptedError as _RealStoredConfigCorruptedError,
)

_inject_package_exports(
    "config_manager",
    {"get_config_manager": _DummyConfigManagerPlugin.get_config_manager},
)
_inject_package_exports(
    "config_manager",
    {
        "ConfigManager": _RealConfigManager,
        "ConfigSnapshot": _RealConfigSnapshot,
        "StoredConfigCorruptedError": _RealStoredConfigCorruptedError,
    },
)
_inject_package_exports(
    "character_binding",
    {
        "get_binding_manager": _DummyCharacterBindingPlugin.get_binding_manager,
        "get_character_name": _DummyCharacterBindingPlugin.get_character_name,
        "get_qq_character_name": _DummyCharacterBindingPlugin.get_qq_character_name,
    },
)


def _load_character_binding_transaction_exports() -> dict[str, object]:
    """Load the caller-owned facade without executing package startup hooks."""

    package = "komari_bot.plugins.character_binding"
    qualified_name = f"{package}.transaction"
    try:
        module = importlib.import_module(qualified_name)
    except ModuleNotFoundError as error:
        if error.name == qualified_name:
            return {}
        raise
    return {
        name: getattr(module, name)
        for name in (
            "BindingTransaction",
            "BindingConflictError",
            "BindingPersistenceError",
        )
        if hasattr(module, name)
    }


_inject_package_exports(
    "character_binding", _load_character_binding_transaction_exports()
)
_inject_package_exports(
    "user_data",
    {
        "get_user_favorability": _DummyUserDataPlugin.get_user_favorability,
        "set_user_favorability": _DummyUserDataPlugin.set_user_favorability,
        "get_user_count": _DummyUserDataPlugin.get_user_count,
        "get_config": _DummyUserDataPlugin.get_config,
        "adjust_user_favorability": _DummyUserDataPlugin.adjust_user_favorability,
    },
)
# 业务插件改为普通 import 后，保持 require 桩语义注入 shim 导出
# KOMARIBOT-12：komari_memory 顶层暴露面符号（ADR-0006 边界）同步注入
# shim；符号取真实实现（shim 下子模块仍按真实路径加载），保证
# komari_chat 经顶层包导入后测试中的构造与调用语义不变
from komari_bot.context.redis_store import MessageSchema, RecentContextStore
from komari_bot.plugins.komari_context.config_schema import (
    KomariContextConfigSchema,
)
from komari_bot.plugins.komari_memory.config_schema import KomariMemoryConfigSchema
from komari_bot.plugins.komari_memory.services.hindsight_retain import (
    HindsightRetainRequest,
)
from komari_bot.plugins.komari_memory.services.hindsight_service import (
    HindsightMemoryService,
    HindsightRecallSession,
    HindsightUnavailableError,
)

_inject_package_exports(
    "komari_context",
    {
        "KomariContextConfigSchema": KomariContextConfigSchema,
        "MessageSchema": MessageSchema,
        "RecentContextStore": RecentContextStore,
        "get_context_config": _DummyContextPlugin.get_context_config,
        "get_context_store": _DummyContextPlugin.get_context_store,
        "set_error_notify_enabled": _DummyContextPlugin.set_error_notify_enabled,
    },
)
_inject_package_exports(
    "komari_memory",
    {
        "get_hindsight_memory": _DummyMemoryPlugin.get_hindsight_memory,
        "KomariMemoryConfigSchema": KomariMemoryConfigSchema,
        "HindsightMemoryService": HindsightMemoryService,
        "HindsightRecallSession": HindsightRecallSession,
        "HindsightRetainRequest": HindsightRetainRequest,
        "HindsightUnavailableError": HindsightUnavailableError,
    },
)
_inject_package_exports(
    "komari_knowledge",
    {
        "search_knowledge": _DummyKnowledgePlugin.search_knowledge,
        "search_by_keyword": _DummyKnowledgePlugin.search_by_keyword,
    },
)


# ---------------------------------------------------------------------------
# TSK-269：管理面装配清单经依赖插件**顶层包**取 ``register_*_api`` 与 getter。
# shim 包必须暴露与生产 ``__all__`` 同形的符号，否则真实装配在测试里无法运行。
# 符号取真实实现（shim 下子模块仍按真实路径加载），不新增任何测试专用接缝。
# ---------------------------------------------------------------------------
from komari_bot.plugins.character_binding.management_api import (
    register_character_binding_repair_api as _real_register_repair_api,
)
from komari_bot.plugins.character_binding.repair import (
    BindingRepairService as _RealBindingRepairService,
)
from komari_bot.plugins.character_binding.repair import (
    get_binding_repair_service as _real_get_binding_repair_service,
)
from komari_bot.plugins.character_binding.repair import (
    set_binding_repair_service as _real_set_binding_repair_service,
)
from komari_bot.plugins.komari_knowledge.api import (
    register_knowledge_api as _real_register_knowledge_api,
)
from komari_bot.plugins.komari_knowledge.engine import (
    get_engine as _real_get_knowledge_engine,
)
from komari_bot.plugins.user_ban.api import (
    register_user_ban_api as _real_register_user_ban_api,
)
from komari_bot.plugins.user_ban.service import (
    get_service as _real_get_user_ban_service,
)

_inject_package_exports(
    "komari_knowledge",
    {
        "register_knowledge_api": _real_register_knowledge_api,
        "get_engine": _real_get_knowledge_engine,
    },
)
_inject_package_exports(
    "user_ban",
    {
        "register_user_ban_api": _real_register_user_ban_api,
        "get_service": _real_get_user_ban_service,
    },
)
_inject_package_exports(
    "character_binding",
    {
        "BindingRepairService": _RealBindingRepairService,
        "register_character_binding_repair_api": _real_register_repair_api,
        "get_binding_repair_service": _real_get_binding_repair_service,
        "set_binding_repair_service": _real_set_binding_repair_service,
    },
)

_inject_package_exports(
    "komari_chat",
    {
        "generate_debug_reply": _DummyChatPlugin.generate_debug_reply,
    },
)


@pytest.fixture(autouse=True)
def _redirect_default_management_audit_recorder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """把共享默认管理审计记录器重定向到本次测试的临时目录。

    生产默认记录器写 ``<repo>/logs/komari_management``。管理路由的缺省审计注入
    （TSK-264 起包括群聊准入策略 PUT）会把真实 JSONL 落到工作树，使
    ``pytest`` 在仓库里留下未跟踪的审计文件。重定向只改落盘目录，真实写盘与
    事件内容不变，因此缺省审计行为仍被完整覆盖。
    """
    from komari_bot.management import management_audit

    monkeypatch.setattr(
        management_audit,
        "default_management_audit_recorder",
        management_audit.JsonlManagementAuditRecorder(
            tmp_path / "management_audit",
        ),
    )


@pytest.fixture(autouse=True)
def _isolate_event_gate_preprocessor(request: pytest.FixtureRequest) -> Iterator[None]:
    """隔离 ``group_admission`` 全局事件门禁前置处理器。

    默认（无 ``group_admission_acceptance`` 标记）移除
    ``_admission_event_gate`` 前置处理器，使现有 matcher 单元测试保持
    隔离运行。标记为 ``group_admission_acceptance`` 的测试保留真实
    全局门禁，由 ``event_gate_context`` 管理生命周期。

    TSK-224 引入的全局事件门禁在 ``event_gate`` 模块 import 时自动注册
    到 ``nonebot.message._event_preprocessors``。单跑特定测试文件时不受
    影响，但全量测试套件中该门禁会拦截 komari_debug / komari_help / sr /
    user_ban 等插件的 matcher 测试事件，导致 63 个假阳性失败。
    """
    # 延迟 import 避免模块加载副作用
    from nonebot.message import _event_preprocessors

    # 收集门禁条目：call.__module__ 匹配 event_gate 模块的 Dependent 对象
    gate_entries = {
        dep
        for dep in _event_preprocessors
        if getattr(dep, "call", None) is not None
        and getattr(dep.call, "__module__", None)
        == "komari_bot.plugins.group_admission.event_gate"
    }

    # 判断当前测试是否属于门禁验收套件
    has_marker = (
        request.node.get_closest_marker("group_admission_acceptance") is not None
    )

    if not has_marker and gate_entries:
        _event_preprocessors.difference_update(gate_entries)

    try:
        yield
    finally:
        if not has_marker and gate_entries:
            _event_preprocessors.update(gate_entries)
