// 实时监控地图渲染器（v3）
// 绘制原语与视图换算在 shared/mapPaint、shared/mapViewport，与地图编辑器共用。
// 原则：颜色只留给车辆状态与"出问题的地方"；路网是安静的灰色车道。
import type { OrderState, PlantModel, Triple, VehicleState } from './api'
import { ACTIVE_ORDER_STATES, BLOCK_CONFIRM_MS, findNextBlockedStep, remainingSteps } from '../shared/orderInsights'
import { LOCATION_KIND_COLOR, locationKind, VEHICLE_STATUS, vehicleStatus } from '../shared/vehicleStatus'
import {
  circleRect,
  distanceToSegment,
  MAP_COLORS,
  paintBlocks,
  paintDots,
  paintEnvelopes,
  paintLabels,
  paintLanes,
  paintLink,
  paintLocation,
  paintPoint,
  paintRing,
  paintRoute,
  paintStopBadge,
  paintVehicle,
  type LaneSeg,
  type Painter,
  type Seg,
} from '../shared/mapPaint'
import { createViewport, syncCanvasSize } from '../shared/mapViewport'

export type MapSelection =
  | { kind: 'vehicle'; name: string }
  | { kind: 'point'; name: string }
  | { kind: 'path'; name: string }
  | { kind: 'location'; name: string }

export interface MapLayers {
  locationLabels: boolean
  vehicleLabels: boolean
  pointNames: boolean
  blocks: boolean
  envelopes: boolean
  directions: boolean
}

interface BlockedInfo {
  sourcePoint: string
  destinationPoint: string
  blocker: VehicleState
}


