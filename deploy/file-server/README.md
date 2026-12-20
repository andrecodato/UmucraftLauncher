# Umucraft Launcher — File Server (Proxmox LXC)

Servidor de atualizações do launcher, exposto em
`https://umucraft-updates.codato.dev` pelo Cloudflare Tunnel.

**Dia a dia:** exporte o pack no ATLauncher como `.zip`, abra
`https://umucraft-updates.codato.dev/admin/`, arraste o zip no perfil,
confira a prévia e clique em **Publicar no beta** ou **Publicar no estável**.

---

## Como funciona

```
 navegador ──upload em pedaços──▶ painel /admin/ (Flask, 127.0.0.1:8787)
                                      │  extrai, hasheia, mostra o diff
                                      ▼
                                publisher.py ──▶ www/objects/ab/abcdef…     (cada arquivo 1x, por sha1)
                                      │          www/profiles/<P>/releases/<id>/files.json, version.json, mods-list.json
                                      │          state/site.json + state/channels.json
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
- **Download incremental.** O launcher lê o `files.json` da release e baixa
  só os objects que ainda não tem. Trocar 1 mod num pack de 600MB custa o
  tamanho daquele mod.
- **O manifest é gerado** a partir de `state/site.json` (notícias, nome,
  tags, host/porta, editados no painel) e `state/channels.json` (release de
  cada canal). Nunca edite o `manifest.json` à mão.
- **Limpeza.** Mantém as últimas `UMU_KEEP_RELEASES` (10) por perfil, mais
  qualquer uma que esteja num canal, e apaga os objects que nenhuma release
  restante usa. Roda a cada publicação e pelo botão no painel.

| Arquivo | O quê |
|---|---|
| `publisher.py` | Núcleo: releases, objects, canais, diff, GC |
| `admin/app.py` | Painel web (upload, prévia, releases, notícias, logs) |
| `pull-launcher-release.py` | Baixa o `.exe` novo do launcher das GitHub Releases (timer de 5 min) |
| `update-server.sh` | Instalado como `umucraft-update`: atualiza o código via git |
| `install.sh` | Instala tudo num container Debian vazio |
| `tests/` | Testes do publisher e do painel |

---

## Instalação (container novo)

### 1. Criar o LXC no Proxmox

Pela UI (Create CT) ou no host:

```bash
pveam update && pveam available | grep debian-13
pveam download local debian-13-standard_<versão>_amd64.tar.zst
pct create 210 local:vztmpl/debian-13-standard_<versão>_amd64.tar.zst \
  --hostname umucraft-updates --unprivileged 1 \
  --cores 2 --memory 2048 --swap 512 --rootfs local-lvm:32 \
  --net0 name=eth0,bridge=vmbr0,ip=dhcp --onboot 1 --start 1
```

Ajuste id, storage e rede pro seu ambiente. Disco: cada versão nova de um
pack ocupa só os arquivos que mudaram, então 32GB sobra pra vários packs
grandes com histórico.

### 2. Instalar

```bash
pct enter 210
apt-get update && apt-get install -y git
git clone https://github.com/andrecodato/UmucraftLauncher.git /opt/umucraft-src
cd /opt/umucraft-src/deploy/file-server
./install.sh
```

Instala nginx, Python (venv com flask/waitress), cloudflared, cria o usuário
de serviço `umucraft`, `/srv/umucraft`, os serviços `umucraft-admin` e
`umucraft-launcher-pull.timer` e o comando `umucraft-update`. Pode rodar de
novo sem medo.

### 3. Senha do painel

O painel fica protegido pelo basic auth do nginx. Pelo túnel o acesso é
sempre HTTPS, então uma senha longa e aleatória basta:

```bash
openssl rand -base64 24          # gera uma senha; guarde no gerenciador de senhas
htpasswd /etc/nginx/.htpasswd-umucraft-admin admin
```

Já dá pra usar pela rede local: `http://<IP-do-container>/admin/`.

### 4. Cloudflare Tunnel

Tudo pela linha de comando: não passa pelo painel Zero Trust nem pede
cartão.

**Reaproveitando o túnel que já existe** (`umucraft-updates`, do servidor
antigo): copie a pasta `/etc/cloudflared/` do container antigo (o
`config.yml`, o `<TUNNEL_ID>.json` de credenciais e o `cert.pem`) pro novo.
O DNS já aponta pro túnel, então não muda nada no Cloudflare:

```bash
# no container antigo
systemctl disable --now cloudflared
# copie /etc/cloudflared/ pro container novo (scp, pct pull/push, ...), e no novo:
cloudflared --config /etc/cloudflared/config.yml service install
systemctl enable --now cloudflared
```

Não deixe os dois rodando ao mesmo tempo: dois conectores no mesmo túnel
dividem o tráfego entre o servidor velho e o novo.

**Criando um túnel do zero:**

