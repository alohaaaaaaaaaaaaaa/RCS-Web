import { expect, test, type Page } from '@playwright/test'

const lane = (from: string, to: string) => ({
  name: `${from} --- ${to}`, srcPointName: from, destPointName: to, maxVelocity: 1000, maxReverseVelocity: 0,
})
type Lane = ReturnType<typeof lane> & {
  locked?: boolean
  layout?: { layerId: number }
  returnPathName?: string
  vehicleEnvelopes?: { vertices: { x: number; y: number }[] }[]
  properties?: { name: string; value: string }[]
}
const twoWay = { ...lane('A', 'B'), returnPathName: 'B --- A' }

// 四个等距点排成一行。草稿和现场快照都只在浏览器测试中模拟。
async function mockMap(page: Page, paths: Lane[], editor_meta = {}) {
  const model = {
    name: 'Shop', paths, blocks: [], vehicles: [], locations: [],
    points: ['A', 'B', 'C', 'D'].map((name, i) => ({ name, type: 'HALT_POSITION', position: { x: i * 3000, y: 0 } })),
  }
  const draft = { id: 'draft', revision: 1, lock_version: 0, payload: model, editor_meta }
  const responses: Record<string, unknown> = {
    '/api/auth/me': { username: 'tester' },
    '/api/auth/status': { mode: 'site' },
    '/api/auth/me/preferences': { editor_mode: 'simple' },
    '/api/maps/shop/draft': draft,
    '/api/maps/shop/versions': [],
    '/api/maps/shop/draft/publish-check': { issues: [], errors: 0, warnings: 0 },
    '/api/realtime/ticket': { ticket: 'mock' },
    '/api/kernel/v1/kernel/version': { baselineVersion: '7.5.0' },
    '/api/kernel/v1/plantModel': model,
    '/api/kernel/v1/vehicles': [],
    '/api/kernel/v1/transportOrders': [],
    '/api/orders': { kernel_orders: {}, ledger_states: {}, ledger_open: [] },
  }
  await page.route('**/api/**', (route) => {
    const request = route.request()
    const path = new URL(request.url()).pathname
    if (path === '/api/maps/shop/draft' && request.method() === 'PUT') {
      draft.payload = request.postDataJSON().payload
      draft.lock_version++
    }
    return path in responses ? route.fulfill({ json: responses[path] }) : route.fulfill({ status: 404 })
  })
  return () => draft.payload.paths
}

// 按视口左右留白换算位置，0、1、2、3 为点，分数为相邻点间的箭头。
async function laneClicker(page: Page, monitor = false) {
  const canvas = page.locator(monitor ? '.monitor canvas' : '.editor canvas')
  const size = await canvas.evaluate((c) => ({ w: c.clientWidth, h: c.clientHeight }))
  const pad = monitor ? 76 : 72
  return (at: number) => canvas.click({
    position: { x: pad + (size.w - 2 * pad) * at / 3, y: size.h / 2 - (monitor ? 10 : 4) },
  })
}

async function startLink(page: Page, mode: '单向' | '双向') {
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  await page.keyboard.press('l')
  const bar = page.locator('.hint-bar')
  await expect(bar.getByRole('button', { name: '单向' })).toHaveAttribute('aria-pressed', 'true')
  if (mode === '双向') await bar.getByRole('button', { name: mode }).click()
  return laneClicker(page)
}

async function checkArrows(page: Page, click: (at: number) => Promise<void>) {
  const directions = page.getByRole('group', { name: '切换路径' })
  const back = directions.getByRole('button', { name: 'B → A' })
  const out = directions.getByRole('button', { name: 'A → B' })
  await click(1 / 3)
  await expect(back).toHaveAttribute('aria-pressed', 'true')
  await click(2 / 3)
  await expect(out).toHaveAttribute('aria-pressed', 'true')
  await back.click()
  await expect(back).toHaveAttribute('aria-pressed', 'true')
  await expect(page.locator('.path-ends .chip')).toHaveText(['A', 'B'])
}

test('默认连线仅建单向路径，不显示重叠路径选择器', async ({ page }) => {
  const saved = await mockMap(page, [])
  const click = await startLink(page, '单向')
  await click(0)
  await click(1)
  await expect.poll(saved).toMatchObject([lane('A', 'B')])
  expect(saved()[0].returnPathName).toBeUndefined()
  await expect(page.locator('.path-ends .chip')).toHaveText(['A', 'B'])
  await expect(page.getByLabel('切换路径')).toHaveCount(0)
})

