import { expect, test } from '@playwright/test'

test('内置模板：不能删除，默认用于新建副本', async ({ page, request }) => {
  const copyName = `E2E 模板副本 ${Date.now()}`
  let mapId = ''
  let origin = 'http://127.0.0.1:8090'

  try {
    await page.goto('/editor')
    origin = new URL(page.url()).origin
    await page.getByPlaceholder('用户名').fill('admin')
    await page.getByPlaceholder('密码').fill('admin123')
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await expect(page.locator('.n-menu-item-content').first()).toBeVisible()

    await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
    await page.locator('.map-context').click()
    // 内置模板不作为可编辑地图出现在选择列表里
    await expect(page.locator('.map-row', { hasText: '内置模板' })).toHaveCount(0)
    await page.getByRole('button', { name: '关闭', exact: true }).click()

    await page.locator('header').getByRole('button', { name: '新建地图', exact: true }).click()
    await expect(page.getByRole('button', { name: /内置模板/ }).first()).toHaveClass(/on/)
    await page.getByPlaceholder('例如：A 车间 2026-01').fill(copyName)
    await page.getByRole('button', { name: '创建地图', exact: true }).click()
    await expect(page).toHaveURL(/\/editor\/[0-9a-f-]+/)
    mapId = new URL(page.url()).pathname.split('/').filter(Boolean)[1] ?? ''
    await expect(page.getByText('Fire door', { exact: false }).first()).toBeVisible()
    await expect(page.getByText('Working station', { exact: false }).first()).toBeVisible()
  } finally {
    const token = await page
      .evaluate(() => localStorage.getItem('otw_token'))
      .catch(() => null)
    if (mapId && token) {
      await request.delete(`${origin}/api/maps/${mapId}`, {
        headers: { Authorization: `Bearer ${token}` },
      })
    }
  }
})
