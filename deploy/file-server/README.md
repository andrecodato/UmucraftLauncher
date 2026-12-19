# Umucraft Launcher — File Server (Proxmox LXC)

Servidor de atualizações do launcher. Hoje roda no **LXC CT `umucraft-updater`**
(`192.168.201.26`), exposto em `https://umucraft-updates.codato.dev` pelo
Cloudflare Tunnel.

**Dia a dia:** exporte o pack no ATLauncher como `.zip`, abra
`https://umucraft-updates.codato.dev/admin/`, arraste o zip no perfil, confira
a prévia e clique em **Publicar no beta** ou **Publicar no estável**. Sem
VPN, sem Samba e sem editar JSON.

---

## Como funciona

```
 navegador ──upload em pedaços──▶ painel /admin/ (Flask, 127.0.0.1:8787)
                                      │  extrai, hasheia, mostra o diff
                                      ▼
                                publisher.py ──▶ www/objects/ab/abcdef…     (cada arquivo 1x, por sha1)
                                      │          www/profiles/<P>/releases/<id>/files.json, version.json, …
                                      │          state/site.json + channels.json
                                      ▼
                     www/manifest.json (estável) + www/manifest-beta.json (beta)
                                      │
 nginx ──▶ Cloudflare Tunnel ──▶ launcher (baixa só os arquivos que mudaram)
```

- **Releases imutáveis.** Cada publicação vira uma release com id
  (`20261219-153000`). Nada é sobrescrito: rollback é apontar o canal pra
  uma release anterior (um clique no painel).
- **Canais.** `stable` (todo mundo) e `beta` (quem marcar "Beta" nas
  configurações do launcher). Perfil sem release beta própria serve o
  estável no beta também. **Promover** leva a release beta pro estável sem
  reenviar nada.
- **Download incremental.** O launcher ≥ 1.2.0 lê o `files.json` da release
  e baixa só os objetos que ainda não tem. Trocar 1 mod num pack de 600MB
  custa o tamanho daquele mod. Launchers antigos continuam funcionando: cada
  release também gera `mods-<md5>.zip`/`extras-<md5>.zip` (desligável com
  `UMU_LEGACY_ZIPS=0` quando todo mundo tiver atualizado).
- **O manifest é gerado.** `manifest.json` é saída de `state/site.json`
  (notícias, nome, tags, host/porta) + `state/channels.json` (release de
  cada canal). Edite pelo painel; editar o `manifest.json` na mão é
  sobrescrito na próxima publicação.
- **Limpeza.** Mantém as últimas `UMU_KEEP_RELEASES` (10) por perfil mais
  qualquer uma que esteja num canal. Zip legado de release fora de canal é
  apagado (é remontado dos objects se ela voltar a ser ativada). Objects sem
  referência são apagados. Roda a cada publicação e pelo botão no painel.

Arquivos:

| Arquivo | O quê |
|---|---|
| `publisher.py` | Núcleo: releases, objects, canais, diff, GC, migração do formato antigo |
| `admin/app.py` | Painel web (upload, prévia, releases, notícias, logs) |
| `watcher.py` | **Opcional/legado:** publica a pasta Samba quando ela muda |
| `pull-launcher-release.py` | Baixa o `.exe` novo do launcher das GitHub Releases (timer 5 min) |
| `update-server.sh` | Instalado como `umucraft-update`: atualiza o código do servidor via git |
| `tests/` | Testes do publisher e do painel |

---

## Instalação nova

```bash
ssh root@192.168.201.26
git clone https://github.com/andrecodato/UmucraftLauncher.git /opt/umucraft-src
cd /opt/umucraft-src/deploy/file-server
SAMBA_USER=andrecodato WITH_SAMBA=0 ./install.sh
```

`SAMBA_USER` é só o usuário dono dos arquivos/serviços (nome histórico).
`WITH_SAMBA=0` pula Samba e watcher; omita pra manter o fluxo antigo de
pasta de rede funcionando em paralelo.

Depois:

1. **Senha do painel** (camada extra mesmo com o Access abaixo):
   ```bash
   htpasswd -c /etc/nginx/.htpasswd-umucraft-admin admin
   nginx -t && systemctl reload nginx
   ```
2. **Cloudflare Tunnel**, **Access** e **Cache Rule** (seções abaixo).

## Atualizar o servidor (já instalado)

```bash
ssh root@192.168.201.26
umucraft-update          # ou: umucraft-update nome-da-branch
```

Faz checkout do repo, **roda os testes do publisher antes** (se falharem,
nada é trocado), copia os scripts, atualiza nginx/systemd e reinicia os
serviços. O commit no ar aparece no rodapé de Serviços do painel.

Primeira vez num servidor que tinha a versão antiga (sem `umucraft-update`):

```bash
ssh root@192.168.201.26
git clone https://github.com/andrecodato/UmucraftLauncher.git /opt/umucraft-src
cd /opt/umucraft-src/deploy/file-server
SAMBA_USER=andrecodato ./install.sh   # idempotente; mantém Samba como estava
```

