// 共享 BFF 客户端（订单/审批/中心/审计等业务 API，统一走 shared/http）
import { request } from './http'
import { submitOrder } from './orderSubmission'
import type { OrderState } from '../monitor/api'

export interface WithdrawalResult {
  ok: boolean
  state?: string
  pending?: boolean
  released?: string
}

export interface LedgerRow {
  id: string
  name: string
  state: string
}

export interface VdaVehicleInfo {
  name: string
  manufacturer: string
  serial_number: string
  version: string
  interface_name: string
  map_id: string
  topic_prefix: string
  state: string
  proc_state: string
  integration_level: string
  current_position: string | null
  precise_position: { x: number; y: number; z?: number } | null
  orientation_angle: number | string | null
  energy_level: number | null
  transport_order: string | null
  paused: boolean
  device_paused: boolean | null
  errors: Record<string, string>
}

export interface VdaAlignment {
  vehicle: string
  manufacturer: string
  serial_number: string
  version: string
  map_id: string
  topic_prefix: string
  point_count: number
  current_position: string | null
  current_point_position: { x: number; y: number; z?: number } | null
  precise_position: { x: number; y: number; z?: number } | null
  delta_mm: number | null
  nearest_point: string | null
  nearest_distance_mm: number | null
  tolerance_mm: number
  aligned: boolean
  moving: boolean
  note: string
}

export interface VdaPointCheck {
  total: number
  existing: string[]
  missing: string[]
  note: string
}

export interface VdaDiagnostics {
  broker: { host: string; port: number; secure?: boolean; reachable: boolean }
  vehicles: VdaVehicleInfo[]
  checked_at: string
}

/** 在 Broker 上听到的车 */
export interface DiscoveredVehicle {
  key: string
  topic_prefix?: string
  interface_name: string
  manufacturer: string
  serial_number: string
  version: string
  connection_state: string
  last_node_id: string | null
  map_id: string | null
  /** 车辆上报：米、弧度 */
  position: { x: number; y: number; theta?: number } | null
  battery: number | null
  driving: boolean | null
  paused?: boolean | null
  errors: { errorType?: string; errorDescription?: string }[]
  registered_as: string | null
  node_known: boolean
  silent_s: number
}

export interface Discovery {
  listening: boolean
  error: string | null
  vehicles: DiscoveredVehicle[]
}

export interface OnboardBody {
  name: string
  manufacturer: string
  serial_number: string
  version: string
  interface_name: string
  map_id?: string | null
  utilize: boolean
}

export interface ApprovalRow {
  id: string
  action: string
  action_label: string
  target_type: string
  target_id: string
  target_label: string
  target_name: string
  target_revision: number | null
  status: string
  requested_by: string
  requested_by_name: string
  can_decide: boolean
  expired: boolean
  reason: string
  created_at: string
  expires_at: string
}


export interface OrderStop {
  location: string | null
  operation: string
}
export interface OrderRow {
  id: string | null
  name: string
  /** 账本状态：CREATED | DISPATCHABLE | DISPATCHED | FINISHED | WITHDRAWN | FAILED | WITHDRAWING | RECONCILING；LOST = 账本开着但内核里没有（原因待核实） */
  state: string
  kernel_state: string | null
  vehicle: string | null
  intended_vehicle: string | null
  /** 订单在内核中缺失，但已有执行记录，需核实现场后人工确认。 */
  execution_unconfirmed?: boolean
  vehicle_conflict?: boolean
  conflicting_vehicles?: string[]
  destinations: OrderStop[]
  kind: 'manual' | 'auto'
  /** 内核自动停车/充电单被新任务抢占后置为已撤销 */
  auto_cancelled?: boolean
  created_by: string | null
  created_at: string | null
  finished_at: string | null
}
export interface OrderDetail extends OrderRow {
  in_kernel: boolean
  can_recover?: boolean
  recovery_token?: string
  replay_allowed?: boolean
  events: { type: string; at: string; state?: string | null; kernel_state: string | null }[]
}
export interface ReconcileDiff {
  order: string
  issue: string
  action: string
  replay_allowed?: boolean
  recovery_token?: string
}

