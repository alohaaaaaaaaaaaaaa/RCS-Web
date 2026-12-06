#!/bin/bash
# 备份/恢复验证（本机 postgres 容器 pg-otcs-test）
set -e
CT=pg-otcs-test
echo "[1] pg_dump (custom format)"
docker exec "$CT" pg_dump -U opentcs -Fc opentcs > /tmp/opentcs.dump
ls -lh /tmp/opentcs.dump | awk '{print "    dump size:", $5}'

echo "[2] restore into new database"
docker exec "$CT" psql -U opentcs -d postgres -c 'DROP DATABASE IF EXISTS opentcs_restore' >/dev/null
docker exec "$CT" psql -U opentcs -d postgres -c 'CREATE DATABASE opentcs_restore' >/dev/null
docker cp /tmp/opentcs.dump "$CT":/tmp/d.dump >/dev/null
docker exec "$CT" pg_restore -U opentcs -d opentcs_restore /tmp/d.dump >/dev/null 2>&1 || true

echo "[3] verify"
T=$(docker exec "$CT" psql -U opentcs -d opentcs_restore -tAc "select count(*) from pg_tables where schemaname='public'")
U=$(docker exec "$CT" psql -U opentcs -d opentcs_restore -tAc "select count(*) from users")
R=$(docker exec "$CT" psql -U opentcs -d opentcs_restore -tAc "select count(*) from role_permission")
echo "    tables=$T users=$U role_permissions=$R"
if [ "$T" -ge 25 ] && [ "$U" -ge 1 ]; then echo "BACKUP RESTORE PASS"; else echo "BACKUP RESTORE FAIL"; exit 1; fi
