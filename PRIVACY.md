# 隐私政策与零遥测声明（PRIVACY.md）

> 🌐 **Language:** 简体中文（当前） · [English](PRIVACY_EN.md)

## 一、产品定位与默认零遥测声明

**DotWeb2PC** 是 ChatGPT Dot 与本地 Claude Code / Codex 之间的 MCP 桥接工具。首次接入时，本地 Agent 根据 Studio 生成的提示词配置工作环境；用户本人在登录窗口内核对并授权 MCP 插件。插件能访问的内容取决于授权范围、开放目录和本地权限设置。

DotWeb2PC 不向维护者或第三方分析服务上传遥测。下列用量统计只在本机进行，与用户授权后通过网关发送给 AI 服务的工具结果是两条不同的数据流。

### 本地用量统计与可选的 CC Switch 同步

- **记录什么**：`<state_root>/usage_tracker.sqlite3` 是本地 SQLite 数据库，记录调用时间和次数、工具名、调用方、会话标识、账号标签、模型、状态、延迟、字节数及 Token、缓存和费用估算。账号标签可能包含邮箱。估算值不是服务商账单。
- **不记录什么**：统计模块在内存中计算大小和用量，不在统计库中保存工具参数或返回正文，也不会把这些统计记录上传到任何外部服务器。
- **何时同步**：若没有已保存的开关设置，检测到本机 `~/.cc-switch/cc-switch.db` 时默认开启自动同步。它会将请求和会话标识、模型、用量、费用、延迟及状态等元数据写入该库的 `proxy_request_logs` 表。可用 `usage_settings.json` 中的 `cc_switch_db_path` 指定其他本地库。
- **如何关闭或清除**：`DO_NOT_TRACK=1` 不控制本地统计或 CC Switch 同步。在「设置 → 用量与 Token」关闭「自动同步写入 CC Switch 数据库」，或在 `<state_root>/usage_settings.json` 中设 `"cc_switch_sync_enabled": false`。这只停止自动写入，不影响本地统计、只读查价或手动「同步 CC Switch」。点击「清空记录」只清空 Studio 的用量记录，不会删除 CC Switch 中已有的记录或已导出的文件。

## 二、多网关可选并存与不同通道的数据流向

本项目维护者不自建集中式业务中转服务器留存用户流量。控制台提供 3 类远程 HTTPS 加密网关，支持按需单开或多路网关独立开关同时并存，也可关闭全部公网网关仅在本机回环自检：

