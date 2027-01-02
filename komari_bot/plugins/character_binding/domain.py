"""角色名绑定的领域错误、值对象与纯校验器。

本模块不依赖数据库、NoneBot 或管理器，因此规范事务持久化侧与管理器可以
同时引用同一批类型而不形成循环导入；错误与值对象的身份在全仓唯一。
"""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass

MAX_CHARACTER_NAME_LENGTH = 64
_EMPTY_NAME_ERROR = "角色名不能为空"
_NAME_TOO_LONG_ERROR = f"角色名不能超过 {MAX_CHARACTER_NAME_LENGTH} 个 Unicode 字符"
_UNSAFE_NAME_ERROR = "角色名不能包含换行或控制字符"
_UNSAFE_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


class CharacterNameValidationError(ValueError):
    """角色名不满足输入约束。"""


class BindingConflictError(RuntimeError):
    """群、成员身份或同群角色名发生冲突。"""


class BindingPersistenceError(RuntimeError):
    """角色绑定无法安全持久化或读取。"""


@dataclass(frozen=True, slots=True)
class GroupBindingRecord:
    """快照中的一条群成员资料。"""

    app_id: str
    group_id: str
    group_openid: str
    member_qq: str
    member_openid: str
    character_name: str | None
    character_name_key: str | None


def validate_character_name(character_name: str) -> str:
    """整理并校验角色名，返回可展示的规范文本。"""
    if not isinstance(character_name, str):
        raise CharacterNameValidationError(_EMPTY_NAME_ERROR)
    if any(unicodedata.category(char) in _UNSAFE_CATEGORIES for char in character_name):
        raise CharacterNameValidationError(_UNSAFE_NAME_ERROR)

    normalized = " ".join(character_name.split())
    if not normalized:
        raise CharacterNameValidationError(_EMPTY_NAME_ERROR)
    if len(normalized) > MAX_CHARACTER_NAME_LENGTH:
        raise CharacterNameValidationError(_NAME_TOO_LONG_ERROR)
    return normalized


def character_name_key(character_name: str) -> str:
    """生成同群唯一性使用的 NFKC + casefold 比较键。"""
    return unicodedata.normalize("NFKC", character_name).casefold()


__all__ = [
    "MAX_CHARACTER_NAME_LENGTH",
    "BindingConflictError",
    "BindingPersistenceError",
    "CharacterNameValidationError",
    "GroupBindingRecord",
    "character_name_key",
    "validate_character_name",
]
