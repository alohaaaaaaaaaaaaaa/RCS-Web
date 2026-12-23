import { expect, test, type Locator, type Page } from '@playwright/test'

// 所有 /api 请求均由浏览器拦截，模拟延迟、断线和写入失败，不操作实际内核。
const point = (name: string, x: number) => ({ name, position: { x, y: 0 }, type: 'HALT_POSITION' })
const model = {
  name: 'Mock shop',
  points: [point('P1', 0), point('P2', 3000)],
  paths: [{ name: 'Lane', srcPointName: 'P1', destPointName: 'P2', maxVelocity: 100, maxReverseVelocity: 100 }],
  locations: ['Goods out 01', 'Goods out 02'].map((name, i) => ({
    name, typeName: 'Transfer station', position: { x: i * 3000, y: 1000 }, links: [{ pointName: 'P' + (i + 1) }],
  })),
  locationTypes: [{ name: 'Transfer station', allowedOperations: ['NOP', 'Load cargo', 'Unload cargo'] }],
  vehicles: [{ name: 'AGV-01' }],
  blocks: [],
}
const vehicle = {
  name: 'AGV-01', state: 'IDLE', procState: 'IDLE', currentPosition: 'P1', integrationLevel: 'TO_BE_UTILIZED',
  precisePosition: null, orientationAngle: 0, energyLevel: 90, transportOrder: null,
}

test.beforeEach(async ({ page }) => {
  const responses: Record<string, unknown> = {
    '/api/auth/me': { username: 'tester' },
    '/api/auth/status': { mode: 'site' },
    '/api/auth/me/preferences': { editor_mode: 'simple' },
    '/api/realtime/ticket': { ticket: 'mock' },
    '/api/kernel/v1/kernel/version': { baselineVersion: '7.5.0' },
    '/api/kernel/v1/plantModel': model,
    '/api/kernel/v1/vehicles': [vehicle],
    '/api/kernel/v1/transportOrders': [],
    '/api/orders': { kernel_orders: {}, ledger_states: {}, ledger_open: [] },
    '/api/order-templates': [],
    '/api/orders/list': { items: [], counts: {}, more: false },
    '/api/orders/reconcile': { diffs: [] },
    '/api/maps/shop/versions': [],
    '/api/maps/shop/draft/publish-check': { issues: [], errors: 0, warnings: 0 },
  }
  await page.route('**/api/**', (route) => {
    const url = new URL(route.request().url())
    if (!(url.pathname in responses)) return route.fulfill({ status: 404 })
    return route.fulfill({ json: responses[url.pathname] })
  })
  await page.addInitScript(() => {
    class Stream extends EventTarget {
      onopen?: () => void
      onerror?: () => void
      closed = false
      constructor() {
        super()
        window.addEventListener('disconnect-test', () => { if (!this.closed) this.onerror?.() })
        window.addEventListener('vehicle-test', (event) => {
          if (!this.closed) this.dispatchEvent(new MessageEvent('vehicles', { data: (event as CustomEvent).detail }))
        })
        window.addEventListener('order-test', (event) => {
          if (!this.closed) this.dispatchEvent(new MessageEvent('transportOrders', { data: (event as CustomEvent).detail }))
        })
        setTimeout(() => { if (!this.closed) this.onopen?.() }, 0)
      }
      close() { this.closed = true }
    }
    Object.defineProperty(window, 'EventSource', { value: Stream })
  })
})

async function selectDestination(page: Page, name: string) {
  await page.locator('.dispatch .search').click()
  await page.getByRole('button', { name, exact: true }).click()
}

const qq = '2657856050@qq.com'
const gmail = 'pangguofeng2013@gmail.com'

async function expectCenteredEmail(dialog: Locator) {
  // 只测文字，避免把邮件图标和复制按钮算入居中区域。
  const offset = await dialog.getByRole('link').locator('span').evaluate(async (address) => {
    await document.fonts.ready
    const range = document.createRange()
    range.selectNodeContents(address)
    const text = range.getBoundingClientRect()
    const frame = address.closest('dialog')!.getBoundingClientRect()
    return Math.abs((text.left + text.right - frame.left - frame.right) / 2)
  })
  expect(offset).toBeLessThanOrEqual(1)
}

async function mockClipboard(page: Page) {
  await page.addInitScript(() => {
    document.execCommand = () => false
    Object.defineProperty(navigator, 'clipboard', {
      value: { writeText: async (text: string) => { document.body.dataset.copied = text } },
    })
  })
}

test('管理末项交流反馈中文仅显示和复制 QQ 邮箱，关闭弹窗保留派车目标', async ({ page }) => {
  await mockClipboard(page)
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  await selectDestination(page, 'Goods out 02')
  const items = page.locator('.n-menu-item-content')
  await expect(items.nth(-2)).toHaveText('用户管理')
  await expect(items.last()).toHaveText('交流反馈')
  await items.last().click()
  const dialog = page.getByRole('dialog', { name: '交流反馈' })
  await expect(dialog).toBeVisible()
  await expect(dialog).not.toContainText(gmail)
  await expect(dialog.getByRole('link')).toHaveText(qq)
  await expect(dialog.getByRole('link')).toHaveAttribute('href', 'mailto:' + qq)
  await expectCenteredEmail(dialog)
  await dialog.getByRole('button', { name: `复制邮箱地址 ${qq}` }).click()
  await expect(page.locator('body')).toHaveAttribute('data-copied', qq)
  await page.keyboard.press('/')
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await expect(page).toHaveURL(/\/monitor$/)
  await expect(page.locator('.dispatch .chosen')).toHaveText('Goods out 02')
})

test('中心控制台交流反馈随语言切换，英文仅显示和复制 Gmail', async ({ page }) => {
  await mockClipboard(page)
  await page.route('**/api/auth/status', (route) => route.fulfill({ json: { mode: 'center' } }))
  await page.route('**/api/center/overview', (route) => route.fulfill({ json: { sites: [], online: 0, total: 0 } }))
  await page.route('**/api/center/alarms?**', (route) => route.fulfill({ json: [] }))
  await page.goto('/center')
  const items = page.locator('.n-menu-item-content')
  await expect(items).toHaveText(['中心视图', '用户管理', '交流反馈'])
  await items.last().click()
  const dialog = page.getByRole('dialog', { name: '交流反馈' })
  await expect(dialog.getByRole('link')).toHaveText(qq)
  const close = dialog.getByRole('button', { name: '关闭' })
  await expect(close).not.toBeFocused()
  await expect(close).toHaveCSS('outline-style', 'none')
  await expect(close).toHaveCSS('box-shadow', 'none')
  await close.click()
  await expect(dialog).toBeHidden()
  const trigger = page.locator('.menu [aria-controls="contact-dialog"]')
  await expect(trigger).not.toBeFocused()
  await expect(trigger).toHaveCSS('outline-style', 'none')
  await page.getByRole('button', { name: 'Switch to English' }).click()
  await expect(items).toHaveText(['HQ Overview', 'Users', 'Contact & Feedback'])
  await items.last().click()
  const english = page.getByRole('dialog', { name: 'Contact & Feedback' })
  await expect(english.getByRole('link')).toHaveText(gmail)
  await expect(english).not.toContainText(qq)
  await expect(english.getByRole('link')).toHaveAttribute('href', 'mailto:' + gmail)
  await expectCenteredEmail(english)
  await page.setViewportSize({ width: 360, height: 740 })
  await expectCenteredEmail(english)
  await english.getByRole('button', { name: `Copy email address ${gmail}` }).click()
  await expect(page.locator('body')).toHaveAttribute('data-copied', gmail)
  await expect(page).toHaveURL(/\/center$/)
})

test('侧栏收起时可用键盘打开交流反馈，剪贴板不可用时选中邮箱方便手动复制', async ({ page }) => {
  await page.addInitScript(() => {
    localStorage.setItem('rcs_sider_collapsed', '1')
    Object.defineProperty(navigator, 'clipboard', { value: undefined })
    document.execCommand = () => false
  })
  await page.goto('/monitor')
  await expect(page.getByRole('button', { name: '展开侧栏' })).toBeVisible()
  const trigger = page.locator('.menu [aria-haspopup="dialog"][aria-label="交流反馈"]')
  await trigger.press('Enter')
  const dialog = page.getByRole('dialog', { name: '交流反馈' })
  await expect(dialog).toBeVisible()
  await expect(dialog.getByRole('button', { name: '关闭' })).not.toBeFocused()
  await page.keyboard.press('Tab')
  await expect(dialog.locator('button:focus-visible, a:focus-visible')).toHaveCSS('outline-style', 'solid')
  await dialog.getByRole('button', { name: `复制邮箱地址 ${qq}` }).click()
  await expect(page.getByText('请手动复制选中的邮箱地址')).toBeVisible()
  await expect.poll(() => page.evaluate(() => window.getSelection()?.toString())).toBe(qq)
  await page.keyboard.press('Escape')
  await expect(dialog).toBeHidden()
  await expect(trigger).toBeFocused()
})

test('监控订单长路线不挤占状态，卸货标签与车辆和耗时同排', async ({ page }) => {
  const stops = ['Goods in north 02', 'Transfer station 03', 'Goods out 02']
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [{
    ...vehicle, state: 'EXECUTING', procState: 'PROCESSING_ORDER', transportOrder: 'Task-01',
  }] }))
  await page.route('**/api/kernel/v1/transportOrders', (route) => route.fulfill({ json: [{
    name: 'Task-01', state: 'BEING_PROCESSED', processingVehicle: vehicle.name,
    creationTime: new Date(Date.now() - 40_000).toISOString(),
    driveOrders: stops.map((destination, i) => ({
      destination: { destination, operation: ['Load cargo', 'NOP', 'Unload cargo'][i] },
    })),
  }] }))
  await page.goto('/monitor')
  await page.getByRole('tab', { name: /订单/ }).click()
  const card = page.locator('.ocard')
  await expect(card.locator('.o-dest')).toHaveText(stops.join(' → '))
  await expect(card.locator('.ocard-top .tag')).toHaveText('执行中')
  await expect(card.locator('.ocard-top .o-op')).toHaveCount(0)
  await expect(card.locator('.ocard-meta .o-op')).toHaveText('卸货')
  await expect(card.locator('.ocard-meta .o-age')).toBeVisible()
  await expect(card.locator('.ocard-meta .o-veh')).toContainText(vehicle.name)
  expect(await card.evaluate(async (el) => {
    await document.fonts.ready
    const rect = (selector: string) => el.querySelector(selector)!.getBoundingClientRect()
    const op = rect('.o-op')
    const age = rect('.o-age')
    return rect('.o-dest').right <= rect('.tag').left && rect('.tag').right <= el.getBoundingClientRect().right
      && op.right <= age.left && op.top < age.bottom && age.top < op.bottom
  })).toBe(true)
})

