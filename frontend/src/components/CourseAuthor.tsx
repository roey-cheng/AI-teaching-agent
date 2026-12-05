import { useState } from 'react'
import type { FormEvent } from 'react'
import { coursePaths, coursePost } from '../api/coursework'
import type { AnswerKind, Assignment, AssignmentInput, ProblemInput, Student, TestCase } from '../api/coursework'
import { userFacingError } from '../api/client'
import { useLanguage } from '../i18n'
import { useCourseResource, useCourseText } from './courseResource'

function blankCase(): TestCase { return { stdin: '', expected: '' } }
function blankProblem(): ProblemInput {
  return { language: 'java', answer_kind: 'program', support_code: '', title: '', prompt: '', starter_code: '', reference_code: '', public_tests: [blankCase()], hidden_tests: [blankCase()] }
}

function Cases({ name, cases, change, fragment, visible, removable }: { name: string; cases: TestCase[]; change: (cases: TestCase[]) => void; fragment: boolean; visible: boolean; removable: boolean }) {
  const tr = useCourseText()
  const fields = fragment ? ['testcode', 'stdin', 'expected'] as const : ['stdin', 'expected'] as const
  const labels = { testcode: tr('测试代码', 'Test code'), stdin: tr('输入', 'Input'), expected: tr('预期输出', 'Expected output') }
  function update(index: number, patch: Partial<TestCase>) {
    change(cases.map((item, n) => index === n ? { ...item, ...patch } : item))
  }
  return <section className="course-cases"><h4>{name}</h4>{cases.map((test, i) =>
    <div className="course-example" key={i}>{fields.map(field => <label key={field}>{labels[field]}<textarea maxLength={4000} required={field === 'testcode'} rows={2}
      aria-label={`${name} ${i + 1} ${labels[field]}`} value={test[field] ?? ''} onChange={e => update(i, { [field]: e.target.value })} /></label>)}
    <label className="course-choice"><input type="checkbox" checked={test.precheck ?? visible} onChange={e => update(i, { precheck: e.target.checked })} />{tr('加入预检', 'Include in precheck')}</label>
    <label className="course-choice"><input type="checkbox" checked={test.show_result ?? visible} onChange={e => update(i, { show_result: e.target.checked })} />{visible ? tr('显示结果', 'Show result') : tr('显示通过状态', 'Show pass/fail status')}</label>
    {removable && <button type="button" className="lab-open" onClick={() => change(cases.filter((_, index) => index !== i))}>{tr('移除用例', 'Remove case')}</button>}</div>
  )}<button type="button" className="lab-open" disabled={cases.length >= 10} onClick={() => change([...cases, blankCase()])}>{tr('添加', 'Add ')}{name}</button></section>
}