1. **方式 1：系统内置 OpenSSH 免登录直连与 Cloudflare 临时加密通道备用（首次启动默认开启，`--mode openssh` / `--mode public_gateway` 及 `--mode cloudflare` / `--mode trycloudflare`）**：
   - **首选通道（`--mode openssh`）**：直接调用操作系统自带的 OpenSSH（`ssh`）客户端，使用本机生成的 `Ed25519` 持久非对称密钥（`<状态目录>/secrets/srvus_ed25519`，私钥仅留存本机并限制当前用户访问权限，不上传至任何远端）向公共 SSH 反向隧道中继 `srv.us:22` 建立 `SSHv2` 加密反向隧道（内置钉死 `srv.us` 官方 `ssh-ed25519` 主机公钥并启用 `StrictHostKeyChecking=yes` 防止中间人劫持，强制限定 `chacha20-poly1305@openssh.com`、`aes256-gcm@openssh.com` 等对称认证加密套件与 `curve25519-sha256` 密钥交换，并以 `User=nomatch` 与 `IdentitiesOnly=yes` 隔离本机系统用户名及其他 SSH 密钥），获取跨关机重启不变的 `https://xxxxx.srv.us` 固定 HTTPS 地址。
   - **备用通道 `Cloudflare 临时加密通道（trycloudflare 备用）`（`--mode cloudflare` / `--mode trycloudflare`）**：若当前网络限制 `22` 端口（或手动开启独立开关并存），程序调用官方 `cloudflared` 客户端（首次自动下载强制执行 **`SHA-256`** 校验和核验），经出站 `443` 端口建立 **`TLS + HTTP/2`**（`--protocol http2`）加密隧道生成临时 `https://*.trycloudflare.com` 地址。
   - **加密链路与边缘终结边界**：网页版 ChatGPT / ChatGPT Dot 访问公网网关时全程走标准 `HTTPS/TLS` 加密；公网 TLS 在 `srv.us`（或 Cloudflare）公共边缘节点终结后，请求经上述 OpenSSH `SSHv2` 反向隧道（或 `cloudflared` 出站 `TLS + HTTP/2` 隧道）回源至本机 `127.0.0.1`（非端到端零知识盲转），由本机回环入站垫片（`_LocalTunnelIngressShim`）与 `GatewayContextASGI` 回环校验（识别 `Cf-Ray` / `X-Forwarded-*` 转发头）直接以 HTTP `403` 阻断公网访问 `/studio`、`/api/studio`、`/oauth/local-bridge` 等本地管理面，再配合 `/u/<endpoint_secret>/mcp` 隐身路径、公网 `/register` 官方 HTTPS 回调白名单、`/consent` 目标回调域名核验与防代点提示、本地 `OAuth 2.1 + PKCE S256`（SHA-256）及 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 资源受众隔离放行（令牌仅存 `SHA-256` 摘要；若需公网 TLS 直接在本人名下服务器终结，可选用方式 3 自有 Linux 云服务器主站）。可选导出的身份恢复卡 PNG 采用 `scrypt`（`N=65536, r=8, p=1`，64 MiB）+ `AES-256-GCM` 认证加密，并完整包含 `endpoint_secret` 隐身路径密钥。
2. **方式 2：`Cloudflare 专属固定网关`（`--mode workers_dev` / `cf_workers`）**：
   - **部署与 API 令牌即毁机制**：使用用户本人一次性提供的最小权限 Cloudflare API Token，在用户自有 Cloudflare 账号下部署免费 `Worker + SQLite Hibernation Durable Object` 休眠中继网关（如 `https://your-worker.your-subdomain.workers.dev` 或同账号自定义域名）；部署完成后立即调用 `shred_cloudflare_api_token` 在内存与临时缓存中全零覆写、刷盘截断并销毁该 API Token，本机磁盘零明文留存，同时支持导出 `scrypt`（`N=65536, r=8, p=1`，64 MiB）+ `AES-256-GCM`（含 `endpoint_secret`）加密恢复卡 PNG。
   - **加密链路与边缘终结边界**：日常运行采用纯 Python 标准库 `ssl.create_default_context()`（强制 `TLS 1.2+` 最低版本）校验证书链，建立出站 **`443 WSS`（`TLS 1.2 / TLS 1.3` 加密 WebSocket）** 二进制多路复用长连接（零外部二进制依赖）；本机自动生成 **`256-bit`（64 位十六进制）`workers_tunnel_secret`**（Windows `icacls` / Unix `0600` 当前用户独占权限），Worker 端 `/_cosmos_tunnel` 采用常量时间比对（`constantTimeEqual`）校验 `Bearer` 隧道密钥防伪造挂载。公网 `HTTPS/TLS` 在**用户本人名下的 Cloudflare 账号边缘**终结（Worker 入口白名单仅放行 OAuth 与 `/mcp*` 路由，直接拦截管理路径），经 `443 WSS` 回源后本机二次拦截 `/studio` 等管理路径，并强制执行公网官方 HTTPS 回调白名单、`OAuth 2.1 + PKCE（SHA-256）` 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离。
