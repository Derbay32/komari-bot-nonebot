import assert from 'node:assert/strict'
import test from 'node:test'
import {
  parseChatResult,
  REQUIRED as CHAT_REQUIRED,
  type ChatRequirement,
  type ChatSubmissionCode,
  type ChatSubmissionResult,
} from '../dist/chat-preset.js'
import {
  PresetCompletionContract,
  type PresetAgentHandle,
  type PresetCompletionHost,
} from '../dist/preset-completion.js'
import type { JsonValue } from '../dist/protocol.js'
import {
  parseSummaryResult,
  REQUIRED as SUMMARY_REQUIRED,
  type SummaryRequirement,
  type SummarySubmissionCode,
  type SummarySubmissionResult,
} from '../dist/summary.js'
import type { TaskPolicyFailure } from '../dist/task-policy.js'

interface FakeAgent extends PresetAgentHandle {
  readonly id: string
  readonly effectLabels: string[]
  effectError?: Error
  dispose(): void
}

function createFakeAgent(id: string): FakeAgent {
  const cleanups: Array<() => void> = []
  const effectLabels: string[] = []
  const agent: FakeAgent = {
    id,
    effectLabels,
    ctx: {
      effect(execute: () => () => void, label?: string) {
        if (agent.effectError !== undefined) throw agent.effectError
        effectLabels.push(label ?? '')
        cleanups.push(execute())
      },
    },
    dispose() {
      while (cleanups.length > 0) {
        cleanups.pop()?.()
      }
    },
  }
  return agent
}

interface FakeHost extends PresetCompletionHost<FakeAgent> {
  checkers: Map<string, () => readonly string[]>
  completed: Array<{ readonly agentId: string; readonly result: { readonly [key: string]: JsonValue } }>
  failures: Array<{ readonly agentId: string; readonly code: TaskPolicyFailure }>
  registerError?: Error
  completeError?: Error
  failError?: Error
}

function createFakeHost(): FakeHost {
  const checkers = new Map<string, () => readonly string[]>()
  const completed: Array<{ readonly agentId: string; readonly result: { readonly [key: string]: JsonValue } }> = []
  const failures: Array<{ readonly agentId: string; readonly code: TaskPolicyFailure }> = []
  const host: FakeHost = {
    checkers,
    completed,
    failures,
    registerCompletionCheck(agent, checker) {
      if (host.registerError !== undefined) throw host.registerError
      checkers.set(agent.id, checker)
    },
    complete(agent, result) {
      if (host.completeError !== undefined) throw host.completeError
      completed.push({ agentId: agent.id, result })
    },
    failTask(agent, code) {
      failures.push({ agentId: agent.id, code })
      if (host.failError !== undefined) throw host.failError
    },
  }
  return host
}

function createChatContract(host: FakeHost = createFakeHost()) {
  return {
    host,
    contract: new PresetCompletionContract<ChatRequirement, ChatSubmissionCode, ChatSubmissionResult, FakeAgent>(host, {
      scopeLabel: 'test-chat-state',
      required: CHAT_REQUIRED,
      rejectionCodes: ['invalid_content', 'invalid_favorability', 'already_completed'],
      parseResult: parseChatResult,
      allowPartialAccept: true,
      requireAcceptedToComplete: false,
    }),
  }
}

function createSummaryContract(host: FakeHost = createFakeHost()) {
  return {
    host,
    contract: new PresetCompletionContract<SummaryRequirement, SummarySubmissionCode, SummarySubmissionResult, FakeAgent>(host, {
      scopeLabel: 'test-summary-state',
      required: SUMMARY_REQUIRED,
      rejectionCodes: ['history_required', 'invalid_content', 'already_completed'],
      parseResult: parseSummaryResult,
      allowPartialAccept: false,
      requireAcceptedToComplete: true,
    }),
  }
}

