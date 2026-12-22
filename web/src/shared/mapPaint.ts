// 实时监控与地图编辑器共用的绘制和命中规则。各视图负责坐标换算和过滤。
import type { LocationKind } from './vehicleStatus'
import { coversDirection, type PathLink } from './pathDirections'

export const FONT = "'Inter Variable', 'Noto Sans SC Variable', sans-serif"
export const MONO = "'JetBrains Mono Variable', monospace"

export const MAP_COLORS = {
  bg: '#f8f9fa',
  dots: 'rgba(17,24,39,0.08)',
  laneEdge: '#d6dbe2',
  lane: '#e9ecf0',
  laneHot: '#d3d9e1',
  laneLocked: '#f7dedd',
  chevron: 'rgba(255,255,255,0.95)',
  locked: '#c2312f',
  node: '#b4bcc7',
  park: '#5b6b82',
  label: '#2c333d',
  labelMuted: '#6b7480',
  block: '#7c5cd6',
  envelope: '#7c5cd6',
  accent: '#2563eb',
}

/** lucide 图标路径（24×24），用于库位符号 */
const GLYPHS: Record<LocationKind, string[]> = {
  transfer: [
    'M11 21.73a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73z',
    'M12 22V12',
    'M3.29 7 12 12 20.71 7',
    'm7.5 4.27 9 5.15',
  ],
  charge: [
    'M15.914 4a1.5 1.5 0 0 0-2.474-1.561l-9 9A1.5 1.5 0 0 0 5.5 14h4.002a.5.5 0 0 1 .471.666L8.086 20a1.5 1.5 0 0 0 2.475 1.56l9-9A1.5 1.5 0 0 0 18.5 10h-3.997a.5.5 0 0 1-.472-.667z',
  ],
  work: [
    'M14.7 6.3a1 1 0 0 0 0 1.4l1.6 1.6a1 1 0 0 0 1.4 0l3.106-3.105c.32-.322.863-.22.983.218a6 6 0 0 1-8.259 7.057l-7.91 7.91a1 1 0 0 1-2.999-3l7.91-7.91a6 6 0 0 1 7.057-8.259c.438.12.54.662.219.984z',
  ],
  door: ['M19 21V5a2 2 0 0 0-2-2H7a2 2 0 0 0-2 2v16', 'M2 21h20', 'M9 12h.01'],
  other: ['M12 3v18M3 12h18'],
}
const glyphCache = new Map<LocationKind, Path2D[]>()
function glyph(kind: LocationKind): Path2D[] {
  let g = glyphCache.get(kind)
  if (!g) {
    g = GLYPHS[kind].map((d) => new Path2D(d))
    glyphCache.set(kind, g)
  }
  return g
}

export interface Rect {
  x: number
  y: number
  w: number
  h: number
}

export interface LabelReq {
  text: string
  x: number
  y: number
  color: string
  size: number
  weight: number
  priority: number
  chip?: boolean
  dot?: string
  mono?: boolean
  /** 标记半径：给库位标签计算备选位置 */
  anchorR?: number
}

/** 一次绘制的上下文 */
export interface Painter {
  ctx: CanvasRenderingContext2D
  /** 元素尺寸系数：随缩放温和变化 */
  k: number
  labels: LabelReq[]
  /** 标记占用的区域（车辆、库位图标）：标签优先避开，避不开的低优先级标签不画 */
  obstacles?: Rect[]
}

/** 屏幕坐标下的一段线 */
export interface Seg {
  x1: number
  y1: number
  x2: number
  y2: number
}

export interface LaneSeg extends Seg {
  locked?: boolean
  hot?: boolean
  selected?: boolean
  candidate?: boolean
  preview?: boolean
  /** 普通单向居中，双向共用路径画两个箭头，独立方向各画靠近目标的半段。 */
  arrows?: 'both' | 'half' | 'out' | 'none'
  /** 交互时让同一路段的两个独立方向一起显示。 */
  revealPair?: boolean
  /** 0–1，锁定图层等场景淡化 */
  alpha?: number
}

export function roundRect(ctx: CanvasRenderingContext2D, x: number, y: number, w: number, h: number, r: number) {
  ctx.beginPath()
  ctx.moveTo(x + r, y)
  ctx.arcTo(x + w, y, x + w, y + h, r)
  ctx.arcTo(x + w, y + h, x, y + h, r)
  ctx.arcTo(x, y + h, x, y, r)
  ctx.arcTo(x, y, x + w, y, r)
  ctx.closePath()
}

