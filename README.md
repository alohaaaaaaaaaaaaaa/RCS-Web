# RCS-Web

**开箱即用的 AGV 调度管理平台**：一条命令部署上线，地图、调度、下单、审批、审计全部在浏览器完成；预留 ERP 一键对接（Odoo 插件路线图）。

## 核心亮点

- 🚀 **一键部署**：`docker compose up -d` 一条命令拉起全栈（Web + 调度内核 + 数据库 + MQTT）；现场可离线导入镜像包，云端可一键蓝图部署（Render/Railway）
- 📦 **开箱即用**：内置演示厂区与仿真车辆，首次打开引导建站，五分钟跑通第一条搬运订单
- 🔌 **ERP 一键对接（路线图）**：以订单为中心的标准 REST API，Odoo 插件规划中——ERP 下单 → RCS-Web 执行 → 状态回写 ERP 全闭环
- 🔐 **企业级合规**：角色权限（RBAC）、高危操作双人审批、不可篡改审计日志

## 功能

- **实时监控**：车辆/订单状态实时推送（SSE），地图上车辆位置动画
- **地图编辑器**：点/路径/库位/互斥区/包络建模、图层、框选、底图两点配准、版本历史与差异对比、九项预检
- **发布事务**：草稿 → 版本 → 发布全状态机；发布失败自动回滚，运行中模型不受影响
- **订单运营**：下单、批量下单、订单模板、订单账本（重启不丢）、对账自愈、滞留检测与自动处置
- **告警中心**：订单滞留、发布失败、对账差异等自动告警，可确认、自动解除
- **多现场（hub-spoke）**：现场出站上报（HTTPS+mTLS），断网本地排队、恢复自动补齐；中心聚合在线状态与告警
- **车辆协议**：VDA5050（1.1/2.0）开箱即用，另附 Java 桥接适配器示例

## ERP 集成（Odoo 插件路线图）

RCS-Web 以订单为中心暴露标准 REST API（鉴权、幂等、审计齐备），ERP 侧只需按插件调用：

```
Odoo/ERP ──下单(批量/模板)──▶ RCS-Web ──派车执行──▶ 完成
   ▲                              │
   └────状态回写(完成/失败/撤单)───┘
```

- 已具备：订单创建/查询/撤销 API、批量与模板、幂等键、SSE 实时事件、审计留痕
- 规划中：Odoo 插件（连接器模块）——仓库/搬运单 → 运输订单双向映射、状态自动回写、异常告警回传

## 架构

```
浏览器(Vue3) ── nginx ──▶ BFF(FastAPI, site/center 两模式) ──▶ 调度内核(基于开源 openTCS)
                              │
                              ├──▶ PostgreSQL（地图版本/订单账本/权限/审计的真源）
                              └──▶ mosquitto ◀── MQTT ── VDA5050 车辆
```

- 浏览器永不直连内核端口，一切经 BFF
- 内核只做执行引擎；模型版本、订单账本、权限审计的真源在 PostgreSQL

## 公开演示部署

需要把项目放到公网、并每小时把数据恢复到固定基线时，见 [`deploy/docker/DEMO.md`](deploy/docker/DEMO.md)。

## 快速开始

### 方式一：Docker 一键（推荐）

```bash
cd deploy/docker
# 有外网的构建机：sh build_bundle.sh  → 产出离线镜像包与部署文件
# 现场机：
docker load -i dist/opentcs-web-images.tar
cp .env.example .env        # 修改 SECRET_KEY / 数据库密码
docker compose up -d
# 打开 http://<服务器IP> ，首次访问引导创建站点与管理员
```

### 方式二：云平台一键

见 `render.yaml`（Render Blueprint）与 `.github/workflows/build-images.yml`（GHCR 镜像 CI）；Railway 直接识别仓库内 `deploy/docker/docker-compose.yml`。

### 方式三：原生脚本（无 Docker）

```bash
sh deploy/native/start.sh          # Linux：内核 + BFF + 前端
# Windows：
powershell -ExecutionPolicy Bypass -File deploy
ative\start.ps1
```

### 本地开发

要求：Java 21、Python 3.12 + uv、Node 22 + pnpm（仅构建前端）。

```bash
cd backend && uv sync && uv run uvicorn app.main:app --port 8000 --reload
cd web && pnpm install && pnpm dev   # http://localhost:5173
# 集成验证：python scripts/integration.py；浏览器 E2E：cd web && pnpm e2e
```

## 目录

| 路径 | 内容 |
|---|---|
| `backend/` | FastAPI BFF（site/center 两模式，生产直接托管前端） |
| `web/` | Vue3 前端（监控/编辑器/订单/审批/告警/审计/用户/中心） |
| `bridge-java/` | Java 桥接适配器（ServiceLoader 注入内核，自研车协议示例） |
| `deploy/` | 内核配置与种子模型、Docker 部署全套、原生启动脚本 |
| `scripts/` | 集成验证、压测工具 |
| `vendor/` | 内核 v1 OpenAPI 规格（存档） |

## 质量

- 80+ 单元/集成测试持续通过（GitHub Actions CI）
- Playwright 浏览器端到端用例（登录→下单→编辑→告警→用户全流程）
- 万级元素模型压测（4800 点 / 1.9 万路径 / 100 车）验证发布与派发链路
- VDA5050 车辆协议端到端实测（断连/滞留/恢复场景演练）

## License

MIT。调度内核基于开源 openTCS（MIT，© Fraunhofer IML）；第三方组件按其各自许可证分发，见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
