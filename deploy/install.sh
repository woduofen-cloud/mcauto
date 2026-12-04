#!/usr/bin/env bash
# mcauto 一键部署（Debian/Ubuntu，root 执行）
#   curl -fsSL https://your-host/install.sh | bash
# 或本地:  bash deploy/install.sh
set -euo pipefail

MC_USER="${MC_USER:-mc}"
MC_HOME="${MC_HOME:-/srv/mcauto}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

echo "== 1/6 安装系统依赖"
if command -v apt-get >/dev/null 2>&1; then
  apt-get update -qq
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv python3-pip curl ca-certificates
elif command -v dnf >/dev/null 2>&1; then
  dnf install -y python3 python3-pip curl ca-certificates
else
  echo "未知发行版，请手动安装 python3 (>=3.10) + pip" >&2
fi

echo "== 2/6 创建用户 $MC_USER 与目录 $MC_HOME"
id -u "$MC_USER" >/dev/null 2>&1 || useradd -r -m -d "/home/$MC_USER" -s /bin/bash "$MC_USER"
mkdir -p "$MC_HOME" "$MC_HOME/servers" "$MC_HOME/jdk" "$MC_HOME/cache"
chown -R "$MC_USER:$MC_USER" "$MC_HOME"

echo "== 3/6 安装 mcauto 到虚拟环境"
python3 -m venv "$MC_HOME/.venv"
"$MC_HOME/.venv/bin/pip" install -q --upgrade pip setuptools wheel
# 带 web 附加依赖；某些老 pip 不认 "路径[extras]" 的写法，失败就退回手动装
if ! "$MC_HOME/.venv/bin/pip" install -q "${REPO_DIR}[web]" 2>/dev/null; then
  "$MC_HOME/.venv/bin/pip" install -q "$REPO_DIR"
  "$MC_HOME/.venv/bin/pip" install -q "fastapi>=0.110" "uvicorn>=0.27"
fi
printf '%s\n' 'mcauto-managed-venv-v1' > "$MC_HOME/.venv/.mcauto-managed-install"
ln -sf "$MC_HOME/.venv/bin/mcauto" /usr/local/bin/mcauto
chown -R "$MC_USER:$MC_USER" "$MC_HOME/.venv"

echo "== 4/6 把数据目录挂到 $MC_USER 的默认位置"
# 默认数据目录是 ~/.mcauto，直接软链到 MC_HOME，这样不设环境变量也能找到服务器
MC_USER_HOME="$(getent passwd "$MC_USER" | cut -d: -f6)"
rm -rf "$MC_USER_HOME/.mcauto"
ln -sfn "$MC_HOME" "$MC_USER_HOME/.mcauto"
chown -h "$MC_USER:$MC_USER" "$MC_USER_HOME/.mcauto"

echo "== 5/6 安装 systemd 模板单元"
install -m 644 "$REPO_DIR/deploy/mcauto@.service" /etc/systemd/system/mcauto@.service
systemctl daemon-reload

echo "== 6/6 完成"
cat <<EOF

装好了。

  切换成服务器用户:   su - $MC_USER
  搜索整合包:         mcauto search 优化 --server-only
  安装并启动:         mcauto install <slug> --accept-eula --start
  列出服务器:         mcauto list
  单实例开机自启:     systemctl enable --now mcauto@<服务器名>
  网页面板:           mcauto web --host 0.0.0.0
  查看日志:           mcauto logs <服务器名> -f

  数据目录: $MC_HOME
  注意: 网页面板对外暴露前，务必先设 MCAUTO_TOKEN，或用 Nginx/Caddy 加鉴权 + HTTPS。
EOF
