<script setup lang="ts">
import { computed, h, onActivated, onBeforeUnmount, onMounted, reactive, ref, shallowRef, toRaw, watch } from 'vue'
import { bff, getToken, type DraftRef, type MapCheck, type MapIssue } from './api'
import {
  ArrowLeft,
  ArrowLeftRight,
  ArrowRight,
  ChevronDown,
  CircleCheck,
  CircleDot,
  CirclePlus,
  Copy,
  Crosshair,
  Eye,
  EyeOff,
  FilePlus2,
  FolderOpen,
  GitCommitHorizontal,
  GitCompareArrows,
  Hexagon,
  ImageUp,
  Layers,
  Lock,
  LockOpen,
  Map as MapIcon,
  MapPin,
  Maximize,
  Minus,
  MousePointer2,
  MousePointerClick,
  MoveHorizontal,
  PackagePlus,
  Plus,
  ScanSearch,
  Spline,
  Trash2,
  Undo2,
  Upload,
  X,
} from '@lucide/vue'
import { useI18n } from '../i18n'
import { NInputNumber, NPopover, NSelect, NSlider, NSwitch, NTooltip, useDialog, useMessage, type SelectOption } from 'naive-ui'
import { pickLane } from '../shared/mapPaint'
import {
  coversDirection, directionPair, pathKind, pathsBetween, planLink, restoreTwoWayPaths, type KernelPath,
} from '../shared/pathDirections'
import PathPicker from '../shared/PathPicker.vue'
import { createViewport, syncCanvasSize } from '../shared/mapViewport'
import { friendlyError } from '../shared/errors'
import { HttpError } from '../shared/http'
import MapIssueList from './MapIssueList.vue'
import { paintEditor, type Basemap } from './editorRender'
import { LOCATION_KIND_COLOR, locationKind, locationKindLabel, operationLabel } from '../shared/vehicleStatus'

interface Triple {
  x: number
  y: number
  z?: number
}
interface MPoint {
  name: string
  position: Triple
  type: string
  layout?: { layerId?: number }
  [k: string]: unknown
}
interface MPath extends KernelPath {
  vehicleEnvelopes?: { envelopeKey?: string; key?: string; vertices: { x: number; y: number }[] }[]
  layout?: { layerId?: number; connectionType?: string; controlPoints?: { x: number; y: number }[] }
  [k: string]: unknown
}
interface MLocation {
  name: string
  typeName?: string
  position: Triple
  links?: { pointName: string }[]
  locked?: boolean
  layout?: { layerId?: number }
  [k: string]: unknown
}
interface MModel {
  name: string
  points: MPoint[]
  paths: MPath[]
  locations: MLocation[]
  locationTypes?: { name: string; allowedOperations?: string[] }[]
  blocks?: { name: string; type: string; memberNames: string[]; layout?: { color?: string } }[]
  vehicles?: { name: string; envelopeKey?: string | null; properties?: { key: string; value: string }[] }[]
  [k: string]: unknown
}

const { t, locale, dict } = useI18n()

const props = withDefaults(defineProps<{ initialMapId?: string; active?: boolean }>(), { active: true })
const emit = defineEmits<{ (e: 'map-open', mapId: string): void }>()

const canvasEl = ref<HTMLCanvasElement | null>(null)
const msg = ref('')
/** 操作结果：成功/失败用顶部消息；进行中的提示仍显示在画布提示条 */
function done(text: string) {
  message.success(text)
}
const colon = computed(() => (locale.value === 'zh' ? '：' : ': '))
function fail(prefix: string, e: unknown) {
  message.error(`${prefix}${colon.value}${friendlyError(e)}`)
}
/** 列表连接符随语言切换 */
function joinLabels(items: string[]): string {
  return items.join(locale.value === 'zh' ? '、' : ', ')
}
const busy = ref(false)
const dirty = ref(false)
const saving = ref(false)
const saveError = ref('')
const saveConflict = ref(false)
const lastSavedAt = ref<number | null>(null)
let savedSnapshot = ''
let autoSaveTimer: number | null = null
let saveInFlight: Promise<boolean> | null = null

const mapId = ref('')
const revision = ref(0)
// 保存与提交始终携带同一个基准，避免提交后下一份草稿的锁版本从 0 开始引发误覆盖。
let draftBase: DraftRef | null = null
function setDraftBase(draft: { id: string; revision: number; lock_version: number }) {
  revision.value = draft.revision
  draftBase = { draft_id: draft.id, expected_lock_version: draft.lock_version }
}

function showConflict() {
  saveConflict.value = true
  saveError.value = t('editor.draftStale')
  message.error(t('editor.saveConflictMsg'))
}
const selected = ref<string | null>(null)
const selectedPath = ref<string | null>(null)
const selectedLoc = ref<string | null>(null)
const blockSel = ref<Set<string>>(new Set())
const blockType = ref<'SINGLE_VEHICLE_ONLY' | 'SAME_DIRECTION_ONLY'>('SINGLE_VEHICLE_ONLY')
const linkPointInput = ref('')
const siteId = ref('')
const mapsList = ref<{ id: string; code: string; name: string; status?: string; is_template?: boolean }[]>([])
const mapSel = ref('')
const mapManagerOpen = ref(false)
const currentMap = computed(() => mapsList.value.find((m) => m.id === mapId.value) ?? null)
const templateMap = computed(() => mapsList.value.find((m) => m.is_template) ?? null)
const selectableMaps = computed(() => mapsList.value.filter((m) => !m.is_template))
const currentMapName = computed(() => currentMap.value?.name || model.value?.name || '')
const versions = ref<{ id: string; revision: number; sha256: string; created_at: string; active: boolean }[]>([])
const newMapOpen = ref(false)
const newMapName = ref('')
const newMapSource = ref<'blank' | 'kernel' | 'template'>('blank')
const newMapError = ref('')
const editorMode = ref<'simple' | 'advanced'>('simple')
const sideTab = ref<'props' | 'map' | 'check'>('props')
const newLocTypeName = ref('')
const newLocTypeOps = ref('NOP')

function addLocationType() {
  if (!model.value) return
  const name = newLocTypeName.value.trim()
  if (!name) return
  model.value.locationTypes ??= []
  if (model.value.locationTypes.some((t) => t.name === name)) {
    message.warning(t('editor.locTypeExists', { name }))
    return
  }
  const ops = newLocTypeOps.value
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)
  pushHistory()
  model.value.locationTypes.push({ name, allowedOperations: ops })
  msg.value = ''
  newLocTypeName.value = ''
  draw()
}

function deleteLocationType(name: string) {
  if (!model.value?.locationTypes) return
  const used = model.value.locations.filter((l) => l.typeName === name).length
  if (used) {
    message.warning(t('editor.locTypeInUse', { n: used, name }))
    return
  }
  pushHistory()
  model.value.locationTypes = model.value.locationTypes.filter((t) => t.name !== name)
  msg.value = ''
  draw()
}



interface LayerState {
  id: number
  name: string
  visible: boolean
  locked: boolean
}
const layers = ref<LayerState[]>([])
const layersById = computed(() => new Map(layers.value.map((layer) => [layer.id, layer])))
const currentLayer = ref(0)
const showEnvelopes = ref(true)
const showLocationNames = ref(true)
const showPointNames = ref(false)

function ensureLayer(id: number): LayerState {
  let layer = layersById.value.get(id)
  if (!layer) {
    // 存默认名，展示时由 layerLabel 按当前语言渲染
    layer = { id, name: `图层 ${id}`, visible: true, locked: false }
    layers.value.push(layer)
    layers.value.sort((a, b) => a.id - b.id)
  }
  return layer
}

type LayerObject = MPoint | MPath | MLocation

function syncLayers() {
  if (!model.value) return
  const ids = new Set<number>([0])
  for (const obj of [...model.value.points, ...model.value.paths, ...model.value.locations]) {
    if (typeof obj.layout?.layerId === 'number') ids.add(obj.layout.layerId)
  }
  for (const id of ids) ensureLayer(id)
}

function layerOf(obj: LayerObject): number {
  return obj.layout?.layerId ?? 0
}

function layerAlpha(obj: LayerObject): number | null {
  const layer = ensureLayer(layerOf(obj))
  if (!layer.visible) return null
  return layer.locked ? 0.4 : 1
}

function isLayerVisible(id: number): boolean {
  return ensureLayer(id).visible
}

function isLayerLocked(id: number): boolean {
  return ensureLayer(id).locked
}

function layerObjectCount(id: number): number {
  const m = model.value
  if (!m) return 0
  return [...m.points, ...m.paths, ...m.locations].filter((obj) => layerOf(obj) === id).length
}

function layerLabel(layer: LayerState): string {
  const isDefault = !layer.name || /^图层\s+\d+$/.test(layer.name)
  return isDefault ? t('editor.layerName', { id: layer.id }) : layer.name
}

function layerOptions() {
  return layers.value.map((l) => ({
    label: t('editor.layerOption', { name: layerLabel(l), n: layerObjectCount(l.id) }),
    value: l.id,
  }))
}

function setObjectLayer(obj: LayerObject, id: number) {
  pushHistory()
  obj.layout = { ...(obj.layout ?? {}), layerId: id }
  currentLayer.value = id
  pruneHiddenSelection()
  draw()
}

function pruneHiddenSelection() {
  if (selectedPoints.value.size) {
    selectedPoints.value = new Set(model.value?.points.filter((p) => selectedPoints.value.has(p.name) && editable(p)).map((p) => p.name))
  }
  if (blockSel.value.size) {
    blockSel.value = new Set(model.value?.paths.filter((p) => blockSel.value.has(p.name) && editable(p)).map((p) => p.name))
  }
  if (selected.value) {
    const p = model.value?.points.find((x) => x.name === selected.value)
    if (p && (!isLayerVisible(layerOf(p)) || isLayerLocked(layerOf(p)))) selected.value = null
  }
  if (selectedPath.value) {
    const p = model.value?.paths.find((x) => x.name === selectedPath.value)
    if (p && (!isLayerVisible(layerOf(p)) || isLayerLocked(layerOf(p)))) selectedPath.value = null
  }
  if (selectedLoc.value) {
    const l = model.value?.locations.find((x) => x.name === selectedLoc.value)
    if (l && (!isLayerVisible(layerOf(l)) || isLayerLocked(layerOf(l)))) selectedLoc.value = null
  }
}

function toggleLayerVisible(layer: LayerState) {
  layer.visible = !layer.visible
  pruneHiddenSelection()
  draw()
}

function toggleLayerLocked(layer: LayerState) {
  layer.locked = !layer.locked
  pruneHiddenSelection()
  draw()
}

function addLayer() {
  const id = (layers.value.length ? layers.value[layers.value.length - 1].id : 0) + 1
  ensureLayer(id)
  currentLayer.value = id
  msg.value = t('editor.layerAdded')
}

function deleteLayer(layer: LayerState) {
  if (layer.id === 0) {
    message.warning(t('editor.baseLayerUndeletable'))
    return
  }
  const count = layerObjectCount(layer.id)
  if (count) {
    message.warning(t('editor.layerNotEmpty', { n: count }))
    return
  }
  layers.value = layers.value.filter((l) => l.id !== layer.id)
  if (currentLayer.value === layer.id) currentLayer.value = 0
  draw()
}

function applyLayerMeta(meta: { current?: number; items?: LayerState[] } | undefined) {
  if (!meta) return
  for (const saved of meta.items ?? []) {
    const layer = ensureLayer(saved.id)
    layer.name = saved.name || layer.name
    layer.visible = saved.visible !== false
    layer.locked = !!saved.locked
  }
  if (typeof meta.current === 'number' && layers.value.some((l) => l.id === meta.current)) {
    currentLayer.value = meta.current
  }
}



async function loadVersions() {
  if (!mapId.value) return
  try {
    versions.value = await bff.versions(mapId.value)
  } catch {
    /* ignore */
  }
}
const model = ref<MModel | null>(null)
// 只依赖点名及数组成员，拖动点位无需重建索引。
const pointsByName = computed(() => new Map((model.value?.points ?? []).map((point) => [point.name, point])))
type Tool = 'select' | 'link' | 'add' | 'addloc' | 'envelope'
const tool = ref<Tool>('select')
const linkBoth = ref(false)
const envelopePathName = ref<string | null>(null)
const envelopePath = computed(() => envelopePathName.value
  ? model.value?.paths.find((p) => p.name === envelopePathName.value) ?? null
  : null)
// 暂时隐藏或锁定图层时保留未完成的顶点，恢复后可以接着画。
const pausedEnvelopeLayer = computed(() => {
  const path = envelopePath.value
  return path && !editable(path) ? ensureLayer(layerOf(path)) : null
})
const envelopeVertices = ref<{ x: number; y: number }[]>([])

const history = reactive<string[]>([])
let dragPoint: string | null = null
let dragLoc: string | null = null
let dragging = false
let dragStartScreen: { x: number; y: number } | null = null
let dragThresholdPassed = false
const DRAG_THRESHOLD_PX = 4
const selectedPoints = ref<Set<string>>(new Set())
const marquee = ref<{ x1: number; y1: number; x2: number; y2: number } | null>(null)
let marqueeStart: { x: number; y: number } | null = null
let multiDragFrom: { x: number; y: number } | null = null
let multiDragSnap: { name: string; x: number; y: number }[] = []
let vp: ReturnType<typeof createViewport> | null = null
const zoomLevel = ref(1)
const hover = ref<{ kind: 'point' | 'path' | 'location'; name: string } | null>(null)
const cursor = ref<{ x: number; y: number } | null>(null)
const linkFromName = ref<string | null>(null)
const showDirections = ref(true)
let panning: { x: number; y: number } | null = null
let spaceDown = false
const message = useMessage()
const dialog = useDialog()
let ro: ResizeObserver | null = null

const basemap = ref<Basemap | null>(null)
const basemapImg = ref<HTMLImageElement | null>(null)
const basemapFile = ref<HTMLInputElement | null>(null)
const basemapUploading = ref(false)
let basemapObjectUrl: string | null = null

const calibrating = ref(false)
const calModel = ref<{ x: number; y: number }[]>([])
const calImage = ref<{ x: number; y: number }[]>([])
const calHint = ref('')

function imagePointAt(px: number, py: number): { x: number; y: number } {
  const bm = basemap.value!
  const point = toModel(px, py)
  if (bm.cal) {
    const c = bm.cal
    const dx = point.x - c.tx
    const dy = point.y - c.ty
    const cos = Math.cos(c.angle)
    const sin = Math.sin(c.angle)
    return {
      x: (cos * dx - sin * dy) / c.scale,
      y: (sin * dx + cos * dy) / c.scale,
    }
  }
  return {
    x: (point.x - bm.offsetX) / bm.scale,
    y: (point.y - bm.offsetY) / bm.scale,
  }
}

function startCalibrate() {
  if (!basemap.value) {
    message.warning(t('editor.uploadFirstCalibrate'))
    return
  }
  calibrating.value = true
  calModel.value = []
  calImage.value = []
  calHint.value = t('editor.calStep1')
}

function calibrateClick(px: number, py: number) {
  const pos = toModel(px, py)
  const ip = imagePointAt(px, py)
  if (calModel.value.length === calImage.value.length) {
    calModel.value.push({ x: pos.x, y: pos.y })
    calHint.value = t('editor.calStep2')
  } else {
    calImage.value.push(ip)
    if (calModel.value.length < 2) {
      calHint.value = t('editor.calStep3')
    } else {
      finishCalibrate()
    }
  }
  draw()
}

function finishCalibrate() {
  const [m1, m2] = calModel.value
  const [i1, i2] = calImage.value
  const dmx = m2.x - m1.x
  const dmy = m2.y - m1.y
  const dix = i2.x - i1.x
  const diy = i2.y - i1.y
  const lenM = Math.hypot(dmx, dmy)
  const lenI = Math.hypot(dix, diy)
  if (lenM < 1 || lenI < 1) {
    message.warning(t('editor.calTooClose'))
    startCalibrate()
    return
  }
  const denom = dix * dix + diy * diy
  const u = (dmx * dix + dmy * diy) / denom
  const v = (dmx * diy - dmy * dix) / denom
  const scale = Math.hypot(u, v)
  const angle = Math.atan2(v, u)
  const tx = m1.x - (u * i1.x + v * i1.y)
  const ty = m1.y - (v * i1.x - u * i1.y)
  if (!basemap.value) return
  basemap.value = { ...basemap.value, cal: { angle, scale, tx, ty } }
  calibrating.value = false
  calModel.value = []
  calImage.value = []
  done(t('editor.calDone'))
  draw()
}

function cancelCalibrate() {
  calibrating.value = false
  calModel.value = []
  calImage.value = []
  calHint.value = ''
  draw()
}

function fitBasemap() {
  const bm = basemap.value
  const img = basemapImg.value
  if (!bm || !img) return
  const pts = model.value?.points ?? []
  if (pts.length) {
    const xs = pts.map((p) => p.position.x)
    const ys = pts.map((p) => p.position.y)
    const minX = Math.min(...xs)
    const maxX = Math.max(...xs)
    const minY = Math.min(...ys)
    const maxY = Math.max(...ys)
    const width = Math.max(maxX - minX, 1000)
    const height = Math.max(maxY - minY, 1000)
    const scale = Math.min(width / img.width, height / img.height) * 0.82
    bm.scale = Number(scale.toFixed(4))
    bm.offsetX = Math.round(minX + (width - img.width * scale) / 2)
    bm.offsetY = Math.round(minY + (height - img.height * scale) / 2)
  } else {
    bm.scale = 1
    bm.offsetX = 0
    bm.offsetY = 0
  }
  bm.cal = null
  draw()
}

