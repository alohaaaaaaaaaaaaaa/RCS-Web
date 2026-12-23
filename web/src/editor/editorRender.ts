// 地图编辑器画布：与实时监控共用 shared/mapPaint 的画法，在上面叠加编辑态
// （选中/多选、互斥区候选、连线预览、包络绘制、框选、底图、配准标记）。
import { LOCATION_KIND_COLOR, locationKind } from '../shared/vehicleStatus'
import {
  MAP_COLORS,
  paintBlocks,
  paintDots,
  paintEnvelopes,
  paintLabels,
  paintLaneArrows,
  paintLanes,
  paintLink,
  paintLocation,
  paintPoint,
  projectLanes,
  type LaneSeg,
  type Painter,
  type Seg,
} from '../shared/mapPaint'
import type { Viewport } from '../shared/mapViewport'
import { planLink, type PathLink } from '../shared/pathDirections'

export interface EdPoint {
  name: string
  position: { x: number; y: number }
  type: string
}
export interface EdPath extends PathLink {
  vehicleEnvelopes?: { vertices: { x: number; y: number }[] }[]
}
export interface EdLocation {
  name: string
  typeName?: string
  position: { x: number; y: number }
  links?: { pointName: string }[]
  locked?: boolean
}
export interface EdModel {
  points: EdPoint[]
  paths: EdPath[]
  locations: EdLocation[]
  blocks?: { name: string; memberNames: string[]; layout?: { color?: string } }[]
}

export interface Basemap {
  assetId?: string
  /** 旧草稿兼容；新上传不再写入这个字段。 */
  dataUrl?: string
  width?: number
  height?: number
  opacity: number
  scale: number
  offsetX: number
  offsetY: number
  cal?: { angle: number; scale: number; tx: number; ty: number } | null
}

export interface EditorScene {
  model: EdModel
  /** 图层：返回 null 表示隐藏，数字为透明度 */
  pathAlpha: (p: EdPath) => number | null
  pointAlpha: (p: EdPoint) => number | null
  locAlpha: (l: EdLocation) => number | null
  selectedPoint: string | null
  selectedPoints: Set<string>
  selectedPath: string | null
  selectedLoc: string | null
  blockSel: Set<string>
  hover: { kind: 'point' | 'path' | 'location'; name: string } | null
  /** 连线工具：起点与光标 */
  linkFrom: string | null
  linkBoth: boolean
  cursor: { x: number; y: number } | null
  /** 加点 / 加库位工具：在光标处画幽灵标记 */
  ghost: 'point' | 'location' | null
  envelopeVertices: { x: number; y: number }[]
  marquee: { x1: number; y1: number; x2: number; y2: number } | null
  basemap: Basemap | null
  basemapImg: HTMLImageElement | null
  calMarks: { x: number; y: number }[]
  showEnvelopes: boolean
  showLocationNames: boolean
  showPointNames: boolean
  showDirections: boolean
}

