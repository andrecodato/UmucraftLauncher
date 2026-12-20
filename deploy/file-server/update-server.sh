#!/usr/bin/env bash
# Atualiza o código do file-server a partir do GitHub, sem scp.
#
#   umucraft-update                 # branch main
#   umucraft-update minha-branch    # testar uma branch antes do merge
#
# Faz checkout do repo em /opt/umucraft-src, roda os testes do servidor com
# o venv dele (se falharem, nada é trocado), copia os scripts, atualiza
# nginx/systemd e reinicia o painel. Não mexe nos dados publicados.
set -euo pipefail

REF="${1:-main}"
SRC="${UMU_SRC:-/opt/umucraft-src}"
UMU_ROOT=/srv/umucraft
GIT_URL="${UMU_GIT_URL:-https://github.com/andrecodato/UmucraftLauncher.git}"

[[ $EUID -eq 0 ]] || { echo "Rode como root." >&2; exit 1; }
# shellcheck disable=SC1091
source /etc/umucraft/install.env
UMU_USER="${UMU_USER:?defina UMU_USER em /etc/umucraft/install.env}"

if [[ "${UMU_SKIP_FETCH:-0}" != "1" ]]; then
  [[ -d "$SRC/.git" ]] || git clone --quiet "$GIT_URL" "$SRC"
  git -C "$SRC" fetch --quiet origin "$REF"
  git -C "$SRC" checkout --quiet --force FETCH_HEAD
fi
COMMIT="$(git -C "$SRC" rev-parse --short HEAD 2>/dev/null || echo local)"
D="$SRC/deploy/file-server"
echo ">> Versao: $COMMIT"

echo ">> Testes do servidor..."
LOG="$(mktemp)"
if ! (cd "$SRC" && "$UMU_ROOT/venv/bin/python3" -m unittest discover -s deploy/file-server/tests >"$LOG" 2>&1); then
  tail -n 40 "$LOG"
  echo "!! Testes falharam — nada foi alterado." >&2
  exit 1
fi
find "$D" -name __pycache__ -type d -prune -exec rm -rf {} +

install -o "$UMU_USER" -g "$UMU_USER" -m 0644 "$D/publisher.py" "$D/pull-launcher-release.py" "$UMU_ROOT/"
install -d -o "$UMU_USER" -g "$UMU_USER" "$UMU_ROOT/admin"
install -o "$UMU_USER" -g "$UMU_USER" -m 0644 "$D/admin/app.py" "$UMU_ROOT/admin/app.py"
install -m 0755 "$D/update-server.sh" /usr/local/sbin/umucraft-update

for unit in umucraft-admin.service umucraft-launcher-pull.service; do
  sed "s#{{UMU_ROOT}}#$UMU_ROOT#g; s#{{UMU_USER}}#$UMU_USER#g" "$D/$unit" > "/etc/systemd/system/$unit"
done
cp "$D/umucraft-launcher-pull.timer" /etc/systemd/system/
systemctl daemon-reload

conf=/etc/nginx/sites-available/umucraft.conf
cp "$conf" "$conf.bak" 2>/dev/null || true
cp "$D/nginx-umucraft.conf" "$conf"
if ! nginx -t 2>/dev/null; then
  echo "!! nginx -t falhou com a config nova — voltando a anterior." >&2
  cp "$conf.bak" "$conf"
fi
systemctl reload nginx

systemctl restart umucraft-admin
echo "$COMMIT" > "$UMU_ROOT/.deployed-commit"
echo ">> Pronto: $COMMIT no ar."
for svc in nginx umucraft-admin umucraft-launcher-pull.timer cloudflared; do
  printf "   %-30s %s\n" "$svc" "$(systemctl is-active "$svc" 2>/dev/null || true)"
done
