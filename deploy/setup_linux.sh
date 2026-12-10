#!/usr/bin/env bash
set -euo pipefail

APP_DIR="/opt/wb-desk"
if [[ ! -f "${APP_DIR}/app.py" ]]; then
  echo "请先将项目代码上传至 ${APP_DIR}（不要包含本机 .workbench-data 目录）。"
  exit 1
fi

echo "==> 1. 安装基础运行依赖（Python3 / Nginx / 中文字体）"
dnf install -y python3 python3-pip nginx fontconfig

# 尽量安装支持中俄双语的 TTF 字体（若官方源包名不同，也会在提示里说明）
dnf install -y google-noto-sans-sc-fonts 2>/dev/null \
  || dnf install -y google-noto-sans-cjk-ttc-fonts 2>/dev/null \
  || true

echo "==> 2. 安装可选解码/字体子集库（Pillow / fonttools）"
python3 -m pip install --no-input --upgrade pillow fonttools || true

mkdir -p "${APP_DIR}/.workbench-data" "${APP_DIR}/fonts"
chmod 700 "${APP_DIR}/.workbench-data"

echo "==> 3. 执行云端连通性与环境自检"
python3 -B "${APP_DIR}/deploy/check_cloud_network.py"

echo "==> 4. 配置 systemd 服务"
cp -f "${APP_DIR}/deploy/wb-desk.service" /etc/systemd/system/wb-desk.service
systemctl daemon-reload
systemctl enable --now wb-desk
systemctl restart wb-desk

echo "==> 5. 配置 Nginx 反向代理"
cp -f "${APP_DIR}/deploy/nginx-wb-desk.conf" /etc/nginx/conf.d/wb-desk.conf
# 禁用默认 welcome 配置（若冲突）
if [[ -f /etc/nginx/conf.d/default.conf ]]; then
  mv /etc/nginx/conf.d/default.conf /etc/nginx/conf.d/default.conf.bak
fi
nginx -t
systemctl enable --now nginx
systemctl restart nginx

if command -v firewall-cmd >/dev/null 2>&1 && systemctl is-active --quiet firewalld; then
  firewall-cmd --permanent --add-service=http || true
  firewall-cmd --permanent --add-service=https || true
  firewall-cmd --reload || true
fi

echo "==> 6. 验证工作台健康状态"
sleep 2
curl -fsS -H "Host: localhost:18765" "http://127.0.0.1:18765/api/health" && echo ""
echo "部署完成！请立即打开浏览器访问 http://<服务器公网IP>/#users 设置总账户密码（仅在设置前保持本地未初始化提示）。"
