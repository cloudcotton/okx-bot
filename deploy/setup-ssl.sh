#!/usr/bin/env bash
# OKX Bot — 可选：为 nginx 配置 HTTPS（自签名证书）
#
# 若已有域名，推荐改用 certbot：
#   sudo apt install certbot python3-certbot-nginx
#   sudo certbot --nginx -d your.domain.com
#
# 此脚本生成自签名证书，适合内网/IP 直连场景。
# 浏览器会显示"证书不受信任"警告，点击"继续"即可访问。

set -euo pipefail

[[ $EUID -ne 0 ]] && echo "请以 sudo 运行" && exit 1

CERT_DIR="/etc/nginx/ssl/okx-bot"
DOMAIN="${1:-$(hostname -I | awk '{print $1}')}"

mkdir -p "${CERT_DIR}"

echo "[INFO] 生成自签名证书（有效期 10 年）…"
openssl req -x509 -nodes -days 3650 \
    -newkey rsa:2048 \
    -keyout "${CERT_DIR}/privkey.pem" \
    -out    "${CERT_DIR}/fullchain.pem" \
    -subj "/C=CN/ST=Local/L=Local/O=OKXBot/CN=${DOMAIN}"

chmod 600 "${CERT_DIR}/privkey.pem"
echo "[INFO] 证书已生成: ${CERT_DIR}/"

# 写入 HTTPS nginx 配置（覆盖已有的 HTTP 版本）
NGINX_CONF="/etc/nginx/sites-available/okx-bot"
cat > "${NGINX_CONF}" <<EOF
server {
    listen 443 ssl;
    server_name _;

    ssl_certificate     ${CERT_DIR}/fullchain.pem;
    ssl_certificate_key ${CERT_DIR}/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;
    ssl_ciphers         HIGH:!aNULL:!MD5;

    auth_basic "OKX Bot — 请登录";
    auth_basic_user_file /etc/nginx/.htpasswd-okx-bot;

    location / {
        proxy_pass         http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host              \$host;
        proxy_set_header X-Real-IP         \$remote_addr;
        proxy_set_header X-Forwarded-For   \$proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto \$scheme;
        proxy_read_timeout  60s;
        proxy_send_timeout  60s;
    }

    location ~ /\. { deny all; }
}

# HTTP → HTTPS 重定向
server {
    listen 80;
    server_name _;
    return 301 https://\$host\$request_uri;
}
EOF

nginx -t && systemctl reload nginx
echo "[INFO] HTTPS 配置已生效"
echo "[INFO] 访问: https://${DOMAIN}/"