function loadImage(url: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.onload = () => resolve(img)
    img.onerror = () => reject(new Error(t('editor.basemapImageFailed')))
    img.src = url
  })
}

function replaceBasemapObjectUrl(url: string | null) {
  if (basemapObjectUrl) URL.revokeObjectURL(basemapObjectUrl)
  basemapObjectUrl = url
}

async function restoreBasemapImage(bm: Basemap) {
  basemapImg.value = null
  try {
    if (bm.assetId) {
      const blob = await bff.basemapBlob(bm.assetId)
      const url = URL.createObjectURL(blob)
      const img = await loadImage(url)
      replaceBasemapObjectUrl(url)
      basemapImg.value = img
      draw()
      return
    }
    if (bm.dataUrl) {
      // 旧草稿兼容：先显示，后续保存会由后端迁移成资产。
      const img = await loadImage(bm.dataUrl)
      basemapImg.value = img
      draw()
    }
  } catch (e) {
    message.error(t('editor.basemapLoadFailed', { err: friendlyError(e) }))
  }
}

async function uploadBasemap(file: File) {
  if (!mapId.value) {
    message.warning(t('editor.openMapBeforeUpload'))
    return
  }
  basemapUploading.value = true
  msg.value = ''
  try {
    const asset = await bff.uploadBasemap(mapId.value, file)
    const blob = await bff.basemapBlob(asset.asset_id)
    const url = URL.createObjectURL(blob)
    const img = await loadImage(url)
    replaceBasemapObjectUrl(url)
    cancelCalibrate()
    basemap.value = {
      assetId: asset.asset_id,
      width: asset.width,
      height: asset.height,
      opacity: 0.5,
      scale: 1,
      offsetX: 0,
      offsetY: 0,
    }
    basemapImg.value = img
    fitBasemap()
    msg.value = t('editor.basemapUploaded')
  } catch (e) {
    message.error(t('editor.basemapUploadFailed', { err: friendlyError(e) }))
  } finally {
    basemapUploading.value = false
    if (basemapFile.value) basemapFile.value.value = ''
  }
}

function loadBasemap(e: Event) {
  const file = (e.target as HTMLInputElement).files?.[0]
  if (file) void uploadBasemap(file)
}

function clearBasemap() {
  cancelCalibrate()
  basemap.value = null
  basemapImg.value = null
  replaceBasemapObjectUrl(null)
  if (basemapFile.value) basemapFile.value.value = ''
  draw()
}

const selectedPoint = computed(() =>
  selected.value ? pointsByName.value.get(selected.value) ?? null : null,
)
const selectedPathObj = computed(() =>
  model.value?.paths.find((p) => p.name === selectedPath.value) ?? null,
)
function editable(obj: LayerObject) {
  return isLayerVisible(layerOf(obj)) && !isLayerLocked(layerOf(obj))
}
const parallelPaths = computed(() => {
  const p = selectedPathObj.value
  return p && model.value ? pathsBetween(model.value.paths, p.srcPointName, p.destPointName) : []
})
const pathChoices = computed(() => tool.value === 'envelope' ? [] : parallelPaths.value.filter(editable))
const pathPair = computed(() => directionPair(pathChoices.value, model.value?.points ?? []))
const selectedBlock = computed(() =>
  model.value?.blocks?.find((block) => selectedPath.value && block.memberNames.includes(selectedPath.value)),
)
const selectedLocObj = computed(() =>
  model.value?.locations.find((l) => l.name === selectedLoc.value) ?? null,
)
const locationTypeNames = computed(() => {
  const lts = (model.value?.locationTypes as { name?: string }[] | undefined) ?? []
  return lts.map((l) => l.name).filter((n): n is string => Boolean(n))
})

const saveState = computed<{ tone: 'ok' | 'busy' | 'warn' | 'err'; text: string }>(() => {
  if (!mapId.value) return { tone: 'ok', text: '' }
  if (saveConflict.value) return { tone: 'err', text: t('editor.saveConflict') }
  if (saveError.value) return { tone: 'err', text: t('editor.saveFailed') }
  if (saving.value) return { tone: 'busy', text: t('editor.saving') }
  if (dirty.value) return { tone: 'warn', text: t('editor.unsaved') }
  return { tone: 'ok', text: t('editor.draftSaved') }
})

const POINT_TYPES = [
  { value: 'HALT_POSITION', labelKey: 'editor.pathPoint' },
  { value: 'PARK_POSITION', labelKey: 'editor.parkingSpot' },
] as const
function locKindLabel(typeName?: string) {
  return locationKindLabel(locationKind(typeName ?? ''))
}
function locKindColor(typeName?: string) {
  return LOCATION_KIND_COLOR[locationKind(typeName ?? '')]
}
/** 毫米 ↔ 米：模型单位是 mm，面板用 m 更好读。
 * 数值框在 change 时提交。用 v-memo 限制回填，避免保存和检查结果刷新时覆盖输入中的值。
 */
function mm(v: number | undefined) {
  return v == null ? '' : (v / 1000).toFixed(v % 10 === 0 ? 2 : 3)
}
function setMm(target: Record<string, unknown>, key: string, e: Event) {
  const input = e.target as HTMLInputElement
  const n = Math.round(input.valueAsNumber * 1000)
  const speed = key === 'maxVelocity' || key === 'maxReverseVelocity'
  const otherSpeed = key === 'maxVelocity' ? target.maxReverseVelocity : target.maxVelocity
  if (!Number.isSafeInteger(n) || (speed && (n < 0 || (n === 0 && !Number(otherSpeed))))) {
    input.value = mm(target[key] as number | undefined)
    message.warning(t('editor.invalidNumber'))
    return
  }
  if (target[key] === n) return
  pushHistory()
  target[key] = n
  draw()
}
function locationsForPoint(pointName: string) {
  return (model.value?.locations ?? []).filter((l) => (l.links ?? []).some((k) => k.pointName === pointName))
}
function selectLocByName(name: string) {
  selected.value = null
  selectedPath.value = null
  selectedPoints.value = new Set()
  selectedLoc.value = name
  draw()
}
const reversible = computed({
  get: () => (selectedPathObj.value?.maxReverseVelocity ?? 0) > 0,
  set: (on: boolean) => {
    const p = selectedPathObj.value
    if (!p || p.returnPathName) return
    if (!on && p.maxVelocity === 0) {
      message.warning(t('editor.invalidNumber'))
      return
    }
    pushHistory()
    p.maxReverseVelocity = on ? p.maxVelocity || 1000 : 0
    draw()
  },
})
function reversePath() {
  const p = selectedPathObj.value
  if (!p || p.returnPathName || !model.value) return
  if (model.value.paths.some((x) => x !== p && coversDirection(x, p.destPointName, p.srcPointName))) {
    message.info(t('editor.reversePathExists'))
    return
  }
  const name = nextPathName(usedNames(model.value), p.destPointName, p.srcPointName)
  pushHistory()
  ;[p.srcPointName, p.destPointName] = [p.destPointName, p.srcPointName]
  p.layout?.controlPoints?.reverse()
  for (const b of model.value.blocks ?? []) {
    b.memberNames = b.memberNames.map((n) => (n === p.name ? name : n))
  }
  if (blockSel.value.delete(p.name)) blockSel.value.add(name)
  p.name = name
  selectedPath.value = name
  draw()
}
const pointsForLink = computed(() =>
  (model.value?.points ?? []).map((p) => ({ label: p.name, value: p.name })),
)
const linkPick = ref<string | null>(null)
function addLinkFromPick(v: string | null) {
  if (!v) return
  linkPointInput.value = v
  addLink()
  linkPick.value = null
}
function linkNearestPoint() {
  const loc = selectedLocObj.value
  const m = model.value
  if (!loc || !m || !m.points.length) return
  let best = m.points[0]
  let bd = Infinity
  for (const p of m.points) {
    const d = Math.hypot(p.position.x - loc.position.x, p.position.y - loc.position.y)
    if (d < bd) {
      bd = d
      best = p
    }
  }
  addLinkFromPick(best.name)
}
const TOOLS = [
  { key: 'select', labelKey: 'editor.select', hintKey: 'editor.toolSelectHint', kbd: 'V' },
  { key: 'link', labelKey: 'editor.link', hintKey: 'editor.toolLinkHint', kbd: 'L' },
  { key: 'add', labelKey: 'editor.addPoint', hintKey: 'editor.toolAddHint', kbd: 'P' },
  { key: 'addloc', labelKey: 'editor.addLoc', hintKey: 'editor.toolAddLocHint', kbd: 'K' },
  { key: 'envelope', labelKey: 'editor.vehicleEnvelope', hintKey: 'editor.toolEnvelopeHint', kbd: 'E' },
] as const
const toolHint = computed(() => {
  if (calibrating.value) return calHint.value
  if (tool.value === 'link') {
    return t(linkFromName.value ? 'editor.linkEnd' : 'editor.linkPickStart')
  }
  if (tool.value === 'add') return t('editor.toolAddHint')
  if (tool.value === 'addloc') return t('editor.toolAddLocHint')
  if (tool.value === 'envelope') return msg.value || t('editor.envelopePickPath')
  return msg.value
})

function pushHistory() {
  if (!model.value) return
  history.push(JSON.stringify(toRaw(model.value)))
  // 限制历史快照的总字符数（UTF-16 最多约 32 MiB），超大图仍保留一次撤销。
  let chars = history.reduce((total, entry) => total + entry.length, 0)
  while (history.length > 1 && (history.length > 20 || chars > 16 * 1024 * 1024)) {
    chars -= history.shift()!.length
  }
}

/** 撤销历史只对当前地图有意义；切图时必须清空，避免把上一张图恢复进来。 */
function resetHistory() {
  history.splice(0, history.length)
  selected.value = selectedPath.value = selectedLoc.value = null
  selectedPoints.value = new Set()
  blockSel.value = new Set()
  setTool('select')
}

/** 删除/反转路径后同步 Block 成员，避免留下 P5 悬空引用。 */
function removePathsFromBlocks(pathNames: Set<string>) {
  if (!model.value || !pathNames.size) return
  blockSel.value = new Set([...blockSel.value].filter((n) => !pathNames.has(n)))
  if (!model.value.blocks?.length) return
  const next = model.value.blocks
    .map((b) => ({ ...b, memberNames: b.memberNames.filter((n) => !pathNames.has(n)) }))
    .filter((b) => b.memberNames.length > 0)
  model.value.blocks = next
}

function undo() {
  const prev = history.pop()
  if (prev) {
    model.value = JSON.parse(prev) as MModel
    linkFromName.value = null
    if (!selectedPathObj.value) selectedPath.value = null
    blockSel.value = new Set()
    draw()
    msg.value = ''
  }
}


function resize() {
  const c = canvasEl.value
  if (!c) return
  syncCanvasSize(c)
  if (!vp) {
    vp = createViewport(c, { x: 72, top: 64, bottom: 72 })
    vp.onChange((z) => (zoomLevel.value = z))
  }
  fit()
  draw()
}

function locationDisplayPos(loc: MLocation): Triple {
  return loc.position
}

function fit() {
  if (!model.value || !vp) return
  const pts = [...model.value.points.map((p) => p.position), ...model.value.locations.map(locationDisplayPos)]
  if (!pts.length) {
    vp.setBlank(0.02)
    return
  }
  vp.fit(pts)
}

function fitView() {
  if (!vp) return
  vp.reset()
  fit()
  draw()
}
function zoomBy(f: number) {
  vp?.zoomAt(f)
  draw()
}

function sx(x: number): number {
  return vp!.sx(x)
}
function sy(y: number): number {
  return vp!.sy(y)
}
function toModel(px: number, py: number): { x: number; y: number } {
  return vp!.toWorld(px, py)
}

// 鼠标高频移动只处理本帧的最后一个位置。拖动结束时同步提交最后一步。
let paintFrame: number | null = null
let pendingHover: MouseEvent | null = null
let pendingMove: MouseEvent | null = null
let needsPaint = false
let disposed = false
function scheduleFrame() {
  if (paintFrame !== null || disposed) return
  paintFrame = window.requestAnimationFrame(() => {
    flushMove()
    if (pendingHover) {
      updateHover(pendingHover)
      pendingHover = null
    }
    paintFrame = null
    if (needsPaint) paint()
    needsPaint = false
  })
}

function draw() {
  needsPaint = true
  scheduleFrame()
}

function paint() {
  const c = canvasEl.value
  if (!c || !vp) return
  const ctx = c.getContext('2d')!
  if (!model.value) {
    const { w, h } = vp.size()
    ctx.clearRect(0, 0, w, h)
    return
  }
  paintEditor(ctx, vp, {
    model: toRaw(model.value),
    pathAlpha: (p) => layerAlpha(p as MPath),
    pointAlpha: (p) => layerAlpha(p as MPoint),
    locAlpha: (l) => layerAlpha(l as MLocation),
    selectedPoint: selected.value,
    selectedPoints: selectedPoints.value,
    selectedPath: selectedPath.value,
    selectedLoc: selectedLoc.value,
    blockSel: blockSel.value,
    hover: hover.value,
    linkFrom: tool.value === 'link' ? linkFromName.value : null,
    linkBoth: linkBoth.value,
    cursor: cursor.value,
    ghost: tool.value === 'add' ? 'point' : tool.value === 'addloc' ? 'location' : null,
    envelopeVertices: envelopePath.value && !pausedEnvelopeLayer.value ? envelopeVertices.value : [],
    marquee: marquee.value,
    basemap: basemap.value,
    basemapImg: basemapImg.value,
    calMarks: calibrating.value ? calModel.value : [],
    showEnvelopes: showEnvelopes.value,
    showLocationNames: showLocationNames.value,
    showPointNames: showPointNames.value,
    showDirections: showDirections.value,
  })
}

function onDblClick(e: MouseEvent) {
  if (!model.value) return
  const rect = canvasEl.value!.getBoundingClientRect()
  const locName = hitLoc(e.clientX - rect.left, e.clientY - rect.top)
  const loc = locName ? model.value.locations.find((l) => l.name === locName) : null
  const pointName = loc?.links?.[0]?.pointName
  if (!pointName) return
  selectPointByName(pointName)
  msg.value = ''
}

function hitTest(px: number, py: number): string | null {
  if (!model.value) return null
  let best: string | null = null
  let bestD = 11 * (vp?.k ?? 1)
  for (const p of toRaw(model.value).points) {
    if (!editable(p)) continue
    const dx = sx(p.position.x) - px
    const dy = sy(p.position.y) - py
    const d = Math.hypot(dx, dy)
    if (d < bestD) {
      best = p.name
      bestD = d
    }
  }
  return best
}

function hitPath(px: number, py: number): string | null {
  if (!model.value) return null
  const points = pointsByName.value
  return pickLane(px, py, toRaw(model.value).paths, (p) => {
    if (!editable(p)) return null
    const a = toRaw(points.get(p.srcPointName))?.position
    const b = toRaw(points.get(p.destPointName))?.position
    return a && b ? { x1: sx(a.x), y1: sy(a.y), x2: sx(b.x), y2: sy(b.y) } : null
  })
}

function hitLoc(px: number, py: number): string | null {
  if (!model.value) return null
  let best: string | null = null
  let bestD = 14 * (vp?.k ?? 1)
  for (const l of toRaw(model.value).locations) {
    if (!editable(l)) continue
    const pos = locationDisplayPos(l)
    const d = Math.hypot(sx(pos.x) - px, sy(pos.y) - py)
    if (d < bestD) {
      best = l.name
      bestD = d
    }
  }
  return best
}

function addLink() {
  const loc = selectedLocObj.value
  if (!loc || !model.value) return
  const pn = linkPointInput.value.trim()
  if (!pn) return
  if (!model.value.points.some((p) => p.name === pn)) {
    message.warning(t('editor.pointNotFound', { name: pn }))
    return
  }
  loc.links ??= []
  if (loc.links.some((l) => l.pointName === pn)) {
    message.info(t('editor.alreadyLinked', { name: pn }))
    return
  }
  pushHistory()
  loc.links.push({ pointName: pn })
  linkPointInput.value = ''
  msg.value = ''
  draw()
}

function selectPointByName(pointName: string) {
  const point = pointsByName.value.get(pointName)
  if (!point) return
  if (!editable(point)) {
    message.info(t('editor.issueLayerUnavailable', { name: layerLabel(ensureLayer(layerOf(point))) }))
    return
  }
  selectedPoints.value = new Set()
  selected.value = pointName
  selectedLoc.value = null
  selectedPath.value = null
  msg.value = ''
  draw()
}

function removeLink(pointName: string) {
  const loc = selectedLocObj.value
  if (!loc || !loc.links) return
  pushHistory()
  loc.links = loc.links.filter((l) => l.pointName !== pointName)
  draw()
}

function deleteLocation() {
  if (!model.value || !selectedLoc.value) return
  const name = selectedLoc.value
  pushHistory()
  model.value.locations = model.value.locations.filter((l) => l.name !== name)
  selectedLoc.value = null
  msg.value = ''
  draw()
}

// 回程在草稿中没有独立记录，名称仍需在整个模型中保留。
function usedNames(model: MModel) {
  const m = toRaw(model)
  const names = new Set([m.points, m.paths, m.locations, m.locationTypes, m.blocks, m.vehicles]
    .flatMap((items) => items?.map((item) => item.name) ?? []))
  for (const path of m.paths) if (path.returnPathName) names.add(path.returnPathName)
  return names
}