test('parseReceipt validates the closed four-key envelope, duplicate missing items, and acceptance invariants', () => {
  const { contract: chat } = createChatContract()
  const { contract: summary } = createSummaryContract()

  assert.deepEqual(
    chat.parseReceipt({
      accepted: true,
      code: null,
      missing: ['record_favorability_delta'],
      result: null,
    }),
    {
      accepted: true,
      code: null,
      missing: ['record_favorability_delta'],
      result: null,
    },
  )

  assert.deepEqual(
    summary.parseReceipt({
      accepted: true,
      code: null,
      missing: [],
      result: { summary_text: 'done' },
    }),
    {
      accepted: true,
      code: null,
      missing: [],
      result: { summary_text: 'done' },
    },
  )

  assert.deepEqual(
    summary.parseReceipt({
      accepted: false,
      code: 'history_required',
      missing: ['history_read', 'final_summary'],
      result: null,
    }),
    {
      accepted: false,
      code: 'history_required',
      missing: ['history_read', 'final_summary'],
      result: null,
    },
  )

  // Missing key, extra key, and non-object
  assert.throws(() => chat.parseReceipt('not-an-object'), /invalid_submission_receipt/)
  assert.throws(() => chat.parseReceipt({ accepted: true, code: null, missing: [] }), /invalid_submission_receipt/)
  assert.throws(
    () => chat.parseReceipt({ accepted: true, code: null, missing: [], result: null, extra: 1 }),
    /invalid_submission_receipt/,
  )

  // Wrong types, unknown code, unknown or duplicate missing items
  assert.throws(
    () => chat.parseReceipt({ accepted: 'yes' as unknown as boolean, code: null, missing: [], result: null }),
    /invalid_submission_receipt/,
  )
  assert.throws(
    () => chat.parseReceipt({ accepted: false, code: 'unknown_code', missing: [], result: null }),
    /invalid_submission_receipt/,
  )
  assert.throws(
    () => chat.parseReceipt({ accepted: true, code: null, missing: 'final_response' as unknown as JsonValue, result: null }),
    /invalid_submission_receipt/,
  )
  assert.throws(
    () => chat.parseReceipt({ accepted: true, code: null, missing: ['history_read'], result: null }),
    /invalid_submission_receipt/,
  )
  assert.throws(
    () => chat.parseReceipt({ accepted: true, code: null, missing: ['final_response', 'final_response'], result: null }),
    /invalid_submission_receipt/,
  )

  // Mutual exclusion between accepted and code
  assert.throws(
    () => chat.parseReceipt({ accepted: true, code: 'invalid_content', missing: [], result: null }),
    /invalid_submission_receipt/,
  )
  assert.throws(
    () => chat.parseReceipt({ accepted: false, code: null, missing: [], result: null }),
    /invalid_submission_receipt/,
  )

  // Partial accept disallowed when allowPartialAccept is false
  assert.throws(
    () => summary.parseReceipt({ accepted: true, code: null, missing: [], result: null }),
    /invalid_submission_receipt/,
  )

  // Invalid result payload normalized to invalid_submission_receipt
  assert.throws(
    () => summary.parseReceipt({ accepted: true, code: null, missing: [], result: { summary_text: 123 } }),
    /invalid_submission_receipt/,
  )
})

test('contract tracks per-agent missing requirements, registers cleanup once, and disposes with agent scope', () => {
  const { contract: summary, host } = createSummaryContract()
  const agent = createFakeAgent('agent-1')

  summary.registerMissingRequirements(agent)
  summary.registerMissingRequirements(agent)

  assert.deepEqual(agent.effectLabels, ['test-summary-state'])
  assert.deepEqual(host.checkers.get('agent-1')?.(), ['history_read', 'final_summary'])
  assert.deepEqual(summary.getMissing(agent), ['history_read', 'final_summary'])

  summary.setMissing(agent, ['final_summary'])
  assert.deepEqual(host.checkers.get('agent-1')?.(), ['final_summary'])
  assert.deepEqual(summary.getMissing(agent), ['final_summary'])

  // Disposing the agent scope removes its tracked state cleanly.
  agent.dispose()
  const recycled = createFakeAgent('agent-1')
  assert.deepEqual(summary.getMissing(recycled), ['history_read', 'final_summary'])
  assert.deepEqual(recycled.effectLabels, ['test-summary-state'])
})

test('registerMissingRequirements and failCallback mark terminal callback_failed without masking original errors', () => {
  const { contract: chat, host } = createChatContract()
  const agent = createFakeAgent('agent-err')
  host.registerError = new Error('task_policy_missing')
  host.failError = new Error('unknown_task')

  assert.throws(() => chat.registerMissingRequirements(agent), /task_policy_missing/)
  assert.deepEqual(host.failures, [{ agentId: 'agent-err', code: 'callback_failed' }])

  // Scope effect setup failure also marks callback_failed.
  host.registerError = undefined
  host.failError = undefined
  const brokenScopeAgent = createFakeAgent('agent-broken-scope')
  brokenScopeAgent.effectError = new Error('scope_disposed')
  assert.throws(() => chat.registerMissingRequirements(brokenScopeAgent), /scope_disposed/)
  assert.deepEqual(host.failures.at(-1), { agentId: 'agent-broken-scope', code: 'callback_failed' })

  // Direct failCallback swallows secondary host failure errors.
  host.failError = new Error('unknown_task')
  assert.doesNotThrow(() => chat.failCallback(agent))
  assert.equal(host.failures.length, 3)
})