```bash
cloudflared tunnel login                       # abre um link pra autorizar o domínio
cloudflared tunnel create umucraft-updates
mkdir -p /etc/cloudflared
# copia as credenciais com nome fixo, sem precisar digitar o ID do túnel
TUNNEL_ID=$(cloudflared tunnel list -n umucraft-updates -o json \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)[0]["id"])')
cp ~/.cloudflared/"$TUNNEL_ID".json /etc/cloudflared/umucraft-updates.json
cp ~/.cloudflared/cert.pem /etc/cloudflared/
cat > /etc/cloudflared/config.yml <<'YML'
tunnel: umucraft-updates
credentials-file: /etc/cloudflared/umucraft-updates.json
ingress:
  - hostname: umucraft-updates.codato.dev
    service: http://localhost:80
  - service: http_status:404
YML
cloudflared --config /etc/cloudflared/config.yml service install
systemctl enable --now cloudflared
```

Se o `service install` disser que o serviço já existe (sobra de uma
tentativa anterior, por exemplo com token), confira antes com
`systemctl cat cloudflared` que você está no container **novo**, e então
`cloudflared service uninstall` e rode o `service install` de novo.

Com o túnel rodando, o domínio ainda aponta pro servidor antigo. Só vire o
DNS depois de publicar o modpack no painel novo (ver "Ordem pra trocar do servidor antigo"):

```bash
cloudflared tunnel route dns --overwrite-dns umucraft-updates umucraft-updates.codato.dev
```

O `--overwrite-dns` substitui o registro que aponta pro túnel antigo; a
troca vale na hora. Depois disso, desligue o `cloudflared` do container
antigo.

**Não** coloque senha no resto do host: o launcher precisa de
`/manifest.json`, `/objects/`, `/profiles/` e `/launcher/` públicos. Só o
`/admin/` é protegido.

### 5. Cache Rule (importante pra banda de casa)

Os objects não têm extensão (`/objects/ab/abcdef…`) e o Cloudflare, por
padrão, só guarda na borda arquivos com extensão conhecida. Sem esta regra,
todo download de player sai da sua internet.

Caching → Cache Rules → **Create rule**:

- When: `Hostname equals umucraft-updates.codato.dev` **and**
  (`URI Path starts with /objects/` **or** `URI Path contains /releases/`)
- Then: **Eligible for cache**, Edge TTL: usar o `Cache-Control` da origem
  (o nginx manda `max-age` de 1 ano com `immutable`)

É seguro guardar pra sempre: o conteúdo de um caminho desses nunca muda
(o nome é o hash, ou a pasta é de uma release imutável). Os manifests vão
com `Cache-Control: no-cache`.

### 6. Backup

No host Proxmox: Datacenter → Backup → **Add** → CT do updater, modo
Snapshot, diário, retenção 7. Tudo que importa está em `/srv/umucraft`.

---

## Ordem pra trocar do servidor antigo

Os launchers instalados (1.1.x) só entendem o formato antigo, mas se
atualizam sozinhos no boot, antes de ler o manifest. Então:

1. Merge na `main` e tag `v1.2.0` → o GitHub Actions publica a release.
2. Container novo instalado (passos 1–3). O `umucraft-launcher-pull` baixa
   a v1.2.0 pra `www/launcher/` em até 5 min (confira em
   `http://<IP>/launcher/latest.yml`).
3. Pelo painel na rede local: crie o perfil (mesmo nome de antes, pra
   instância dos players continuar a mesma), host/porta, notícias, suba o
   pack e publique no **estável**.
4. Vire o DNS pro túnel novo (`route dns --overwrite-dns`, passo 4) e
   desligue o `cloudflared` do antigo.
5. Cache Rule (passo 5).

Player abre o launcher → atualiza pra 1.2.0 → lê o manifest novo → baixa
só o que não bate com a instância dele (os mods que já tem e batem pelo
hash não são baixados de novo).

---

## Operação

```bash
umucraft-update                  # atualiza o código (branch main), rodando os testes antes
umucraft-update minha-branch     # testar uma branch antes do merge
journalctl -u umucraft-admin -f
journalctl -u umucraft-launcher-pull -f
journalctl -u cloudflared -f
systemctl start umucraft-launcher-pull   # checar release do launcher agora
```

Os logs também aparecem no painel (Visão geral → Logs), junto com o commit
em produção.

Configuração em `/etc/umucraft/umucraft.env` (URL pública, quantas releases
manter); depois de mudar: `systemctl restart umucraft-admin`.

### Upload

O Cloudflare (plano free) corta requisição acima de **100MB**. O painel
manda o zip em pedaços de 32MB e retoma de onde parou se a conexão cair,
então pack de qualquer tamanho funciona.

### Release do launcher (.exe)

Bump `version` + tag `vX.Y.Z` → GitHub Actions publica a release →
`umucraft-launcher-pull` baixa para `www/launcher/`. Fallback manual pra
hotfix: `npm run publish-launcher -- -RemoteHost root@<IP>`.

### Testes

```bash
/srv/umucraft/venv/bin/python3 -m unittest discover -s deploy/file-server/tests -v
```

No PC: `npm run test:server` (publisher) e `npm test` (launcher +
integração com o publisher).
