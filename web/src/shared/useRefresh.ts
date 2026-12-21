import { onBeforeUnmount, ref, type Ref } from 'vue'

/** 自动轮询不抢占慢查询。切换筛选、手动刷新或离开页面时取消旧查询。 */
export function useRefresh<T>(
  read: (signal: AbortSignal) => Promise<T>,
  apply: (value: T) => void,
  fail: (error: unknown) => void,
  busy: Ref<boolean> = ref(false),
) {
  let current: AbortController | null = null
  let disposed = false
  onBeforeUnmount(() => {
    disposed = true
    current?.abort()
  })
  return async function refresh(silent = false) {
    if (disposed || (silent && (current || busy.value))) return
    current?.abort()
    current = new AbortController()
    const { signal } = current
    if (!silent) busy.value = true
    try {
      const value = await read(signal)
      if (!signal.aborted) apply(value)
    } catch (error) {
      if (!signal.aborted) fail(error)
    } finally {
      if (!signal.aborted) {
        current = null
        if (!silent) busy.value = false
      }
    }
  }
}
