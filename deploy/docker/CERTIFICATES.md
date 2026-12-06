# RCS-Web 证书与备份运行手册

本文件描述生产环境的证书轮换、到期检查和备份自动化。证书私钥、密码和备份文件
都不进 Git。

## 1. 证书清单

| 用途 | 文件 | 说明 |
|---|---|---|
| MinIO CA | `minio-tls/certs/ca.crt` / `ca.key` | CA 私钥只用于签发，不应放在应用容器 |
| MinIO 服务端 | `minio-tls/certs/public.crt` / `private.key` | SAN: `minio`、`localhost`、`127.0.0.1` |
| MQTT CA | `mqtt-secure/certs/ca.crt` / `ca.key` | 车辆和内核信任的 CA |
| MQTT 服务端 | `mqtt-secure/certs/server.crt` / `server.key` | SAN 包含 `mqtt` |
| MQTT 客户端 | `mqtt-secure/certs/client.crt` / `client.key` / `client.p12` | 内核和 vda-sim 使用 |
| MQTT truststore | `mqtt-secure/certs/truststore.p12` | 内核 Java 信任库 |

证书目录已在 `.gitignore` 中，不能提交。

## 2. 到期检查

```bash
./check-certs.sh
```

默认在剩余 30 天时返回非零。可以放到每日巡检：

```cron
0 7 * * * root cd /opt/rcs-web/deploy/docker && ./check-certs.sh || <告警命令>
```

也可以指定额外 Web 证书：

```bash
WEB_TLS_CERT=/etc/nginx/certs/web.crt ./check-certs.sh
```

## 3. MinIO 服务端证书轮换（CA 不变）

推荐流程：

```bash
cd /opt/rcs-web/deploy/docker
cp -a minio-tls/certs minio-tls/certs.bak.$(date +%F)
ROTATE=1 ./minio-tls/setup.sh
docker compose -f docker-compose.yml \
  -f docker-compose.mqtt-secure.yml \
  -f docker-compose.minio-tls.yml \
  up -d --force-recreate minio
```

因为 CA 不变，backend 和 `minio-init` 不需要改信任链。验证：

```bash
curl -fsS http://127.0.0.1:8090/api/readyz
# 上传/打开一张带底图的地图，确认底图仍能加载
```

回滚：把 `minio-tls/certs` 换回备份目录，再重启 minio。

## 4. MinIO CA 轮换（高风险）

CA 变化时，所有信任它的组件都要同步更新：

1. 生成新 CA + 服务端证书（保留旧证书目录）
2. 更新 backend 挂载的 `minio-tls/certs/ca.crt`
3. 更新 `minio-init` 使用的 CA
4. 重启 minio 和 backend
5. 验证 `/readyz`、上传、读取
6. 旧证书至少保留一个回滚窗口

不要只换服务端证书而忘了后端 CA。

## 5. MQTT 证书轮换

```bash
cd /opt/rcs-web/deploy/docker
cp -a mqtt-secure/certs mqtt-secure/certs.bak.$(date +%F)
ROTATE=1 ./mqtt-secure/setup.sh
docker compose -f docker-compose.yml -f docker-compose.mqtt-secure.yml \
  up -d --force-recreate mqtt kernel backend vda-sim
```

轮换后检查：

- 车辆是否重新上线
- 内核是否仍能连接 MQTT
- 车辆管理页是否收到上报

`ROTATE=1` 保留 CA 和密码，只重签服务端/客户端证书；CA 轮换需要同时更新
`truststore.p12` 和所有客户端。

## 6. Web TLS

当前 Web 入口默认是 HTTP（生产通常由 nginx/CDN 终止 TLS）。如果启用 Web TLS，
把证书路径加入 `check-certs.sh`：

```bash
WEB_TLS_CERT=/etc/nginx/certs/web.crt ./check-certs.sh
```

## 7. 备份自动化

脚本：`backup.sh`

- 每天由 cron/systemd 执行
- PostgreSQL：`pg_dump -Fc`
- MinIO：数据卷归档
- 自动生成 `SHA256SUMS` 和 `metadata.txt`
- 默认保留 14 天（`BACKUP_RETENTION_DAYS`）
- 可选 rsync 异地复制（`BACKUP_REMOTE`）
- 可选失败告警（`BACKUP_ALERT_WEBHOOK`）

安装示例：

```bash
cp backup-cron.example /etc/cron.d/rcs-backup
cp backup.env.example /etc/default/rcs-backup
chmod 600 /etc/default/rcs-backup
```

`/etc/default/rcs-backup` 中配置：

```bash
# 按实际路径和容量调整
BACKUP_REMOTE=nas:/backups/rcs-web
BACKUP_RETENTION_DAYS=14
# BACKUP_ALERT_WEBHOOK=https://...
```

恢复演练不要在生产库上做：

```bash
./restore-drill.sh backups/2026-12-06
```

至少每月跑一次，并验证：

- maps / drafts / assets 数量
- MinIO 归档可解压
- 底图能从备份恢复后重新打开
