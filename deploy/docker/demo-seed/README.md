# Demo seed

This is the portable public-demo baseline: maps, the built-in template, users,
order templates, audit/history, basemap assets, openTCS state and MQTT discovered
vehicles.

It is demo data, not production data. The admin credentials are intentionally
known and must be changed before any non-demo use.

## Install

```bash
sudo mkdir -p /var/lib/rcs-demo/baseline
sudo cp deploy/docker/demo-seed/* /var/lib/rcs-demo/baseline/
sudo DEMO_SNAPSHOT_DIR=/var/lib/rcs-demo/baseline \
  deploy/docker/demo-reset.sh
```

The seed deliberately excludes MinIO's `.minio.sys` metadata, so the target
deployment keeps its own MinIO users and credentials.
