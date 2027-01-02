"""komari_custom 提案 PostgreSQL 访问层（SQLModel + nonebot-plugin-orm AsyncSession）。

本模块是**策略无关**的持久化 Adapter（ADR-0004 / ADR-0012）：不读取群归属
策略、不做任何准入裁决、不持有就绪状态或初始化锁。是否开展业务由业务编排
层（``workflow.ProposalWorkflow``）在效果前同步裁决。

连接池与 engine 生命周期由 nonebot-plugin-orm 托管（本模块不再依赖
自研 asyncpg 池）；表结构由 Alembic 迁移统一管理，
启动期与懒路径均无任何 DDL。

SQLModel 字段在 Pyright 下被推断为 Python 值类型而非列表达式，因此列访问
统一走 ``模型.__table__.c``（与 user_ban / komari_decision 仓储同一约定）。
间隔运算使用 ``CAST(:param AS INTERVAL)``（``_interval`` 辅助）；UPDATE ...
RETURNING 无顺序保证，需要顺序契约的查询由调用方客户端稳定重排。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from sqlalchemy import (
    ColumnElement,
    Interval,
    String,
    and_,
    delete,
    func,
    null,
    or_,
    select,
    update,
)
from sqlalchemy import cast as sqlalchemy_cast
from sqlalchemy.dialects.postgresql import insert as postgres_insert

from komari_bot.db.sql_like_utils import escape_like_pattern

from .models import Proposal, ProposalStatus
from .orm_models import ProposalRow

if TYPE_CHECKING:
    from collections.abc import Callable

    from sqlalchemy.engine import CursorResult
    from sqlalchemy.ext.asyncio import AsyncSession

_P = ProposalRow.__table__


def _interval(seconds: float) -> Any:
    """把秒数构造成 ``CAST(%s AS INTERVAL)`` 表达式（PG 侧原生 interval）。"""
    return sqlalchemy_cast(timedelta(seconds=seconds), Interval)


def _active_status_condition() -> ColumnElement[bool]:
    """列表可见性谓词：已通过/采纳中，或仍在投票期内。"""
    return or_(
        _P.c.status.in_(["approved", "approving"]),
        and_(
            _P.c.status == "voting",
            or_(
                _P.c.expired_at.is_(None),
                _P.c.expired_at > func.now(),
            ),
        ),
    )


def _approval_candidate_condition(lease_seconds: int) -> ColumnElement[bool]:
    """待采纳活跃性谓词：新近达标 ``voting`` 或租约已过期的 ``approving``。

    ``claim_for_approval``（单个认领）与 ``list_approval_candidates``（周期
    恢复批次）必须使用**同一份**谓词：否则候选里的行不可认领、或可认领的行
    永不进入批次。``approval_started_at IS NULL`` 的陈旧认领属可接管状态：
    裸 ``<`` 比较遇 NULL 为 unknown，会永久堵住该行的接管。
    """
    return and_(
        _P.c.vote_count >= _P.c.required_votes,
        # TSK-232 联动：DEFERRED 与运维 hold 行不得被普通认领或批次取走
        _P.c.admission_state == "ACTIVE",
        _P.c.execution_hold_code.is_(None),
        or_(
            and_(
                _P.c.status == "voting",
                or_(
                    _P.c.expired_at.is_(None),
                    _P.c.expired_at > func.now(),
                ),
            ),
            and_(
                _P.c.status == "approving",
                or_(
                    _P.c.approval_started_at.is_(None),
                    _P.c.approval_started_at
                    < func.now() - _interval(lease_seconds),
                ),
            ),
        ),
    )


def _open_session() -> "AsyncSession":
    """打开绑定 nonebot-plugin-orm 共享引擎的会话。"""
    from nonebot_plugin_orm import get_session

    return get_session(expire_on_commit=False)


class ProposalRepository:
    """知识库提案 DAO（策略无关、无状态就绪门）。"""

    def __init__(
        self,
        session_factory: "Callable[[], AsyncSession] | None" = None,
    ) -> None:
        self._session_factory: Callable[[], AsyncSession] = (
            session_factory or _open_session
        )

    async def check_connection(self) -> None:
        """可选启动连通性探针：执行 ``SELECT 1`` 后立即归还会话。

        不改写任何就绪状态；连接或 schema 故障原样上抛给启动调用方。
        """
        session = self._session_factory()
        try:
            await session.execute(select(1))
        finally:
            await session.close()

    @staticmethod
    def _row_to_proposal(row: Any) -> Proposal:
        return Proposal(
            id=int(row.id),
            group_id=int(row.group_id),
            proposer_id=int(row.proposer_id),
            proposer_name=row.proposer_name,
            title=str(row.title),
            content=str(row.content),
            status=cast("ProposalStatus", row.status),
            publication_key=str(row.publication_key),
            publication_token=row.publication_token,
            publication_started_at=row.publication_started_at,
            publication_attempts=int(row.publication_attempts),
            publication_error_code=row.publication_error_code,
            vote_message_id=(
                int(row.vote_message_id)
                if row.vote_message_id is not None
                else None
            ),
            vote_count=int(row.vote_count),
            required_votes=int(row.required_votes),
            voted_users=[str(item) for item in row.voted_users],
            vote_epoch=int(row.vote_epoch),
            vote_baseline_voters=[
                str(item) for item in row.vote_baseline_voters
            ],
            dormant_seen=bool(row.dormant_seen),
            created_at=row.created_at,
            updated_at=row.updated_at,
            approved_at=row.approved_at,
            knowledge_id=(
                int(row.knowledge_id) if row.knowledge_id is not None else None
            ),
            expired_at=row.expired_at,
            approval_token=row.approval_token,
            approval_started_at=row.approval_started_at,
        )

    async def cleanup_expired(self) -> int:
        """删除过期投票和超过会话恢复窗口的遗留发布记录。"""
        statement = delete(_P).where(
            or_(
                and_(
                    _P.c.status == "voting",
                    _P.c.expired_at.is_not(None),
                    _P.c.expired_at < func.now(),
                ),
                and_(
                    _P.c.status.in_(["publishing", "failed"]),
                    _P.c.updated_at < func.now() - _interval(7 * 24 * 3600),
                ),
            )
        )
        session = self._session_factory()
        try:
            async with session.begin():
                result = cast(
                    "CursorResult[Any]",
                    await session.execute(statement),
                )
        finally:
            await session.close()
        return int(result.rowcount or 0)

    async def count_active_by_user(self, group_id: int, proposer_id: int) -> int:
        """统计用户在本群仍在投票期内的提案数量。"""
        statement = (
            select(func.count())
            .select_from(_P)
            .where(
                _P.c.group_id == group_id,
                _P.c.proposer_id == proposer_id,
                _P.c.status.in_(["publishing", "voting", "approving"]),
                or_(
                    _P.c.expired_at.is_(None),
                    _P.c.expired_at > func.now(),
                ),
            )
        )
        session = self._session_factory()
        try:
            value = (await session.execute(statement)).scalar_one()
        finally:
            await session.close()
        return int(value)

    async def claim_publication(
        self,
        *,
        publication_key: str,
        publication_token: str,
        group_id: int,
        proposer_id: int,
        proposer_name: str | None,
        title: str,
        content: str,
        required_votes: int,
        expire_hours: int,
    ) -> Proposal | None:
        """按幂等键创建或认领待发布提案，并拒绝活跃的并发发布。"""
        expired_at = datetime.now().astimezone() + timedelta(hours=expire_hours)
        statement = (
            postgres_insert(ProposalRow)
            .values(
                publication_key=publication_key,
                publication_token=publication_token,
                publication_started_at=func.now(),
                publication_attempts=1,
                group_id=group_id,
                proposer_id=proposer_id,
                proposer_name=proposer_name,
                title=title,
                content=content,
                status="publishing",
                required_votes=required_votes,
                expired_at=expired_at,
            )
            .on_conflict_do_update(
                index_elements=["publication_key"],
                set_={
                    "publication_token": publication_token,
                    "publication_started_at": func.now(),
                    "publication_attempts": _P.c.publication_attempts + 1,
                    "publication_error_code": null(),
                    "vote_message_id": null(),
                    "group_id": group_id,
                    "proposer_id": proposer_id,
                    "proposer_name": proposer_name,
                    "title": title,
                    "content": content,
                    "status": "publishing",
                    "required_votes": required_votes,
                    "expired_at": expired_at,
                    "updated_at": func.now(),
                },
                where=and_(
                    _P.c.status == "failed",
                    _P.c.publication_error_code.in_(
                        ["send_rejected", "send_failed"]
                    ),
                ),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def get_by_publication_key(self, publication_key: str) -> Proposal | None:
        """按发布幂等键读取提案。"""
        session = self._session_factory()
        try:
            row = (
                await session.execute(
                    select(ProposalRow).where(
                        _P.c.publication_key == publication_key
                    )
                )
            ).scalar_one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def complete_publication(
        self,
        proposal_id: int,
        message_id: int,
        publication_token: str,
    ) -> Proposal | None:
        """由当前发布认领者原子回填消息 ID 并进入投票态。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "publishing",
                _P.c.publication_token == publication_token,
                or_(
                    _P.c.vote_message_id.is_(None),
                    _P.c.vote_message_id == message_id,
                ),
            )
            .values(
                status="voting",
                vote_message_id=message_id,
                publication_token=None,
                publication_error_code=None,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def recover_publication(
        self,
        publication_key: str,
        message_id: int,
    ) -> Proposal | None:
        """用编辑会话已记录的消息 ID 恢复中断的发布提交。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.publication_key == publication_key,
                _P.c.status.in_(["publishing", "failed"]),
                # TSK-232 联动：DEFERRED 与运维 hold 行不得被普通恢复触碰
                _P.c.admission_state == "ACTIVE",
                _P.c.execution_hold_code.is_(None),
                or_(
                    _P.c.vote_message_id.is_(None),
                    _P.c.vote_message_id == message_id,
                ),
            )
            .values(
                status="voting",
                vote_message_id=message_id,
                publication_token=None,
                publication_error_code=None,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def mark_publication_failed(
        self,
        proposal_id: int,
        publication_token: str,
        error_code: str,
    ) -> Proposal | None:
        """由当前认领者把发送失败记录为可重试状态。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "publishing",
                _P.c.publication_token == publication_token,
            )
            .values(
                status="failed",
                publication_token=None,
                publication_error_code=error_code,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def find_by_vote_message_id(self, message_id: int) -> Proposal | None:
        """通过投票消息 ID 查找提案。"""
        session = self._session_factory()
        try:
            row = (
                await session.execute(
                    select(ProposalRow).where(
                        _P.c.vote_message_id == message_id
                    )
                )
            ).scalar_one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def get_by_id(
        self, proposal_id: int, group_id: int | None = None
    ) -> Proposal | None:
        """按 ID 获取提案。"""
        statement = select(ProposalRow).where(_P.c.id == proposal_id)
        if group_id is not None:
            statement = statement.where(_P.c.group_id == group_id)
        session = self._session_factory()
        try:
            row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def list_proposals(
        self,
        *,
        group_id: int,
        limit: int,
        offset: int,
    ) -> tuple[list[Proposal], int]:
        """分页列出本群有效提案。"""
        where = and_(_P.c.group_id == group_id, _active_status_condition())
        session = self._session_factory()
        try:
            rows = (
                await session.execute(
                    select(ProposalRow)
                    .where(where)
                    .order_by(_P.c.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).scalars().all()
            total = (
                await session.execute(
                    select(func.count()).select_from(_P).where(where)
                )
            ).scalar_one()
        finally:
            await session.close()
        return (
            [self._row_to_proposal(row) for row in rows],
            int(total),
        )

    async def find_in_group_by_index_or_keyword(
        self,
        *,
        group_id: int,
        selector: str,
        limit_for_index: int,
    ) -> Proposal | None:
        """按列表序号或标题关键词查找提案。"""
        if selector.isdigit():
            index = int(selector)
            if index < 1:
                return None
            proposals, total = await self.list_proposals(
                group_id=group_id,
                limit=limit_for_index,
                offset=0,
            )
            if index <= total and index <= len(proposals):
                return proposals[index - 1]
            return None

        keyword_pattern = f"%{escape_like_pattern(selector)}%"
        session = self._session_factory()
        try:
            row = (
                await session.execute(
                    select(ProposalRow)
                    .where(
                        _P.c.group_id == group_id,
                        _P.c.title.ilike(keyword_pattern, escape="\\"),
                        _active_status_condition(),
                    )
                    .order_by(_P.c.id.desc())
                    .limit(1)
                )
            ).scalar_one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def add_vote(self, proposal_id: int, user_id: str) -> Proposal | None:
        """为提案添加一个去重后的有效投票。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "voting",
                sqlalchemy_cast(_P.c.proposer_id, String) != user_id,
                ~_P.c.voted_users.any(user_id),
                or_(
                    _P.c.expired_at.is_(None),
                    _P.c.expired_at > func.now(),
                ),
            )
            .values(
                voted_users=func.array_append(_P.c.voted_users, user_id),
                vote_count=_P.c.vote_count + 1,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def replace_votes(
        self, proposal_id: int, voted_users: list[str]
    ) -> Proposal | None:
        """用主动拉取结果覆盖投票用户集合。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "voting",
                or_(
                    _P.c.expired_at.is_(None),
                    _P.c.expired_at > func.now(),
                ),
            )
            .values(
                voted_users=voted_users,
                vote_count=len(voted_users),
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def mark_dormant(self, proposal_id: int) -> None:
        """受限（休眠）期内记下休眠标记，供恢复获准后识别换届轮换。"""
        statement = (
            update(ProposalRow)
            .where(_P.c.id == proposal_id)
            .values(dormant_seen=True, updated_at=func.now())
        )
        session = self._session_factory()
        try:
            async with session.begin():
                await session.execute(statement)
        finally:
            await session.close()

    async def rotate_vote_epoch(
        self,
        proposal_id: int,
        baseline_voters: list[str],
    ) -> Proposal | None:
        """恢复轮换：把沉睡期平台累积票整批记录为旧轮 baseline，轮次 +1。

        轮次 +1 后新轮有效票 = 当前投票者 - baseline；并清除休眠标记。"""
        statement = (
            update(ProposalRow)
            .where(_P.c.id == proposal_id)
            .values(
                vote_epoch=_P.c.vote_epoch + 1,
                vote_baseline_voters=baseline_voters,
                dormant_seen=False,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def claim_for_approval(
        self,
        proposal_id: int,
        approval_token: str,
        *,
        lease_seconds: int,
    ) -> Proposal | None:
        """原子认领达到票数的提案，并允许接管已过期的认领。

        唯一权威租约门：active 未过期的 ``approving`` 不可重入，租约已过期
        （含 ``approval_started_at IS NULL`` 的陈旧认领）与新近达标 ``voting``
        在此原子接管，保证同一时刻至多一个执行者。
        """
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _approval_candidate_condition(lease_seconds),
            )
            .values(
                status="approving",
                approval_token=approval_token,
                approval_started_at=func.now(),
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def wake_deferred(
        self,
        proposal_id: int,
        *,
        policy_revision: int,
    ) -> Proposal | None:
        """admitted 裁决后的幂等唤醒：CAS DEFERRED→ACTIVE。

        仅当行仍处 DEFERRED 时翻转并记录触发 revision（同 revision 只
        翻转一次）；已 ACTIVE 的重复唤醒幂等返回现值，不重置 revision。
        翻转后普通认领路径即可正常取走该提案。
        """
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.admission_state == "DEFERRED",
            )
            .values(
                admission_state="ACTIVE",
                admission_deferred_revision=policy_revision,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        if row is not None:
            return self._row_to_proposal(row)
        # 幂等回退：行不存在或已翻转，返回现值（缺失则为 None）。
        return await self.get_by_id(proposal_id)

    async def list_approval_candidates(
        self,
        *,
        lease_seconds: int,
        limit: int,
    ) -> list[int]:
        """列出待采纳或认领租约已过期的提案，供周期恢复任务处理。

        与 :meth:`claim_for_approval` 保持同一活跃性谓词（含
        ``approval_started_at IS NULL`` 的陈旧认领）：DEFERRED 与运维 hold 行
        在候选阶段就被排除，不占用批次容量。
        """
        statement = (
            select(_P.c.id)
            .where(_approval_candidate_condition(lease_seconds))
            .order_by(_P.c.updated_at, _P.c.id)
            .limit(limit)
        )
        session = self._session_factory()
        try:
            rows = (await session.execute(statement)).scalars().all()
        finally:
            await session.close()
        return [int(value) for value in rows]

    async def release_approval(
        self, proposal_id: int, approval_token: str
    ) -> None:
        """采纳失败时释放当前认领，让后续通知可以重试。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "approving",
                _P.c.approval_token == approval_token,
            )
            .values(
                status="voting",
                approval_token=None,
                approval_started_at=None,
                updated_at=func.now(),
            )
        )
        session = self._session_factory()
        try:
            async with session.begin():
                await session.execute(statement)
        finally:
            await session.close()

    async def mark_hold(
        self,
        proposal_id: int,
        approval_token: str,
        hold_code: str,
    ) -> Proposal | None:
        """把认领中的提案收敛为运维 hold（closed hold）。

        知识写入 / 发布等出现不可自动恢复的冲突时，把提案移出可重试的投票 / 认
        领流程并终止，阻断后续认领与采纳通知，等待另行鉴权的数据修复。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "approving",
                _P.c.approval_token == approval_token,
            )
            .values(
                status="hold",
                approval_token=None,
                approval_started_at=None,
                publication_error_code=hold_code,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None

    async def mark_approved(
        self,
        proposal_id: int,
        knowledge_id: int,
        approval_token: str,
    ) -> Proposal | None:
        """标记提案已通过并回填知识 ID。"""
        statement = (
            update(ProposalRow)
            .where(
                _P.c.id == proposal_id,
                _P.c.status == "approving",
                _P.c.approval_token == approval_token,
            )
            .values(
                status="approved",
                knowledge_id=knowledge_id,
                approved_at=func.now(),
                approval_token=None,
                approval_started_at=None,
                updated_at=func.now(),
            )
            .returning(ProposalRow)
        )
        session = self._session_factory()
        try:
            async with session.begin():
                row = (await session.execute(statement)).scalars().one_or_none()
        finally:
            await session.close()
        return self._row_to_proposal(row) if row is not None else None