export function distanceToSegment(px: number, py: number, x1: number, y1: number, x2: number, y2: number): number {
  const dx = x2 - x1
  const dy = y2 - y1
  const len2 = dx * dx + dy * dy
  if (len2 === 0) return Math.hypot(px - x1, py - y1)
  const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / len2))
  return Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
}

/** 同一对点的重合路径，点击靠近哪一端就选驶向哪一端的路径，隐藏箭头时也适用。 */
export function pickLane<T extends PathLink>(
  px: number, py: number, paths: readonly T[], segment: (path: T) => Seg | null,
): string | null {
  let best: T | null = null
  let bestDistance = 7
  let bestFacing = false
  for (const path of paths) {
    const g = segment(path)
    if (!g) continue
    const { x1, y1, x2, y2 } = g
    const d = distanceToSegment(px, py, x1, y1, x2, y2)
    if (d > 7 || d > bestDistance + 1e-6) continue
    const sameEnds = best && (
      (best.srcPointName === path.srcPointName && best.destPointName === path.destPointName) ||
      (best.srcPointName === path.destPointName && best.destPointName === path.srcPointName)
    )
    const towardEnd = (2 * px - x1 - x2) * (x2 - x1) + (2 * py - y1 - y2) * (y2 - y1) >= 0
    const { srcPointName: a, destPointName: b } = path
    const facing = towardEnd ? coversDirection(path, a, b) : coversDirection(path, b, a)
    const preferred = facing !== bestFacing ? facing : best?.locked && !path.locked
    if (!best || (sameEnds ? preferred : d < bestDistance - 1e-6)) {
      best = path
      bestDistance = d
      bestFacing = facing
    }
  }
  return best?.name ?? null
}

/** 按点名合并可见的方向，避免误合并同坐标的其他点或交叉路线。 */
export function projectLanes<T extends PathLink>(
  paths: readonly T[], project: (path: T) => LaneSeg | null,
): LaneSeg[] {
  type Direction = LaneSeg & { name: string }
  const pairs = new Map<string, { forward?: Direction; reverse?: Direction }>()
  // 导入地图可能有多条同向路径，优先展示用户正在操作的那条。
  const rank = (g: LaneSeg) => g.selected ? 4 : g.candidate ? 3 : g.hot ? 2 : g.locked ? 0 : 1
  const choose = (old: Direction | undefined, next: Direction) => !old || rank(next) > rank(old) ? next : old
  const lanes: LaneSeg[] = []
  for (const path of paths) {
    const projection = project(path)
    if (!projection) continue
    const g = { ...projection, name: path.name, locked: path.locked }
    const a = path.srcPointName
    const b = path.destPointName
    const forward = coversDirection(path, a, b)
    const reverse = coversDirection(path, b, a)
    if (!forward && !reverse) {
      lanes.push({ ...g, arrows: 'none' })
      continue
    }
    const key = JSON.stringify(a < b ? [a, b] : [b, a])
    let pair = pairs.get(key)
    if (!pair) {
      pair = {}
      pairs.set(key, pair)
    }
    const out = a < b ? 'forward' : 'reverse'
    const back = a < b ? 'reverse' : 'forward'
    if (forward) pair[out] = choose(pair[out], g)
    if (reverse) pair[back] = choose(pair[back], { ...g, x1: g.x2, y1: g.y2, x2: g.x1, y2: g.y1 })
  }
  for (const { forward, reverse } of pairs.values()) {
    if (forward && reverse) {
      if (forward.name === reverse.name) {
        lanes.push({ ...forward, arrows: 'both' })
        continue
      }
      const revealPair = isActiveLane(forward) || isActiveLane(reverse)
      for (const lane of [forward, reverse]) {
        lane.arrows = 'half'
        lane.revealPair = revealPair
        lane.x1 = (lane.x1 + lane.x2) / 2
        lane.y1 = (lane.y1 + lane.y2) / 2
      }
    }
    if (forward) lanes.push(forward)
    if (reverse) lanes.push(reverse)
  }
  return lanes
}

const overlaps = (a: Rect, b: Rect) => a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y

