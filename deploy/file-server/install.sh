#!/usr/bin/env bash
# Instalador do file-server do Umucraft Launcher num container Debian zerado
# (Proxmox LXC). Rode como root a partir desta pasta, dentro de um clone do
# repo (o umucraft-update usa esse clone depois):
#
#   git clone https://github.com/andrecodato/UmucraftLauncher.git /opt/umucraft-src
#   cd /opt/umucraft-src/deploy/file-server && ./install.sh
#
# Idempotente: rodar de novo so reaplica a configuracao.
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UMU_ROOT=/srv/umucraft
UMU_USER="${UMU_USER:-umucraft}"

[[ $EUID -eq 0 ]] || { echo "Rode como root." >&2; exit 1; }

echo ">> Pacotes (nginx, python, git, cloudflared)..."
apt-get update
apt-get install -y nginx python3-venv apache2-utils curl git ca-certificates
if ! command -v cloudflared >/dev/null; then
  install -d -m 0755 /usr/share/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
  echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    > /etc/apt/sources.list.d/cloudflared.list
  apt-get update
  apt-get install -y cloudflared
fi

echo ">> Usuario de servico '$UMU_USER'..."
id "$UMU_USER" &>/dev/null || useradd --system --home-dir "$UMU_ROOT" --shell /usr/sbin/nologin "$UMU_USER"

echo ">> Diretorios em $UMU_ROOT..."
install -d -o "$UMU_USER" -g "$UMU_USER" "$UMU_ROOT" "$UMU_ROOT/admin" "$UMU_ROOT/state" \
  "$UMU_ROOT/uploads" "$UMU_ROOT/drafts" "$UMU_ROOT/www" "$UMU_ROOT/www/objects" \
  "$UMU_ROOT/www/profiles" "$UMU_ROOT/www/launcher"
# O nginx (www-data) le www/; o resto e privado do servico.
chmod 0755 "$UMU_ROOT" "$UMU_ROOT/www"
chmod 0750 "$UMU_ROOT/state" "$UMU_ROOT/uploads" "$UMU_ROOT/drafts"

echo ">> Virtualenv Python..."
[[ -x "$UMU_ROOT/venv/bin/python3" ]] || python3 -m venv "$UMU_ROOT/venv"
"$UMU_ROOT/venv/bin/pip" install --quiet --upgrade pip flask waitress
chown -R "$UMU_USER":"$UMU_USER" "$UMU_ROOT/venv"

mkdir -p /etc/umucraft
printf 'UMU_USER=%s\n' "$UMU_USER" > /etc/umucraft/install.env
if [[ ! -f /etc/umucraft/umucraft.env ]]; then
  cp "$SCRIPT_DIR/config.env.example" /etc/umucraft/umucraft.env
  echo ">> Criado /etc/umucraft/umucraft.env (confira UMU_PUBLIC_BASE_URL)."
fi

echo ">> nginx..."
cp "$SCRIPT_DIR/nginx-umucraft.conf" /etc/nginx/sites-available/umucraft.conf
ln -sf /etc/nginx/sites-available/umucraft.conf /etc/nginx/sites-enabled/umucraft.conf
rm -f /etc/nginx/sites-enabled/default
if [[ ! -f /etc/nginx/.htpasswd-umucraft-admin ]]; then
  # Sem arquivo o nginx recusa o /admin/ com 500; cria vazio ate a senha ser definida.
  install -m 0640 -o root -g www-data /dev/null /etc/nginx/.htpasswd-umucraft-admin
fi
nginx -t
systemctl enable --now nginx
systemctl reload nginx

echo ">> Codigo + servicos (mesmo caminho do umucraft-update)..."
install -m 0755 "$SCRIPT_DIR/update-server.sh" /usr/local/sbin/umucraft-update
UMU_SKIP_FETCH=1 UMU_SRC="$(cd "$SCRIPT_DIR/../.." && pwd)" /usr/local/sbin/umucraft-update
systemctl enable --now umucraft-admin umucraft-launcher-pull.timer

cat <<MSG

======================================================
 Instalado. Falta (veja deploy/file-server/README.md):
======================================================
 1. Senha do painel:
      htpasswd /etc/nginx/.htpasswd-umucraft-admin admin
 2. Tunnel: crie no painel Zero Trust e rode o comando que ele mostra:
      cloudflared service install <TOKEN>
    Public hostname -> http://localhost:80
 3. Cloudflare Access no /admin e Cache Rule pros /objects/.
 4. Abra https://umucraft-updates.codato.dev/admin/ e crie o primeiro perfil.

 Atualizar o codigo depois: umucraft-update
MSG
