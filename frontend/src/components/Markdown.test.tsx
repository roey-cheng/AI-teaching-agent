// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { Markdown } from './Markdown'

afterEach(cleanup)

describe('course citations', () => {
  it('links each page, including ranges, without modifying code', () => {
    render(<Markdown>{'[JTable.pdf, p. 6–7] and [中文.pdf, p. 3, 5]\n\n`[JTable.pdf, p. 9]`'}</Markdown>)
    const links = screen.getAllByRole('link')
    expect(links).toHaveLength(4)
    expect(links[1].getAttribute('href')).toBe('/api/v1/course-sources/view?source=JTable.pdf&page=7')
    expect(links[2].getAttribute('href')).toContain(encodeURIComponent('中文.pdf'))
    expect(links[0].getAttribute('target')).toBe('_blank')
  })
  it('leaves unfinished streaming citations and ordinary links alone', () => {
    render(<Markdown>{'[JTable.pdf, p.\n\n[site](https://example.com)'}</Markdown>)
    expect(screen.getAllByRole('link')).toHaveLength(1)
  })
})
