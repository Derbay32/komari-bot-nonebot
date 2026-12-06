"""Jev 判定提示词强类型表 Schema。

本模块无副作用：只依赖 common 层 typed_config，不导入业务插件包、不访问
数据库，可被 Alembic 迁移环境与 ``typed_config`` 安全加载器直接加载。

TSK-219（ADR-0022）：十一个正文段落（共享角色背景加上回应资格、保留用途、
群总结请求各自的指令与分选项 criteria）由既有强类型管理接口读写，字段名即
自解释契约。版本化初始数据资产负责正文初始内容，本模块只声明空默认值，不
内嵌任何长文本默认内容。
"""

from __future__ import annotations

from typing import ClassVar

from sqlalchemy import Text

from komari_bot.config.typed_config import Field, TypedPromptModel

RESOURCE_ID = "komari_decision"
DISPLAY_NAME = "Komari Decision Prompt"


class KomariDecisionPromptSchema(TypedPromptModel, table=True):
    """Jev 判定提示词强类型表（单行，由 PromptStorage 管理）。

    正文列统一为 TEXT；非空与合法 UTF-8 校验继续由
    ``validate_prompt_values`` 在写入前承担，不下沉到模型。
    """

    prompt_resource_id: ClassVar[str] = RESOURCE_ID
    __tablename__ = "komari_prompt_komari_decision"

    role_description: str = Field(
        default="",
        sa_type=Text,
        description="共享角色背景：小鞠身份与跨问题通用的群聊判定上下文",
    )
    reply_eligibility_instruction: str = Field(
        default="",
        sa_type=Text,
        description="回应资格指令：判定当前目标消息是否需要小鞠回应的任务说明",
    )
    reply_eligibility_criteria_required: str = Field(
        default="",
        sa_type=Text,
        description="回应资格标准（required）：必须回应的判定边界",
    )
    reply_eligibility_criteria_optional: str = Field(
        default="",
        sa_type=Text,
        description="回应资格标准（optional）：可选自然参与的判定边界与兴趣范围",
    )
    reply_eligibility_criteria_silent: str = Field(
        default="",
        sa_type=Text,
        description="回应资格标准（silent）：应保持沉默的判定边界",
    )
    retention_purpose_instruction: str = Field(
        default="",
        sa_type=Text,
        description="保留用途指令：判定当前目标是否具备记忆整理候选资格的任务说明",
    )
    retention_purpose_criteria_candidate: str = Field(
        default="",
        sa_type=Text,
        description="保留用途标准（candidate）：值得进入后续记忆整理的判定边界",
    )
    retention_purpose_criteria_noise: str = Field(
        default="",
        sa_type=Text,
        description="保留用途标准（noise）：不具备记忆候选价值的判定边界",
    )
    summary_request_instruction: str = Field(
        default="",
        sa_type=Text,
        description="群总结请求指令：判定当前目标是否请求总结本群聊天的任务说明",
    )
    summary_request_criteria_true: str = Field(
        default="",
        sa_type=Text,
        description="群总结请求标准（true）：属于本群聊天总结请求的判定边界",
    )
    summary_request_criteria_false: str = Field(
        default="",
        sa_type=Text,
        description="群总结请求标准（false）：不属于本群聊天总结请求的判定边界",
    )
