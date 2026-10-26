#!/usr/bin/env bash
# One-time setup of the hosted Receipts service on a fresh Ubuntu 22.04/24.04 EC2 instance.
#
#   sudo DOMAIN=receipts.example.com REPO=https://github.com/<you>/receipts.git bash deploy/ec2-setup.sh
#
# Installs Docker + gVisor (runsc), Python, Caddy (HTTPS), creates the `receipts` user,
# installs the app into /opt/receipts and starts it as a systemd service.
# Re-running is safe: it updates the code and restarts the service.
set -euo pipefail

DOMAIN="${DOMAIN:?set DOMAIN=your.domain}"
REPO="${REPO:?set REPO=https://github.com/<you>/receipts.git}"
BRANCH="${BRANCH:-main}"
APP=/opt/receipts

[[ $EUID -eq 0 ]] || { echo "run with sudo" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

echo "==> packages"
apt-get update -y
apt-get install -y ca-certificates curl gnupg git python3 python3-venv python3-pip \
  debian-keyring debian-archive-keyring apt-transport-https ufw

echo "==> docker"
if ! command -v docker >/dev/null; then
  # get.docker.com lags behind new Ubuntu releases; Ubuntu's own docker.io works too.
  curl -fsSL https://get.docker.com | sh || apt-get install -y docker.io
fi
systemctl enable --now docker

echo "==> gVisor (runsc)"
if ! command -v runsc >/dev/null; then
  curl -fsSL https://gvisor.dev/archive.key | gpg --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
  echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
    > /etc/apt/sources.list.d/gvisor.list
  apt-get update -y && apt-get install -y runsc
  runsc install            # registers the runtime in /etc/docker/daemon.json
  systemctl restart docker
fi
docker run --rm --runtime=runsc hello-world >/dev/null && echo "    gVisor works"

echo "==> caddy"
if ! command -v caddy >/dev/null; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
  apt-get update -y && apt-get install -y caddy
fi

echo "==> user + folders"
id receipts >/dev/null 2>&1 || useradd --system --create-home --home-dir "$APP" --shell /usr/sbin/nologin receipts
usermod -aG docker receipts
install -d -o receipts -g receipts -m 750 /var/lib/receipts /var/lib/receipts/worktrees
install -d -m 750 /etc/receipts

echo "==> code"
if [[ -d $APP/app/.git ]]; then
  sudo -u receipts git -C "$APP/app" fetch --depth 1 origin "$BRANCH"
  sudo -u receipts git -C "$APP/app" reset --hard FETCH_HEAD
else
  sudo -u receipts git clone --depth 1 --branch "$BRANCH" "$REPO" "$APP/app"
fi
[[ -d $APP/venv ]] || sudo -u receipts python3 -m venv "$APP/venv"
sudo -u receipts "$APP/venv/bin/pip" install --upgrade pip
sudo -u receipts "$APP/venv/bin/pip" install -e "$APP/app"
# The sandbox image is built automatically on the first analysis
# (or prove isolation from Settings -> "Prove the sandbox" as an admin).

echo "==> config"
if [[ ! -f /etc/receipts/env ]]; then
  sed "s/receipts.example.com/$DOMAIN/g" "$APP/app/deploy/env.production.example" > /etc/receipts/env
  KEY=$("$APP/venv/bin/python" -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())")
  sed -i "s|^IRTG_WEB_SECRET_KEY=.*|IRTG_WEB_SECRET_KEY=$KEY|" /etc/receipts/env
  echo "    wrote /etc/receipts/env: fill in the OAuth client id/secret, IRTG_ADMINS and an AI key"
fi
chmod 600 /etc/receipts/env

echo "==> services"
install -m 644 "$APP/app/deploy/receipts.service" /etc/systemd/system/receipts.service
sed "s/receipts.example.com/$DOMAIN/g" "$APP/app/deploy/Caddyfile" > /etc/caddy/Caddyfile
systemctl daemon-reload
systemctl enable --now receipts
systemctl restart receipts caddy

echo "==> firewall (SSH + HTTP/HTTPS only; the app itself listens on 127.0.0.1)"
ufw allow OpenSSH && ufw allow 80/tcp && ufw allow 443/tcp && ufw --force enable

echo
echo "Done. Edit /etc/receipts/env, then: sudo systemctl restart receipts"
echo "Open https://$DOMAIN  (logs: journalctl -u receipts -f)"
