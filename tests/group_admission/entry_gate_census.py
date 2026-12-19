"""TSK-224 event gate frozen census (test truth source, not test module).

EventCensusRow: event_class, category, family, attribution_source, acceptance_anchor.

``ONEBOT_EVENT_CENSUS`` 是严格的确定性枚举：新增 V11 事件子类必须一并更新
本 census，否则对应测试失败。

``ONEBOT_EVENT_CENSUS``: 22 个 OneBot V11 事件子类。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class EventCensusRow:
    event_class: str
    category: str
    family: str
    attribution_source: str
    acceptance_anchor: str


_CENSUS_ANCHOR = (
    "tests/group_admission/test_event_gate_framework.py::test_a_admitted_group_events"
)

_E = EventCensusRow

ONEBOT_EVENT_CENSUS: tuple[EventCensusRow, ...] = (
    # group_business (12)
    _E(
        "GroupMessageEvent",
        "group_business",
        "message",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupUploadNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupAdminNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupDecreaseNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupIncreaseNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupBanNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "GroupRecallNoticeEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E("NotifyEvent", "group_business", "notice", "group_id_field", _CENSUS_ANCHOR),
    _E(
        "PokeNotifyEvent",
        "group_business",
        "notice",
        "optional_positive_group_id",
        _CENSUS_ANCHOR,
    ),
    _E(
        "LuckyKingNotifyEvent",
        "group_business",
        "notice",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    _E(
        "HonorNotifyEvent", "group_business", "notice", "group_id_field", _CENSUS_ANCHOR
    ),
    _E(
        "GroupRequestEvent",
        "group_business",
        "request",
        "group_id_field",
        _CENSUS_ANCHOR,
    ),
    # private_input (1)
    _E("PrivateMessageEvent", "private_input", "message", "none", _CENSUS_ANCHOR),
    # system_meta (3)
    _E("MetaEvent", "system_meta", "meta_event", "none", _CENSUS_ANCHOR),
    _E("LifecycleMetaEvent", "system_meta", "meta_event", "none", _CENSUS_ANCHOR),
    _E("HeartbeatMetaEvent", "system_meta", "meta_event", "none", _CENSUS_ANCHOR),
    # unsupported_business_fail_closed (6)
    _E(
        "FriendAddNoticeEvent",
        "unsupported_business_fail_closed",
        "notice",
        "none",
        _CENSUS_ANCHOR,
    ),
    _E(
        "FriendRecallNoticeEvent",
        "unsupported_business_fail_closed",
        "notice",
        "none",
        _CENSUS_ANCHOR,
    ),
    _E(
        "FriendRequestEvent",
        "unsupported_business_fail_closed",
        "request",
        "none",
        _CENSUS_ANCHOR,
    ),
    _E(
        "MessageEvent",
        "unsupported_business_fail_closed",
        "message",
        "none",
        _CENSUS_ANCHOR,
    ),
    _E(
        "NoticeEvent",
        "unsupported_business_fail_closed",
        "notice",
        "none",
        _CENSUS_ANCHOR,
    ),
    _E(
        "RequestEvent",
        "unsupported_business_fail_closed",
        "request",
        "none",
        _CENSUS_ANCHOR,
    ),
)
