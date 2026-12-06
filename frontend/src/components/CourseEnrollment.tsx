import { useState } from 'react'
import type { FormEvent } from 'react'

import { userFacingError } from '../api/client'
import { coursePaths, coursePost } from '../api/coursework'
import type { Course, Student } from '../api/coursework'
import { useLanguage } from '../i18n'
import { useCourseResource, useCourseText } from './courseResource'

export function CourseEnrollment({ course, onDone }: { course: Course; onDone: () => void }) {
  const tr = useCourseText()
  const { language } = useLanguage()
  const [email, setEmail] = useState('')
  const [version, reload] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const roster = useCourseResource<{ students: Student[] }>(coursePaths.roster(course.id), version)

  async function enroll(event: FormEvent) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const student = await coursePost<Student>(coursePaths.roster(course.id), { email: email.trim() })
      setEmail('')
      setNotice(tr(`${student.name} 已在本课程的学生名单中。`, `${student.name} is enrolled in this course.`))
      reload(n => n + 1)
    } catch (err) { setError(userFacingError(err, language)) }
    finally { setBusy(false) }
  }

  return <form className="course-form" onSubmit={enroll}>
    <h2>{tr('课程学生', 'Course roster')}</h2>
    <fieldset disabled={busy} className="course-fields">
      <label>{tr('学生登录邮箱', 'Student login email')}<input type="email" required maxLength={320} value={email} onChange={e => setEmail(e.target.value)} /></label>
      <div className="course-actions"><button className="primary-button">{tr('添加学生', 'Add student')}</button>
        <button type="button" className="lab-open" onClick={onDone}>{tr('返回作业', 'Back to assignments')}</button></div>
    </fieldset>
    {error && <p role="alert" className="form-error">{error}</p>}
    {notice && <p role="status">{notice}</p>}
    {roster.data ? roster.data.students.length
      ? <ul>{roster.data.students.map(s => <li key={s.id}>{s.name}</li>)}</ul>
      : <p>{tr('这门课还没有学生。','No students are enrolled yet.')}</p> : roster.feedback}
  </form>
}

export function NewCourse({ onCreated, onCancel }: { onCreated: (id: number) => void; onCancel: () => void }) {
  const tr = useCourseText()
  const { language } = useLanguage()
  const [title, setTitle] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  async function create(event: FormEvent) {
    event.preventDefault()
    if (busy || !title.trim()) return
    setBusy(true)
    setError('')
    try {
      const course = await coursePost<Course>(coursePaths.courses, { title: title.trim() })
      onCreated(course.id)
    } catch (err) { setError(userFacingError(err, language)) }
    finally { setBusy(false) }
  }
  return <form className="course-form" onSubmit={create}><h2>{tr('创建课程', 'Create course')}</h2>
    <fieldset className="course-fields" disabled={busy}>
      <label>{tr('课程名称', 'Course name')}<input required maxLength={160} value={title} onChange={e => setTitle(e.target.value)} /></label>
      <div className="course-actions"><button className="primary-button" disabled={!title.trim()}>{tr('创建课程', 'Create course')}</button>
        <button type="button" className="lab-open" onClick={onCancel}>{tr('取消', 'Cancel')}</button></div>
    </fieldset>{error && <p role="alert" className="form-error">{error}</p>}</form>
}
