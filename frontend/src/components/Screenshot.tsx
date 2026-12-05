import { useRef } from 'react'

export async function prepareScreenshot(file: File): Promise<string> {
  if (!['image/png', 'image/jpeg', 'image/webp'].includes(file.type) || file.size > 12 * 1024 * 1024) {
    throw new Error('Unsupported screenshot')
  }
  const url = URL.createObjectURL(file)
  try {
    const source = new Image()
    source.src = url
    await source.decode()
    const scale = Math.min(1, 2400 / Math.max(source.width, source.height))
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(source.width * scale))
    canvas.height = Math.max(1, Math.round(source.height * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) throw new Error('Canvas unavailable')
    ctx.fillStyle = '#fff'
    ctx.fillRect(0, 0, canvas.width, canvas.height)
    ctx.drawImage(source, 0, 0, canvas.width, canvas.height)
    for (const quality of [0.93, 0.8, 0.65, 0.48]) {
      const result = canvas.toDataURL('image/jpeg', quality)
      if (result.startsWith('data:image/jpeg;base64,') && result.length <= 1398127) return result
    }
    throw new Error('Image too large')
  } finally {
    URL.revokeObjectURL(url)
  }
}

export function Screenshot({ src, zh }: { src: string, zh: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const label = zh ? '查看截图' : 'View screenshot'
  return <>
    <button className="screenshot-thumbnail" type="button" aria-label={label} onClick={() => dialog.current?.showModal()}>
      <img alt={label} src={src} loading="lazy" />
    </button>
    <dialog className="screenshot-dialog" aria-label={label} ref={dialog}>
      <button type="button" onClick={() => dialog.current?.close()}>{zh ? '关闭' : 'Close'}</button>
      { /* The thumbnail and enlarged view share the same private URL. */ }
      <img alt={label} src={src} loading="lazy" />
    </dialog>
  </>
}
