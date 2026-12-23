// 车辆主状态：把内核的 state + integrationLevel 合成一个用户能看懂的状态。
// 地图、车辆列表、统计都用这一份，避免出现"空闲"同时又"未上线"的矛盾。
import type { VehicleState } from '../monitor/api'
import { useI18n } from '../i18n'

export type VehicleStatus = 'offline' | 'paused' | 'standby' | 'idle' | 'executing' | 'charging' | 'error'

export interface VehicleStatusMeta {
  /** 地图车身 / 状态点颜色 */
  color: string
  /** 标签样式：对应 style.css 的 .tag.* */
  tone: '' | 'accent' | 'ok' | 'warn' | 'err'
}

export const VEHICLE_STATUS: Record<VehicleStatus, VehicleStatusMeta> = {
  executing: { color: '#2563eb', tone: 'accent' },
  idle: { color: '#15803d', tone: 'ok' },
  charging: { color: '#c26a0a', tone: 'warn' },
  paused: { color: '#c26a0a', tone: 'warn' },
  standby: { color: '#8b94a1', tone: '' },
  error: { color: '#c2312f', tone: 'err' },
  offline: { color: '#b4bac3', tone: '' },
}

export function statusLabel(status: VehicleStatus): string {
  return useI18n().t(`vehicle.status.${status}.label`)
}
export function statusHint(status: VehicleStatus): string {
  return useI18n().t(`vehicle.status.${status}.hint`)
}

type StatusFields = Pick<VehicleState, 'state' | 'integrationLevel' | 'paused' | 'properties'>

// 重新加载模型后内核 paused 可能已复位，车端仍保持暂停。不能用车端属性替代释放挂单所需的内核暂停确认。
export function devicePaused(v: Pick<VehicleState, 'properties'>): boolean {
  const props = v.properties
  const paused = Array.isArray(props)
    ? props.find((entry) => (entry?.name ?? entry?.key) === 'vda5050:paused')?.value
    : props?.['vda5050:paused']
  return paused === true || (typeof paused === 'string' && paused.trim().toLowerCase() === 'true')
}

export function vehicleStatus(v: StatusFields): VehicleStatus {
  if (v.state === 'UNKNOWN') return 'offline'
  if (v.state === 'ERROR' || v.state === 'UNAVAILABLE') return 'error'
  if (v.paused || devicePaused(v)) return 'paused'
  if (v.integrationLevel !== 'TO_BE_UTILIZED') return 'standby'
  if (v.state === 'EXECUTING') return 'executing'
  if (v.state === 'CHARGING') return 'charging'
  return 'idle'
}

export function canDispatch(v: StatusFields): boolean {
  const s = vehicleStatus(v)
  return s === 'idle' || s === 'executing' || s === 'charging'
}

export function procLabel(s: string): string {
  const key = `vehicle.proc.${s}`
  const { t } = useI18n()
  return t(key) !== key ? t(key) : s
}

export function integrationLabel(s: string): string {
  const key = `vehicle.integration.${s}`
  const { t } = useI18n()
  return t(key) !== key ? t(key) : s
}

/** 库位类型 → 地图符号与中文名 */
export type LocationKind = 'transfer' | 'charge' | 'work' | 'door' | 'other'
export function locationKind(typeName: string): LocationKind {
  const n = typeName.toLowerCase()
  if (n.includes('recharge') || n.includes('charg') || n.includes('充电')) return 'charge'
  if (n.includes('transfer') || n.includes('storage') || n.includes('中转') || n.includes('货')) return 'transfer'
  if (n.includes('work') || n.includes('工位')) return 'work'
  if (n.includes('door') || n.includes('门')) return 'door'
  return 'other'
}
/** 库位类型颜色：地图标记与图例共用。充电与"充电中"车辆同为琥珀色 */
export const LOCATION_KIND_COLOR: Record<LocationKind, string> = {
  transfer: '#7266e6',
  charge: '#cf7f0a',
  work: '#0e9488',
  door: '#64748b',
  other: '#8b94a1',
}
export function locationKindLabel(kind: LocationKind): string {
  return useI18n().t(`vehicle.location.${kind}`)
}

const OPERATION_KEYS: Record<string, string> = {
  NOP: 'NOP',
  MOVE: 'MOVE',
  PARK: 'PARK',
  CHARGE: 'CHARGE',
  'Load cargo': 'LOAD_CARGO',
  'Unload cargo': 'UNLOAD_CARGO',
  Cut: 'CUT',
  Drill: 'DRILL',
}
export function operationLabel(s: string): string {
  const key = OPERATION_KEYS[s]
  if (!key) return s
  return useI18n().t(`vehicle.operation.${key}`)
}
