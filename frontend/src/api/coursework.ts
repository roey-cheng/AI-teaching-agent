import { requestJson } from './client'

export type Course = { id: number; title: string; role: 'student' | 'teacher' }
export type Assignment = { id: number; title: string }
export type Student = { id: number; name: string; group: string | null }
export type AnswerKind = 'program' | 'method' | 'class'
export type TestCase = { stdin: string; expected: string; testcode?: string; precheck?: boolean; show_result?: boolean }
export type ProblemInput = {
  language: 'java' | 'python'
  title: string
  prompt: string
  answer_kind?: AnswerKind
  support_code?: string
  starter_code: string
  reference_code: string
  public_tests: TestCase[]
  hidden_tests: TestCase[]
}
export type Problem = Omit<ProblemInput, 'hidden_tests' | 'reference_code' | 'support_code'> & { id: number; question_html: string; editor_html: string }
export type Outcome = {
  id: number
  status: string
  passed: number
  total: number
  feedback_html: string
  public_results: (Partial<TestCase> & { actual?: string; stderr?: string; status: string })[]
  created_at: string
}
export type Submission = Outcome & { code: string; problem_id: number }
export type AssignmentInput = {
  title: string
  problems: ProblemInput[]
  student_ids: number[]
  groups: string[]
}

const base = '/api/v1/coursework'
export const coursePaths = {
  courses: '/courses',
  roster: (id: number) => `/courses/${id}/roster`,
  assignments: (id: number) => `/courses/${id}/assignments`,
  assignment: (id: number) => `/assignments/${id}`,
  problem: (aid: number, pid: number) => `/assignments/${aid}/problems/${pid}`,
}
export function courseGet<T>(path: string, signal: AbortSignal) {
  return requestJson<T>(base + path, { signal })
}
export function coursePost<T>(path: string, body: unknown) {
  return requestJson<T>(base + path, { method: 'POST', body: JSON.stringify(body) })
}
