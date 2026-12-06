// 路线距离显示。路线本身一律由调度内核计算（bff.routes），前端不自己推算。
import type { PlantModel } from '../monitor/api'

/** 内核路线经过的点 → 实际长度（毫米），按模型里的路径长度累加 */
export function routeLength(model: PlantModel, points: string[]): number {
  const pos = new Map(model.points.map((p) => [p.name, p.position]))
  const len = new Map<string, number>()
  for (const p of model.paths) {
    if (p.length && p.length > 0) {
      len.set(`${p.srcPointName}>${p.destPointName}`, p.length)
      len.set(`${p.destPointName}>${p.srcPointName}`, p.length)
    }
  }
  let total = 0
  for (let i = 1; i < points.length; i++) {
    const k = `${points[i - 1]}>${points[i]}`
    const a = pos.get(points[i - 1])
    const b = pos.get(points[i])
    total += len.get(k) ?? (a && b ? Math.hypot(a.x - b.x, a.y - b.y) : 0)
  }
  return total
}

export function formatDistance(mm: number): string {
  return mm < 1000 ? `${Math.round(mm)} mm` : `${(mm / 1000).toFixed(mm < 10_000 ? 1 : 0)} m`
}
