// Transform Markdown text nodes only: code and existing links remain untouched.
type Node = { type: string; value?: string; url?: string; children?: Node[] }
export function courseCitations() {
  return (tree: Node) => {
    function walk(node: Node) {
      if (!node.children || ['link', 'code', 'inlineCode'].includes(node.type)) return
      node.children = node.children.flatMap(child => {
        if (child.type !== 'text' || !child.value) { walk(child); return [child] }
        const text = child.value
        const result: Node[] = []
        const pattern = /\[([^\[\]\n]+\.(?:pdf|pptx)),\s*(?:p\.|tr\.)\s*(\d+(?:(?:\s*[,、–—-]\s*)(?:p\.\s*)?\d+)*)\]/gi
        let end = 0
        for (const match of text.matchAll(pattern)) {
          result.push({ type: 'text', value: text.slice(end, match.index) })
          result.push({ type: 'text', value: `[${match[1]}, p. ` })
          const pages = match[2].match(/\d+(?:\s*[–—-]\s*\d+)?/g) ?? []
          pages.forEach((part, i) => {
            if (i) result.push({ type: 'text', value: ', ' })
            const [start, stop] = part.split(/\s*[–—-]\s*/).map(Number)
            const expanded = stop && stop >= start && stop - start <= 30
              ? Array.from({ length: stop - start + 1 }, (_, j) => start + j) : [start]
            expanded.forEach((page, j) => {
              if (j) result.push({ type: 'text', value: ', ' })
              result.push({ type: 'link', url: `/api/v1/course-sources/view?source=${encodeURIComponent(match[1])}&page=${page}`,
                children: [{ type: 'text', value: String(page) }] })
            })
          })
          result.push({ type: 'text', value: ']' })
          end = match.index + match[0].length
        }
        result.push({ type: 'text', value: text.slice(end) })
        return result
      })
    }
    walk(tree)
  }
}