for (const length_mm of [6500, undefined]) {
  test(`派车距离${length_mm ? '采用内核所选路径总长' : '兼容旧接口且不会被逆向或封锁路径覆盖'}`, async ({ page }) => {
    const lane = { ...model.paths[0], length: 5000, maxReverseVelocity: 0 }
    await page.route('**/api/kernel/v1/plantModel', (route) => route.fulfill({ json: {
      ...model,
      paths: [
        lane,
        ...(length_mm ? [{ ...lane, name: 'Parallel', length: length_mm }] : []),
        { ...lane, name: 'Return', srcPointName: 'P2', destPointName: 'P1', length: 8000 },
        { ...lane, name: 'Closed', locked: true, length: 9000 },
      ],
    } }))
    await page.route('**/api/vehicles/*/routes', (route) =>
      route.fulfill({ json: { routes: [{ points: ['P1', 'P2'], length_mm }] } }))
    await page.goto('/monitor')
    await expect(page.locator('.conn')).toHaveText('实时')
    await selectDestination(page, 'Goods out 02')
    await page.locator('.dispatch .veh').click()
    await page.locator('.veh-menu .m-item', { hasText: vehicle.name }).click()
    await expect(page.locator('.dispatch .dist')).toHaveText(length_mm ? '6.5 m' : '5.0 m')
  })
}

test('派车距离只随路线起点更新，换点等待期间保留读数，无路线时清空', async ({ page }) => {
  await page.route('**/api/kernel/v1/plantModel', (route) => route.fulfill({ json: {
    ...model,
    points: [point('P0', -8000), ...model.points],
    paths: [{ ...model.paths[0], name: 'Approach', srcPointName: 'P0', destPointName: 'P1' }, ...model.paths],
  } }))
  const sources: string[] = []
  let finish!: () => void
  const delayed = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/vehicles/*/routes', async (route) => {
    const { source } = route.request().postDataJSON()
    sources.push(source)
    if (source === 'P1') await delayed
    const points = source === 'P0' ? ['P0', 'P1', 'P2'] : ['P1', 'P2']
    return route.fulfill({ json: { routes: source === 'P2' ? [] : [{ points }] } })
  })
  const move = (currentPosition: string, x: number, name = vehicle.name) =>
    page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
      JSON.stringify({ currentObjectState: {
        ...vehicle, name, currentPosition, state: 'EXECUTING', procState: 'PROCESSING_ORDER', precisePosition: { x, y: 0 },
      } }))

  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  await move('P0', -8000)
  await selectDestination(page, 'Goods out 02')
  await page.locator('.dispatch .veh').click()
  await page.locator('.veh-menu .m-item', { hasText: vehicle.name }).click()
  const distance = page.locator('.dispatch .dist')
  await expect(distance).toHaveText('11 m')

  await move('P0', -7100)
  await move('P2', 3000, 'AGV-02')
  await move('P0', -1200)
  await move('P1', 0)
  await expect.poll(() => sources).toContain('P1')
  expect(sources).toEqual(['P0', 'P1'])
  await expect(distance).toHaveText('11 m')
  finish()
  await expect(distance).toHaveText('3.0 m')
  await move('P2', 3000)
  await expect(distance).toHaveCount(0)
  expect(sources).toEqual(['P0', 'P1', 'P2'])
})

test('换车立即清空旧距离，取消选择后不显示迟到的查路结果', async ({ page }) => {
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({
    json: [vehicle, { ...vehicle, name: 'AGV-02' }],
  }))
  let finish!: () => void
  const delayed = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/vehicles/*/routes', async (route) => {
    if (route.request().url().includes('AGV-02')) await delayed
    return route.fulfill({ json: { routes: [{ points: ['P1', 'P2'] }] } })
  })
  const pick = async (name: string) => {
    await page.locator('.dispatch .veh').click()
    await page.locator('.veh-menu .m-item', { hasText: name }).click()
  }
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  await selectDestination(page, 'Goods out 02')
  await pick('AGV-01')
  const distance = page.locator('.dispatch .dist')
  await expect(distance).toHaveText('3.0 m')
  const pending = page.waitForRequest('**/api/vehicles/AGV-02/routes')
  await pick('AGV-02')
  const request = await pending
  await expect(distance).toHaveCount(0)

  const cancelled = page.waitForEvent('requestfailed', (r) => r === request)
  await page.locator('.dispatch .clear').click()
  finish()
  await cancelled
  await expect(distance).toHaveCount(0)
})

test('窄屏派车：改变搜索、无匹配与取消使旧目标失效，键盘选择后才提交', async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 })
  const sent: string[] = []
  await page.route('**/api/orders', (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    sent.push(route.request().postDataJSON().destinations[0].locationName)
    return route.fulfill({ json: { id: '1', name: 'Order-1' } })
  })
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  const go = page.getByRole('button', { name: '派车', exact: true })
  await selectDestination(page, 'Goods out 01')
  await expect(go).toBeEnabled()
  await expect(go).toBeInViewport({ ratio: 1 })
  await expect(page.locator('.actions .icon-btn')).toBeInViewport({ ratio: 1 })
  await page.locator('.dispatch .chosen').click()
  const input = page.getByRole('textbox', { name: '目的地' })
  await input.fill('Goods out 999')
  await input.press('Enter')
  await expect(go).toBeDisabled()
  await input.press('Escape')
  await expect(go).toBeDisabled()
  expect(sent).toEqual([])
  await page.keyboard.press('/')
  await input.fill('Goods out 02')
  await expect(go).toBeDisabled()
  await input.press('Enter')
  await expect(go).toBeEnabled()
  await go.click()
  await expect.poll(() => sent).toEqual(['Goods out 02'])
})

for (const explicit of [false, true]) {
  test(`${explicit ? '指定忙车' : '自动选车'}排队时不误报已接单或执行滞留，接单后显示实际车辆`, async ({ page }) => {
    await page.clock.install()
    const order = {
      name: 'Order-queued', state: 'DISPATCHABLE', processingVehicle: null as string | null,
      intendedVehicle: explicit ? vehicle.name : null, creationTime: new Date(Date.now() - 120_000).toISOString(),
      driveOrders: [{ destination: { destination: 'Goods out 01', operation: 'NOP' } }],
      history: { entries: [] as { eventCode: string; timestamp: string }[] },
    }
    let submitted = false
    await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [
      { ...vehicle, state: 'EXECUTING', procState: 'PROCESSING_ORDER', transportOrder: 'Previous' },
    ] }))
    await page.route('**/api/kernel/v1/transportOrders', (route) => route.fulfill({ json: submitted ? [order] : [] }))
    await page.route('**/api/orders', (route) => {
      if (route.request().method() !== 'POST') return route.fallback()
      expect(route.request().postDataJSON().intendedVehicle).toBe(explicit ? vehicle.name : undefined)
      submitted = true
      return route.fulfill({ json: { ...order, id: '1', state: 'CREATED' } })
    })
    await page.goto('/monitor')
    await expect(page.locator('.conn')).toHaveText('实时')
    await selectDestination(page, 'Goods out 01')
    if (explicit) {
      await page.locator('.dispatch .veh').click()
      await page.locator('.veh-menu .m-item', { hasText: vehicle.name }).click()
    }
    await page.locator('.go').click()
    await expect(page.locator('.n-message')).toContainText(explicit ? '等待 AGV-01 接单' : '等待派车')
    const card = page.locator('.ocard')
    await expect(card.locator('.tag')).toHaveText('排队中')
    await expect(card.locator('.o-veh')).toHaveText(explicit ? '指定 AGV-01' : '等待派车')
    await expect(card.locator('.o-age')).toBeVisible()
    await expect(card.locator('.o-age.warn')).toHaveCount(0)
    await expect(card.locator('.ocard-wait')).toHaveText(explicit ? '指定车辆正在执行其他任务' : '参与调度的车辆都在执行任务')
    // 暂停 REST 校正，确保车辆名称来自 SSE 对象引用。
    await page.clock.pauseAt(new Date(Date.now() + 1000))
    order.processingVehicle = vehicle.name
    order.state = 'BEING_PROCESSED'
    // 一组仅有实时帧，没有内核历史，不能把派车前的两分钟算作执行滞留。
    if (explicit) order.history.entries.push({ eventCode: 'tcs:history:orderAssignedToVehicle', timestamp: new Date().toISOString() })
    await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
      JSON.stringify({ currentObjectState: { ...vehicle, procState: 'PROCESSING_ORDER', transportOrder: order.name } }))
    await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('order-test', { detail })),
      JSON.stringify({ currentObjectState: {
        ...order, processingVehicle: { name: vehicle.name }, intendedVehicle: explicit ? { name: vehicle.name } : null,
      } }))
    await expect(card.locator('.tag')).toHaveText('执行中')
    await expect(card.locator('.o-veh')).toHaveText(vehicle.name)
    await expect(card.locator('.ocard-wait')).toHaveCount(0)
    await expect(card.locator('.o-age.warn')).toHaveCount(0)
    // 执行阶段一直停在原地，超过阈值时仍应显示滞留。
    await page.clock.fastForward(65_000)
    await page.clock.resume()
    await page.locator('.filters .alert').click()
    await expect(card.locator('.o-age.warn')).toBeVisible()
  })
}

test('排队只补充实时车况，空闲无故障时不推测调度原因', async ({ page }) => {
  await page.clock.install()
  const order = {
    name: 'Order-queue', state: 'DISPATCHABLE', processingVehicle: null, intendedVehicle: vehicle.name,
    creationTime: new Date(Date.now() - 20_000).toISOString(),
  }
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [{ ...vehicle, paused: true }] }))
  await page.route('**/api/kernel/v1/transportOrders', (route) => route.fulfill({ json: [order] }))
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  await page.getByRole('tab', { name: /订单/ }).click()
  const card = page.locator('.ocard')
  await expect(card.locator('.tag')).toHaveText('排队中')
  await expect(card.locator('.ocard-wait')).toHaveCount(0)
  await page.clock.fastForward(45_000)
  await expect(card.locator('.ocard-wait')).toHaveText('指定车辆已暂停')
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
    JSON.stringify({ currentObjectState: vehicle }))
  await expect(card.locator('.ocard-wait')).toHaveCount(0)
  await expect(card.locator('.o-age.warn')).toHaveCount(0)
  await expect(card.locator('.tag')).toHaveText('排队中')
})

