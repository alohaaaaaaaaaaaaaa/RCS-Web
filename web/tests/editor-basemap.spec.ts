import { expect, test } from '@playwright/test'

// 真实底图验收：创建临时地图 → 上传底图 → 自动保存 → 刷新恢复 → 删掉临时数据。
// 小 PNG：64×48 纯蓝，避免依赖测试 fixture 文件。
const PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAEAAAAAwCAIAAAAuKetIAAAAZElEQVR4nNXOQREAMAjAsK7+PTMRPLhGQR4MZRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncRIncV4Htj74eQFfH3w6yQAAAABJRU5ErkJggg==',
  'base64',
)

test('地图编辑：底图上传、自动保存、刷新恢复、图层', async ({ page, request }) => {
  const mapName = `E2E 底图 ${Date.now()}`
  let mapId = ''
  let assetId = ''
  let origin = 'http://127.0.0.1:8090'

  try {
    await page.goto('/editor')
    origin = new URL(page.url()).origin
    await page.getByPlaceholder('用户名').fill('admin')
    await page.getByPlaceholder('密码').fill('admin123')
    await page.getByRole('button', { name: '登录', exact: true }).click()
    await expect(page.locator('.n-menu-item-content').first()).toBeVisible()

    await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
    await page.waitForTimeout(500)
    await page.locator('header').getByRole('button', { name: '新建地图', exact: true }).click()
    await page.getByPlaceholder('例如：A 车间 2026-01').fill(mapName)
    await page.getByRole('button', { name: /复制现场地图/ }).click()
    await page.getByRole('button', { name: '创建地图', exact: true }).click()

    await expect(page).toHaveURL(/\/editor\/[0-9a-f-]+/)
    mapId = new URL(page.url()).pathname.split('/').filter(Boolean)[1] ?? ''
    expect(mapId).not.toBe('')

    // 切高级；即使此前偏好已经是高级，也应在「地图设置」里看到底图入口。
    await page.getByRole('button', { name: '高级', exact: true }).click()
    await expect(page.locator('.tabs button').nth(1)).toHaveClass(/active/)
    const fileInput = page.locator('input[type=file]')
    await expect(fileInput).toHaveCount(1)

    const draftSaved = page.waitForResponse(
      (r) => r.url().includes('/draft') && r.request().method() === 'PUT' && r.status() === 200,
    )
    const uploaded = page.waitForResponse(
      (r) => r.url().includes('/basemap') && r.request().method() === 'POST',
    )
    await fileInput.setInputFiles({
      name: 'floor.png',
      mimeType: 'image/png',
      buffer: PNG,
    })
    const uploadResponse = await uploaded
    expect(uploadResponse.status()).toBe(200)
    assetId = ((await uploadResponse.json()) as { asset_id: string }).asset_id
    expect(assetId).not.toBe('')
    await draftSaved

    await expect(page.getByRole('button', { name: /更换底图/ })).toBeVisible()
    await page.getByRole('button', { name: /添加图层/ }).click()
    await expect(page.getByText('图层 1', { exact: false })).toBeVisible()

    const reloadedAsset = page.waitForResponse(
      (r) => r.url().includes(`/assets/${assetId}/content`) && r.status() === 200,
    )
    await page.reload({ waitUntil: 'networkidle' })
    expect((await reloadedAsset).status()).toBe(200)
    await expect(page.getByRole('button', { name: /更换底图/ })).toBeVisible()
    await expect(page.locator('.tabs button').nth(1)).toHaveClass(/active/)
  } finally {
    const token = await page
      .evaluate(() => localStorage.getItem('otw_token'))
      .catch(() => null)
    if (mapId && token) {
      await request.delete(`${origin}/api/maps/${mapId}`, {
        headers: { Authorization: `Bearer ${token}` },
      })
    }
    if (assetId && token) {
      await request.delete(`${origin}/api/assets/${assetId}`, {
        headers: { Authorization: `Bearer ${token}` },
      })
    }
  }
})