/** 地面点阵：step 为点间距（屏幕像素），origin 为世界原点的屏幕位置 */
export function paintDots(p: Painter, w: number, h: number, step: number, ox: number, oy: number) {
  if (!Number.isFinite(step) || step < 20) return
  const { ctx } = p
  ctx.fillStyle = MAP_COLORS.dots
  for (let x = ox - Math.floor(ox / step) * step; x <= w; x += step) {
    for (let y = oy - Math.floor(oy / step) * step; y <= h; y += step) {
      ctx.fillRect(x - 1, y - 1, 2, 2)
    }
  }
}

/** 路径画成"车道"：先画全部外沿，再画车道面，路口自然融合 */
export function paintLanes(p: Painter, segs: LaneSeg[], directions: boolean) {
  const { ctx, k } = p
  ctx.save()
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  ctx.lineWidth = 9 * k
  for (const g of segs) {
    ctx.globalAlpha = g.alpha ?? 1
    ctx.strokeStyle = MAP_COLORS.laneEdge
    ctx.beginPath()
    ctx.moveTo(g.x1, g.y1)
    ctx.lineTo(g.x2, g.y2)
    ctx.stroke()
  }
  ctx.lineWidth = 7 * k
  for (const g of segs) {
    ctx.globalAlpha = g.alpha ?? 1
    ctx.strokeStyle = g.locked ? MAP_COLORS.laneLocked : g.hot ? MAP_COLORS.laneHot : MAP_COLORS.lane
    ctx.beginPath()
    ctx.moveTo(g.x1, g.y1)
    ctx.lineTo(g.x2, g.y2)
    ctx.stroke()
  }
  // 先画选中路径和互斥区候选，避免高亮遮挡封锁标记与方向箭头。
  for (const g of segs) {
    if (!g.selected && !g.candidate) continue
    ctx.globalAlpha = g.alpha ?? 1
    paintRoute(p, [g], g.selected ? MAP_COLORS.accent : MAP_COLORS.block, g.selected ? 3.5 : 3)
  }
  // 封锁路径：中线红色虚线
  ctx.setLineDash([5, 4])
  ctx.strokeStyle = MAP_COLORS.locked
  ctx.lineWidth = 1.5
  for (const g of segs) {
    if (!g.locked) continue
    ctx.globalAlpha = g.alpha ?? 1
    ctx.beginPath()
    ctx.moveTo(g.x1, g.y1)
    ctx.lineTo(g.x2, g.y2)
    ctx.stroke()
  }
  ctx.restore()
  if (directions) for (const g of segs) paintLaneArrows(p, g)
}

function isActiveLane(g: LaneSeg) {
  return g.hot || g.selected || g.candidate || g.preview || g.arrows === 'out'
}

export function paintLaneArrows(p: Painter, g: LaneSeg) {
  if (g.arrows === 'none') return
  const dx = g.x2 - g.x1
  const dy = g.y2 - g.y1
  // 用整段屏幕长度和图标尺寸判断空间。居中箭头距端点 1/2，双向各距 1/3。
  const fullLength = Math.hypot(dx, dy) * (g.arrows === 'half' ? 2 : 1)
  const spare = fullLength / p.k - (g.arrows ? 42 : 28)
  if (spare < 0) return
  // 留出端点所需空间后，在接下来的 8 像素内平滑淡入。交互时两侧同步显示。
  const fade = g.revealPair || isActiveLane(g) ? 1 : Math.min(1, spare / 8)
  if (fade === 0) return
  const t = g.arrows === 'half' ? 1 / 3 : g.arrows === 'both' || g.arrows === 'out' ? 2 / 3 : 1 / 2
  // 沿箭头本身描边，让细虚线和高亮路径上的箭头保持完整。
  const color = g.locked ? MAP_COLORS.locked : g.preview ? MAP_COLORS.accent : MAP_COLORS.chevron
  const outline = g.locked || g.preview ? MAP_COLORS.chevron :
    g.selected ? MAP_COLORS.accent : g.candidate ? MAP_COLORS.block : undefined
  p.ctx.globalAlpha = (g.alpha ?? 1) * fade * fade * (3 - 2 * fade)
  paintChevron(p, g.x1 + dx * t, g.y1 + dy * t, Math.atan2(dy, dx), color, outline)
  if (g.arrows === 'both') paintChevron(p, g.x2 - dx * t, g.y2 - dy * t, Math.atan2(-dy, -dx), color, outline)
  p.ctx.globalAlpha = 1
}