test('调度检查明确拒绝下单时保留目标，成功后以实际执行车辆为准', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('rcs_locale', 'en'))
  let attempts = 0
  await page.route('**/api/orders', (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    if (++attempts === 1) return route.fulfill({
      status: 503, json: { code: 'KERNEL_UNAVAILABLE', state: null, detail: '暂不可用', retryable: true },
    })
    return route.fulfill({ json: {
      id: '1', name: 'Order-1', state: 'DISPATCHED', processingVehicle: vehicle.name, intendedVehicle: null,
    } })
  })
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('Live')
  await selectDestination(page, 'Goods out 01')
  await page.locator('.go').click()
  await expect(page.getByText(/The order was not submitted/)).toBeVisible()
  await expect(page.locator('.dispatch .chosen')).toHaveText('Goods out 01')
  await page.locator('.go').click()
  await expect(page.getByText(/Assigned to AGV-01/)).toBeVisible()
})

test('首次快照失败后重试，断线重连先补快照再派车，保留同步期间的车辆增量', async ({ page }) => {
  let attempts = 0
  let finish!: () => void
  const delayed = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/kernel/v1/plantModel', async (route) => {
    attempts += 1
    if (attempts === 1) return route.fulfill({ status: 503 })
    if (attempts === 3) await delayed
    return route.fulfill({ json: model })
  })
  await page.goto('/monitor')
  const status = page.locator('.conn')
  await expect(status).toContainText('503')
  await expect(status).toHaveText('实时')
  expect(attempts).toBe(2)
  await selectDestination(page, 'Goods out 01')
  await page.evaluate(() => window.dispatchEvent(new Event('disconnect-test')))
  await expect.poll(() => attempts).toBe(3)
  await expect(status).not.toHaveText('实时')
  await expect(page.locator('.go')).toBeDisabled()
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
    JSON.stringify({ currentObjectState: { ...vehicle, name: 'AGV-02' } }))
  finish()
  await expect(status).toHaveText('实时')
  await expect(page.getByText('AGV-02', { exact: true }).first()).toBeVisible()
  await expect(page.locator('.go')).toBeDisabled()
})

test('建单结果不确定时刷新后重试复用原键，成功后相同目标使用新键', async ({ page }) => {
  const keys: string[] = []
  await page.route('**/api/orders', (route) => {
    if (route.request().method() !== 'POST') return route.fallback()
    keys.push(route.request().postDataJSON().idempotency_key)
    if (keys.length === 1) return route.fulfill({
      status: 502, headers: { 'X-Order-State': 'RECONCILING' }, json: { detail: 'Order-1' },
    })
    return route.fulfill({ json: { id: '1', name: 'Order-1', reused: keys.length === 2, dispatch_pending: keys.length === 3 } })
  })
  await page.goto('/monitor')
  const send = async () => {
    await expect(page.locator('.conn')).toHaveText('实时')
    await selectDestination(page, 'Goods out 01')
    await page.locator('.go').click()
  }
  await send()
  await expect(page.getByText(/建单结果待核实/)).toBeVisible()
  await page.reload()
  await send()
  await expect(page.getByText(/已确认原订单/)).toBeVisible()
  await send()
  await expect(page.getByText(/调度触发结果待确认/)).toBeVisible()
  expect(keys[0]).toBeTruthy()
  expect(keys[1]).toBe(keys[0])
  expect(keys[2]).not.toBe(keys[1])
})

for (const state of ['CONFLICT', 'FAILED', 'ROLLED_BACK', 'ACTIVE']) {
  test(`地图发布绑定预检版本并区分结果 ${state}`, async ({ page }) => {
    let submitted = false
    let published = 0
    let queries = 0
    const draft = { id: 'current', revision: 5, lock_version: 3, payload: model, editor_meta: {} }
    await page.route('**/api/maps/shop/draft', (route) => {
      if (route.request().method() === 'PUT') {
        expect(route.request().postDataJSON()).toMatchObject({ draft_id: 'current', expected_lock_version: 3 })
        return route.fulfill({ json: { ...draft, lock_version: 4 } })
      }
      return route.fulfill({ json: submitted ? { ...draft, id: 'next', revision: 6, lock_version: 0 } : draft })
    })
    await page.route('**/api/maps/shop/draft/submit', (route) => {
      expect(route.request().postDataJSON()).toEqual({ draft_id: 'current', expected_lock_version: 4 })
      if (state === 'CONFLICT') return route.fulfill({ status: 409, json: { detail: 'conflict' } })
      submitted = true
      return route.fulfill({ json: { id: 'saved', revision: 5 } })
    })
    await page.route('**/api/versions/saved/publish', (route) => {
      published++
      return route.fulfill({ json: { id: 'job', state: 'QUEUED' } })
    })
    await page.route('**/api/publishes/job', (route) => {
      if (++queries === 1 && state === 'ACTIVE') return route.fulfill({ status: 503 })
      return route.fulfill({ json: { state } })
    })
    await page.goto('/editor/shop')
    await page.getByRole('button', { name: '发布到现场', exact: true }).click()
    await page.getByRole('button', { name: '确认发布' }).click()
    if (state === 'CONFLICT') {
      await expect(page.getByText(/草稿已在别处变更/)).toBeVisible()
      expect(published).toBe(0)
      const downloaded = page.waitForEvent('download')
      await page.getByRole('button', { name: '下载本地草稿' }).click()
      expect((await downloaded).suggestedFilename()).toBe('map-shop-rev5-local.json')
    } else if (state === 'ACTIVE') {
      await expect(page.getByText(/已发布到现场（rev 5）/)).toBeVisible()
      expect(published).toBe(1)
      expect(queries).toBe(2)
    } else if (state === 'FAILED') {
      await expect(page.getByText(/现场状态待核实/)).toBeVisible()
      await expect(page.getByText(/已回滚/)).toHaveCount(0)
    } else {
      await expect(page.getByText(/已回滚/)).toBeVisible()
    }
  })
}

test('订单及运维提示内核缺失，所有异常逐单核实且无批量恢复入口', async ({ page }) => {
  const diffs = [
    { order: 'Lost-1', issue: 'ledger_open_kernel_missing' },
    { order: 'Unknown-1', issue: 'submission_unconfirmed' },
    { order: 'Unknown-2', issue: 'withdrawal_unconfirmed', action: 'verify' },
    { order: 'Unknown-3', issue: 'terminal_conflict', action: 'verify' },
  ]
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: { diffs } }))
  await page.route('**/api/orders', (route) => route.fulfill({ json: {
    ledger_open: [{ name: 'Lost-1', state: 'DISPATCHED' }, { name: 'Unknown-1', state: 'RECONCILING' }],
    kernel_orders: {}, ledger_states: {},
  } }))
  await page.goto('/orders')
  await expect(page.getByText(/4 张订单待核实/)).toBeVisible()
  await expect(page.locator('.verify-list button')).toHaveText(diffs.map((d) => d.order))
  await expect(page.getByRole('button', { name: /重新下发|全部关闭/ })).toHaveCount(0)
  await page.goto('/ops/exceptions')
  await expect(page.getByText('内核中缺失')).toBeVisible()
  await expect(page.getByText('建单待核实')).toBeVisible()
  await expect(page.locator('.all-clear')).toHaveCount(0)
})

test('车辆重同步确认说明全车队影响，取消时不下发请求', async ({ page }) => {
  let requests = 0
  await page.route('**/api/integration/vda5050/vehicles', (route) => route.fulfill({ json: {
    broker: {}, vehicles: [{ name: 'AGV-01', state: 'IDLE', current_position: null, errors: {} }],
  } }))
  await page.route('**/api/integration/vda5050/discovered', (route) => route.fulfill({ json: { vehicles: [] } }))
  await page.route('**/api/vehicles/AGV-01/resync', (route) => {
    requests++
    return route.fulfill({ json: { name: 'AGV-01', currentPosition: null } })
  })
  await page.goto('/vehicles')
  await page.locator('.vcard.clickable').click()
  const button = page.getByRole('button', { name: '重新同步位置' })
  await button.click()
  await expect(page.getByText(/影响全部车辆/)).toBeVisible()
  await page.getByRole('button', { name: '取消', exact: true }).click()
  expect(requests).toBe(0)
  await button.click()
  await page.getByRole('button', { name: '确认重新同步' }).click()
  await expect(page.getByText(/位置仍待确认/)).toBeVisible()
  expect(requests).toBe(1)
})