3. **方式 3：自有云服务器 `24h` 主站 或 自有固定域名（`self_hosted`：`--mode vps_hub`、`vps`、`cloudflare_token`、`custom` / `reverse_proxy`）**：
   - **子项 A `自有云服务器 24h 主站`（`--mode vps_hub`）与 `自有服务器 SSH 反向隧道`（`--mode vps`）**：一键在**用户自己的 Linux 云服务器**部署 **Caddy v2.11+**，自动签发并续期 **`TLS 1.2 / TLS 1.3` ACME 证书**（绑域名签发 Let's Encrypt 证书，未填域名自动签发公网 IP 短期 ACME 证书 + `sslip.io` 备用证书），**公网 TLS 完全在用户自有服务器上终结，零第三方云平台过境解密**。部署优先使用本机独立生成的 **`Ed25519`** SSH 密钥对（`<状态目录>/secrets/vps_id_ed25519`，`0600` / 当前用户独占 ACL），首次一键部署填写的 SSH 密码**仅在当次内存握手使用、绝不落盘**。`vps_hub` 模式下本机经 CA 校验的出站 **`443 WSS`（`TLS 1.2/1.3`）** 挂载 `/_cosmos_node`，凭 **`256-bit`（64 位十六进制）`vps_node_secret`** 执行 `hmac.compare_digest` 常量时间鉴权，Caddy 拦截外网访问 `/studio` 与非 WebSocket `/_cosmos_node`，同步至云端的 `auth.json` 自动剥离 `local_api_token` 并设 `0600`；`vps` 模式下调用系统内置 OpenSSH 建立 **`SSHv2`**（`ChaCha20-Poly1305` / `AES-256-GCM`）`-R` 加密反向隧道；全程执行 `OAuth 2.1 + PKCE（SHA-256）` 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离。
   - **子项 B `Cloudflare Named Tunnel`（`--mode cloudflare_token`）与 `通用自建 HTTPS 反代`（`--mode custom` / `reverse_proxy`）**：`cloudflare_token` 由经 **`SHA-256`** 校验的 `cloudflared` 建立出站 `443` **`TLS + HTTP/2`**（`--protocol http2`）加密隧道，令牌按用户独占权限存于 `secrets/tunnel_token.txt` 并在日志脱敏为 `[REDACTED_TUNNEL_TOKEN]`，公网 `HTTPS/TLS` 在用户自己的 Cloudflare Zero Trust 边缘终结后回源本机；`custom` / `reverse_proxy` 公网 **`HTTPS / TLS 1.2/1.3`** 在用户自控的 Caddy / Nginx 反代终结（或经 FRP TLS SNI 透传），本机 `GatewayContextASGI` 校验受信任 `Host` 白名单（未知域名返 `421`）；两者回源后本机均阻断 `/studio` 管理面并强制执行 `OAuth 2.1 + PKCE（SHA-256）` 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离。
4. **本机回环隔离自检模式（关闭全部公网网关开关或指定 `--mode local`）**：
   - 关闭全部 3 类公网网关开关或显式传入 `--mode local` 时，服务端仅监听本机回环地址 `127.0.0.1` 供本地控制台查看与自动化自检；除首次准备运行环境及用户主动调用 `pc_web_research`、`pc_browser_use` 访问外部公开网页外，服务端不发起外网隧道连接。
5. **口令哈希、静态密钥根隔离、更新验签与零明文 Token 留存边界**：
   - 本机管理与授权口令以随机 16 字节盐值加 `hashlib.scrypt` 哈希形式保存在 `<状态目录>/secrets/auth.json`（权限 `0600`），仅在本机完成校验；本机口令保险箱（`core/crypto_box.py`）优先采用 `AES-256-GCM` v2 认证加密与系统密钥库保护的独立根密钥（Windows DPAPI `vault_root.dpapi` / macOS Keychain），在系统密钥库不可用或 POSIX 环境下回退至本地 `0600` 独立根密钥文件（`secrets/local_vault.key`，绝不复用同目录 `master_seed`），并在缺少 `cryptography` 依赖且允许回退时使用纯 Python 标准库认证加密信封（Encrypt-then-MAC）；6 位动态配对码采用独立的 256-bit CSPRNG 密钥文件 `<状态目录>/secrets/totp_secret.key`（脱离 `auth.json`，`vps_hub` 同步 `auth.json` 时天然不上传）。首次初始化生成的备用连接说明文件 `连接信息_CONNECTION_INFO.txt` 与 `secrets/connection.txt` 仅保存在本机状态目录内（当前用户独占权限）、不向任何外部传输，且用户可在本地控制台「设置 -> 鉴权与凭据」一键擦除磁盘明文口令文件。
   - 网页版 ChatGPT / ChatGPT Dot 仅接收绑定当前网关受众的 OAuth 2.1 令牌（个人版 ChatGPT 绑定的 `/mcp/readonly` 令牌物理隔离锁定为 `server:read` 只读受众），不接触本机明文口令；本地 `state/oauth.sqlite3` 仅保存访问令牌与刷新令牌的 SHA-256 哈希摘要主键，并发刷新重放缓存（`refresh_replay`）采用 `AES-256-GCM` 认证加密，零明文 OAuth Token 落盘。内置自动更新器仅允许官方 GitHub 域名（或显式配置的受信任 HTTPS 镜像）并拦截跨域重定向，强制执行 64 位 `SHA-256` 摘要校验与 `Ed25519` 离线数字签名验签。
