// 路线距离显示。路线本身一律由调度内核计算（bff.routes），前端不自己推算。
import type { PlantModel } from '../monitor/api'

/** 兼容未返回 length_mm 的路线。按实际可通行方向估算，平行路径长度不一致时回退到点间距离。 */
export function routeLength(model: PlantModel, points: string[]): number {
  const pos = new Map(model.points.map((p) => [p.name, p.position]))
  const len = new Map<string, number | null>()
  function record(from: string, to: string, length: number) {
    const key = JSON.stringify([from, to])
    const prev = len.get(key)
    len.set(key, prev === undefined || prev === length ? length : null)
  }
  for (const p of model.paths) {
    if (p.locked || !p.length || p.length <= 0) continue
    if ((p.maxVelocity ?? 1) > 0) record(p.srcPointName, p.destPointName, p.length)
    if (p.returnPathName || (p.maxReverseVelocity ?? 0) > 0) record(p.destPointName, p.srcPointName, p.length)
  }
  let total = 0
  for (let i = 1; i < points.length; i++) {
    const k = JSON.stringify([points[i - 1], points[i]])
    const a = pos.get(points[i - 1])
    const b = pos.get(points[i])
    total += len.get(k) ?? (a && b ? Math.hypot(a.x - b.x, a.y - b.y) : 0)
  }
  return total
}

export function formatDistance(mm: number): string {
  return mm < 1000 ? `${Math.round(mm)} mm` : `${(mm / 1000).toFixed(mm < 10_000 ? 1 : 0)} m`
}