test('双向连线只建一条路径，不启用倒车，一次撤销', async ({ page }) => {
  const saved = await mockMap(page, [])
  const click = await startLink(page, '双向')
  await click(0)
  await click(1)
  await expect.poll(saved).toMatchObject([twoWay])
  await expect(page.getByLabel('切换路径')).toHaveCount(0)
  await expect(page.locator('.pane')).not.toContainText('倒车限速')
  await page.keyboard.press('Control+z')
  await expect.poll(saved).toEqual([])
})

test('重载双向草稿后，任一箭头均可选中整条路径，统一封锁和删除', async ({ page }) => {
  const saved = await mockMap(page, [])
  const click = await startLink(page, '双向')
  await click(0)
  await click(1)
  await expect.poll(saved).toMatchObject([twoWay])
  await expect(page.locator('.save-state.ok')).toBeVisible()
  await page.reload()
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  await click(1 / 3)
  await expect(page.locator('.path-ends .chip')).toHaveText(['A', 'B'])
  await expect(page.getByLabel('切换路径')).toHaveCount(0)
  await page.getByText('封锁路径', { exact: true }).click()
  const locked = { ...twoWay, locked: true }
  await expect.poll(saved).toMatchObject([locked])
  await click(3)
  await click(2 / 3)
  await expect(page.locator('.obj-kind')).toContainText('已封锁')
  await page.getByRole('button', { name: /删除路径/ }).click()
  await expect.poll(saved).toEqual([])
  await page.keyboard.press('Control+z')
  await expect.poll(saved).toMatchObject([locked])
})

test('连续双向连线保留已有可逆和独立路径，为单向路径补回程时保留名称、限速和封锁', async ({ page }) => {
  const existing = [
    { ...lane('A', 'B'), maxReverseVelocity: 350 },
    { ...lane('B', 'C'), locked: true },
    lane('C', 'B'),
    { ...lane('C', 'D'), name: 'custom', maxVelocity: 250, locked: true },
  ]
  const saved = await mockMap(page, existing)
  const click = await startLink(page, '双向')
  for (const position of [0, 1, 1, 2, 3, 2, 2, 3]) await click(position)
  await expect.poll(saved).toEqual([...existing.slice(0, 3), { ...existing[3], returnPathName: 'D --- C' }])
  await page.keyboard.press('Control+z')
  await expect.poll(saved).toEqual(existing)
})

async function openMonitor(page: Page, paths: Lane[]) {
  await mockMap(page, paths)
  await page.addInitScript(() => {
    class Stream extends EventTarget {
      onopen?: () => void
      constructor() { super(); setTimeout(() => this.onopen?.(), 0) }
      close() {}
    }
    Object.defineProperty(window, 'EventSource', { value: Stream })
  })
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  return laneClicker(page, true)
}

test('监控将标记的回程与去程显示为一条双向连接，无倒车限速和切换方向', async ({ page }) => {
  const click = await openMonitor(page, [
    lane('A', 'B'), { ...lane('B', 'A'), properties: [{ name: 'rcs:returnOf', value: 'A --- B' }] },
  ])
  await click(1 / 3)
  await expect(page.locator('.detail')).toContainText('双向通行')
  await expect(page.locator('.detail')).not.toContainText('倒车限速')
  await expect(page.getByLabel('切换路径')).toHaveCount(0)
  await click(1)
  await expect(page.locator('.detail')).toContainText('驶出 1 条 · 驶入 1 条')
})

test('监控按箭头选中独立路径，驶出入统计包含反向通行并排除封锁', async ({ page }) => {
  const click = await openMonitor(page, [
    lane('A', 'B'), lane('B', 'A'),
    { ...lane('B', 'C'), maxReverseVelocity: 300 },
    { ...lane('C', 'D'), locked: true },
  ])
  await checkArrows(page, click)
  await click(2)
  await expect(page.locator('.detail')).toContainText('驶出 1 条 · 驶入 1 条')
})

test('切换方向不移动端点，限速、封锁及删除仅作用于选中方向', async ({ page }) => {
  const back = { ...lane('B', 'A'), maxVelocity: 700 }
  const saved = await mockMap(page, [back, lane('A', 'B')])
  const click = await startLink(page, '单向')
  await page.keyboard.press('Escape')
  await click(1 / 3)
  const speed = page.locator('.pane input[type=number]').first()
  await expect(speed).toHaveValue('0.70')
  await speed.fill('0.45')
  await speed.press('Tab')
  await page.getByText('封锁此方向', { exact: true }).click()
  const directions = page.getByRole('group', { name: '切换路径' })
  await directions.getByRole('button', { name: 'A → B' }).click()
  await expect(speed).toHaveValue('1.00')
  await expect(page.locator('.path-ends .chip')).toHaveText(['A', 'B'])
  await expect.poll(saved).toMatchObject([{ ...back, maxVelocity: 450, locked: true }, lane('A', 'B')])
  await directions.getByRole('button', { name: /B → A.*已封锁/ }).click()
  await page.getByRole('button', { name: /删除此方向/ }).click()
  await expect.poll(saved).toMatchObject([lane('A', 'B')])
})