6. **ChatGPT Dot 多号池凭据留存策略（Studio 号池 vs 独立 `dotctl` CLI 回退）**：
   - **Studio 号池管理（推荐）**：
     - **浏览器模式（Firefox / Chrome / Edge / Safari 驱动）**：每个账号槽位在本地保存独立隔离的浏览器 Profile 目录（由用户本人在浏览器窗口内直接登录 OpenAI / ChatGPT），浏览器自身会保留登录态；若用户配置外部/自定义 Profile 或使用 Safari，对应登录态与 Profile 由浏览器及用户自行管理，删除槽位不等于退出外部浏览器登录态。DotWeb2PC **不采集、不存储明文账号密码**。
     - **API 模式（`dot_api_client` / `DotApiDriver`）**：通过 `core/crypto_box.py`（优先使用 Windows DPAPI / macOS Keychain 系统密钥库与 `AES-256-GCM` v2，系统密钥库不可用或 POSIX 环境下回退至本地 `0600` 独立根密钥文件，缺少 `cryptography` 依赖且允许回退时使用纯 Python 标准库认证加密）在本机状态目录内加密存储 ChatGPT **Access Token** 及可选的 **会话 Cookie**，用于直连 API，并可能在到期前通过后台浏览器尝试自动续期。若在「多号池」填写了 FlareSolverr 地址，续期被 Cloudflare 拦截时会把该号的会话 Cookie（不含 Cloudflare 的 `cf_*` 类 Cookie）发送到该地址，由它在无头浏览器里取回新会话；该地址应只指向本机（`127.0.0.1`）运行的 FlareSolverr，并把它的日志级别设为 `warning`，以免 Cookie 被写进日志。这些会话凭据与 MCP 插件的 OAuth 授权相互独立，不能把插件授权视为用户同意读取浏览器会话。槽位元数据（如标签、账号 ID、房间/页面 ID、邮箱展示名、Profile 配置等）以本地 JSON（`dot_account_pool.json`，POSIX 下请求 `0600` 权限，Windows 下访问权限取决于文件和目录的 ACL）存储。所有密文与状态仅保存在当前用户独占权限的本机状态目录内，不上传至第三方服务器。Studio 支持**逐槽位删除**账号及其加密凭据（若凭据文件删除失败会明确报错提示），如需移除全部本地状态与凭据，可执行 `cosmos-mcp uninstall --purge --json` 或手动清理状态目录。
   - **独立 `dotctl` CLI 显式明文回退（无 Studio 时）**：当 Studio 不可达时，`dotctl pool import` 默认不会静默降级为明文存储；仅在用户显式传入 `--allow-plaintext-local`（或设置 `DOTBOT_ALLOW_PLAINTEXT_LOCAL=1`）时，会话凭据才会以未加密的 JSON 文件（`api-auth.json`）保存在由 `DOTBOT_API_AUTH_FILE`、`DOTBOT_DATA_DIR` 或默认独立本地目录（如 `~/.local/share/dotbot/`）控制的路径。若该文件位于 Studio `<状态目录>` 之外，不在 Studio 逐槽位删除或 `cosmos-mcp uninstall --purge` 的自动清理范围内，需用户手动删除。 这里的 `0600` 是 POSIX 系统上请求的文件权限位。Windows 上的实际访问权限由文件及父目录的 ACL 决定，请检查是否允许其他用户读取。