function nextPathName(names: Set<string>, from: string, to: string) {
  const base = `${from} --- ${to}`
  let name = base
  for (let suffix = 2; names.has(name); suffix++) name = `${base} (${suffix})`
  names.add(name)
  return name
}

function setTwoWay(p: MPath, enabled: boolean) {
  const m = model.value
  if (!m || !editable(p) || !!p.returnPathName === enabled) return
  function apply() {
    if (!m || m !== model.value || !m.paths.includes(p) || !editable(p)) return
    pushHistory()
    if (enabled) {
      p.maxVelocity ??= 1000
      p.returnPathName = nextPathName(usedNames(m), p.destPointName, p.srcPointName)
    } else {
      delete p.returnPathName
    }
    draw()
  }
  if (enabled && (p.properties?.length || p.peripheralOperations?.length)) {
    dialog.warning({
      title: t('editor.pathPropertiesTitle'),
      content: t('editor.pathPropertiesNote', { from: p.srcPointName, to: p.destPointName }),
      positiveText: t('editor.twoWayTravel'),
      negativeText: t('common.cancel'),
      onPositiveClick: apply,
    })
  } else apply()
}

function connectPoints(from: string, to: string) {
  const m = model.value
  const start = pointsByName.value.get(from)
  const end = pointsByName.value.get(to)
  if (!m || !start || !end || !editable(start) || !editable(end)) return
  const layerId = currentLayer.value
  if (!isLayerVisible(layerId) || isLayerLocked(layerId)) {
    message.warning(t('editor.linkLayerUnavailable'))
    return
  }

  const plan = planLink(m.paths, from, to, linkBoth.value)
  if (plan.action !== 'create') {
    const { match } = plan
    if (!editable(match)) {
      message.info(t('editor.issueLayerUnavailable', { name: layerLabel(ensureLayer(layerOf(match))) }))
      return
    }
    selectedPath.value = match.name
    if (plan.action === 'multiple') message.info(t('editor.pathsIndependent'))
    else if (plan.action === 'reverse') message.info(t(match.maxVelocity === 0 ? 'editor.pathReverseOnly' : 'editor.pathUsesReverse'))
    else if (plan.action === 'upgrade') setTwoWay(match, true)
    else message.info(t('editor.pathAlreadyExists'))
    return
  }

  const names = usedNames(m)
  const path: MPath = {
    name: nextPathName(names, from, to),
    srcPointName: from, destPointName: to,
    maxVelocity: 1000, maxReverseVelocity: 0,
    layout: { layerId, connectionType: 'DIRECT' },
  }
  if (linkBoth.value) path.returnPathName = nextPathName(names, to, from)
  pushHistory()
  m.paths.push(path)
  selectedPath.value = path.name
  msg.value = ''
}

function onDown(e: MouseEvent) {
  pendingHover = null
  const rect = canvasEl.value!.getBoundingClientRect()
  const px = e.clientX - rect.left
  const py = e.clientY - rect.top
  if (e.button === 1 || (e.button === 0 && spaceDown)) {
    panning = { x: e.clientX, y: e.clientY }
    window.addEventListener('mousemove', onPanMove)
    window.addEventListener('mouseup', onPanUp)
    return
  }
  if (e.button !== 0) return
  if (calibrating.value) {
    calibrateClick(px, py)
    return
  }
  const hit = hitTest(px, py)

  if (tool.value === 'envelope') {
    if (!model.value || pausedEnvelopeLayer.value) return
    if (!envelopePath.value) {
      const pathHit = hitPath(px, py)
      if (pathHit) {
        envelopePathName.value = pathHit
        envelopeVertices.value = []
        selected.value = selectedLoc.value = null
        selectedPoints.value = new Set()
        selectedPath.value = pathHit
        msg.value = t('editor.envelopePlacing')
        draw()
      } else {
        msg.value = t('editor.envelopePickPath')
      }
      return
    }
    const pos = toModel(px, py)
    envelopeVertices.value.push({ x: Math.round(pos.x), y: Math.round(pos.y) })
    msg.value = envelopeVertices.value.length >= 3 ? t('editor.envelopeKeepGoing') : t('editor.envelopePlacing')
    draw()
    return
  }

  if (tool.value === 'addloc') {
    if (!model.value) return
    if (hit || hitLoc(px, py)) return
    const pos = toModel(px, py)
    let idx = model.value.locations.length + 1
    let name = `Loc-${String(idx).padStart(4, '0')}`
    while (model.value.locations.some((l) => l.name === name)) {
      idx += 1
      name = `Loc-${String(idx).padStart(4, '0')}`
    }
    pushHistory()
    model.value.locations.push({
      name,
      typeName: locationTypeNames.value[0] ?? 'Transfer station',
      position: { x: Math.round(pos.x), y: Math.round(pos.y), z: 0 },
      links: [],
      layout: { layerId: currentLayer.value },
    })
    selected.value = null
    selectedPath.value = null
    selectedLoc.value = name
    selectedPoints.value = new Set()
    msg.value = t('editor.locAdded', { name })
    draw()
    return
  }

  if (tool.value === 'add') {
    if (hit || !model.value) return
    const pos = toModel(px, py)
    let idx = model.value.points.length + 1
    let name = `Point-${String(idx).padStart(4, '0')}`
    while (model.value.points.some((p) => p.name === name)) {
      idx += 1
      name = `Point-${String(idx).padStart(4, '0')}`
    }
    pushHistory()
    model.value.points.push({
      name,
      position: { x: Math.round(pos.x), y: Math.round(pos.y), z: 0 },
      type: 'HALT_POSITION',
      layout: { layerId: currentLayer.value },
    })
    selected.value = name
    selectedPath.value = null
    selectedLoc.value = null
    selectedPoints.value = new Set()
    msg.value = ''
    draw()
    return
  }

  if (tool.value === 'link') {
    const from = linkFromName.value
    selected.value = null
    selectedPath.value = null
    selectedLoc.value = null
    selectedPoints.value = new Set()
    if (hit && from && hit !== from) {
      connectPoints(from, hit)
      linkFromName.value = null
    } else {
      linkFromName.value = hit
      selected.value = hit
    }
    draw()
    return
  }

  // 库位与其链接点重合时，点击优先选中库位（点可经库位面板「选点」按钮选中）
  // 已经通过面板选中了该点，则允许继续拖点
  if (hit && selected.value !== hit) {
    const locAtPoint = hitLoc(px, py)
    if (locAtPoint) {
      selected.value = null
      selectedPath.value = null
      selectedPoints.value = new Set()
      selectedLoc.value = locAtPoint
      const locObj = model.value?.locations.find((l) => l.name === locAtPoint)
      if (locObj?.links?.length) {
        msg.value = ''
      }
      dragLoc = locAtPoint
      pendingDragStart(px, py)
      dragging = true
      window.addEventListener('mousemove', onMove)
      window.addEventListener('mouseup', onUp)
      draw()
      return
    }
  }
  selected.value = hit
  if (hit) {
    selectedPath.value = null
    selectedLoc.value = null
    if (selectedPoints.value.size > 1 && selectedPoints.value.has(hit) && model.value) {
      multiDragFrom = toModel(px, py)
      multiDragSnap = model.value.points
        .filter((p) => selectedPoints.value.has(p.name))
        .map((p) => ({ name: p.name, x: p.position.x, y: p.position.y }))
      pendingDragStart(px, py)
      dragging = true
      window.addEventListener('mousemove', onMove)
      window.addEventListener('mouseup', onUp)
      draw()
      return
    }
    selectedPoints.value = new Set()
    dragPoint = hit
    pendingDragStart(px, py)
    dragging = true
    window.addEventListener('mousemove', onMove)
    window.addEventListener('mouseup', onUp)
  } else {
    const pathHit = hitLoc(px, py) ? null : hitPath(px, py)
    if (pathHit) {
      selectedLoc.value = null
      selectedPoints.value = new Set()
      if (e.shiftKey || e.ctrlKey) {
        selectedPath.value = null
        const next = new Set(blockSel.value)
        if (next.has(pathHit)) next.delete(pathHit)
        else next.add(pathHit)
        blockSel.value = next
      } else {
        selectedPath.value = pathHit
        selected.value = null
      }
    } else {
      const locHit = hitLoc(px, py)
      selectedLoc.value = locHit
      if (locHit) {
        selectedPath.value = null
        selected.value = null
        selectedPoints.value = new Set()
        dragLoc = locHit
        pendingDragStart(px, py)
        dragging = true
        window.addEventListener('mousemove', onMove)
        window.addEventListener('mouseup', onUp)
      } else {
        selectedPath.value = null
        blockSel.value = new Set()
        selectedPoints.value = new Set()
        marqueeStart = toModel(px, py)
        marquee.value = { x1: px, y1: py, x2: px, y2: py }
        dragStartScreen = null
        dragThresholdPassed = false
        dragging = true
        window.addEventListener('mousemove', onMove)
        window.addEventListener('mouseup', onUp)
      }
    }
  }
  draw()
}

function deleteMultiPoints() {
  if (!model.value || selectedPoints.value.size === 0) return
  const names = selectedPoints.value
  pushHistory()
  const removed = model.value.paths.filter(
    (p) => names.has(p.srcPointName) || names.has(p.destPointName),
  )
  model.value.points = model.value.points.filter((p) => !names.has(p.name))
  model.value.paths = model.value.paths.filter(
    (p) => !names.has(p.srcPointName) && !names.has(p.destPointName),
  )
  removePathsFromBlocks(new Set(removed.map((p) => p.name)))
  for (const loc of model.value.locations) {
    if (loc.links) loc.links = loc.links.filter((l) => !names.has(l.pointName))
  }
  msg.value = t('editor.pointsDeleted', { n: names.size, m: removed.length })
  selectedPoints.value = new Set()
  draw()
}

function createBlock() {
  if (!model.value || blockSel.value.size === 0) return
  const blocks = (model.value.blocks ??= [])
  let idx = blocks.length + 1
  let name = `Block-${String(idx).padStart(4, '0')}`
  while (blocks.some((b) => b.name === name)) {
    idx += 1
    name = `Block-${String(idx).padStart(4, '0')}`
  }
  // 校验：成员不得已属于其它 block（对应预检 P7）
  const taken = blocks
    .filter((b) => b.memberNames.some((m) => blockSel.value.has(m)))
    .map((b) => b.name)
  if (taken.length) {
    message.warning(t('editor.blockMemberTaken', { names: joinLabels(taken) }))
    return
  }
  pushHistory()
  blocks.push({
    name,
    type: blockType.value,
    memberNames: [...blockSel.value],
    layout: { color: blockType.value === 'SINGLE_VEHICLE_ONLY' ? '#d29922' : '#2f81f7' },
  })
  msg.value = ''
  done(t('editor.blockCreated', { name }))
  blockSel.value = new Set()
  draw()
}

function deleteBlock(name: string) {
  if (!model.value?.blocks) return
  pushHistory()
  model.value.blocks = model.value.blocks.filter((b) => b.name !== name)
  msg.value = ''
  draw()
}

function deleteSelectedPath() {
  if (!model.value || !selectedPath.value) return
  const name = selectedPath.value
  pushHistory()
  model.value.paths = model.value.paths.filter((p) => p.name !== name)
  removePathsFromBlocks(new Set([name]))
  selectedPath.value = null
  msg.value = ''
  draw()
}

function finishEnvelope() {
  const path = envelopePath.value
  if (!path || pausedEnvelopeLayer.value) return
  if (envelopeVertices.value.length < 3) {
    message.warning(t('editor.envelopeMin'))
    return
  }
  path.vehicleEnvelopes ??= []
  const idx = path.vehicleEnvelopes.length + 1
  const vertices = envelopeVertices.value.map((v) => ({ ...v }))
  if (vertices.length >= 3 && (vertices[0].x !== vertices.at(-1)!.x || vertices[0].y !== vertices.at(-1)!.y)) {
    vertices.push({ ...vertices[0] })
  }
  pushHistory()
  path.vehicleEnvelopes.push({
    envelopeKey: `env-${path.name.replace(/[^A-Za-z0-9]/g, '_')}-${idx}`,
    vertices,
  })
  msg.value = ''
  done(t('editor.envelopeAdded'))
  envelopePathName.value = null
  envelopeVertices.value = []
  tool.value = 'select'
  draw()
}

function cancelEnvelope() {
  envelopePathName.value = null
  envelopeVertices.value = []
  msg.value = ''
  draw()
}

function deleteEnvelope(pathName: string, index: number) {
  if (!model.value) return
  const path = model.value.paths.find((p) => p.name === pathName)
  if (!path?.vehicleEnvelopes) return
  pushHistory()
  path.vehicleEnvelopes.splice(index, 1)
  msg.value = ''
  draw()
}

function deleteSelected() {
  if (!model.value || !selected.value) return
  const name = selected.value
  const removed = model.value.paths.filter(
    (p) => p.srcPointName === name || p.destPointName === name,
  )
  pushHistory()
  model.value.points = model.value.points.filter((p) => p.name !== name)
  model.value.paths = model.value.paths.filter(
    (p) => p.srcPointName !== name && p.destPointName !== name,
  )
  removePathsFromBlocks(new Set(removed.map((p) => p.name)))
  for (const loc of model.value.locations) {
    if (loc.links) loc.links = loc.links.filter((l) => l.pointName !== name)
  }
  selected.value = null
  msg.value = removed.length ? t('editor.pointDeleted', { name, n: removed.length }) : ''
  draw()
}

function onPanMove(e: MouseEvent) {
  if (!panning || !vp) return
  vp.panBy(e.clientX - panning.x, e.clientY - panning.y)
  panning = { x: e.clientX, y: e.clientY }
  draw()
}
function onPanUp() {
  panning = null
  window.removeEventListener('mousemove', onPanMove)
  window.removeEventListener('mouseup', onPanUp)
}

/** 画布上的悬停：更新光标位置与悬停对象（工具预览、高亮） */
function onHover(e: MouseEvent) {
  if (dragging || panning || !model.value) return
  pendingHover = e
  scheduleFrame()
}
function updateHover(e: MouseEvent) {
  if (dragging || panning || !model.value || !canvasEl.value || !vp) return
  const rect = canvasEl.value.getBoundingClientRect()
  const px = e.clientX - rect.left
  const py = e.clientY - rect.top
  cursor.value = { x: px, y: py }
  const pt = hitTest(px, py)
  const loc = pt ? null : hitLoc(px, py)
  const path = pt || loc ? null : hitPath(px, py)
  const next: typeof hover.value = pt ? { kind: 'point', name: pt } : loc ? { kind: 'location', name: loc } : path ? { kind: 'path', name: path } : null
  if (next?.name === hover.value?.name && next?.kind === hover.value?.kind && tool.value === 'select') return
  hover.value = next
  draw()
}
function onLeave() {
  pendingHover = null
  cursor.value = null
  hover.value = null
  draw()
}
function onWheel(e: WheelEvent) {
  if (!vp || !model.value) return
  const rect = canvasEl.value!.getBoundingClientRect()
  vp.zoomAt(Math.exp(-e.deltaY * 0.0015), e.clientX - rect.left, e.clientY - rect.top)
  draw()
}

function pendingDragStart(x: number, y: number) {
  dragStartScreen = { x, y }
  dragThresholdPassed = false
}

function onMove(e: MouseEvent) {
  pendingMove = e
  scheduleFrame()
}
function flushMove() {
  const e = pendingMove
  pendingMove = null
  if (!e || !dragging || !model.value) return
  const rect = canvasEl.value!.getBoundingClientRect()
  const px = e.clientX - rect.left
  const py = e.clientY - rect.top
  if (dragStartScreen && !dragThresholdPassed) {
    if (Math.hypot(px - dragStartScreen.x, py - dragStartScreen.y) < DRAG_THRESHOLD_PX) return
    dragThresholdPassed = true
    if (dragPoint || dragLoc || multiDragFrom) pushHistory()
  }
  const pos = toModel(px, py)
  if (marquee.value) {
    marquee.value = { x1: marquee.value.x1, y1: marquee.value.y1, x2: px, y2: py }
    draw()
    return
  }
  if (multiDragFrom) {
    const dx = Math.round(pos.x - multiDragFrom.x)
    const dy = Math.round(pos.y - multiDragFrom.y)
    for (const s of multiDragSnap) {
      const pt = pointsByName.value.get(s.name)
      if (pt) pt.position = { ...pt.position, x: s.x + dx, y: s.y + dy }
    }
    draw()
    return
  }
  if (dragLoc) {
    const loc = model.value.locations.find((l) => l.name === dragLoc)
    if (loc) {
      loc.position = { ...loc.position, x: Math.round(pos.x), y: Math.round(pos.y) }
      draw()
    }
    return
  }
  if (!dragPoint) return
  const pt = pointsByName.value.get(dragPoint)
  if (pt) {
    pt.position = { ...pt.position, x: Math.round(pos.x), y: Math.round(pos.y) }
    draw()
  }
}

