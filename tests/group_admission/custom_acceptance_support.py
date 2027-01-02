"""TSK-226 komari_custom 群归属生命周期验收测试共享支撑（测试专用）。

提供测试专用辅助（不承载生产语义、不新增生产 seam）：

- ``AdmissionProbe`` / ``install_admission_probe``：把
  ``group_admission.runtime._runtime`` module singleton 替换为可编程裁决探
  针。ADR-0012 要求业务插件在每个效果 seam 前消费顶层同步 ``adjudicate``
  （内部经 ``group_admission.runtime._runtime`` 解析），因此替换该 module 属
  性能同时拦截「顶层导入 adjudicate」与「模块解析 adjudicate」两条调用路径。

komari_custom 的其余替身（内存提案仓储、假 Bot、知识写入、编辑会话 Redis）
统一由 ``tests/komari_custom/workflow_support.py`` 提供，避免同一语义在不同
测试目录各维护一份副本。真实 PostgreSQL/Redis 门控断言按 AGENTS.md 的
``tests/db`` 同库门控模式写在 ``*_gated`` 用例中，缺库时 ``skipif`` 合法。
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from komari_bot.plugins.group_admission import (
    AdmissionIntent,
    AdmissionQualification,
    AdmissionResult,
    AdmissionRuntimeState,
    AdmissionRuntimeStatus,
)

if TYPE_CHECKING:
    from collections.abc import Collection

    import pytest


class AdmissionProbe:
    """可编程准入运行时 probe。``adjudicate`` 同步无 I/O，只按状态返回结果。"""

    def __init__(
        self,
        *,
        admitted: bool = True,
        revision: int | None = 1,
    ) -> None:
        self._admitted = admitted
        self._revision = revision
        self.business_calls: list[tuple[int, ...]] = []
        self.fact_calls: list[tuple[int, ...]] = []
        self.cleanup_calls: list[tuple[int, ...]] = []
        self.adjudicate_count = 0

    def set_admitted(self, *, admitted: bool, revision: int | None = 1) -> None:
        self._admitted = admitted
        self._revision = revision

    def adjudicate(
        self,
        associated_group_ids: Collection[int],
        *,
        intent: AdmissionIntent = AdmissionIntent.BUSINESS,
    ) -> AdmissionResult:
        self.adjudicate_count += 1
        ids = tuple(associated_group_ids)
        if intent is AdmissionIntent.BUSINESS:
            self.business_calls.append(ids)
            if self._admitted:
                return AdmissionResult(
                    qualification=AdmissionQualification.BUSINESS,
                    effective_revision=self._revision,
                    reason_code="policy_admitted",
                )
            return AdmissionResult(
                qualification=AdmissionQualification.REJECTED,
                effective_revision=self._revision,
                reason_code="policy_restricted",
            )
        if intent is AdmissionIntent.FACT_FINALIZATION:
            self.fact_calls.append(ids)
            return AdmissionResult(
                qualification=AdmissionQualification.FACT_FINALIZATION,
                effective_revision=self._revision,
                reason_code="fact_finalization_granted",
            )
        self.cleanup_calls.append(ids)
        return AdmissionResult(
            qualification=AdmissionQualification.TECHNICAL_CLEANUP,
            effective_revision=self._revision,
            reason_code="technical_cleanup_granted",
        )

    def get_state(self) -> AdmissionRuntimeState:
        return AdmissionRuntimeState(
            status=AdmissionRuntimeStatus.READY,
            problem_code=None,
            configured_revision=self._revision,
            effective_revision=self._revision,
            using_last_known_good=False,
        )


def install_admission_probe(
    monkeypatch: pytest.MonkeyPatch,
    probe: AdmissionProbe,
) -> None:
    """把 probe 安装为 ``group_admission.runtime._runtime`` module singleton。"""
    runtime_module = importlib.import_module(
        "komari_bot.plugins.group_admission.runtime"
    )
    monkeypatch.setattr(runtime_module, "_runtime", probe)
