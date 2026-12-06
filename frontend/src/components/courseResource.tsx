import { useEffect, useState } from 'react'
import { courseGet } from '../api/coursework'
import { userFacingError } from '../api/client'
import { useLanguage } from '../i18n'

export function useCourseText() {
  const { language } = useLanguage()
  return (zh: string, en: string) => language === 'zh' ? zh : en
}

export function useCourseResource<T>(path: string, version = 0) {
  const { language } = useLanguage()
  const [attempt, retry] = useState(0)
  const key = `${path}:${version}:${attempt}`
  const [state, setState] = useState<{ key: string; data?: T; error?: unknown }>()
  useEffect(() => {
    const controller = new AbortController()
    courseGet<T>(path, controller.signal)
      .then(data => { if (!controller.signal.aborted) setState({ key, data }) })
      .catch(error => { if (!controller.signal.aborted) setState({ key, error }) })
    return () => controller.abort()
  }, [path, key])
  const current = state?.key === key ? state : undefined
  const error = current?.error
  const feedback = error
    ? <div role="alert" className="form-error">{userFacingError(error, language)} <button className="lab-open" onClick={() => retry(attempt + 1)}>{language === 'zh' ? '重试' : 'Retry'}</button></div>
    : <p role="status">{language === 'zh' ? '正在加载…' : 'Loading…'}</p>
  return { data: current?.data, feedback }
}
