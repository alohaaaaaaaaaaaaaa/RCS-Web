import { expect, loginDemo, test } from './fixtures'

// 全流程 E2E：登录 → 实时监控 → 订单运营 → 地图编辑 → 用户管理 → 运维中心
test('全流程：登录→监控→下单→编辑器→用户→运维', async ({ page }) => {
  // 1) 实时监控页登录
  await page.goto('/')
  await loginDemo(page)
  // 登录成功后监控页显示实时状态（连接详情在 tooltip 里）与车辆面板
  await expect(page.getByText('实时', { exact: true }).first()).toBeVisible({
    timeout: 20_000,
  })
  await expect(page.getByText('AGV-01', { exact: true }).first()).toBeVisible()

  // 2) 订单运营：点常用任务的“下发”
  await page.locator('.n-menu-item-content', { hasText: '订单运营' }).first().click()
  const createdOrder = page.waitForResponse((r) =>
    new URL(r.url()).pathname === '/api/orders' && r.request().method() === 'POST',
  )
  await page.getByRole('button', { name: '下发', exact: true }).first().click()
  const response = await createdOrder
  expect(response.ok()).toBeTruthy()
  expect(response.request().postDataJSON().idempotency_key).toBeTruthy()
  const order = await response.json()
  expect(order.name).toBeTruthy()
  expect(order.intendedVehicle).toBeNull()
  await expect(page.getByText(/已提交「/).first()).toBeVisible({ timeout: 20_000 })

  // 等待实际派车，避免只验证了提交成功，漏掉车辆一直无法接单的情况。
  await expect.poll(async () => {
    const detail = await page.request.get(`/api/orders/${encodeURIComponent(order.name)}/detail`)
    expect(detail.ok()).toBeTruthy()
    const row = await detail.json()
    return ['BEING_PROCESSED', 'FINISHED'].includes(row.kernel_state) ? row.vehicle : null
  }, { timeout: 30_000 }).toMatch(/^AGV-/)

  // 3) 地图编辑：新建地图（载入内核模型）
  await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
  await page.locator('header').getByRole('button', { name: '新建地图', exact: true }).click()
  await page.getByPlaceholder('例如：A 车间 2026-01').fill(`E2E 地图 ${Date.now()}`)
  await page.getByRole('button', { name: /复制现场地图/ }).click()
  await page.getByRole('button', { name: '创建地图', exact: true }).click()
  await expect(page).toHaveURL(/\/editor\/[0-9a-f-]+/)

  // 4) 用户管理
  await page.locator('.n-menu-item-content', { hasText: '用户管理' }).first().click()
  await expect(page.getByText('账号与访问权限').first()).toBeVisible()
  await expect(page.getByText('admin', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('新建账号').first()).toBeVisible()

  // 5) 运维中心：两个 Tab
  await page.locator('.n-menu-item-content', { hasText: '运维中心' }).first().click()
  await expect(page.locator('.ops-head').getByRole('tab', { name: '待处理' })).toBeVisible()
  await expect(page.locator('.ops-head').getByRole('tab', { name: '事件记录' })).toBeVisible()
})
