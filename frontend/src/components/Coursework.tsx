import { useState } from 'react'
import { coursePaths } from '../api/coursework'
import type { Assignment, Course, Problem, Student, Submission } from '../api/coursework'
import { useLanguage } from '../i18n'
import { Icon } from './Icons'
import { CourseEnrollment, NewCourse } from './CourseEnrollment'
import { CourseAuthor } from './CourseAuthor'
import { CourseProblem, SubmissionHistory } from './CourseProblem'
import { useCourseResource, useCourseText } from './courseResource'
import './coursework.css'

type ChatProps = { userId: string; onChat: (sessionId: string) => Promise<void> }

function Gradebook({ aid, problems }: { aid: number; problems: Problem[] }) {
  const tr = useCourseText()
  const [version, refresh] = useState(0)
  const { language } = useLanguage()
  const book = useCourseResource<{ students: (Student & { submissions: Submission[] })[] }>(coursePaths.assignment(aid) + '/gradebook?view_language=' + language, version)
  return <section><div className="course-section-title"><h3>{tr('成绩册','Gradebook')}</h3><button className="lab-open" onClick={() => refresh(v => v + 1)}>{tr('刷新成绩','Refresh grades')}</button></div>
    {book.data ? book.data.students.map(student => {
      const solved = problems.filter(p => student.submissions.some(s => s.problem_id === p.id && s.status === 'passed')).length
      return <details key={student.id} className="course-record"><summary><strong>{student.name}</strong> {student.group} · {tr('已通过题目','Problems passed')} {solved}/{problems.length}</summary>
        {problems.map(p => <section key={p.id}><h4>{p.title}</h4><SubmissionHistory submissions={student.submissions.filter(s => s.problem_id === p.id)} /></section>)}
      </details>
    }) : book.feedback}</section>
}

function AssignmentDetail({ aid, teacher, ...chat }: ChatProps & { aid: number; teacher: boolean }) {
  const tr = useCourseText()
  const { language } = useLanguage()
  const detail = useCourseResource<Assignment & { problems: Problem[] }>(coursePaths.assignment(aid) + '?view_language=' + language)
  const [selected, select] = useState<number>()
  if (!detail.data) return detail.feedback
  const { problems, title } = detail.data
  const problem = problems.find(p => p.id === selected) ?? problems[0]
  return <article className="course-card"><h2>{title}</h2>
    {teacher && <Gradebook aid={aid} problems={problems} />}
    <nav className="course-problems" aria-label={tr('作业题目', 'Assignment problems')}>{problems.map((p, i) => <button className="lab-open" key={p.id}
      aria-pressed={p.id === problem?.id} onClick={() => select(p.id)}>{i + 1}. {p.title}</button>)}</nav>
    {problem && <div className={teacher ? undefined : 'course-solve'}><section dangerouslySetInnerHTML={{ __html: problem.question_html }} />
      {!teacher && <section className="course-solution"><CourseProblem key={problem.id + ':' + (problem.answer_kind ?? 'program')} aid={aid} problem={problem} {...chat} /></section>}
    </div>}</article>
}

function CourseAssignments({ course, onCreated, ...chat }: ChatProps & { course: Course; onCreated: (id: number) => void }) {
  const tr = useCourseText()
  const [version, refresh] = useState(0)
  const assignments = useCourseResource<{ assignments: Assignment[] }>(coursePaths.assignments(course.id), version)
  const [selected, select] = useState<number>()
  const [panel, setPanel] = useState<'assignments' | 'author' | 'roster' | 'create'>('assignments')
  const teacher = course.role === 'teacher'
  const active = assignments.data?.assignments.find(a => a.id === selected) ?? assignments.data?.assignments[0]
  const back = () => setPanel('assignments')
  if (panel === 'create') return <NewCourse onCreated={onCreated} onCancel={back} />
  if (panel === 'roster') return <CourseEnrollment course={course} onDone={back} />
  if (panel === 'author') return <CourseAuthor cid={course.id} onCancel={back} onPublished={id => { select(id); refresh(v => v + 1); back() }} />
  return <><div className="course-assignment-picker">
    {active && <label>{tr('选择作业','Choose assignment')}<select value={active.id} onChange={e => select(Number(e.target.value))}>
      {assignments.data?.assignments.map(a => <option key={a.id} value={a.id}>{a.title}</option>)}</select></label>}
    {teacher && <div className="course-actions">
      <button className="lab-open" onClick={() => setPanel('create')}>{tr('创建课程','Create course')}</button>
      <button className="lab-open" onClick={() => setPanel('roster')}>{tr('课程学生','Course roster')}</button>
      <button className="primary-button" onClick={() => setPanel('author')}>{tr('布置作业','Create assignment')}</button>
    </div>}
  </div>
    {!assignments.data ? assignments.feedback : active
      ? <AssignmentDetail key={active.id} aid={active.id} teacher={teacher} {...chat} />
      : <p>{tr('暂无已分配的作业。','No assignments yet.')}</p>}</>
}

export function Coursework({ onMenu, ...chat }: ChatProps & { onMenu: () => void }) {
  const tr = useCourseText()
  const [version, refresh] = useState(0)
  const courses = useCourseResource<{ courses: Course[] }>(coursePaths.courses, version)
  const [selected, select] = useState<number>()
  const current = courses.data?.courses.find(c => c.id === selected) ?? courses.data?.courses[0]
  return <main className="coursework"><header className="chat-header">
    <button className="icon-button menu-button" aria-label={tr('打开侧栏','Open sidebar')} onClick={onMenu}><Icon name="menu" /></button>
    <h1>{current?.role === 'teacher' ? tr('作业管理','Assignment management') : tr('编程作业','Programming assignments')}</h1>
    {current && <label className="course-picker"><span>{tr('课程', 'Course')}</span><select value={current.id} onChange={e => select(Number(e.target.value))}>
      {courses.data?.courses.map(c => <option key={c.id} value={c.id}>{c.title}</option>)}</select></label>}
  </header>
    <div className="course-scroll"><div className="course-content">{!courses.data ? courses.feedback : current
      ? <CourseAssignments key={current.id} course={current} onCreated={id => { select(id); refresh(n => n + 1) }} {...chat} />
      : <p>{tr('你的账号还没有加入课程。', 'You are not enrolled in a course yet.')}</p>}</div></div></main>
}
