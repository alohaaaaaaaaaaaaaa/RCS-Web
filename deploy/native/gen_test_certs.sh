#!/bin/bash
# 生成测试用 PKI：CA + 中心服务器证书 + 现场客户端证书（mTLS 演练用）
# 生产环境用企业 CA 签发，这里仅作开发/验收自签。
set -e
DIR=$(cd "$(dirname "$0")" && pwd)/certs
mkdir -p "$DIR"
cd "$DIR"

# CA
if [ ! -f ca.key ]; then
  openssl genrsa -out ca.key 2048 2>/dev/null
  openssl req -x509 -new -nodes -key ca.key -sha256 -days 3650 \
    -subj "/CN=rcs-web-test-ca" -out ca.crt
fi

# 中心服务器证书（SAN 含 localhost/127.0.0.1）
openssl genrsa -out center.key 2048 2>/dev/null
openssl req -new -key center.key -subj "/CN=center" -out center.csr
openssl x509 -req -in center.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 825 -sha256 -out center.crt \
  -extfile <(printf "subjectAltName=DNS:localhost,IP:127.0.0.1")

# 现场客户端证书
openssl genrsa -out site.key 2048 2>/dev/null
openssl req -new -key site.key -subj "/CN=site-001" -out site.csr
openssl x509 -req -in site.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -days 825 -sha256 -out site.crt

rm -f center.csr site.csr
chmod 644 ./*.crt
chmod 600 ./*.key
echo "certs ready:"
ls -l