function onUp() {
  flushMove()
  if (marquee.value && marqueeStart && model.value) {
    const a = toModel(marquee.value.x1, marquee.value.y1)
    const b = toModel(marquee.value.x2, marquee.value.y2)
    const minX = Math.min(a.x, b.x)
    const maxX = Math.max(a.x, b.x)
    const minY = Math.min(a.y, b.y)
    const maxY = Math.max(a.y, b.y)
    const inside = model.value.points.filter(
      (p) =>
        p.position.x >= minX && p.position.x <= maxX &&
        p.position.y >= minY && p.position.y <= maxY && editable(p),
    )
    if (inside.length === 1) {
      selected.value = inside[0].name
      selectedPoints.value = new Set()
      msg.value = ''
    } else if (inside.length > 1) {
      selected.value = null
      selectedPoints.value = new Set(inside.map((p) => p.name))
      msg.value = ''
    } else {
      selectedPoints.value = new Set()
      msg.value = ''
    }
  }
  marquee.value = null
  marqueeStart = null
  multiDragFrom = null
  multiDragSnap = []
  dragging = false
  dragStartScreen = null
  dragThresholdPassed = false
  dragPoint = null
  dragLoc = null
  window.removeEventListener('mousemove', onMove)
  window.removeEventListener('mouseup', onUp)
  draw()
}


async function loadPreferences() {
  if (!getToken()) return
  try {
    const prefs = await bff.getPreferences()
    editorMode.value = prefs.editor_mode
  } catch {
    /* default to simple mode */
  }
}

async function setEditorMode(mode: 'simple' | 'advanced') {
  if (editorMode.value === mode) return
  const previous = editorMode.value
  editorMode.value = mode
  try {
    await bff.setEditorMode(mode)
    // 高级功能（互斥区、图层、底图）在「地图设置」标签里；没有选中对象时
    // 直接带用户过去，避免"切了高级却找不到底图"。
    if (mode === 'advanced' && !selected.value && !selectedPath.value && !selectedLoc.value) {
      sideTab.value = 'map'
    }
  } catch (e) {
    editorMode.value = previous
    fail(t('editor.modeSaveFailed'), e)
  }
}

async function openMapPicker() {
  mapManagerOpen.value = true
  await loadMaps()
}

async function openMapFromList(m: { id: string; is_template?: boolean }) {
  if (m.is_template) {
    mapManagerOpen.value = false
    newMapSource.value = 'template'
    newMapName.value = ''
    newMapError.value = ''
    newMapOpen.value = true
    return
  }
  if (m.id === mapId.value && model.value && !saveConflict.value) {
    mapManagerOpen.value = false
    return
  }
  if (saving.value && saveInFlight) await saveInFlight
  if (dirty.value && !(await confirmDiscard())) return
  clearAutoSave()
  mapSel.value = m.id
  mapManagerOpen.value = false
  await openMap()
}

function confirmDiscard(): Promise<boolean> {
  return new Promise((resolve) => {
    dialog.warning({
      title: t('editor.discardTitle'),
      content: t('editor.discardContent'),
      positiveText: t('editor.discardAction'),
      negativeText: t('editor.keepEditing'),
      onPositiveClick: () => resolve(true),
      onNegativeClick: () => resolve(false),
      onClose: () => resolve(false),
      onMaskClick: () => resolve(false),
    })
  })
}

async function newMapFromPicker() {
  mapManagerOpen.value = false
  newMap()
}

async function newMap() {
  if (dirty.value && !(await confirmDiscard())) return
  if (!mapsList.value.length) await loadMaps()
  newMapName.value = ''
  newMapSource.value = templateMap.value ? 'template' : 'blank'
  newMapError.value = ''
  newMapOpen.value = true
}

async function createNewMap() {
  const name = newMapName.value.trim()
  if (!name) {
    newMapError.value = t('editor.mapNameRequired')
    return
  }
  newMapError.value = ''
  if (saveInFlight) await saveInFlight
  clearAutoSave()
  busy.value = true
  msg.value = ''
  try {
    const sites = await bff.sites()
    if (!sites.length) throw new Error(t('editor.noSitesHint'))
    siteId.value = sites[0].id
    const m = await bff.createMap(sites[0].id, `MAP-${Date.now()}`, name)
    draftBase = null
    mapId.value = m.id
    mapSel.value = m.id
    basemap.value = null
    basemapImg.value = null
    versions.value = []
    layers.value = []
    currentLayer.value = 0
    selected.value = null
    selectedPath.value = null
    selectedLoc.value = null
    selectedPoints.value = new Set()
    blockSel.value = new Set()
    let meta: Record<string, unknown> = {}
    if (newMapSource.value === 'blank') {
      model.value = {
        name,
        points: [],
        paths: [],
        locations: [],
        locationTypes: [{ name: 'Transfer station', allowedOperations: ['NOP'] }],
        blocks: [],
        vehicles: [],
      }
      vp?.setBlank(0.02)
    } else if (newMapSource.value === 'template') {
      const tpl = templateMap.value
      if (!tpl) throw new Error(t('editor.templateMissing'))
      const td = await bff.getDraft(tpl.id)
      model.value = restoreTwoWayPaths(structuredClone(td.payload) as MModel)
      model.value.name = name
      meta = structuredClone(td.editor_meta ?? {})
      applyLayerMeta(meta.layers as { current?: number; items?: LayerState[] } | undefined)
      basemap.value = (meta.basemap as Basemap | undefined) ?? null
      fit()
    } else {
      const km = await bff.kernelModel() as MModel
      km.name = name
      model.value = restoreTwoWayPaths(km)
      fit()
    }
    syncLayers()
    resetHistory()
    const draft = await bff.saveDraft(mapId.value, model.value, meta)
    setDraftBase(draft)
    if (basemap.value) void restoreBasemapImage(basemap.value)
    draw()
    markClean(Date.now())
    emit('map-open', mapId.value)
    done(t('editor.mapCreated', { name }))
    newMapOpen.value = false
  } catch (e) {
    newMapError.value = friendlyError(e)
  } finally {
    busy.value = false
  }
}

function removeMap(m: { id: string; name: string; code: string }) {
  dialog.error({
    title: t('editor.deleteMapConfirmTitle', { name: m.name }),
    content: t('editor.deleteMapConfirm'),
    positiveText: t('editor.deleteMap'),
    negativeText: t('common.cancel'),
    onPositiveClick: () => doRemoveMap(m),
  })
}

async function doRemoveMap(m: { id: string; name: string; code: string }) {
  try {
    await bff.deleteMap(m.id)
    if (m.id === mapId.value) {
      clearAutoSave()
      resetHistory()
      mapId.value = ''
      mapSel.value = ''
      emit('map-open', '')
      model.value = null
      basemap.value = null
      basemapImg.value = null
      versions.value = []
      layers.value = []
      revision.value = 0
      draftBase = null
      selected.value = null
      selectedPath.value = null
      selectedLoc.value = null
      selectedPoints.value = new Set()
      blockSel.value = new Set()
      dirty.value = false
      saveError.value = ''
      saveConflict.value = false
      savedSnapshot = ''
      draw()
    }
    await loadMaps()
    done(t('editor.mapDeleted', { name: m.name }))
  } catch (e) {
    fail(t('editor.deleteFailed'), e)
  }
}

async function loadMaps() {
  try {
    if (!siteId.value) {
      const sites = await bff.sites()
      if (!sites.length) throw new Error(t('editor.noSites'))
      siteId.value = sites[0].id
    }
    mapsList.value = await bff.maps(siteId.value)
    if (!mapSel.value || !mapsList.value.some((m) => m.id === mapSel.value)) {
      mapSel.value = mapId.value && mapsList.value.some((m) => m.id === mapId.value) ? mapId.value : ''
    }
  } catch (e) {
    fail(t('editor.loadMapsFailed'), e)
  }
}

async function openMap() {
  if (!mapSel.value) {
    await loadMaps()
    if (!mapSel.value) return
  }
  busy.value = true
  try {
    const d = await bff.getDraft(mapSel.value)
    resetHistory()
    layers.value = []
    currentLayer.value = 0
    mapId.value = mapSel.value
    setDraftBase(d)
    const payload = d.payload as MModel | Record<string, never>
    if (!payload || !('points' in payload)) {
      // 不要保留上一张地图的 model，否则下一次编辑/自动保存会把它写进新地图。
      model.value = null
      basemap.value = null
      basemapImg.value = null
      versions.value = []
      selected.value = null
      selectedPath.value = null
      selectedLoc.value = null
      selectedPoints.value = new Set()
      blockSel.value = new Set()
      draw()
      markClean(null)
      message.warning(t('editor.draftEmpty'))
    } else {
      model.value = restoreTwoWayPaths(payload as MModel)
      syncLayers()
      const meta = d.editor_meta as {
        basemap?: Basemap
        layers?: { current?: number; items?: LayerState[] }
      }
      applyLayerMeta(meta.layers)
      basemapImg.value = null
      replaceBasemapObjectUrl(null)
      basemap.value = meta?.basemap ? { ...meta.basemap } : null
      if (basemap.value) void restoreBasemapImage(basemap.value)
      fit()
      draw()
      markClean(null)
      emit('map-open', mapId.value)
      msg.value = ''
      await loadVersions()
    }
  } catch (e) {
    fail(t('editor.openMapFailed'), e)
  } finally {
    busy.value = false
  }
}

function localDraft() {
  return {
    payload: toRaw(model.value),
    editor_meta: {
      layers: { current: currentLayer.value, items: toRaw(layers.value) },
      ...(basemap.value ? { basemap: toRaw(basemap.value) } : {}),
    },
  }
}

function downloadDraft() {
  const data = JSON.stringify(localDraft(), null, 2)
  const url = URL.createObjectURL(new Blob([data], { type: 'application/json' }))
  const link = document.createElement('a')
  link.href = url
  link.download = `map-${mapId.value}-rev${revision.value}-local.json`
  link.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

function editorSnapshot(): string {
  return JSON.stringify(localDraft())
}

function clearAutoSave() {
  if (autoSaveTimer !== null) {
    window.clearTimeout(autoSaveTimer)
    autoSaveTimer = null
  }
}

function markClean(lastSaved: number | null = null) {
  savedSnapshot = editorSnapshot()
  dirty.value = false
  saveError.value = ''
  saveConflict.value = false
  lastSavedAt.value = lastSaved
  clearAutoSave()
}

function scheduleAutoSave() {
  if (!mapId.value || !model.value || !draftBase) return
  clearAutoSave()
  autoSaveTimer = window.setTimeout(() => {
    autoSaveTimer = null
    void persistDraft(true)
  }, 300)
}

async function persistDraft(auto: boolean): Promise<boolean> {
  if (!mapId.value || !model.value) return false
  if (currentMap.value?.is_template) {
    if (!auto) message.warning(t('editor.templateReadonlyHint'))
    return false
  }
  if (saveConflict.value || !draftBase) return false
  if (saveInFlight) {
    await saveInFlight
    if (!auto && dirty.value) return persistDraft(false)
    return !dirty.value
  }
  clearAutoSave()
  const base = draftBase
  const snapshotBefore = editorSnapshot()
  if (auto && snapshotBefore === savedSnapshot) {
    dirty.value = false
    return true
  }
  saving.value = true
  saveError.value = ''
  if (!auto) busy.value = true

  const promise = (async () => {
    try {
      const { payload, editor_meta } = localDraft()
      const d = await bff.saveDraft(mapId.value, payload, editor_meta, base)
      if (draftBase !== base) return false
      setDraftBase(d)
      lastSavedAt.value = Date.now()
      savedSnapshot = snapshotBefore
      dirty.value = editorSnapshot() !== snapshotBefore
      if (dirty.value) {
        scheduleAutoSave()
        if (!auto) message.warning(t('editor.previewChanged'))
      }
      msg.value = ''
      return !dirty.value
    } catch (e) {
      if (e instanceof HttpError && e.status === 409) {
        showConflict()
      } else {
        saveError.value = friendlyError(e)
      }
      dirty.value = true
      return false
    } finally {
      saving.value = false
      if (!auto) busy.value = false
    }
  })()
  saveInFlight = promise
  try {
    return await promise
  } finally {
    saveInFlight = null
  }
}

async function saveDraft(): Promise<boolean> {
  return persistDraft(false)
}

async function createVersion(map: string, base: DraftRef) {
  // 提交时由服务端原子核对预览所用的草稿 ID 和锁版本。
  const version = await bff.submit(map, base)
  if (map !== mapId.value || base !== draftBase) return version
  draftBase = null
  clearAutoSave()
  try {
    const next = await bff.getDraft(map)
    if (map !== mapId.value) return version
    if (next.revision !== version.revision + 1 || next.lock_version !== 0) {
      // 另一位编辑者已经写入下一版，不能让旧模型沿用他人的最新锁版本。
      showConflict()
    } else {
      setDraftBase(next)
      dirty.value = editorSnapshot() !== savedSnapshot
      if (dirty.value) scheduleAutoSave()
    }
  } catch (error) {
    saveError.value = friendlyError(error)
    saveConflict.value = true
    message.error(t('editor.nextDraftFailed'))
  }
  return version
}

async function submitVersion() {
  if (!mapId.value) return
  if (!(await saveDraft()) || !draftBase) return
  busy.value = true
  try {
    const v = await createVersion(mapId.value, draftBase)
    done(t('editor.versionCreated', { rev: v.revision }))
    await loadVersions()
  } catch (e) {
    if (e instanceof HttpError && e.status === 409) showConflict()
    else fail(t('editor.versionFailed'), e)
  } finally {
    busy.value = false
  }
}

const publishJob = ref('')
const diffLines = ref<string[]>([])
const diffRemoved = ref(0)
type CheckMode = 'compare' | 'check' | 'publish'
const checkMode = ref<CheckMode | null>(null)
const publishOpen = computed(() => checkMode.value === 'publish')
let preview: { map: string; base: DraftRef } | null = null
const report = shallowRef<MapCheck | null>(null)
const expandedCategory = ref<string | null>(null)
watch(mapId, () => { expandedCategory.value = null })
const checkFailure = ref('')
let checkTimer: number | undefined
let checkRequest: AbortController | undefined

function cancelCheck() {
  window.clearTimeout(checkTimer)
  checkRequest?.abort()
}

// 自动检查和手动检查都使用当前编辑内容，包括尚未保存或因结构错误无法保存的修改。
async function checkMap() {
  cancelCheck()
  const controller = new AbortController()
  checkRequest = controller
  checkFailure.value = ''
  try {
    const result = await bff.checkForPublish(mapId.value, toRaw(model.value), controller.signal)
    if (controller.signal.aborted) return
    report.value = result
    return result
  } catch (e) {
    if (controller.signal.aborted) return
    report.value = null
    checkFailure.value = friendlyError(e)
    throw e
  }
}

function scheduleCheck() {
  cancelCheck()
  report.value = null
  checkFailure.value = ''
  checkMode.value = null
  preview = null
  if (!mapId.value || !model.value) return
  checkTimer = window.setTimeout(() => {
    // 自动检查失败在侧栏显示，手动检查时再弹出提示。
    void checkMap().catch(() => undefined)
  }, 400)
}

function issueText(issue: MapIssue): string {
  const key = `check.${issue.code}`
  if (!(key in dict)) return issue.detail
  const params: Record<string, string | number> = {}
  for (const [k, v] of Object.entries(issue.params ?? {})) params[k] = Array.isArray(v) ? joinLabels(v) : v
  return t(key, params)
}

const issueGroups = computed(() => {
  const issues = report.value?.issues ?? []
  return [
    { tone: 'err', title: t('editor.checkErrors', { n: report.value?.errors ?? 0 }), items: issues.filter((i) => i.severity === 'error') },
    { tone: 'warn', title: t('editor.checkWarnings', { n: report.value?.warnings ?? 0 }), items: issues.filter((i) => i.severity === 'warning') },
  ].filter((g) => g.items.length)
})

type IssueTarget =
  | { kind: 'point'; item: MPoint }
  | { kind: 'path'; item: MPath }
  | { kind: 'location'; item: MLocation }

const issueTargets = computed(() => {
  const objects = new Map<string, IssueTarget>()
  for (const item of model.value?.points ?? []) objects.set(item.name, { kind: 'point', item })
  for (const item of model.value?.paths ?? []) {
    objects.set(item.name, { kind: 'path', item })
    if (item.returnPathName) objects.set(item.returnPathName, { kind: 'path', item })
  }
  for (const item of model.value?.locations ?? []) objects.set(item.name, { kind: 'location', item })
  return objects
})

function issueTarget(issue: MapIssue) {
  const p = issue.params ?? {}
  const path = p.path ?? (Array.isArray(p.paths) ? p.paths[0] : undefined)
  const location = p.location ?? issue.details?.[0]?.location ?? (Array.isArray(p.locations) ? p.locations[0] : undefined)
  const name = path ?? location ?? p.point ?? p.name
  return typeof name === 'string' ? issueTargets.value.get(name) : undefined
}

function locateIssue(issue: MapIssue) {
  const target = issueTarget(issue)
  if (!target) return
  const layer = ensureLayer(layerOf(target.item))
  if (layer.locked || !layer.visible) {
    message.info(t('editor.issueLayerUnavailable', { name: layerLabel(layer) }))
    return
  }
  setTool('select')
  sideTab.value = 'props'
  selectedPoints.value = new Set()
  if (target.kind === 'path') {
    const path = target.item
    selected.value = null
    selectedLoc.value = null
    selectedPath.value = path.name
    const a = pointsByName.value.get(path.srcPointName)?.position
    const b = pointsByName.value.get(path.destPointName)?.position
    if (a && b) vp?.centerOn({ x: (a.x + b.x) / 2, y: (a.y + b.y) / 2 })
    else if (a) vp?.centerOn(a)
    else if (b) vp?.centerOn(b)
  } else {
    if (target.kind === 'point') selectPointByName(target.item.name)
    else selectLocByName(target.item.name)
    vp?.centerOn(target.item.position)
  }
  draw()
}

function updateDiff(draft: MModel, km: MModel) {
  const lines: string[] = []
  const collections = [
    ['points', t('editor.points')],
    ['paths', t('editor.paths')],
    ['locations', t('editor.locations')],
    ['blocks', t('editor.blocksLabel')],
  ] as const
  let removed = 0
  for (const [key, label] of collections) {
    const draftNames = new Set((draft[key] ?? []).map((i) => i.name))
    const kernelNames = new Set((km[key] ?? []).map((i) => i.name))
    const added = [...draftNames].filter((n) => !kernelNames.has(n)).length
    const gone = [...kernelNames].filter((n) => !draftNames.has(n)).length
    removed += gone
    if (added || gone) lines.push(`${label}: +${added} / -${gone}`)
  }
  const kPoints = new Map((km.points ?? []).map((p) => [p.name, p.position]))
  const moved = draft.points.filter((p) => {
    const kp = kPoints.get(p.name)
    return kp && (kp.x !== p.position.x || kp.y !== p.position.y)
  }).length
  if (moved) lines.push(t('editor.diffPointMoved', { n: moved }))
  const kPaths = new Map((km.paths ?? []).map((p) => [p.name, p]))
  const changed = draft.paths.filter((p) => {
    const kp = kPaths.get(p.name)
    return kp && (kp.srcPointName !== p.srcPointName || kp.destPointName !== p.destPointName ||
      kp.returnPathName !== p.returnPathName || !!kp.locked !== !!p.locked || (kp.maxVelocity ?? 1000) !== (p.maxVelocity ?? 1000) ||
      (kp.maxReverseVelocity ?? 0) !== (p.maxReverseVelocity ?? 0))
  })
  if (changed.length) lines.push(t('editor.diffPathsChanged', { n: changed.length }))
  if (!lines.length) lines.push(t('editor.diffSame'))
  diffLines.value = lines
  diffRemoved.value = removed
}

async function showCheck(mode: CheckMode) {
  const map = mapId.value
  const draft = model.value
  if (!map || !draft || busy.value) return
  busy.value = true
  preview = null
  try {
    const site = bff.kernelModel() as Promise<MModel>
    const [result, km] = await Promise.all([checkMap(), mode === 'check' ? site.catch(() => null) : site])
    if (!result || result !== report.value || map !== mapId.value) {
      if (!disposed) message.warning(t('editor.previewChanged'))
      return
    }
    // 仅发布需要锁定草稿版本。纯检查不写库，编辑中的错误也可以完整显示。
    if (mode === 'publish' && !result.errors) {
      if (!(await saveDraft()) || !draftBase) return
      if (result !== report.value || map !== mapId.value || dirty.value || saving.value) {
        message.warning(t('editor.previewChanged'))
        return
      }
      preview = { map, base: draftBase }
    }
    if (km) updateDiff(draft, restoreTwoWayPaths(km))
    else {
      diffLines.value = [t('editor.diffUnavailable')]
      diffRemoved.value = 0
    }
    checkMode.value = mode
  } catch (e) {
    message.error(t('editor.diffFailed', { err: friendlyError(e) }))
  } finally {
    busy.value = false
  }
}

async function waitForPublish(jobId: string, revisionNo: number) {
  publishJob.value = jobId
  // 等待窗口覆盖后端 120 秒静默期。查询中断时只重查原任务，不重复发布。
  const deadline = Date.now() + 150_000
  let missed = 0
  while (Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 1000))
    if (publishJob.value !== jobId) return
    const st = await bff.publishState(jobId).catch(() => null)
    if (publishJob.value !== jobId) return
    if (!st) {
      msg.value = t('editor.publishRetry')
      if (++missed >= 5) break
      continue
    }
    missed = 0
    if (st.state === 'SUPERSEDED') {
      msg.value = ''
      message.info(t('editor.publishSuperseded', { rev: revisionNo }))
      await loadVersions()
      return
    }
    if (st.state === 'ACTIVE') {
      msg.value = ''
      done(t('editor.publishedOk', { rev: revisionNo }))
      await loadVersions()
      return
    }
    if (st.state === 'ROLLED_BACK' || st.state === 'FAILED') {
      msg.value = ''
      const label = st.state === 'ROLLED_BACK' ? t('editor.publishRolledBack') : t('editor.publishUnverified')
      message.error(label + (st.error ? `${colon.value}${st.error}` : ''), { duration: 10000 })
      await loadVersions()
      return
    }
    msg.value = st.state === 'ROLLING_BACK' ? t('editor.rollingBack') : st.error || t('editor.publishInProgress')
  }
  msg.value = t('editor.publishStillRunning', { id: jobId })
  message.warning(msg.value, { duration: 10000 })
}

