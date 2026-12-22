// 用户视角的路线检查：这辆车现在出得去吗，去得了订单要去的地方吗？
// 只做有向图 BFS；不替代内核的路径规划，用于提前告诉用户"哪里走不通"。
import type { OrderState, PlantModel, VehicleState } from '../monitor/api'
import { orderDestination } from './orderInsights'
import { useI18n } from '../i18n'

export type RouteTone = 'warn' | 'err'
export interface RouteProblem {
  label: string
  text: string
  tone: RouteTone
}

interface PointLike {
  name: string
  position: { x: number; y: number }
}

function graphOf(model: PlantModel): Map<string, Set<string>> {
  const graph = new Map<string, Set<string>>()
  for (const p of model.points) graph.set(p.name, new Set())
  for (const path of model.paths) {
    if (path.locked || !graph.has(path.srcPointName) || !graph.has(path.destPointName)) continue
    if ((path.maxVelocity ?? 1) > 0) graph.get(path.srcPointName)!.add(path.destPointName)
    if (path.returnPathName || (path.maxReverseVelocity ?? 0) > 0) {
      graph.get(path.destPointName)!.add(path.srcPointName)
    }
  }
  return graph
}

function reachable(graph: Map<string, Set<string>>, start: string): Set<string> {
  const seen = new Set<string>()
  const queue = [start]
  for (let i = 0; i < queue.length; i++) {
    const node = queue[i]
    if (seen.has(node)) continue
    seen.add(node)
    for (const next of graph.get(node) ?? []) queue.push(next)
  }
  return seen
}

function boundsOf(points: PointLike[]) {
  if (!points.length) return null
  return {
    minX: Math.min(...points.map((p) => p.position.x)),
    maxX: Math.max(...points.map((p) => p.position.x)),
    minY: Math.min(...points.map((p) => p.position.y)),
    maxY: Math.max(...points.map((p) => p.position.y)),
  }
}

/** 只在地图变化时构建一次拓扑，所有车辆共用。 */
export function routeIndex(model: PlantModel | null) {
  if (!model?.points.length) return null
  return {
    graph: graphOf(model),
    bounds: boundsOf(model.points),
    links: new Map(model.locations.map((loc) => [loc.name, loc.links.map((link) => link.pointName)])),
  }
}

/** null 表示没有明显的路线问题；有值时直接给用户看。 */
export function vehicleRouteProblem(
  index: ReturnType<typeof routeIndex>,
  vehicle: VehicleState,
  orders: OrderState[],
): RouteProblem | null {
  const { t } = useI18n()
  if (!index) return null
  const { graph, bounds } = index
  const precise = vehicle.precisePosition
  if (precise && bounds) {
    const margin = 1000
    const outside =
      precise.x < bounds.minX - margin ||
      precise.x > bounds.maxX + margin ||
      precise.y < bounds.minY - margin ||
      precise.y > bounds.maxY + margin
    if (outside) {
      return {
        label: t('reach.posMismatch'),
        tone: 'err',
        text: t('reach.posOutside', { x: Math.round(precise.x), y: Math.round(precise.y) }),
      }
    }
  }

  const start = vehicle.currentPosition
  if (!start) return null
  if (!graph.has(start)) {
    return {
      label: t('reach.posMismatch'),
      tone: 'err',
      text: t('reach.posNotInMap', { point: start }),
    }
  }

  const order = orders.find((o) => o.name === vehicle.transportOrder)
  const destination = order ? orderDestination(order) : ''
  if (destination) {
    const links = index.links.get(destination)
    const reach = links?.length ? reachable(graph, start) : null
    if (reach && !links?.some((p) => reach.has(p))) {
      return {
        label: t('reach.noRoute'),
        tone: 'err',
        text: t('reach.noRouteDetail', { start, destination }),
      }
    }
  }

  if ((graph.get(start)?.size ?? 0) === 0) {
    return {
      label: t('reach.cantStart'),
      tone: 'warn',
      text: t('reach.noExit', { point: start }),
    }
  }
  return null
}