function paintChevron(p: Painter, x: number, y: number, ang: number, color: string, outline?: string) {
  const { ctx } = p
  const s = 2.6 * p.k
  ctx.save()
  ctx.translate(x, y)
  ctx.rotate(ang)
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  ctx.beginPath()
  ctx.moveTo(-s * 0.7, -s)
  ctx.lineTo(s * 0.7, 0)
  ctx.lineTo(-s * 0.7, s)
  if (outline) {
    ctx.strokeStyle = outline
    ctx.lineWidth = 3.2 * p.k
    ctx.stroke()
  }
  ctx.strokeStyle = color
  ctx.lineWidth = 1.6 * p.k
  ctx.stroke()
  ctx.restore()
}

/** 车体包络多边形（屏幕坐标） */
export function paintEnvelopes(p: Painter, polys: { x: number; y: number }[][]) {
  const { ctx } = p
  ctx.save()
  ctx.setLineDash([5, 4])
  ctx.strokeStyle = MAP_COLORS.envelope + '99'
  ctx.fillStyle = MAP_COLORS.envelope + '10'
  ctx.lineWidth = 1.2
  for (const poly of polys) {
    if (poly.length < 2) continue
    ctx.beginPath()
    poly.forEach((v, i) => (i === 0 ? ctx.moveTo(v.x, v.y) : ctx.lineTo(v.x, v.y)))
    ctx.closePath()
    ctx.fill()
    ctx.stroke()
  }
  ctx.restore()
}

/** 互斥区：成员车道下方的宽色带 + 名称 */
export function paintBlocks(p: Painter, blocks: { name: string; color?: string; segs: Seg[] }[]) {
  const { ctx } = p
  ctx.save()
  ctx.lineCap = 'round'
  for (const b of blocks) {
    const color = b.color ?? MAP_COLORS.block
    ctx.strokeStyle = color + '33'
    ctx.lineWidth = 18 * p.k
    let lx = 0
    let ly = 0
    for (const g of b.segs) {
      ctx.beginPath()
      ctx.moveTo(g.x1, g.y1)
      ctx.lineTo(g.x2, g.y2)
      ctx.stroke()
      lx += (g.x1 + g.x2) / 2
      ly += (g.y1 + g.y2) / 2
    }
    if (b.segs.length) {
      p.labels.push({ text: b.name, x: lx / b.segs.length, y: ly / b.segs.length - 26, color, size: 11, weight: 500, priority: 1, chip: true })
    }
  }
  ctx.restore()
}

/** 库位与停靠点之间的短连线 */
export function paintLink(p: Painter, x1: number, y1: number, x2: number, y2: number, color: string) {
  const { ctx } = p
  ctx.save()
  ctx.lineCap = 'round'
  ctx.lineWidth = 1.6
  ctx.strokeStyle = color + '66'
  ctx.beginPath()
  ctx.moveTo(x1, y1)
  ctx.lineTo(x2, y2)
  ctx.stroke()
  ctx.restore()
}

export type MarkState = 'normal' | 'hot' | 'selected'

/** 路径点 / 停车位 */
export function paintPoint(p: Painter, x: number, y: number, park: boolean, state: MarkState) {
  const { ctx, k } = p
  const on = state !== 'normal'
  if (state === 'selected') {
    ctx.beginPath()
    ctx.arc(x, y, (park ? 13 : 9) * k, 0, Math.PI * 2)
    ctx.fillStyle = 'rgba(37,99,235,0.16)'
    ctx.fill()
  }
  if (park) {
    const s = 15 * k
    ctx.save()
    ctx.shadowColor = 'rgba(15,23,42,0.18)'
    ctx.shadowBlur = 4
    ctx.shadowOffsetY = 1
    ctx.fillStyle = on ? MAP_COLORS.accent : MAP_COLORS.park
    roundRect(ctx, x - s / 2, y - s / 2, s, s, 4.5)
    ctx.fill()
    ctx.restore()
    ctx.strokeStyle = '#ffffff'
    ctx.lineWidth = 1.5
    roundRect(ctx, x - s / 2, y - s / 2, s, s, 4.5)
    ctx.stroke()
    ctx.fillStyle = '#ffffff'
    ctx.font = `700 ${9 * k}px ${FONT}`
    ctx.textAlign = 'center'
    ctx.textBaseline = 'middle'
    ctx.fillText('P', x, y + 0.5)
    ctx.textAlign = 'start'
    ctx.textBaseline = 'alphabetic'
    return
  }
  ctx.beginPath()
  ctx.arc(x, y, (state === 'selected' ? 5 : on ? 4.5 : 2.6) * k, 0, Math.PI * 2)
  ctx.fillStyle = on ? MAP_COLORS.accent : '#ffffff'
  ctx.fill()
  ctx.strokeStyle = on ? '#ffffff' : MAP_COLORS.node
  ctx.lineWidth = on ? 2 : 1.3
  ctx.stroke()
}

