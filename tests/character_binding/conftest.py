"""TSK-271 真实 PostgreSQL 夹具。"""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import uuid4

import pytest

from komari_bot.plugins.character_binding.manager import CharacterBindingManager
from tests.character_binding.qq_workflow_support import _FlowRegistry

#: 本包内多个真实库用例的共享守卫（实现只有 ``tests.pg_support`` 一处）。
from tests.pg_support import require_postgres, reset_shared_orm_engine

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

@pytest.fixture
async def flows(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_FlowRegistry]:
    """真实单一 QQ 绑定工作流夹具：用例结束时有界收束全部窗口。

    生产 seam 缺失时由 ``_FlowRegistry.start`` 的契约加载器给出明确 RED。
    """
    registry = _FlowRegistry(monkeypatch)
    try:
        yield registry
    finally:
        await registry.close()


@pytest.fixture
def app_id() -> str:
    return f"tsk271-{uuid4().hex}"


@pytest.fixture
async def binding_manager(app_id: str) -> AsyncIterator[CharacterBindingManager]:
    del app_id
    require_postgres()
    await reset_shared_orm_engine()
    manager = CharacterBindingManager()
    await manager.initialize()
    try:
        yield manager
    finally:
        await manager.close()
        await reset_shared_orm_engine()


async def bind_member(
    manager: CharacterBindingManager,
    *,
    app_id: str,
    group_id: str,
    group_openid: str,
    member_qq: str,
    member_openid: str,
    character_name: str,
    bot_self_id: str = "onebot-a",
) -> object:
    """绑定公共 seam 的单一测试入口。"""
    return await manager.bind_group_member(
        app_id=app_id,
        group_id=group_id,
        group_openid=group_openid,
        member_qq=member_qq,
        member_openid=member_openid,
        character_name=character_name,
        bot_self_id=bot_self_id,
    )


def lookup_name(
    manager: CharacterBindingManager,
    *,
    app_id: str,
    group_openid: str,
    member_openid: str,
    fallback_nickname: str | None = None,
) -> str | None:
    return manager.get_qq_character_name(
        app_id=app_id,
        group_openid=group_openid,
        member_openid=member_openid,
        fallback_nickname=fallback_nickname,
    )


def list_group_bindings(
    manager: CharacterBindingManager,
    *,
    app_id: str,
    group_openid: str,
) -> object:
    """读取当前群的公开成员关系，用于原子失败后的孤立记录断言。"""
    return manager.list_group_bindings(app_id=app_id, group_openid=group_openid)