test('地图侧栏、发布前检查和发布确认共用路线诊断，可定位并展开受影响的库位', async ({ page }) => {
  const payload = { ...model, paths: [{ ...model.paths[0], locked: true }] }
  const draft = { id: 'current', revision: 5, lock_version: 3, payload, editor_meta: {} }
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  const warnings = [
    {
      severity: 'warning', code: 'M7', detail: 'locked', params: { path: 'Lane', n: 16, targets: 4 },
      details: [{ location: 'Goods out 01', others: ['Goods out 02'] }],
    },
    { severity: 'warning', code: 'M4', detail: 'isolated', params: { point: 'P1' } },
  ]
  const error = { severity: 'error', code: 'M1', detail: 'no exit', params: { location: 'Goods out 02', point: 'P2' } }
  let blocked = false
  await page.route('**/api/maps/shop/draft/publish-check', (route) => {
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toMatchObject({ payload: { paths: [{ name: 'Lane', locked: true }] } })
    return route.fulfill({ json: {
      issues: blocked ? [error, ...warnings] : warnings, errors: blocked ? 1 : 0, warnings: 2,
    } })
  })
  await page.goto('/editor/shop')
  const tab = page.getByRole('tab', { name: /检查/ })
  await tab.click()
  const groups = page.locator('.side .issue-category')
  await expect(groups).toHaveCount(2)
  const rows = page.locator('.side .issue-row')
  await groups.filter({ hasText: '孤立点' }).click()
  await expect(rows.filter({ hasText: 'P1' })).toContainText('没有连接路径')
  await groups.filter({ hasText: '路径锁定影响通行' }).click()
  await expect(rows).toHaveCount(1)
  const lock = rows.filter({ hasText: 'Lane' })
  await expect(lock).toContainText('16 个库位')
  await lock.click()
  await expect(page.locator('.path-ends .chip')).toHaveText(['P1', 'P2'])
  await tab.click()

  const modal = page.locator('.publish-modal')
  const confirm = modal.getByRole('button', { name: '确认发布' })
  for (const action of ['运行发布前检查', '发布到现场']) {
    await page.getByRole('button', { name: action, exact: true }).click()
    await expect(modal).toContainText('Lane')
    await expect(modal).toContainText('16 个库位')
    await expect(modal).toContainText('没有连接路径')
    const details = modal.locator('details')
    await details.locator('summary').click()
    await expect(details.getByText(/Goods out 01/).first()).toBeVisible()
    await expect(details).toContainText('Goods out 02')
    if (action === '运行发布前检查') {
      await expect(confirm).toHaveCount(0)
      await modal.getByRole('button', { name: '关闭' }).click()
    } else {
      await expect(confirm).toBeEnabled()
      await modal.getByRole('button', { name: '取消' }).click()
    }
  }
  // 发布必须复检，不能复用上次只有提醒的结果。
  blocked = true
  await page.getByRole('button', { name: '发布到现场', exact: true }).click()
  await expect(modal).toContainText('没有可驶出的路线')
  await expect(modal).toContainText('16 个库位')
  await expect(confirm).toBeDisabled()
})

test('百条地图提醒默认按类折叠，优先显示错误，展开后仍可直接查看版本历史', async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 800 })
  const points = Array.from({ length: 101 }, (_, i) => point(`Extra-${100 + i}`, 4000 + i * 100))
  const payload = { ...model, points: [...model.points, ...points] }
  const draft = { id: 'current', revision: 5, lock_version: 3, payload, editor_meta: {} }
  const issues = [
    ...points.map(({ name }) => ({ severity: 'warning', code: 'M4', detail: name, params: { point: name } })),
    { severity: 'warning', code: 'M7', detail: 'locked', params: { path: 'Lane', n: 16, targets: 4 } },
    { severity: 'warning', code: 'M8', detail: 'locks', params: { n: 2, targets: 2 } },
    { severity: 'error', code: 'M1', detail: 'no exit', params: { location: 'Goods out 01', point: 'P1' } },
  ]
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  await page.route('**/api/maps/shop/draft/publish-check', (route) =>
    route.fulfill({ json: { issues, errors: 1, warnings: 103 } }))
  await page.goto('/editor/shop')
  await page.getByRole('tab', { name: /检查/ }).click()
  const groups = page.locator('.side .issue-category')
  const rows = page.locator('.side .issue-row')
  const isolated = groups.filter({ hasText: '孤立点' })
  await expect(groups).toHaveCount(3)
  await expect(groups.first()).toContainText('停靠点没有出口')
  await expect(groups.filter({ hasText: '路径锁定影响通行' })).toContainText('2')
  await expect(isolated).toContainText('101')
  await expect(rows).toHaveCount(0)
  await expect(isolated).toHaveAttribute('aria-expanded', 'false')
  await isolated.press('Enter')
  await expect(isolated).toHaveAttribute('aria-expanded', 'true')
  await expect(rows).toHaveCount(101)
  await expect(page.getByRole('button', { name: '运行发布前检查' })).toBeInViewport({ ratio: 1 })
  await expect(page.getByText('版本历史', { exact: true })).toBeInViewport({ ratio: 1 })
  await isolated.press('Space')
  await expect(isolated).toHaveAttribute('aria-expanded', 'false')
  await expect(rows).toHaveCount(0)
  await isolated.click()
  await rows.filter({ hasText: 'Extra-200' }).click()
  await expect(page.locator('.side .obj-title h3')).toHaveText('Extra-200')
})

test('地图编辑后自动复检，迟到的旧结果不能覆盖新草稿的提醒', async ({ page }) => {
  const draft = { id: 'current', revision: 5, lock_version: 3, payload: model, editor_meta: {} }
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  // 模拟旧请求已发出且无法撤回，检查视图仍须丢弃迟到的结果。
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window)
    window.fetch = (input, init) => fetch(input,
      String(input).endsWith('/publish-check') ? { ...init, signal: null } : init)
  })
  let finish!: () => void
  const delayed = new Promise<void>((resolve) => { finish = resolve })
  const url = '**/api/maps/shop/draft/publish-check'
  await page.route(url, async (route) => {
    const points = route.request().postDataJSON().payload.points
    if (points.length === 2) {
      await delayed
      return route.fulfill({ json: { issues: [], errors: 0, warnings: 0 } })
    }
    const issue = { severity: 'warning', code: 'M4', detail: 'isolated', params: { point: points[2].name } }
    return route.fulfill({ json: { issues: [issue], errors: 0, warnings: 1 } })
  })
  const pending = page.waitForRequest(url)
  await page.goto('/editor/shop')
  const tab = page.getByRole('tab', { name: /检查/ })
  await tab.click()
  const original = await pending
  await page.keyboard.press('p')
  await page.locator('.editor canvas').click()
  await tab.click()
  await page.locator('.side .issue-category', { hasText: '孤立点' }).click()
  const rows = page.locator('.side .issue-row')
  await expect(rows).toContainText('Point-0003')
  const lateResponse = page.waitForResponse((response) => response.request() === original)
  finish()
  await (await lateResponse).finished()
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
  await expect(rows).toContainText('Point-0003')
  await rows.click()
  await expect(page.locator('.side .obj-title h3')).toHaveText('Point-0003')
})

test('现场离线仍可检查草稿，问题定位保护锁定的图层', async ({ page }) => {
  const draft = {
    id: 'current', revision: 5, lock_version: 3, payload: model,
    editor_meta: { layers: { items: [{ id: 0, locked: true }] } },
  }
  const issue = { severity: 'warning', code: 'M4', detail: 'isolated', params: { point: 'P1' } }
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  await page.route('**/api/maps/shop/draft/publish-check', (route) =>
    route.fulfill({ json: { issues: [issue], errors: 0, warnings: 1 } }))
  await page.route('**/api/kernel/v1/plantModel', (route) => route.fulfill({ status: 503 }))
  await page.goto('/editor/shop')
  await page.getByRole('tab', { name: /检查/ }).click()
  await page.locator('.side .issue-category', { hasText: '孤立点' }).click()
  await page.locator('.side .issue-row').click()
  await expect(page.getByText(/显示并解锁/)).toBeVisible()
  await expect(page.locator('.side .obj-title')).toHaveCount(0)
  await page.getByRole('button', { name: '运行发布前检查' }).click()
  await expect(page.locator('.publish-modal')).toContainText('暂时无法对比现场地图')
  await expect(page.locator('.publish-modal')).toContainText('P1 没有连接路径')
  await page.getByRole('button', { name: '关闭', exact: true }).click()
  await page.getByRole('button', { name: '发布到现场', exact: true }).click()
  await expect(page.getByText(/对比失败/)).toBeVisible()
  await expect(page.getByRole('button', { name: '确认发布' })).toHaveCount(0)
})

test('预检接口失败时不能跳过检查，不能生成版本', async ({ page }) => {
  const draft = { id: 'current', revision: 5, lock_version: 3, payload: model, editor_meta: {} }
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  await page.route('**/api/maps/shop/draft/publish-check', (route) => route.fulfill({ status: 503 }))
  let submits = 0
  await page.route('**/api/maps/shop/draft/submit', (route) => {
    submits++
    return route.abort()
  })
  await page.goto('/editor/shop')
  await page.getByRole('button', { name: '发布到现场', exact: true }).click()
  await expect(page.getByText(/对比失败/)).toBeVisible()
  await expect(page.getByRole('button', { name: '确认发布' })).toHaveCount(0)
  expect(submits).toBe(0)
})

test('历史订单翻页带上同一时间下的末条订单名称', async ({ page }) => {
  const created = '2026-12-20T20:00:00+08:00'
  const row = { created_at: created, destinations: [], kind: 'manual', state: 'FINISHED' }
  await page.route('**/api/orders/list?**', (route) => {
    const query = new URL(route.request().url()).searchParams
    const second = query.has('before')
    if (second) {
      expect(query.get('before')).toEqual(created)
      expect(query.get('before_name')).toEqual('Order-B')
    }
    return route.fulfill({ json: {
      items: [{ ...row, name: second ? 'Order-A' : 'Order-B' }], counts: {}, more: !second,
    } })
  })
  await page.goto('/orders')
  await page.locator('.load-more').click()
  await expect(page.locator('.trow')).toHaveCount(2)
  await expect(page.locator('.trow').last()).toContainText('Order-A')
})

test('过期访问凭据可续期，主动退出遇断网也不能在共享终端刷新后恢复', async ({ page }) => {
  let me = 0
  let refresh = 0
  await page.route('**/api/auth/me', (route) => ++me === 1
    ? route.fulfill({ status: 401 }) : route.fulfill({ json: { username: 'tester' } }))
  await page.route('**/api/auth/refresh', (route) => {
    refresh++
    return route.fulfill({ json: {} })
  })
  await page.route('**/api/auth/logout', (route) => route.abort('internetdisconnected'))
  await page.route('**/api/auth/login', (route) => route.fulfill({ json: {} }))
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  expect([me, refresh]).toEqual([2, 1])
  await page.getByRole('button', { name: '退出', exact: true }).click()
  await expect(page.getByText(/服务器尚未确认注销/)).toBeVisible()
  await page.reload()
  await expect(page.getByText(/服务器尚未确认注销/)).toBeVisible()
  await expect(page.locator('.conn')).toHaveCount(0)
  expect([me, refresh]).toEqual([2, 1])
  await page.locator('input[autocomplete=current-password]').fill('test-password')
  await page.locator('form button[type=submit]').click()
  await expect(page.locator('.conn')).toHaveText('实时')
  await page.reload()
  await expect(page.locator('.conn')).toHaveText('实时')
  expect([me, refresh]).toEqual([3, 1])
})

