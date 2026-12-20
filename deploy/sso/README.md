# deploy/sso —— 边缘鉴权的第二个形态：**Casdoor（OIDC IdP） + oauth2-proxy（forward_auth 桥）**

> 2026-12-20 起生效（ADR-067）。**Authelia 退役**（容器已 `docker stop`，保留 24–72h 以便回滚）。
> ⚠️ 本目录只有模板/命令形状；**所有密钥、口令、client secret 只在服务器上 0600 文件里**，永不入仓。

## 拓扑

```
浏览器 → Caddy（宿主 `caddy-for-ols`，host 网络）
              ├─ /oauth2/*      → 127.0.0.1:4180  (oauth2-proxy，docker，host 网络)
              ├─ 其余 auth 域名 → 127.0.0.1:8000  (Casdoor，systemd `casdoor.service`)
              └─ 业务站         → forward_auth 127.0.0.1:4180/oauth2/auth
                                      └─ copy_headers: X-Auth-Request-Preferred-Username>Remote-User
                                                        X-Auth-Request-Groups>Remote-Groups
                                                        X-Auth-Request-Email>Remote-Email
```

- **Casdoor**：`/opt/casdoor/casdoor`（v4.38.0 官方 release 二进制）+ `conf/app.conf`（0600）→ 连**本机 PG**
  `kaoyan-vocab-db` 里的独立库 `casdoor`（角色 `casdoor_app`，`CONNECTION LIMIT 20`）。
  systemd unit：`User=casdoor`、`MemoryMax=256M`、**`CPUQuota=150%`**（密码哈希是 CPU 密集，内存上限挡不住它打满 4 核）、
  `GOGC=25`、`GOMEMLIMIT=200MiB`，**监听 `127.0.0.1:8000`**（`app.conf` 的 `httpaddr = 127.0.0.1`；
  ADR-068 之前是 `0.0.0.0`，全靠云安全组兜底 —— 拿 `ss -lntp | grep 8000` 验，别信"安全组挡住了"）。
- **oauth2-proxy**：`quay.io/oauth2-proxy/oauth2-proxy:v7.6.0`，`--network host`，只绑 `127.0.0.1:4180`；
  会话存 `sso-redis`（独立 redis:7-alpine，`127.0.0.1:6380`，DB 1）。
- **env / secret 落点**（全部 0600，root）：

  | 文件 | 内容 |
  |---|---|
  | `/root/idp/pg_pass` | `casdoor_app` 的 PG 密码 |
  | `/root/idp/casdoor_admin_pass` | Casdoor 控制台 `admin`（built-in）口令 |
  | `/root/idp/sso_app_secret.json` | OIDC 应用 `zhu-sso` 的 `clientId` / `clientSecret` |
  | `/root/idp/oauth2-proxy.env` | oauth2-proxy 的全部 `OAUTH2_PROXY_*`（含 cookie secret） |
  | `/root/idp/zhu_pass` · `/root/idp/testmember_pass` | 迁移期两个账号的初始口令 |
  | `/root/idp/invitation.txt` | **注册邀请码**（Casdoor Invitation `zhulab/math2026`，quota 20） |

## 关键配置（踩过的坑，别改回去）

