import { memo, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { courseGet, coursePaths, coursePost } from '../api/coursework'
import type { Outcome, Problem, Submission } from '../api/coursework'
import { userFacingError } from '../api/client'
import { useLanguage } from '../i18n'
import { useCourseResource, useCourseText } from './courseResource'

function useStatusText() {
  const tr = useCourseText()
  const labels: Record<string,string> = {
    passed: tr('通过', 'Passed'), failed: tr('未通过', 'Failed'), pending: tr('待判题', 'Pending'),
    compile_error: tr('编译错误', 'Compilation error'),
    runtime_error: tr('运行出错', 'Runtime error'), timeout: tr('运行超时', 'Timed out'), error: tr('判题服务出错', 'Grading error'),
  }
  return (value: string) => labels[value] ?? value
}

export function OutcomeSummary({ outcome }: { outcome: Outcome }) {
  const statusText = useStatusText()
  const tr = useCourseText()
  const graded = ['passed', 'failed'].includes(outcome.status)
  const shownTotal = outcome.public_results.length
  const otherTotal = outcome.total - shownTotal
  const shownPassed = outcome.public_results.filter(result => result.status === 'passed').length
  return <span className={'course-score ' + (outcome.status === 'passed' ? 'passed' : '')}>
    {statusText(outcome.status)}{graded && <> · {tr('通过用例', 'Tests passed')} {outcome.passed}/{outcome.total}
      {otherTotal > 0 && <span className="course-test-breakdown">
        {tr('已显示的测试', 'Shown tests')} {shownPassed}/{shownTotal} · {tr('其余测试', 'Other tests')} {outcome.passed - shownPassed}/{otherTotal}
      </span>}
    </>}
  </span>
}

const Editor = memo(function Editor({ html, initialCode }: { html: string; initialCode: string }) {
  const container = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => {
    const textarea = container.current?.querySelector('textarea')
    if (textarea) textarea.value = initialCode
  }, [html, initialCode])
  return <div ref={container} dangerouslySetInnerHTML={{ __html: html }} />
})

export function SubmissionHistory({ submissions }: { submissions: Submission[] }) {
  const tr = useCourseText()
  return submissions.length ? <div>{submissions.map(s => <details key={s.id} className="course-record"><summary>
    <time dateTime={s.created_at}>{new Date(s.created_at).toLocaleString()}</time> · <OutcomeSummary outcome={s} />
  </summary><h4>{tr('提交代码', 'Submitted code')}</h4><pre>{s.code}</pre><div dangerouslySetInnerHTML={{ __html: s.feedback_html }} /></details>)}</div> : <p>{tr('暂无提交记录。','No submissions yet.')}</p>
}

export function CourseProblem({ aid, problem, userId, onChat }: { aid: number; problem: Problem; userId: string; onChat: (id: string) => Promise<void> }) {
  const tr = useCourseText()
  const { language } = useLanguage()
  const kind = problem.answer_kind ?? 'program'
  const programKey = `mentor:coursework:${userId}:${aid}:${problem.id}`
  const draftKey = kind === 'program' ? programKey : programKey + ':' + kind
  const [previous] = useState(() => {
    try { return kind === 'program' ? null : sessionStorage.getItem(programKey) } catch { return null }
  })
  const [initialCode] = useState(() => { try { return sessionStorage.getItem(draftKey) ?? problem.starter_code } catch { return problem.starter_code } })
  const [code, setCode] = useState(initialCode)
  const view = '?view_language=' + language
  const path = coursePaths.problem(aid, problem.id)
  const [version, refresh] = useState(0)
  const history = useCourseResource<{ submissions: Submission[] }>(path + '/submissions' + view, version)
  const [outcome, setOutcome] = useState<Outcome | null>(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  const [requestKey, setRequestKey] = useState('')
  const [queued, setQueued] = useState(false)
  useEffect(() => {
    if (!requestKey) return
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function check() {
      try {
        const { status } = await courseGet<{ status: string }>('/queue/' + requestKey, controller.signal)
        if (controller.signal.aborted) return
        setQueued(status === 'queued')
        if (status === 'running') return
      } catch {
        // The original POST owns the result even if a status check fails.
      }
      if (!controller.signal.aborted) timer = setTimeout(check, 1000)
    }
    timer = setTimeout(check, 350)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [requestKey])

  async function act(action: 'run' | 'submit' | 'chat') {
    if (busy) return
    setError('')
    setBusy(action)
    try {
      if (action === 'chat') {
        const response = await coursePost<{ session_id: string }>(path + '/chat', { code })
        await onChat(String(response.session_id))
      } else {
        setOutcome(null)
        const key = crypto.randomUUID()
        setRequestKey(key)
        setOutcome(await coursePost<Outcome>(path + '/' + action + view, { code, request_key: key }))
      }
    } catch (err) { setError(userFacingError(err, language)) }
    finally {
      if (action === 'submit') refresh(v => v + 1)
      setRequestKey('')
      setQueued(false)
      setBusy('')
    }
  }

  return <>{previous && <details className="course-record"><summary>{tr('查看此前完整程序的草稿', 'View previous full-program draft')}</summary><pre>{previous}</pre></details>}
    <fieldset disabled={!!busy} className="course-fields course-answer" onInput={e => {
      if (!(e.target instanceof HTMLTextAreaElement)) return
      setCode(e.target.value)
      try { sessionStorage.setItem(draftKey, e.target.value) } catch { /* Keep editing if storage is unavailable. */ }
      setOutcome(null)
    }}><Editor html={problem.editor_html} initialCode={initialCode} /></fieldset>
    <p className="course-grading-note">{tr('预检运行教师选定的用例。提交后运行全部用例。', 'Precheck runs the selected tests. Submit runs every test.')}</p>
    <div className="course-actions">
      <button className="lab-open" disabled={!!busy || !code.trim()} onClick={() => void act('run')}>{tr('运行预检','Run precheck')}</button>
      <button className="primary-button" disabled={!!busy || !code.trim()} onClick={() => void act('submit')}>{tr('提交判题', 'Submit for grading')}</button>
      <button className="lab-open" disabled={!!busy} onClick={() => void act('chat')}>{tr('向 AI 提问', 'Ask AI')}</button>
    </div>
    {busy && <p role="status">{busy === 'chat' ? tr('正在打开对话…','Opening conversation…') : queued ? tr('正在等待沙箱…','Waiting for a sandbox…') : tr('正在判题…','Running tests…')}</p>}
    {error && <p role="alert" className="form-error">{error}</p>}
    {outcome && <div className="course-result" role="status"><OutcomeSummary outcome={outcome} />
      <div dangerouslySetInnerHTML={{ __html: outcome.feedback_html }} /></div>}
    <h3>{tr('提交记录', 'Submissions')}</h3>{history.data ? <SubmissionHistory submissions={history.data.submissions} /> : history.feedback}</>
}
