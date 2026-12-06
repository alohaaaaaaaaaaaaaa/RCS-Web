// 地图视图：适应画布 + 缩放 + 平移 + 世界/屏幕坐标换算。监控与编辑器共用。
// 世界坐标 y 轴向上（openTCS 模型），屏幕 y 轴向下。

export interface WorldPoint {
  x: number
  y: number
}

export interface FitPadding {
  x: number
  top: number
  bottom: number
}

export function createViewport(canvas: HTMLCanvasElement, padding: FitPadding) {
  let scale = 1
  let ox = 0
  let oy = 0
  let ready = false
  let zoom = 1
  let panX = 0
  let panY = 0
  let onChange: ((zoom: number) => void) | null = null

  function size() {
    const dpr = window.devicePixelRatio || 1
    return { w: canvas.width / dpr, h: canvas.height / dpr }
  }

  /** 按内容范围计算基础变换；返回 false 表示画布太小，暂不可用 */
  function fit(pts: WorldPoint[]): boolean {
    if (!pts.length) return ready
    const minX = Math.min(...pts.map((p) => p.x))
    const maxX = Math.max(...pts.map((p) => p.x))
    const minY = Math.min(...pts.map((p) => p.y))
    const maxY = Math.max(...pts.map((p) => p.y))
    const { w, h } = size()
    const availW = w - padding.x * 2
    const availH = h - padding.top - padding.bottom
    // 画布被压到 0 时不要算出负/NaN 的 scale，否则点阵循环会退不出去
    if (availW <= 1 || availH <= 1) {
      ready = false
      return false
    }
    const s = Math.min(availW / Math.max(1, maxX - minX), availH / Math.max(1, maxY - minY))
    if (!Number.isFinite(s) || s <= 0) {
      ready = false
      return false
    }
    scale = s
    ox = (w - (maxX - minX) * s) / 2 - minX * s
    oy = padding.bottom + (availH - (maxY - minY) * s) / 2 - minY * s
    ready = true
    return true
  }

  /** 空白地图：以画布中心为原点，给一个固定比例 */
  function setBlank(s: number) {
    const { w, h } = size()
    scale = s
    ox = w / 2
    oy = h / 2
    zoom = 1
    panX = 0
    panY = 0
    ready = true
  }

  function sx(x: number) {
    const { w } = size()
    return (x * scale + ox - w / 2) * zoom + w / 2 + panX
  }
  function sy(y: number) {
    const { h } = size()
    return (h - (y * scale + oy) - h / 2) * zoom + h / 2 + panY
  }
  function toWorld(px: number, py: number): WorldPoint {
    const { w, h } = size()
    const bx = (px - panX - w / 2) / zoom + w / 2
    const by = (py - panY - h / 2) / zoom + h / 2
    return { x: (bx - ox) / scale, y: (h - by - oy) / scale }
  }

  function zoomAt(factor: number, cx?: number, cy?: number) {
    const { w, h } = size()
    const next = Math.min(8, Math.max(0.4, zoom * factor))
    const f = next / zoom
    const ax = cx ?? w / 2
    const ay = cy ?? h / 2
    // 让光标下的点保持不动
    panX = ax - w / 2 - (ax - w / 2 - panX) * f
    panY = ay - h / 2 - (ay - h / 2 - panY) * f
    zoom = next
    onChange?.(zoom)
  }
  function reset() {
    zoom = 1
    panX = 0
    panY = 0
    onChange?.(zoom)
  }
  function panBy(dx: number, dy: number) {
    panX += dx
    panY += dy
  }
  function centerOn(p: WorldPoint) {
    const { w, h } = size()
    panX += w / 2 - sx(p.x)
    panY += h / 2 - sy(p.y)
  }

  return {
    size,
    fit,
    setBlank,
    sx,
    sy,
    toWorld,
    zoomAt,
    reset,
    panBy,
    centerOn,
    /** 世界坐标 1 单位对应的屏幕像素 */
    pxPerUnit: () => scale * zoom,
    get ready() {
      return ready
    },
    get zoom() {
      return zoom
    },
    /** 元素尺寸系数：随缩放温和变化，避免放大后图标巨大或缩小后挤成一团 */
    get k() {
      return Math.min(1.35, Math.max(0.8, Math.sqrt(zoom)))
    },
    onChange(fn: (zoom: number) => void) {
      onChange = fn
    },
  }
}

export type Viewport = ReturnType<typeof createViewport>

/** 把 canvas 尺寸同步到 CSS 尺寸（含 DPR） */
export function syncCanvasSize(canvas: HTMLCanvasElement): CanvasRenderingContext2D {
  const rect = canvas.getBoundingClientRect()
  const dpr = window.devicePixelRatio || 1
  canvas.width = Math.max(1, Math.floor(rect.width * dpr))
  canvas.height = Math.max(1, Math.floor(rect.height * dpr))
  const ctx = canvas.getContext('2d')!
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  return ctx
}
