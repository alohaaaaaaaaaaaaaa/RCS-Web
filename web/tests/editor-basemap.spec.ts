import { expect, test } from './fixtures'

// 真实底图验收：创建临时地图 → 上传底图 → 自动保存 → 刷新恢复 → 删掉临时数据。
test('地图编辑：底图上传、自动保存、刷新恢复、图层', async ({ page }) => {
  const mapName = `E2E 底图 ${Date.now()}`

  await page.goto('/editor')
  await page.getByPlaceholder('用户名').fill('admin')
  await page.getByPlaceholder('密码').fill('admin123')
  await page.getByRole('button', { name: '登录', exact: true }).click()
  await expect(page.locator('.n-menu-item-content').first()).toBeVisible()

  await page.locator('.n-menu-item-content', { hasText: '地图编辑' }).first().click()
  await page.locator('header').getByRole('button', { name: '新建地图', exact: true }).click()
  await page.getByPlaceholder('例如：A 车间 2026-01').fill(mapName)
  await page.getByRole('button', { name: /复制现场地图/ }).click()
  await page.getByRole('button', { name: '创建地图', exact: true }).click()

  await expect(page).toHaveURL(/\/editor\/[0-9a-f-]+/)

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
  // 资产按内容去重，用随机图案避免测试复用并删除已有资产。
  const png = await page.evaluate(() => {
    const canvas = document.createElement('canvas')
    canvas.width = 64
    canvas.height = 48
    const ctx = canvas.getContext('2d')!
    const pixels = ctx.createImageData(64, 48)
    crypto.getRandomValues(pixels.data)
    ctx.putImageData(pixels, 0, 0)
    return canvas.toDataURL('image/png').split(',')[1]
  })
  await fileInput.setInputFiles({
    name: 'floor.png',
    mimeType: 'image/png',
    buffer: Buffer.from(png, 'base64'),
  })
  const uploadResponse = await uploaded
  expect(uploadResponse.status()).toBe(200)
  const assetId = ((await uploadResponse.json()) as { asset_id: string }).asset_id
  expect(assetId).not.toBe('')
  await draftSaved

  await expect(page.getByRole('button', { name: /更换底图/ })).toBeVisible()
  const layerSaved = page.waitForResponse(
    (r) => r.url().endsWith('/draft') && r.request().method() === 'PUT' && r.ok(),
  )
  await page.getByRole('button', { name: /添加图层/ }).click()
  await expect(page.getByText('图层 1', { exact: false })).toBeVisible()

  await layerSaved
  const reloadedAsset = page.waitForResponse(
    (r) => r.url().includes(`/assets/${assetId}/content`) && r.status() === 200,
  )
  await page.reload({ waitUntil: 'networkidle' })
  expect((await reloadedAsset).status()).toBe(200)
  await expect(page.getByRole('button', { name: /更换底图/ })).toBeVisible()
  await expect(page.locator('.tabs button').nth(1)).toHaveClass(/active/)
  await expect(page.getByText('图层 1', { exact: false })).toBeVisible()
})
