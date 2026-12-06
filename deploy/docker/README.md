# RCS-Web 一键部署（Docker Compose）

> 现场一条命令：`docker compose up -d`。本目录是部署交付物主体；
> 构建镜像需要外网（Docker Hub/PyPI），在**有外网的构建机**执行一次，
> 再 `docker save` 离线导出镜像到现场 `docker load` 导入（见 README）。

## 服务拓扑

```
browser ──▶ web(nginx:80) ──/api──▶ backend(8000, site BFF)
                 │                    ├──▶ kernel(55200, openTCS 内核)
                 └──/kernel───────────┤
                                     db(postgres:16, 5432)
                                     minio(cgr.dev/chainguard/minio, 9000/9001)  ← 底图资产
                                     mqtt(eclipse-mosquitto:2, 1883)  ← VDA5050 车辆
                                     center BFF（可选，多现场中心）
```

## 构建（在有外网的构建机上）

```bash
cd deploy/docker
# 1) 准备内核发行版目录（在开发机执行 package 后得到，或直接拷贝 kernel 发行目录）
mkdir -p build/kernel-dist
cp -r <opentcs-kernel 发行目录>/* build/kernel-dist/

# 2) 构建镜像（需要 Docker Hub + PyPI 可达）
docker compose build

# 3) 离线导出（交付现场）
docker save rcs-web/kernel rcs-web/backend rcs-web/web \
  postgres:16-alpine eclipse-mosquitto:2 cgr.dev/chainguard/minio:latest \
  -o rcs-web-images.tar
```

## 现场启动（无需外网）

```bash
# 1) 导入镜像
docker load -i rcs-web-images.tar
# 2) 配置
cp .env.example .env   # 改 SECRET_KEY / POSTGRES_PASSWORD / MINIO_ROOT_PASSWORD / 车辆 broker 等
# 3) 一键启动（含 MinIO）
docker compose up -d
# 4) 打开 http://<host>，首次登录会走初始化向导（BOOTSTRAP_TOKEN 首次设置管理员）
```

## 常用运维

```bash
docker compose ps                 # 状态
docker compose logs -f backend    # 日志
docker compose exec backend alembic upgrade head   # 升级后手动跑迁移（正常自动）
docker compose down               # 停止（数据保留在 volume）
docker compose down -v            # 停止并清数据（危险）
```

## 底图资产（MinIO）

底图不再写进 `editor_meta` 的 data URL，而是：

```text
浏览器 --上传一次--> backend --写对象--> MinIO
草稿 editor_meta 只保存 assetId + 透明度/缩放/配准参数
```

- API：`http://<host>:9000`（生产启用 TLS 后为 HTTPS）
- Console：`http://<host>:9001`（生产建议不要对公网开放）
- 对象按 sha256 去重，多个草稿共享同一张图
- 数据卷：`miniodata`，备份时不要只备份 PostgreSQL

### 生产 TLS

生成自签 CA + MinIO 服务证书：

```bash
./minio-tls/setup.sh
```

启动时叠加 TLS overlay：

```bash
docker compose -f docker-compose.yml \
  -f docker-compose.mqtt-secure.yml \
  -f docker-compose.minio-tls.yml up -d
```

- MinIO API 变为 HTTPS 9000
- Console 变为 HTTPS 9001
- 后端使用 `MINIO_CA_CERT=/minio-certs/ca.crt` 校验服务端
- 生产请确保 `minio-tls/certs/private.key` 权限为 600，并纳入证书轮换

生产请固定镜像 digest/tag（MinIO 社区镜像不再匿名提供 Docker Hub 拉取，
compose 使用 Chainguard 的 MinIO 镜像），并修改：

```text
MINIO_ROOT_USER
MINIO_ROOT_PASSWORD
MINIO_APP_USER
MINIO_APP_PASSWORD
MINIO_BUCKET
MINIO_REQUIRED=true
# TLS overlay 会自动注入 MINIO_SECURE / MINIO_CA_CERT
```

升级旧数据时，先启动 MinIO，再执行一次性迁移：

```bash
docker compose exec backend python scripts/migrate_basemaps.py
```

迁移会扫描草稿里的旧 `dataUrl`，上传到 MinIO，并把草稿替换成 `assetId`；
可重复执行，已迁移的草稿会跳过。

`minio-init` 服务会在启动时创建 bucket 和应用专用用户，后端不再使用
MinIO root 账号。孤儿资产默认保留 7 天，后台每 6 小时清理一次；也可以手动执行：

```bash
docker compose exec backend python scripts/gc_assets.py --dry-run
docker compose exec backend python scripts/gc_assets.py --older-than-hours 168
```

## 证书与备份

证书轮换、到期检查、备份自动化和恢复演练见
[`CERTIFICATES.md`](CERTIFICATES.md)。

## 备份与恢复演练

备份必须同时覆盖 PostgreSQL 和 MinIO：

```bash
./backup.sh                       # 生成 backups/<时间戳>/
./backup.sh /mnt/backup/2026-12-06
```

内容：

```text
opentcs.dump         PostgreSQL 自定义格式
minio-data.tar.gz    MinIO 数据卷
SHA256SUMS
metadata.txt
```

非破坏性恢复演练（临时 Postgres 容器 + 临时 MinIO 卷，不碰生产）：

```bash
./restore-drill.sh backups/2026-12-06
```

演练会检查地图、草稿、资产数量，并解压 MinIO 归档。

生产恢复时先停 backend/web，恢复 PostgreSQL 和 `miniodata` 卷，再启动。
不要只恢复数据库而遗漏 MinIO 对象。

## 升级/回滚演练要点

1. `docker save` 新旧两版镜像标签 → `docker tag` 切换 compose 里的 image
2. 升级：`docker compose pull && up -d`；backend 启动时自动跑 alembic 迁移
3. 回滚：compose 文件指回旧 tag → `up -d`；数据向前兼容（迁移只增不改）