test('并发 401 只续期一次，实时票据权限不足时停止重试', async ({ page }) => {
  let refresh = 0
  let attempts = 0
  for (const path of ['vehicles', 'transportOrders', 'plantModel']) {
    let first = true
    await page.route('**/api/kernel/v1/' + path, (route) => {
      if (!first) return route.fallback()
      first = false
      return route.fulfill({ status: 401 })
    })
  }
  await page.route('**/api/auth/refresh', (route) => {
    refresh++
    return route.fulfill({ json: {} })
  })
  await page.goto('/monitor')
  await expect(page.locator('.conn')).toHaveText('实时')
  expect(refresh).toBe(1)
  await page.route('**/api/realtime/ticket', (route) => {
    attempts++
    return route.fulfill({ status: 403, json: { detail: { message: '缺少车辆读取权限' } } })
  })
  await page.reload()
  await expect(page.locator('.conn')).toContainText('缺少车辆读取权限')
  await page.waitForTimeout(2200)
  expect(attempts).toBe(1)
})

test('快照超时后禁用派车并断开旧连接', async ({ page }) => {
  await page.clock.install()
  const requested = page.waitForRequest('**/api/kernel/v1/vehicles')
  let finish!: () => void
  const slow = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/kernel/v1/vehicles', async (route) => {
    await slow
    return route.fulfill({ json: [vehicle] })
  })
  await page.goto('/monitor')
  await requested
  await page.clock.fastForward(16000)
  await expect(page.locator('.conn')).toContainText('请求超时')
  await expect(page.locator('.go')).toBeDisabled()
  finish()
  await expect(page.locator('.conn')).toHaveText('实时')
})

test('撤单时内核先报 FAILED，监控等待账本独立确认并停止补读', async ({ page }) => {
  await page.clock.install()
  const order = {
    name: 'Order-1', state: 'BEING_PROCESSED', processingVehicle: vehicle.name, driveOrders: [],
    creationTime: new Date(Date.now() - 90_000).toISOString(),
    history: { entries: [{ eventCode: 'tcs:history:orderAssignedToVehicle', timestamp: new Date(Date.now() - 85_000).toISOString() }] },
  }
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [] }))
  let ledger = 'DISPATCHED'
  let reads = 0
  await page.route('**/api/kernel/v1/transportOrders', (route) => route.fulfill({ json: [order] }))
  await page.route('**/api/orders', (route) => {
    reads++
    return route.fulfill({ json: { ledger_states: { [order.name]: ledger } } })
  })
  let finish!: () => void
  const slow = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/orders/Order-1/withdraw', async (route) => {
    await slow
    ledger = 'WITHDRAWING'
    return route.fulfill({ json: { ok: true, pending: true, state: ledger } })
  })
  await page.goto('/monitor')
  await page.getByRole('tab', { name: /订单/ }).click()
  await page.locator('.filters button', { hasText: '异常' }).click()
  await page.getByRole('button', { name: '撤销任务' }).click()
  const sent = page.waitForRequest('**/api/orders/Order-1/withdraw')
  await page.locator('.n-dialog').getByRole('button', { name: '撤销订单' }).click()
  await sent
  order.state = 'FAILED'
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('order-test', { detail })),
    JSON.stringify({ currentObjectState: order }))
  await expect(page.locator('.ocard .tag')).toHaveText('撤单待确认')
  const refresh = page.waitForResponse('**/api/orders')
  finish()
  await expect(page.locator('.n-dialog')).toBeHidden()
  await refresh
  await expect(page.locator('.ocard .tag')).toHaveText('撤单待确认')
  ledger = 'WITHDRAWN'
  await page.clock.fastForward(5500)
  await page.locator('.filters button', { hasText: '已撤单' }).click()
  await expect(page.locator('.ocard .tag')).toHaveText('已撤单')
  const settled = reads
  await page.clock.fastForward(10000)
  expect(reads).toBe(settled)
})

test('撤单回读暂时失败仍跟踪待确认订单，真实故障保留失败', async ({ page }) => {
  await page.clock.install()
  const order = { name: 'Order-1', state: 'BEING_PROCESSED', processingVehicle: vehicle.name, driveOrders: [] }
  let reads = 0
  await page.route('**/api/kernel/v1/transportOrders', (route) => route.fulfill({ json: [order] }))
  await page.route('**/api/orders', (route) => {
    if (++reads === 2) return route.fulfill({ status: 503 })
    return route.fulfill({ json: { ledger_states: { [order.name]: reads > 2 ? 'FAILED' : 'DISPATCHED' } } })
  })
  await page.route('**/api/orders/Order-1/withdraw', (route) =>
    route.fulfill({ json: { ok: true, pending: true, state: 'WITHDRAWING' } }))
  await page.goto('/monitor')
  await page.getByRole('tab', { name: /订单/ }).click()
  await page.getByRole('button', { name: '撤销任务' }).click()
  await page.locator('.n-dialog').getByRole('button', { name: '撤销订单' }).click()
  await page.locator('.filters button', { hasText: '异常' }).click()
  await expect(page.locator('.ocard .tag')).toHaveText('撤单待确认')
  order.state = 'FAILED'
  await page.clock.fastForward(5500)
  await expect(page.locator('.ocard .tag')).toHaveText('失败')
  await expect(page.locator('.ocard-hint')).toHaveText('执行失败')
})

test('撤单完成触发的车辆补读不能覆盖更晚到达的实时位置', async ({ page }) => {
  let attempts = 0
  let finish!: () => void
  const slow = new Promise<void>((resolve) => { finish = resolve })
  await page.route('**/api/kernel/v1/vehicles', async (route) => {
    if (++attempts === 2) await slow
    return route.fulfill({ json: [vehicle] })
  })
  await page.goto('/monitor')
  await expect(page.locator('.vrow')).toContainText('P1')
  await page.evaluate(() => window.dispatchEvent(new CustomEvent('order-test', {
    detail: JSON.stringify({ currentObjectState: { name: 'Order-1', state: 'WITHDRAWN', driveOrders: [] } }),
  })))
  await expect.poll(() => attempts).toBe(2)
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
    JSON.stringify({ currentObjectState: { ...vehicle, currentPosition: 'P2' } }))
  await expect(page.locator('.vrow')).toContainText('P2')
  const response = page.waitForResponse('**/api/kernel/v1/vehicles')
  finish()
  await (await response).finished()
  await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => requestAnimationFrame(() => resolve()))))
  await expect(page.locator('.vrow')).toContainText('P2')
})

const orderRow = {
  name: 'Order-1', state: 'DISPATCHED', vehicle: vehicle.name, kind: 'manual',
  destinations: [{ location: 'Goods out 01', operation: 'NOP' }], created_at: '2026-12-20T20:00:00+08:00',
}

test('常用任务从排队到执行再到完成，详情和列表同步，终态后停止轮询', async ({ page }) => {
  await page.clock.install()
  let detailReads = 0
  const row = { ...orderRow, vehicle: null as string | null, state: 'DISPATCHABLE', intended_vehicle: null }
  let submitted = false
  await page.route('**/api/order-templates', (route) => route.fulfill({ json: [{
    id: 'temp-1', name: '补货', payload: { destinations: [{ locationName: 'Goods out 01', operation: 'NOP' }] },
  }] }))
  await page.route('**/api/orders', (route) => {
    submitted = true
    return route.fulfill({ json: { name: row.name, id: '1', state: 'CREATED', intendedVehicle: null } })
  })
  await page.route('**/api/orders/list?**', (route) =>
    route.fulfill({ json: { items: submitted ? [row] : [], counts: {}, more: false } }))
  await page.route('**/api/orders/Order-1/detail', (route) => {
    detailReads++
    return route.fulfill({ json: { ...row, in_kernel: true, events: [] } })
  })
  await page.goto('/orders')
  await page.getByRole('button', { name: '下发', exact: true }).click()
  await expect(page.getByText('已提交「补货」 · 等待派车')).toBeVisible()
  await page.locator('.trow').click()
  await expect(page.locator('.dd-veh')).toHaveText('等待派车')
  row.vehicle = 'AGV-02'
  row.state = 'DISPATCHED'
  await page.clock.fastForward(5500)
  await expect(page.locator('.c-veh')).toHaveText('AGV-02')
  await expect(page.locator('.dd-veh')).toHaveText('AGV-02')
  await expect(page.locator('.d-state')).toHaveText('执行中')
  row.state = 'FINISHED'
  await page.clock.fastForward(5500)
  await expect(page.locator('.d-state')).toHaveText('已完成')
  await expect(page.locator('.c-state')).toHaveText('已完成')
  const settled = detailReads
  await page.clock.fastForward(10000)
  expect(detailReads).toBe(settled)
})

test('执行后内核丢单保留执行车号，禁止重发，无权限或无版本时不能核销', async ({ page }) => {
  const row = {
    ...orderRow, state: 'LOST', execution_unconfirmed: true, intended_vehicle: null,
    can_recover: true, recovery_token: 'v1', replay_allowed: true,
  }
  await page.route('**/api/orders/list?**', (route) =>
    route.fulfill({ json: { items: [row], counts: {}, more: false } }))
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: {
    diffs: [{ order: row.name, issue: 'execution_unconfirmed', action: 'verify' }],
  } }))
  await page.route('**/api/orders/Order-1/detail', (route) =>
    route.fulfill({ json: { ...row, in_kernel: false, events: [] } }))
  await page.goto('/orders')
  await page.locator('.verify-list button').click()
  await expect(page.locator('.dd-veh')).toHaveText(vehicle.name)
  await expect(page.locator('.confirm-result')).toBeVisible()
  await expect(page.locator('option[value="REPLAY"]')).toHaveCount(0)
  row.execution_unconfirmed = false
  row.can_recover = false
  await page.locator('.trow').click()
  await expect(page.locator('.detail .recover')).toBeVisible()
  await expect(page.locator('.confirm-result')).toHaveCount(0)
  row.can_recover = true
  row.recovery_token = ''
  await page.locator('.trow').click()
  await expect(page.locator('.detail .recover')).toBeVisible()
  await expect(page.locator('.confirm-result')).toHaveCount(0)
})

