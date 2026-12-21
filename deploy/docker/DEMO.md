# Public demo deployment

This setup runs the full site stack behind Caddy. Visitors only reach ports
80/443; PostgreSQL, MinIO, MQTT and the kernel stay private.

With the optional reset timer, the demo returns to its baseline daily at 04:00 server time.

- PostgreSQL: maps, versions, users, orders, audit and approvals
- MinIO: basemap assets
- openTCS kernel volume: plant model and vehicle state
- MQTT retained data: discovered/offline vehicles
- VDA simulator is restarted
- center view heartbeat (the center service runs in the demo profile)

Caddy certificates and the built images are not reset.

## One-command install

```bash
./install.sh                    # new site with a sample map and setup wizard
./install.sh --demo             # replace demo data with the bundled snapshot
./install.sh --demo --reset     # public demo: also reset every day at 04:00
```

Open `http://<server-ip>` after installation. Allow TCP port 80 from trusted
clients in the host firewall and cloud security group. For HTTPS, point a DNS
name at the server and run `./install.sh --demo --domain demo.example.com`.

The demo account is public. Use only simulated vehicles and test data.
Every explicit `--demo` install restores the bundled snapshot, including maps,
accounts, orders and device state. To restart an existing demo and keep its
changes, run `./install.sh` without `--demo` or restart its containers.
The optional `--reset` flag also schedules a daily restore.

The installer looks for images matching a clean GitHub checkout and builds
from source if needed. Use `--source` to force a build. To use a specific
release, set `IMAGE_PREFIX` and `IMAGE_TAG` and pass `--prebuilt`.
The following sections cover manual deployment.

## 1. Prerequisites

- Linux server, 2 vCPU / 4 GB RAM minimum (4 vCPU / 8 GB recommended)
- Docker Engine and Docker Compose 2.24.4 or later
- TCP port 80 for HTTP
- A domain pointing to the server and TCP port 443 for HTTPS

## 2. Images

Either build on the server, or use images built by GitHub Actions.

Build on the server:

```bash
cd /opt/rcs-web
sh deploy/docker/prepare_kernel_dist.sh
cd deploy/docker
docker compose --profile vda --profile center \
  -f docker-compose.yml -f docker-compose.demo.yml build
```

For previously imported images, set `IMAGE_PREFIX`, `IMAGE_TAG` and `APP_PULL_POLICY=never` in `.env`.

Demo vehicles default to `VDA_SPEED=3.0` m/s and `VDA_STATE_HZ=20`, so
movement looks smooth in the demo. These settings affect only the simulator.

## 3. Configure

```bash
cd /opt/rcs-web/deploy/docker
cp demo.env.example .env
```

Edit `.env`:

```text
RCS_DEMO=true
COMPOSE_PROJECT_NAME=rcs-demo
DEMO_DOMAIN=demo.example.com
WEB_PORT=127.0.0.1:8090
MQTT_PORT=127.0.0.1:1883
SECRET_KEY=<long random value>
POSTGRES_PASSWORD=<strong password>
AGENT_TOKEN=<long random value>
MINIO_ROOT_PASSWORD=<strong password>
MINIO_APP_PASSWORD=<strong password>
```

`WEB_PORT` and `MQTT_PORT` intentionally bind to `127.0.0.1`; only Caddy is
public. Do not change them to plain `8090` / `1883` on a public server.

If you have no domain and want to use the server IP directly, set:

```text
DEMO_DOMAIN=:80
```

Then open `http://<server-ip>`. This serves plain HTTP only; do not use it with
real credentials or real customer data. For HTTPS without buying a domain, use
`<server-ip>.sslip.io` as `DEMO_DOMAIN`.

Start:

```bash
docker compose --profile vda --profile center \
  -f docker-compose.yml -f docker-compose.demo.yml up -d
```

Open `http://<server-ip>` for IP access or `https://<DEMO_DOMAIN>` for HTTPS.
The demo seed includes a configured administrator.

## 4. Prepare the baseline

Seed the demo, create a shared demo account if needed, then capture the baseline.
This stops the write path briefly; do it before sharing the URL.

```bash
sudo mkdir -p /var/lib/rcs-demo
cd /opt/rcs-web/deploy/docker
sudo DEMO_SNAPSHOT_DIR=/var/lib/rcs-demo/baseline ./demo-snapshot.sh
```

The snapshot contains:

```text
opentcs.dump
minio-data.tar.gz
kernel-data.tar.gz
SHA256SUMS
metadata.txt
```

Only one baseline exists. Re-run with `sudo DEMO_SNAPSHOT_DIR=... ./demo-snapshot.sh --force` to replace it.

### Portable demo seed

The repository also contains a public demo seed at
`deploy/docker/demo-seed/`. It includes the demo maps, built-in template, users,
order templates, assets, kernel state and MQTT discovered vehicles.

```bash
sudo mkdir -p /var/lib/rcs-demo/baseline
sudo cp deploy/docker/demo-seed/* /var/lib/rcs-demo/baseline/
sudo DEMO_SNAPSHOT_DIR=/var/lib/rcs-demo/baseline ./demo-reset.sh
```

It is demo data only; the demo admin credentials are intentionally known.
It does not include MinIO `.minio.sys` metadata, so each deployment keeps its
own MinIO credentials.

## 5. Daily reset

Install the systemd units after replacing `/opt/rcs-web` with the real path:

```bash
sudo cp demo-reset.service.example /etc/systemd/system/rcs-demo-reset.service
sudo cp demo-reset.timer.example /etc/systemd/system/rcs-demo-reset.timer
sudo systemctl daemon-reload
sudo systemctl enable --now rcs-demo-reset.timer
```

The timer runs at 04:00 server time and does not catch up missed runs after
a reboot (`Persistent=false`). Check it:

```bash
systemctl list-timers rcs-demo-reset.timer
sudo journalctl -u rcs-demo-reset.service -n 50 --no-pager
```

Manual test (this resets all demo state):

```bash
cd /opt/rcs-web/deploy/docker
sudo DEMO_SNAPSHOT_DIR=/var/lib/rcs-demo/baseline ./demo-reset.sh
```

## 6. What visitors can change

They can use the shared demo account to edit maps, publish, create orders and
change settings. The next daily reset restores the baseline. This is intentional
for a public demo; do not reuse real customer data or production credentials.

The reset briefly interrupts the app while the database and volumes are swapped.
It is not a zero-downtime operation.

After restoring, the reset script puts the demo AGV fleet back into dispatch;
openTCS keeps integration levels in memory and does not persist them in the
kernel volume.
