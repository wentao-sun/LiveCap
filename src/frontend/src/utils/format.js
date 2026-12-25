/** 前端共享格式化工具（时间、文件大小、磁盘空间）。 */

export function formatMegabytes(bytes) {
  return `${(bytes / 1024 / 1024).toFixed(1)} MB`
}

export function formatDiskGb(bytes) {
  if (bytes == null) return '暂不可用'
  return `${(bytes / 1024 / 1024 / 1024).toFixed(1)} GB`
}

export function formatTime(stamp) {
  return new Date(stamp * 1000).toLocaleTimeString('zh-CN', { hour12: false })
}

export function formatDateTime(stamp) {
  return new Date(stamp * 1000).toLocaleString('zh-CN', { hour12: false })
}

export function formatShortDateTime(stamp) {
  return new Date(stamp * 1000).toLocaleString('zh-CN', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}
