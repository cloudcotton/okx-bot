#!/usr/bin/env bash
# OKX Bot — Ubuntu 部署安装脚本
#
# 使用方法：
#   sudo bash deploy/setup.sh
#
# 前置条件：
#   - Ubuntu 20.04 / 22.04 / 24.04
#   - 已将项目目录克隆/上传到 /opt/okx-bot
#   - 已填写 /opt/okx-bot/.env（参考 .env.example）

set -euo pipefail

INSTALL_DIR="/opt/okx-bot"
SERVICE_USER="ubuntu"
NGINX_HTPASSWD="/etc/nginx/.htpasswd-okx-bot"
NGINX_CONF_DEST="/etc/nginx/sites-available/okx-bot"

# ── 颜色输出 ──────────────────────────────────────────────────────────────
info()    { echo -e "\033[0;32m[INFO]\033[0m  $*"; }
warning() { echo -e "\033[0;33m[WARN]\033[0m  $*"; }
error()   { echo -e "\033[0;31m[ERR]\033[0m   $*" >&2; exit 1; }

[[ $EUID -ne 0 ]] && error "请以 root 或 sudo 运行此脚本"

# ── 1. 系统依赖 ────────────────────────────────────────────────────────────
info "安装系统依赖…"
apt-get update -qq
apt-get install -y -qq python3 python3-venv python3-pip nginx apache2-utils

# ── 2. Python 虚拟环境 ─────────────────────────────────────────────────────
info "创建 Python 虚拟环境…"
python3 -m venv "${INSTALL_DIR}/.venv"
"${INSTALL_DIR}/.venv/bin/pip" install --upgrade pip -q
"${INSTALL_DIR}/.venv/bin/pip" install -r "${INSTALL_DIR}/requirements.txt" -q
info "Python 依赖安装完成"

# ── 3. 目录权限 ────────────────────────────────────────────────────────────
info "设置目录权限…"
mkdir -p "${INSTALL_DIR}/logs" "${INSTALL_DIR}/data"
chown -R "${SERVICE_USER}:${SERVICE_USER}" "${INSTALL_DIR}"

# ── 4. systemd 服务 ────────────────────────────────────────────────────────
info "安装 systemd 服务…"

# 将服务文件中的 User 替换为当前配置的用户
sed "s|^User=ubuntu|User=${SERVICE_USER}|" \
    "${INSTALL_DIR}/deploy/okx-bot.service" \
    > /etc/systemd/system/okx-bot.service

systemctl daemon-reload
systemctl enable okx-bot
info "systemd 服务已启用（okx-bot）"

# ── 5. Nginx Basic Auth ────────────────────────────────────────────────────
if [[ ! -f "${NGINX_HTPASSWD}" ]]; then
    info "创建 Nginx Basic Auth 密码文件…"
    read -rp "  请输入后台登录用户名 [admin]: " HTUSER
    HTUSER="${HTUSER:-admin}"
    htpasswd -c "${NGINX_HTPASSWD}" "${HTUSER}"
    chmod 640 "${NGINX_HTPASSWD}"
    chown root:www-data "${NGINX_HTPASSWD}"
    info "密码文件已创建: ${NGINX_HTPASSWD}"
else
    warning "密码文件已存在，跳过创建: ${NGINX_HTPASSWD}"
    read -rp "  是否重新添加/修改用户？[y/N] " RESP
    if [[ "${RESP,,}" == "y" ]]; then
        read -rp "  请输入用户名 [admin]: " HTUSER
        HTUSER="${HTUSER:-admin}"
        htpasswd "${NGINX_HTPASSWD}" "${HTUSER}"
    fi
fi

# ── 6. Nginx 站点配置 ─────────────────────────────────────────────────────
info "配置 Nginx 反向代理…"
cp "${INSTALL_DIR}/deploy/nginx-okx-bot.conf" "${NGINX_CONF_DEST}"

if [[ ! -L /etc/nginx/sites-enabled/okx-bot ]]; then
    ln -s "${NGINX_CONF_DEST}" /etc/nginx/sites-enabled/okx-bot
fi

# 禁用 default 站点（避免端口冲突，可选）
if [[ -L /etc/nginx/sites-enabled/default ]]; then
    warning "检测到 nginx default 站点，如需独占 80 端口请手动删除 /etc/nginx/sites-enabled/default"
fi

nginx -t
systemctl reload nginx
info "Nginx 配置已生效"

# ── 7. 检查 .env ──────────────────────────────────────────────────────────
if [[ ! -f "${INSTALL_DIR}/.env" ]]; then
    warning ".env 文件不存在！请复制 .env.example 并填写 OKX API 密钥后再启动服务"
    warning "  cp ${INSTALL_DIR}/.env.example ${INSTALL_DIR}/.env"
    warning "  vim ${INSTALL_DIR}/.env"
else
    info "检测到 .env 文件"
fi

# ── 完成 ──────────────────────────────────────────────────────────────────
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo "  安装完成！"
echo ""
echo "  启动服务："
echo "    sudo systemctl start okx-bot"
echo ""
echo "  查看日志："
echo "    sudo journalctl -u okx-bot -f"
echo ""
echo "  重启服务："
echo "    sudo systemctl restart okx-bot"
echo ""
echo "  访问后台（需通过浏览器输入账号密码）："
SERVER_IP=$(hostname -I | awk '{print $1}')
echo "    http://${SERVER_IP}/"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
