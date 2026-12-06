// 把接口错误翻译成用户能看懂、知道下一步怎么做的一句话。
// shared/http.ts 抛出的错误格式为 "<status> <body>"，body 可能是 FastAPI 的 {"detail": ...}。

function detailOf(body: string): string {
  const text = body.trim()
  if (!text) return ''
  try {
    const data = JSON.parse(text) as { detail?: unknown; message?: unknown }
    const d = data.detail ?? data.message
    if (typeof d === 'string') return d
    if (Array.isArray(d)) {
      return d
        .map((item) => (item && typeof item === 'object' && 'msg' in item ? String((item as { msg: unknown }).msg) : String(item)))
        .join('；')
    }
  } catch {
    /* 不是 JSON，按纯文本处理 */
  }
  return text.length > 120 ? `${text.slice(0, 120)}…` : text
}

export function friendlyError(e: unknown): string {
  const raw = String(e instanceof Error ? e.message : e).replace(/^Error:\s*/, '')
  if (/Failed to fetch|NetworkError|Load failed/i.test(raw)) return '无法连接服务器，请检查网络或服务是否在运行'
  if (raw.includes('登录已过期')) return '登录已过期，请重新登录'
  const m = /^(\d{3})\s*([\s\S]*)$/.exec(raw)
  if (!m) return raw
  const status = Number(m[1])
  const detail = detailOf(m[2])
  switch (status) {
    case 400:
      return detail || '请求内容不正确'
    case 401:
      return '登录已过期，请重新登录'
    case 403:
      return detail ? `没有权限：${detail}` : '当前账号没有权限执行这个操作'
    case 404:
      return detail || '对象不存在，可能已被删除'
    case 409:
      return detail || '与当前状态冲突，请刷新后重试'
    case 422:
      return detail ? `提交的数据不正确：${detail}` : '提交的数据不正确'
    default:
      if (status >= 500) return detail ? `服务出错（${status}）：${detail}` : `服务出错（${status}），请稍后重试`
      return detail || raw
  }
}
