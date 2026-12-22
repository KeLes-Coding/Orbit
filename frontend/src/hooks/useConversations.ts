import { useCallback, useMemo, useState } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { conversationApi } from '@/api/conversations'
import { fileApi } from '@/api/files'
import { useOrbitStore } from '@/stores/useOrbitStore'
import type { Conversation, Message, ReasoningOptions } from '@/api/types'
import type { PendingFile } from '@/components/chat/FilePreviewItem'
import { useRuntimeChat } from './useRuntimeChat'

interface UseConversationsOptions {
  enableStreamResume?: boolean
}

function normalizeMessage(message: Message) {
  return {
    ...message,
    content: message.content || '',
    reasoning_content: message.reasoning_content || '',
    paragraphs: (message.content || '').split(/\n{2,}/).filter(Boolean),
  }
}

export function useConversations(hasUser: boolean, options: UseConversationsOptions = {}) {
  const { enableStreamResume = true } = options
  const activeConversationId = useOrbitStore(state => state.activeConversationId)
  const pendingConversationLlmConfigId = useOrbitStore(state => state.pendingConversationLlmConfigId)
  const pendingConversationLlmModel = useOrbitStore(state => state.pendingConversationLlmModel)
  const draft = useOrbitStore(state => state.draft)
  const setActiveConversationId = useOrbitStore(state => state.setActiveConversationId)
  const setPendingConversationLlmConfigId = useOrbitStore(state => state.setPendingConversationLlmConfigId)
  const setPendingConversationLlmModel = useOrbitStore(state => state.setPendingConversationLlmModel)
  const setErrorMessage = useOrbitStore(state => state.setErrorMessage)
  const setActiveView = useOrbitStore(state => state.setActiveView)
  const clearConversationCompletionNotice = useOrbitStore(state => state.clearConversationCompletionNotice)
  const queryClient = useQueryClient()
  const [pendingFiles, setPendingFiles] = useState<PendingFile[]>([])
  const [isUploadingFiles, setIsUploadingFiles] = useState(false)

  const conversationsQuery = useQuery({
    queryKey: ['conversations'], queryFn: conversationApi.list, enabled: hasUser,
  })
  const messagesQuery = useQuery({
    queryKey: ['messages', activeConversationId],
    queryFn: () => conversationApi.messages(activeConversationId!),
    enabled: hasUser && !!activeConversationId && enableStreamResume,
    refetchInterval: query => query.state.data?.some(message =>
      message.provider === 'deepseek' && message.status === 'streaming' && !message.content
      && message.response_metadata?.thinking_started_at,
    ) ? 600 : false,
  })
  const conversations = conversationsQuery.data || []
  const path = useMemo(() => (messagesQuery.data ?? []).map(normalizeMessage), [messagesQuery.data])
  const sortedConversations = useMemo(() => [...conversations].sort(
    (left, right) => new Date(right.updated_at).getTime() - new Date(left.updated_at).getTime(),
  ), [conversations])
  const activeConversation = conversations.find(item => item.id === activeConversationId)
  const { submit, stopGeneration, isSending, liveOutput } = useRuntimeChat(
    hasUser && enableStreamResume, activeConversation, path,
  )
  const messages = useMemo(() => liveOutput ? path.map(message => {
    if (message.id !== liveOutput.message || message.status !== 'streaming') return message
    const metadata = { ...message.response_metadata }
    const saved = metadata.reasoning_summary
    if (typeof saved !== 'string' || liveOutput.summary.startsWith(saved)) metadata.reasoning_summary = liveOutput.summary
    if (typeof metadata.thinking_started_at === 'string' && liveOutput.firstContentAt && metadata.thinking_ms == null) {
      metadata.thinking_ms = Math.max(0, Date.parse(liveOutput.firstContentAt) - Date.parse(metadata.thinking_started_at))
    }
    return {
      ...message, response_metadata: metadata,
      content: liveOutput.content.startsWith(message.content ?? '') ? liveOutput.content : message.content,
    }
  }) : path, [path, liveOutput])

  const selectConversation = useCallback((conversationId: string) => {
    setActiveView('chat')
    setActiveConversationId(conversationId)
    setPendingConversationLlmConfigId(null)
    setPendingConversationLlmModel(null)
    clearConversationCompletionNotice(conversationId)
    setErrorMessage('')
  }, [clearConversationCompletionNotice, setActiveView, setActiveConversationId,
    setPendingConversationLlmConfigId, setPendingConversationLlmModel, setErrorMessage])

  function addFiles(files: File[]) {
    setPendingFiles(previous => [...previous, ...files.map(file => ({
      file, status: 'pending' as const,
      preview: file.type.startsWith('image/') ? URL.createObjectURL(file) : undefined,
    }))])
  }

  function removeFile(index: number) {
    const removed = pendingFiles[index]
    if (removed?.preview) URL.revokeObjectURL(removed.preview)
    setPendingFiles(previous => previous.filter(item => item !== removed))
  }

  async function uploadPendingFiles() {
    const ids: string[] = []
    if (!pendingFiles.length) return ids
    setIsUploadingFiles(true)
    try {
      for (const item of pendingFiles) {
        const update = (fields: Partial<PendingFile>) => setPendingFiles(previous => previous.map(
          entry => entry.file === item.file ? { ...entry, ...fields } : entry,
        ))
        if (item.serverFile) {
          ids.push(item.serverFile.id)
          continue
        }
        update({ status: 'uploading' })
        try {
          const serverFile = await fileApi.uploadPending(item.file)
          ids.push(serverFile.id)
          update({ status: 'ready', serverFile })
        } catch (error) {
          update({ status: 'error', error: error instanceof Error ? error.message : 'Upload failed' })
          throw error
        }
      }
      return [...new Set(ids)]
    } finally {
      setIsUploadingFiles(false)
    }
  }

  const leaf = messages[messages.length - 1]

  function anchor() {
    if (!activeConversation || !activeConversation.path_revision || !messagesQuery.isSuccess
      || (activeConversation.active_leaf_message_id ?? null) !== (leaf?.id ?? null)) {
      throw new Error('Conversation changed. Refresh before sending.')
    }
    return { conversation_id: activeConversation.id, expected_path_revision: activeConversation.path_revision }
  }

  async function sendMessage(configId?: string | null, model?: string | null, thinking?: ReasoningOptions) {
    const content = draft.trim()
    if ((!content && !pendingFiles.length) || isUploadingFiles || isSending) return
    if (!hasUser) return setErrorMessage('Sign in before sending messages.')
    const accepted = await submit(async () => {
      const path = activeConversationId ? anchor() : null
      if (path && leaf && (leaf.role !== 'assistant' || leaf.status === 'streaming')) {
        throw new Error('Select a finished assistant reply first.')
      }
      const question = {
        content, llm_config_id: configId ?? pendingConversationLlmConfigId,
        ...thinking, model: model ?? pendingConversationLlmModel, file_ids: await uploadPendingFiles(),
      }
      return path ? { ...question, ...path, operation: 'send', parent_message_id: leaf?.id ?? null }
        : { ...question, operation: 'new', chat_mode: 'chat' }
    })
    if (!accepted) return
    const state = useOrbitStore.getState()
    if (state.draft === draft) state.setDraft('')
    const sent = new Set(pendingFiles.map(item => item.file))
    for (const item of pendingFiles) if (item.preview) URL.revokeObjectURL(item.preview)
    setPendingFiles(previous => previous.filter(item => !sent.has(item.file)))
  }

  async function regenerateAssistant(messageId: string, configId?: string | null, model?: string | null, thinking?: ReasoningOptions) {
    await submit(async () => ({
      ...anchor(), ...thinking, operation: 'regenerate', source_message_id: messageId, llm_config_id: configId, model,
    }))
  }

  async function editUserMessage(messageId: string, content: string, configId?: string | null, model?: string | null, thinking?: ReasoningOptions) {
    await submit(async () => ({
      ...anchor(), ...thinking, operation: 'edit', source_message_id: messageId, content, llm_config_id: configId, model,
    }))
  }

  async function switchBranch(messageId: string) {
    if (!activeConversationId) return
    try {
      const key = ['messages', activeConversationId]
      const response = await conversationApi.switchBranch(activeConversationId, messageId)
      await queryClient.cancelQueries({ queryKey: key })
      queryClient.setQueryData<Message[]>(key, response.messages)
      queryClient.setQueryData<Conversation[]>(['conversations'], (old = []) => old.map(item =>
        item.id === activeConversationId ? { ...item, active_leaf_message_id: response.active_leaf_message_id,
          path_revision: response.path_revision } : item,
      ))
      if (useOrbitStore.getState().activeConversationId === activeConversationId) {
        setPendingConversationLlmConfigId(null)
        setPendingConversationLlmModel(null)
      }
      await queryClient.invalidateQueries({ queryKey: ['runtime', activeConversationId] })
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : 'Failed to switch branch.')
    }
  }

  async function forkConversation(messageId: string, title?: string | null) {
    if (!activeConversationId) return null
    try {
      const response = await conversationApi.forkConversation(activeConversationId, messageId, title)
      queryClient.setQueryData<Conversation[]>(['conversations'], (old = []) => [
        response.conversation, ...old.filter(item => item.id !== response.conversation.id),
      ])
      queryClient.setQueryData(['messages', response.conversation.id], response.messages)
      selectConversation(response.conversation.id)
      void queryClient.invalidateQueries({ queryKey: ['conversations'] })
      return response.conversation.id
    } catch (error) {
      setErrorMessage(error instanceof Error ? error.message : 'Failed to fork conversation.')
      return null
    }
  }

  const update = useMutation({
    mutationFn: ({ id, ...fields }: { id: string; title?: string; llm_config_id?: string }) =>
      conversationApi.update(id, fields),
    onSuccess: updated => {
      queryClient.setQueryData<Conversation[]>(['conversations'], (old = []) =>
        old.map(item => item.id === updated.id ? { ...item, ...updated } : item),
      )
    },
    onError: error => setErrorMessage(error.message),
  })
  const archive = useMutation({
    mutationFn: conversationApi.archive,
    onSuccess: (_data, id) => {
      queryClient.setQueryData<Conversation[]>(['conversations'], (old = []) => old.filter(item => item.id !== id))
      if (useOrbitStore.getState().activeConversationId === id) setActiveConversationId(null)
      queryClient.removeQueries({ queryKey: ['runtime', id] })
      queryClient.removeQueries({ queryKey: ['messages', id] })
    },
    onError: error => setErrorMessage(error.message),
  })

  return {
    conversations, sortedConversations, activeConversation, activeConversationId,
    pendingConversationLlmConfigId, pendingConversationLlmModel, messages,
    isLoadingMessages: !messages.length && (messagesQuery.isLoading || messagesQuery.isFetching),
    isSending, pendingFiles, isUploadingFiles, addFiles, removeFile,
    formatConversationTitle: (conversation: Conversation) => conversation.title || 'Untitled chat',
    selectConversation,
    createNewThread: () => {
      if (!hasUser) return setErrorMessage('Sign in before creating a conversation.')
      setActiveView('chat')
      setActiveConversationId(null)
      setPendingConversationLlmConfigId(null)
      setPendingConversationLlmModel(null)
      setPendingFiles([])
      setErrorMessage('')
    },
    sendMessage, regenerateAssistant, editUserMessage, switchBranch, forkConversation, stopGeneration,
    renameConversation: (id: string, title: string) => update.mutate({ id, title }),
    archiveConversation: (id: string) => archive.mutate(id),
    switchConversationLlm: (id: string, configId: string) => update.mutateAsync({ id, llm_config_id: configId }),
    selectPendingConversationLlm: (configId: string, model?: string | null) => {
      setPendingConversationLlmConfigId(configId)
      setPendingConversationLlmModel(model ?? null)
    },
  }
}