/** 库位：地图 POI 风格的圆形标记，颜色区分类型，白色图标。返回标记半径 */
export function paintLocation(p: Painter, x: number, y: number, kind: LocationKind, color: string, state: MarkState): number {
  const { ctx, k } = p
  const on = state !== 'normal'
  const r = (on ? 12.5 : 11) * k
  if (on) {
    ctx.beginPath()
    ctx.arc(x, y, r + 6, 0, Math.PI * 2)
    ctx.fillStyle = color + '24'
    ctx.fill()
  }
  ctx.save()
  ctx.shadowColor = 'rgba(15,23,42,0.22)'
  ctx.shadowBlur = 6
  ctx.shadowOffsetY = 2
  ctx.beginPath()
  ctx.arc(x, y, r, 0, Math.PI * 2)
  ctx.fillStyle = color
  ctx.fill()
  ctx.restore()
  ctx.beginPath()
  ctx.arc(x, y, r, 0, Math.PI * 2)
  ctx.strokeStyle = '#ffffff'
  ctx.lineWidth = 2
  ctx.stroke()
  const gs = 12 * k
  ctx.save()
  ctx.translate(x - gs / 2, y - gs / 2)
  ctx.scale(gs / 24, gs / 24)
  ctx.strokeStyle = '#ffffff'
  ctx.lineWidth = 2.4
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  for (const g of glyph(kind)) ctx.stroke(g)
  ctx.restore()
  if (state === 'selected') paintRing(p, x, y, r + 6)
  return r
}

/** 圆形标记占用的矩形，留一点余量 */
export function circleRect(x: number, y: number, r: number): Rect {
  return { x: x - r - 2, y: y - r - 2, w: r * 2 + 4, h: r * 2 + 4 }
}

/** 多站任务的站序号，画在该站停靠点上：当前要去的站实心，后面的站空心 */
export function paintStopBadge(p: Painter, x: number, y: number, n: number, current: boolean) {
  const { ctx, k } = p
  // 圆心就是这一站的停靠点：盖住点本身，一眼看出车停在哪
  const r = 9 * k
  const bx = x
  const by = y
  ctx.save()
  ctx.shadowColor = 'rgba(15,23,42,0.2)'
  ctx.shadowBlur = 4
  ctx.shadowOffsetY = 1
  ctx.beginPath()
  ctx.arc(bx, by, r, 0, Math.PI * 2)
  ctx.fillStyle = current ? MAP_COLORS.accent : '#ffffff'
  ctx.fill()
  ctx.restore()
  ctx.beginPath()
  ctx.arc(bx, by, r, 0, Math.PI * 2)
  ctx.strokeStyle = current ? '#ffffff' : MAP_COLORS.accent
  ctx.lineWidth = 1.5
  ctx.stroke()
  ctx.fillStyle = current ? '#ffffff' : MAP_COLORS.accent
  ctx.font = `700 ${10.5 * k}px ${FONT}`
  ctx.textAlign = 'center'
  ctx.textBaseline = 'middle'
  ctx.fillText(n > 0 ? String(n) : '✓', bx, by + 0.5)
  ctx.textAlign = 'start'
  ctx.textBaseline = 'alphabetic'
}

/** 选中环：主色细环 + 外圈淡光 */
export function paintRing(p: Painter, x: number, y: number, r: number, color = MAP_COLORS.accent) {
  const { ctx } = p
  ctx.save()
  ctx.beginPath()
  ctx.arc(x, y, r, 0, Math.PI * 2)
  ctx.strokeStyle = color
  ctx.lineWidth = 2
  ctx.stroke()
  ctx.beginPath()
  ctx.arc(x, y, r + 4, 0, Math.PI * 2)
  ctx.strokeStyle = color + '29'
  ctx.lineWidth = 4
  ctx.stroke()
  ctx.restore()
}

