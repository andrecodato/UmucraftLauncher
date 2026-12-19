#!/usr/bin/env bash
# Atualiza o código do file-server a partir do GitHub, sem scp.
#
#   sudo umucraft-update            # branch main
#   sudo umucraft-update minha-branch
#
# Faz checkout do repo em /opt/umucraft-src, roda os testes do publisher
# com o venv do servidor (se falharem, nada é trocado), copia os scripts,
# atualiza nginx/systemd e reinicia os serviços. Não mexe em pacotes, Samba,
# Cloudflare nem nos dados publicados — pra isso existe o install.sh.
set -euo pipefail

REF="${1:-main}"
SRC=/opt/umucraft-src
UMU_ROOT=/srv/umucraft
GIT_URL="${UMU_GIT_URL:-https://github.com/andrecodato/UmucraftLauncher.git}"

[[ $EUID -eq 0 ]] || { echo "Rode como root: sudo umucraft-update" >&2; exit 1; }
# shellcheck disable=SC1091
[[ -f /etc/umucraft/install.env ]] && source /etc/umucraft/install.env
SAMBA_USER="${SAMBA_USER:?defina SAMBA_USER em /etc/umucraft/install.env}"

if [[ ! -d "$SRC/.git" ]]; then
  echo ">> Clonando $GIT_URL..."
  git clone --quiet "$GIT_URL" "$SRC"
fi
git -C "$SRC" fetch --quiet origin "$REF"
git -C "$SRC" checkout --quiet --force FETCH_HEAD
COMMIT="$(git -C "$SRC" rev-parse --short HEAD)"
D="$SRC/deploy/file-server"
echo ">> Versao: $REF @ $COMMIT"

echo ">> Rodando testes do publisher..."
if ! (cd "$SRC" && "$UMU_ROOT/venv/bin/python3" -m unittest discover -s deploy/file-server/tests >/tmp/umucraft-update-tests.log 2>&1); then
  tail -n 40 /tmp/umucraft-update-tests.log
  echo "!! Testes falharam — nada foi alterado." >&2
  exit 1
fi

"$UMU_ROOT/venv/bin/pip" install --quiet --upgrade watchdog flask waitress

install -o "$SAMBA_USER" -g "$SAMBA_USER" -m 0644 "$D/publisher.py" "$D/watcher.py" "$D/pull-launcher-release.py" "$UMU_ROOT/"
install -d -o "$SAMBA_USER" -g "$SAMBA_USER" "$UMU_ROOT/admin"
install -o "$SAMBA_USER" -g "$SAMBA_USER" -m 0644 "$D/admin/app.py" "$UMU_ROOT/admin/app.py"
install -m 0755 "$D/update-server.sh" /usr/local/sbin/umucraft-update

for unit in umucraft-watcher.service umucraft-admin.service umucraft-launcher-pull.service; do
  sed "s#{{UMU_ROOT}}#$UMU_ROOT#g; s#{{SAMBA_USER}}#$SAMBA_USER#g" "$D/$unit" > "/etc/systemd/system/$unit"
done
cp "$D/umucraft-launcher-pull.timer" /etc/systemd/system/
systemctl daemon-reload

cp /etc/nginx/sites-available/umucraft.conf /etc/nginx/sites-available/umucraft.conf.bak 2>/dev/null || true
cp "$D/nginx-umucraft.conf" /etc/nginx/sites-available/umucraft.conf
if nginx -t 2>/dev/null; then
  systemctl reload nginx
else
  echo "!! nginx -t falhou com a config nova — restaurando a anterior." >&2
  cp /etc/nginx/sites-available/umucraft.conf.bak /etc/nginx/sites-available/umucraft.conf
  nginx -t && systemctl reload nginx
fi

systemctl restart umucraft-admin
if systemctl is-enabled --quiet umucraft-watcher 2>/dev/null; then
  systemctl restart umucraft-watcher
fi

echo "$COMMIT" > "$UMU_ROOT/.deployed-commit"
echo ">> Pronto: $COMMIT no ar."
for svc in nginx umucraft-admin umucraft-watcher umucraft-launcher-pull.timer; do
  printf "   %-32s %s\n" "$svc" "$(systemctl is-active "$svc" 2>/dev/null || true)"
done
