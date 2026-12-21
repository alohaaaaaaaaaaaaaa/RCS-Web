import { expect, test as base, type Page } from '@playwright/test'

export async function loginDemo(page: Page) {
  await page.getByPlaceholder('用户名').fill('admin')
  await page.getByPlaceholder('密码').fill(process.env.E2E_ADMIN_PASSWORD ?? 'admin123')
  await page.getByRole('button', { name: '登录', exact: true }).click()
}

// 自动记录本测试创建的地图及独立底图。即使界面断言提前失败，仍用同一浏览器上下文的
// httpOnly cookie 清理，不从 localStorage 取已废弃的 token。
export const test = base.extend<{ cleanupMaps: void }>({
  cleanupMaps: [async ({ page }, use) => {
    const maps: Promise<string>[] = []
    const assets: Promise<string>[] = []
    page.on('response', (response) => {
      if (!response.ok() || response.request().method() !== 'POST') return
      const path = new URL(response.url()).pathname
      if (path === '/api/maps') maps.push(response.json().then((body) => body.id))
      if (/^\/api\/maps\/[^/]+\/basemap$/.test(path)) {
        assets.push(response.json().then((body) => body.asset_id))
      }
    })
    await use()
    for (const [type, ids] of [['maps', maps], ['assets', assets]] as const) {
      for (const id of new Set(await Promise.all(ids))) {
        expect(id).toBeTruthy()
        const result = await page.request.delete(`/api/${type}/${encodeURIComponent(id)}`)
        await expect(result).toBeOK()
        expect(await result.json()).toMatchObject({ deleted: true })
      }
    }
  }, { auto: true }],
})

export { expect }
