import { expect, test } from '@playwright/test'

test('运维中心是一个入口、两个 Tab', async ({ page }) => {
  await page.goto('/ops/exceptions')
  if (await page.getByPlaceholder('密码').count()) {
    await page.getByPlaceholder('用户名').fill('admin')
    await page.getByPlaceholder('密码').fill('admin123')
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await page.waitForTimeout(1000)
  }

  // 侧栏只有一个运维中心，不再挂两个子菜单
  await expect(page.locator('.n-menu-item-content', { hasText: '运维中心' })).toHaveCount(1)
  await expect(page.locator('.n-menu-item-content', { hasText: '事件记录' })).toHaveCount(0)

  // 页面内两个 Tab
  await expect(page.locator('.ops-head').getByRole('tab', { name: '待处理' })).toBeVisible()
  await page.locator('.ops-head').getByRole('tab', { name: '事件记录', exact: true }).click()
  await expect(page).toHaveURL(/\/ops\/alarms/)
  await expect(page.locator('.ops-head').getByRole('tab', { name: '事件记录' })).toHaveClass(/active/)
  await expect(page.locator('.ops-content')).toBeVisible()
})