test('applyReceipt stages partial chat submissions and enforces once-only completion', () => {
  const { contract: chat, host } = createChatContract()
  const agent = createFakeAgent('chat-agent')
  chat.registerMissingRequirements(agent)

  const partial = chat.applyReceipt(agent, {
    accepted: true,
    code: null,
    missing: ['record_favorability_delta'],
    result: null,
  })
  assert.equal(partial.accepted, true)
  assert.equal(partial.result, null)
  assert.deepEqual(host.checkers.get('chat-agent')?.(), ['record_favorability_delta'])
  assert.equal(host.completed.length, 0)

  const completed = chat.applyReceipt(agent, {
    accepted: true,
    code: null,
    missing: [],
    result: { content: 'hello', favorability_delta: 1, favorability_reason: 'nice' },
  })
  assert.deepEqual(completed.result, {
    content: 'hello',
    favorability_delta: 1,
    favorability_reason: 'nice',
  })
  assert.deepEqual(host.checkers.get('chat-agent')?.(), [])
  assert.deepEqual(host.completed, [{
    agentId: 'chat-agent',
    result: { content: 'hello', favorability_delta: 1, favorability_reason: 'nice' },
  }])

  // Duplicate submission after completion must never complete a second time.
  const duplicate = chat.applyReceipt(agent, {
    accepted: false,
    code: 'already_completed',
    missing: [],
    result: { content: 'hello', favorability_delta: 1, favorability_reason: 'nice' },
  })
  assert.equal(duplicate.accepted, false)
  assert.equal(duplicate.code, 'already_completed')
  assert.equal(host.completed.length, 1)
  assert.equal(host.failures.length, 0)
})

test('applyReceipt enforces accepted-plus-result completion for summary and isolates concurrent agents', () => {
  const { contract: summary, host } = createSummaryContract()
  const agentA = createFakeAgent('summary-a')
  const agentB = createFakeAgent('summary-b')
  summary.registerMissingRequirements(agentA)
  summary.registerMissingRequirements(agentB)

  // Rejected receipt with non-null result must not complete when requireAcceptedToComplete is true.
  summary.applyReceipt(agentA, {
    accepted: false,
    code: 'already_completed',
    missing: ['final_summary'],
    result: { summary_text: 'rejected payload' },
  })
  assert.equal(host.completed.length, 0)
  assert.deepEqual(summary.getMissing(agentA), ['final_summary'])
  assert.deepEqual(summary.getMissing(agentB), ['history_read', 'final_summary'])

  // Accepted receipt with non-null result completes agentA once without affecting agentB.
  summary.applyReceipt(agentA, {
    accepted: true,
    code: null,
    missing: [],
    result: { summary_text: 'final summary A' },
  })
  summary.applyReceipt(agentA, {
    accepted: true,
    code: null,
    missing: [],
    result: { summary_text: 'duplicate summary A' },
  })
  assert.deepEqual(host.completed, [{
    agentId: 'summary-a',
    result: { summary_text: 'final summary A' },
  }])
  assert.deepEqual(summary.getMissing(agentB), ['history_read', 'final_summary'])
})

test('applyReceipt marks terminal callback_failed and preserves state on malformed receipts', () => {
  const { contract: summary, host } = createSummaryContract()
  const agent = createFakeAgent('summary-bad')
  summary.registerMissingRequirements(agent)
  summary.setMissing(agent, ['final_summary'])

  assert.throws(
    () => summary.applyReceipt(agent, {
      accepted: true,
      code: null,
      missing: [],
      result: null,
    }),
    /invalid_submission_receipt/,
  )
  assert.deepEqual(host.failures, [{ agentId: 'summary-bad', code: 'callback_failed' }])
  assert.deepEqual(summary.getMissing(agent), ['final_summary'])
  assert.equal(host.completed.length, 0)
})

test('applyReceipt does not latch completed if host.complete throws', () => {
  const { contract: chat, host } = createChatContract()
  const agent = createFakeAgent('chat-throw')
  host.completeError = new Error('result_too_large')

  assert.throws(
    () => chat.applyReceipt(agent, {
      accepted: true,
      code: null,
      missing: [],
      result: { content: 'oversized', favorability_delta: 0, favorability_reason: 'ok' },
    }),
    /result_too_large/,
  )

  host.completeError = undefined
  chat.applyReceipt(agent, {
    accepted: true,
    code: null,
    missing: [],
    result: { content: 'valid', favorability_delta: 0, favorability_reason: 'ok' },
  })
  assert.equal(host.completed.length, 1)
})

test('applyReceipt honors requireAcceptedToComplete when a non-null result arrives on a rejected receipt', () => {
  const { contract: chat, host } = createChatContract()
  const agent = createFakeAgent('chat-non-accepted-result')

  chat.applyReceipt(agent, {
    accepted: false,
    code: 'already_completed',
    missing: [],
    result: { content: 'recovered', favorability_delta: 0, favorability_reason: 'ok' },
  })
  chat.applyReceipt(agent, {
    accepted: false,
    code: 'already_completed',
    missing: [],
    result: { content: 'second', favorability_delta: 0, favorability_reason: 'ok' },
  })
  assert.deepEqual(host.completed, [{
    agentId: 'chat-non-accepted-result',
    result: { content: 'recovered', favorability_delta: 0, favorability_reason: 'ok' },
  }])
})
