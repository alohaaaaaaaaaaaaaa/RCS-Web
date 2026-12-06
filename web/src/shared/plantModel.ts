/** 库位操作能力：派车时按库位类型列出能做的操作；没有任何可用操作的库位不能作为目的地。 */

export interface LocationTypeLike {
  name: string
  allowedOperations?: string[]
}

export interface LocationLike {
  name: string
  typeName: string
}

/** 库位类型允许的操作；模型里没有类型信息时只允许到达 */
export function operationsFor(typeName: string, locationTypes?: LocationTypeLike[]): string[] {
  if (!locationTypes?.length) return ['NOP']
  const ops = locationTypes.find((t) => t.name === typeName)?.allowedOperations ?? []
  // "仅到达"排第一，其余保持模型里的顺序
  return ops.includes('NOP') ? ['NOP', ...ops.filter((o) => o !== 'NOP')] : ops
}

/** 能派车过去的库位：至少允许一种操作（含"仅到达"） */
export function dispatchableLocations<T extends LocationLike>(
  locations: T[],
  locationTypes?: LocationTypeLike[],
): T[] {
  if (!locationTypes?.length) return locations
  const result = locations.filter((l) => operationsFor(l.typeName, locationTypes).length > 0)
  return result.length ? result : locations
}

/** 默认操作：能"仅到达"就默认到达，否则取第一个可用操作 */
export function defaultOperation(ops: string[]): string {
  return ops.includes('NOP') ? 'NOP' : (ops[0] ?? 'NOP')
}
