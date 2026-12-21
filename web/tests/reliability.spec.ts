import { expect, test, type Page } from '@playwright/test'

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
    '/api/maps/shop/draft/precheck': { issues: [], errors: 0, warnings: 0 },
    '/api/maps/shop/route-check': { issues: [], errors: 0, warnings: 0 },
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

test('订单及运维提示内核缺失，不把待确认单加入重发清单', async ({ page }) => {
  const diffs = [
    { order: 'Lost-1', issue: 'ledger_open_kernel_missing' },
    { order: 'Unknown-1', issue: 'submission_unconfirmed' },
  ]
  await page.route('**/api/orders/reconcile', (route) => route.fulfill({ json: { diffs } }))
  await page.route('**/api/orders/reconcile/apply', (route) => {
    expect(route.request().postDataJSON().orders).toEqual(['Lost-1'])
    return route.fulfill({ json: { replayed_count: 0, failed_count: 1 } })
  })
  await page.route('**/api/orders', (route) => route.fulfill({ json: {
    ledger_open: [{ name: 'Lost-1', state: 'DISPATCHED' }, { name: 'Unknown-1', state: 'RECONCILING' }],
    kernel_orders: {}, ledger_states: {},
  } }))
  await page.goto('/orders')
  await expect(page.getByText(/调度内核中找不到/)).toBeVisible()
  await expect(page.getByText(/内核重启/)).toHaveCount(0)
  await page.getByRole('button', { name: '重新下发' }).click()
  await expect(page.getByText(/可能重复装卸/)).toContainText('Lost-1')
  await page.getByRole('button', { name: '已核对，确认重发' }).click()
  await expect(page.getByText(/1 张未确认成功/)).toBeVisible()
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

test('预检接口失败时不能跳过检查，不能生成版本', async ({ page }) => {
  const draft = { id: 'current', revision: 5, lock_version: 3, payload: model, editor_meta: {} }
  await page.route('**/api/maps/shop/draft', (route) => route.fulfill({ json: draft }))
  await page.route('**/api/maps/shop/route-check', (route) => route.fulfill({ status: 503 }))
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