async function confirmPublish() {
  const candidate = preview
  preview = null
  checkMode.value = null
  if (!report.value || report.value.errors || !candidate || candidate.map !== mapId.value || candidate.base !== draftBase || dirty.value || saving.value) {
    message.warning(t('editor.previewChanged'))
    return
  }
  busy.value = true
  try {
    const v = await createVersion(candidate.map, candidate.base)
    const res = await bff.publish(v.id)
    if (res.approval_id) {
      message.info(t('editor.publishNeedsApproval'))
      return
    }
    if (!res.id) {
      message.error(t('editor.publishJobMissing'))
      return
    }
    await waitForPublish(res.id, v.revision)
  } catch (e) {
    msg.value = ''
    if (candidate.base === draftBase && e instanceof HttpError && e.status === 409) showConflict()
    else fail(t('editor.publishFailed'), e)
  } finally {
    busy.value = false
  }
}

function republishVersion(v: { id: string; revision: number }) {
  dialog.warning({
    title: t('editor.republishTitle', { rev: v.revision }),
    content: t('editor.republishContent'),
    positiveText: t('editor.republish'),
    negativeText: t('common.cancel'),
    onPositiveClick: () => doRepublish(v),
  })
}

async function doRepublish(v: { id: string; revision: number }) {
  busy.value = true
  try {
    const res = await bff.publish(v.id)
    if (res.approval_id) {
      message.info(t('editor.publishNeedsApproval'))
      return
    }
    if (!res.id) {
      message.error(t('editor.publishJobMissing'))
      return
    }
    await waitForPublish(res.id, v.revision)
  } catch (e) {
    msg.value = ''
    fail(t('editor.republishFailed'), e)
  } finally {
    busy.value = false
  }
}

function shortTime(value: string): string {
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US', {
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  })
}

function fullTime(value: string): string {
  const d = new Date(value)
  if (Number.isNaN(d.getTime())) return value
  return d.toLocaleString(locale.value === 'zh' ? 'zh-CN' : 'en-US')
}

function onKey(e: KeyboardEvent) {
  if (checkMode.value) {
    if (e.key === 'Escape') checkMode.value = null
    return
  }
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's') {
    e.preventDefault()
    void saveDraft()
    return
  }
  const target = e.target as HTMLElement | null
  if (target && ['INPUT', 'SELECT', 'TEXTAREA'].includes(target.tagName)) return
  if (!props.active) return
  if (e.key === ' ' && target?.closest('button')) return
  if (e.key === ' ' && !spaceDown) {
    spaceDown = true
    canvasEl.value?.classList.add('pan')
    e.preventDefault()
    return
  }
  if (!e.ctrlKey && !e.metaKey && !e.altKey && model.value) {
    const k = e.key.toLowerCase()
    const shortcut: Record<string, Tool> = { v: 'select', l: 'link', p: 'add', k: 'addloc' }
    if (shortcut[k]) {
      setTool(shortcut[k])
      return
    }
    if (k === 'e' && editorMode.value === 'advanced') {
      setTool('envelope')
      return
    }
    if (k === '0') return fitView()
    if (k === '=' || k === '+') return zoomBy(1.25)
    if (k === '-') return zoomBy(0.8)
  }
  if (e.key === 'Delete' || e.key === 'Backspace') {
    if (selectedPoints.value.size > 1) {
      e.preventDefault()
      deleteMultiPoints()
    } else if (selected.value) {
      e.preventDefault()
      deleteSelected()
    } else if (selectedPath.value) {
      e.preventDefault()
      deleteSelectedPath()
    } else if (selectedLoc.value) {
      e.preventDefault()
      deleteLocation()
    }
  } else if (e.key === 'Enter' && tool.value === 'envelope' && !pausedEnvelopeLayer.value && envelopeVertices.value.length >= 3) {
    e.preventDefault()
    finishEnvelope()
  } else if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'z') {
    e.preventDefault()
    undo()
  } else if (e.key === 'Escape') {
    setTool('select')
    blockSel.value = new Set()
    selectedPoints.value = new Set()
    marquee.value = null
    draw()
  }
}

function onKeyUp(e: KeyboardEvent) {
  if (e.key === ' ') {
    spaceDown = false
    canvasEl.value?.classList.remove('pan')
  }
}

function setTool(next: Tool) {
  if (next !== 'link') linkBoth.value = false
  tool.value = next
  linkFromName.value = null
  envelopePathName.value = null
  envelopeVertices.value = []
  draw()
}

async function openRouteMap() {
  const id = props.initialMapId
  if (!id) return
  if (mapId.value === id && model.value) return
  mapSel.value = id
  await openMap()
}

watch(
  () => props.initialMapId,
  async (id) => {
    if (!id || id === mapId.value) return
    if (saving.value && saveInFlight) await saveInFlight
    if (dirty.value) {
      if (!(await confirmDiscard())) {
        emit('map-open', mapId.value)
        return
      }
      clearAutoSave()
    }
    mapSel.value = id
    await openMap()
  },
)

function onBeforeUnload(e: BeforeUnloadEvent) {
  if (dirty.value || saveError.value) {
    e.preventDefault()
    e.returnValue = ''
  }
}

onMounted(() => {
  window.addEventListener('beforeunload', onBeforeUnload)
  ro = new ResizeObserver(resize)
  ro.observe(canvasEl.value!)
  resize()
  window.addEventListener('keydown', onKey)
  window.addEventListener('keyup', onKeyUp)
  void loadPreferences()
  void openRouteMap()
})
onActivated(() => {
  resize()
  draw()
})

onBeforeUnmount(() => {
  disposed = true
  cancelCheck()
  if (paintFrame !== null) window.cancelAnimationFrame(paintFrame)
  flushMove()
  onPanUp()
  window.removeEventListener('mousemove', onMove)
  window.removeEventListener('mouseup', onUp)
  replaceBasemapObjectUrl(null)
  clearAutoSave()
  if (getToken() && dirty.value) void persistDraft(true)
  publishJob.value = ''
  window.removeEventListener('beforeunload', onBeforeUnload)
  ro?.disconnect()
  window.removeEventListener('keydown', onKey)
  window.removeEventListener('keyup', onKeyUp)
})

watch([model, basemap, layers, currentLayer], () => {
  scheduleCheck()
  if (!model.value) return
  if (!dirty.value && editorSnapshot() === savedSnapshot) return
  dirty.value = true
  if (!saveConflict.value) saveError.value = ''
  scheduleAutoSave()
}, { deep: true })

watch([selected, linkBoth], draw)
watch([selected, selectedPath, selectedLoc], ([a, b, c]) => {
  if (a || b || c) sideTab.value = 'props'
})
// 高级模式下如果没有任何选中对象，默认把「地图设置」露出来；
// 否则从偏好里恢复 advanced 时，用户仍然停在空的属性页，找不到底图。
watch(
  editorMode,
  (mode) => {
    if (mode === 'advanced' && !selected.value && !selectedPath.value && !selectedLoc.value) {
      sideTab.value = 'map'
    }
  },
  { immediate: true },
)
</script>

