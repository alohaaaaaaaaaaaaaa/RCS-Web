export interface PathLink {
  name: string
  srcPointName: string
  destPointName: string
  returnPathName?: string
  maxVelocity?: number
  maxReverseVelocity?: number
  locked?: boolean
}

export function pathArrow(path: PathLink) {
  if (path.returnPathName) return '↔'
  if ((path.maxReverseVelocity ?? 0) <= 0) return '→'
  return path.maxVelocity === 0 ? '←' : '↔'
}

export function pathKind(path: PathLink, paired: boolean) {
  if (path.returnPathName) return 'editor.twoWayTravel'
  if (paired) return 'editor.pairedPaths'
  if (path.maxVelocity === 0) return 'monitor.reverseOnly'
  return (path.maxReverseVelocity ?? 0) > 0 ? 'editor.allowReverse' : 'monitor.oneway'
}

export function pathLabel(path: PathLink) {
  return `${path.srcPointName} ${pathArrow(path)} ${path.destPointName}`
}

/** 用端点名识别同一段，保留导入地图里自定义名称和并行路径。 */
export function pathsBetween<T extends PathLink>(paths: T[], a: string, b: string) {
  return paths.filter((p) =>
    (p.srcPointName === a && p.destPointName === b) ||
    (p.srcPointName === b && p.destPointName === a),
  )
}

/** 封锁仅影响运行，连线时仍算已建，避免在封锁方向上另建一条可通行的路径。 */
export function coversDirection(path: PathLink, from: string, to: string) {
  return (path.srcPointName === from && path.destPointName === to && (path.maxVelocity ?? 1) > 0) ||
    (path.srcPointName === to && path.destPointName === from && (!!path.returnPathName || (path.maxReverseVelocity ?? 0) > 0))
}

/** 预览和落笔共用同一判断。已有往返路径、倒车路径和并行路径都不能被批量改写。 */
export function planLink<T extends PathLink>(paths: T[], from: string, to: string, both: boolean) {
  const existing = pathsBetween(paths, from, to)
  const direct = existing.find((p) => coversDirection(p, from, to))
  const match = direct ?? (both ? existing[0] : undefined)
  if (!match) return { action: 'create' as const, existing }
  if (both && existing.length > 1) return { action: 'multiple' as const, match }
  if (both && !match.returnPathName) {
    if ((match.maxReverseVelocity ?? 0) > 0 || match.maxVelocity === 0) return { action: 'reverse' as const, match }
    return { action: 'upgrade' as const, match }
  }
  return { action: 'exists' as const, match }
}

/** 独立的往返路径按画布位置排列，切换方向时两端的按钮保持不动。 */
export function directionPair<T extends PathLink>(
  paths: T[],
  points: { name: string; position: { x: number; y: number } }[],
) {
  if (paths.length !== 2 || paths.some((p) => pathArrow(p) !== '→')) return null
  const [a, b] = paths
  if (a.srcPointName !== b.destPointName || a.destPointName !== b.srcPointName) return null
  const start = points.find((p) => p.name === a.srcPointName)?.position
  const end = points.find((p) => p.name === a.destPointName)?.position
  if (!start || !end) return null
  const leftFirst = start.x < end.x || (start.x === end.x && start.y > end.y)
  return leftFirst ? { left: b, right: a } : { left: a, right: b }
}

type Property = { name?: string; key?: string; value: string }

export interface KernelPath extends PathLink {
  length?: number
  layout?: unknown
  vehicleEnvelopes?: unknown[]
  properties?: Property[]
  peripheralOperations?: unknown[]
}

function isReturnMarker(prop: Property) {
  return (prop?.name ?? prop?.key) === 'rcs:returnOf'
}

// 内核不保证对象键、包络的返回顺序。包络内顶点、布局中控制点的先后顺序必须保留。
function stableJSON(value: unknown) {
  return JSON.stringify(value, (_, v) => v && typeof v === 'object' && !Array.isArray(v)
    ? Object.fromEntries(Object.keys(v).sort().map((key) => [key, v[key]]))
    : v)
}

function sameEnvelopes(a: unknown[] = [], b: unknown[] = []) {
  if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false
  const other = b.map(stableJSON).sort()
  return a.map(stableJSON).sort().every((env, i) => env === other[i])
}

function returnLayout(layout: unknown) {
  if (layout && typeof layout === 'object' && 'controlPoints' in layout && Array.isArray(layout.controlPoints)) {
    return { ...layout, controlPoints: [...layout.controlPoints].reverse() }
  }
  return layout
}

function isMatchingReturn(path: KernelPath, back: KernelPath) {
  return !('returnPathName' in path) && !('returnPathName' in back) &&
    [path.name, back.name, path.srcPointName, path.destPointName].every((v) => typeof v === 'string' && v.trim()) &&
    path.srcPointName !== path.destPointName &&
    back.srcPointName === path.destPointName && back.destPointName === path.srcPointName &&
    Number.isInteger(path.maxVelocity) && (path.maxVelocity ?? 0) > 0 && back.maxVelocity === path.maxVelocity &&
    (path.maxReverseVelocity ?? 0) === 0 && (back.maxReverseVelocity ?? 0) === 0 &&
    back.length === path.length && !!back.locked === !!path.locked &&
    (!back.peripheralOperations || back.peripheralOperations.length === 0) &&
    stableJSON(back.layout) === stableJSON(returnLayout(path.layout)) &&
    sameEnvelopes(path.vehicleEnvelopes, back.vehicleEnvelopes)
}

/** 只合并本系统生成且配置仍一致的回程。失效标记不能带回草稿，其他属性原样保留。 */
export function restoreTwoWayPaths<T extends { paths: KernelPath[]; blocks?: { name: string; memberNames: string[] }[] }>(model: T): T {
  const returns = new Map<string, KernelPath | null>()
  const marked = new Set<KernelPath>()
  for (const path of model.paths ?? []) {
    if (!Array.isArray(path.properties)) continue
    for (const prop of path.properties) {
      if (!isReturnMarker(prop)) continue
      marked.add(path)
      // 额外属性或多个回程指向同一去程时，不能任选一个合并。
      returns.set(prop.value, path.properties.length === 1 && !returns.has(prop.value) ? path : null)
    }
  }
  if (!marked.size) return model

  const nameCounts = new Map<string, number>()
  for (const path of model.paths) {
    for (const name of [path.name, path.returnPathName]) {
      if (name) nameCounts.set(name, (nameCounts.get(name) ?? 0) + 1)
    }
  }
  const owners = new Map<string, number | null>()
  model.blocks?.forEach((block, i) => {
    for (const name of block.memberNames) owners.set(name, owners.has(name) ? null : i)
  })

  const hidden = new Set<string>()
  const paths = model.paths.map((path) => {
    if (marked.has(path)) return { ...path, properties: path.properties?.filter((p) => !isReturnMarker(p)) }
    const back = returns.get(path.name)
    // 去程不可同时是回程，回程也不可再被引用，避免链式标记或环误删路径。
    if (!back || returns.has(back.name) || nameCounts.get(path.name) !== 1 || nameCounts.get(back.name) !== 1 ||
        owners.get(path.name) === null || owners.get(path.name) !== owners.get(back.name) ||
        !isMatchingReturn(path, back)) return path
    hidden.add(back.name)
    return { ...path, returnPathName: back.name }
  })
  if (!hidden.size) return { ...model, paths }
  return {
    ...model,
    paths: paths.filter((p) => !hidden.has(p.name)),
    blocks: model.blocks?.map((b) => ({ ...b, memberNames: b.memberNames.filter((name) => !hidden.has(name)) })),
  }
}
