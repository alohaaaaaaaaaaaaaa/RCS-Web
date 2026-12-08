<script setup lang="ts">
// 静态小地图：用和监控页同一套画法，标出一辆车的位置（可选：高亮一个点、画一段路线）。
// 只看不交互，用于车辆管理等需要"一眼看出车在哪"的地方。
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { PlantModel } from '../monitor/api'
import { LOCATION_KIND_COLOR, locationKind } from './vehicleStatus'
import {
  MAP_COLORS,
  paintLanes,
  paintLocation,
  paintPoint,
  paintRing,
  paintRoute,
  paintVehicle,
  type LaneSeg,
  type Painter,
} from './mapPaint'
import { createViewport } from './mapViewport'
import { useI18n } from '../i18n'

const { t } = useI18n()
const props = withDefaults(
  defineProps<{
    model: PlantModel | null
    /** 车辆位置（毫米，和地图同一坐标系）与朝向（度） */
    marker?: { x: number; y: number; theta?: number } | null
    markerColor?: string
    /** 高亮的点（例如车辆上报的当前点） */
    highlight?: string | null
    /** 按顺序经过的点名，画成路线 */
    route?: string[]
    /** 以车辆为中心放大的倍数；不传则显示整张地图 */
    focus?: number
  }>(),
  { marker: null, markerColor: MAP_COLORS.accent, highlight: null, route: () => [], focus: 0 },
)

const canvas = ref<HTMLCanvasElement | null>(null)
let ctx: CanvasRenderingContext2D | null = null
let vp: ReturnType<typeof createViewport> | null = null
let ro: ResizeObserver | null = null

function draw() {
  const el = canvas.value
  const m = props.model
  if (!el || !ctx || !vp) return
  const { w, h } = vp.size()
  ctx.clearRect(0, 0, w, h)
  ctx.fillStyle = MAP_COLORS.bg
  ctx.fillRect(0, 0, w, h)
  if (!m?.points.length) return
  if (!vp.fit([...m.points.map((p) => p.position), ...m.locations.map((l) => l.position)])) return
  vp.reset()
  if (props.marker && props.focus > 1) {
    vp.zoomAt(props.focus)
    vp.centerOn(props.marker)
  }
  const k = props.focus > 1 ? 0.85 : 0.62
  const p: Painter = { ctx, k, zoom: 1, labels: [] }
  const pos = new Map(m.points.map((pt) => [pt.name, pt.position]))
  const S = (x: number, y: number) => [vp!.sx(x), vp!.sy(y)] as const

  const lanes: LaneSeg[] = []
  for (const path of m.paths) {
    const a = pos.get(path.srcPointName)
    const b = pos.get(path.destPointName)
    if (!a || !b) continue
    const [x1, y1] = S(a.x, a.y)
    const [x2, y2] = S(b.x, b.y)
    lanes.push({ x1, y1, x2, y2, locked: !!path.locked })
  }
  paintLanes(p, lanes, false)

  if (props.route.length > 1) {
    const segs = []
    for (let i = 1; i < props.route.length; i++) {
      const a = pos.get(props.route[i - 1])
      const b = pos.get(props.route[i])
      if (!a || !b) continue
      const [x1, y1] = S(a.x, a.y)
      const [x2, y2] = S(b.x, b.y)
      segs.push({ x1, y1, x2, y2 })
    }
    paintRoute(p, segs, props.markerColor, 3)
  }

  for (const pt of m.points) {
    if (pt.name === props.highlight) continue
    const [x, y] = S(pt.position.x, pt.position.y)
    paintPoint(p, x, y, pt.type === 'PARK_POSITION', 'normal')
  }
  for (const loc of m.locations) {
    const [x, y] = S(loc.position.x, loc.position.y)
    const kind = locationKind(loc.typeName)
    paintLocation(p, x, y, kind, LOCATION_KIND_COLOR[kind], 'normal')
  }
  const hp = props.highlight ? pos.get(props.highlight) : undefined
  if (hp) {
    const [x, y] = S(hp.x, hp.y)
    paintPoint(p, x, y, false, 'selected')
    paintRing(p, x, y, 14 * k)
  }
  const target = props.route.at(-1)
  const tp = target && target !== props.highlight ? pos.get(target) : undefined
  if (tp) {
    const [x, y] = S(tp.x, tp.y)
    paintPoint(p, x, y, false, 'hot')
  }
  if (props.marker) {
    const [x, y] = S(props.marker.x, props.marker.y)
    paintVehicle(p, x, y, props.marker.theta ?? 0, props.markerColor, { glow: true })
  }
}

// 用布局尺寸（offsetWidth）而不是 getBoundingClientRect：弹窗出现时有缩放动画，
// 那时量到的是缩小后的尺寸，画布会被拉伸，图标变得很大
function layout() {
  const el = canvas.value
  if (!el) return
  const dpr = window.devicePixelRatio || 1
  el.width = Math.max(1, Math.floor(el.offsetWidth * dpr))
  el.height = Math.max(1, Math.floor(el.offsetHeight * dpr))
  ctx = el.getContext('2d')!
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  draw()
}

onMounted(() => {
  if (!canvas.value) return
  vp = createViewport(canvas.value, { x: 18, top: 18, bottom: 18 })
  ro = new ResizeObserver(layout)
  ro.observe(canvas.value)
  layout()
})
onBeforeUnmount(() => ro?.disconnect())
watch(() => [props.model, props.marker, props.highlight, props.route, props.focus, props.markerColor], draw, {
  deep: true,
})
</script>

<template>
  <div class="mini">
    <canvas ref="canvas" class="mini-map" :class="{ faded: !marker }" aria-hidden="true" />
    <span v-if="!marker && model" class="no-pos">{{ t('vehicles.noPosition') }}</span>
  </div>
</template>

<style scoped>
.mini {
  position: relative;
  width: 100%;
  height: 100%;
}
.mini-map.faded {
  opacity: 0.45;
}
.no-pos {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  padding: 3px 10px;
  border-radius: 999px;
  background: rgba(255, 255, 255, 0.92);
  font-size: 12px;
  color: var(--muted);
  box-shadow: var(--shadow-sm);
}
.mini-map {
  display: block;
  width: 100%;
  height: 100%;
}
</style>