test('小窗口中英文连线提示保持完整且不遮挡工具栏', async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 })
  await mockMap(page, [])
  const click = await startLink(page, '双向')
  const hint = page.locator('.hint-bar > span')
  await expect(hint).toHaveText('选择起点')
  await click(0)
  await expect(hint).toHaveText('选择终点')
  await page.getByRole('button', { name: 'Switch to English' }).click()
  await expect(hint).toHaveText('Pick end')
  await expect(hint).toBeVisible()
  expect(await hint.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true)
  const bar = await page.locator('.hint-bar').boundingBox()
  const tools = await page.locator('.tool-rail').boundingBox()
  expect(bar!.x).toBeGreaterThan(tools!.x + tools!.width)
})

test('现场快照回读为一条路，属性切换方向可撤销，对比现场不误报路径增删', async ({ page }) => {
  const saved = await mockMap(page, [
    lane('A', 'B'), { ...lane('B', 'A'), properties: [{ name: 'rcs:returnOf', value: 'A --- B' }] },
  ])
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  const click = await laneClicker(page)
  await click(1 / 3)
  const direction = page.getByRole('group', { name: '通行方向' })
  await expect(direction.getByText('双向')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByLabel('反转方向')).toHaveCount(0)
  await expect(page.locator('.pane')).not.toContainText('倒车')
  const compare = page.getByRole('button', { name: '对比现场', exact: true })
  await compare.click()
  await expect(page.locator('.diff-line')).toHaveText(['与内核当前模型一致'])
  await page.locator('.publish-modal').getByText('关闭').click()
  await direction.getByText('单向').click()
  await expect.poll(saved).toEqual([lane('A', 'B')])
  await expect(page.getByLabel('反转方向')).toBeVisible()
  await compare.click()
  await expect(page.locator('.diff-line')).toHaveText(['1 条现有路径的通行设置发生变化'])
  await page.locator('.publish-modal').getByText('关闭').click()
  await page.keyboard.press('Control+z')
  await expect.poll(saved).toEqual([twoWay])
  await direction.getByText('单向').click()
  await page.getByLabel('反转方向').click()
  await direction.getByText('双向').click()
  await expect.poll(saved).toEqual([{ ...lane('B', 'A'), returnPathName: 'A --- B' }])
})

test('回程名称避开已有自定义名称和其他双向路径的回程名称', async ({ page }) => {
  const other = { ...lane('C', 'D'), name: 'A --- B', returnPathName: 'B --- A' }
  const saved = await mockMap(page, [other])
  const click = await startLink(page, '双向')
  await click(0)
  await click(1)
  await expect.poll(saved).toMatchObject([other, { ...twoWay, name: 'A --- B (2)', returnPathName: 'B --- A (2)' }])
  await page.keyboard.press('Escape')
  const speed = page.locator('.pane input[type=number]')
  await speed.fill('0.425')
  await speed.press('Tab')
  await expect.poll(() => saved()[1].maxVelocity).toBe(425)
  await page.getByRole('button', { name: '高级', exact: true }).click()
  await expect(page.locator('.pane')).not.toContainText('倒车')
  await expect(speed).toHaveCount(1)
})

test('上次自动保存完成时保留正在输入的限速，失焦后保存新值', async ({ page }) => {
  const saved = await mockMap(page, [])
  const click = await startLink(page, '双向')
  let release!: () => void
  const pending = new Promise<void>((resolve) => { release = resolve })
  await page.route('**/api/maps/shop/draft', async (route) => {
    await pending
    await route.fallback()
  }, { times: 1 })
  await click(0)
  await click(1)
  await page.keyboard.press('Escape')
  await expect(page.locator('.save-state.busy')).toBeVisible()
  const speed = page.locator('.pane input[type=number]')
  await speed.fill('0.425')
  release()
  await expect(page.locator('.save-state.ok')).toBeVisible()
  expect(await speed.inputValue()).toBe('0.425')
  await speed.press('Tab')
  await expect.poll(saved).toMatchObject([{ ...twoWay, maxVelocity: 425 }])
})