test('单笔重发绑定核实依据和版本，被拒绝后先刷新再核实，绝不自动重试', async ({ page }) => {
  const row = {
    ...orderRow, state: 'LOST', vehicle: null, in_kernel: false, events: [],
    can_recover: true, recovery_token: 'v1', replay_allowed: true,
  }
  const requests: unknown[] = []
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: {
    diffs: row.in_kernel ? [] : [
      { order: row.name, action: 'verify', issue: 'ledger_open_kernel_missing', recovery_token: row.recovery_token },
      { order: 'Lost-2', action: 'verify', issue: 'ledger_open_kernel_missing' },
    ],
  } }))
  await page.route('**/api/orders/Order-1/detail', (route) => route.fulfill({ json: row }))
  await page.route('**/api/orders/reconcile/apply', (route) => {
    requests.push(route.request().postDataJSON())
    if (requests.length === 1) {
      row.recovery_token = 'v2'
      return route.fulfill({ json: { failed_count: 1, replayed_count: 0 } })
    }
    row.in_kernel = true
    row.state = 'DISPATCHABLE'
    return route.fulfill({ json: { failed_count: 0, replayed_count: 1, dispatch_pending: true } })
  })
  await page.goto('/orders')
  await page.locator('.verify-list button', { hasText: row.name }).click()
  const form = page.locator('.confirm-result')
  const submit = async (reason: string) => {
    await form.locator('select').selectOption('REPLAY')
    await expect(form.locator('button')).toBeDisabled()
    await form.locator('textarea').fill(' ' + reason + ' ')
    await form.locator('button').click()
    const dialog = page.locator('.n-dialog')
    await expect(dialog).toContainText('从第一步开始')
    await expect(dialog).toContainText(row.name)
    await expect(dialog).toContainText(reason)
    await expect(dialog).not.toContainText('Lost-2')
    await dialog.getByRole('button', { name: '已核对，确认重发' }).click()
    await expect(dialog).toBeHidden()
  }
  await submit('已核实未执行')
  await expect(page.getByText(/操作未获确认/)).toBeVisible()
  await expect(form.locator('select')).toHaveValue('')
  await expect(form.locator('textarea')).toHaveValue('')
  expect(requests).toEqual([{ orders: [row.name], action: 'replay', reason: '已核实未执行', recovery_tokens: { [row.name]: 'v1' } }])
  await submit('重新核对现场及单据')
  await expect(page.locator('.detail .d-state')).toHaveText('排队中')
  await expect(page.getByText(/调度触发结果待确认/)).toBeVisible()
  await expect(form).toHaveCount(0)
  expect(requests).toHaveLength(2)
  expect(requests[1]).toEqual({ orders: [row.name], action: 'replay', reason: '重新核对现场及单据', recovery_tokens: { [row.name]: 'v2' } })
})

test('重发确认框打开期间收到执行证据，旧确认不能发起任何操作', async ({ page }) => {
  await page.clock.install()
  let executed = false
  let writes = 0
  await page.route('**/api/orders/**', (route) => {
    if (route.request().method() !== 'GET' && !route.request().url().endsWith('/reconcile')) writes++
    return route.fallback()
  })
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: {
    diffs: [{ order: orderRow.name, action: 'verify', issue: executed ? 'execution_unconfirmed' : 'ledger_open_kernel_missing' }],
  } }))
  await page.route('**/api/orders/Order-1/detail', (route) => route.fulfill({ json: {
    ...orderRow, state: 'LOST', in_kernel: false, vehicle: null, recovery_token: 'v1', can_recover: true,
    replay_allowed: true, events: [{ type: 'replay_requested', kernel_state: 'MANUAL', at: orderRow.created_at }],
  } }))
  await page.goto('/orders')
  await page.locator('.verify-list button').click()
  await expect(page.locator('.timeline')).toContainText('申请重新下发')
  const form = page.locator('.confirm-result')
  await form.locator('select').selectOption('REPLAY')
  await form.locator('textarea').fill('现场称没有执行')
  await form.locator('button').click()
  await expect(page.locator('.n-dialog')).toBeVisible()
  executed = true
  await page.clock.fastForward(5500)
  await expect(form).toContainText('无法确认订单仍可重发')
  await page.getByRole('button', { name: '已核对，确认重发' }).click()
  await expect(page.getByText(/操作未获确认/)).toBeVisible()
  await expect(form.locator('button')).toBeDisabled()
  expect(writes).toBe(0)
})

test('执行车辆冲突显示全部车号且只可核销，409 后重新读取订单', async ({ page }) => {
  const row = {
    ...orderRow, state: 'LOST', in_kernel: false, events: [], vehicle_conflict: true,
    conflicting_vehicles: [vehicle.name, 'AGV-02'], recovery_token: 'old', can_recover: true, replay_allowed: true,
  }
  await page.route('**/api/orders/list?**', (route) => route.fulfill({ json: { items: [row], counts: {}, more: false } }))
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: {
    diffs: row.in_kernel ? [] : [{ order: row.name, action: 'verify', issue: 'execution_unconfirmed' }],
  } }))
  await page.route('**/api/orders/Order-1/detail', (route) => route.fulfill({ json: row }))
  await page.route('**/api/orders/Order-1/confirm-result', (route) => {
    expect(route.request().postDataJSON()).toEqual({ state: 'FINISHED', reason: '逐一核对过两辆车', recovery_token: 'old' })
    row.in_kernel = true
    row.state = 'DISPATCHED'
    return route.fulfill({ status: 409, json: { detail: '内核仍有该订单' } })
  })
  await page.goto('/orders')
  await expect(page.locator('.c-veh')).toHaveText('AGV-01 / AGV-02')
  await page.locator('.trow').click()
  await expect(page.locator('.dd-veh')).toHaveText('AGV-01 / AGV-02')
  const form = page.locator('.confirm-result')
  await expect(form).toContainText('逐一核对 AGV-01 / AGV-02')
  await expect(form.locator('option[value="REPLAY"]')).toHaveCount(0)
  await form.locator('select').selectOption('FINISHED')
  await form.locator('textarea').fill('逐一核对过两辆车')
  await form.locator('button').click()
  await expect(page.locator('.n-dialog')).toContainText('逐一核对 AGV-01 / AGV-02')
  await page.getByRole('button', { name: '已核实，确认核销' }).click()
  await expect(page.getByText(/内核仍有该订单/)).toBeVisible()
  await expect(page.locator('.detail .d-state')).toHaveText('执行中')
  await expect(form).toHaveCount(0)
})

test('详情包含待核实和缺失状态，迟到的轮询与手动刷新均不覆盖核实草稿', async ({ page }) => {
  await page.clock.install()
  let release!: () => void
  const wait = new Promise<void>((resolve) => { release = resolve })
  let reads = 0
  const row = { ...orderRow, state: 'RECONCILING', in_kernel: false, events: [], can_recover: true, recovery_token: 'v1' }
  await page.route('**/api/orders/list?**', (route) => route.fulfill({ json: { items: [row], counts: {}, more: false } }))
  await page.route('**/api/orders/Order-1/detail', async (route) => {
    if (++reads === 3) await wait
    return route.fulfill({ json: row })
  })
  await page.goto('/orders')
  await page.locator('.trow').click()
  await expect(page.locator('.d-state')).toHaveText('建单待核实')
  row.state = 'LOST'
  await page.clock.fastForward(5500)
  await expect(page.locator('.d-state')).toHaveText('内核中缺失')
  await page.locator('.page-head .icon-btn').click()
  await expect.poll(() => reads).toBe(3)
  const form = page.locator('.confirm-result')
  await form.locator('select').selectOption('FINISHED')
  await form.locator('textarea').fill('核对中')
  row.state = 'FINISHED'
  row.recovery_token = ''
  const pending = page.waitForResponse('**/api/orders/Order-1/detail')
  release()
  await (await pending).finished()
  await page.clock.fastForward(5500)
  await page.locator('.page-head .icon-btn').click()
  await page.locator('.trow').click()
  await expect(form.locator('select')).toHaveValue('FINISHED')
  await expect(form.locator('textarea')).toHaveValue('核对中')
  expect(reads).toBe(3)
  await page.locator('.d-bar button').click()
  await page.locator('.trow').click()
  await expect(page.locator('.d-state')).toHaveText('已完成')
})

test('撤单待确认须核对实物并填写依据才能核销，内核仍有订单时无核销入口', async ({ page }) => {
  let state = orderRow.state
  let inKernel = true
  const confirmed: unknown[] = []
  await page.route('**/api/orders/list?**', (route) =>
    route.fulfill({ json: { items: [{ ...orderRow, state }], counts: {}, more: false } }))
  await page.route('**/api/orders/Order-1/detail', (route) =>
    route.fulfill({ json: { ...orderRow, state, in_kernel: inKernel, can_recover: true, recovery_token: 'v1', events: [] } }))
  await page.route('**/api/orders/Order-1/withdraw', (route) => {
    state = 'WITHDRAWING'
    return route.fulfill({ json: { ok: true, state, pending: true } })
  })
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: {
    diffs: state === 'WITHDRAWING' ? [{ order: orderRow.name, issue: 'withdrawal_unconfirmed', action: 'verify' }] : [],
  } }))
  await page.route('**/api/orders/Order-1/confirm-result', (route) => {
    confirmed.push(route.request().postDataJSON())
    state = 'WITHDRAWN'
    return route.fulfill({ json: { state, order: orderRow.name } })
  })
  await page.goto('/orders')
  await page.locator('.trow').click()
  await page.locator('.detail .danger').click()
  await expect(page.getByText(/车辆可能继续行驶/)).toBeVisible()
  await page.locator('.n-dialog').getByRole('button', { name: '撤销订单' }).click()
  await expect(page.locator('.detail .d-state')).toHaveText('撤单待确认')
  await expect(page.locator('.detail .recover')).toContainText('请核对调度内核与现场状态')
  await expect(page.locator('.confirm-result')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '重新下发' })).toHaveCount(0)
  inKernel = false
  await page.locator('.verify-list button').click()
  const form = page.locator('.confirm-result')
  await expect(form).toContainText('核对实物')
  await form.locator('select').selectOption('WITHDRAWN')
  await form.locator('textarea').fill('  ')
  await expect(form.locator('button')).toBeDisabled()
  await form.locator('textarea').fill('已核对现场和业务单据')
  await form.locator('button').click()
  await page.getByRole('button', { name: '已核实，确认核销' }).click()
  await expect(page.locator('.trow')).toContainText('已撤单')
  expect(confirmed).toEqual([{ state: 'WITHDRAWN', reason: '已核对现场和业务单据', recovery_token: 'v1' }])
})

