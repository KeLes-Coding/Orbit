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
  const turnId = enabled ? current?.turn_id : undefined
  const lastObserved = useRef<string | undefined>(undefined)

  useEffect(() => {
    if (!enabled || !id || !active.data) return
    if (lastObserved.current === id && !turnId) {
      void cache.invalidateQueries({ queryKey: ['messages', id] })
      void cache.invalidateQueries({ queryKey: ['conversations'] })
    }
    lastObserved.current = turnId ? id : undefined
  }, [enabled, id, active.data, turnId, cache])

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
      try {
        for await (const item of watchTurn(target, signal)) {
          if (signal.aborted) return
          const closed = 'type' in item ? item.type === 'turn.closed'
            : ['completed', 'failed', 'cancelled'].includes(item.status)
          if (closed && sessionStorage.getItem(key)?.startsWith(`${target}:`)) sessionStorage.removeItem(key)
          if (!('type' in item) || item.type === 'message.finalized' || item.type === 'turn.closed'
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

  return { submit, stopGeneration: turnId ? stopGeneration : undefined, isSending: sending || !!turnId }
}