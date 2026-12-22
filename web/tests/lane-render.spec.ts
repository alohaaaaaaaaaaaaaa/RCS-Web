import { expect, test } from '@playwright/test'
import { MAP_COLORS, paintLaneArrows, paintLanes, pickLane, projectLanes, type LaneSeg } from '../src/shared/mapPaint'

const ab = { name: 'out', srcPointName: 'A', destPointName: 'B', maxVelocity: 1000, maxReverseVelocity: 0 }
const ba = { ...ab, name: 'back', srcPointName: 'B', destPointName: 'A' }
const reversible = { ...ab, maxReverseVelocity: 300 }
const segment = (path: typeof ab) => path.srcPointName === 'A'
  ? { x1: 0, y1: 0, x2: 120, y2: 0 }
  : { x1: 120, y1: 0, x2: 0, y2: 0 }

// 用实际画布变换核对箭头落点和方向，无需地图服务。
function traceArrows(lanes: LaneSeg[], directions = true, k = 1) {
  const result: { x: number; direction: number; alpha: number }[] = []
  let x = 0
  const noop = () => {}
  const ctx = {
    save: noop, restore: noop, beginPath: noop, setLineDash: noop, moveTo: noop, lineTo: noop,
    stroke: noop,
    translate(value: number) { x = value },
    rotate(angle: number) { result.push({ x, direction: Math.sign(Math.cos(angle)), alpha: ctx.globalAlpha }) },
  } as unknown as CanvasRenderingContext2D
  paintLanes({ ctx, labels: [], k }, lanes, directions)
  return result.sort((a, b) => a.x - b.x)
}

function arrows(lanes: LaneSeg[], directions = true) {
  return traceArrows(lanes, directions).map(({ x, direction }) => [x, direction])
}

test('普通箭头沿用白色细线，封锁和连线预览用各自的颜色，均不绘制圆形底板', () => {
  const noop = () => {}
  const strokes: [string, number, number][] = []
  const ctx = {
    save: noop, restore: noop, beginPath: noop, moveTo: noop, lineTo: noop, translate: noop, rotate: noop,
    stroke() { strokes.push([String(ctx.strokeStyle), ctx.lineWidth, ctx.globalAlpha]) },
  } as unknown as CanvasRenderingContext2D
  const paint = (state: Partial<LaneSeg>) => {
    strokes.length = 0
    paintLaneArrows({ ctx, labels: [], k: 1 }, { ...segment(ab), ...state })
    return strokes
  }
  const white = 'rgba(255,255,255,0.95)'
  expect(paint({})).toEqual([[white, 1.6, 1]])
  expect(paint({ hot: true })).toEqual([[white, 1.6, 1]])
  expect(paint({ alpha: 0.4 })).toEqual([[white, 1.6, 0.4]])
  expect(paint({ selected: true }).at(-1)).toEqual([white, 1.6, 1])
  expect(paint({ candidate: true }).at(-1)).toEqual([white, 1.6, 1])
  expect(paint({ preview: true }).at(-1)).toEqual([MAP_COLORS.accent, 1.6, 1])
  expect(paint({ locked: true, selected: true }).at(-1)).toEqual([MAP_COLORS.locked, 1.6, 1])
})

test('按屏幕空间逐渐淡出，保留图层透明度，缩小后有空间的短路径仍可见', () => {
  const opacity = (length: number, k = 1) =>
    traceArrows([{ ...segment(ab), x2: length }], true, k)[0]?.alpha ?? 0
  expect(opacity(28)).toBe(0)
  expect(opacity(30)).toBeGreaterThan(0)
  expect(opacity(30)).toBeLessThan(opacity(32))
  expect(opacity(32)).toBe(0.5)
  expect(opacity(34)).toBeGreaterThan(opacity(32))
  expect(opacity(34)).toBeLessThan(1)
  expect(opacity(36)).toBe(1)
  expect(opacity(30, 0.8)).toBe(1)
  expect(traceArrows([{ ...segment(ab), x2: 32, alpha: 0.4 }])[0].alpha).toBeCloseTo(0.2)
})

