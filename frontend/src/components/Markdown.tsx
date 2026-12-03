import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import { courseCitations } from './courseCitations'

export function Markdown({ children }: { children: string }) {
  return <ReactMarkdown remarkPlugins={[remarkGfm, courseCitations]} components={{ a: ({ href, children }) => <a href={href} target="_blank" rel="noopener noreferrer">{children}</a> }}>{children}</ReactMarkdown>
}
