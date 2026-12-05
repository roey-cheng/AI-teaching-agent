export type User = {
  user_id: string
  email: string
  display_name: string
}

export type ChatSession = {
  session_id: string
  title: string
  created_at: string
  updated_at: string
  last_activity_at: string
}

export type GenerationError = {
  code: string
  message: string
}

export type Generation = {
  attempt_id: string
  status: 'RUNNING' | 'SUCCEEDED' | 'FAILED'
  assistant_message_id: string | null
  error: GenerationError | null
  can_retry: boolean
}

export type UserMessage = {
  message_id: string
  role: 'USER'
  has_image?: boolean
  content: string
  in_reply_to_message_id: null
  created_at: string
  generation: Generation
}

export type AssistantMessage = {
  message_id: string
  role: 'ASSISTANT'
  content: string
  in_reply_to_message_id: string
  created_at: string
}

export type Message = UserMessage | AssistantMessage

export type MessageReasoning = {
  message_id: string
  available: boolean
  steps: { step: number; text: string }[]
}

export type MessageHistory = {
  session_id: string
  is_generating: boolean
  items: Message[]
}

export type MemoryType =
  | 'LEARNING_PREFERENCE'
  | 'LEARNING_GOAL'
  | 'PROGRAMMING_BACKGROUND'

export type Memory = {
  memory_id: string
  memory_type: MemoryType
  summary: string
  updated_at: string
}

export type DuplicateMessageResponse = {
  duplicate: true
  session_id: string
  user_message_id: string
  attempt_id: string
  status: Generation['status']
  assistant_message_id: string | null
}

export type AgentStage =
  | 'context_ready'
  | 'agent_running'
  | 'thinking'
  | 'answering'
  | 'saving'
  | 'memory_checking'
  | 'memory_saving'
  | 'memory_saved'
  | 'python_sandbox_executed'
  | 'java_sandbox_executed'
  | 'memory_skipped'
  | 'memory_unavailable'

export type StreamEvent =
  | { type: 'model_step'; data: { attempt_id: string; step: number; phase: 'start' | 'tool' | 'final' } }
  | { type: 'message_start'; data: { session_id: string; user_message_id: string; attempt_id: string } }
  | { type: 'agent_progress'; data: { attempt_id: string; stage: AgentStage } }
  | { type: 'reasoning_delta'; data: { attempt_id: string; text: string } }
  | { type: 'message_delta'; data: { attempt_id: string; text: string } }
  | { type: 'message_done'; data: { attempt_id: string; assistant_message: AssistantMessage } }
  | {
      type: 'message_error'
      data: { attempt_id: string; error: GenerationError & { request_id: string } }
    }

export type LiveGeneration = {
  sessionId: string
  mode: 'send' | 'retry'
  userContent: string
  userImage?: string
  attemptId: string | null
  stage: AgentStage | null
  // Frontend-only state after the server confirms persistence; not an SSE stage.
  completionStatus: 'saved' | 'syncing_history' | null
  reasoning: string
  answer: string
  intermediateAssistantMessages?: string[]
  error: GenerationError | null
}
