# M1 集成验证：BFF 全链路（引导→登录→建图→草稿→提交→发布→内核核验）
$ErrorActionPreference = 'Stop'
$bff = 'http://127.0.0.1:8000/api'
$kernel = 'http://127.0.0.1:18080/v1'

# 1) 引导（拿 site_id）
$bootBody = '{"site_code":"site-001","admin_username":"admin","admin_password":"admin123"}'
$boot = Invoke-RestMethod -Method Post -Uri "$bff/auth/bootstrap" -ContentType 'application/json' -Body $bootBody
Write-Host "[1] bootstrap OK, site=$($boot.site_id)"

# 2) 登录
$loginBody = '{"username":"admin","password":"admin123"}'
$tok = (Invoke-RestMethod -Method Post -Uri "$bff/auth/login" -ContentType 'application/json' -Body $loginBody).access_token
$h = @{ Authorization = "Bearer $tok" }
Write-Host "[2] login OK"

# 3) 取 kernel 当前模型作为草稿
$model = Invoke-RestMethod -Uri "$kernel/plantModel"
Write-Host "[3] kernel model: $($model.points.Count) points / $($model.paths.Count) paths"

# 4) 建图
$mapBody = @{ site_id = $boot.site_id; code = "INT-$(Get-Random)"; name = "Integration Map" } | ConvertTo-Json
$map = Invoke-RestMethod -Method Post -Uri "$bff/maps" -Headers $h -ContentType 'application/json' -Body $mapBody
Write-Host "[4] map created: $($map.id)"

# 5) 保存草稿（kernel 模型原样）
$draftBody = @{ payload = $model; editor_meta = @{} } | ConvertTo-Json -Depth 30
$draft = Invoke-RestMethod -Method Put -Uri "$bff/maps/$($map.id)/draft" -Headers $h -ContentType 'application/json' -Body $draftBody
Write-Host "[5] draft saved rev=$($draft.revision)"

# 6) 提交成版本
$ver = Invoke-RestMethod -Method Post -Uri "$bff/maps/$($map.id)/draft/submit" -Headers $h
Write-Host "[6] version: $($ver.id) sha256=$($ver.sha256)"

# 7) 发布
$pub = Invoke-RestMethod -Method Post -Uri "$bff/versions/$($ver.id)/publish" -Headers $h -ContentType 'application/json' -Body '{"strategy":"static_window"}'
Write-Host "[7] publish job: $($pub.id) state=$($pub.state)"

# 8) 轮询发布结果
$final = $null
for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Seconds 2
    $st = Invoke-RestMethod -Uri "$bff/publishes/$($pub.id)" -Headers $h
    if ($st.state -in @('ACTIVE', 'ROLLED_BACK', 'FAILED')) { $final = $st; break }
    Write-Host "    ... $($st.state)"
}
if (-not $final) { throw "publish timeout" }
Write-Host "[8] publish final: $($final.state) error=$($final.error)"
if ($final.state -ne 'ACTIVE') { throw "publish did not reach ACTIVE: $($final.error)" }

# 9) 内核核验：模型一致
$now = Invoke-RestMethod -Uri "$kernel/plantModel"
$same = ($now.points.Count -eq $model.points.Count) -and ($now.paths.Count -eq $model.paths.Count)
Write-Host "[9] kernel model after publish: $($now.points.Count) points / $($now.paths.Count) paths, consistent=$same"
if (-not $same) { throw "kernel model mismatch" }
Write-Host "INTEGRATION PASS"
