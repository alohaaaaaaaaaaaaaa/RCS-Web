import { expect, test } from '@playwright/test'

// 全流程 E2E：登录 → 实时监控 → 订单运营（下单/模板/批量） → 地图编辑 → 用户管理 → 告警中心
test('全流程：登录→监控→下单→编辑器→用户→告警', async ({ page }) => {
  // 1) 实时监控页登录
  await page.goto('/')
  await page.getByPlaceholder('用户名').fill('admin')
  await page.getByPlaceholder('密码').fill('admin123')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  // 登录成功后监控页出现车辆面板（banner 显示已连接）
  await expect(page.getByText('已连接', { exact: false }).first()).toBeVisible({
    timeout: 20_000,
  })
  await expect(page.getByText('Vehicle-02', { exact: true }).first()).toBeVisible()

  // 2) 订单运营：选择库位下单
  await page.locator('.n-menu-item-content', { hasText: '订单运营' }).first().click()
  await page.locator('select').first().selectOption({ label: 'Goods out 01' })
  await page.getByRole('button', { name: '下单', exact: true }).click()
  await expect(page.getByText(/下单成功|已创建|订单/).first()).toBeVisible({ timeout: 20_000 })

  // 保存模板 + 模板列表出现（模板区在折叠块里，先展开）
  await page.locator('summary', { hasText: '订单模板' }).click()
  await page.getByPlaceholder('模板名（当前库位）').fill('E2E模板')
  await page.getByRole('button', { name: '保存为模板' }).click()
  await expect(page.getByText('E2E模板', { exact: true }).first()).toBeVisible()

  // 批量下单 2 单
  await page.locator('input[type="number"]').first().fill('2')
  await page.getByRole('button', { name: '批量下单', exact: true }).click()
  await expect(page.getByText(/批量下单完成/).first()).toBeVisible({ timeout: 20_000 })

  // 3) 地图编辑：载入内核模型
  await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
  await page.getByRole('button', { name: /新建地图（载入内核模型）/ }).first().click()
  await expect(page.getByText(/已创建地图|加载成功/).first()).toBeVisible({ timeout: 20_000 })

  // 4) 用户管理：现有用户表 + 角色
  await page.locator('.n-menu-item-content', { hasText: '用户管理' }).first().click()
  await expect(page.getByText('现有用户').first()).toBeVisible()
  await expect(page.getByText('admin', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('新建用户').first()).toBeVisible()

  // 5) 告警中心：页面渲染
  await page.locator('.n-menu-item-content', { hasText: '告警中心' }).first().click()
  await expect(page.getByRole('button', { name: '未处理' })).toBeVisible()
})
