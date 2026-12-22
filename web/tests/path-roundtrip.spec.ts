import { expect, test } from '@playwright/test'
import { pathKind, restoreTwoWayPaths, type KernelPath } from '../src/shared/pathDirections'

const marker = (value: string) => ({ name: 'rcs:returnOf', value })
const device = { name: 'device:approach', value: 'left' }
const layout = { connectionType: 'DIRECT', controlPoints: [], layerId: 0 }
const out = {
  name: 'BC', srcPointName: 'B', destPointName: 'C', length: 1000,
  maxVelocity: 850, maxReverseVelocity: 0, locked: false, layout,
  peripheralOperations: [], vehicleEnvelopes: [], properties: [device],
}
const back = {
  ...out, name: 'CB', srcPointName: 'C', destPointName: 'B', properties: [marker('BC')],
}
const other = { ...out, name: 'other' }
const block = (name: string, ...memberNames: string[]) => ({ name, type: 'SINGLE_VEHICLE_ONLY', memberNames })

test('去回程按标记合并，保持原顺序、封锁、去程属性和互斥区，快照不变', () => {
  for (const locked of [true, false]) {
    const a = { ...out, locked }
    const b = { ...back, locked }
    for (const paths of [[b, other, a], [other, a, b]]) {
      const snapshot = { paths, blocks: [block('passage', 'CB', 'BC', 'other')] }
      const original = structuredClone(snapshot)
      const model = restoreTwoWayPaths(snapshot)
      expect(model.paths).toEqual([other, { ...a, returnPathName: 'CB' }])
      expect(pathKind(model.paths[1], false)).toBe('editor.twoWayTravel')
      expect(model.blocks).toEqual([block('passage', 'BC', 'other')])
      expect(snapshot).toEqual(original)
      expect(restoreTwoWayPaths(model)).toBe(model)
    }
  }
})

test('旧地图的往返路径、倒车通行和仅倒车保留各自语义', () => {
  const independent = { ...back, properties: [] }
  const reversible = { ...other, maxReverseVelocity: 350 }
  const reverseOnly = { ...reversible, name: 'reverse', maxVelocity: 0 }
  const snapshot = { paths: [out, independent, reversible, reverseOnly] }
  expect(restoreTwoWayPaths(snapshot)).toBe(snapshot)
  expect(pathKind(out, true)).toBe('editor.pairedPaths')
  expect(pathKind(reversible, false)).toBe('editor.allowReverse')
  expect(pathKind(reverseOnly, false)).toBe('monitor.reverseOnly')
})

test('包络和 JSON 键可乱序，顶点次序、布局或包络改变时保留两条路径', () => {
  const fork = { key: 'fork', vertices: [{ x: 1, y: 2 }, { x: 2, y: 1 }] }
  const cart = { key: 'cart', vertices: [{ x: 0, y: 0 }] }
  const a = { ...out, vehicleEnvelopes: [fork, cart] }
  const b = {
    ...back,
    layout: { layerId: 0, controlPoints: [], connectionType: 'DIRECT' },
    vehicleEnvelopes: [{ vertices: [{ y: 0, x: 0 }], key: 'cart' }, fork],
    properties: [{ key: 'rcs:returnOf', value: 'BC' }],
  }
  expect(restoreTwoWayPaths({ paths: [a, b] }).paths).toEqual([{ ...a, returnPathName: 'CB' }])
  for (const change of [
    { vehicleEnvelopes: [fork] },
    { vehicleEnvelopes: [cart, { ...fork, vertices: [...fork.vertices].reverse() }] },
    { layout: { ...layout, layerId: 3 } },
  ]) {
    const changed = { ...b, ...change }
    expect(restoreTwoWayPaths({ paths: [a, changed] }).paths).toEqual([a, { ...changed, properties: [] }])
  }
})

test('回程单独调整后只去除失效标记，保留改动和额外设备属性', () => {
  for (const change of [
    { locked: true }, { maxVelocity: 500 }, { maxReverseVelocity: 250 },
    { length: 900 }, { destPointName: 'D' }, { peripheralOperations: [{ operation: 'open' }] },
    { properties: [device, marker('BC')] },
  ]) {
    const b = { ...back, ...change }
    const model = restoreTwoWayPaths({ paths: [out, b] })
    expect(model.paths).toEqual([out, { ...b, properties: b.properties.filter((p) => p === device) }])
  }
})

test('互斥区不同或成员有重叠时，不隐藏任何路径或成员', () => {
  for (const blocks of [
    [block('one', 'BC')], [block('one', 'CB')],
    [block('one', 'BC'), block('two', 'CB')],
    [block('one', 'CB'), block('two', 'CB', 'BC')],
  ]) {
    expect(restoreTwoWayPaths({ paths: [out, back], blocks })).toEqual({
      paths: [out, { ...back, properties: [] }], blocks,
    })
  }
})

test('断链、循环、重名、重复标记及无效速度均不能误合并', () => {
  const cases: KernelPath[][] = [
    [back], [out, { ...back, properties: [marker('CB')] }],
    [{ ...out, properties: [marker('CB')] }, back],
    [out, back, { ...other, properties: [marker('CB')] }],
    [out, back, { ...back, name: 'another return' }],
    [out, { ...back, properties: [marker('BC'), marker('BC')] }],
    [out, { ...out }, back], [out, back, { ...back, properties: [] }],
    [out, back, { ...other, returnPathName: 'CB' }],
    [{ ...out, destPointName: 'B' }, { ...back, srcPointName: 'B' }],
    [{ ...out, maxVelocity: 0 }, { ...back, maxVelocity: 0 }],
    [{ ...out, maxReverseVelocity: 100 }, { ...back, maxReverseVelocity: 100 }],
  ]
  for (const paths of cases) {
    expect(restoreTwoWayPaths({ paths }).paths).toEqual(paths.map((p) => ({
      ...p, properties: p.properties?.filter((prop) => prop.name !== 'rcs:returnOf'),
    })))
  }
})

test('同一段曲线沿相反方向还原，控制点顺序不对应时保留独立路径', () => {
  const points = [{ x: 10, y: 20 }, { x: 50, y: 20 }]
  const a = { ...out, layout: { ...layout, connectionType: 'BEZIER_3', controlPoints: points } }
  const b = { ...back, layout: { ...a.layout, controlPoints: [...points].reverse() } }
  expect(restoreTwoWayPaths({ paths: [a, b] }).paths).toEqual([{ ...a, returnPathName: 'CB' }])
  expect(restoreTwoWayPaths({ paths: [a, { ...b, layout: a.layout }] }).paths).toHaveLength(2)
  expect(points[0].x).toBe(10)
})
