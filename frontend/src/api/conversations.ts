import apiClient from './client'
import type {
  Conversation,
  BranchSwitchResponse,
  CreateConversationPayload,
  ForkConversationResponse,
  Message,
  UpdateConversationPayload,
} from './types'

export const conversationApi = {
  list(): Promise<Conversation[]> {
    return apiClient.get('/conversations')
  },

  get(conversationId: string): Promise<Conversation> {
    return apiClient.get(`/conversations/${conversationId}`)
  },

  create(payload: CreateConversationPayload = {}): Promise<Conversation> {
    return apiClient.post('/conversations', payload)
  },

  update(conversationId: string, payload: UpdateConversationPayload): Promise<Conversation> {
    return apiClient.patch(`/conversations/${conversationId}`, payload)
  },

  archive(conversationId: string): Promise<null> {
    return apiClient.delete(`/conversations/${conversationId}`)
  },

  messages(conversationId: string): Promise<Message[]> {
    return apiClient.get(`/conversations/${conversationId}/messages`)
  },

  switchBranch(conversationId: string, messageId: string): Promise<BranchSwitchResponse> {
    return apiClient.post(`/conversations/${conversationId}/messages/${messageId}/switch`)
  },

  forkConversation(
    conversationId: string,
    messageId: string,
    title?: string | null,
  ): Promise<ForkConversationResponse> {
    return apiClient.post(`/conversations/${conversationId}/messages/${messageId}/fork`, { title })
  },
}
