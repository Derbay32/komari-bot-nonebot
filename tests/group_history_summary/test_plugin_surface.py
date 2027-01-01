"""TSK-257 群聊总结插件顶层导出面与配置缺省读取。

顶层入口必须能在不显式传配置时自行读取本插件动态配置，并正式导出执行器、结果
载体与全部结构化业务异常（ADR-0006 顶层暴露面）。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

import pytest

import komari_bot.plugins.group_history_summary as summary_module
from komari_bot.plugins.group_history_summary import (
    CapabilityNotSupportedError,
    GroupSummaryExecutor,
    HistoryIncompleteError,
    SummaryBusyError,
    SummaryExecutionResult,
    SummaryGenerationError,
    SummaryServiceUnavailableError,
    SummaryTaskConfigError,
    execute_group_summary,
)
from tests.group_history_summary.summary_executor_support import build_summary_config

EXPECTED_EXPORTS = {
    "CapabilityNotSupportedError",
    "GroupSummaryExecutor",
    "HistoryIncompleteError",
    "SummaryBusyError",
    "SummaryExecutionResult",
    "SummaryGenerationError",
    "SummaryServiceUnavailableError",
    "SummaryTaskConfigError",
    "execute_group_summary",
}


def _executor_factory(executor: Any) -> Any:
    def _build(**_kwargs: Any) -> Any:
        return executor

    return _build


class _RecordingExecutor:
    """记录顶层入口实际装配参数的执行器替身。"""

    def __init__(self, *, name_resolver: Any = None) -> None:
        self.name_resolver = name_resolver
        self.calls: list[dict[str, Any]] = []

    async def execute(self, **kwargs: Any) -> Any:
        self.calls.append(dict(kwargs))
        return "executed"


def test_plugin_top_level_surface_exports_every_contract() -> None:
    assert set(summary_module.__all__) == EXPECTED_EXPORTS
    assert GroupSummaryExecutor is summary_module.GroupSummaryExecutor
    for error in (
        CapabilityNotSupportedError,
        HistoryIncompleteError,
        SummaryBusyError,
        SummaryGenerationError,
        SummaryServiceUnavailableError,
        SummaryTaskConfigError,
    ):
        assert issubclass(error, Exception)
    assert SummaryExecutionResult(  # 结果载体显式表达准入拒绝终态
        summary_text="",
        filtered_message_count=0,
        selection=None,
        image_base64="",
        image_pages_base64=(),
        image_truncated=False,
        filter_label="无",
        time_range="无",
        history_fetch=None,
    ).admission_denied is False


@pytest.mark.asyncio
async def test_entry_reads_plugin_config_when_omitted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = build_summary_config()
    monkeypatch.setattr(
        summary_module,
        "config_manager",
        SimpleNamespace(get=lambda: config),
    )
    executor = _RecordingExecutor()
    recorder = _executor_factory(executor)
    monkeypatch.setattr(summary_module, "GroupSummaryExecutor", recorder)

    result = await execute_group_summary(
        bot=cast("Any", object()),
        group_id="123",
        bot_self_id="999",
        user_request="总结",
    )

    assert result == "executed"
    assert executor.calls[0]["config"] is config
    assert executor.calls[0]["group_id"] == "123"
    assert executor.calls[0]["requested_count"] is None


@pytest.mark.asyncio
async def test_entry_skips_config_read_when_group_is_restricted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受限群在读取动态配置之前即返回显式准入拒绝终态。

    ADR-0012：受限群不得因配置读取失败而泄漏错误报告（``SummaryTaskConfigError``），
    也不进入执行器、不取群锁、不发模型请求。
    """
    from tests.group_admission.chat_admission_support import (
        ScriptedAdjudicate,
        install_scripted_adjudicate,
    )

    scripted = ScriptedAdjudicate("restricted")
    install_scripted_adjudicate(monkeypatch, scripted)
    config_reads: list[bool] = []

    def _fail_get() -> object:
        config_reads.append(True)
        raise RuntimeError("配置存储不可用")

    monkeypatch.setattr(summary_module, "config_manager", SimpleNamespace(get=_fail_get))
    executor = _RecordingExecutor()
    monkeypatch.setattr(summary_module, "GroupSummaryExecutor", _executor_factory(executor))

    result = await execute_group_summary(
        bot=cast("Any", object()),
        group_id="123",
        bot_self_id="999",
        user_request="总结",
    )

    assert result.admission_denied is True
    assert result.summary_text == ""
    assert result.image_pages_base64 == ()
    assert config_reads == [], "受限群不得读取动态配置"
    assert executor.calls == [], "受限群不得进入执行器"
    assert scripted.calls != []


@pytest.mark.asyncio
async def test_entry_converts_config_read_failure_into_task_config_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """获准群但配置读取失败：顶层入口只暴露 SummaryTaskConfigError。"""

    def _fail_get() -> object:
        raise RuntimeError("配置存储不可用")

    monkeypatch.setattr(summary_module, "config_manager", SimpleNamespace(get=_fail_get))
    executor = _RecordingExecutor()
    monkeypatch.setattr(summary_module, "GroupSummaryExecutor", _executor_factory(executor))

    with pytest.raises(SummaryTaskConfigError):
        await execute_group_summary(
            bot=cast("Any", object()),
            group_id="123",
            bot_self_id="999",
            user_request="总结",
        )

    assert executor.calls == []


@pytest.mark.asyncio
async def test_entry_keeps_explicit_config_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    configured = build_summary_config()
    overridden = build_summary_config(summary_default_count=42)

    def _fail() -> object:
        raise AssertionError("显式传配置时不得读取插件配置")

    monkeypatch.setattr(summary_module, "config_manager", SimpleNamespace(get=_fail))
    executor = _RecordingExecutor()
    recorder = _executor_factory(executor)
    monkeypatch.setattr(summary_module, "GroupSummaryExecutor", recorder)

    await execute_group_summary(
        bot=cast("Any", object()),
        group_id="123",
        bot_self_id="999",
        user_request="总结",
        config=overridden,
        requested_count=42,
        request_trace_id="explicit-config",
        history_capability_confirmed=True,
    )

    assert executor.calls[0]["config"] is overridden
    assert executor.calls[0]["config"] is not configured
    assert executor.calls[0]["requested_count"] == 42
    assert executor.calls[0]["request_trace_id"] == "explicit-config"
    assert executor.calls[0]["history_capability_confirmed"] is True
