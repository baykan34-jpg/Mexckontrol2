#!/usr/bin/env bash
set -euo pipefail

REPO_URL="https://github.com/baykan34-jpg/Mexckontrol2.git"
BRANCH="xtra-auto-execution-safety"
APP_DIR="/opt/xtra-trade-pro"

if [[ "${EUID}" -ne 0 ]]; then
  echo "Run with: sudo bash scripts/install-vps.sh"
  exit 1
fi
if [[ ! -r /etc/os-release ]]; then
  echo "Cannot identify Linux distribution."
  exit 1
fi
. /etc/os-release
if [[ "${ID:-}" != "ubuntu" ]]; then
  echo "This installer currently supports Ubuntu only."
  exit 1
fi

read -r -p "API domain (for example api.example.com): " DOMAIN
if [[ ! "${DOMAIN}" =~ ^[A-Za-z0-9.-]+\.[A-Za-z]{2,}$ ]]; then
  echo "Enter a valid DNS hostname; create an A record pointing to this VPS first."
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y git ca-certificates curl openssl ufw docker.io docker-compose-v2
systemctl enable --now docker

# Preserve SSH access before enabling the firewall.
ufw default deny incoming
ufw default allow outgoing
ufw allow OpenSSH
ufw allow 80/tcp
ufw allow 443/tcp
ufw allow 443/udp
ufw --force enable

if [[ -d "${APP_DIR}/.git" ]]; then
  git -C "${APP_DIR}" fetch origin "${BRANCH}"
  git -C "${APP_DIR}" checkout "${BRANCH}"
  git -C "${APP_DIR}" pull --ff-only origin "${BRANCH}"
else
  mkdir -p "$(dirname "${APP_DIR}")"
  git clone --branch "${BRANCH}" --depth 1 "${REPO_URL}" "${APP_DIR}"
fi

cd "${APP_DIR}"
if [[ ! -f .env ]]; then
  cp .env.vps.example .env
  TOKEN="$(openssl rand -hex 32)"
  sed -i "s#^XTRA_DOMAIN=.*#XTRA_DOMAIN=${DOMAIN}#" .env
  sed -i "s#^XTRA_APP_TOKEN=.*#XTRA_APP_TOKEN=${TOKEN}#" .env
  chmod 600 .env
  echo
  echo "SAVE THIS APP TOKEN NOW — it is required in XTRA TRADE PRO:"
  echo "${TOKEN}"
  echo
else
  echo "Existing .env preserved; check XTRA_DOMAIN and XTRA_APP_TOKEN manually."
fi

docker compose -f docker-compose.vps.yml config --quiet
docker compose -f docker-compose.vps.yml up -d --build
echo
echo "Deployment started. Check:"
echo "  cd ${APP_DIR} && docker compose -f docker-compose.vps.yml ps"
echo "  docker compose -f docker-compose.vps.yml logs --tail=100 worker"
echo "  https://${DOMAIN}/health"
echo
echo "Live trading remains disabled. Do not enable order switches as part of installation."
