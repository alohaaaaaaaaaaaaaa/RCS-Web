import { test } from '@playwright/test'

// 演示截图：登录后把每个页面截下来。默认跳过，仅 DEMO_SHOTS=1 时运行：
//   PowerShell: $env:DEMO_SHOTS='1'; pnpm exec playwright test demo-screenshots
// 产物：screenshots/*.png
const demo = !!process.env.DEMO_SHOTS
const run = demo ? test : test.skip

run('演示截图', async ({ page }) => {
    await page.setViewportSize({ width: 1600, height: 1000 })
    const shot = (name: string) =>
      page.screenshot({ path: `../screenshots/${name}.png`, fullPage: false })

    await page.goto('/')
    await page.getByPlaceholder('用户名').fill('admin')
    await page.getByPlaceholder('密码').fill('admin123')
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await page.getByText('已连接', { exact: false }).first().waitFor({ timeout: 20000 })

    // 让场景活起来：车辆上线 + 下一单
    await page.getByRole('button', { name: '更多操作' }).click()
    await page.locator('.n-dropdown-option', { hasText: '全部上线' }).click()
    await page.waitForTimeout(3000)

    // 1) 实时监控
    await shot('01-monitor')

    // 2) 订单运营（下单并等执行）
    await page.locator('.n-menu-item-content', { hasText: '订单运营' }).first().click()
    await page.locator('select').first().selectOption({ label: 'Goods out 01' })
    await page.getByRole('button', { name: '下单', exact: true }).click()
    await page.waitForTimeout(6000)
    await shot('02-orders')

    // 3) 地图编辑（载入内核模型）
    await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
    await page.getByRole('button', { name: /新建地图（载入内核模型）/ }).first().click()
    await page.waitForTimeout(3000)
    await shot('03-editor')

    // 4) 告警中心
    await page.locator('.n-menu-item-content', { hasText: '告警中心' }).first().click()
    await page.waitForTimeout(1000)
    await shot('04-alarms')

    // 5) 用户管理
    await page.locator('.n-menu-item-content', { hasText: '用户管理' }).first().click()
    await page.waitForTimeout(1000)
    await shot('05-users')

    // 6) 中心视图
    await page.locator('.n-menu-item-content', { hasText: '中心视图' }).first().click()
    await page.waitForTimeout(1500)
    await shot('06-center')

    // 7) 审计日志
    await page.locator('.n-menu-item-content', { hasText: '审计日志' }).first().click()
    await page.waitForTimeout(1000)
    await shot('07-audit')

    // 回监控页看车辆执行状态
    await page.locator('.n-menu-item-content', { hasText: '实时监控' }).first().click()
    await page.waitForTimeout(2000)
    await shot('08-monitor-executing')
  },
)