test('关闭订单详情取消在途请求，慢响应不会重新打开侧栏', async ({ page }) => {
  let finish!: () => void
  const slow = new Promise<void>((resolve) => { finish = resolve })
  let details = 0
  await page.addInitScript(() => {
    const fetch = window.fetch.bind(window)
    window.fetch = (input, init) => {
      if (String(input).endsWith('/detail')) {
        init?.signal?.addEventListener('abort', () => { document.body.dataset.detailAborted = 'yes' })
      }
      return fetch(input, init)
    }
  })
  await page.route('**/api/orders/list?**', (route) => route.fulfill({ json: {
    items: [orderRow], counts: {}, more: false,
  } }))
  await page.route('**/api/orders/Order-1/detail', async (route) => {
    if (++details === 2) await slow
    return route.fulfill({ json: { ...orderRow, in_kernel: true, events: [] } })
  })
  await page.goto('/orders')
  await page.locator('.trow').click()
  await expect(page.locator('.d-bar')).toBeVisible()
  await page.locator('.trow').click()
  await expect.poll(() => details).toBe(2)
  await page.locator('.d-bar button').click()
  await expect(page.locator('body')).toHaveAttribute('data-detail-aborted', 'yes')
  finish()
  await expect(page.locator('.d-bar')).toHaveCount(0)
})

test('简单模式隐藏点、路径和库位的图层选择，切换模式保留图层和路径设置', async ({ page }) => {
  const layout = { layerId: 2 }
  const payload = {
    ...model,
    points: model.points.map((p) => ({ ...p, layout })),
    paths: model.paths.map((p) => ({ ...p, layout })),
    locations: model.locations.map((l) => ({ ...l, layout })),
  }
  const writes: string[] = []
  await page.route('**/api/maps/shop/draft', (route) => {
    if (route.request().method() === 'PUT') writes.push(route.request().url())
    return route.fulfill({ json: { id: 'current', revision: 5, lock_version: 3, payload, editor_meta: {} } })
  })
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 5')
  const canvas = page.locator('.editor canvas')
  const position = await canvas.evaluate(({ clientWidth: w, clientHeight: h }) => ({
    x: w / 2, y: h / 2 - 4 + 500 * Math.min((w - 144) / 3000, (h - 136) / 1000),
  }))
  await canvas.click({ position })
  const layer = page.locator('.side .field').filter({ has: page.getByText('图层', { exact: true }) })
  const toggleModes = async () => {
    await expect(layer).toHaveCount(0)
    await page.getByRole('button', { name: '高级', exact: true }).click()
    await expect(layer).toContainText('图层 2（5）')
    await page.getByRole('button', { name: '简单', exact: true }).click()
    await expect(layer).toHaveCount(0)
  }
  await expect(page.getByText('前进限速', { exact: false })).toBeVisible()
  await expect(page.getByText('倒车限速', { exact: false })).toBeVisible()
  await expect(page.getByText('封锁路径', { exact: true })).toBeVisible()
  await toggleModes()
  await page.locator('.path-ends .chip').first().click()
  await expect(page.locator('.side .obj-title h3')).toHaveText('P1')
  await toggleModes()
  await page.locator('.side .chips .chip').first().click()
  await expect(page.getByLabel('库位名称')).toHaveValue('Goods out 01')
  await toggleModes()
  expect(writes).toEqual([])
})

test('编辑器同一帧合并多次悬停，允许仅逆行并阻止双向零速', async ({ page }) => {
  const speeds: number[] = []
  await page.route('**/api/maps/shop/draft', (route) => {
    if (route.request().method() === 'PUT') speeds.push(route.request().postDataJSON().payload.paths[0].maxVelocity)
    return route.fulfill({ json: { id: 'current', revision: 5, lock_version: 3, payload: model, editor_meta: {} } })
  })
  await page.goto('/editor/shop')
  await expect(page.locator('.map-context-rev')).toHaveText('rev 5')
  const canvas = page.locator('.editor canvas')
  const result = await canvas.evaluate(async (element: HTMLCanvasElement) => {
    const nextFrame = () => new Promise<void>((resolve) => requestAnimationFrame(() => resolve()))
    await nextFrame()
    const ctx = element.getContext('2d')!
    const original = ctx.clearRect.bind(ctx)
    let count = 0
    ctx.clearRect = (...args) => { count++; original(...args) }
    const rect = element.getBoundingClientRect()
    const x = element.width / devicePixelRatio / 2
    const h = element.height / devicePixelRatio
    const scale = Math.min((x * 2 - 144) / 3000, (h - 136) / 1000)
    const y = h / 2 - 4 + scale * 500
    for (let i = 0; i < 200; i++) {
      element.dispatchEvent(new MouseEvent('mousemove', { clientX: rect.left + x + (i % 2), clientY: rect.top + y }))
    }
    await nextFrame()
    ctx.clearRect = original
    return { count, x, y }
  })
  expect(result.count).toBe(1)
  await canvas.click({ position: { x: result.x, y: result.y } })
  const fields = page.locator('.editor input[type=number][step="0.001"]')
  const speed = fields.first()
  await expect(speed).toHaveValue('0.10')
  await speed.fill('')
  await speed.blur()
  await expect(speed).toHaveValue('0.10')
  await speed.fill('0')
  await speed.blur()
  await expect.poll(() => speeds).toEqual([0])
  await fields.last().fill('0')
  await fields.last().blur()
  await expect(fields.last()).toHaveValue('0.10')
  await speed.fill('0.25')
  await speed.blur()
  await expect.poll(() => speeds).toEqual([0, 250])
})

test('共享终端跨标签页退出会关闭未确认的操作对话框', async ({ page, context }) => {
  await page.route('**/api/orders/list?**', (route) => route.fulfill({ json: { items: [orderRow], counts: {}, more: false } }))
  await page.route('**/api/orders/Order-1/detail', (route) => route.fulfill({ json: { ...orderRow, in_kernel: true, events: [] } }))
  await page.goto('/orders')
  await page.locator('.trow').click()
  await page.locator('.detail .danger').click()
  await expect(page.locator('.n-dialog')).toBeVisible()
  const other = await context.newPage()
  await other.route('**/api/**', (route) => {
    const responses: Record<string, unknown> = {
      '/api/auth/me': { username: 'tester' },
      '/api/auth/status': { mode: 'site', initialized: true },
      '/api/auth/logout': { ok: true },
      '/api/audit': [],
    }
    const path = new URL(route.request().url()).pathname
    return path in responses ? route.fulfill({ json: responses[path] }) : route.fulfill({ status: 404 })
  })
  await other.goto('/audit')
  await other.getByRole('button', { name: '退出', exact: true }).click()
  await expect(page.locator('.gate')).toBeVisible()
  await expect(page.locator('.n-dialog')).toHaveCount(0)
  await page.reload()
  await expect(page.locator('.gate')).toBeVisible()
  await expect(page.getByText(/服务器尚未确认注销/)).toHaveCount(0)
})

test('首次初始化令牌必填，接口返回结构化错误时保留初始化表单', async ({ page }) => {
  await page.route('**/api/auth/me', (route) => route.fulfill({ status: 401 }))
  await page.route('**/api/auth/refresh', (route) => route.fulfill({ status: 401 }))
  await page.route('**/api/auth/status', (route) => route.fulfill({ json: { initialized: false, mode: 'site' } }))
  await page.route('**/api/auth/bootstrap', (route) => route.fulfill({
    status: 403, json: { detail: '初始化令牌未配置或不正确' },
  }))
  await page.goto('/')
  await page.locator('input[autocomplete=new-password]').fill('test-password')
  const setup = page.getByRole('button', { name: '初始化系统' })
  await expect(setup).toBeDisabled()
  await page.getByLabel('初始化令牌（必填）').fill('mock-token')
  await setup.click()
  await expect(page.getByRole('alert')).toContainText('初始化令牌未配置或不正确')
  await expect(setup).toBeVisible()
})

test('仅逆向的路径在起点不可驶出，暂停车辆不可显示为空闲', async ({ page }) => {
  await page.route('**/api/kernel/v1/plantModel', (route) => route.fulfill({ json: {
    ...model, paths: [{ ...model.paths[0], maxVelocity: 0, maxReverseVelocity: 100 }],
  } }))
  await page.goto('/monitor')
  await expect(page.locator('.vrow')).toContainText('无法出发')
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
    JSON.stringify({ currentObjectState: { ...vehicle, currentPosition: 'P2' } }))
  await expect(page.locator('.vrow')).toContainText('空闲')
  await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
    JSON.stringify({ currentObjectState: { ...vehicle, currentPosition: 'P2', paused: true } }))
  await expect(page.locator('.vrow')).toContainText('已暂停')
})

async function pausedVda(page: Page) {
  const v = {
    name: vehicle.name, manufacturer: 'acme', serial_number: '01', topic_prefix: 'uagv/v2/acme/01',
    state: 'IDLE', proc_state: 'IDLE', current_position: 'P1', integration_level: 'TO_BE_RESPECTED',
    transport_order: null as string | null, paused: false, device_paused: true as boolean | null, errors: {},
  }
  const seen = {
    key: v.topic_prefix, topic_prefix: v.topic_prefix, manufacturer: 'acme', serial_number: '01',
    connection_state: 'ONLINE', silent_s: 0, last_node_id: 'P1', node_known: true, registered_as: v.name,
    driving: false, paused: true, errors: [],
  }
  const user = { username: 'tester', permissions: ['vehicle:control', 'vehicle:read'] }
  await page.route('**/api/auth/me', (route) => route.fulfill({ json: user }))
  await page.route('**/api/integration/vda5050/vehicles', (route) => route.fulfill({ json: { vehicles: [v] } }))
  await page.route('**/api/integration/vda5050/discovered', (route) =>
    route.fulfill({ json: { listening: true, vehicles: [seen] } }))
  return { v, seen, user }
}

