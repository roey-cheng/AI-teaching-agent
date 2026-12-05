import { useEffect, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'

import { friendlyErrorMessage } from '../api/client'
import { useLanguage } from '../i18n'
import type { MessageKey } from '../i18n'
import type { AgentStage, ChatSession, LiveGeneration, MessageHistory, UserMessage } from '../types'
import { prepareScreenshot, Screenshot } from './Screenshot'
import { Icon } from './Icons'
import { Markdown } from './Markdown'
import { MessageReasoning } from './MessageReasoning'

const stageLabelKeys: Record<AgentStage, MessageKey> = {
  context_ready: 'contextReady',
  agent_running: 'agentRunning',
  thinking: 'thinking',
  answering: 'answering',
  saving: 'saving',
  memory_checking: 'memoryChecking',
  memory_saving: 'memorySaving',
  memory_saved: 'memorySaved',
  java_sandbox_executed: 'javaSandboxExecuted',
  python_sandbox_executed: 'pythonSandboxExecuted',
  memory_skipped: 'memorySkipped',
  memory_unavailable: 'memoryUnavailable',
}

type Props = {
  session: ChatSession | null
  history: MessageHistory | null
  historyLoading: boolean
  live: LiveGeneration | null
  onMenu: () => void
  onSend: (content: string, image?: string) => Promise<boolean | void>
  onRetry: (message: UserMessage) => Promise<void>
}

export function ChatPanel({ session, history, historyLoading, live, onMenu, onSend, onRetry }: Props) {
  const { language, t } = useLanguage()
  const [content, setContent] = useState('')
  const zh = language === 'zh'
  const [image, setImage] = useState('')
  const [consent, setConsent] = useState(false)
  const [imageError, setImageError] = useState('')
  const [preparing, setPreparing] = useState(false)
  const [sending, setSending] = useState(false)
  const fileInput = useRef<HTMLInputElement>(null)
  const selection = useRef(0)
  const [thinkingOpen, setThinkingOpen] = useState(true)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const bottomRef = useRef<HTMLDivElement>(null)
  const busy = Boolean(live) || Boolean(history?.is_generating)
  const hasMessages = Boolean(history?.items.length)
  const completionLabel = live?.completionStatus
    ? t(live.completionStatus === 'saved' ? 'conversationSaved' : 'syncingSavedHistory')
    : null

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: live ? 'smooth' : 'auto' })
  }, [history?.items.length, live?.answer, live?.reasoning, live?.stage])

  useEffect(() => {
    setThinkingOpen(true)
  }, [live?.attemptId])

  function clearImage() {
    selection.current++
    setImage('')
    setImageError('')
    setPreparing(false)
    setConsent(false)
  }

  async function attach(file: File) {
    clearImage()
    const id = selection.current
    setPreparing(true)
    try {
      const result = await prepareScreenshot(file)
      if (selection.current === id) setImage(result)
    } catch {
      if (selection.current === id) setImageError(zh ? '请选一张 12 MB 以内、文字清晰的 PNG、JPEG 或 WebP 图片。' : 'Choose a readable PNG, JPEG or WebP under 12 MB.')
    } finally {
      if (selection.current === id) setPreparing(false)
    }
  }

  const disabled = busy || sending || preparing
  function resizeTextarea() {
    const textarea = textareaRef.current
    if (!textarea) return
    textarea.style.height = '0px'
    textarea.style.height = `${Math.min(textarea.scrollHeight, 180)}px`
  }

  async function submit() {
    if (disabled || (!content.trim() && !image) || (image && !consent)) return
    const value = content.trim() ? content : (zh ? '请帮我看一下这张截图。' : 'Please help me understand this screenshot.')
    setSending(true)
    try {
      if (await onSend(value, image || undefined) !== false) {
        setContent('')
        clearImage()
        if (textareaRef.current) textareaRef.current.style.height = 'auto'
      }
    } finally {
      setSending(false)
    }
  }

  function keyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
      event.preventDefault()
      void submit()
    }
  }

  const showWelcome = !historyLoading && !hasMessages && !live
  const suggestions = [
    [t('explainConcept'), t('explainPrompt')],
    [t('learningPlan'), t('planPrompt')],
    [t('readCode'), t('codePrompt')],
  ]

  return (
    <main className="chat-main">
      <header className="chat-header">
        <button aria-label={t('openSidebar')} className="icon-button menu-button" onClick={onMenu} type="button"><Icon name="menu" /></button>
        <div className="chat-title"><strong>{session?.title ?? t('newConversation')}</strong><span>{t('agentLabel')}</span></div>
        <div className="model-badge"><span />{t('deepAgent')}</div>
      </header>

      <section className={`conversation ${showWelcome ? 'welcome-layout' : ''}`} aria-live="polite">
        {historyLoading && <div className="loading-history"><span className="spinner dark" />{t('loadingHistory')}</div>}

        {showWelcome && (
          <div className="welcome">
            <span className="welcome-mark"><Icon name="sparkle" /></span>
            <h1>{t('welcomeQuestion')}</h1>
            <p>{t('welcomeHint')}</p>
            <div className="suggestion-grid">
              {suggestions.map(([title, prompt]) => (
                <button key={title} onClick={() => void onSend(prompt)} type="button">
                  <strong>{title}</strong><span>{prompt}</span><Icon name="chevron" />
                </button>
              ))}
            </div>
          </div>
        )}

        {!historyLoading && history?.items.map((message) => message.role === 'USER' ? (
          <div className="message-row user-row" key={message.message_id}>
            <div className="user-message">{message.has_image && <Screenshot zh={zh} src={`/api/v1/chat/sessions/${history.session_id}/messages/${message.message_id}/image`} />}{message.content}</div>
            {message.generation.status === 'FAILED' && (
              <div className="generation-failure">
                <span>{message.generation.error
                  ? friendlyErrorMessage(message.generation.error.code, message.generation.error.message, language)
                  : t('genericFailure')}</span>
                {message.generation.can_retry && (
                  <button disabled={busy} onClick={() => void onRetry(message)} type="button"><Icon name="retry" />{t('retryAnswer')}</button>
                )}
              </div>
            )}
            {message.generation.status === 'RUNNING' && !live && <div className="generation-running"><span className="typing-dot" /><span className="typing-dot" /><span className="typing-dot" />{t('stillRunning')}</div>}
          </div>
        ) : (
          <div className="message-row assistant-row" key={message.message_id}>
            <span className="assistant-avatar"><Icon name="sparkle" /></span>
            <div className="historical-content">
              <MessageReasoning sessionId={history.session_id} messageId={message.message_id} />
              <div className="assistant-message"><Markdown>{message.content}</Markdown></div>
            </div>
          </div>
        ))}

        {live?.mode === 'send' && <div className="message-row user-row"><div className="user-message">{live.userImage && <Screenshot zh={zh} src={live.userImage} />}{live.userContent}</div></div>}

        {live && (
          <div className="message-row assistant-row live-row">
            <span className="assistant-avatar"><Icon name="sparkle" /></span>
            <div className="live-content">
              <div className="agent-status"><span className="pulse-dot" />{completionLabel
                ?? (live.stage ? t(stageLabelKeys[live.stage]) : t('receiving'))}</div>
              {live.reasoning && (
                <div className="thinking-card">
                  <button aria-expanded={thinkingOpen} onClick={() => setThinkingOpen((open) => !open)} type="button">
                    <span><Icon name="brain" />{t('modelReasoning')}</span><Icon className={thinkingOpen ? 'rotate' : ''} name="chevron" />
                  </button>
                  {thinkingOpen && <div className="thinking-text">{live.reasoning}</div>}
                </div>
              )}
              {!!live.intermediateAssistantMessages?.length && <details className="thinking-card">
                <summary>{t('intermediateAssistantMessages')}</summary>
                {live.intermediateAssistantMessages.map((message, index) => <div key={index}><Markdown>{message}</Markdown></div>)}
              </details>}
              {live.answer ? <div className="assistant-message"><Markdown>{live.answer}</Markdown>{!live.completionStatus && <span className="stream-caret" />}</div> : !live.error && <div className="answer-placeholder"><i /><i /><i /></div>}
              {live.error && <div className="stream-error">{friendlyErrorMessage(live.error.code, live.error.message, language)}</div>}
            </div>
          </div>
        )}
        <div ref={bottomRef} />
      </section>

      <footer className="composer-area">
        {image && !busy && <>
          <div className="screenshot-draft"><Screenshot src={image} zh={zh} /><button type="button" onClick={clearImage}>{zh ? '移除图片' : 'Remove image'}</button></div>
          <label className="screenshot-consent"><input type="checkbox" checked={consent} onChange={e => setConsent(e.target.checked)} /> {zh ? '允许将截图保存到本对话，并交给 DeepSeek 看图，供本次提问及后续追问使用。' : 'Save this screenshot in this chat and let DeepSeek read it for this question and follow-ups.'}</label>
        </>}
        {imageError && <div role="alert">{imageError}</div>}
        {preparing && <div role="status">{zh ? '正在准备图片…' : 'Preparing image…'}</div>}
        <div className={`composer ${busy ? 'busy' : ''}`}>
          <input ref={fileInput} hidden type="file" accept="image/png,image/jpeg,image/webp" onChange={e => {
            const file = e.target.files?.[0]
            if (file) void attach(file)
            e.target.value = ''
          }} />
          <button className="icon-button" type="button" disabled={disabled} aria-label={zh ? '添加图片' : 'Attach image'} title={zh ? '添加图片，也可直接粘贴截图' : 'Attach image or paste a screenshot'} onClick={() => fileInput.current?.click()}><Icon name="image" /></button>
          <textarea
            onPaste={e => {
              const file = Array.from(e.clipboardData.files).find(item => item.type.startsWith('image/'))
              if (file) { e.preventDefault(); void attach(file) }
            }}
            aria-label={t('sendPlaceholder')}
            disabled={busy || sending}
            maxLength={20000}
            onChange={(event) => { setContent(event.target.value); resizeTextarea() }}
            onKeyDown={keyDown}
            placeholder={completionLabel ?? (busy ? t('generating') : t('sendPlaceholder'))}
            ref={textareaRef}
            rows={1}
            value={content}
          />
          <button aria-label={t('sendMessage')} className="send-button" disabled={disabled || (!content.trim() && !image) || (!!image && !consent)} onClick={() => void submit()} type="button"><Icon name="send" /></button>
        </div>
        <p>{t('composerHint')}</p>
      </footer>
    </main>
  )
}
