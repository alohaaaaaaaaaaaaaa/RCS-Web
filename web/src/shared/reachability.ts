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
    if (!graph.has(path.srcPointName) || !graph.has(path.destPointName)) continue
    graph.get(path.srcPointName)!.add(path.destPointName)
    if ((path.maxReverseVelocity ?? 0) > 0) {
      graph.get(path.destPointName)!.add(path.srcPointName)
    }
  }
  return graph
}

function reachable(graph: Map<string, Set<string>>, start: string): Set<string> {
  const seen = new Set<string>()
  const queue = [start]
  while (queue.length) {
    const node = queue.shift()!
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

/** null 表示没有明显的路线问题；有值时直接给用户看。 */
export function vehicleRouteProblem(
  model: PlantModel | null,
  vehicle: VehicleState,
  orders: OrderState[],
): RouteProblem | null {
  const { t } = useI18n()
  if (!model || !model.points.length) return null
  const points = new Map(model.points.map((p) => [p.name, p.position]))
  const precise = vehicle.precisePosition
  const bounds = boundsOf(model.points)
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
  if (!points.has(start)) {
    return {
      label: t('reach.posMismatch'),
      tone: 'err',
      text: t('reach.posNotInMap', { point: start }),
    }
  }

  const graph = graphOf(model)
  const reach = reachable(graph, start)
  const order = orders.find((o) => o.name === vehicle.transportOrder)
  const destination = order ? orderDestination(order) : ''
  if (destination) {
    const links = (model.locations ?? [])
      .filter((l) => l.name === destination)
      .flatMap((l) => l.links.map((link) => link.pointName))
    if (links.length && !links.some((p) => reach.has(p))) {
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
