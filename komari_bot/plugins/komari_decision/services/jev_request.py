"""TypeSafe System One 交互的单一深模块。

判定业务只通过 :func:`execute_jev_request` 完成一次 System One 交换：本模块
独占配置校验、SDK 日志关闭、请求总截止、ADR-0022 载荷组装与脱敏、答案校验
以及全部上游失败的封闭映射。调用方拿到的是一个 :data:`JevExchangeOutcome`，
不需要也不允许接触官方 SDK 的客户端、异常类型或响应对象。

有意不做的事情：不引入 provider 抽象或多协议适配、不读取 SDK 环境变量、
不做自动重试、不写业务日志、不决定业务终态。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from typesafe_sdk import (
    AsyncTypeSafeClient,
    Choice,
    ChoiceAnswer,
    Noul,
    NoulAnswer,
    NoulCriteria,
    RetryPolicy,
    SystemOneResponse,
    TypeSafeAPIConnectionError,
    TypeSafeAPIError,
    TypeSafeAPIResponseValidationError,
    TypeSafeAPITimeoutError,
    TypeSafeAuthenticationError,
    TypeSafePermissionDeniedError,
    TypeSafeRateLimitError,
)

from komari_bot.decision.jev import (
    DecisionReason,
    DecisionUsage,
    ReplyChoice,
    RetentionChoice,
)
from komari_bot.llm.diagnostic_sanitizer import (
    sanitize_log_value,
    sanitize_text_field,
)
from komari_bot.plugins.komari_decision.config_schema import (
    normalize_jev_api_key,
    normalize_jev_base_url,
    normalize_jev_model,
    normalize_jev_timeout_seconds,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    import httpx2

    from komari_bot.plugins.komari_decision.config_schema import (
        KomariDecisionConfigSchema,
    )

__all__ = [
    "JevExchangeEvidence",
    "JevExchangeFailure",
    "JevExchangeOutcome",
    "JevExchangeSuccess",
    "ParsedAnswers",
    "QuestionPlan",
    "execute_jev_request",
    "validate_jev_request_config",
]

_SDK_LOGGER_NAME: Final = "typesafe_sdk"
"""SDK 使用的 logger 名字（官方文档约定的运维配置入口）。"""

_SDK_LOG_LEVEL_OFF: Final = logging.CRITICAL + 1
"""SDK 文档约定的「off」阈值（``TYPESAFE_LOG_LEVEL=off``）。"""

_REPLY_QUESTION_ID: Final = "reply_eligibility"
_RETENTION_QUESTION_ID: Final = "retention_purpose"
_SUMMARY_QUESTION_ID: Final = "summary_request"

_REPLY_LABELS: Final = ("required", "optional", "silent")
_RETENTION_LABELS: Final = ("candidate", "noise")


class _DecisionProtocolError(RuntimeError):
    """响应不符合请求的问题身份/类型/标签/数值约束（只在模块内部使用）。"""


@dataclass(frozen=True, slots=True)
class _JevRequestOptions:
    """首个 ``await`` 之前冻结的请求参数快照。"""

    base_url: str
    api_key: str
    model: str
    http_timeout_seconds: float
    request_timeout_seconds: float

    @classmethod
    def from_config(cls, config: KomariDecisionConfigSchema) -> _JevRequestOptions:
        """从统一配置拷贝五个标量并逐项校验；失败只描述字段与规则。"""
        options = cls(
            base_url=normalize_jev_base_url(config.jev_base_url),
            api_key=normalize_jev_api_key(config.jev_api_key),
            model=normalize_jev_model(config.jev_model),
            http_timeout_seconds=normalize_jev_timeout_seconds(
                config.jev_http_timeout_seconds,
                field_name="jev_http_timeout_seconds",
            ),
            request_timeout_seconds=normalize_jev_timeout_seconds(
                config.jev_request_timeout_seconds,
                field_name="jev_request_timeout_seconds",
            ),
        )
        options.require_usable()
        return options

    def require_usable(self) -> None:
        """要求地址、凭据与模型都已显式配置；只报告缺失字段名，不回显取值。"""
        missing = [
            field_name
            for field_name, value in (
                ("jev_base_url", self.base_url),
                ("jev_api_key", self.api_key),
                ("jev_model", self.model),
            )
            if not value
        ]
        if missing:
            msg = f"Jev 请求缺少可用配置: {', '.join(missing)}"
            raise ValueError(msg)


def validate_jev_request_config(config: KomariDecisionConfigSchema) -> str | None:
    """校验五个请求字段；可用返回 ``None``，否则返回不回显取值的诊断。

    这是请求配置可用性的唯一真源：就绪检查与实际请求都调用它，避免出现两套
    规则。诊断只包含字段名与规则说明，绝不包含被拒值或凭据。
    """
    try:
        _JevRequestOptions.from_config(config)
    except ValueError as error:
        return str(error)
    return None


@dataclass(frozen=True, slots=True, kw_only=True)
class QuestionPlan:
    """一次请求需要的问题组合（TSK-180 §5 的入口事实矩阵）。"""

    reply: bool = False
    retention: bool = False
    summary: bool = False

    @property
    def empty(self) -> bool:
        """没有任何问题需要请求（确定性召唤直通）。"""
        return not (self.reply or self.retention or self.summary)

    @property
    def question_ids(self) -> frozenset[str]:
        """本组合一定要拿到答案的问题 id 集合。"""
        ids: set[str] = set()
        if self.reply:
            ids.add(_REPLY_QUESTION_ID)
        if self.retention:
            ids.add(_RETENTION_QUESTION_ID)
        if self.summary:
            ids.add(_SUMMARY_QUESTION_ID)
        return frozenset(ids)


@dataclass(frozen=True, slots=True, kw_only=True)
class ParsedAnswers:
    """校验通过的模型答案（未请求的问题保持 None）。"""

    reply: ReplyChoice | None = None
    retention: RetentionChoice | None = None
    summary: float | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class JevExchangeEvidence:
    """一次交换在请求边界实际产生的脱敏证据。"""

    state: dict[str, Any] | None = None
    questions: dict[str, Any] | None = None
    response: Any = None
    response_status: int | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class JevExchangeSuccess:
    """校验通过的一次交换。"""

    answers: ParsedAnswers
    actual_model: str
    usage: DecisionUsage
    evidence: JevExchangeEvidence


@dataclass(frozen=True, slots=True, kw_only=True)
class JevExchangeFailure:
    """封闭原因码承载的一次失败交换。

    ``counts_as_request`` 区分「已经在途的上游请求失败」与「请求边界之前就被
    拒绝的本地配置问题」；只有后者不产生请求阶段耗时与请求健康观测。
    """

    reason_code: DecisionReason
    counts_as_request: bool
    detail: str = ""
    evidence: JevExchangeEvidence = field(default_factory=JevExchangeEvidence)
    actual_model: str | None = None
    usage: DecisionUsage | None = None


type JevExchangeOutcome = JevExchangeSuccess | JevExchangeFailure


def _disable_sdk_logging() -> None:
    """把 SDK logger 设到文档约定的 off 阈值；已有更高等级保持不变。

    仅压到 INFO 不够：

    - 正文确实只在 debug 级别输出（``TYPESAFE_LOG_LEVEL=debug`` 或根 logger
      的 debug 设置都会打开它），而凭据只按 header 名脱敏，正文并不脱敏；
    - 但 SDK 0.7.5 的响应解码在 ``_core/response_types.py`` 用一个 **WARNING**
      记录被丢弃的未知 answer 名字与类型，名字与类型都直接来自上游响应体；
    - INFO 级的状态行也带请求 URL。

    所以判定请求一律把 ``typesafe_sdk`` 抬到 off：这部分诊断只能经由受权、
    脱敏后的判定正文日志提供，普通运行日志不再产出任何 SDK 内容。运维已经
    明确调到更高等级（不可能高于 off）时不动；绝不改根 logger、SDK 源码或
    SDK 协议。
    """
    sdk_logger = logging.getLogger(_SDK_LOGGER_NAME)
    if sdk_logger.getEffectiveLevel() < _SDK_LOG_LEVEL_OFF:
        sdk_logger.setLevel(_SDK_LOG_LEVEL_OFF)


def _deadline_message(options: _JevRequestOptions) -> str:
    return f"Jev 请求超过总截止 {options.request_timeout_seconds}s，结果不可用"


def _effective_secrets(api_key: str, known_secrets: Sequence[str]) -> tuple[str, ...]:
    """配置凭据与调用方凭据的去重并集（空值不参与字面量替换）。"""
    return tuple(
        dict.fromkeys(secret for secret in (api_key, *known_secrets) if secret)
    )


def _sanitize_text_fields(
    prompt_data: Mapping[str, str], *, known_secrets: tuple[str, ...]
) -> dict[str, str]:
    """十一个可编辑 Prompt 段落按文本字段脱敏；不改写调用方字典。"""
    return {
        name: sanitize_text_field(value, key=name, known_secrets=known_secrets)
        for name, value in prompt_data.items()
    }


def _build_state_payload(
    conversation_state: Mapping[str, Any],
    *,
    prompt_data: Mapping[str, str],
) -> dict[str, Any]:
    """把冻结的群聊 state 与共享角色背景拼装为发往 TypeSafe 的顶层 state。

    ``role_description`` 放在 ``state`` 顶层并与 ``security`` 并列，隔离于
    ``untrusted_group_conversation`` 之外，每次请求只发送一次。
    """
    return {
        "security": conversation_state["security"],
        "role_description": prompt_data["role_description"],
        "untrusted_group_conversation": conversation_state[
            "untrusted_group_conversation"
        ],
    }


def _build_questions(
    plan: QuestionPlan,
    *,
    prompt_data: Mapping[str, str],
) -> dict[str, Choice | Noul]:
    """按冻结的问题组合构造一次请求的问题集。

    类别名、标签与阈值语义是固定契约；``prompt_data`` 提供各个问题的纯字符串
    ``instructions`` 与分选项 ``criteria``，固定安全指令与不可信数据声明独立
    位于 ``state``，无法被 Prompt 覆盖。
    """
    questions: dict[str, Choice | Noul] = {}
    if plan.reply:
        questions[_REPLY_QUESTION_ID] = Choice(
            instructions=prompt_data["reply_eligibility_instruction"],
            criteria={
                "required": prompt_data["reply_eligibility_criteria_required"],
                "optional": prompt_data["reply_eligibility_criteria_optional"],
                "silent": prompt_data["reply_eligibility_criteria_silent"],
            },
        )
    if plan.retention:
        questions[_RETENTION_QUESTION_ID] = Choice(
            instructions=prompt_data["retention_purpose_instruction"],
            criteria={
                "candidate": prompt_data["retention_purpose_criteria_candidate"],
                "noise": prompt_data["retention_purpose_criteria_noise"],
            },
        )
    if plan.summary:
        questions[_SUMMARY_QUESTION_ID] = Noul(
            instructions=prompt_data["summary_request_instruction"],
            criteria=NoulCriteria(
                true=prompt_data["summary_request_criteria_true"],
                false=prompt_data["summary_request_criteria_false"],
            ),
        )
    return questions


def _project_questions(
    questions: Mapping[str, Choice | Noul], *, known_secrets: tuple[str, ...]
) -> dict[str, Any]:
    """实际提交的问题集：用 SDK 公开序列化得到与请求体一致的 JSON 形状。"""
    payload: dict[str, Any] = {}
    for name, question in questions.items():
        projected = sanitize_log_value(
            question.model_dump(mode="json"), key=name, known_secrets=known_secrets
        )
        if not isinstance(projected, dict):
            msg = "判定问题的脱敏投影不是 JSON 对象"
            raise _DecisionProtocolError(msg)
        payload[name] = projected
    return payload


@dataclass(frozen=True, slots=True, kw_only=True)
class _PreparedPayload:
    """请求边界冻结的脱敏载荷与同一份待发送问题。"""

    state: dict[str, Any]
    questions: dict[str, Any]
    sdk_questions: dict[str, Choice | Noul]


def _prepare_payload(
    *,
    conversation_state: Mapping[str, Any],
    prompt_data: Mapping[str, str],
    plan: QuestionPlan,
    secrets: tuple[str, ...],
) -> _PreparedPayload:
    """组装 ADR-0022 的 state 与 questions，并把同一份脱敏投影交给诊断日志。"""
    sanitized_prompt = _sanitize_text_fields(prompt_data, known_secrets=secrets)
    projected_state = sanitize_log_value(
        _build_state_payload(conversation_state, prompt_data=sanitized_prompt),
        known_secrets=secrets,
    )
    if not isinstance(projected_state, dict):
        msg = "判定 state 的脱敏投影不是 JSON 对象"
        raise _DecisionProtocolError(msg)
    sdk_questions = _build_questions(plan, prompt_data=sanitized_prompt)
    return _PreparedPayload(
        state=projected_state,
        questions=_project_questions(sdk_questions, known_secrets=secrets),
        sdk_questions=sdk_questions,
    )


def _finite_unit_interval(value: object, *, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        msg = f"{label} 不是数值"
        raise _DecisionProtocolError(msg)
    number = float(value)
    if not (0.0 <= number <= 1.0):
        msg = f"{label} 超出 [0,1]"
        raise _DecisionProtocolError(msg)
    return number


def _choice_answer(
    answers: Mapping[str, object],
    *,
    question_id: str,
    labels: Sequence[str],
) -> tuple[tuple[tuple[str, float], ...], str, float]:
    answer = answers.get(question_id)
    if not isinstance(answer, ChoiceAnswer):
        msg = f"{question_id} 缺失或类型不符"
        raise _DecisionProtocolError(msg)
    if set(answer.probabilities) != set(labels):
        msg = f"{question_id} 选项集合不符"
        raise _DecisionProtocolError(msg)
    if answer.choice not in labels:
        msg = f"{question_id} 返回值不在固定类别内"
        raise _DecisionProtocolError(msg)
    ordered = tuple(
        (
            label,
            _finite_unit_interval(
                answer.probabilities[label], label=f"{question_id}.{label}"
            ),
        )
        for label in labels
    )
    confidence = _finite_unit_interval(
        answer.confidence, label=f"{question_id}.confidence"
    )
    return ordered, answer.choice, confidence


def _parse_reply(answers: Mapping[str, object]) -> ReplyChoice:
    probabilities, value, confidence = _choice_answer(
        answers, question_id=_REPLY_QUESTION_ID, labels=_REPLY_LABELS
    )
    return ReplyChoice(
        value=value,  # pyright: ignore[reportArgumentType]
        confidence=confidence,
        probabilities=probabilities,  # pyright: ignore[reportArgumentType]
    )


def _parse_retention(answers: Mapping[str, object]) -> RetentionChoice:
    probabilities, value, confidence = _choice_answer(
        answers, question_id=_RETENTION_QUESTION_ID, labels=_RETENTION_LABELS
    )
    return RetentionChoice(
        value=value,  # pyright: ignore[reportArgumentType]
        confidence=confidence,
        probabilities=probabilities,  # pyright: ignore[reportArgumentType]
    )


def _parse_summary(answers: Mapping[str, object]) -> float:
    answer = answers.get(_SUMMARY_QUESTION_ID)
    if not isinstance(answer, NoulAnswer):
        msg = "summary_request 缺失或类型不符"
        raise _DecisionProtocolError(msg)
    return _finite_unit_interval(answer.noul, label="summary_request.noul")


def _parse_answers(
    response: SystemOneResponse,
    plan: QuestionPlan,
) -> ParsedAnswers:
    """校验模型答案的问题身份、类型、标签与概率/置信度取值。

    未请求的问题、缺失的答案与任何额外的答案 id 都按协议失败处理，不做
    部分答案抢救，也不做置信度门槛或概率和启发式。
    """
    answers: Mapping[str, object] = dict(response.answers)
    if set(answers) != set(plan.question_ids):
        msg = "响应问题集合与请求不一致"
        raise _DecisionProtocolError(msg)
    return ParsedAnswers(
        reply=_parse_reply(answers) if plan.reply else None,
        retention=_parse_retention(answers) if plan.retention else None,
        summary=_parse_summary(answers) if plan.summary else None,
    )


def _http_failure_evidence(
    evidence: JevExchangeEvidence,
    error: TypeSafeAPIError,
    *,
    secrets: tuple[str, ...],
) -> JevExchangeEvidence:
    """失败响应证据只取 SDK 公开的 body/status，并按同一份凭据脱敏。"""
    return JevExchangeEvidence(
        state=evidence.state,
        questions=evidence.questions,
        response=sanitize_log_value(error.body, key="response", known_secrets=secrets),
        response_status=int(error.status),
    )


def _raw_response_facts(response: SystemOneResponse) -> tuple[Any, int | None]:
    """从成功响应取真实 HTTP 正文与状态码（不序列化异常/头/地址）。"""
    try:
        raw = response.raw_http_response
    except Exception:  # 无原始响应时明确保持未知，不把 SDK 内部错误泄漏给调用方
        return None, None
    status = int(raw.status_code)
    try:
        body = raw.json()
    except ValueError:
        body = raw.text
    return body, status


def _map_request_error(
    error: BaseException,
    evidence: JevExchangeEvidence,
    *,
    secrets: tuple[str, ...],
) -> JevExchangeFailure:
    """把一次已开始交换的上游失败映射为封闭原因码（顺序即分类优先级）。"""
    # SDK 响应模型校验失败：保留原始响应体，但不从中摘取模型/用量事实。
    if isinstance(error, TypeSafeAPIResponseValidationError):
        return JevExchangeFailure(
            reason_code="protocol_error",
            counts_as_request=True,
            evidence=_http_failure_evidence(evidence, error, secrets=secrets),
        )
    # 必须早于连接错误：SDK 的超时同时是连接错误与 TimeoutError。
    if isinstance(error, TypeSafeAPITimeoutError | TimeoutError):
        return JevExchangeFailure(
            reason_code="request_timeout",
            counts_as_request=True,
            evidence=evidence,
        )
    if isinstance(error, TypeSafeAuthenticationError | TypeSafePermissionDeniedError):
        return JevExchangeFailure(
            reason_code="authentication_error",
            counts_as_request=True,
            evidence=_http_failure_evidence(evidence, error, secrets=secrets),
        )
    if isinstance(error, TypeSafeRateLimitError):
        return JevExchangeFailure(
            reason_code="rate_limited",
            counts_as_request=True,
            evidence=_http_failure_evidence(evidence, error, secrets=secrets),
        )
    if isinstance(error, TypeSafeAPIConnectionError | ConnectionError):
        return JevExchangeFailure(
            reason_code="network_error",
            counts_as_request=True,
            evidence=evidence,
        )
    # 其余 HTTP 状态错误（5xx 等）：只保留 SDK 公开的错误响应体。
    assert isinstance(error, TypeSafeAPIError)
    return JevExchangeFailure(
        reason_code="provider_error",
        counts_as_request=True,
        evidence=_http_failure_evidence(evidence, error, secrets=secrets),
    )


async def _request_answers(
    *,
    client: AsyncTypeSafeClient,
    prepared: _PreparedPayload,
    plan: QuestionPlan,
    secrets: tuple[str, ...],
) -> JevExchangeOutcome:
    """发出一次 System One 请求，并把全部上游失败映射为封闭原因码。"""
    evidence = JevExchangeEvidence(
        state=prepared.state,
        questions=prepared.questions,
    )
    try:
        response = await client.system_one(
            state=prepared.state, questions=prepared.sdk_questions
        )
    except (TypeSafeAPIError, ConnectionError, TimeoutError) as error:
        return _map_request_error(error, evidence, secrets=secrets)
    body, status = _raw_response_facts(response)
    success_evidence = JevExchangeEvidence(
        state=prepared.state,
        questions=prepared.questions,
        response=sanitize_log_value(body, key="response", known_secrets=secrets),
        response_status=status,
    )
    actual_model = response.model
    usage = DecisionUsage(
        input_tokens=response.usage.input_tokens,
        output_tokens=response.usage.output_tokens,
    )
    try:
        answers = _parse_answers(response, plan)
    except _DecisionProtocolError as error:
        # 应用级校验失败：真实响应与模型事实都已经取得，必须原样保留。
        return JevExchangeFailure(
            reason_code="protocol_error",
            counts_as_request=True,
            detail=str(error),
            evidence=success_evidence,
            actual_model=actual_model,
            usage=usage,
        )
    return JevExchangeSuccess(
        answers=answers,
        actual_model=actual_model,
        usage=usage,
        evidence=success_evidence,
    )


def _timeout_failure(
    options: _JevRequestOptions, evidence: JevExchangeEvidence
) -> JevExchangeFailure:
    """总截止到期：拒绝任何迟到结果，只保留已经准备好的请求证据。"""
    return JevExchangeFailure(
        reason_code="request_timeout",
        counts_as_request=True,
        detail=_deadline_message(options),
        evidence=evidence,
    )


async def execute_jev_request(
    *,
    config: KomariDecisionConfigSchema,
    conversation_state: Mapping[str, Any],
    prompt_data: Mapping[str, str],
    plan: QuestionPlan,
    known_secrets: Sequence[str] = (),
    transport: httpx2.AsyncBaseTransport | None = None,
    on_request_prepared: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
) -> JevExchangeOutcome:
    """完成一次 TypeSafe System One 交换（含应用级答案校验）。

    调用方只提供冻结的配置、群聊 state、Prompt 快照与问题组合；本模块负责
    其余全部边界：配置校验先于客户端创建，SDK 日志静默，请求总截止覆盖载荷
    组装、HTTP 交换与答案校验，载荷按 ADR-0022 组装并脱敏，上游失败收敛为
    封闭原因码，客户端在成功、失败与取消时都真正关闭。

    Args:
        config: 统一配置快照；调用方可传入任务开始时冻结的实例。
        conversation_state: 冻结的不可信群聊 state（只读，不被改写）。
        prompt_data: 十一个 Prompt 文本（只读，不被改写）。
        plan: 本次请求的问题组合；空组合是调用方错误。
        known_secrets: 调用方额外提供的脱敏凭据（配置凭据总是参与脱敏）。
        transport: SDK 支持的外部 httpx2 transport（测试或调用方注入）。
        on_request_prepared: 请求边界回调；在真正发送前收到同一份脱敏
            state/questions，供诊断日志在中途取消时仍保留请求事实。

    Returns:
        成功或失败交换；任何预期内的上游/协议失败都不抛出异常。

    Raises:
        ValueError: 问题组合为空（调用方逻辑错误）。
        asyncio.CancelledError: 调用方取消；客户端已在传播前关闭。
    """
    if plan.empty:
        msg = "问题计划为空，不应发起 System One 请求"
        raise ValueError(msg)
    try:
        options = _JevRequestOptions.from_config(config)
    except ValueError as error:
        # 在创建 SDK 客户端之前拒绝：不计为上游请求，也不触碰调用方 transport。
        return JevExchangeFailure(
            reason_code="configuration_invalid",
            counts_as_request=False,
            detail=str(error),
        )
    _disable_sdk_logging()
    secrets = _effective_secrets(options.api_key, known_secrets)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + options.request_timeout_seconds
    timeout_scope = asyncio.timeout_at(deadline)
    client: AsyncTypeSafeClient | None = None
    prepared_evidence = JevExchangeEvidence()
    outcome: JevExchangeOutcome | None = None
    cancellation: asyncio.CancelledError | None = None
    close_error: BaseException | None = None
    try:
        async with timeout_scope:
            client = AsyncTypeSafeClient(
                api_key=options.api_key,
                base_url=options.base_url,
                model=options.model,
                timeout=options.http_timeout_seconds,
                retry=RetryPolicy(max_retries=0),
                transport=transport,
            )
            prepared = _prepare_payload(
                conversation_state=conversation_state,
                prompt_data=prompt_data,
                plan=plan,
                secrets=secrets,
            )
            prepared_evidence = JevExchangeEvidence(
                state=prepared.state, questions=prepared.questions
            )
            if on_request_prepared is not None:
                on_request_prepared(prepared.state, prepared.questions)
            outcome = await _request_answers(
                client=client,
                prepared=prepared,
                plan=plan,
                secrets=secrets,
            )
    except TimeoutError:
        # 总截止到期：载荷组装或 SDK 交换被主动取消，不接受任何迟到结果。
        outcome = _timeout_failure(options, prepared_evidence)
    except _DecisionProtocolError as error:
        outcome = JevExchangeFailure(
            reason_code="protocol_error",
            counts_as_request=True,
            detail=str(error),
            evidence=prepared_evidence,
        )
    except asyncio.CancelledError as error:
        cancellation = error
    finally:
        # 总截止只覆盖业务交换；释放发生在其外，不占用业务预算，但必须真正完成。
        expired = loop.time() >= deadline
        if client is not None:
            close_error = await _close(client)
    if cancellation is not None:
        # 调用方取消优先：客户端已经关闭，取消在这里传播。
        raise cancellation
    if isinstance(outcome, JevExchangeFailure):
        # 已在途的上游失败保留原始原因，关闭期间的重复取消不覆盖它。
        return outcome
    if close_error is not None:
        raise close_error
    if outcome is None:  # pragma: no cover - 成功路径必然产生结果
        msg = "System One 交换没有产生结果"
        raise RuntimeError(msg)
    if expired:
        # 抑制了取消的传输或迟到完成的同步校验：仍然不接受结果。
        return _timeout_failure(options, prepared_evidence)
    return outcome


async def _close(client: AsyncTypeSafeClient) -> BaseException | None:
    """关闭本次交换独占的 SDK 客户端，返回关闭异常而不抛出。

    关闭任务由当前调用持有，并在返回前等待完成。屏蔽调用方的重复取消，
    但保留取消结果；关闭任务自身的异常仍会被读取，不留后台任务。
    """
    closing = asyncio.create_task(client.aclose())
    cancellation: asyncio.CancelledError | None = None
    while not closing.done():
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError as error:
            cancellation = cancellation or error
        except BaseException:
            break
    try:
        closing.result()
    except BaseException as error:
        return cancellation or error
    return cancellation
