// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { courseGet, coursePost } from '../api/coursework'
import { LanguageProvider } from '../i18n'
import { CourseProblem } from './CourseProblem'

vi.mock('../api/coursework', async (original) => ({
  ...await original<typeof import('../api/coursework')>(),
  courseGet: vi.fn(),
  coursePost: vi.fn(),
}))

afterEach(() => { cleanup(); sessionStorage.clear(); vi.resetAllMocks() })

it('opens the question chat with the current unsubmitted draft and restores it when returning', async () => {
  localStorage.setItem('mentor-language', 'zh')
  vi.mocked(courseGet).mockResolvedValue({ submissions: [] })
  vi.mocked(coursePost).mockResolvedValue({ session_id: '42' })
  const problem = { language: 'python' as const, id: 3, title: 'Example', question_html: '', editor_html: '<textarea aria-label="Python 代码"></textarea>', prompt: 'Print 1', public_tests: [], starter_code: '# Start' }
  const onChat = vi.fn().mockResolvedValue(undefined)
  const page = <LanguageProvider><CourseProblem aid={7} problem={problem} userId="8" onChat={onChat} /></LanguageProvider>
  const { unmount } = render(page)
  const draft = 'print(1)'
  fireEvent.input(screen.getByRole('textbox', { name: 'Python 代码' }), { target: { value: draft } })
  fireEvent.click(screen.getByRole('button', { name: '向 AI 提问' }))
  await waitFor(() => expect(onChat).toHaveBeenCalledWith('42'))
  expect(coursePost).toHaveBeenCalledExactlyOnceWith('/assignments/7/problems/3/chat', { code: draft })
  unmount()
  render(page)
  expect((screen.getByRole('textbox') as HTMLTextAreaElement).value).toBe(draft)
  await screen.findByText('暂无提交记录。')
})

it('preserves the previous program draft separately from a new method answer', async () => {
  localStorage.setItem('mentor-language', 'en')
  sessionStorage.setItem('mentor:coursework:8:7:3', 'class Main {}')
  vi.mocked(courseGet).mockResolvedValue({ submissions: [] })
  const problem = { id: 3, language: 'java' as const, answer_kind: 'method' as const, title: '', prompt: '', question_html: '', editor_html: '<textarea aria-label="Java code"></textarea>', public_tests: [], starter_code: 'int solve() {}' }
  render(<LanguageProvider><CourseProblem aid={7} problem={problem} userId="8" onChat={vi.fn()} /></LanguageProvider>)
  const editor = screen.getByRole('textbox', { name: 'Java code' }) as HTMLTextAreaElement
  expect(editor.value).toBe(problem.starter_code)
  expect(screen.getByText('class Main {}')).toBeTruthy()
  fireEvent.input(editor, { target: { value: 'int solve() { return 1; }' } })
  expect(sessionStorage.getItem('mentor:coursework:8:7:3:method')).toBe(editor.value)
  expect(sessionStorage.getItem('mentor:coursework:8:7:3')).toBe('class Main {}')
  await screen.findByText('No submissions yet.')
})

it('shows a waiting submission and then its running state without resubmitting', async () => {
  localStorage.setItem('mentor-language', 'en')
  const statuses = ['queued', 'running']
  vi.mocked(courseGet).mockImplementation(async path =>
    path.startsWith('/queue/') ? { status: statuses.shift() } : { submissions: [] })
  vi.mocked(coursePost).mockImplementation(() => new Promise(() => {}))
  const problem = { language: 'java' as const, id: 3, title: 'Queue', question_html: '',
    editor_html: '<textarea></textarea>', prompt: '', public_tests: [], starter_code: 'class Main {}' }
  render(<LanguageProvider><CourseProblem aid={7} problem={problem} userId="8" onChat={vi.fn()} /></LanguageProvider>)
  fireEvent.click(screen.getByRole('button', { name: 'Submit for grading' }))
  await screen.findByText('Waiting for a sandbox…', {}, { timeout: 5000 })
  await screen.findByText('Running tests…', {}, { timeout: 5000 })
  expect(coursePost).toHaveBeenCalledTimes(1)
}, 12000)

it.each(['运行预检', '提交判题'])('shows each public case together after %s and in stored submissions', async action => {
  localStorage.setItem('mentor-language', 'zh')
  const result = {
    id: 21, problem_id: 3, created_at: '2026-12-04T12:00:00Z', code: 'print(1)',
    status: 'failed', passed: 1, total: 2,
    feedback_html: '<table><caption>测试结果</caption><thead><tr><th>输入</th></tr></thead><tbody><tr><td>运行出错</td><td>first input</td><td>first expected</td><td>first actual</td><td>error message</td></tr><tr><td>通过</td><td>second output</td><td>second output</td></tr></tbody></table>',
    public_results: [
      { stdin: 'first input', expected: 'first expected', actual: 'first actual', stderr: 'error message', status: 'runtime_error' },
      { stdin: 'second input', expected: 'second output', actual: 'second output', stderr: '', status: 'passed' },
    ],
  }
  vi.mocked(courseGet).mockResolvedValue({ submissions: [result] })
  vi.mocked(coursePost).mockResolvedValue(result)
  const problem = { language: 'python' as const, id: 3, title: 'Example', question_html: '', editor_html: '<textarea aria-label="Python 代码"></textarea>', prompt: 'Test', public_tests: [], starter_code: result.code }
  render(<LanguageProvider><CourseProblem aid={7} problem={problem} userId="8" onChat={vi.fn()} /></LanguageProvider>)
  fireEvent.click(screen.getByRole('button', { name: action }))
  const current = await screen.findByRole('status')
  await within(current).findByRole('table', { name: '测试结果' })
  const saved = (await screen.findByText('提交代码')).closest('details')!
  fireEvent.click(saved.querySelector('summary')!)
  for (const container of [current, saved]) {
    const [, firstRow, secondRow] = within(container).getAllByRole('row')
    const first = within(firstRow)
    for (const text of ['运行出错', 'first input', 'first expected', 'first actual', 'error message']) {
      expect(first.getByText(text)).toBeTruthy()
    }
    const second = within(secondRow)
    expect(second.getByText('通过')).toBeTruthy()
    expect(second.getAllByText('second output')).toHaveLength(2)
    expect(second.queryByText('error message')).toBeNull()
  }
})