export const bff = {
  orders: (signal?: AbortSignal) =>
    request<{
      kernel_orders: Record<string, string>
      ledger_states?: Record<string, string>
      ledger_open: LedgerRow[]
    }>('/orders', { signal }),

  createOrder: (dest: string, intendedVehicle?: string, operation = 'NOP') =>
    submitOrder([{ locationName: dest, operation }], intendedVehicle),

  /** 调度内核算出的路线（和真正派单同一个路由器），只算不派 */
  routes: (vehicle: string, destinations: string[], source?: string, signal?: AbortSignal) =>
    request<{ routes: { destination: string; point: string; points: string[]; costs: number; length_mm?: number }[] }>(
      `/vehicles/${encodeURIComponent(vehicle)}/routes`,
      { method: 'POST', signal, timeoutMs: 15000, body: JSON.stringify({ destinations, ...(source ? { source } : {}) }) },
    ),

  /** 开到一个点（让行等场景），不经过库位 */
  createPointOrder: (point: string, intendedVehicle: string) =>
    submitOrder([{ locationName: point, operation: 'MOVE' }], intendedVehicle, true),

  reconcile: (signal?: AbortSignal) =>
    request<{ diffs: ReconcileDiff[] }>(
      '/orders/reconcile',
      { method: 'POST', signal, timeoutMs: 15000 },
    ),

  replayOrder: (name: string, reason: string, token: string) =>
    request<{
      replayed_count: number
      failed_count: number
      dispatch_pending: boolean
      applied?: { order: string; result: string }[]
    }>(
      '/orders/reconcile/apply',
      { method: 'POST', body: JSON.stringify({ orders: [name], action: 'replay', reason, recovery_tokens: { [name]: token } }) },
    ),

  approvals: (status = 'pending', signal?: AbortSignal) => request<ApprovalRow[]>(`/approvals?status=${status}`, { signal }),

  approve: (id: string, reason = '') =>
    request<{ job_id?: string; state: string }>(`/approvals/${id}/approve`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),

  reject: (id: string, reason = '') =>
    request<{ job_id?: string; state: string }>(`/approvals/${id}/reject`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    }),

  kernelModel: () =>
    request<{
      locations: { name: string; typeName: string }[]
      locationTypes?: { name: string; allowedOperations?: string[] }[]
      vehicles: { name: string }[]
    }>('/kernel/v1/plantModel'),

  centerOverview: (signal?: AbortSignal) =>
    request<{
      sites: {
        id: string
        code: string
        name: string
        status: string
        online: boolean
        last_seen_at: string | null
      }[]
      online: number
      total: number
    }>('/center/overview', { signal }),

  centerAlarms: (status?: string, signal?: AbortSignal) =>
    request<
      {
        id: string
        site_code: string
        severity: string
        code: string
        title: string
        status: string
        created_at: string
      }[]
    >(`/center/alarms${status ? `?status=${status}` : ''}`, { signal }),

  audit: (limit = 100, signal?: AbortSignal) =>
    request<
      {
        id: number
        action: string
        target_type: string
        target_id: string
        actor: string | null
        actor_name: string | null
        reason: string
        ok: boolean
        created_at: string
      }[]
    >(`/audit?limit=${limit}`, { signal }),

  users: (signal?: AbortSignal) =>
    request<
      {
        id: string
        username: string
        display_name: string
        status: string
        roles: string[]
        last_login_at: string | null
      }[]
    >('/users', { signal }),

  roles: (signal?: AbortSignal) => request<{ id: string; code: string; name: string; description: string }[]>('/roles', { signal }),

  createUser: (body: {
    username: string
    password: string
    display_name?: string
    roles: string[]
  }) =>
    request<{ id: string; username: string; roles: string[] }>('/users', {
      method: 'POST',
      body: JSON.stringify(body),
    }),

  setUserRoles: (userId: string, roles: string[]) =>
    request<{ id: string; roles: string[] }>(`/users/${userId}/roles`, {
      method: 'PUT',
      body: JSON.stringify({ roles }),
    }),

  resetUserPassword: (userId: string, newPassword: string) =>
    request<{ ok: boolean }>(`/users/${userId}/password`, {
      method: 'PUT',
      body: JSON.stringify({ new_password: newPassword }),
    }),

  setUserStatus: (userId: string, status: 'active' | 'disabled') =>
    request<{ id: string; status: string }>(`/users/${userId}/status`, {
      method: 'PUT',
      body: JSON.stringify({ status }),
    }),
  vdaVehicles: (signal?: AbortSignal) => request<VdaDiagnostics>('/integration/vda5050/vehicles', { signal }),
  vdaDiscovered: (signal?: AbortSignal) => request<Discovery>('/integration/vda5050/discovered', { signal }),
  vdaOnboard: (body: OnboardBody) =>
    request<{
      ok: boolean
      vehicle: Record<string, unknown>
      position_adopted: boolean
      utilized: boolean
      warning: string | null
    }>('/integration/vda5050/onboard', { method: 'POST', body: JSON.stringify(body) }),
  vdaRemove: (name: string) =>
    request<{ ok: boolean }>(`/integration/vda5050/vehicles/${encodeURIComponent(name)}`, { method: 'DELETE' }),
  resumeVehicle: (name: string, body: { topic_prefix: string; current_position: string }) =>
    request<{ ok: boolean; vehicle: string; level: string }>(
      `/vehicles/${encodeURIComponent(name)}/resume`,
      { method: 'POST', body: JSON.stringify(body) },
    ),
  resyncPosition: (name: string) =>
    request<{ name: string; currentPosition: string | null }>(
      `/vehicles/${encodeURIComponent(name)}/resync`,
      { method: 'POST' },
    ),
  vdaTestDrive: (name: string) =>
    request<{ order: string; from: string; to: string; dispatch_pending?: boolean }>(
      `/integration/vda5050/vehicles/${encodeURIComponent(name)}/test-drive`,
      { method: 'POST' },
    ),
  vdaAlignment: (name: string) =>
    request<VdaAlignment>(`/integration/vda5050/alignment/${encodeURIComponent(name)}`),

  checkVdaPoints: (names: string[]) =>
    request<VdaPointCheck>('/integration/vda5050/check-points', {
      method: 'POST',
      body: JSON.stringify({ names }),
    }),


  kernelOrders: () => request<OrderState[]>('/kernel/v1/transportOrders'),

  confirmOrderResult: (name: string, state: 'WITHDRAWN' | 'FINISHED', reason: string, token: string) =>
    request<{ state: string; order: string }>(`/orders/${encodeURIComponent(name)}/confirm-result`, {
      method: 'POST', body: JSON.stringify({ state, reason, recovery_token: token }),
    }),

  withdrawOrder: (name: string) =>
    request<WithdrawalResult>(`/orders/${encodeURIComponent(name)}/withdraw`, {
      method: 'POST',
    }),

  /** 订单已结束但车辆没回报完成、一直挂在车上：让内核直接释放车辆和它占用的点位 */
  releaseStuckOrder: (name: string) =>
    request<WithdrawalResult>(`/orders/${encodeURIComponent(name)}/withdraw?immediate=true`, {
      method: 'POST',
    }),

  alarms: (status?: string, signal?: AbortSignal) =>
    request<
      {
        id: string
        severity: string
        source: string
        code: string
        title: string
        detail: Record<string, unknown>
        status: string
        created_at: string
        resolved_at: string | null
      }[]
    >(`/alarms${status ? `?status=${status}` : ''}`, { signal }),

  ackAlarm: (id: string) =>
    request<{ id: string; status: string }>(`/alarms/${id}/ack`, { method: 'POST' }),

  /** 订单列表（账本为准，内核重启不丢） */
  orderList: (params: { status?: string; q?: string; limit?: number; before?: string; before_name?: string }, signal?: AbortSignal) => {
    const qs = new URLSearchParams()
    for (const [k, v] of Object.entries(params)) if (v) qs.set(k, String(v))
    return request<{ items: OrderRow[]; more: boolean; counts: Record<'active' | 'finished' | 'failed' | 'withdrawn', number> }>(
      `/orders/list?${qs.toString()}`, { signal },
    )
  },

  orderDetail: (name: string, signal?: AbortSignal) => request<OrderDetail>(`/orders/${encodeURIComponent(name)}/detail`, { signal }),

  /** 多站任务：依次到每个目的地并执行对应操作 */
  createTask: submitOrder,

  templates: () =>
    request<{ id: string; name: string; payload: { destinations: unknown[] }; created_at: string }[]>(
      '/order-templates',
    ),

  saveTemplate: (name: string, destinations: unknown[], intendedVehicle?: string) =>
    request<{ id: string; name: string }>('/order-templates', {
      method: 'POST',
      body: JSON.stringify({ name, destinations, intendedVehicle }),
    }),

  deleteTemplate: (id: string) =>
    request<{ ok: boolean }>(`/order-templates/${id}`, { method: 'DELETE' }),

  batchOrders: (body: {
    template_id?: string
    orders?: { intendedVehicle?: string; destinations: unknown[] }[]
    batch_key?: string
  }) =>
    request<{ batch_key: string; count: number; ok_count: number; results: unknown[] }>(
      '/orders/batch',
      { method: 'POST', body: JSON.stringify(body) },
    ),
}
