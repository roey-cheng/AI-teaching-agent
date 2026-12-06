// @vitest-environment jsdom
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { expect, it, vi } from 'vitest'
import { courseGet, coursePost } from '../api/coursework'
import { LanguageProvider } from '../i18n'
import { CourseAuthor } from './CourseAuthor'

vi.mock('../api/coursework', async original => ({
  ...await original<typeof import('../api/coursework')>(), courseGet: vi.fn(), coursePost: vi.fn(),
}))

it('publishes a method with separate example, precheck and result settings', async () => {
  localStorage.setItem('mentor-language', 'en')
  const program = { kind: 'program', label: 'Complete program', hint: 'Use a complete program.' }
  const method = { kind: 'method', label: 'Method', hint: 'Write a method.' }
  vi.mocked(courseGet).mockResolvedValue({ students: [], answer_formats: { java: [program, method], python: [program] } })
  vi.mocked(coursePost).mockResolvedValue({ id: 9 })
  const published = vi.fn()
  render(<LanguageProvider><CourseAuthor cid={1} onPublished={published} onCancel={vi.fn()} /></LanguageProvider>)
  fireEvent.change(await screen.findByLabelText('Answer format'), { target: { value: 'method' } })
  for (const [label, value] of [
    ['Assignment name', 'Methods'], ['Problem title', 'Increment'], ['Instructions', 'Add one.'],
    ['Reference solution', 'int inc(int x) { return x + 1; }'],
    ['Optional teacher-only support code', 'class Helper {}'],
    ['Public case 1 Test code', 'System.out.print(inc(1));'], ['Public case 1 Expected output', '2'],
    ['Hidden case 1 Test code', 'System.out.print(inc(2));'], ['Hidden case 1 Expected output', '3'],
  ]) fireEvent.change(screen.getByLabelText(label), { target: { value } })
  fireEvent.click(screen.getAllByLabelText('Include in precheck')[1])
  fireEvent.click(screen.getByLabelText('Show result'))
  fireEvent.click(screen.getByRole('button', { name: 'Publish assignment' }))
  await waitFor(() => expect(published).toHaveBeenCalledWith(9))
  expect(coursePost).toHaveBeenCalledWith('/courses/1/assignments', expect.objectContaining({
    problems: [expect.objectContaining({
      answer_kind: 'method', support_code: 'class Helper {}',
      public_tests: [expect.objectContaining({ show_result: false, testcode: 'System.out.print(inc(1));' })],
      hidden_tests: [expect.objectContaining({ precheck: true, testcode: 'System.out.print(inc(2));' })],
    })],
  }))
})
