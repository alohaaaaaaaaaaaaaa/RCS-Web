# RCS-Web 证书与备份运行手册

以下命令在 `deploy/docker` 下执行，适用于独立现场的 Compose 项目。使用 Docker Compose 2.24.4 或更高版本，MQTT 覆盖文件通过 `!override` 移除明文端口映射。切换 TLS 和轮换证书需要维护窗口。先暂停派单、核对现场停车状态并安排回滚。

## 1. 首次配置

需要 OpenSSL、Docker、已导入的 `eclipse-mosquitto:2` 镜像，以及带 `keytool` 的 Java 21 或已安装的内核镜像。脚本只读取环境变量，不会执行 `.env`。请让受控的密钥管理器向执行脚本的进程和后续 Compose 命令提供相同凭据。若使用本机 `.env`，权限设为 `0600`，并在执行脚本时单独注入同样的值。

| 环境变量 | 用途 |
|---|---|
| `VDA_MQTT_USERNAME` | 默认 `rcs`，可用字母、数字、下划线、句点和连字符 |
| `VDA_MQTT_PASSWORD` | MQTT 账号口令 |
| `VDA_MQTT_TRUSTSTORE_PASSWORD` | 内核 PKCS12 客户端密钥库和信任库口令 |
| `IMAGE_PREFIX`、`IMAGE_TAG` | 本机无 `keytool` 时用于选择内核镜像，默认 `rcs-web/kernel:local` |

两份口令必须独立随机，至少 16 字符，字符限字母、数字和 `_.~-`，建议每份使用 32 字节随机数的十六进制编码。不要把明文口令写入命令行、日志、Git 或工单。生成脚本本身不打印口令。容器环境和内核的受限配置文件仍含密钥，限制宿主机及 Docker 管理权限。

```sh
sh ./mqtt-secure/setup.sh
sh ./minio-tls/setup.sh
sh ./check-certs.sh
```

MQTT 脚本以 root 运行时会将 `passwd` 和 `server.key` 的所有者设为 1883，将两个 `.p12` 文件的所有者设为 1001。以普通用户生成时，按脚本提示完成所有权调整。使用自定义镜像或 UID 映射时，需核对实际容器用户及文件可读性。私钥和密钥库保持 `0600`。

| 目录 | 生成物与用途 |
|---|---|
| `minio-tls/certs/` | `public.crt`、`private.key` 仅挂到 MinIO，后端和初始化任务读取 `ca.crt` |
| `mqtt-secure/certs/` | Mosquitto 读取 `server.crt`、`server.key` 和 `ca.crt`。内核读取 `client.p12`、`truststore.p12`，后端读取 `client.crt`、`client.key` 和 `ca.crt` |
| `mqtt-secure/passwd` | 首次创建的 Mosquitto 口令哈希文件。已有文件会保留，修改环境变量不会更新此文件 |
| 两个证书目录中的 `ca.key` | 两个独立 CA 的签发私钥。生成后移到离线加密保管处，续签时临时恢复到原位，任何应用容器均不需要挂载它 |

本地签发的服务端证书包含各自的 Compose 服务名 `mqtt` 或 `minio`，以及 `localhost` 和 `127.0.0.1`。MQTT 默认仅绑定 `127.0.0.1:8883`。如需让隔离设备网段访问，先用企业 CA 签发包含实际访问域名或 IP 的证书，再把 `MQTT_TLS_PORT` 设为对应网卡的 `IP:8883` 并限制访问来源。示例复用客户端证书与账号，没有逐车主题授权。接实车前需给各客户端独立身份、最小权限 ACL 和吊销流程，不要启动 `vda-sim`。

## 2. 上线与检查

保留原站点使用的项目名、环境文件、其他覆盖文件和镜像版本。以下示例适用于镜像已安装且两个 TLS 覆盖文件都启用的站点。如果使用 Caddy，保留原命令中的 `-f docker-compose.demo.yml`。所有后续更新、重启和维护命令都要包含同一组 TLS 覆盖文件，避免重新启用明文端口。

```sh
compose_tls() {
  APP_PULL_POLICY=never docker compose -f docker-compose.yml \
    -f docker-compose.mqtt-secure.yml -f docker-compose.minio-tls.yml "$@"
}
compose_tls config --quiet
compose_tls up -d --no-build
compose_tls ps
curl -fsS http://127.0.0.1:8090/api/readyz
```

按实际 Web 入口调整地址。核对就绪状态、车辆连接和最新上报、上传及打开地图底图。核对 MQTT 只发布 TLS 端口。Web 入口的 HTTPS 由 Caddy 或企业反向代理单独配置。

每天运行 `sh ./check-certs.sh`。它检查已配置的 CA、服务端和客户端证书，到期前 30 天返回非零。使用 `CERT_WARN_DAYS` 调整阈值，可传入 `WEB_TLS_CERT=/etc/nginx/certs/web.crt`。脚本跳过完全未配置的目录，监控还应检查现场要求启用的文件确实存在。

## 3. 续签与回滚

1. 将原证书、密钥库、`mqtt-secure/passwd` 和相应配置加密备份到仓库外，记录镜像版本、权限和文件所有者。临时恢复原 CA 签发私钥，并注入原口令。
2. 只运行需要轮换的签发命令。脚本先在临时目录生成并验证证书，`ROTATE=1` 沿用原 CA，MQTT 会重建客户端密钥库和信任库。若签发失败立即停止，核查原始文件。
3. 重新创建使用已换文件的容器。单文件挂载会引用原文件，仅重启进程可能继续使用旧证书。下面演示同时轮换两个服务。核验通过后将 CA 私钥放回离线保管处。

```sh
ROTATE=1 sh ./minio-tls/setup.sh
ROTATE=1 sh ./mqtt-secure/setup.sh
sh ./check-certs.sh
compose_tls up -d --no-build --force-recreate minio minio-init mqtt kernel backend web
curl -fsS http://127.0.0.1:8090/api/readyz
```

验证失败时，成套恢复备份文件、所有者和配置，用同样的 Compose 文件重新创建受影响服务，再重复上线检查。更换 CA 前需在单独环境演练新旧信任链的过渡，更新所有客户端、内核信任库及服务端证书。轮换 MQTT 口令需要同步更新 Mosquitto 口令文件和每个客户端的密钥。

## 4. 备份与恢复演练

`backup.sh` 覆盖 PostgreSQL 逻辑备份及 MinIO、内核、MQTT 数据卷，并生成 `SHA256SUMS` 和 `metadata.txt`。单独托管站点环境配置、密钥和证书。连续写入时各卷归档的时点可能不同，重要变更前应安排维护窗口并检查备份一致性。

参考 `backup-cron.example` 和 `backup.env.example` 设置定时任务、保留期、异地复制和失败告警。配置文件只允许管理员写入。至少每月对可信备份运行 `sh ./restore-drill.sh /path/to/backup`，并在隔离环境核对订单、地图、草稿、底图、内核模型和消息状态。禁止把演练环境连到实车网络。