<template>
  <div class="editor">
    <header class="page-head top">
      <span class="page-title">{{ t('editor.title') }}</span>
      <button class="map-context" :disabled="busy" @click="openMapPicker">
        <MapIcon :size="15" :stroke-width="1.75" />
        <span class="map-context-name">{{ currentMapName || t('editor.chooseMap') }}</span>
        <span v-if="mapId" class="map-context-rev">rev {{ revision }}</span>
        <ChevronDown :size="14" :stroke-width="1.75" class="map-context-chev" />
      </button>
      <span v-if="saveState.text" class="save-state" :class="saveState.tone">
        <span class="dot" :class="{ ok: saveState.tone === 'ok', warn: saveState.tone === 'warn', err: saveState.tone === 'err', accent: saveState.tone === 'busy' }" />
        {{ saveState.text }}
        <button v-if="saveConflict" class="link-btn" @click="downloadDraft">{{ t('editor.downloadLocal') }}</button>
        <button v-else-if="saveState.tone === 'err'" class="link-btn" @click="saveDraft">{{ t('editor.retry') }}</button>
      </span>
      <span class="spacer" />
      <div class="segmented mode-switch" :aria-label="t('editor.editMode')">
        <NTooltip>
          <template #trigger>
            <button :class="{ active: editorMode === 'simple' }" @click="setEditorMode('simple')">{{ t('editor.simple') }}</button>
          </template>
          {{ t('editor.simpleHint') }}
        </NTooltip>
        <NTooltip>
          <template #trigger>
            <button :class="{ active: editorMode === 'advanced' }" @click="setEditorMode('advanced')">{{ t('editor.advanced') }}</button>
          </template>
          {{ t('editor.advancedHint') }}
        </NTooltip>
      </div>
      <button :disabled="busy" @click="newMap">
        <FilePlus2 :size="15" :stroke-width="1.75" />{{ t('editor.newMap') }}
      </button>
      <button :disabled="busy || !mapId" @click="showCheck('compare')">
        <GitCompareArrows :size="15" :stroke-width="1.75" />{{ t('editor.compareSite') }}
      </button>
      <button :disabled="busy || !mapId" class="primary" @click="showCheck('publish')">
        <Upload :size="15" :stroke-width="1.75" />{{ t('editor.publish') }}
      </button>
    </header>

    <div v-if="currentMap?.is_template" class="readonly-banner">
      <Layers :size="15" :stroke-width="1.75" />
      {{ t('editor.templateReadonly') }}
      <button class="ghost small" @click="newMap">{{ t('editor.newCopy') }}</button>
    </div>

    <div v-if="newMapOpen" class="modal-backdrop" @click.self="newMapOpen = false">
      <div class="modal">
        <h3>{{ t('editor.newMap') }}</h3>
        <label class="modal-field">
          <span>{{ t('editor.mapName') }}</span>
          <input v-model="newMapName" autofocus :placeholder="t('editor.mapNamePlaceholder')" @keyup.enter="createNewMap" />
        </label>
        <div class="modal-field">
          <span>{{ t('editor.startFrom') }}</span>
          <div class="source-pick">
            <button v-if="templateMap" :class="{ on: newMapSource === 'template' }" @click="newMapSource = 'template'">
              <Layers :size="18" :stroke-width="1.75" />
              <b>{{ t('editor.builtinTemplate') }}</b>
              <small>{{ t('editor.templateCopyHint', { name: templateMap.name }) }}</small>
            </button>
            <button :class="{ on: newMapSource === 'blank' }" @click="newMapSource = 'blank'">
              <FilePlus2 :size="18" :stroke-width="1.75" />
              <b>{{ t('editor.blankMap') }}</b>
              <small>{{ t('editor.blankMapHint') }}</small>
            </button>
            <button :class="{ on: newMapSource === 'kernel' }" @click="newMapSource = 'kernel'">
              <Copy :size="18" :stroke-width="1.75" />
              <b>{{ t('editor.copySiteMap') }}</b>
              <small>{{ t('editor.copySiteHint') }}</small>
            </button>
          </div>
        </div>
        <p v-if="newMapError" class="modal-error">{{ newMapError }}</p>
        <div class="modal-actions">
          <button class="ghost" :disabled="busy" @click="newMapOpen = false">{{ t('common.cancel') }}</button>
          <button class="primary" :disabled="busy || !newMapName.trim()" @click="createNewMap">
            {{ busy ? t('editor.creating') : t('editor.createMap') }}
          </button>
        </div>
      </div>
    </div>

    <div v-if="mapManagerOpen" class="modal-backdrop" @click.self="mapManagerOpen = false">
      <div class="modal map-manager">
        <h3>{{ t('editor.chooseMapTitle') }}</h3>
        <div class="map-list">
          <button v-for="m in selectableMaps" :key="m.id" class="map-row" :class="{ current: m.id === mapId }" @click="openMapFromList(m)">
            <span class="map-row-icon"><MapIcon :size="16" :stroke-width="1.75" /></span>
            <span class="map-row-main">
              <b>{{ m.name }}</b>
              <code>{{ m.code }}</code>
            </span>
            <span v-if="m.is_template" class="tag warn">{{ t('editor.inTemplate') }}</span>
            <span v-else-if="m.id === mapId" class="tag accent">{{ t('editor.editing') }}</span>
            <span v-else-if="m.status === 'published'" class="tag ok">{{ t('editor.published') }}</span>
            <span v-if="!m.is_template" class="map-row-del" role="button" tabindex="0" :title="t('editor.deleteMap')" @click.stop="removeMap(m)" @keydown.enter.stop="removeMap(m)">
              <Trash2 :size="15" :stroke-width="1.75" />
            </span>
          </button>
          <div v-if="!mapsList.length" class="empty small">{{ t('editor.noMaps') }}</div>
        </div>
        <div class="modal-actions">
          <button class="ghost" @click="mapManagerOpen = false">{{ t('common.close') }}</button>
          <button class="primary" @click="newMapFromPicker"><FilePlus2 :size="15" :stroke-width="1.75" />{{ t('editor.newMap') }}</button>
        </div>
      </div>
    </div>

    <div v-if="checkMode && report" class="modal-backdrop" @click.self="checkMode = null">
      <div class="modal publish-modal">
        <h3>{{ t(publishOpen ? 'editor.publishTitle' : checkMode === 'check' ? 'editor.checkTitle' : 'editor.compareTitle') }}</h3>
        <p v-if="publishOpen" class="modal-hint">{{ t('editor.publishHint', { name: currentMapName || t('editor.chooseMap'), rev: revision }) }}</p>
        <div class="diff-list">
          <div v-for="(line, i) in diffLines" :key="i" class="diff-line">{{ line }}</div>
        </div>
        <div v-if="diffRemoved" class="callout warn">{{ t(diffRemoved === 1 ? 'editor.deleteElement' : 'editor.deleteElements', { n: diffRemoved }) }}</div>
        <div v-for="group in issueGroups" :key="group.tone" class="callout" :class="group.tone">
          <b>{{ group.title }}</b>
          <div v-for="(issue, index) in group.items" :key="issue.code + index" class="check-issue">
            {{ issueText(issue) }}
            <details v-if="issue.details?.length">
              <summary>{{ t('editor.showAffected') }}</summary>
              <div v-for="row in issue.details" :key="row.location">{{ row.location }} → {{ joinLabels(row.others) }}</div>
            </details>
          </div>
        </div>
        <div v-if="!report.issues.length" class="all-good">
          <CircleCheck :size="18" />{{ t('editor.structureOk') }}
        </div>
        <div class="modal-actions">
          <template v-if="publishOpen">
            <button class="ghost" :disabled="busy" @click="checkMode = null">{{ t('common.cancel') }}</button>
            <button class="primary" :disabled="busy || report.errors > 0" @click="confirmPublish">
              <Upload :size="15" :stroke-width="1.75" />{{ busy ? t('editor.publishing') : t('editor.confirmPublish') }}
            </button>
          </template>
          <button v-else @click="checkMode = null">{{ t('common.close') }}</button>
        </div>
      </div>
    </div>

    <main class="body">
      <div class="stage">
        <canvas
          ref="canvasEl"
          class="canvas"
          :class="`tool-${tool}`"
          @mousedown.prevent="onDown"
          @mousemove="onHover"
          @mouseleave="onLeave"
          @wheel.prevent="onWheel"
          @dblclick.prevent="onDblClick"
          @contextmenu.prevent
        />

        <div v-if="!model" class="empty-editor">
          <div class="empty-editor-card">
            <span class="empty-art"><MapIcon :size="26" :stroke-width="1.5" /></span>
            <h3>{{ t('editor.emptyTitle') }}</h3>
            <p>{{ t('editor.emptyHint') }}</p>
            <div class="empty-actions">
              <button class="primary" :disabled="busy" @click="newMap"><FilePlus2 :size="15" :stroke-width="1.75" />{{ t('editor.newMap') }}</button>
              <button :disabled="busy" @click="openMapPicker"><FolderOpen :size="15" :stroke-width="1.75" />{{ t('editor.openExisting') }}</button>
            </div>
          </div>
        </div>

        <div v-if="model" class="tool-rail" role="toolbar" :aria-label="t('editor.tools')">
          <template v-for="tl in TOOLS" :key="tl.key">
            <NTooltip v-if="tl.key !== 'envelope' || editorMode === 'advanced'" placement="right">
              <template #trigger>
                <button class="rail-btn" :class="{ active: tool === tl.key }" :aria-label="t(tl.labelKey)" @click="setTool(tl.key)">
                  <MousePointer2 v-if="tl.key === 'select'" :size="18" :stroke-width="1.75" />
                  <Spline v-else-if="tl.key === 'link'" :size="18" :stroke-width="1.75" />
                  <CirclePlus v-else-if="tl.key === 'add'" :size="18" :stroke-width="1.75" />
                  <PackagePlus v-else-if="tl.key === 'addloc'" :size="18" :stroke-width="1.75" />
                  <Hexagon v-else :size="18" :stroke-width="1.75" />
                </button>
              </template>
              <div class="tip">
                <b>{{ t(tl.labelKey) }}</b><kbd>{{ tl.kbd }}</kbd>
                <div class="tip-sub">{{ t(tl.hintKey) }}</div>
              </div>
            </NTooltip>
          </template>
          <span class="rail-sep" />
          <NTooltip placement="right">
            <template #trigger>
              <button class="rail-btn" :disabled="!history.length" :aria-label="t('editor.undo')" @click="undo">
                <Undo2 :size="18" :stroke-width="1.75" />
              </button>
            </template>
            <div class="tip"><b>{{ t('editor.undo') }}</b><kbd>⌘Z</kbd></div>
          </NTooltip>
        </div>

        <div v-if="model && (toolHint || tool !== 'select' || selectedPoints.size > 1)" class="hint-bar">
          <template v-if="selectedPoints.size > 1 && tool === 'select'">
            <span>{{ t('editor.selectedPoints', { n: selectedPoints.size }) }}</span>
            <button class="ghost small" @click="selectedPoints = new Set(); draw()">{{ t('editor.clearSelection') }}</button>
            <button class="danger small" @click="deleteMultiPoints">{{ t('common.delete') }}</button>
          </template>
          <template v-else-if="tool === 'envelope' && pausedEnvelopeLayer">
            <span>{{ t(pausedEnvelopeLayer.visible ? 'editor.envelopeLocked' : 'editor.envelopeHidden', { name: layerLabel(pausedEnvelopeLayer) }) }}</span>
            <button class="ghost small" @click="cancelEnvelope">{{ t('common.cancel') }}</button>
          </template>
          <template v-else-if="tool === 'envelope' && envelopePath && envelopeVertices.length">
            <span>{{ t('editor.verticesPlaced', { n: envelopeVertices.length }) }}{{ envelopeVertices.length >= 3 ? t('editor.pressEnter') : '' }}</span>
            <button class="ghost small" @click="cancelEnvelope">{{ t('common.cancel') }}</button>
            <button class="primary small" :disabled="envelopeVertices.length < 3" @click="finishEnvelope">{{ t('editor.finish') }}</button>
          </template>
          <template v-else>
            <div v-if="tool === 'link'" class="segmented link-mode" role="group" :aria-label="t('editor.link')">
              <button :class="{ active: !linkBoth }" :aria-pressed="!linkBoth" @click="linkBoth = false">
                <ArrowRight :size="14" aria-hidden="true" />{{ t('editor.oneway') }}
              </button>
              <button :class="{ active: linkBoth }" :aria-pressed="linkBoth" :title="t('editor.linkBothHint')" @click="linkBoth = true">
                <MoveHorizontal :size="14" aria-hidden="true" />{{ t('editor.bidirectional') }}
              </button>
            </div>
            <span>{{ toolHint }}</span>
            <button v-if="tool !== 'select'" class="ghost small" @click="setTool('select')">{{ t('editor.finish') }} <kbd>Esc</kbd></button>
          </template>
        </div>

        <div v-if="model" class="map-ctrl">
          <NPopover trigger="click" placement="top-end" :show-arrow="false" raw>
            <template #trigger>
              <button class="ctrl-btn" :aria-label="t('editor.display')" :title="t('editor.display')"><Layers :size="16" :stroke-width="1.75" /></button>
            </template>
            <div class="layer-panel">
              <div class="layer-title">{{ t('editor.mapDisplay') }}</div>
              <div class="layer-row" @click="showLocationNames = !showLocationNames; draw()"><span>{{ t('editor.layerLocationNames') }}</span><NSwitch :value="showLocationNames" size="small" @click.stop @update:value="(v: boolean) => { showLocationNames = v; draw() }" /></div>
              <div class="layer-row" @click="showPointNames = !showPointNames; draw()"><span>{{ t('editor.layerPointNames') }}</span><NSwitch :value="showPointNames" size="small" @click.stop @update:value="(v: boolean) => { showPointNames = v; draw() }" /></div>
              <div class="layer-row" @click="showDirections = !showDirections; draw()"><span>{{ t('editor.layerDirections') }}</span><NSwitch :value="showDirections" size="small" @click.stop @update:value="(v: boolean) => { showDirections = v; draw() }" /></div>
              <div v-if="editorMode === 'advanced'" class="layer-row" @click="showEnvelopes = !showEnvelopes; draw()"><span>{{ t('editor.vehicleEnvelope') }}</span><NSwitch :value="showEnvelopes" size="small" @click.stop @update:value="(v: boolean) => { showEnvelopes = v; draw() }" /></div>
            </div>
          </NPopover>
          <div class="ctrl-group">
            <button class="ctrl-btn" :aria-label="t('editor.zoomIn')" :title="t('editor.zoomIn')" @click="zoomBy(1.25)"><Plus :size="16" :stroke-width="1.75" /></button>
            <span class="zoom-num">{{ Math.round(zoomLevel * 100) }}%</span>
            <button class="ctrl-btn" :aria-label="t('editor.zoomOut')" :title="t('editor.zoomOut')" @click="zoomBy(0.8)"><Minus :size="16" :stroke-width="1.75" /></button>
          </div>
          <button class="ctrl-btn" :aria-label="t('editor.fitViewShort')" :title="t('editor.fitView')" @click="fitView"><Maximize :size="15" :stroke-width="1.75" /></button>
        </div>
      </div>

      <aside v-if="model" class="side">
        <div class="tabs" role="tablist">
          <button role="tab" :class="{ active: sideTab === 'props' }" @click="sideTab = 'props'">{{ t('editor.tabProps') }}</button>
          <button role="tab" :class="{ active: sideTab === 'map' }" @click="sideTab = 'map'">{{ t('editor.tabMap') }}</button>
          <button role="tab" :class="{ active: sideTab === 'check' }" @click="sideTab = 'check'">
            {{ t('editor.tabCheck') }}
            <span v-if="report?.issues.length" class="tab-alert" :class="{ err: report.errors }">{{ report.issues.length }}</span>
          </button>
        </div>

        <div v-if="sideTab === 'props'" class="pane">
          <template v-if="selectedPoint">
            <div class="obj-head">
              <span class="obj-icon point"><CircleDot :size="18" :stroke-width="1.75" /></span>
              <div class="obj-title">
                <h3 class="mono">{{ selectedPoint.name }}</h3>
                <span class="obj-kind">{{ t(selectedPoint.type === 'PARK_POSITION' ? 'editor.parkingSpot' : 'editor.pathPoint') }}</span>
              </div>
            </div>
            <div class="field">
              <span class="field-label">{{ t('common.type') }}</span>
              <div class="segmented full">
                <button v-for="pt in POINT_TYPES" :key="pt.value" :class="{ active: selectedPoint.type === pt.value }" @click="pushHistory(); selectedPoint.type = pt.value; draw()">
                  {{ t(pt.labelKey) }}
                </button>
              </div>
            </div>
            <div v-if="editorMode === 'advanced'" class="field">
              <span class="field-label">{{ t('editor.layer') }}</span>
              <NSelect
                :value="layerOf(selectedPoint)"
                :options="layerOptions()"
                size="small"
                @update:value="(v: number) => setObjectLayer(selectedPoint!, v)"
              />
            </div>
            <div class="field">
              <span class="field-label">{{ t('editor.position') }} <small>m</small></span>
              <div class="xy">
                <label><i>X</i><input v-memo="[selectedPoint.position, selectedPoint.position.x]" :value="mm(selectedPoint.position.x)" type="number" step="0.1" @change="setMm(selectedPoint.position, 'x', $event)" /></label>
                <label><i>Y</i><input v-memo="[selectedPoint.position, selectedPoint.position.y]" :value="mm(selectedPoint.position.y)" type="number" step="0.1" @change="setMm(selectedPoint.position, 'y', $event)" /></label>
              </div>
            </div>
            <div v-if="locationsForPoint(selectedPoint.name).length" class="field">
              <span class="field-label">{{ t('editor.parkingLocations') }}</span>
              <div class="chips">
                <button v-for="l in locationsForPoint(selectedPoint.name)" :key="l.name" class="chip" @click="selectLocByName(l.name)">{{ l.name }}</button>
              </div>
            </div>
            <div class="obj-actions">
              <button class="danger" @click="deleteSelected"><Trash2 :size="15" :stroke-width="1.75" />{{ t('editor.deletePoint') }}<kbd>Del</kbd></button>
            </div>
          </template>

          <template v-else-if="selectedPathObj">
            <div class="obj-head">
              <span class="obj-icon path"><component :is="selectedPathObj.maxVelocity === 0 ? ArrowLeft : pathPair || selectedPathObj.returnPathName || reversible ? MoveHorizontal : ArrowRight" :size="18" :stroke-width="1.75" /></span>
              <div class="obj-title">
                <h3>{{ t('editor.path') }}</h3>
                <span class="obj-kind">{{ t(pathKind(selectedPathObj, !!pathPair)) }}{{ selectedPathObj.locked ? ' · ' + t('editor.locked') : '' }}</span>
              </div>
            </div>
            <PathPicker :paths="pathChoices" :selected="selectedPathObj" :pair="pathPair"
              @pick="selectedPath = $event; draw()" @point="selectPointByName">
              <NTooltip v-if="!selectedPathObj.returnPathName">
                <template #trigger>
                  <button class="ghost icon-btn" :aria-label="t('editor.reverseDirection')" @click="reversePath"><ArrowLeftRight :size="15" :stroke-width="1.75" /></button>
                </template>
                {{ t('editor.reverseDirection') }}
              </NTooltip>
            </PathPicker>
            <div v-if="!reversible && selectedPathObj.maxVelocity !== 0 && parallelPaths.length === 1" class="field">
              <span class="field-label">{{ t('editor.pathDirection') }}</span>
              <div class="segmented full" role="group" :aria-label="t('editor.pathDirection')">
                <button :class="{ active: !selectedPathObj.returnPathName }" :aria-pressed="!selectedPathObj.returnPathName"
                  @click="setTwoWay(selectedPathObj!, false)">
                  {{ t('editor.oneway') }}
                </button>
                <button :class="{ active: !!selectedPathObj.returnPathName }" :aria-pressed="!!selectedPathObj.returnPathName"
                  :title="t('editor.linkBothHint')" @click="setTwoWay(selectedPathObj!, true)">
                  {{ t('editor.bidirectional') }}
                </button>
              </div>
              <small v-if="selectedPathObj.returnPathName" class="muted path-note">
                {{ selectedBlock ? t('monitor.blocks') + colon + selectedBlock.name : t('editor.aisleHint') }}
              </small>
            </div>
            <div v-if="editorMode === 'advanced'" class="field">
              <span class="field-label">{{ t('editor.layer') }}</span>
              <NSelect
                :value="layerOf(selectedPathObj)"
                :options="layerOptions()"
                size="small"
                @update:value="(v: number) => setObjectLayer(selectedPathObj!, v)"
              />
            </div>
            <div class="field">
              <span class="field-label">{{ t(selectedPathObj.returnPathName ? 'monitor.speedLimit' : 'editor.speedLimit') }} <small>m/s</small></span>
              <input v-memo="[selectedPathObj, selectedPathObj.maxVelocity]" :value="mm(selectedPathObj.maxVelocity)" type="number" step="0.001" min="0" @change="setMm(selectedPathObj, 'maxVelocity', $event)" />
            </div>
            <div v-if="!selectedPathObj.returnPathName && (reversible || editorMode === 'advanced')" class="switch-field" @click="reversible = !reversible">
              <span><b>{{ t('editor.allowReverse') }}</b><small>{{ t('editor.allowReverseHint') }}</small></span>
              <NSwitch :value="reversible" size="small" @click.stop @update:value="(v: boolean) => (reversible = v)" />
            </div>
            <div v-if="reversible" class="field">
              <span class="field-label">{{ t('editor.reverseSpeedLimit') }} <small>m/s</small></span>
              <input v-memo="[selectedPathObj, selectedPathObj.maxReverseVelocity]" :value="mm(selectedPathObj.maxReverseVelocity)" type="number" step="0.001" min="0" @change="setMm(selectedPathObj, 'maxReverseVelocity', $event)" />
            </div>
            <div class="switch-field" @click="pushHistory(); selectedPathObj!.locked = !selectedPathObj!.locked; draw()">
              <span><b>{{ t(pathPair ? 'editor.lockDirection' : 'editor.lockPath') }}</b><small>{{ t(pathPair ? 'editor.lockDirectionHint' : 'editor.lockPathHint') }}</small></span>
              <NSwitch :value="!!selectedPathObj.locked" size="small" @click.stop @update:value="(v: boolean) => { pushHistory(); selectedPathObj!.locked = v; draw() }" />
            </div>
            <div v-if="editorMode === 'advanced' && (selectedPathObj.vehicleEnvelopes ?? []).length" class="field">
              <span class="field-label">{{ t('editor.vehicleEnvelope') }}</span>
              <div v-for="(env, i) in selectedPathObj.vehicleEnvelopes ?? []" :key="env.envelopeKey ?? env.key" class="row-card">
                <Hexagon :size="14" :stroke-width="1.75" class="muted" />
                <span class="grow mono">{{ env.envelopeKey ?? env.key }}</span>
                <small class="muted">{{ t('editor.vertexCount', { n: env.vertices.length }) }}</small>
                <button class="ghost icon-btn" :aria-label="t('editor.deleteEnvelope')" @click="deleteEnvelope(selectedPathObj.name, i)"><X :size="14" :stroke-width="1.75" /></button>
              </div>
            </div>
            <div class="obj-actions">
              <button class="danger" @click="deleteSelectedPath"><Trash2 :size="15" :stroke-width="1.75" />{{ t(pathPair ? 'editor.deleteDirection' : 'editor.deletePath') }}<kbd>Del</kbd></button>
            </div>
          </template>

          <template v-else-if="selectedLocObj">
            <div class="obj-head">
              <span class="obj-icon" :style="{ background: locKindColor(selectedLocObj.typeName), color: '#fff' }"><MapPin :size="18" :stroke-width="1.75" /></span>
              <div class="obj-title">
                <input v-model="selectedLocObj.name" class="title-input" :aria-label="t('editor.locationName')" @focus="pushHistory()" @input="selectedLoc = selectedLocObj!.name; draw()" />
                <span class="obj-kind">{{ locKindLabel(selectedLocObj.typeName) }}</span>
              </div>
            </div>
            <div class="field">
              <span class="field-label">{{ t('editor.locTypes') }}</span>
              <NSelect
                :value="selectedLocObj.typeName"
                :options="(model.locationTypes ?? []).map((lt) => ({ label: lt.name, value: lt.name, ops: joinLabels((lt.allowedOperations ?? []).filter((o) => o !== 'NOP').map(operationLabel)) }))"
                :render-label="(o: SelectOption) => h('div', { class: 'opt2' }, [h('span', String(o.label)), h('small', String(o.ops || t('editor.arriveOnly')))])"
                @update:value="(v: string) => { pushHistory(); selectedLocObj!.typeName = v; draw() }"
              />
            </div>
            <div v-if="editorMode === 'advanced'" class="field">
              <span class="field-label">{{ t('editor.layer') }}</span>
              <NSelect
                :value="layerOf(selectedLocObj)"
                :options="layerOptions()"
                size="small"
                @update:value="(v: number) => setObjectLayer(selectedLocObj!, v)"
              />
            </div>
            <div class="field">
              <span class="field-label">{{ t('editor.stopPoint') }} <small>{{ t('editor.stopPointHint') }}</small></span>
              <div v-if="!(selectedLocObj.links ?? []).length" class="callout warn compact">
                <span>{{ t('editor.noStopPoint') }}</span>
                <button class="small" @click="linkNearestPoint">{{ t('editor.linkNearest') }}</button>
              </div>
              <div v-for="l in selectedLocObj.links ?? []" :key="l.pointName" class="row-card">
                <CircleDot :size="14" :stroke-width="1.75" class="muted" />
                <button class="link-name mono grow" @click="selectPointByName(l.pointName)">{{ l.pointName }}</button>
                <button class="ghost icon-btn" :aria-label="t('editor.unlink')" @click="removeLink(l.pointName)"><X :size="14" :stroke-width="1.75" /></button>
              </div>
              <NSelect v-model:value="linkPick" :options="pointsForLink" filterable clearable :placeholder="t('editor.addStopPoint')" size="small" @update:value="addLinkFromPick" />
            </div>
            <div class="field">
              <span class="field-label">{{ t('editor.displayPosition') }} <small>m</small></span>
              <div class="xy">
                <label><i>X</i><input v-memo="[selectedLocObj.position, selectedLocObj.position.x]" :value="mm(selectedLocObj.position.x)" type="number" step="0.1" @change="setMm(selectedLocObj.position, 'x', $event)" /></label>
                <label><i>Y</i><input v-memo="[selectedLocObj.position, selectedLocObj.position.y]" :value="mm(selectedLocObj.position.y)" type="number" step="0.1" @change="setMm(selectedLocObj.position, 'y', $event)" /></label>
              </div>
            </div>
            <div class="obj-actions">
              <button class="danger" @click="deleteLocation"><Trash2 :size="15" :stroke-width="1.75" />{{ t('editor.deleteLocation') }}<kbd>Del</kbd></button>
            </div>
          </template>

          <template v-else>
            <div class="overview">
              <div class="ov-cell"><span class="ov-num">{{ model.points.length }}</span><span class="ov-label">{{ t('editor.points') }}</span></div>
              <div class="ov-cell"><span class="ov-num">{{ model.paths.length }}</span><span class="ov-label">{{ t('editor.paths') }}</span></div>
              <div class="ov-cell"><span class="ov-num">{{ model.locations.length }}</span><span class="ov-label">{{ t('editor.locations') }}</span></div>
            </div>
            <div class="empty-sel">
              <MousePointerClick :size="20" :stroke-width="1.5" />
              <p>{{ t('editor.emptySelection') }}</p>
            </div>
            <div class="quick">
              <div class="quick-title">{{ t('editor.quickActions') }}</div>
              <button class="quick-row" @click="setTool('add')"><CirclePlus :size="16" :stroke-width="1.75" />{{ t('editor.quickAddPoint') }}<kbd>P</kbd></button>
              <button class="quick-row" @click="setTool('link')"><Spline :size="16" :stroke-width="1.75" />{{ t('editor.quickLink') }}<kbd>L</kbd></button>
              <button class="quick-row" @click="setTool('addloc')"><PackagePlus :size="16" :stroke-width="1.75" />{{ t('editor.quickAddLoc') }}<kbd>K</kbd></button>
              <button v-if="editorMode === 'advanced'" class="quick-row" @click="sideTab = 'map'">
                <Layers :size="16" :stroke-width="1.75" />{{ t('editor.quickMap') }}
              </button>
            </div>
            <div class="keys">
              <div><kbd>{{ t('editor.keySpace') }}</kbd> + {{ t('editor.dragToPan') }}</div>
              <div><kbd>{{ t('editor.keyWheel') }}</kbd> {{ t('editor.zoomTo') }}</div>
              <div><kbd>Shift</kbd> + {{ t('editor.multiSelectHint') }}</div>
              <div><kbd>⌘S</kbd> {{ t('editor.saveNow') }}</div>
            </div>
          </template>
        </div>

        <div v-else-if="sideTab === 'map'" class="pane">
          <section class="group">
            <div class="group-head"><span>{{ t('editor.locTypes') }}</span><span class="count">{{ (model.locationTypes ?? []).length }}</span></div>
            <div v-for="tp in model.locationTypes ?? []" :key="tp.name" class="row-card">
              <span class="type-dot" :style="{ background: locKindColor(tp.name) }" />
              <span class="grow">{{ tp.name }}</span>
              <small class="muted">{{ joinLabels((tp.allowedOperations ?? []).filter((o) => o !== 'NOP').map(operationLabel)) || t('editor.arriveOnly') }}</small>
              <button class="ghost icon-btn" :aria-label="t('editor.deleteType')" @click="deleteLocationType(tp.name)"><X :size="14" :stroke-width="1.75" /></button>
            </div>
            <div class="add-row">
              <input v-model="newLocTypeName" :placeholder="t('editor.newTypeName')" />
              <input v-model="newLocTypeOps" :placeholder="t('editor.operationsHint')" class="ops-input" />
              <button :disabled="!newLocTypeName" @click="addLocationType">{{ t('editor.add') }}</button>
            </div>
          </section>

          <section v-if="editorMode === 'advanced'" class="group">
            <div class="group-head"><span>{{ t('editor.block') }}</span><span class="count">{{ (model.blocks ?? []).length }}</span></div>
            <p class="hint">{{ t('editor.blockHint') }}</p>
            <div class="add-row">
              <NSelect v-model:value="blockType" :options="[{ label: t('editor.blockSingle'), value: 'SINGLE_VEHICLE_ONLY' }, { label: t('editor.blockSameDir'), value: 'SAME_DIRECTION_ONLY' }]" size="small" />
              <button class="primary" :disabled="!blockSel.size" @click="createBlock">{{ blockSel.size ? t('editor.createBlockCount', { n: blockSel.size }) : t('editor.createBlock') }}</button>
            </div>
            <div v-for="b in model.blocks ?? []" :key="b.name" class="row-card">
              <span class="type-dot" :style="{ background: b.layout?.color ?? '#7c5cd6' }" />
              <span class="grow">{{ b.name }}</span>
              <small class="muted">{{ t('editor.pathCount', { n: b.memberNames.length }) }}</small>
              <button class="ghost icon-btn" :aria-label="t('editor.deleteBlock')" @click="deleteBlock(b.name)"><X :size="14" :stroke-width="1.75" /></button>
            </div>
          </section>

          <section v-if="editorMode === 'advanced'" class="group">
            <div class="group-head"><span>{{ t('editor.layers') }}</span><span class="count">{{ layers.length }}</span></div>
            <div v-for="l in layers" :key="l.id" class="layer-item" :class="{ cur: currentLayer === l.id }">
              <button class="layer-name" @click="currentLayer = l.id; draw()">
                {{ layerLabel(l) }}<small v-if="currentLayer === l.id">{{ t('editor.newObjectsHere') }}</small>
                <small class="layer-count">{{ t('editor.objectCount', { n: layerObjectCount(l.id) }) }}</small>
              </button>
              <button class="ghost icon-btn" :aria-label="l.visible ? t('editor.hideLayer') : t('editor.showLayer')" @click="toggleLayerVisible(l)">
                <Eye v-if="l.visible" :size="15" :stroke-width="1.75" /><EyeOff v-else :size="15" :stroke-width="1.75" />
              </button>
              <button class="ghost icon-btn" :aria-label="l.locked ? t('editor.unlockLayer') : t('editor.lockLayer')" @click="toggleLayerLocked(l)">
                <Lock v-if="l.locked" :size="15" :stroke-width="1.75" /><LockOpen v-else :size="15" :stroke-width="1.75" />
              </button>
              <button v-if="l.id !== 0" class="ghost icon-btn" :aria-label="t('editor.deleteEmptyLayer')" @click="deleteLayer(l)">
                <Trash2 :size="14" :stroke-width="1.75" />
              </button>
            </div>
            <button class="ghost add-btn" @click="addLayer"><Plus :size="15" :stroke-width="1.75" />{{ t('editor.addLayer') }}</button>
          </section>


          <section v-if="editorMode === 'advanced'" class="group">
            <div class="group-head">
              <span>{{ t('editor.basemap') }}</span>
              <span v-if="basemap" class="tag" :class="basemap.cal ? 'ok' : 'warn'">{{ basemap.cal ? t('editor.calibrated') : t('editor.notCalibrated') }}</span>
            </div>
            <template v-if="!basemap">
              <p class="hint">{{ t('editor.basemapHint') }}</p>
              <button class="upload" :disabled="basemapUploading" @click="basemapFile?.click()">
                <ImageUp :size="16" :stroke-width="1.75" />{{ basemapUploading ? t('editor.uploading') : t('editor.uploadBasemap') }}
              </button>
            </template>
            <template v-else>
              <div class="field">
                <span class="field-label">{{ t('editor.opacity') }}</span>
                <NSlider v-model:value="basemap.opacity" :min="0" :max="1" :step="0.05" :tooltip="false" @update:value="draw" />
              </div>
              <div v-if="!basemap.cal" class="field">
                <span class="field-label">{{ t('editor.scaleOffset') }}</span>
                <div class="xy three">
                  <label><i>×</i><NInputNumber v-model:value="basemap.scale" :step="0.1" size="small" :show-button="false" @update:value="draw" /></label>
                  <label><i>X</i><NInputNumber v-model:value="basemap.offsetX" size="small" :show-button="false" @update:value="draw" /></label>
                  <label><i>Y</i><NInputNumber v-model:value="basemap.offsetY" size="small" :show-button="false" @update:value="draw" /></label>
                </div>
              </div>
              <p class="hint">{{ t('editor.basemapFitHint') }}</p>
              <div class="btn-row">
                <button v-if="!calibrating && !basemap.cal" @click="fitBasemap">{{ t('editor.fitToMap') }}</button>
                <button v-if="!calibrating" @click="startCalibrate"><Crosshair :size="15" :stroke-width="1.75" />{{ basemap.cal ? t('editor.recalibrate') : t('editor.twoPointCalibration') }}</button>
                <button v-else @click="cancelCalibrate">{{ t('editor.cancelCalibration') }}</button>
                <button v-if="basemap.cal" class="ghost" @click="basemap.cal = null; draw()">{{ t('editor.clearCalibration') }}</button>
                <button v-if="!calibrating" class="ghost" :disabled="basemapUploading" @click="basemapFile?.click()">{{ t('editor.replaceBasemap') }}</button>
                <button class="ghost danger-text" @click="clearBasemap">{{ t('editor.removeBasemap') }}</button>
              </div>
            </template>
            <input ref="basemapFile" type="file" accept="image/*" hidden @change="loadBasemap" />
          </section>

          <p v-if="editorMode === 'simple'" class="hint more">{{ t('editor.simpleMore') }}</p>
        </div>

        <div v-else class="pane">
          <section class="group">
            <div class="group-head">
              <span>{{ t('editor.needsAttention') }}</span>
              <span v-if="report?.issues.length" class="issue-counts" role="status">
                <span v-if="report.errors" class="errors">{{ t('editor.issueErrors', { n: report.errors }) }}</span>
                <span v-if="report.warnings">{{ t('editor.issueWarnings', { n: report.warnings }) }}</span>
              </span>
            </div>
            <div v-if="checkFailure" class="callout warn">{{ t('editor.checkFailed', { err: checkFailure }) }}</div>
            <div v-else-if="!report" class="hint">{{ t('editor.checking') }}</div>
            <div v-else-if="!report.issues.length" class="all-good">
              <CircleCheck :size="18" :stroke-width="1.75" />{{ t('editor.structureOk') }}
            </div>
            <MapIssueList
              v-else
              v-model:expanded="expandedCategory"
              :issues="report.issues"
              :format="issueText"
              :can-locate="(issue) => !!issueTarget(issue)"
              @locate="locateIssue"
            />
            <button class="ghost add-btn" :disabled="busy || !mapId" @click="showCheck('check')"><ScanSearch :size="15" :stroke-width="1.75" />{{ t('editor.runPrecheck') }}</button>
          </section>
          <section class="group">
            <div class="group-head"><span>{{ t('editor.versions') }}</span><span class="count">{{ versions.length }}</span></div>
            <div v-if="!versions.length" class="hint">{{ t('editor.versionsEmpty') }}</div>
            <div v-for="v in versions" :key="v.id" class="version-row">
              <span class="ver">rev {{ v.revision }}</span>
              <span v-if="v.active" class="tag ok">{{ t('editor.currentSite') }}</span>
              <span class="muted" :title="fullTime(v.created_at)">{{ shortTime(v.created_at) }}</span>
              <span class="grow" />
              <button v-if="!v.active" class="ghost version-action" :disabled="busy" @click="republishVersion(v)">
                <Undo2 :size="13" :stroke-width="1.75" />{{ t('editor.republish') }}
              </button>
            </div>
            <button class="ghost add-btn" :disabled="busy || !mapId" @click="submitVersion"><GitCommitHorizontal :size="15" :stroke-width="1.75" />{{ t('editor.versionOnly') }}</button>
          </section>
        </div>
      </aside>
    </main>
  </div>