test('框选点后改选一条路径，删除只移除该路径', async ({ page }) => {
  const other = lane('C', 'D')
  const saved = await mockMap(page, [twoWay, other])
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  const canvas = page.locator('.editor canvas')
  const { x, y, width, height } = (await canvas.boundingBox())!
  await page.mouse.move(x + width / 2, y + height / 2 - 40)
  await page.mouse.down()
  await page.mouse.move(x + width - 15, y + height / 2 + 40)
  await page.mouse.up()
  await expect(page.locator('.hint-bar')).toContainText('已框选 2 个点')
  const click = await laneClicker(page)
  await click(2 / 3)
  await expect(page.locator('.obj-kind')).toContainText('双向通行')
  await page.keyboard.press('Delete')
  await expect.poll(saved).toEqual([other])
})

test('有方向属性的旧路须确认后再补回程，取消不改图', async ({ page }) => {
  const laneWithDevice = { ...lane('A', 'B'), properties: [{ name: 'device:turn', value: 'left' }] }
  const saved = await mockMap(page, [laneWithDevice])
  const click = await startLink(page, '双向')
  await click(1)
  await click(0)
  await expect(page.getByText(/自定义属性和设备动作仅对 A → B/)).toBeVisible()
  await page.getByRole('button', { name: '取消', exact: true }).click()
  await expect(page.getByRole('group', { name: '通行方向' }).getByText('单向')).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('group', { name: '通行方向' }).getByText('双向').click()
  await page.getByRole('button', { name: '双向通行', exact: true }).click()
  await expect.poll(saved).toEqual([{ ...laneWithDevice, returnPathName: 'B --- A' }])
})

test('隐藏或锁定的路径无法用连线工具绕过保护', async ({ page }) => {
  const paths = [
    { ...lane('A', 'B'), layout: { layerId: 1 } }, { ...lane('B', 'C'), layout: { layerId: 2 } },
  ]
  const saved = await mockMap(page, paths, {
    layers: { current: 0, items: [{ id: 1, name: '上层', locked: true }, { id: 2, name: '下层', visible: false }] },
  })
  const click = await startLink(page, '双向')
  await click(1)
  await click(0)
  await expect(page.getByText(/显示并解锁「上层」/)).toBeVisible()
  await click(1)
  await click(2)
  await expect(page.getByText(/显示并解锁「下层」/)).toBeVisible()
  await click(2)
  await click(3)
  await expect.poll(saved).toMatchObject([...paths, { ...lane('C', 'D'), returnPathName: 'D --- C' }])
  expect(saved()[0]).toEqual(paths[0])
  expect(saved()[1]).toEqual(paths[1])
})

test('绘制包络时隐藏路径图层会暂停，重新显示后保留顶点且可以继续绘制', async ({ page }) => {
  const saved = await mockMap(page, [lane('A', 'B')])
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  await page.getByRole('button', { name: '高级', exact: true }).click()
  await page.keyboard.press('e')
  const click = await laneClicker(page)
  await click(0.5)
  const canvas = page.locator('.editor canvas')
  for (const [x, y] of [[130, 180], [160, 180], [160, 220]]) {
    await canvas.click({ position: { x, y } })
  }
  const hint = page.locator('.hint-bar')
  await expect(hint).toContainText('已放 3 个顶点')
  await page.getByRole('tab', { name: '地图设置' }).click()
  await page.getByRole('button', { name: '隐藏图层' }).click()
  await expect(hint).toContainText('显示「图层 0」后继续绘制')
  await click(1.5)
  // 暂停时，回车应操作聚焦的图层按钮，不能提交包络。
  await page.getByRole('button', { name: '显示图层' }).press('Enter')
  await expect(hint).toContainText('已放 3 个顶点')
  await page.getByRole('button', { name: '锁定图层' }).click()
  await expect(hint).toContainText('解锁「图层 0」后继续绘制')
  await page.getByRole('button', { name: '解锁图层' }).click()
  await expect(hint).toContainText('已放 3 个顶点')
  await canvas.click({ position: { x: 130, y: 220 } })
  await page.keyboard.press('Enter')
  await expect.poll(() => saved()[0].vehicleEnvelopes?.[0].vertices).toHaveLength(5)
})

test('双向路径按整条加入互斥区，删除和撤销同步还原成员', async ({ page }) => {
  await mockMap(page, [twoWay])
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 1')
  const click = await laneClicker(page)
  await page.getByRole('button', { name: '高级', exact: true }).click()
  await page.keyboard.down('Shift')
  await click(1 / 3)
  await page.keyboard.up('Shift')
  await page.getByRole('button', { name: /创建（1 条）/ }).click()
  await click(2 / 3)
  await expect(page.locator('.path-note')).toContainText('Block-0001')
  await page.keyboard.press('Delete')
  await page.getByRole('tab', { name: '地图设置' }).click()
  await expect(page.locator('.pane')).not.toContainText('Block-0001')
  await page.keyboard.press('Control+z')
  await click(1 / 3)
  await expect(page.locator('.path-note')).toContainText('Block-0001')
})
