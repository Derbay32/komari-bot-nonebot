"""user_data 插件异常类型单一家园。

两个同族服务不可用态异常统一定义于此，``database`` 子模块与插件顶层
入口均以 from-import 引用同一类对象；``error_code`` 统一为带
:class:`typing.ClassVar` 注解的类属性，供上游按结构化错误码分类。

ADR-0026 / TSK-229 起回复履约的下游好感度幂等账本退役，随之专用的幂等
冲突异常（``error_code == "idempotency_conflict"``）已无任何消费者，
一并删除。
"""

from __future__ import annotations

from typing import ClassVar


class UserDataStoppingError(RuntimeError):
    """user_data 正在或已经关闭，不允许重新建立连接池。"""

    error_code: ClassVar[str] = "service_unavailable"


class UserDataUnavailableError(RuntimeError):
    """UserDataDB 连接池未初始化时抛出的异常。

    ``error_code == "service_unavailable"``，供上游（如 komari_chat
    承诺执行器）按结构化错误码分类；沿用既有 RuntimeError 语义。
    """

    error_code: ClassVar[str] = "service_unavailable"
