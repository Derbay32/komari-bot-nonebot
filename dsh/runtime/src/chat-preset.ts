/**
 * Dedicated TSK-203 chat preset: the two business submission tools, the
 * immutable safety boundary, and the preset-owned missing-requirement state.
 *
 * Tool schemas are declared only here. Python remains the trusted validator and
 * candidate owner; this module only forwards model arguments and reflects the
 * receipt needed for turn steering.
 */
import type { Context } from '@deepseek-ai/cordis'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type {} from '@deepseek-ai/dsh-agent-loop'
import type {} from '@deepseek-ai/dsh-settings'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { CHAT_SAFETY_BOUNDARY, decodeChatTaskData } from './chat-input.js'
import { registerChatQueryTools } from './chat-query-tools.js'
import { PresetCompletionContract } from './preset-completion.js'
import { isPlainObject, type JsonValue } from './protocol.js'

export const name = 'komari-chat-preset'
export const inject = ['tools', 'systemPrompt', 'komariAgent']

const FINAL_RESPONSE = 'final_response'
const FAVORABILITY = 'record_favorability_delta'
const REQUIRED = [FINAL_RESPONSE, FAVORABILITY] as const

type Requirement = (typeof REQUIRED)[number]
type SubmissionCode = 'invalid_content' | 'invalid_favorability' | 'already_completed'

interface ChatSubmissionResult {
  readonly [key: string]: JsonValue
  readonly content: string
  readonly favorability_delta: number
  readonly favorability_reason: string
}

function parseChatResult(value: JsonValue): ChatSubmissionResult {
  if (!isPlainObject(value)) throw new Error('invalid_submission_receipt')
  const resultKeys = Object.keys(value).sort()
  if (
    resultKeys.length !== 3
    || resultKeys[0] !== 'content'
    || resultKeys[1] !== 'favorability_delta'
    || resultKeys[2] !== 'favorability_reason'
  ) throw new Error('invalid_submission_receipt')
  if (
    typeof value.content !== 'string'
    || typeof value.favorability_delta !== 'number'
    || !Number.isSafeInteger(value.favorability_delta)
    || typeof value.favorability_reason !== 'string'
  ) throw new Error('invalid_submission_receipt')
  return {
    content: value.content,
    favorability_delta: value.favorability_delta,
    favorability_reason: value.favorability_reason,
  }
}

const completion = new PresetCompletionContract<Requirement, SubmissionCode, ChatSubmissionResult>({
  scopeLabel: 'komari-chat-preset-state',
  required: REQUIRED,
  rejectionCodes: ['invalid_content', 'invalid_favorability', 'already_completed'],
  parseResult: parseChatResult,
  allowPartialAccept: true,
  requireAcceptedToComplete: false,
})

const queryToolsRegistered = new WeakSet<Agent>()

/**
 * Read the frozen task snapshot through the trusted agent/session seam and
 * declare only the query capability subset this task froze. Registration is
 * idempotent across the creation event and later pre-step events.
 */
function registerFrozenQueryTools(ctx: Context, agent: Agent): void {
  if (queryToolsRegistered.has(agent)) return
  const rawTaskData = ctx.komariAgent.getTaskData(agent)
  if (rawTaskData === undefined) throw new Error('task_data_unavailable')
  const taskData = decodeChatTaskData(rawTaskData)
  registerChatQueryTools(ctx, agent, taskData.capabilities)
  queryToolsRegistered.add(agent)
}

export function apply(ctx: Context): void {
  ctx.systemPrompt.section({
    name: 'komari-chat-security-boundary',
    order: 10,
    text: CHAT_SAFETY_BOUNDARY,
    interpolate: false,
  })

  // Register the frozen query-tool capabilities into this agent's scope before
  // its first request. This event is awaited before agent creation resolves,
  // which is earlier than the first assembly/pre-step.
  ctx.on('agent/created', (payload) => {
    try {
      registerFrozenQueryTools(ctx, payload.agent)
    } catch (error) {
      completion.failCallback(ctx.komariAgent, payload.agent)
      throw error
    }
    return undefined
  })

  // Register before the first model step so a bare-text turn can also be
  // steered. Tool execution refreshes the same registration.
  ctx.on('agent/pre-step', async (payload, next) => {
    try {
      registerFrozenQueryTools(ctx, payload.agent)
      completion.registerMissingRequirements(ctx.komariAgent, payload.agent)
    } catch {
      completion.failCallback(ctx.komariAgent, payload.agent)
      return { kind: 'reject' }
    }
    return next()
  })

  ctx.tools.register(defineTool({
    name: FINAL_RESPONSE,
    description: 'Submit the final chat reply. Content must be 1-2000 characters and is not sent until the task also submits a favorability proposal.',
    parameters: {
      content: { type: 'string', required: true, description: 'Final reply text, 1-2000 characters.' },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args, exec) {
      if (exec.agent === undefined) throw new Error('chat tool requires an agent')
      completion.registerMissingRequirements(ctx.komariAgent, exec.agent)
      const receipt = completion.applyReceipt(
        ctx.komariAgent,
        exec.agent,
        await ctx.komariAgent.invokeBusinessCallback(
          exec.agent,
          'chat.submit_final_response',
          { ...args },
        ),
      )
      if (receipt.result !== null) exec.concludeTurn()
      return receipt as unknown as JsonValue
    },
  }))

  ctx.tools.register(defineTool({
    name: FAVORABILITY,
    description: 'Record the chat reply favorability proposal. Delta must be an integer in the declared -5..3 range and within the task configured cap; reason must be 1-200 characters.',
    parameters: {
      delta: { type: 'integer', enum: [-5, -4, -3, -2, -1, 0, 1, 2, 3], required: true, description: 'Integer delta from -5 through 3, also bounded by the configured absolute cap.' },
      reason: { type: 'string', required: true, description: 'Nonempty reason, at most 200 characters.' },
    },
    output: {
      schema: { type: 'json' },
      render: (_args, value) => [{ type: 'text', text: JSON.stringify(value) }],
    },
    async execute(args, exec) {
      if (exec.agent === undefined) throw new Error('chat tool requires an agent')
      completion.registerMissingRequirements(ctx.komariAgent, exec.agent)
      const receipt = completion.applyReceipt(
        ctx.komariAgent,
        exec.agent,
        await ctx.komariAgent.invokeBusinessCallback(
          exec.agent,
          'chat.submit_favorability',
          { ...args },
        ),
      )
      if (receipt.result !== null) exec.concludeTurn()
      return receipt as unknown as JsonValue
    },
  }))
}

export { FINAL_RESPONSE, FAVORABILITY, REQUIRED }
