import { useCallback, useEffect, useMemo, useState } from 'react'

import { accountApi, ApiError, sessionApi, streamChat, userFacingError } from './api/client'
import { AuthScreen } from './components/AuthScreen'
import { Coursework } from './components/Coursework'
import { ChatPanel } from './components/ChatPanel'
import { Icon } from './components/Icons'
import { MemoryDrawer } from './components/MemoryDrawer'
import { Sidebar } from './components/Sidebar'
import { useLanguage } from './i18n'
import { applyGenerationEvent } from './liveGeneration'
import type { ChatSession, LiveGeneration, MessageHistory, StreamEvent, User, UserMessage } from './types'

type AuthState =
  | { kind: 'checking' }
  | { kind: 'guest' }
  | { kind: 'authenticated'; user: User }
  | { kind: 'unavailable'; error: unknown }

export default function App() {
  const { language, t } = useLanguage()
  const [auth, setAuth] = useState<AuthState>({ kind: 'checking' })
  const [sessions, setSessions] = useState<ChatSession[]>([])
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null)
  const [history, setHistory] = useState<MessageHistory | null>(null)
  const [historyLoading, setHistoryLoading] = useState(false)
  const [live, setLive] = useState<LiveGeneration | null>(null)
  const [sidebarOpen, setSidebarOpen] = useState(false)
  const [memoryOpen, setMemoryOpen] = useState(false)
  const [courseworkOpen, setCourseworkOpen] = useState(true)
  const [toast, setToast] = useState('')

  const user = auth.kind === 'authenticated' ? auth.user : null
  const activeSession = useMemo(
    () => sessions.find((session) => session.session_id === activeSessionId) ?? null,
    [activeSessionId, sessions],
  )

  const checkAuthentication = useCallback(async () => {
    setAuth({ kind: 'checking' })
    try {
      setAuth({ kind: 'authenticated', user: await accountApi.me() })
    } catch (error) {
      if (error instanceof ApiError && error.status === 401) setAuth({ kind: 'guest' })
      else setAuth({ kind: 'unavailable', error })
    }
  }, [])

  useEffect(() => { void checkAuthentication() }, [checkAuthentication])

  useEffect(() => {
    function authenticationExpired() {
      setAuth({ kind: 'guest' })
      setCourseworkOpen(true)
      setMemoryOpen(false)
      setSidebarOpen(false)
      setSessions([])
      setActiveSessionId(null)
      setHistory(null)
      setLive(null)
    }
    window.addEventListener('mentor:authentication-expired', authenticationExpired)
    return () => window.removeEventListener('mentor:authentication-expired', authenticationExpired)
  }, [])

  const refreshSessions = useCallback(async (preferredId?: string) => {
    const nextSessions = await sessionApi.list()
    setSessions(nextSessions)
    setActiveSessionId((current) => {
      if (preferredId && nextSessions.some((item) => item.session_id === preferredId)) return preferredId
      if (current && nextSessions.some((item) => item.session_id === current)) return current
      return nextSessions[0]?.session_id ?? null
    })
    return nextSessions
  }, [])

  useEffect(() => {
    if (!user) return
    refreshSessions().catch((error) => setToast(userFacingError(error, language)))
  }, [language, refreshSessions, user])

  const refreshHistory = useCallback(async (sessionId: string) => {
    const nextHistory = await sessionApi.history(sessionId)
    setHistory((current) => activeSessionId === sessionId || current?.session_id === sessionId ? nextHistory : current)
    return nextHistory
  }, [activeSessionId])

  useEffect(() => {
    if (!activeSessionId) {
      setHistory(null)
      return
    }
    let active = true
    setHistoryLoading(true)
    setHistory(null)
    sessionApi.history(activeSessionId)
      .then((result) => { if (active) setHistory(result) })
      .catch((error) => { if (active) setToast(userFacingError(error, language)) })
      .finally(() => { if (active) setHistoryLoading(false) })
    return () => { active = false }
  }, [activeSessionId, language])

  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(() => setToast(''), 5000)
    return () => window.clearTimeout(timer)
  }, [toast])

  async function createSession(): Promise<ChatSession | null> {
    if (live) return null
    try {
      const created = await sessionApi.create()
      setSessions((current) => [created, ...current])
      setActiveSessionId(created.session_id)
      setHistory({ session_id: created.session_id, is_generating: false, items: [] })
      setSidebarOpen(false)
      return created
    } catch (error) {
      setToast(userFacingError(error, language))
      return null
    }
  }

  async function renameSession(sessionId: string, title: string) {
    try {
      const renamed = await sessionApi.rename(sessionId, title)
      setSessions((current) => current.map((session) => session.session_id === sessionId ? renamed : session))
    } catch (error) {
      setToast(userFacingError(error, language))
    }
  }

  function applyStreamEvent(event: StreamEvent) {
    if (event.type === 'agent_progress' && event.data.stage === 'memory_saved') {
      // 记忆是否写入以后端事件为准，不让回答模型自己猜测或充当成功回执。
      setToast(t('memorySaved'))
    }
    if (event.type === 'agent_progress' && event.data.stage === 'memory_unavailable') {
      setToast(t('memoryUnavailable'))
    }
    setLive((current) => current ? applyGenerationEvent(current, event) : current)
  }

  async function runGeneration(sessionId: string, mode: 'send' | 'retry', content: string, path: string, body: unknown, userImage?: string) {
    let terminalEvent = false
    let accepted = false
    setLive({ sessionId, mode, userContent: content, userImage, attemptId: null, stage: null, completionStatus: null, reasoning: '', answer: '', error: null })
    try {
      const duplicate = await streamChat(path, body, (event) => {
        if (event.type === 'message_done' || event.type === 'message_error') terminalEvent = true
        accepted = true
        applyStreamEvent(event)
      })
      accepted ||= Boolean(duplicate)
      if (!duplicate && !terminalEvent) setToast(t('streamEnded'))
    } catch (error) {
      setToast(userFacingError(error, language))
    } finally {
      setLive((current) => current?.completionStatus === 'saved'
        ? { ...current, completionStatus: 'syncing_history' } : current)
      try {
        await Promise.all([refreshHistory(sessionId), refreshSessions(sessionId)])
      } catch (error) {
        setToast(userFacingError(error, language))
      }
      setLive(null)
    }
    return accepted
  }

  async function sendMessage(content: string, image?: string) {
    const session = activeSession ?? await createSession()
    if (!session) return false
    return runGeneration(session.session_id, 'send', content, `/api/v1/chat/sessions/${session.session_id}/messages`, {
      client_message_key: crypto.randomUUID(), content,
      ...(image && { image_base64: image.split(',')[1], vision_consent: true }),
    }, image)
  }

  async function retryMessage(message: UserMessage) {
    if (!activeSessionId) return
    await runGeneration(
      activeSessionId,
      'retry',
      message.content,
      `/api/v1/chat/sessions/${activeSessionId}/messages/${message.message_id}/retry`,
      { failed_attempt_id: message.generation.attempt_id },
    )
  }

  async function logout() {
    try {
      await accountApi.logout()
    } catch (error) {
      setToast(userFacingError(error, language))
    } finally {
      setAuth({ kind: 'guest' })
      setCourseworkOpen(true)
      setMemoryOpen(false)
      setSidebarOpen(false)
      setSessions([])
      setActiveSessionId(null)
      setHistory(null)
    }
  }

  if (auth.kind === 'checking') {
    return <main className="boot-screen"><span className="brand-mark"><Icon name="sparkle" /></span><div className="boot-line" /></main>
  }

  if (auth.kind === 'unavailable') {
    return <main className="error-screen"><span className="brand-mark"><Icon name="sparkle" /></span><h1>{t('backendUnavailable')}</h1><p>{userFacingError(auth.error, language)}</p><button className="primary-button" onClick={() => void checkAuthentication()} type="button">{t('reconnect')}</button></main>
  }

  if (auth.kind === 'guest') {
    return <AuthScreen onAuthenticated={(authenticatedUser) => setAuth({ kind: 'authenticated', user: authenticatedUser })} />
  }

  return (
    <div className="app-shell">
      <Sidebar
        activeSessionId={courseworkOpen ? null : activeSessionId}
        disabled={Boolean(live)}
        onClose={() => setSidebarOpen(false)}
        courseworkOpen={courseworkOpen}
        onCoursework={() => { setCourseworkOpen(true); setSidebarOpen(false) }}
        onAssistant={() => { setCourseworkOpen(false); setSidebarOpen(false) }}
        onCreate={() => { void createSession() }}
        onLogout={() => void logout()}
        onMemory={() => { setMemoryOpen(true); setSidebarOpen(false) }}
        onRename={renameSession}
        onSelect={(sessionId) => { setCourseworkOpen(false); setActiveSessionId(sessionId); setSidebarOpen(false) }}
        open={sidebarOpen}
        sessions={sessions}
        user={auth.user}
      />
      <div className="course-shell" hidden={!courseworkOpen}>
        <Coursework key={auth.user.user_id} userId={auth.user.user_id} onMenu={() => setSidebarOpen(true)}
          onChat={async id => {
            await refreshSessions(id)
            if (id === activeSessionId) await refreshHistory(id)
            setCourseworkOpen(false)
          }} />
      </div>
      <div className="course-shell" hidden={courseworkOpen}><ChatPanel key={activeSession?.session_id ?? "new"} history={history} historyLoading={historyLoading} live={live} onMenu={() => setSidebarOpen(true)} onRetry={retryMessage} onSend={sendMessage} session={activeSession} /></div>
      <MemoryDrawer onClose={() => setMemoryOpen(false)} open={memoryOpen} />
      {toast && <div className="toast" role="status"><span>{toast}</span><button aria-label={t('closeNotice')} onClick={() => setToast('')} type="button"><Icon name="close" /></button></div>}
    </div>
  )
}