Na primeira subida, o `publisher` importa o `manifest.json` existente:
notícias e host/porta vão pro `state/site.json`, e o que estava publicado
vira uma release `legacy-…` (formato antigo, zip). **Nada muda pros players
até a primeira publicação nova.**

---

## Cloudflare

### Tunnel

```bash
cloudflared tunnel login
cloudflared tunnel create umucraft-updates
cloudflared tunnel route dns umucraft-updates umucraft-updates.codato.dev
```

Copie credentials + cert para `/etc/cloudflared/`, use
`cloudflared-config.yml.example` como base de `/etc/cloudflared/config.yml`:

```bash
cloudflared --config /etc/cloudflared/config.yml service install
systemctl enable --now cloudflared
```

Se migrou de outro host (ex. o Raspberry antigo), **pare** o `cloudflared`
lá antes — dois conectores no mesmo túnel brigam.

### Access (login no painel)

Zero Trust → Access → Applications → **Add an application** → Self-hosted:

- Domain: `umucraft-updates.codato.dev`, path `admin`
- Policy: Allow → Emails → seu e-mail (login com Google ou código por e-mail)

Gratuito até 50 usuários. O painel fica atrás de login do Cloudflare antes
mesmo de chegar no servidor; o basic auth do nginx continua como segunda
camada. **Não** proteja o resto do host — o launcher precisa de
`/manifest.json`, `/objects/` e `/profiles/` públicos.

### Cache Rule (importante pra banda do servidor)

Os objects não têm extensão (`/objects/ab/abcdef…`) e o Cloudflare, por
padrão, só guarda na borda arquivos com extensão conhecida. Sem esta regra
todo download de player bate no servidor de casa.

Caching → Cache Rules → **Create rule**:

- When: `Hostname equals umucraft-updates.codato.dev` **and**
  (`URI Path starts with /objects/` **or** `URI Path contains /releases/`)
- Then: **Eligible for cache**, Edge TTL: **Use cache-control header if
  present** (o nginx manda `max-age=1 ano, immutable`)

É seguro guardar pra sempre: o conteúdo de um caminho desses nunca muda
(o nome é o hash, ou a pasta é de uma release imutável). Os manifests vão
com `Cache-Control: no-cache`.

### Limite de upload

O Cloudflare (plano free) corta requisição acima de **100MB**. O painel
manda o zip em pedaços de 32MB e retoma de onde parou se a conexão cair,
então pack de qualquer tamanho funciona.

---

## Backup (Proxmox)

Tudo que importa está no container (`/srv/umucraft`: `state/`, `www/`).
No host Proxmox: Datacenter → Backup → **Add**: selecione o CT
`umucraft-updater`, modo **Snapshot**, diário, retenção de 7. Os objects
são deduplicados por hash, então o backup cresce pouco por release.

Restaurar só o estado (ex: apagou um perfil sem querer): os releases
continuam em disco até o GC; recrie o perfil com o mesmo nome no painel e
ative a release desejada.

---

## Fluxo antigo: pasta Samba (opcional)

Continua funcionando se instalado com `WITH_SAMBA=1` (padrão do
`install.sh`): arrastar o pack em `\\192.168.201.26\modpacks\<Perfil>\`
(pasta solta ou `modpack.zip` na raiz). O `watcher.py` agora publica pelo
mesmo `publisher` — vira release, aparece no painel, dá rollback.

- Canal: `UMU_WATCHER_CHANNEL` em `/etc/umucraft/watcher.env` (`stable`
  por padrão, como antes; `beta` é mais seguro).
- O watcher só publica quando a pasta **muda**. Reiniciar o serviço não
  republica uma pasta velha por cima de uma release feita no painel.
- Painel → perfil → "Publicar o conteúdo atual da pasta Samba" força.
- Desligar de vez: `systemctl disable --now umucraft-watcher smbd`.

Pela VPN use o IP (`\\192.168.201.26\modpacks`), NetBIOS não atravessa.
Credencial presa no Windows: `cmdkey /delete:192.168.201.26` e
`net use * /delete /y`.

---

## Logs / troubleshooting

```bash
journalctl -u umucraft-admin -f
journalctl -u umucraft-watcher -f
journalctl -u umucraft-launcher-pull -f
journalctl -u cloudflared -f
systemctl start umucraft-launcher-pull   # forçar checagem de release do launcher
```

Os mesmos logs aparecem no painel (Visão geral → Logs).

Testes do servidor (no container ou no PC, da raiz do repo):

```bash
/srv/umucraft/venv/bin/python3 -m unittest discover -s deploy/file-server/tests -v
```

## Release do launcher (.exe)

Independe do resto: bump `version` + tag `vX.Y.Z` → GitHub Actions publica a
release → `umucraft-launcher-pull` (timer de 5 min) baixa para
`www/launcher/`. Fallback manual: `npm run publish-launcher`.