export function paintEditor(ctx: CanvasRenderingContext2D, vp: Viewport, scene: EditorScene) {
  const { w, h } = vp.size()
  ctx.clearRect(0, 0, w, h)
  ctx.fillStyle = MAP_COLORS.bg
  ctx.fillRect(0, 0, w, h)
  if (!vp.ready) return
  const m = scene.model
  const p: Painter = { ctx, k: vp.k, labels: [] }
  const pos = new Map(m.points.map((pt) => [pt.name, pt.position]))
  const S = (q: { x: number; y: number }) => [vp.sx(q.x), vp.sy(q.y)] as const
  const segOf = (a: string, b: string): Seg | null => {
    const pa = pos.get(a)
    const pb = pos.get(b)
    return pa && pb ? { x1: vp.sx(pa.x), y1: vp.sy(pa.y), x2: vp.sx(pb.x), y2: vp.sy(pb.y) } : null
  }

  paintDots(p, w, h, 2000 * vp.pxPerUnit(), vp.sx(0), vp.sy(0))
  paintBasemap(ctx, vp, scene)

  // 吸附到已有线段时，把已有箭头和新增箭头一起排版，落笔前后位置保持一致。
  const targetName = scene.hover?.kind === 'point' ? scene.hover.name : null
  const plan = scene.linkFrom && targetName ? planLink(m.paths, scene.linkFrom, targetName, scene.linkBoth) : null
  const upgrade = plan?.action === 'upgrade' && scene.pathAlpha(plan.match) === 1 ? plan.match : null
  const otherSide = plan?.action === 'create' ? new Set(plan.existing.filter((path) => scene.pathAlpha(path) !== null)) : null
  const previewArrows: LaneSeg['arrows'] = scene.linkBoth ? 'both' : otherSide?.size ? 'out' : undefined

  // 互斥区和包络随路径显隐，在双向车道合并或拆分前保留可见成员的完整线段。
  const visibleSegments = m.blocks?.length ? new Map<string, Seg>() : null
  const envelopes: { x: number; y: number }[][] = []
  const lanes = projectLanes(m.paths, (path) => {
    const alpha = scene.pathAlpha(path)
    if (alpha === null) return null
    const g = segOf(path.srcPointName, path.destPointName)
    if (!g) return null
    visibleSegments?.set(path.name, g)
    if (scene.showEnvelopes && path.vehicleEnvelopes) {
      for (const env of path.vehicleEnvelopes) {
        envelopes.push(env.vertices.map((v) => ({ x: vp.sx(v.x), y: vp.sy(v.y) })))
      }
    }
    return {
      ...g,
      alpha,
      arrows: path === upgrade ? 'none' : otherSide?.has(path) ? 'out' : undefined,
      hot: scene.hover?.kind === 'path' && scene.hover.name === path.name,
      selected: scene.selectedPath === path.name,
      candidate: scene.blockSel.has(path.name),
    }
  })
  if (visibleSegments && m.blocks) {
    paintBlocks(p, m.blocks.map((b) => ({
      name: b.name,
      color: b.layout?.color,
      segs: b.memberNames.flatMap((name) => visibleSegments.get(name) ?? []),
    })))
  }
  if (envelopes.length) paintEnvelopes(p, envelopes)
  paintLanes(p, lanes, scene.showDirections)

  // 包络绘制中
  if (scene.envelopeVertices.length) {
    ctx.save()
    ctx.strokeStyle = MAP_COLORS.envelope
    ctx.fillStyle = MAP_COLORS.envelope + '1a'
    ctx.lineWidth = 2
    ctx.setLineDash([5, 4])
    ctx.beginPath()
    scene.envelopeVertices.forEach((v, i) => (i === 0 ? ctx.moveTo(vp.sx(v.x), vp.sy(v.y)) : ctx.lineTo(vp.sx(v.x), vp.sy(v.y))))
    if (scene.cursor) ctx.lineTo(scene.cursor.x, scene.cursor.y)
    if (scene.envelopeVertices.length >= 2) ctx.closePath()
    ctx.fill()
    ctx.stroke()
    ctx.setLineDash([])
    for (const v of scene.envelopeVertices) {
      ctx.beginPath()
      ctx.arc(vp.sx(v.x), vp.sy(v.y), 4, 0, Math.PI * 2)
      ctx.fillStyle = '#ffffff'
      ctx.fill()
      ctx.strokeStyle = MAP_COLORS.envelope
      ctx.lineWidth = 2
      ctx.stroke()
    }
    ctx.restore()
  }

  // 库位 → 停靠点连线
  for (const loc of m.locations) {
    const alpha = scene.locAlpha(loc)
    if (alpha === null) continue
    const color = loc.locked ? MAP_COLORS.locked : LOCATION_KIND_COLOR[locationKind(loc.typeName ?? '')]
    const [lx, ly] = S(loc.position)
    ctx.save()
    ctx.globalAlpha = alpha
    for (const link of loc.links ?? []) {
      const pt = pos.get(link.pointName)
      if (pt) paintLink(p, lx, ly, vp.sx(pt.x), vp.sy(pt.y), color)
    }
    ctx.restore()
  }

  // 连线预览吸附到可选终点，沿用实际路径的箭头位置。
  if (scene.linkFrom && scene.cursor && (!plan || plan.action === 'create' || upgrade)) {
    const a = pos.get(scene.linkFrom)
    if (a) {
      const target = targetName ? pos.get(targetName) : null
      const [x1, y1] = S(a)
      const [x2, y2] = target ? S(target) : [scene.cursor.x, scene.cursor.y]
      ctx.save()
      ctx.strokeStyle = MAP_COLORS.accent
      ctx.lineWidth = 2.5
      ctx.lineCap = 'round'
      ctx.setLineDash([6, 5])
      ctx.beginPath()
      ctx.moveTo(x1, y1)
      ctx.lineTo(x2, y2)
      ctx.stroke()
      ctx.restore()
      if (scene.showDirections) {
        paintLaneArrows(p, { x1, y1, x2, y2, preview: true, locked: upgrade?.locked, arrows: previewArrows })
      }
    }
  }

  for (const pt of m.points) {
    const alpha = scene.pointAlpha(pt)
    if (alpha === null) continue
    const [x, y] = S(pt.position)
    const sel = pt.name === scene.selectedPoint || scene.selectedPoints.has(pt.name) || pt.name === scene.linkFrom
    const hot = scene.hover?.kind === 'point' && scene.hover.name === pt.name
    ctx.save()
    ctx.globalAlpha = alpha
    paintPoint(p, x, y, pt.type === 'PARK_POSITION', sel ? 'selected' : hot ? 'hot' : 'normal')
    if (scene.showPointNames || sel || hot) {
      p.labels.push({ text: pt.name, x, y: y + 9 * p.k, color: MAP_COLORS.labelMuted, size: 10.5, weight: 400, priority: sel || hot ? 7 : 0, mono: true })
    }
    ctx.restore()
  }

  for (const loc of m.locations) {
    const alpha = scene.locAlpha(loc)
    if (alpha === null) continue
    const [x, y] = S(loc.position)
    const kind = locationKind(loc.typeName ?? '')
    const color = loc.locked ? MAP_COLORS.locked : LOCATION_KIND_COLOR[kind]
    const sel = loc.name === scene.selectedLoc
    const hot = scene.hover?.kind === 'location' && scene.hover.name === loc.name
    ctx.save()
    ctx.globalAlpha = alpha
    const r = paintLocation(p, x, y, kind, color, sel ? 'selected' : hot ? 'hot' : 'normal')
    // 没有停靠点的库位：右上角警示点（预检会告警）
    if (!(loc.links ?? []).length) {
      ctx.beginPath()
      ctx.arc(x + r * 0.75, y - r * 0.75, 4, 0, Math.PI * 2)
      ctx.fillStyle = '#e5484d'
      ctx.fill()
      ctx.strokeStyle = '#ffffff'
      ctx.lineWidth = 1.5
      ctx.stroke()
    }
    if (scene.showLocationNames || sel || hot) {
      p.labels.push({ text: loc.name, x, y: y + r + 4, color: loc.locked ? MAP_COLORS.locked : MAP_COLORS.label, size: 11.5, weight: 500, priority: sel || hot ? 8 : 2, anchorR: r })
    }
    ctx.restore()
  }

  // 加点 / 加库位：光标处的半透明预览
  if (scene.ghost && scene.cursor && !scene.hover) {
    ctx.save()
    ctx.globalAlpha = 0.55
    if (scene.ghost === 'point') paintPoint(p, scene.cursor.x, scene.cursor.y, false, 'hot')
    else paintLocation(p, scene.cursor.x, scene.cursor.y, 'transfer', LOCATION_KIND_COLOR.transfer, 'normal')
    ctx.restore()
  }

  for (const c of scene.calMarks) {
    const x = vp.sx(c.x)
    const y = vp.sy(c.y)
    ctx.save()
    ctx.strokeStyle = '#e5484d'
    ctx.lineWidth = 2
    ctx.beginPath()
    ctx.moveTo(x - 9, y)
    ctx.lineTo(x + 9, y)
    ctx.moveTo(x, y - 9)
    ctx.lineTo(x, y + 9)
    ctx.stroke()
    ctx.beginPath()
    ctx.arc(x, y, 5, 0, Math.PI * 2)
    ctx.stroke()
    ctx.restore()
  }

  if (scene.marquee) {
    const q = scene.marquee
    const x = Math.min(q.x1, q.x2)
    const y = Math.min(q.y1, q.y2)
    const mw = Math.abs(q.x2 - q.x1)
    const mh = Math.abs(q.y2 - q.y1)
    ctx.save()
    ctx.fillStyle = 'rgba(37,99,235,0.07)'
    ctx.fillRect(x, y, mw, mh)
    ctx.strokeStyle = MAP_COLORS.accent
    ctx.lineWidth = 1
    ctx.setLineDash([4, 3])
    ctx.strokeRect(x + 0.5, y + 0.5, mw, mh)
    ctx.restore()
  }

  paintLabels(p)
}

function paintBasemap(ctx: CanvasRenderingContext2D, vp: Viewport, scene: EditorScene) {
  const bm = scene.basemap
  const img = scene.basemapImg
  if (!bm || !img) return
  const u = vp.pxPerUnit()
  ctx.save()
  ctx.globalAlpha = bm.opacity
  if (bm.cal) {
    const c = bm.cal
    ctx.translate(vp.sx(c.tx), vp.sy(c.ty))
    ctx.scale(u * c.scale, u * c.scale)
    ctx.rotate(c.angle)
    // 底图坐标原点在左下角：把图片放到 -height，保持正立。
    ctx.drawImage(img, 0, -img.height)
  } else {
    const x = vp.sx(bm.offsetX)
    const y = vp.sy(bm.offsetY + img.height * bm.scale)
    ctx.drawImage(img, x, y, img.width * bm.scale * u, img.height * bm.scale * u)
  }
  ctx.restore()
}