/** 高亮一串线段：光晕 → 白色描边 → 主色线，在灰色车道上清楚浮起 */
export function paintRoute(p: Painter, segs: Seg[], color: string, width: number, dash: number[] = []) {
  if (!segs.length) return
  const { ctx, k } = p
  const trace = () => {
    ctx.beginPath()
    let first = true
    for (const g of segs) {
      if (first) ctx.moveTo(g.x1, g.y1)
      else ctx.lineTo(g.x1, g.y1)
      ctx.lineTo(g.x2, g.y2)
      first = false
    }
  }
  ctx.save()
  ctx.lineCap = 'round'
  ctx.lineJoin = 'round'
  ctx.strokeStyle = color + '29'
  ctx.lineWidth = (width + 10) * k
  trace()
  ctx.stroke()
  ctx.strokeStyle = '#ffffff'
  ctx.lineWidth = (width + 3) * k
  trace()
  ctx.stroke()
  ctx.setLineDash(dash)
  ctx.strokeStyle = color
  ctx.lineWidth = width * k
  trace()
  ctx.stroke()
  ctx.restore()
}

/** 车辆：圆形定位标 + 朝向光锥 + 白色导航箭头。返回标记半径 */
export function paintVehicle(
  p: Painter,
  x: number,
  y: number,
  headingDeg: number,
  color: string,
  opts: { dim?: boolean; glow?: boolean; blocked?: boolean; hot?: boolean } = {},
): number {
  const { ctx } = p
  const s = p.k
  const R = 11 * s
  const heading = (-headingDeg * Math.PI) / 180
  if (!opts.dim) {
    const g = ctx.createRadialGradient(x, y, R * 0.6, x, y, R * 2.9)
    g.addColorStop(0, color + '50')
    g.addColorStop(1, color + '00')
    ctx.fillStyle = g
    ctx.beginPath()
    ctx.moveTo(x, y)
    ctx.arc(x, y, R * 2.9, heading - 0.5, heading + 0.5)
    ctx.closePath()
    ctx.fill()
  }
  if (opts.glow) {
    ctx.beginPath()
    ctx.arc(x, y, R + 7, 0, Math.PI * 2)
    ctx.fillStyle = color + '1f'
    ctx.fill()
  }
  ctx.save()
  ctx.shadowColor = 'rgba(15,23,42,0.28)'
  ctx.shadowBlur = 7
  ctx.shadowOffsetY = 2
  ctx.beginPath()
  ctx.arc(x, y, R, 0, Math.PI * 2)
  ctx.fillStyle = opts.dim ? '#ffffff' : color
  ctx.fill()
  ctx.restore()
  ctx.beginPath()
  ctx.arc(x, y, R, 0, Math.PI * 2)
  ctx.strokeStyle = opts.dim ? color : '#ffffff'
  ctx.lineWidth = opts.dim ? 2 : 2.5
  ctx.stroke()
  ctx.save()
  ctx.translate(x, y)
  ctx.rotate(heading)
  ctx.fillStyle = opts.dim ? color : '#ffffff'
  ctx.beginPath()
  ctx.moveTo(5.5 * s, 0)
  ctx.lineTo(-4 * s, -4.6 * s)
  ctx.lineTo(-1.6 * s, 0)
  ctx.lineTo(-4 * s, 4.6 * s)
  ctx.closePath()
  ctx.fill()
  ctx.restore()
  if (opts.blocked) {
    ctx.save()
    ctx.setLineDash([4, 3])
    ctx.strokeStyle = MAP_COLORS.locked
    ctx.lineWidth = 2
    ctx.beginPath()
    ctx.arc(x, y, R + 8, 0, Math.PI * 2)
    ctx.stroke()
    ctx.restore()
  } else if (opts.hot) {
    ctx.beginPath()
    ctx.arc(x, y, R + 6, 0, Math.PI * 2)
    ctx.strokeStyle = color + '66'
    ctx.lineWidth = 2
    ctx.stroke()
  }
  return R
}

