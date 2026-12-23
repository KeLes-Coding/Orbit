import { useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { runtimeApi, RuntimeError, visibleTurn, watchTurn } from '@/api/runtime'
import type { ChatRequest, CreateTurn } from '@/protocol'
import type { Conversation, Message } from '@/api/types'
import { useOrbitStore } from '@/stores/useOrbitStore'

type Input = ChatRequest['input']

export function useRuntimeChat(enabled: boolean, conversation: Conversation | undefined, messages: Message[]) {
  const cache = useQueryClient()
  const id = conversation?.id
  const setError = useOrbitStore(state => state.setErrorMessage)
  const [sending, setSending] = useState(false)
  const pending = useRef<AbortController | null>(null)
  const retry = useRef<CreateTurn | null>(null)
  const stopping = useRef<string | null>(null)
  const key = `orbit.regenerate:${conversation?.user_id}:${id}`
  const [savedTurn, sourceId, revision] = (sessionStorage.getItem(key) ?? '').split(':')
  const active = useQuery({
    queryKey: ['runtime', id],
    queryFn: ({ signal }) => runtimeApi.active(id!, signal),
    enabled: enabled && !!id,
    retry: false,
    refetchInterval: query => query.state.data?.length ? 5000 : false,
  })
  const regeneration = savedTurn && revision === String(conversation?.path_revision)
    ? { turnId: savedTurn, sourceId } : undefined
  const current = visibleTurn(active.data ?? [], messages.map(message => message.id), regeneration)
  const [output, setOutput] = useState<{
    turn: string; message: string; content: string; summary: string; firstContentAt?: string
  }>()
  const turnId = enabled ? current?.turn_id : undefined
  const lastObserved = useRef<string | undefined>(undefined)
  const leaf = messages[messages.length - 1]?.id
  const missingOutput = active.data?.find(turn => turn.output_message_ids.length && (
    turn.input_message_id === leaf || (turn.turn_id === regeneration?.turnId && regeneration.sourceId === leaf)
  ))?.output_message_ids[0]

  useEffect(() => {
    if (!enabled || !id || !active.data) return
    if (!turnId && (lastObserved.current === id || missingOutput)) {
      void cache.invalidateQueries({ queryKey: ['messages', id] })
      void cache.invalidateQueries({ queryKey: ['conversations'] })
    }
    lastObserved.current = turnId ? id : undefined
  }, [enabled, id, active.data, missingOutput, turnId, cache])

  async function refresh(conversationId: string) {
    await Promise.all([
      cache.invalidateQueries({ queryKey: ['conversations'] }),
      cache.invalidateQueries({ queryKey: ['messages', conversationId] }),
      cache.invalidateQueries({ queryKey: ['runtime', conversationId] }),
    ])
  }

  useEffect(() => {
    if (!enabled) return
    return () => {
      pending.current?.abort()
      retry.current = null
    }
  }, [enabled])

  useEffect(() => {
    if (!id || !turnId) return
    const controller = new AbortController()
    const { signal } = controller
    async function observe(conversationId: string, target: string) {
      const contents = new Map<string, { content: string; summary: string; firstContentAt?: string }>()
      try {
        for await (const item of watchTurn(target, signal)) {
          if (signal.aborted) return
          if (!('type' in item)) {
            contents.clear()
            const open = item.messages.find(message => message.status === 'streaming')
            for (const message of item.messages) {
              contents.set(message.message_id, { content: message.content, summary: message.reasoning_summary ?? '' })
            }
            setOutput(open && { turn: target, message: open.message_id, ...contents.get(open.message_id)! })
          } else if (item.type === 'message.delta') {
            const message = item.data.message_id
            const text = contents.get(message) ?? { content: '', summary: '' }
            if (item.data.channel === 'content') {
              if (!text.content) text.firstContentAt = item.occurred_at
              text.content += item.data.delta
            } else {
              text.summary += item.data.delta
            }
            contents.set(message, text)
            setOutput({ turn: target, message, ...text })
            continue
          }
          const closed = 'type' in item ? item.type === 'turn.closed'
            : ['completed', 'failed', 'cancelled'].includes(item.status)
          if (closed && sessionStorage.getItem(key)?.startsWith(`${target}:`)) sessionStorage.removeItem(key)
          if (!('type' in item) || item.type === 'message.created' || item.type === 'message.finalized' || item.type === 'turn.closed'
            || item.type === 'run.status_changed') {
            await refresh(conversationId)
          }
          if (signal.aborted) return
          const status = !('type' in item) ? item.status : item.type === 'turn.closed' ? item.data.status
            : item.type === 'run.status_changed' ? item.data.to : undefined
          if (status === 'failed') setError('The model could not complete this response.')
          if (status === 'interrupted') setError('Generation interrupted. Stop this task before retrying.')
        }
      } catch (error) {
        if (!signal.aborted) {
          setError(error instanceof Error ? error.message : 'Subscription failed.')
          await refresh(conversationId)
        }
      }
    }
    void observe(id, turnId)
    return () => controller.abort()
  }, [id, turnId, cache, setError, key])

  async function submit(build: () => Promise<Input>) {
    if (!enabled || pending.current || turnId) return false
    const controller = new AbortController()
    pending.current = controller
    setSending(true)
    setError('')
    try {
      const input = await build()
      if (controller.signal.aborted) return false
      const previous = retry.current
      const command: CreateTurn = previous && JSON.stringify(previous.data.input) === JSON.stringify(input)
        ? previous : {
          version: 1, command_id: crypto.randomUUID(), type: 'turn.create',
          data: { agent_id: 'chat', trigger: 'chat', input },
        }
      retry.current = command
      const receipt = await runtimeApi.submit(command, controller.signal)
      if (controller.signal.aborted || !receipt.conversation_id) return false
      retry.current = null
      if (input.operation === 'regenerate') {
        sessionStorage.setItem(key, `${receipt.turn_id}:${input.source_message_id}:${input.expected_path_revision}`)
      }
      const state = useOrbitStore.getState()
      if (input.operation === 'new' && !state.activeConversationId) {
        state.setActiveConversationId(receipt.conversation_id)
        state.setPendingConversationLlmConfigId(null)
        state.setPendingConversationLlmModel(null)
      }
      await refresh(receipt.conversation_id)
      return true
    } catch (error) {
      if (!controller.signal.aborted) {
        if (error instanceof RuntimeError && error.status < 500) retry.current = null
        setError(error instanceof Error ? error.message : 'Message submission failed.')
      }
      return false
    } finally {
      pending.current = null
      setSending(false)
    }
  }

  async function stopGeneration() {
    if (!id || !turnId || stopping.current === turnId) return
    stopping.current = turnId
    const controller = new AbortController()
    try {
      const snapshot = await runtimeApi.snapshot(turnId, controller.signal)
      const root = snapshot.runs.find(run => run.run_id === snapshot.root_run_id)
      if (!root?.allowed_actions.includes('turn.cancel')) return
      await runtimeApi.submit({
        type: 'turn.cancel', version: 1, command_id: crypto.randomUUID(), turn_id: turnId,
        expected_revision: snapshot.revision, data: { reason: 'user_requested' },
      }, controller.signal)
      if (sessionStorage.getItem(key)?.startsWith(`${turnId}:`)) sessionStorage.removeItem(key)
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Failed to stop generation.')
    } finally {
      stopping.current = null
      await refresh(id)
    }
  }

  return {
    submit, stopGeneration: turnId ? stopGeneration : undefined, isSending: sending || !!turnId,
    liveOutput: output?.turn === turnId ? output : undefined,
  }
}