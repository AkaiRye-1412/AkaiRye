/**
 * 粘贴 / 拖入的图片 → 上传 → 得到可直接插入正文的 markdown。
 *
 * 两个取舍：
 * - **粘之前先压**：截图动辄 2~4MB，落盘后跟着云盘同步、跟着备份走，体积是长期成本。
 *   长边压到 1600px 的 webp 后通常 100~300KB，屏幕上看不出差别。GIF（动图）与 SVG
 *   （矢量）不重编码：canvas 会把动图压成单帧、把矢量变成位图，那是破坏而不是压缩。
 * - **压完反而更大就不压**：小图/纯色图转 webp 偶尔会变胖，这种时候保留原图。
 */

import { attachmentsApi } from '@/api'

const MAX_EDGE = 1600
const QUALITY = 0.86
/** 小于这个体积、且尺寸本来就没超限的图，不必过一遍 canvas */
const SMALL_BYTES = 400 * 1024

/** 从剪贴板或 drop 事件里挑出图片文件（网页复制来的图常常只在 items 里，不在 files 里） */
export function imageFilesFrom(data: DataTransfer | null): File[] {
  if (!data) return []
  const out: File[] = []
  for (const f of Array.from(data.files ?? [])) {
    if (f.type.startsWith('image/')) out.push(f)
  }
  if (out.length) return out
  for (const item of Array.from(data.items ?? [])) {
    if (item.kind !== 'file') continue
    const f = item.getAsFile()
    if (f && f.type.startsWith('image/')) out.push(f)
  }
  return out
}

function renameExt(name: string, ext: string): string {
  const base = name.replace(/\.[^./\\]+$/, '') || '粘贴图片'
  return `${base}${ext}`
}

export interface PreparedImage {
  blob: Blob
  filename: string
}

/** 压缩 + 规整文件名。任何一步失败都退回原图——粘贴图片不该因为压缩而失败。 */
export async function prepareImage(file: File): Promise<PreparedImage> {
  const filename = file.name && file.name !== 'image.png' ? file.name : `粘贴图片-${Date.now()}.png`
  if (file.type === 'image/gif' || file.type === 'image/svg+xml') {
    return { blob: file, filename }
  }
  try {
    const bitmap = await createImageBitmap(file)
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
    if (scale === 1 && file.size <= SMALL_BYTES) {
      bitmap.close?.()
      return { blob: file, filename }
    }
    const canvas = document.createElement('canvas')
    canvas.width = Math.max(1, Math.round(bitmap.width * scale))
    canvas.height = Math.max(1, Math.round(bitmap.height * scale))
    const ctx = canvas.getContext('2d')
    if (!ctx) {
      bitmap.close?.()
      return { blob: file, filename }
    }
    ctx.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
    bitmap.close?.()
    const webp = await new Promise<Blob | null>((resolve) =>
      canvas.toBlob(resolve, 'image/webp', QUALITY),
    )
    if (!webp || webp.size >= file.size) return { blob: file, filename }
    return { blob: webp, filename: renameExt(filename, '.webp') }
  } catch {
    return { blob: file, filename }
  }
}

/**
 * 上传一张图，返回可插入正文的 markdown 片段。
 * 失败时抛出原始错误，由调用方决定提示文案（不在这里吞掉）。
 */
export async function uploadImage(file: File): Promise<string> {
  const { blob, filename } = await prepareImage(file)
  const row = await attachmentsApi.upload(blob, filename)
  return row.md
}

/** 批量上传，按顺序返回 md 片段（一张失败即中断，避免半截图混进正文） */
export async function uploadImages(files: File[]): Promise<string[]> {
  const out: string[] = []
  for (const f of files) out.push(await uploadImage(f))
  return out
}