export function createRenderer(canvas: HTMLCanvasElement) {
  let ctx = canvas.getContext('2d')!
  const vp = createViewport(canvas, { x: 76, top: 44, bottom: 64 })

  let model: PlantModel | null = null
  let vehicles = new Map<string, VehicleState>()
  let orders = new Map<string, OrderState>()
  let selection: MapSelection | null = null
  let hover: MapSelection | null = null
  let previewDest: string | null = null
  /** 派车前预览：车辆当前点到目的地的估算路线 */
  let previewRoute: { points: string[]; color: string } | null = null
  /** 让行选点：候选空位（带序号）和当前选中的那个 */
  let yieldPick: { vehicle: string; candidates: string[]; chosen: string | null; route: string[] } | null = null
  const blockedSince = new Map<string, number>()
  const pointPos = new Map<string, Triple>()
  const pathsByName = new Map<string, PlantModel['paths'][number]>()
  const network = document.createElement('canvas')
  let networkLabels: Painter['labels'] = []
  let networkKey = ''
  let frame: number | null = null
  let blockTimer: number | null = null
  const layers: MapLayers = {
    locationLabels: true,
    vehicleLabels: true,
    pointNames: false,
    blocks: false,
    envelopes: false,
    directions: true,
  }

  const S = (p: { x: number; y: number }) => [vp.sx(p.x), vp.sy(p.y)] as const
  const segOf = (a: string | undefined, b: string | undefined): Seg | null => {
    const pa = a ? pointPos.get(a) : undefined
    const pb = b ? pointPos.get(b) : undefined
    if (!pa || !pb) return null
    return { x1: vp.sx(pa.x), y1: vp.sy(pa.y), x2: vp.sx(pb.x), y2: vp.sy(pb.y) }
  }
  const segsOf = (steps: { sourcePoint?: string; destinationPoint?: string }[]) =>
    steps.map((st) => segOf(st.sourcePoint, st.destinationPoint)).filter((g): g is Seg => g !== null)

  function indexPoints() {
    pointPos.clear()
    pathsByName.clear()
    networkKey = ''
    for (const path of model?.paths ?? []) pathsByName.set(path.name, path)
    for (const p of model?.points ?? []) pointPos.set(p.name, p.position)
  }

  function fit() {
    if (!model) return
    vp.fit([...model.points.map((p) => p.position), ...model.locations.map((l) => l.position)])
  }

  function resize() {
    ctx = syncCanvasSize(canvas)
    fit()
    draw()
  }

  function draw() {
    if (frame !== null) return
    frame = window.requestAnimationFrame(() => {
      frame = null
      paint()
    })
  }

  // 路网、连线和点位跟随视口、图层及高亮变化。车辆和订单增量只重绘动态部分。
  function paintNetwork(p: Painter, model: PlantModel, w: number, h: number) {
    paintDots(p, w, h, 2000 * vp.pxPerUnit(), vp.sx(0), vp.sy(0))

    if (layers.envelopes) {
      paintEnvelopes(
        p,
        model.paths.flatMap((path) =>
          (path.vehicleEnvelopes ?? []).map((env) => env.vertices.map((v) => ({ x: vp.sx(v.x), y: vp.sy(v.y) }))),
        ),
      )
    }
    if (layers.blocks) {
      paintBlocks(
        p,
        model.blocks.map((b) => ({
          name: b.name,
          color: b.layout?.color,
          segs: b.memberNames
            .map((m) => pathsByName.get(m))
            .map((path) => (path ? segOf(path.srcPointName, path.destPointName) : null))
            .filter((g): g is Seg => g !== null),
        })),
      )
    }

    const lanes: LaneSeg[] = []
    for (const path of model.paths) {
      const g = segOf(path.srcPointName, path.destPointName)
      if (!g) continue
      lanes.push({
        ...g,
        locked: !!path.locked,
        hot: hover?.kind === 'path' && hover.name === path.name,
        forward: (path.maxVelocity ?? 1) > 0,
        reversible: (path.maxReverseVelocity ?? 0) > 0,
      })
    }
    paintLanes(p, lanes, layers.directions)

    for (const loc of model.locations) {
      const color = loc.locked ? MAP_COLORS.locked : LOCATION_KIND_COLOR[locationKind(loc.typeName)]
      const [lx, ly] = S(loc.position)
      for (const link of loc.links ?? []) {
        const pt = pointPos.get(link.pointName)
        if (pt) paintLink(p, lx, ly, vp.sx(pt.x), vp.sy(pt.y), color)
      }
    }

    for (const pt of model.points) {
      const [x, y] = S(pt.position)
      const isSel = selection?.kind === 'point' && selection.name === pt.name
      const isHot = hover?.kind === 'point' && hover.name === pt.name
      paintPoint(p, x, y, pt.type === 'PARK_POSITION', isSel ? 'selected' : isHot ? 'hot' : 'normal')
      if (layers.pointNames || isSel || isHot) {
        p.labels.push({
          text: pt.name,
          x,
          y: y + 8 * p.k,
          color: MAP_COLORS.labelMuted,
          size: 10.5,
          weight: 400,
          priority: isSel || isHot ? 4 : 0,
          mono: true,
        })
      }
    }

  }

  function paint() {
    const { w, h } = vp.size()
    ctx.fillStyle = MAP_COLORS.bg
    ctx.fillRect(0, 0, w, h)
    if (!model || !vp.ready) return
    const key = JSON.stringify([
      canvas.width, canvas.height, w, h, vp.sx(0), vp.sy(0), vp.pxPerUnit(), vp.zoom, layers,
      selection?.kind === 'point' ? selection.name : null,
      hover?.kind === 'point' || hover?.kind === 'path' ? hover : null,
    ])
    if (key !== networkKey) {
      network.width = canvas.width
      network.height = canvas.height
      const background = network.getContext('2d')!
      background.setTransform(ctx.getTransform())
      networkLabels = []
      paintNetwork({ ctx: background, k: vp.k, zoom: vp.zoom, labels: networkLabels }, model, w, h)
      networkKey = key
    }
    ctx.drawImage(network, 0, 0, w, h)
    const p: Painter = { ctx, k: vp.k, zoom: vp.zoom, labels: [...networkLabels], obstacles: [] }
    // 一次只高亮一条路线：正在预览派车或让行时，先收起选中车辆原来的路线
    if (!previewRoute && !yieldPick) drawActiveRoute(p)
    if (previewRoute && previewRoute.points.length > 1) {
      paintRoute(p, segsOf(pairs(previewRoute.points)), previewRoute.color, 3.5, [8, 6])
    }
    if (yieldPick?.route.length) paintRoute(p, segsOf(pairs(yieldPick.route)), MAP_COLORS.accent, 3.5, [8, 6])
    const blocked = computeBlockedVehicles()
    const seen = new Set<string>()
    for (const info of blocked.values()) {
      const key = `${info.sourcePoint}->${info.destinationPoint}`
      if (seen.has(key)) continue
      seen.add(key)
      paintRoute(p, segsOf([info]), MAP_COLORS.locked, 2.5, [7, 5])
    }

    for (const loc of model.locations) {
      const [x, y] = S(loc.position)
      const kind = locationKind(loc.typeName)
      const color = loc.locked ? MAP_COLORS.locked : LOCATION_KIND_COLOR[kind]
      const isSel = selection?.kind === 'location' && selection.name === loc.name
      const isHot = (hover?.kind === 'location' && hover.name === loc.name) || previewDest === loc.name
      const r = paintLocation(p, x, y, kind, color, isSel ? 'selected' : isHot ? 'hot' : 'normal')
      p.obstacles!.push(circleRect(x, y, r))
      if (previewDest === loc.name && !isSel) paintRing(p, x, y, r + 6)
      if (layers.locationLabels || isSel || isHot) {
        p.labels.push({
          text: loc.name,
          x,
          y: y + r + 4,
          color: loc.locked ? MAP_COLORS.locked : MAP_COLORS.label,
          size: 11.5,
          weight: 500,
          priority: isSel || isHot ? 5 : 2,
          anchorR: r,
        })
      }
    }

    for (const v of vehicles.values()) {
      const pos = vehiclePos(v)
      if (!pos) continue
      const [x, y] = S(pos)
      const status = vehicleStatus(v)
      const isBlocked = blocked.has(v.name)
      const color = isBlocked ? MAP_COLORS.locked : VEHICLE_STATUS[status].color
      const ang = typeof v.orientationAngle === 'number' ? v.orientationAngle : Number(v.orientationAngle) || 0
      const isSel = selection?.kind === 'vehicle' && selection.name === v.name
      const isHot = hover?.kind === 'vehicle' && hover.name === v.name
      const R = paintVehicle(p, x, y, ang, color, {
        dim: status === 'offline' || status === 'standby',
        glow: status === 'executing' || isBlocked,
        blocked: isBlocked,
        hot: isHot,
      })
      if (isSel) paintRing(p, x, y, R + 7)
      p.obstacles!.push(circleRect(x, y, R))
      if (layers.vehicleLabels || isSel || isHot) {
        p.labels.push({
          text: v.name,
          x,
          y: y - R - 28,
          color,
          size: 11.5,
          weight: 600,
          priority: isSel || isHot ? 9 : 6,
          chip: true,
          dot: color,
        })
      }
    }

    if (yieldPick) {
      yieldPick.candidates.forEach((name, i) => {
        const pos = pointPos.get(name)
        if (!pos) return
        const [x, y] = S(pos)
        paintStopBadge(p, x, y, i + 1, name === yieldPick!.chosen)
      })
      if (yieldPick.chosen && !yieldPick.candidates.includes(yieldPick.chosen)) {
        const pos = pointPos.get(yieldPick.chosen)
        if (pos) {
          const [x, y] = S(pos)
          paintStopBadge(p, x, y, 0, true)
        }
      }
    }

    if (selection?.kind === 'path') {
      const path = pathsByName.get(selection.name)
      const g = path ? segOf(path.srcPointName, path.destPointName) : null
      if (g) paintRoute(p, [g], MAP_COLORS.accent, 3)
    }

    paintLabels(p)
  }

  /** 选中车辆时画出当前订单剩余路线 */
  function drawActiveRoute(p: Painter) {
    if (selection?.kind !== 'vehicle') return
    const name = selection.name
    const v = vehicles.get(name)
    const order = [...orders.values()].find((o) => o.processingVehicle === name && ACTIVE_ORDER_STATES.includes(o.state))
    if (!order) return
    const steps = remainingSteps(order)
    if (!steps.length) return
    paintRoute(p, segsOf(steps), v ? VEHICLE_STATUS[vehicleStatus(v)].color : MAP_COLORS.accent, 4)
    // 多站任务：后面的每一站在路线上打一个序号
    const drives = order.driveOrders ?? []
    if (drives.length > 1) {
      const cur = Math.max(0, order.currentDriveOrderIndex ?? 0)
      drives.forEach((d, i) => {
        if (i < cur) return
        const last = d.route?.steps?.at(-1)?.destinationPoint
        const pos = last ? pointPos.get(last) : undefined
        if (!pos) return
        const [x, y] = S(pos)
        paintStopBadge(p, x, y, i + 1, i === cur)
      })
    }
  }

  function pairs(points: string[]) {
    const out: { sourcePoint: string; destinationPoint: string }[] = []
    for (let i = 1; i < points.length; i++) out.push({ sourcePoint: points[i - 1], destinationPoint: points[i] })
    return out
  }

  function computeBlockedVehicles(): Map<string, BlockedInfo> {
    const blocked = new Map<string, BlockedInfo>()
    const activeBlocked = new Set<string>()
    let nextCheck = Infinity
    const all = [...vehicles.values()]
    const now = Date.now()
    for (const v of all) {
      if (!v.transportOrder) continue
      const order = orders.get(v.transportOrder)
      if (!order || !ACTIVE_ORDER_STATES.includes(order.state)) continue
      const info = findNextBlockedStep(order, v, all)
      if (!info) continue
      activeBlocked.add(v.name)
      const since = blockedSince.get(v.name) ?? now
      blockedSince.set(v.name, since)
      if (now - since < BLOCK_CONFIRM_MS) {
        nextCheck = Math.min(nextCheck, since + BLOCK_CONFIRM_MS - now)
      } else {
        blocked.set(v.name, { sourcePoint: info.sourcePoint, destinationPoint: info.destinationPoint, blocker: info.blocker })
      }
    }
    for (const name of blockedSince.keys()) if (!activeBlocked.has(name)) blockedSince.delete(name)
    if (blockTimer !== null) window.clearTimeout(blockTimer)
    blockTimer = Number.isFinite(nextCheck) ? window.setTimeout(draw, nextCheck) : null
    return blocked
  }

  function pick(clientX: number, clientY: number): MapSelection | null {
    if (!model || !vp.ready) return null
    const rect = canvas.getBoundingClientRect()
    const px = clientX - rect.left
    const py = clientY - rect.top
    if (px < 0 || py < 0 || px > rect.width || py > rect.height) return null
    const near = (pos: Triple, limit: number) => {
      const [x, y] = S(pos)
      return Math.hypot(px - x, py - y) <= limit * vp.k
    }
    for (const v of vehicles.values()) {
      const pos = vehiclePos(v)
      if (pos && near(pos, 16)) return { kind: 'vehicle', name: v.name }
    }
    for (const loc of model.locations) if (near(loc.position, 14)) return { kind: 'location', name: loc.name }
    for (const pt of model.points) if (near(pt.position, 8)) return { kind: 'point', name: pt.name }
    let best: { name: string; d: number } | null = null
    for (const path of model.paths) {
      const g = segOf(path.srcPointName, path.destPointName)
      if (!g) continue
      const d = distanceToSegment(px, py, g.x1, g.y1, g.x2, g.y2)
      if (d <= 7 && (!best || d < best.d)) best = { name: path.name, d }
    }
    return best ? { kind: 'path', name: best.name } : null
  }

  function vehiclePos(v: VehicleState): Triple | null {
    if (v.precisePosition && v.precisePosition.x !== undefined) return v.precisePosition
    if (!v.currentPosition) return null
    return pointPos.get(v.currentPosition) ?? null
  }

  return {
    setModel(m: PlantModel) {
      model = m
      indexPoints()
      fit()
      draw()
    },
    setVehicles(vs: VehicleState[]) {
      vehicles = new Map(vs.map((v) => [v.name, v]))
      draw()
    },
    upsertVehicle(v: VehicleState) {
      vehicles.set(v.name, v)
      draw()
    },
    setOrders(os: OrderState[]) {
      orders = new Map(os.map((o) => [o.name, o]))
      draw()
    },
    upsertOrder(o: OrderState) {
      orders.set(o.name, o)
      draw()
    },
    getOrders: () => [...orders.values()],
    setSelection(sel: MapSelection | null) {
      selection = sel
      draw()
    },
    setHover(sel: MapSelection | null) {
      const changed = JSON.stringify(sel) !== JSON.stringify(hover)
      hover = sel
      if (changed) draw()
    },
    setPreviewDest(name: string | null) {
      previewDest = name
      draw()
    },
    setPreviewRoute(r: { points: string[]; color: string } | null) {
      previewRoute = r
      draw()
    },
    setYieldPick(y: { vehicle: string; candidates: string[]; chosen: string | null; route: string[] } | null) {
      yieldPick = y
      draw()
    },
    /** 屏幕坐标下最近的路径点（选让行位置用） */
    pickPoint(clientX: number, clientY: number): string | null {
      if (!model || !vp.ready) return null
      const rect = canvas.getBoundingClientRect()
      const px = clientX - rect.left
      const py = clientY - rect.top
      let best: { name: string; d: number } | null = null
      for (const pt of model.points) {
        const d = Math.hypot(px - vp.sx(pt.position.x), py - vp.sy(pt.position.y))
        if (d <= 14 * vp.k && (!best || d < best.d)) best = { name: pt.name, d }
      }
      return best?.name ?? null
    },
    setLayers(next: Partial<MapLayers>) {
      Object.assign(layers, next)
      draw()
    },
    getLayers: () => ({ ...layers }),
    zoomIn: () => {
      vp.zoomAt(1.25)
      draw()
    },
    zoomOut: () => {
      vp.zoomAt(0.8)
      draw()
    },
    zoomAt(factor: number, cx?: number, cy?: number) {
      vp.zoomAt(factor, cx, cy)
      draw()
    },
    panBy(dx: number, dy: number) {
      vp.panBy(dx, dy)
      draw()
    },
    resetView() {
      vp.reset()
      draw()
    },
    centerOn(pos: Triple) {
      vp.centerOn(pos)
      draw()
    },
    vehiclePosition: (name: string) => {
      const v = vehicles.get(name)
      return v ? vehiclePos(v) : null
    },
    onViewChange(fn: (zoom: number) => void) {
      vp.onChange(fn)
    },
    dispose() {
      if (frame !== null) window.cancelAnimationFrame(frame)
      if (blockTimer !== null) window.clearTimeout(blockTimer)
      network.width = network.height = 0
    },
    pick,
    resize,
  }
}
