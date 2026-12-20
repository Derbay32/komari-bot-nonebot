/**
 * Shared task-completion contract for DSH business presets.
 *
 * Owns the closed four-key submission receipt envelope parser, per-agent
 * missing-requirement state with automatic scope disposal, missing-requirement
 * check registration, terminal callback failure reporting, and once-only task
 * completion gating. Presets supply only their host binding, declared
 * requirements, allowed rejection codes, result payload validator, and
 * completion rules.
 */
import { isPlainObject, type JsonValue } from './protocol.js'
import type { TaskPolicyFailure } from './task-policy.js'

export interface PresetAgentHandle {
  readonly id: unknown
  readonly ctx: {
    effect(execute: () => () => void, label?: string): unknown
  }
}

export interface PresetCompletionHost<AgentHandle extends PresetAgentHandle = PresetAgentHandle> {
  registerCompletionCheck(agent: AgentHandle, checker: () => readonly string[]): void
  complete(agent: AgentHandle, result: { readonly [key: string]: JsonValue }): void
  failTask(agent: AgentHandle, code: TaskPolicyFailure): void
}

export interface SubmissionReceipt<
  Requirement extends string,
  Code extends string,
  Result extends { readonly [key: string]: JsonValue },
> {
  readonly accepted: boolean
  readonly code: Code | null
  readonly missing: readonly Requirement[]
  readonly result: Result | null
}

export interface PresetCompletionOptions<
  Requirement extends string,
  Code extends string,
  Result extends { readonly [key: string]: JsonValue },
> {
  readonly scopeLabel: string
  readonly required: readonly Requirement[]
  readonly rejectionCodes: readonly Code[]
  readonly parseResult: (value: JsonValue) => Result
  readonly allowPartialAccept: boolean
  readonly requireAcceptedToComplete: boolean
}

interface AgentCompletionState<Requirement extends string> {
  missing: readonly Requirement[]
  completed: boolean
  cleanupRegistered: boolean
}

function invalidReceipt(): never {
  throw new Error('invalid_submission_receipt')
}

export class PresetCompletionContract<
  Requirement extends string,
  Code extends string,
  Result extends { readonly [key: string]: JsonValue },
  AgentHandle extends PresetAgentHandle = PresetAgentHandle,
> {
  private readonly states = new Map<string, AgentCompletionState<Requirement>>()
  private readonly requiredList: readonly Requirement[]
  private readonly requiredSet: ReadonlySet<string>
  private readonly rejectionCodeSet: ReadonlySet<string>
  private readonly parseResultValue: (value: JsonValue) => Result
  private readonly allowPartialAccept: boolean
  private readonly requireAcceptedToComplete: boolean
  private readonly scopeLabel: string

  constructor(
    private readonly host: PresetCompletionHost<AgentHandle>,
    options: PresetCompletionOptions<Requirement, Code, Result>,
  ) {
    this.scopeLabel = options.scopeLabel
    this.requiredList = [...options.required]
    this.requiredSet = new Set<string>(this.requiredList)
    this.rejectionCodeSet = new Set<string>(options.rejectionCodes)
    this.parseResultValue = options.parseResult
    this.allowPartialAccept = options.allowPartialAccept
    this.requireAcceptedToComplete = options.requireAcceptedToComplete
  }

  getMissing(agent: AgentHandle): readonly Requirement[] {
    return [...this.ensureState(agent).missing]
  }

  setMissing(agent: AgentHandle, missing: readonly Requirement[]): void {
    this.ensureState(agent).missing = [...missing]
  }

  registerMissingRequirements(agent: AgentHandle): void {
    try {
      const state = this.ensureState(agent)
      this.host.registerCompletionCheck(agent, () => state.missing)
    } catch (error) {
      this.failCallback(agent)
      throw error
    }
  }

  applyReceipt(
    agent: AgentHandle,
    rawReceipt: JsonValue,
  ): SubmissionReceipt<Requirement, Code, Result> {
    let state: AgentCompletionState<Requirement>
    let receipt: SubmissionReceipt<Requirement, Code, Result>
    try {
      state = this.ensureState(agent)
      receipt = this.parseReceipt(rawReceipt)
    } catch (error) {
      this.failCallback(agent)
      throw error
    }
    state.missing = [...receipt.missing]
    if (
      receipt.result !== null
      && (!this.requireAcceptedToComplete || receipt.accepted)
      && !state.completed
    ) {
      this.host.complete(agent, receipt.result)
      state.completed = true
    }
    return receipt
  }

  failCallback(agent: AgentHandle): void {
    try {
      this.host.failTask(agent, 'callback_failed')
    } catch {
      // The original failure still propagates to the caller.
    }
  }

  parseReceipt(value: JsonValue): SubmissionReceipt<Requirement, Code, Result> {
    if (!isPlainObject(value)) invalidReceipt()
    const keys = Object.keys(value).sort()
    if (
      keys.length !== 4
      || keys[0] !== 'accepted'
      || keys[1] !== 'code'
      || keys[2] !== 'missing'
      || keys[3] !== 'result'
    ) {
      invalidReceipt()
    }

    const accepted = value.accepted
    if (typeof accepted !== 'boolean') invalidReceipt()

    const rawCode = value.code
    if (rawCode !== null && (typeof rawCode !== 'string' || !this.rejectionCodeSet.has(rawCode))) {
      invalidReceipt()
    }
    const code = rawCode as Code | null

    if (!Array.isArray(value.missing)) invalidReceipt()
    const missing: Requirement[] = []
    for (const item of value.missing) {
      if (typeof item !== 'string' || !this.requiredSet.has(item)) invalidReceipt()
      const requirement = item as Requirement
      if (missing.includes(requirement)) invalidReceipt()
      missing.push(requirement)
    }

    let result: Result | null = null
    if (value.result !== null) {
      try {
        result = this.parseResultValue(value.result as JsonValue)
      } catch {
        invalidReceipt()
      }
    }

    if (accepted && code !== null) invalidReceipt()
    if (!accepted && code === null) invalidReceipt()
    if (!this.allowPartialAccept && accepted && result === null) invalidReceipt()

    return {
      accepted,
      code,
      missing,
      result,
    }
  }

  private ensureState(agent: AgentHandle): AgentCompletionState<Requirement> {
    const id = String(agent.id)
    let state = this.states.get(id)
    if (state === undefined) {
      state = {
        missing: [...this.requiredList],
        completed: false,
        cleanupRegistered: false,
      }
      this.states.set(id, state)
    }
    if (!state.cleanupRegistered) {
      state.cleanupRegistered = true
      agent.ctx.effect(() => () => {
        this.states.delete(id)
      }, this.scopeLabel)
    }
    return state
  }
}