| 项 | 值 | 为什么 |
|---|---|---|
| Casdoor Application | `admin/zhu-sso`，organization `zhulab` | **不能把用户放进 `built-in` 组织** —— 那里的人全是 Casdoor 全局管理员 |
| `tokenFormat` | **`JWT-Custom`** + `tokenFields=["Name","Email","Groups"]` + `tokenAttributes` 加 `preferred_username` / `email_verified` | `JWT` 出来的 id_token 没有 `preferred_username`，oauth2-proxy 的 `PreferredUsername` 就是空 ⇒ `Remote-User` 无人可填（实测）；`JWT-Empty` 还缺 email ⇒ callback 500 |
| `tokenGroupFormat` | `Name` | 否则 groups claim 是 `zhulab/admins`，`allowed_groups=admins` 匹配不上 |
| `disableSelfSignup` | `true`（+ `enableSignUp=true`） | 只允许**邀请码**注册（`/api/signup` 没 invitationCode ⇒ 直接拒） |
| signup item `Email` 的 `rule` | 目前 **`No verification`** | **待办**：配好外部 SMTP provider 后改回 `Normal`，把邮箱验证开回来 |
| oauth2-proxy `--oidc-groups-claim` | `groups` | Casdoor 的 group claim 就叫 groups |
| oauth2-proxy `--skip-oidc-discovery` | true + `--login-url/--redeem-url/--oidc-jwks-url` 指向 `https://auth.zhu2006.xyz:8443/...` | 切流前 discovery 会打到旧 Authelia；跳过它启动不依赖外网 |
| `--whitelist-domain` | `.zhu2006.xyz,.zhu2006.xyz:8443` | **必须带 `:8443`**，否则 8443 的 rd 全被拒（实测） |
| `--cookie-domain` | `.zhu2006.xyz` | RFC6265 cookie 不分端口，443/8443 共享 |
| Caddy `redir` 的 rd | `{scheme}://{http.request.hostport}{uri}` | 用 `{http.request.host}` 会丢 `:8443`（实测丢过） |
| Caddy 的 `request_header -Remote-*` 与 `-X-Auth-Request-*` | **必须写在 `route { }` 里（与 forward_auth 同一个 route）** | Caddy 默认指令序里 `handle` 排在 `route` **之前** ⇒ 顶层 route 的 forward_auth 根本不跑（实测：DSH 站 302 到了 dsh 一键入口） |
| 保留名 | `owner` / `local` / `root` / `system` / **`admin`** 在 Casdoor 里已建号且 `isForbidden=true`；后端 `bridge/auth.py` 的 `RESERVED_REMOTE_USERS` 与 `coach/auth.py` 的 `RESERVED_PROXY_USERS` 也各自 403 | `owner` 是历史数据归属名（`ADMIN_USER`），谁注册到它就等于领走主任的全部作答；`admin` 是 Casdoor 全局管理员的默认名 |

## 备份（ADR-068，**root-only**）

`casdoor` 库里是**全部用户 / 组 / 邀请码 / 应用配置** —— 它不在 `deploy/backup.timer` 那套里
（那套跑在 `math-drill` 用户下，而进 PG 容器要 root）。

| 文件（仓库模板） | 线上落点 |
|---|---|
| `deploy/sso/casdoor-backup.sh` | `/usr/local/sbin/casdoor-backup`（0755，**不含任何凭据**） |
| `deploy/sso/casdoor-backup.service` | `/etc/systemd/system/casdoor-backup.service`（oneshot） |
| `deploy/sso/casdoor-backup.timer` | `/etc/systemd/system/casdoor-backup.timer`（每日 04:20，`Persistent=true`） |

```bash
systemctl list-timers casdoor-backup.timer          # 下次什么时候跑
systemctl start casdoor-backup.service              # 立刻跑一次
ls -l /var/backups/casdoor/                         # 应见 casdoor-<TS>.sql.gz（0600，root）
zcat /var/backups/casdoor/casdoor-*.sql.gz | head   # 抽一眼是不是 SQL
```

- **不读口令**：容器内 `local`（unix socket）是 trust，`casdoor_app` 又是 `casdoor` 库的 owner
  ⇒ `pg_dump -U casdoor_app -d casdoor` 直接跑（也正因如此，脚本里没有 `/root/idp/pg_pass`）。
- 保留最近 **7** 份（`umask 077`，目录 0700）。
- 恢复（新库或原地）：`docker exec -i kaoyan-vocab-db psql -U kaoyan -d casdoor < <(zcat <备份>)`。

## 日常操作

