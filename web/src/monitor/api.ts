// M0/M1：kernel 只读访问（经 BFF 代理，浏览器不直连 kernel）
import type { KernelPath } from '../shared/pathDirections'
import { openEventSource, request } from '../shared/http'

export interface Triple {
  x: number
  y: number
  z?: number
}

export interface PlantModelPoint {
  name: string
  position: Triple
  type: string
  vehicleOrientationAngle?: number | string
}

export interface PlantModelPath extends KernelPath {
  vehicleEnvelopes?: { key?: string; vertices: { x: number; y: number }[] }[]
  maxVelocity: number
  maxReverseVelocity: number
}

export interface PlantModelLocation {
  name: string
  typeName: string
  position: Triple
  links: { pointName: string }[]
  locked?: boolean
}

export interface PlantModelVehicle {
  name: string
  envelopeKey?: string
  layout?: { routeColor?: string }
}

export interface PlantModelBlock {
  name: string
  type: string
  memberNames: string[]
  layout?: { color?: string }
}

export interface PlantModelLocationType {
  name: string
  allowedOperations?: string[]
}

export interface PlantModel {
  name: string
  points: PlantModelPoint[]
  paths: PlantModelPath[]
  locations: PlantModelLocation[]
  locationTypes?: PlantModelLocationType[]
  vehicles: PlantModelVehicle[]
  blocks: PlantModelBlock[]
}

export interface VehicleState {
  name: string
  state: string
  paused?: boolean
  properties?: Record<string, unknown> | { name?: string; key?: string; value?: unknown }[]
  procState: string
  currentPosition: string | null
  precisePosition: Triple | null
  orientationAngle: number | string
  integrationLevel: string
  energyLevel: number
  transportOrder: string | null
}

export interface OrderState {
  name: string
  state: string
  intendedVehicle?: string | null
  creationTime?: string
  history?: { entries?: { timestamp: string; eventCode: string }[] }
  /** 当前页面观察到的最近一次派车或换站时间，单位为毫秒。 */
  lastProgressAt?: number
  /** 内核自动生成的订单：Park（自动停车）/ Charge（自动充电）；人派的单为 '-' */
  type?: string
  /** 当前正在执行第几段（多站任务每站一段）；未开始时为 -1 */
  currentDriveOrderIndex?: number
  /** 当前段内走到第几步 */
  currentRouteStepIndex?: number
  processingVehicle: string | null
  driveOrders?: {
    state?: string
    destination?: { destination?: string; operation?: string }
    route?: { steps?: { sourcePoint?: string; destinationPoint?: string }[] }
  }[]
}

const K = '/kernel/v1'

export const api = {
  version: (signal?: AbortSignal) => request<{ baselineVersion: string }>(`${K}/kernel/version`, { signal }),
  plantModel: (signal?: AbortSignal) => request<PlantModel>(`${K}/plantModel`, { signal }),
  vehicles: (signal?: AbortSignal) => request<VehicleState[]>(`${K}/vehicles`, { signal }),
  orders: (signal?: AbortSignal) => request<OrderState[]>(`${K}/transportOrders`, { signal }),
  order: (name: string) => request<OrderState>(`${K}/transportOrders/${encodeURIComponent(name)}`),

  // 写操作统一走 BFF 领域接口（RBAC + 审计）；不要再直连内核
  setIntegrationLevel: (name: string, level: string) =>
    request<undefined>(`/vehicles/${encodeURIComponent(name)}/integrationLevel`, {
      method: 'POST',
      body: JSON.stringify({ level }),
    }),

  sse: openEventSource,
}