## 三、本机留存文件与清除方式

为支持用户本人查看审计记录、撤回文件修改与恢复误删文件，程序主要在本机状态目录（Windows 默认 `%LOCALAPPDATA%\CosmosMCP`，macOS 与 Linux 默认 `~/.cosmos-mcp`）内保存以下本地数据：

- `logs/audit.jsonl`：记录本地工具调用时间、工具名称、耗时与执行状态。
- `logs/server.log` 与 `logs/supervisor.log`：记录本地服务与后台守护进程运行日志，按文件大小自动轮转覆盖旧日志。
- `<state_root>/history` 与 `<state_root>/trash`：保存修改前自动备份的文件历史快照与移入安全回收箱的可恢复文件。
- `dot_account_pool.json` 与 `secrets/*.vault.json`：保存 Studio 多号池的槽位元数据（标签、账号 ID、房间/页面 ID、邮箱展示名、Profile 路径等，保存在本地 JSON 中，POSIX 下请求 `0600` 权限，Windows 下访问权限取决于 ACL）以及通过 `crypto_box` 加密封装的 API 模式凭据密文。
- `连接信息_CONNECTION_INFO.txt`、`secrets/connection.txt`、`secrets/auth.json`、`secrets/totp_secret.key`、`secrets/vault_root.dpapi`（或 `local_vault.key`）、`secrets/master_seed`、`secrets/srvus_ed25519`、`secrets/srvus_known_hosts`、`secrets/vps_id_ed25519`、`secrets/workers_tunnel_secret.txt`、`secrets/vps_node_secret.txt`、`secrets/tunnel_token.txt` 与 `state/oauth.sqlite3`：保存仅限本机状态目录留存的备用连接说明文件（不向任何外部传输，支持在「设置 -> 鉴权与凭据」一键擦除磁盘明文口令文件）、口令哈希、独立 6 位动态配对码密钥、系统级或本地 `0600` 封装根密钥、本机确定性种子、OpenSSH / VPS 持久密钥对与 `srv.us` 钉死主机公钥（当前用户独占权限）、`256-bit` Workers 网关与 VPS 子节点握手密钥、Named Tunnel 令牌（诊断日志脱敏为 `[REDACTED_TUNNEL_TOKEN]`）及 SHA-256 哈希化与 `AES-256-GCM` 封装的 OAuth 令牌记录（不保存明文 OAuth 访问令牌、Cloudflare API 部署令牌或 VPS SSH 密码）。

导出诊断信息时，执行 `cosmos-mcp doctor --bundle` 会自动隐去口令、令牌、隧道子域名、邮箱及操作系统个人目录用户名。如需停止后台进程并清除状态目录内全部本地记录，可执行：

```bash
cosmos-mcp uninstall --purge --json
```

注意：`cosmos-mcp uninstall --purge --json` 仅清理本机状态目录内的 Studio 数据，不会删除外部 CC Switch 数据库中的记录，也不会自动清理用户自管的外部/自定义浏览器 Profile、Safari 托管会话，也不覆盖独立 `dotctl` CLI 在显式启用 `--allow-plaintext-local` / `DOTBOT_ALLOW_PLAINTEXT_LOCAL=1` 后于状态目录之外写入的未加密 JSON 文件（`api-auth.json`，POSIX 请求 `0600`，Windows 以 ACL 为准，位于 `~/.local/share/dotbot/`、`DOTBOT_DATA_DIR` 或 `DOTBOT_API_AUTH_FILE` 指定路径）；如有使用上述独立路径，请手动删除对应文件或目录。
