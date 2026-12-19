"""TSK-224 slice4: event gate runtime registration boundary.

Runtime registry: event_gate_context loads exactly one preprocessor whose
.call.__module__ is the gate module, and reloading the package stays idempotent.
"""

from __future__ import annotations

import pytest

from tests.group_admission.entry_gate_support import event_gate_context

pytestmark = pytest.mark.group_admission_acceptance


async def test_event_gate_registers_exactly_one_preprocessor() -> None:
    import nonebot.message as _msg_mod

    import komari_bot.plugins.group_admission  # noqa: F401
    async with event_gate_context():
        pre = list(_msg_mod._event_preprocessors)
        assert len(pre) == 1, f"expected 1, got {len(pre)}"
        assert pre[0].call.__module__ == "komari_bot.plugins.group_admission.event_gate", (
            f"expected gate module, got {pre[0].call.__module__}"
        )


async def test_no_duplicate_event_gate_registration() -> None:
    import importlib as _il

    import nonebot.message as _msg_mod

    import komari_bot.plugins.group_admission as _pkg
    async with event_gate_context():
        pre = list(_msg_mod._event_preprocessors)
        assert len(pre) == 1, f"expected 1, got {len(pre)}"
        assert pre[0].call.__module__ == "komari_bot.plugins.group_admission.event_gate"

        # Reload within the same context — registration must remain idempotent
        _il.reload(_pkg)
        pre2 = list(_msg_mod._event_preprocessors)
        assert len(pre2) == 1, f"expected 1 after reload, got {len(pre2)}"
        assert pre2[0].call.__module__ == "komari_bot.plugins.group_admission.event_gate", (
            f"expected gate module after reload, got {pre2[0].call.__module__}"
        )