test('内核未暂停但车端暂停，监控禁止接入并定位到单车核查，解除后仍需手动参与调度', async ({ page }) => {
  const { v, seen } = await pausedVda(page)
  const commands: unknown[] = []
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [{
    ...vehicle, integrationLevel: 'TO_BE_RESPECTED', paused: false, properties: { 'vda5050:paused': 'true' },
  }] }))
  await page.route('**/api/vehicles/AGV-01/resume', (route) => {
    commands.push(route.request().postDataJSON())
    v.device_paused = seen.paused = false
    return route.fulfill({ json: { ok: true, vehicle: v.name, level: v.integration_level } })
  })
  await page.route('**/api/vehicles/AGV-01/integrationLevel', (route) => {
    commands.push(route.request().postDataJSON())
    v.integration_level = 'TO_BE_UTILIZED'
    return route.fulfill({ json: { ok: true } })
  })
  await page.goto('/monitor')
  await expect(page.locator('.vrow')).toContainText('车端已暂停')
  await page.locator('.vrow').click()
  await expect(page.locator('.level-btn')).toBeDisabled()
  await expect(page.getByRole('button', { name: '解除暂停' })).toHaveCount(0)
  await page.getByRole('button', { name: '查看车辆管理' }).click()
  await expect(page.locator('.sheet-title')).toContainText('AGV-01')
  await expect(page.locator('.sheet-title')).toContainText('已暂停')
  const resume = page.getByRole('button', { name: '解除暂停', exact: true })
  const join = page.getByRole('button', { name: '参与调度', exact: true })
  await expect(join).toHaveCount(0)
  await resume.click()
  const dialog = page.locator('.n-dialog')
  await expect(dialog).toContainText('AGV-01')
  await expect(dialog).toContainText('uagv/v2/acme/01')
  await expect(dialog).toContainText('P1')
  await expect(dialog).toContainText('解除暂停可能使车辆恢复动作')
  await dialog.getByRole('button', { name: '取消' }).click()
  await expect(dialog).toBeHidden()
  expect(commands).toEqual([])
  await resume.click()
  await dialog.getByRole('button', { name: '已确认安全，解除暂停' }).click()
  await expect(page.getByText('AGV-01 已解除暂停，仍未参与调度。')).toBeVisible()
  await expect(page.locator('.sheet-title')).toContainText('未调度')
  await expect(resume).toHaveCount(0)
  await expect(join).toBeEnabled()
  expect(commands).toEqual([{ topic_prefix: 'uagv/v2/acme/01', current_position: 'P1' }])
  await join.click()
  await expect.poll(() => commands.length).toBe(2)
  expect(commands[1]).toEqual({ level: 'TO_BE_UTILIZED' })
})

test('监控批量接入跳过车端暂停，实时帧中的暂停属性同步限制下单', async ({ page }) => {
  const names: string[] = []
  const paused = { ...vehicle, paused: false, integrationLevel: 'TO_BE_RESPECTED', properties: { 'vda5050:paused': 'true' } }
  await page.route('**/api/kernel/v1/vehicles', (route) => route.fulfill({ json: [
    paused, { ...vehicle, name: 'AGV-02', currentPosition: 'P2', integrationLevel: 'TO_BE_RESPECTED' },
  ] }))
  await page.route('**/api/vehicles/*/integrationLevel', (route) => {
    names.push(new URL(route.request().url()).pathname.split('/')[3])
    return route.fulfill({ json: { ok: true } })
  })
  await page.goto('/monitor')
  await expect(page.locator('.vrow', { hasText: vehicle.name })).toContainText('车端已暂停')
  await page.locator('.topbar .actions > .icon-btn').click()
  await page.getByText('全部接入调度').click()
  await expect(page.getByText('1 辆车已接入调度')).toBeVisible()
  expect(names).toEqual(['AGV-02'])
  for (const paused of [false, true]) {
    await page.evaluate((detail) => window.dispatchEvent(new CustomEvent('vehicle-test', { detail })),
      JSON.stringify({ currentObjectState: {
        ...vehicle, paused: false, properties: [{ key: 'vda5050:paused', value: String(paused) }],
      } }))
    await expect(page.locator('.vrow', { hasText: vehicle.name })).toContainText(paused ? '车端已暂停' : '空闲')
  }
  await page.locator('.dispatch .veh').click()
  await expect(page.locator('.veh-menu .m-item', { hasText: vehicle.name })).toBeDisabled()
})

test('内核单独暂停、无权限、挂单、车端未停稳或点位不一致时均不提供解除入口', async ({ page }) => {
  await page.clock.install()
  const { v, seen, user } = await pausedVda(page)
  v.paused = true
  v.device_paused = false
  seen.paused = false
  await page.goto('/vehicles')
  await page.locator('.vcard.clickable').click()
  await expect(page.locator('.checks')).toContainText('调度内核已暂停该车')
  const resume = page.getByRole('button', { name: '解除暂停', exact: true })
  await expect(resume).toHaveCount(0)
  await expect(page.getByRole('button', { name: '参与调度', exact: true })).toHaveCount(0)
  v.device_paused = seen.paused = true
  const poll = async () => {
    const response = page.waitForResponse('**/api/integration/vda5050/vehicles')
    await page.clock.fastForward(3100)
    await (await response).finished()
    await expect(page.locator('.checks')).toContainText('车端已暂停')
  }
  v.transport_order = 'Order-99'
  await poll()
  await expect(resume).toHaveCount(0)
  v.transport_order = null
  seen.driving = true
  await poll()
  await expect(resume).toHaveCount(0)
  seen.driving = false
  seen.last_node_id = 'P2'
  await poll()
  await expect(resume).toHaveCount(0)
  seen.last_node_id = 'P1'
  await poll()
  await expect(resume).toBeEnabled()
  user.permissions = ['vehicle:read']
  await page.reload()
  await page.locator('.vcard.clickable').click()
  await expect(page.locator('.checks')).toContainText('车端已暂停')
  await expect(resume).toHaveCount(0)
})

test('仅匹配完整车端主题，暂停记录冲突时既不解除暂停也不启用调度', async ({ page }) => {
  const { v, seen } = await pausedVda(page)
  v.device_paused = false
  await page.route('**/api/integration/vda5050/discovered', (route) => route.fulfill({ json: {
    listening: true, vehicles: [seen, { ...seen, key: 'other/v2/acme/01', topic_prefix: 'other/v2/acme/01', paused: false }],
  } }))
  await page.goto('/vehicles')
  await page.locator('.vcard.clickable').click()
  await expect(page.locator('.sheet-title')).toContainText('暂停待核实')
  await expect(page.locator('.checks')).toContainText('车端与内核的暂停记录不一致')
  await expect(page.getByRole('button', { name: /解除暂停|参与调度/ })).toHaveCount(0)
})

test('确认期间车辆换点拒绝旧操作，车端拒绝恢复后不自动重试或参与调度', async ({ page }) => {
  await page.addInitScript(() => localStorage.setItem('rcs_locale', 'en'))
  const { v, seen } = await pausedVda(page)
  v.integration_level = 'TO_BE_UTILIZED'
  const requests: unknown[] = []
  await page.route('**/api/vehicles/AGV-01/*', (route) => {
    requests.push(route.request().postDataJSON())
    return route.fulfill({ status: 409, json: { detail: 'Vehicle not stationary' } })
  })
  await page.goto('/vehicles')
  await page.locator('.vcard.clickable').click()
  const resume = page.getByRole('button', { name: 'Resume vehicle', exact: true })
  const confirm = page.getByRole('button', { name: 'Verified safe, resume vehicle' })
  await resume.click()
  v.current_position = seen.last_node_id = 'P2'
  await confirm.click()
  await expect(page.getByText(/position or permissions changed/)).toBeVisible()
  await expect(page.locator('.n-dialog')).toBeHidden()
  expect(requests).toEqual([])
  await resume.click()
  await expect(page.locator('.n-dialog')).toContainText('P2')
  await confirm.click()
  await expect(page.getByText(/Resume unconfirmed.*Vehicle not stationary/)).toBeVisible()
  await expect(page.locator('.n-dialog')).toBeHidden()
  await expect(page.locator('.sheet-title')).toContainText('Paused')
  expect(requests).toEqual([{ topic_prefix: 'uagv/v2/acme/01', current_position: 'P2' }])
})

test('新发现的暂停车辆可以登记，但不会立即参与调度', async ({ page }) => {
  const { seen } = await pausedVda(page)
  await page.route('**/api/integration/vda5050/vehicles', (route) => route.fulfill({ json: { vehicles: [] } }))
  await page.route('**/api/integration/vda5050/discovered', (route) =>
    route.fulfill({ json: { listening: true, vehicles: [
      { ...seen, registered_as: null, version: '2.0', interface_name: 'uagv' },
    ] } }))
  let submitted: { utilize: boolean } | undefined
  await page.route('**/api/integration/vda5050/onboard', (route) => {
    submitted = route.request().postDataJSON()
    return route.fulfill({ json: { ok: true, utilized: false } })
  })
  await page.goto('/vehicles')
  await page.locator('.vcard.new button').click()
  await expect(page.locator('.switch-row')).toContainText('车端已暂停')
  await page.locator('.switch-row').click()
  await page.locator('.n-modal').getByRole('button', { name: '接入', exact: true }).click()
  await expect.poll(() => submitted?.utilize).toBe(false)
})

test('车辆登记后定位未确认时保留告警并打开该车详情', async ({ page }) => {
  let added = false
  const found = {
    key: 'acme/42', manufacturer: 'acme', serial_number: '42', version: '2.0', interface_name: 'uagv',
    connection_state: 'ONLINE', silent_s: 0, last_node_id: 'P1', node_known: true, errors: [],
  }
  await page.route('**/api/integration/vda5050/discovered', (route) => route.fulfill({ json: {
    vehicles: [{ ...found, registered_as: added ? 'AGV-42' : null }],
  } }))
  await page.route('**/api/integration/vda5050/vehicles', (route) => route.fulfill({ json: {
    broker: {}, vehicles: added ? [{ ...found, name: 'AGV-42', state: 'IDLE', current_position: null, errors: {} }] : [],
  } }))
  await page.route('**/api/integration/vda5050/onboard', (route) => {
    added = true
    return route.fulfill({ json: {
      ok: true, vehicle: {}, position_adopted: false, utilized: false, warning: '已登记，车辆位置尚未确认',
    } })
  })
  await page.goto('/vehicles')
  await page.locator('.vcard.new button').click()
  await page.locator('.n-modal').getByRole('button', { name: '接入', exact: true }).click()
  await expect(page.locator('.sheet-title')).toContainText('AGV-42')
  await expect(page.getByText('AGV-42 · 已登记，车辆位置尚未确认')).toBeVisible()
})
