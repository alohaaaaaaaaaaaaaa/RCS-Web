# RCS-Web

> [中文](README.md)

**A web workbench for AGV dispatch, delivered as a runnable reference implementation.**

RCS-Web unifies vehicles, road networks and transport orders in the browser. It supports map version publishing with rollback, and provides permission, approval and audit capabilities. Vehicles connect over the VDA5050 protocol, openTCS acts as the dispatch kernel, and PostgreSQL stores business data.

For ERP integration, see [odoo-agv](https://github.com/alohaaaaaaaaaaaaaa/odoo-agv).

```text
Live demo: http://43.143.117.176
Demo account: admin / admin123
Demo data: reset every day at 04:00 (server time)
```

> Project status: a complete runnable reference implementation. The demo environment uses simulated vehicles; do not store real information in it.

<p align="center">
  <img src="assets/dispatch-en.gif" alt="Task dispatch demo" width="860" />
</p>

---

## 1. Overview

RCS-Web unifies vehicles, road networks and transport orders in the browser. It supports map version publishing with rollback, and provides permission, approval and audit capabilities.

| Component | Responsibility |
|---|---|
| Web workbench | Live monitoring, map editing, orders, operations and permission management |
| BFF (backend gateway) | Unified APIs, permission checks, auditing and protocol adaptation |
| openTCS dispatch kernel | Route planning and vehicle dispatch execution |
| PostgreSQL | Map versions, order ledger, users, permissions and audit data |
| MinIO | Basemap and other file asset storage |
| MQTT Broker | Message channel between vehicles and the dispatch system |

The project provides a complete, operable and deliverable dispatch application on top of an existing kernel.


## 2. Use Cases

- Understanding the complete product shape of an AGV dispatch system
- Technical review in automation, logistics and industrial software
- Vendor evaluation of map management, vehicle onboarding, order traceability and deployment
- Building further development on top of a runnable system

## 3. Core Features

### 3.1 Live Monitor

View vehicles, the road network, orders and exceptions on a single map, and perform common operations directly on it.

- Vehicle positions and status update in real time
- Order progress and destinations are shown on the map
- After selecting a location and a vehicle, the route can be previewed before dispatching
- Abnormal vehicles and blocked paths are marked directly on the map

![Live Monitor](assets/monitor-en.png)

### 3.2 Order Operations

Orders are recorded in a dedicated business ledger, while the kernel performs execution.

- Single-stop dispatch: select a location in Live Monitor and dispatch
- Multi-stop tasks: sequences such as “pick → transport → unload”
- Task templates: dispatch common flows with one click
- Reconciliation between the order ledger and kernel state
- Stall detection, withdrawal and completion records

Example template: North pickup to outbound gate 02 — load at Goods in north 02 and unload at Goods out 02.

![Running transport task](assets/task-running-en.png)

![Order list](assets/orders-en.png)

![New task](assets/order-create-en.png)

### 3.3 Vehicles

Vehicles and the dispatch system are decoupled through MQTT; onboarding does not depend on connection settings in the web page.

```text
VDA5050 vehicles → MQTT Broker → openTCS dispatch kernel
```

- Vehicle discovery and onboarding
- Integration level switching
- Position, battery, task and status diagnostics
- VDA5050 1.1 / 2.0 with Mosquitto as the default broker

![Vehicles](assets/vehicles-en.png)

### 3.4 Operations Center

Scenarios that require operator attention are centralized in the operations entry.

- Vehicle exceptions
- Blocked paths
- Stalled orders
- Alarm acknowledgment and automatic resolution

![Operations Center](assets/ops-en.png)

### 3.5 Map Editor

Map editing is isolated from live operations; changes go through a complete publishing process.

- Editing of points, paths, locations, mutual-exclusion zones and envelopes
- Layer separation and CAD/floorplan basemap calibration
- Pre-publish checks for location links, paths and reachability
- Draft → version → precheck → publish → verify, with automatic rollback on failure

![Map Editor](assets/editor-en.png)

![Publish precheck](assets/map-publish-en.png)

![Version list and live status](assets/versions-en.png)

### 3.6 Approvals

High-risk operations support dual approval; they execute only after approval.

- Approval policies can be configured for high-risk operations such as map publishing
- Approval status and results are recorded
- The operation does not execute until approved

![Approvals](assets/approvals-en.png)

### 3.7 Center View

Aggregates online status and alarms across sites.

- Site heartbeat reporting
- Online status and alarm aggregation
- Sites keep running locally when disconnected and report back after recovery

![Center View](assets/center-en.png)

### 3.8 Audit Log

Records the time, action, target, actor and result of operations.

- All dispatch write operations go through the BFF
- Operations are audit-logged
- Failed operations record their reasons as well

![Audit Log](assets/audit-en.png)

### 3.9 Users

Accounts, roles and access permissions are managed centrally.

- Login authentication and RBAC roles
- Account enable/disable and role assignment
- Protection for the last administrator and the current account

![Users](assets/users-en.png)

## 4. Feature Overview

| Module | Capabilities | Notes |
|---|---|---|
| Map | Network editing, layers, basemap calibration | Supports ongoing maintenance of complex sites |
| Versioning | Versions, diffs, precheck, publish, rollback | Changes do not directly affect the live site |
| Vehicles | VDA5050 onboarding, discovery, integration level, diagnostics | Vehicles and dispatch are decoupled through MQTT |
| Orders | Creation, templates, multi-stop, ledger, reconciliation, withdrawal | Business facts remain traceable |
| Operations | Exceptions, blocks, stalls, alarms | Operator attention is centralized |
| Governance | Users, roles, approvals, audit | Write operations go through the BFF |
| Multi-site | Center/site, heartbeat, alarm aggregation | Observe the state of multiple sites |
| Platform | Docker, GHCR images, Caddy, demo baseline | One-command installation |
| Experience | Chinese/English, real-time status, map interaction | Operator-first interaction design |

## 5. System Architecture

```mermaid
flowchart LR
    B[Browser] --> W[Web / nginx]
    W --> A[BFF / FastAPI]
    A --> P[(PostgreSQL)]
    A --> M[(MinIO)]
    A --> K[openTCS Kernel]
    K --> Q[MQTT / Mosquitto]
    Q --> V[VDA5050 Vehicles]
    A <--> C[Center]
```

- Web / nginx: static assets and reverse proxy
- BFF: APIs, permissions, auditing and protocol adaptation
- PostgreSQL: map versions, order ledger, users and audit
- MinIO: basemap asset storage
- openTCS: route planning and dispatch execution
- MQTT Broker: vehicle message channel
- Center: multi-site state aggregation

## 6. Key Design Decisions

| Decision | Reason | Effect |
|---|---|---|
| Browser never talks to the kernel directly | Unified permissions, audit and error handling | Site operations are controllable and traceable |
| Transactional map publishing | Editing must not directly affect the live site | Changes are safe and can be rolled back |
| Dedicated order ledger | Kernel state alone cannot describe business facts | Orders stay traceable after restarts and exceptions |
| SSE real-time push | Vehicle and order state need continuous updates | The UI stays consistent with live state |
| Protocol adaptation in the BFF | The frontend does not depend on kernel API details | A simple UI with stable interfaces |

## 7. Deployment & Quick Start

Prerequisites: Linux + Docker + Docker Compose v2.

```bash
git clone https://github.com/alohaaaaaaaaaaaaaa/RCS-Web.git
cd RCS-Web/deploy/docker
./install.sh
```

Default access: `http://<server-ip>`

<details>
<summary>Installation modes and domains</summary>

```bash
./install.sh
# Clean system: empty database, no demo data, no scheduled reset

./install.sh --demo
# Demo system: loads demo data, starts vehicle simulation and the center view

./install.sh --demo --reset
# Public demo: restores the demo baseline every day at 04:00
```

With a domain:

```bash
./install.sh --domain demo.example.com
```

Caddy requests an HTTPS certificate automatically. See [`deploy/docker/DEMO.md`](deploy/docker/DEMO.md) for details.

</details>

## 8. Demo Environment

```text
Live demo: http://43.143.117.176
Demo account: admin / admin123
Data reset: every day at 04:00 (server time)
```

The demo uses simulated vehicles and a public demo account. Anyone can operate it, and data resets daily at 04:00.

## 9. Verification & Testing

- Backend pytest tests
- Frontend vue-tsc type checking
- Frontend Vite build
- Playwright end-to-end tests
- GitHub Actions builds and publishes images automatically

## 10. Positioning & Roadmap

- Vehicles connect over standard VDA5050; simulation and real vehicles share the same protocol stack
- Map versioning, publish rollback, order ledger, permissions and audit form a closed loop
- Docker deployment, prebuilt images and daily demo data reset are supported
- Multi-site mode supports heartbeat reporting and alarm aggregation
- The Chinese/English UI, map interactions and exception handling are designed for operators

On this basis, integration and acceptance can continue together with the specific site environment toward a production system.

## 11. Integration & Vendor Adoption

- VDA5050 / MQTT vehicles
- REST API: order creation, batch orders, templates, withdrawal and other endpoints
- Center/site mode
- Docker / offline image deployment
- RBAC, approvals and audit

## 12. Documentation & License

```text
deploy/docker/DEMO.md     Demo deployment and daily reset
THIRD_PARTY_NOTICES.md    Third-party components and notices
```

AGPL-3.0-or-later (Copyright (C) 2026 Elton Pang). For commercial closed-source deployment, contact pangguofeng2013@gmail.com. See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for third-party components and notices.