```bash
# 邀请码（文件里是明文码）
ssh root@<server> 'cat /root/idp/invitation.txt'
# 看当前用户（用 admin 口令 GET /api/get-users?owner=zhulab —— 需要 Casdoor 控制台会话）
ssh root@<server> 'docker logs oauth2-proxy --tail 20'   # 登录/拒绝都在这里
systemctl status casdoor; docker ps | grep -E "oauth2-proxy|sso-redis"
ss -lntp | grep -E "8000|4180"    # 两者都必须只见 127.0.0.1（ADR-068）
systemctl show casdoor -p CPUQuotaPerSecUSec -p MemoryMax   # 1.5s / 256M
```

**注册入口（只有这一条路）**：`https://auth.zhu2006.xyz:8443/signup/zhu-sso?invitationCode=<邀请码>`
（邀请码明文在 `/root/idp/invitation.txt`，Casdoor Invitation `zhulab/math2026`，quota 20，有效期到 2027-06-30）。

- **研数本身没有注册接口**（`bridge/`、`coach/`、`frontend/` 里 0 个 signup 路由）：身份完全外包给 Casdoor。
- **登录页上没有「注册」链接**：`application zhu-sso` 的 `disableSelfSignup=true` ⇒ Casdoor 前端 `LoginPage`
  的 `Signup link` 分支直接 `return null`。`/signup`（不带 applicationName）会落到 `app-built-in` ⇒ 服务端
  回 `signup-disabled`（已实测），所以**不要发不带应用名的 `/signup`**。
- **`zhu-sso` 的 signupItems 里没有 `Invitation code` 项** ⇒ 注册页表单上**没有邀请码输入框**，
  邀请码必须由 URL 的 `?invitationCode=` 带进去（前端 `u.get("invitationCode")` 取值并 `get-invitation-info` 校验，
  为空的时页面直接显示 "The application does not allow to sign up new account"）。
  表单字段：Username / Display name / Password / Confirm password / Email（邮箱当前不校验）。

新用户自动进 `zhulab/members` 组 ⇒ 能进研数、**进不了 4 个私有 DSH 站**（`allowed_groups=admins`）。
实测（2026-12-20）：带邀请码 `POST /api/signup` → `{"status":"ok","data":"zhulab/<user>"}`，组 `zhulab/members`、非 admin。
**要发链接给别人的话，就是上面那条带 `?invitationCode=` 的完整 URL**（码是凭据，别贴到公开的地方）。

**管理员**：`zhu`（`zhulab/admins` + `zhulab/members`）→ Casdoor 组 `admins` ⇒ `Remote-Groups` 含 admins
⇒ 后端 `Principal.admin=True`（ADR-066）。加第二个管理员 = 在 Casdoor 里把他拉进 `admins` 组（**一处**，不再两处）。

**PG 口令**：`casdoor_app` 的口令只在 `/root/idp/pg_pass` 与 `/opt/casdoor/conf/app.conf`（都 0600）。
轮换 = `ALTER ROLE casdoor_app PASSWORD '…'` → 改 `app.conf` 的 `dataSourceName` → `systemctl restart casdoor`
→ 用 `e2e.py zhu` 复验登录链（2026-12-20 按"泄漏即轮换"实际走过一次）。

**SMTP 待办**：Casdoor 控制台 → Providers → Email 建一个（Resend/腾讯 SES/阿里云邮件推送），
再把 Application `zhu-sso` 的 signup item `Email` 的 rule 从 `No verification` 改回 `Normal`
（同时恢复 `emailVerified` 的校验链路；oauth2-proxy 已在 `--insecure-oidc-allow-unverified-email` 未开的情况下
会因为 `email_verified` 缺失/假而拒登录，所以改回 `Normal` 前**不要**先把已建用户的 `emailVerified` 清掉）。

## 回滚（10 秒）

```bash
cp -a /root/obsidian-livesync/Caddyfile.bak-20261220-201859-pre-casdoor /root/obsidian-livesync/Caddyfile
# ⚠️ 就地重写同一 inode（单文件 bind mount，`cp` 到同名文件是原地写，OK）
docker exec caddy-for-ols caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker exec caddy-for-ols caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
docker start authelia           # 旧 IdP
```
（`oauth2-proxy`/`sso-redis`/`casdoor` 可留着不停；回滚只是把 Caddy 指回 9091。）