test('双向箭头同步淡出，悬停和选中恢复两侧可见度，仍避让端点并尊重方向开关', () => {
  const twoWay = { ...ab, returnPathName: 'return' }
  for (const paths of [[ab, ba], [reversible], [twoWay]]) {
    const pair = (length: number, state: Partial<LaneSeg> = {}) => projectLanes(paths, (p) => ({
      ...segment(p), x1: p.name === ab.name ? 0 : length, x2: p.name === ab.name ? length : 0,
      ...(p.name === ab.name && state),
    }))
    expect(arrows(pair(42))).toEqual([])
    expect(traceArrows(pair(46)).map((a) => a.alpha)).toEqual([0.5, 0.5])
    expect(traceArrows(pair(50)).map((a) => a.alpha)).toEqual([1, 1])
    for (const state of [{ hot: true }, { selected: true }, { candidate: true }]) {
      expect(arrows(pair(41, state))).toEqual([])
      expect(traceArrows(pair(46, state)).map((a) => a.alpha)).toEqual([1, 1])
      expect(arrows(pair(46, state), false)).toEqual([])
    }
  }
  const preview: LaneSeg = { ...segment(ab), x2: 45, arrows: 'both', preview: true }
  expect(arrows([preview])).toEqual([[15, -1], [30, 1]])
  expect(arrows([{ ...preview, x2: 41 }])).toEqual([])
  expect(arrows([{ ...preview, arrows: 'out' }])).toEqual([[30, 1]])
})

test('双向共用路径和独立路径的箭头都朝外，单向或仅反向的箭头居中', () => {
  for (const paths of [[reversible], [ab, ba], [ba, ab], [reversible, ba]]) {
    const lanes = projectLanes(paths, segment)
    expect(arrows(lanes)).toEqual([[40, -1], [80, 1]])
    expect(arrows(lanes, false)).toEqual([])
  }
  expect(arrows(projectLanes([ab], segment))).toEqual([[60, 1]])
  expect(arrows(projectLanes([{ ...reversible, maxVelocity: 0 }], segment))).toEqual([[60, -1]])
  expect(arrows(projectLanes([ab, ba], (p) => p === ba ? null : segment(p)))).toEqual([[60, 1]])
  expect(arrows(projectLanes([reversible], () => ({ ...segment(ab), x2: 16 })))).toEqual([])
})

test('双向前进不依赖倒车限速，两端命中同一条路，选中和封锁覆盖整段', () => {
  const twoWay = { ...ab, returnPathName: 'return' }
  const lanes = projectLanes([{ ...twoWay, locked: true }], (p) => ({ ...segment(p), selected: true }))
  expect(lanes).toMatchObject([{ name: 'out', x1: 0, x2: 120, arrows: 'both', selected: true, locked: true }])
  expect(arrows(lanes)).toEqual([[40, -1], [80, 1]])
  for (const x of [40, 80]) {
    expect(pickLane(x, 0, [twoWay, ba], segment)).toBe('out')
  }
})

test('选择、封锁和互斥区候选只影响对应的方向，相同坐标的其他点不参与配对', () => {
  const lanes = projectLanes([ab, { ...ba, locked: true }], (p) => ({
    ...segment(p), selected: p.name === ab.name, candidate: p.name === ba.name,
  }))
  expect(lanes).toMatchObject([
    { x1: 60, x2: 120, selected: true, candidate: false },
    { x1: 60, x2: 0, selected: false, candidate: true, locked: true },
  ])
  expect(arrows(lanes)).toEqual([[40, -1], [80, 1]])
  const other = { ...ba, srcPointName: 'D', destPointName: 'C' }
  expect(arrows(projectLanes([ab, other], segment))).toEqual([[60, 1], [60, -1]])
})

test('同向并行路径优先显示正在操作的路径，未操作时优先显示并选中可通行路径', () => {
  const closed = { ...ab, name: 'closed', locked: true }
  for (const paths of [[closed, ab], [ab, closed]]) {
    expect(pickLane(60, 0, paths, segment)).toBe('out')
    expect(projectLanes(paths, segment)[0].locked).toBeFalsy()
    const lanes = projectLanes(paths, (p) => ({ ...segment(p), selected: p === closed }))
    expect(lanes).toMatchObject([{ locked: true, selected: true }])
  }
})

test('点击两侧命中对应路径，顺序、倾斜、短线与图层过滤不影响方向', () => {
  for (const paths of [[ab, ba], [ba, ab]]) {
    expect(pickLane(80, 2, paths, segment)).toBe('out')
    expect(pickLane(40, -2, paths, segment)).toBe('back')
    expect(pickLane(40, 8, paths, segment)).toBeNull()
    expect(pickLane(40, 0, paths, (p) => p === ba ? null : segment(p))).toBe('out')
    const short = (p: typeof ab) => p === ab
      ? { x1: 10, y1: 20, x2: 30, y2: 0 }
      : { x1: 30, y1: 0, x2: 10, y2: 20 }
    expect(pickLane(16, 15, paths, short)).toBe('back')
    expect(pickLane(23, 7, paths, short)).toBe('out')
  }
  expect(pickLane(40, 2, [reversible], segment)).toBe('out')
})