</template>

<style scoped>
.readonly-banner {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 16px;
  border-bottom: 1px solid var(--warn);
  background: var(--warn-soft);
  color: var(--warn);
  font-size: 12.5px;
}
.readonly-banner button {
  margin-left: auto;
}

.editor {
  display: flex;
  flex-direction: column;
  height: 100%;
}
.top {
  flex-wrap: wrap;
  gap: 10px;
}
.spacer {
  flex: 1;
}
.map-context {
  max-width: 280px;
  gap: 8px;
  padding: 0 10px;
  background: var(--panel-2);
  border-color: var(--border);
  box-shadow: none;
}
.map-context svg {
  color: var(--muted);
  flex: none;
}
.map-context-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-weight: 600;
}
.map-context-rev {
  flex: none;
  font-family: var(--font-mono);
  font-size: 11.5px;
  font-weight: 400;
  color: var(--muted);
}
.save-state {
  display: inline-flex;
  align-items: center;
  gap: 7px;
  font-size: 12.5px;
  color: var(--muted);
  white-space: nowrap;
}
.save-state.warn {
  color: var(--warn);
}
.save-state.err {
  color: var(--err);
  font-weight: 500;
}
.link-btn {
  height: auto;
  padding: 0;
  border: none;
  background: none;
  box-shadow: none;
  color: var(--accent-ink);
  font-size: 12.5px;
  text-decoration: underline;
  text-underline-offset: 2px;
}
.link-btn:hover:not(:disabled) {
  background: none;
  color: var(--accent-ink);
}
kbd {
  display: inline-grid;
  place-items: center;
  min-width: 20px;
  height: 18px;
  padding: 0 5px;
  margin-left: 6px;
  border-radius: 4px;
  border: 1px solid var(--border-strong);
  border-bottom-width: 2px;
  background: var(--panel);
  color: var(--text-2);
  font-family: var(--font-sans);
  font-size: 11px;
  font-weight: 500;
  line-height: 1;
}
.small {
  height: 26px;
  padding: 0 10px;
  font-size: 12.5px;
}