export function CourseAuthor({ cid, onPublished, onCancel }: { cid: number; onPublished: (id: number) => void; onCancel: () => void }) {
  const tr = useCourseText()
  const { language } = useLanguage()
  const roster = useCourseResource<{
    students: Student[]
    answer_formats: Record<ProblemInput['language'], { kind: AnswerKind; label: string; hint: string }[]>
  }>(coursePaths.roster(cid) + '?view_language=' + language)
  const [title, setTitle] = useState('')
  const [problems, setProblems] = useState<ProblemInput[]>([blankProblem()])
  const [mode, setMode] = useState('class')
  const [ids, setIds] = useState<number[]>([])
  const [groups, setGroups] = useState<string[]>([])
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  function changeProblem(index: number, patch: Partial<ProblemInput>) {
    setProblems(current => current.map((item, i) => index === i ? { ...item, ...patch } : item))
  }
  async function publish(e: FormEvent) {
    e.preventDefault()
    if (busy) return
    setError('')
    setBusy(true)
    const publication = problems.map(p => {
      if (p.answer_kind !== 'program') return p
      const programCase = ({ stdin, expected, precheck, show_result }: TestCase) => ({ stdin, expected, precheck, show_result })
      return { ...p, support_code: '', public_tests: p.public_tests.map(programCase), hidden_tests: p.hidden_tests.map(programCase) }
    })
    const body: AssignmentInput = { title, problems: publication, student_ids: mode === 'students' ? ids : [], groups: mode === 'groups' ? groups : [] }
    try {
      const result = await coursePost<Assignment>(coursePaths.assignments(cid), body)
      onPublished(result.id)
    } catch (err) { setError(userFacingError(err, language)) }
    finally { setBusy(false) }
  }
  if (!roster.data) return roster.feedback
  const formats = roster.data.answer_formats
  return <form className="course-form" onSubmit={publish}><h2>{tr('布置作业', 'Create assignment')}</h2>
    <fieldset disabled={busy} className="course-fields"><label>{tr('作业名称', 'Assignment name')}<input maxLength={160} required value={title} onChange={e => setTitle(e.target.value)} /></label>
      <fieldset><legend>{tr('分配对象', 'Assign to')}</legend><div className="course-actions">{[
        ['class', tr('全班', 'Entire class')], ['students', tr('指定学生', 'Selected students')], ['groups', tr('指定分组', 'Selected groups')],
      ].map(([value, label]) => <label className="course-choice" key={value}><input type="radio" name="target" checked={mode === value} onChange={() => setMode(value)} />{label}</label>)}</div>
      {mode !== 'class' && (!roster.data ? roster.feedback : <div className="course-actions">{mode === 'students'
        ? roster.data.students.map(s => <label key={s.id} className="course-choice"><input type="checkbox" checked={ids.includes(s.id)} onChange={e => setIds(e.target.checked ? [...ids,s.id] : ids.filter(id => id !== s.id))}/>{s.name}</label>)
        : [...new Set(roster.data.students.map(s => s.group).filter((g): g is string => !!g))].map(g => <label key={g} className="course-choice"><input type="checkbox" checked={groups.includes(g)} onChange={e => setGroups(e.target.checked ? [...groups,g] : groups.filter(x => x !== g))}/>{g}</label>)}</div>)}</fieldset>
      {problems.map((p, i) => <fieldset key={i}><legend>{tr(`第 ${i + 1} 题`, `Problem ${i + 1}`)}</legend>
        <label>{tr('判题语言', 'Grading language')}<select value={p.language} onChange={e => changeProblem(i, { language: e.target.value as ProblemInput['language'] })}><option value="java">Java</option><option value="python" disabled={!formats.python.some(format => format.kind === p.answer_kind)}>Python</option></select></label>
        <label>{tr('作答形式', 'Answer format')}<select value={p.answer_kind} onChange={e => changeProblem(i, { answer_kind: e.target.value as ProblemInput['answer_kind'] })}>
          {formats[p.language].map(format => <option key={format.kind} value={format.kind}>{format.label}</option>)}
        </select></label>
        <p>{formats[p.language].find(format => format.kind === p.answer_kind)?.hint}</p>
        {p.answer_kind !== 'program' && <label>{tr('教师辅助代码（可选，仅教师可见）', 'Optional teacher-only support code')}<textarea maxLength={12000} rows={3} spellCheck={false}
          value={p.support_code ?? ''} onChange={e => changeProblem(i, { support_code: e.target.value })} /></label>}
        {p.language === 'java' && p.answer_kind === 'program' && <p>{tr('使用 Main 类和 main 方法，从标准输入读取数据。','Use a Main class with a main method and read from standard input.')}</p>}
        <label>{tr('题目名称', 'Problem title')}<input maxLength={160} required value={p.title} onChange={e => changeProblem(i, { title: e.target.value })} /></label>
        <label>{tr('题目说明', 'Instructions')}<textarea maxLength={12000} required rows={3} value={p.prompt} onChange={e => changeProblem(i, { prompt: e.target.value })} /></label>
        <label>{tr('起始代码', 'Starter code')}<textarea maxLength={12000} rows={2} spellCheck={false} value={p.starter_code} onChange={e => changeProblem(i, { starter_code: e.target.value })} /></label>
        <label>{tr('参考代码', 'Reference solution')}<textarea maxLength={12000} required rows={3} spellCheck={false} value={p.reference_code} onChange={e => changeProblem(i, { reference_code: e.target.value })} /></label>
        <Cases removable={p.public_tests.length + p.hidden_tests.length > 1} visible fragment={p.answer_kind !== 'program'} name={tr('公开用例', 'Public case')} cases={p.public_tests} change={public_tests => changeProblem(i, { public_tests })} />
        <Cases removable={p.public_tests.length + p.hidden_tests.length > 1} visible={false} fragment={p.answer_kind !== 'program'} name={tr('隐藏用例', 'Hidden case')} cases={p.hidden_tests} change={hidden_tests => changeProblem(i, { hidden_tests })} />
        {problems.length > 1 && <button type="button" className="lab-open" onClick={() => setProblems(problems.filter((_, n) => n !== i))}>{tr('移除题目', 'Remove problem')}</button>}
      </fieldset>)}
      <button className="lab-open" type="button" disabled={problems.length >= 20} onClick={() => setProblems([...problems, blankProblem()])}>{tr('添加题目', 'Add problem')}</button>
      {error && <p className="form-error" role="alert">{error}</p>}
      <div className="course-actions"><button className="primary-button" disabled={(mode === 'students' && !ids.length) || (mode === 'groups' && !groups.length)}>{busy ? tr('发布中…','Publishing…') : tr('发布作业','Publish assignment')}</button>
      <button type="button" className="lab-open" onClick={onCancel}>{tr('取消', 'Cancel')}</button></div>
    </fieldset></form>
}