// 标签通常只有一行高。只在相邻的水平带内检查碰撞，保留原有优先级和精确矩形判定。
function rectIndex() {
  const bands = new Map<number, Rect[]>()
  function visit(rect: Rect, insert: boolean) {
    const first = Math.floor(rect.y / 32)
    const last = Math.floor((rect.y + rect.h) / 32)
    if (!Number.isSafeInteger(first) || !Number.isSafeInteger(last)) return false
    for (let y = first; y <= last; y++) {
      const row = bands.get(y)
      if (insert) {
        if (row) row.push(rect)
        else bands.set(y, [rect])
      } else if (row?.some((other) => overlaps(other, rect))) return true
    }
    return false
  }
  return { add: (rect: Rect) => visit(rect, true), hits: (rect: Rect) => visit(rect, false) }
}

/** 标签：按优先级排布；重叠时换位置，仍放不下的低优先级标签不画 */
export function paintLabels(p: Painter) {
  const { ctx } = p
  const placed = rectIndex()
  const blocked = rectIndex()
  for (const rect of p.obstacles ?? []) blocked.add(rect)
  const hits = (r: Rect) => placed.hits(r) || blocked.hits(r)
  const queue = p.labels.sort((a, b) => b.priority - a.priority)
  p.labels = []
  for (const l of queue) {
    ctx.font = `${l.weight} ${l.size}px ${l.mono ? MONO : FONT}`
    const tw = ctx.measureText(l.text).width
    const padX = l.chip ? 7 : 2
    const dotW = l.dot ? 10 : 0
    const bw = tw + padX * 2 + dotW
    const bh = l.chip ? 20 : l.size + 4
    let rect: Rect = { x: l.x - bw / 2, y: l.y, w: bw, h: bh }
    if (hits(rect)) {
      const alts: Rect[] = l.dot
        ? [
            { x: l.x + 20, y: l.y + 20, w: bw, h: bh },
            { x: l.x - 20 - bw, y: l.y + 20, w: bw, h: bh },
            { x: l.x - bw / 2, y: l.y + 56, w: bw, h: bh },
          ]
        : l.anchorR
          ? [
              { x: l.x - bw / 2, y: l.y - l.anchorR * 2 - bh - 8, w: bw, h: bh },
              { x: l.x + l.anchorR + 6, y: l.y - l.anchorR - 4 - bh / 2, w: bw, h: bh },
              { x: l.x - l.anchorR - 6 - bw, y: l.y - l.anchorR - 4 - bh / 2, w: bw, h: bh },
            ]
          : []
      const free = alts.find((a) => !hits(a))
      if (free) rect = free
    }
    // 选中 / 悬停的（优先级 ≥ 9）一定显示；车辆名（≥ 6）只避让其他标签，可以压在库位图标上；
    // 其余放不下就隐藏，悬停时再显示
    if (l.priority < 9) {
      const clash = l.priority >= 6 ? placed.hits(rect) : hits(rect)
      if (clash) continue
    }
    placed.add({ x: rect.x - 2, y: rect.y - 1, w: rect.w + 4, h: rect.h + 2 })
    ctx.textBaseline = 'middle'
    ctx.textAlign = 'left'
    const cy = rect.y + bh / 2
    if (l.chip) {
      ctx.save()
      ctx.shadowColor = 'rgba(15,23,42,0.10)'
      ctx.shadowBlur = 4
      ctx.shadowOffsetY = 1
      ctx.fillStyle = '#ffffff'
      roundRect(ctx, rect.x, rect.y, bw, bh, bh / 2)
      ctx.fill()
      ctx.restore()
      ctx.strokeStyle = 'rgba(17,24,39,0.10)'
      ctx.lineWidth = 1
      roundRect(ctx, rect.x + 0.5, rect.y + 0.5, bw - 1, bh - 1, bh / 2 - 0.5)
      ctx.stroke()
      if (l.dot) {
        ctx.beginPath()
        ctx.arc(rect.x + padX + 3, cy, 3, 0, Math.PI * 2)
        ctx.fillStyle = l.dot
        ctx.fill()
      }
      ctx.fillStyle = MAP_COLORS.label
      ctx.fillText(l.text, rect.x + padX + dotW, cy + 0.5)
    } else {
      ctx.lineWidth = 3.5
      ctx.lineJoin = 'round'
      ctx.strokeStyle = 'rgba(251,251,252,0.95)'
      ctx.strokeText(l.text, rect.x + padX, cy + 0.5)
      ctx.fillStyle = l.color
      ctx.fillText(l.text, rect.x + padX, cy + 0.5)
    }
  }
  ctx.textAlign = 'start'
  ctx.textBaseline = 'alphabetic'
}