/* ---- 画布 ---- */
.body {
  flex: 1;
  display: flex;
  min-height: 0;
}
.stage {
  container-type: inline-size;
  position: relative;
  flex: 1;
  min-width: 0;
  display: flex;
}
.canvas {
  flex: 1;
  min-width: 0;
  cursor: default;
}
.canvas.tool-link,
.canvas.tool-add,
.canvas.tool-addloc,
.canvas.tool-envelope {
  cursor: crosshair;
}
.canvas.pan {
  cursor: grab;
}
.tool-rail {
  position: absolute;
  left: 16px;
  top: 16px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  padding: 4px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow);
}
.rail-btn {
  width: 36px;
  height: 36px;
  padding: 0;
  border: none;
  border-radius: 8px;
  background: transparent;
  box-shadow: none;
  color: var(--text-2);
}
.rail-btn:hover:not(:disabled) {
  background: var(--panel-2);
  color: var(--text);
}
.rail-btn.active,
.rail-btn.active:hover:not(:disabled) {
  background: var(--accent);
  color: #ffffff;
}
.rail-sep {
  height: 1px;
  margin: 3px 6px;
  background: var(--border);
}
.tip {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  max-width: 220px;
}
.tip kbd {
  background: rgba(255, 255, 255, 0.14);
  border-color: rgba(255, 255, 255, 0.24);
  color: #fff;
}
.tip-sub {
  width: 100%;
  margin-top: 2px;
  font-size: 12px;
  opacity: 0.75;
}
.hint-bar {
  position: absolute;
  top: 16px;
  left: 50%;
  transform: translateX(-50%);
  display: flex;
  align-items: center;
  gap: 10px;
  max-width: calc(100% - 160px);
  height: 40px;
  padding: 0 6px 0 16px;
  background: #151a21;
  color: #fff;
  border-radius: 12px;
  box-shadow: var(--shadow-float);
  font-size: 13px;
  white-space: nowrap;
}
.hint-bar:has(.link-mode) {
  width: max-content;
  padding-left: 5px;
}
.link-mode {
  flex: none;
  background: rgba(255, 255, 255, 0.12);
}
.link-mode button {
  gap: 5px;
  padding: 0 9px;
}
.link-mode button:not(.active) {
  color: rgba(255, 255, 255, 0.85);
}
.link-mode button:not(.active):hover {
  color: white;
  background: rgba(255, 255, 255, 0.08);
}
@container (max-width: 540px) {
  .hint-bar:has(.link-mode) {
    gap: 6px;
    max-width: calc(100% - 140px);
  }
  .link-mode button {
    padding: 0 7px;
  }
  .hint-bar:has(.link-mode) kbd {
    display: none;
  }
}
@container (max-width: 445px) {
  .link-mode svg {
    display: none;
  }
}
@container (max-width: 395px) {
  .hint-bar:has(.link-mode) {
    max-width: calc(100% - 88px);
    left: calc(50% + 26px);
  }
  .hint-bar:has(.link-mode) > span {
    display: none;
  }
}
.hint-bar > span {
  overflow: hidden;
  text-overflow: ellipsis;
}
.hint-bar:not(:has(button)) {
  padding-right: 16px;
}
.hint-bar button.ghost {
  color: rgba(255, 255, 255, 0.85);
}
.hint-bar button.ghost:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.1);
  color: #fff;
}
.hint-bar kbd {
  background: transparent;
  border-color: rgba(255, 255, 255, 0.3);
  color: rgba(255, 255, 255, 0.85);
}
.hint-bar button.danger {
  background: transparent;
  color: #ff8c87;
  border-color: rgba(255, 140, 135, 0.45);
}

.map-ctrl {
  position: absolute;
  right: 16px;
  bottom: 16px;
  display: flex;
  align-items: center;
  gap: 8px;
}
.ctrl-group {
  display: flex;
  align-items: center;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 10px;
  box-shadow: var(--shadow);
}
.ctrl-group .ctrl-btn {
  border: none;
  box-shadow: none;
  background: transparent;
}
.ctrl-btn {
  width: 32px;
  height: 32px;
  padding: 0;
  border-radius: 10px;
  border-color: var(--border);
  box-shadow: var(--shadow);
  color: var(--text-2);
}
.zoom-num {
  min-width: 40px;
  text-align: center;
  font-family: var(--font-mono);
  font-size: 11.5px;
  color: var(--muted);
}
.layer-panel {
  width: 220px;
  padding: 12px;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 12px;
  box-shadow: var(--shadow-float);
}
.layer-title {
  margin: 0 0 6px;
  font-size: 12px;
  color: var(--muted);
}
.layer-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  height: 32px;
  font-size: 13px;
  cursor: pointer;
}

.empty-editor {
  position: absolute;
  inset: 0;
  display: grid;
  place-items: center;
}
.empty-editor-card {
  display: flex;
  flex-direction: column;
  align-items: center;
  width: min(400px, calc(100% - 40px));
  padding: 32px;
  text-align: center;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 16px;
  box-shadow: var(--shadow-float);
}
.empty-art {
  width: 52px;
  height: 52px;
  display: grid;
  place-items: center;
  border-radius: 14px;
  background: var(--accent-soft);
  color: var(--accent);
  margin-bottom: 16px;
}
.empty-editor-card h3 {
  margin: 0 0 6px;
  font-size: 17px;
}
.empty-editor-card p {
  margin: 0 0 20px;
  color: var(--muted);
  font-size: 13px;
}
.empty-actions {
  display: flex;
  gap: 8px;
}
.empty-actions button {
  height: 36px;
}

/* ---- 右栏 ---- */
.side {
  width: 340px;
  flex: none;
  display: flex;
  flex-direction: column;
  min-height: 0;
  background: var(--panel);
  border-left: 1px solid var(--border);
}
.tabs {
  display: flex;
  gap: 20px;
  padding: 0 20px;
  border-bottom: 1px solid var(--border);
}
.tabs button {
  position: relative;
  height: 44px;
  padding: 0 2px;
  border: none;
  border-radius: 0;
  background: transparent;
  box-shadow: none;
  color: var(--muted);
  font-size: 13.5px;
}
.tabs button:hover:not(:disabled) {
  background: transparent;
  color: var(--text);
}
.tabs button.active {
  color: var(--text);
  font-weight: 600;
}
.tabs button.active::after {
  content: '';
  position: absolute;
  left: 0;
  right: 0;
  bottom: -1px;
  height: 2px;
  border-radius: 1px;
  background: var(--accent);
}
.tab-alert {
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 9px;
  background: var(--warn);
  color: #fff;
  font-size: 11px;
  font-weight: 600;
  line-height: 18px;
}
.pane {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  padding: 20px;
}

.obj-head {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 20px;
}
.obj-icon {
  width: 40px;
  height: 40px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 10px;
  background: var(--panel-2);
  color: var(--text-2);
}
.obj-icon.point {
  background: var(--accent-soft);
  color: var(--accent);
}
.obj-title {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.obj-title h3 {
  margin: 0;
  font-size: 16px;
  overflow-wrap: anywhere;
}
.obj-title h3.mono {
  font-family: var(--font-mono);
  font-size: 14.5px;
}
.title-input {
  height: 30px;
  margin-left: -8px;
  padding: 0 8px;
  border-color: transparent;
  background: transparent;
  font-size: 16px;
  font-weight: 600;
}
.title-input:hover {
  border-color: var(--border-strong);
}
.obj-kind {
  font-size: 12.5px;
  color: var(--muted);
}
.field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 18px;
}
.field-label {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
}
.field-label small {
  margin-left: 4px;
  font-weight: 400;
  color: var(--muted);
}
.field > input {
  width: 100%;
}
.path-note {
  font-size: 12px;
  line-height: 1.5;
  overflow-wrap: anywhere;
}
.segmented.full {
  display: flex;
}
.segmented.full button {
  flex: 1;
}
.xy {
  display: grid;
  grid-template-columns: 1fr 1fr;
  gap: 8px;
}
.xy.three {
  grid-template-columns: repeat(3, 1fr);
}
.xy label {
  position: relative;
  display: flex;
}
.xy i {
  position: absolute;
  left: 10px;
  top: 50%;
  transform: translateY(-50%);
  font-style: normal;
  font-size: 12px;
  color: var(--muted);
  pointer-events: none;
  z-index: 1;
}
.xy input,
.xy :deep(.n-input) {
  width: 100%;
}
.xy input {
  padding-left: 26px;
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.xy :deep(.n-input__input-el) {
  padding-left: 18px;
}
.switch-field {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 0;
  border-top: 1px solid var(--border);
  cursor: pointer;
}
.switch-field + .field,
.switch-field:last-of-type {
  margin-bottom: 18px;
}
.switch-field span {
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.switch-field b {
  font-size: 13px;
  font-weight: 500;
}
.switch-field small {
  font-size: 12px;
  color: var(--muted);
}
.path-ends {
  margin-bottom: 18px;
}
.chips {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
}
.chip {
  height: 26px;
  padding: 0 9px;
  font-size: 12px;
  border-radius: var(--radius-xs);
  border-color: transparent;
  box-shadow: none;
  color: var(--accent-ink);
  background: var(--accent-soft);
}
.chip:hover:not(:disabled) {
  background: #e2eafc;
  color: var(--accent-ink);
}
.chip.mono {
  font-family: var(--font-mono);
  font-size: 11.5px;
}
.row-card {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  padding: 4px 4px 4px 10px;
  border: 1px solid var(--border);
  border-radius: 8px;
  font-size: 13px;
}
.row-card + .row-card {
  margin-top: 6px;
}
.row-card .icon-btn {
  width: 28px;
  height: 28px;
  color: var(--muted);
}
.grow {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.link-name {
  height: 28px;
  padding: 0;
  justify-content: flex-start;
  border: none;
  background: none;
  box-shadow: none;
  font-weight: 400;
}
.link-name:hover:not(:disabled) {
  background: none;
  color: var(--accent-ink);
}
.callout {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 10px 12px;
  border-radius: 10px;
  font-size: 12.5px;
  line-height: 1.55;
}
.callout.compact {
  flex-direction: row;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.callout.warn {
  background: var(--warn-soft);
  color: var(--warn);
}
.callout.err {
  background: var(--err-soft);
  color: var(--err);
}
.obj-actions {
  margin-top: 8px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
}
.obj-actions button {
  width: 100%;
  height: 36px;
}
.obj-actions kbd {
  border-color: rgba(194, 49, 47, 0.3);
  color: var(--err);
}

.overview {
  display: grid;
  grid-template-columns: repeat(3, 1fr);
  border: 1px solid var(--border);
  border-radius: 12px;
  overflow: hidden;
}
.ov-cell {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 12px 14px;
}
.ov-cell + .ov-cell {
  border-left: 1px solid var(--border);
}
.ov-num {
  font-size: 22px;
  font-weight: 600;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}
.ov-label {
  font-size: 12px;
  color: var(--muted);
}
.empty-sel {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 8px;
  padding: 28px 12px 24px;
  color: var(--muted);
  text-align: center;
}
.empty-sel p {
  margin: 0;
  font-size: 13px;
}
.quick-title,
.group-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 8px;
  font-size: 12.5px;
  font-weight: 500;
  color: var(--muted);
}
.quick-row {
  width: 100%;
  height: 38px;
  justify-content: flex-start;
  gap: 10px;
  padding: 0 10px;
  border: none;
  background: transparent;
  box-shadow: none;
  color: var(--text);
  font-weight: 400;
  font-size: 13.5px;
}
.quick-row svg {
  color: var(--muted);
}
.quick-row kbd {
  margin-left: auto;
}
.quick-row:hover:not(:disabled) {
  background: var(--panel-2);
}
.keys {
  display: grid;
  gap: 8px;
  margin-top: 20px;
  padding-top: 16px;
  border-top: 1px solid var(--border);
  font-size: 12.5px;
  color: var(--muted);
}
.keys kbd {
  margin: 0 4px 0 0;
}

.group {
  padding-bottom: 20px;
  margin-bottom: 20px;
  border-bottom: 1px solid var(--border);
}
.group:last-of-type {
  border-bottom: none;
}
.group .hint {
  margin: 0 0 10px;
}
.count {
  font-family: var(--font-mono);
  font-size: 12px;
  font-weight: 400;
}
.type-dot {
  width: 10px;
  height: 10px;
  border-radius: 50%;
  flex: none;
}
.add-row {
  display: flex;
  gap: 6px;
  margin-top: 8px;
}
.add-row input {
  flex: 1;
  min-width: 0;
}
.add-row .ops-input {
  flex: 1.2;
}
.add-row :deep(.n-select) {
  flex: 1;
}
.add-btn {
  width: 100%;
  margin-top: 8px;
  color: var(--text-2);
}
.layer-item {
  display: flex;
  align-items: center;
  gap: 2px;
  padding: 2px 2px 2px 4px;
  border-radius: 8px;
}
.layer-item.cur {
  background: var(--accent-soft);
  box-shadow: inset 3px 0 0 var(--mark);
}
.layer-name {
  flex: 1;
  height: 32px;
  justify-content: flex-start;
  gap: 8px;
  border: none;
  background: none;
  box-shadow: none;
  font-weight: 400;
}
.layer-name small {
  font-size: 11.5px;
  color: var(--accent-ink);
}
.layer-name .layer-count {
  margin-left: auto;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}
.layer-item .icon-btn {
  width: 28px;
  height: 28px;
  color: var(--muted);
}
.upload {
  width: 100%;
  height: 56px;
  border-style: dashed;
  box-shadow: none;
  color: var(--text-2);
}
.btn-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.danger-text {
  color: var(--err);
}
.more {
  text-align: center;
}
.tab-alert.err {
  background: var(--err);
}
.issue-counts {
  display: flex;
  gap: 10px;
  font-variant-numeric: tabular-nums;
  color: var(--warn);
}
.issue-counts .errors {
  color: var(--err);
}
.check-issue {
  overflow-wrap: anywhere;
}
.check-issue + .check-issue {
  margin-top: 4px;
}
.check-issue summary {
  cursor: pointer;
  font-weight: 500;
}
.all-good {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 12px;
  border-radius: 10px;
  background: var(--ok-soft);
  color: var(--ok);
  font-size: 13px;
}
.version-row {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  font-size: 12.5px;
  border-bottom: 1px solid var(--border);
}
.version-action {
  height: 27px;
  padding: 0 8px;
  font-size: 12px;
  gap: 4px;
}
.ver {
  font-weight: 600;
}
.muted {
  color: var(--muted);
}
.mono {
  font-family: var(--font-mono);
}

/* ---- 弹窗 ---- */
.modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 30;
  display: grid;
  place-items: center;
  background: rgba(15, 23, 42, 0.36);
  backdrop-filter: blur(2px);
}
.modal {
  width: min(460px, calc(100vw - 40px));
  max-height: calc(100vh - 80px);
  overflow-y: auto;
  padding: 24px;
  background: var(--panel);
  border-radius: 16px;
  box-shadow: var(--shadow-float);
}
.modal h3 {
  margin: 0 0 16px;
  font-size: 17px;
}
.modal-hint {
  margin: -8px 0 16px;
  color: var(--muted);
  font-size: 13px;
}
.modal-field {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-bottom: 16px;
}
.modal-field > span {
  font-size: 13px;
  font-weight: 500;
  color: var(--text-2);
}
.modal-field input {
  height: 38px;
  font-size: 14px;
}
.modal-error {
  margin: 0 0 8px;
  color: var(--err);
  font-size: 13px;
}
.modal-actions {
  display: flex;
  justify-content: flex-end;
  gap: 8px;
  margin-top: 20px;
}
.modal-actions button {
  height: 36px;
  padding: 0 16px;
}
.source-pick {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
}
.source-pick button {
  height: auto;
  flex-direction: column;
  align-items: flex-start;
  gap: 4px;
  padding: 14px;
  border-radius: 12px;
  box-shadow: none;
  text-align: left;
  white-space: normal;
}
.source-pick button svg {
  color: var(--muted);
  margin-bottom: 4px;
}
.source-pick button b {
  font-size: 13.5px;
  font-weight: 600;
}
.source-pick button small {
  font-size: 12px;
  font-weight: 400;
  color: var(--muted);
  line-height: 1.4;
}
.source-pick button.on {
  border-color: var(--accent);
  background: var(--accent-soft);
  box-shadow: 0 0 0 1px var(--accent);
}
.source-pick button.on svg {
  color: var(--accent);
}
.map-manager {
  width: min(520px, calc(100vw - 40px));
}
.map-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
  max-height: 420px;
  overflow-y: auto;
}
.map-row {
  height: auto;
  justify-content: flex-start;
  gap: 12px;
  padding: 10px 10px 10px 12px;
  border: 1px solid transparent;
  border-radius: 10px;
  background: transparent;
  box-shadow: none;
  text-align: left;
  font-weight: 400;
}
.map-row:hover:not(:disabled) {
  background: var(--panel-2);
}
.map-row.current {
  border-color: rgba(37, 99, 235, 0.3);
  background: var(--accent-soft);
}
.map-row-icon {
  width: 34px;
  height: 34px;
  flex: none;
  display: grid;
  place-items: center;
  border-radius: 9px;
  background: var(--panel-2);
  color: var(--muted);
}
.map-row-main {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.map-row-main b {
  font-size: 13.5px;
  font-weight: 500;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.map-row-main code {
  align-self: flex-start;
  padding: 0;
  background: none;
  border: none;
  font-size: 11.5px;
  color: var(--muted);
}
.map-row-del {
  width: 30px;
  height: 30px;
  display: grid;
  place-items: center;
  border-radius: 7px;
  color: var(--muted);
  opacity: 0;
  transition: opacity var(--dur) var(--ease);
}
.map-row:hover .map-row-del,
.map-row-del:focus-visible {
  opacity: 1;
}
.map-row-del:hover {
  background: var(--err-soft);
  color: var(--err);
}
.publish-modal {
  width: min(540px, calc(100vw - 40px));
}
.diff-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin-bottom: 12px;
}
.diff-line {
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--panel-2);
  font-family: var(--font-mono);
  font-size: 12.5px;
}
.publish-modal .callout {
  margin-bottom: 10px;
}
:deep(.opt2) {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  width: 100%;
}
:deep(.opt2 small) {
  color: var(--muted);
  font-size: 12px;
}
</style>
