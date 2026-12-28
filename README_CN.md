# DotWeb2PC — 面向 ChatGPT Dot 与 Claude Code / Codex 子代理的本地 MCP 桥接与多号池工具

<div align="center">

<img alt="DotWeb2PC 标志 —— 面向 ChatGPT Dot 与 Claude Code / Codex 子代理的本地 MCP 桥接与多号池工具" src="assets/brand/webai2pc-logo-dark.svg#gh-dark-mode-only" width="360" />
<img alt="DotWeb2PC 标志 —— 面向 ChatGPT Dot 与 Claude Code / Codex 子代理的本地 MCP 桥接与多号池工具" src="assets/brand/webai2pc-logo-light.svg#gh-light-mode-only" width="360" />

<p><strong>面向 ChatGPT Dot + Claude Code / Codex 子代理的开源本地 MCP 桥接与多号池工具</strong><br/><em>基于 WebAI2PC（Cosmos MCP）分支演进：为网页版 ChatGPT Dot 提供受控本地工作区执行力，并支持多账号轮换与并行子代理协作。</em></p>

<p>
  <a href="LICENSE"><img alt="MIT 开源协议" src="https://img.shields.io/badge/License-MIT-2563EB.svg" /></a>
  <img alt="支持系统：Windows、macOS 与 Linux" src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-475569.svg" />
  <img alt="支持协议：MCP Streamable HTTP 与 OAuth 2.1" src="https://img.shields.io/badge/MCP-Streamable%20HTTP%20%2B%20OAuth%202.1-0F766E.svg" />
</p>

<p><a href="README.md">English</a> · <strong>简体中文</strong> · <a href="COMPATIBILITY.md">实测兼容性矩阵 (COMPATIBILITY.md)</a> · <a href="docs/README.md">中文文档中心 (docs/)</a> · <a href="docs/en/README.md">English Docs</a></p>

</div>

> **AI Agent / 助手直达安装教程**：如果你是帮用户部署配置 **DotWeb2PC** 的本地 Agent（Claude Code、Codex、Cursor、Windsurf 等），请先读取 **[docs/AI_SETUP_GUIDE.md](docs/AI_SETUP_GUIDE.md)**（English Guide: **[docs/en/AI_SETUP_GUIDE.md](docs/en/AI_SETUP_GUIDE.md)**）。

**DotWeb2PC**（基于 WebAI2PC / `cosmos-mcp` 分支演进）是一个运行在 **Windows 10/11、macOS 与 Linux** 上的开源自托管 **MCP（Model Context Protocol）服务端**、本地可视化控制台（`Cosmos Studio`）以及 **ChatGPT Dot 多号池编排工具**。它基于无状态 **Streamable HTTP**、**OAuth 2.1 + PKCE（`S256`）** 与 **[RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707)** 受众隔离鉴权，将本机受控工作区接入 **网页版 ChatGPT / ChatGPT Dot**（`Chat` 模式与 `Work` 模式），并内置 `dotctl`、`ASTRA-GUIDE`、`RELAY-CLAUDE.md` / `RELAY-CODEX.md`、多号池管理与 `onmac` / `onwin` 跨机工具链桥接，让 **Claude Code** 与 **Codex** 可以稳定调度并行 ChatGPT Dot 子代理。

## 为什么选择 DotWeb2PC

| 对比维度 | 手动复制粘贴 / 单账号会话 | DotWeb2PC（ChatGPT Dot + Claude Code / Codex 本地桥接） |
| :- | :- | :- |
| **本地 Agent 与子代理协同** | 手动粘贴上下文 | Claude Code / Codex 通过 `dotctl` 分派任务，配套 `ASTRA-GUIDE` 与 `RELAY-CLAUDE.md` / `RELAY-CODEX.md` 说明分工与工作规则 |
| **多号池与双驱动模式** | 多个账号共用一个浏览器环境 | 浏览器模式按账号隔离 Profile；直连 API 模式的凭据留存与续期见下方隐私说明 |
| **安装与网络** | 需自行配公网端口映射、反代证书与 OAuth 鉴权 | **一键启动**（`一键启动_Cosmos_MCP.bat` / `./start_cosmos_mcp.sh`），支持系统自带 **OpenSSH**（`Ed25519` + `SSHv2 ChaCha20-Poly1305 / AES-256-GCM` + `HTTPS/TLS` + `OAuth 2.1 PKCE`）、Cloudflare Workers 或自有 Linux 云服务器 |
| **本地执行与纵深安全** | 宽泛磁盘读写或不可逆删除 | **16 项内置工作区工具** + `L1–L4` 权限分层、`sid-xxxxxx` 会话级目录锁、`<state_root>/history` 写前快照撤回、`<state_root>/trash` 回收箱与 `0.1s` 只读急停 |

## 30 秒上手

1. **克隆或解压**：克隆本仓库（或下载发行包并完整解压到本地普通文件夹）。
2. **启动本地控制台**：Windows 双击 `一键启动_Cosmos_MCP.bat`，macOS / Linux 运行 `./start_cosmos_mcp.sh`。服务自动打开本地控制台 `http://127.0.0.1:8096/` 并拉起所选 HTTPS 网关（`https://<域名>/mcp`）。
3. **生成本地 Agent 的部署提示词**：打开「接入向导」，选择 Claude Code 或 Codex、内置浏览器（Firefox ESR）、工作目录和认证方式（默认 OAuth）。VPS 和域名按实际情况填写。点「生成 Agent 一键部署提示词」，核对后点「复制提示词」。
4. **交给本地 Agent**：将提示词发给所选的 Claude Code / Codex，由它核对目录、配置网关和传话模型、同步配套文件。等它给出用于 ChatGPT Work 的**连接指令**。不要把第一段部署提示词发给 Work。
5. **亲自登录并授权**：在内置浏览器的普通登录窗口（不带调试端口）登录 ChatGPT，打开 Dot。在同一窗口新建 Work 对话，粘贴连接指令，从 `@` 列表选中 `Plugin Creator` 再发送。创建仅自己可见的 `DotWeb2PC` MCP 插件，核对域名和权限后亲自完成 OAuth 授权。每个账号都需单独授权。
6. **验证连接**：回到向导点「测试连接」，再点「复制首句唤醒词」，在 Dot 新对话里发送（默认 `@DotWeb2PC 调用 pc_get_status`）。返回的设备与开放目录都正确才算接通。不要把 `/mcp` 粘到浏览器地址栏里打开。

**直连 API 的隐私边界**：直连 API 模式可能从登录会话自动读取 Access Token，改用 API 收发消息，并在到期前尝试自动续期。MCP 插件授权与会话访问是两件事。不要把密码、Token、Cookie 或配对码发到聊天里。如果在「多号池」填了 FlareSolverr 地址，续期遇到 Cloudflare 验证时会把该号的 ChatGPT 会话 Cookie（不含 Cloudflare 自己的 Cookie）发给这个地址，所以只填本机（`127.0.0.1`）上的 FlareSolverr。

### 7 项内置插件与 `dotctl` 临时文件清理

「设置 → 模型与 Dot 插件」（`#settings/claude-dot`）提供 7 项默认开启的内置优化：Astra 工作守则、VPS 隧道隔离、Dot 用量归因、开发权限保持、浏览器自检、Mac 工具链桥接（`onmac`）和 Windows 工具链桥接（`onwin`）。按需调整后点「同步插件」；升级后点一次，还会把已安装的传话代理与技能副本更新到新版，保留其中的传话模型、思考强度和个人补充（手动改过的副本不会动）。开发权限保持不会自动提升权限。

- `dotctl wait TID` 等待本轮结果，不清理 scratch。退出码 3 表示仍在进行，可用原任务号继续等待；`--quiet` 不带数字时只隐藏进度提示。
- `dotctl close TID` 结单后立即尝试清理该任务已核实完成的临时目录。先把交付物移出 scratch。缺核对码时，默认保留对应目录；只有人工核实后才考虑本次结单的 `--force-clean`。要保留全部临时文件，用 `dotctl close TID --keep-scratch`，后续批量清理也会跳过。
- `dotctl clean --all-closed --dry-run` 只预览，默认保护最近 3 个符合条件的已结任务（可用 `--keep-recent N` 调整）。`dotctl clean --task TID --dry-run` 只预览单个任务，不受最近 3 个的保护。去掉 `--dry-run` 才会删除。

## 支持宿主与连接端点

| 目标宿主与客户端 | 官方账号与平台权限条件 | 推荐连接端点 | 可用能力范围 |
| :- | :- | :- | :- |
| **网页版 ChatGPT / ChatGPT Dot（工作区）** | 在工作区策略允许时，由管理员、所有者或获授权的成员安装自定义 MCP 插件（[OpenAI 官方帮助](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)） | `https://<域名>/mcp` | 最多 **16 项核心工具**；能否读写或运行命令取决于工作区授权和本机权限 |
| **网页版 ChatGPT（只读接入）** | 只需要查阅文件，或账号仅允许只读工具时 | `https://<域名>/mcp/readonly` | 按 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 隔离 `server:read` 受众，提供只读检索与文档读取工具 |
| **本地 `stdio` 客户端（Claude Code / Codex / Claude Desktop / Cursor）** | 本机 Python `3.10+` 环境（仓库内置 `manifest.json`） | `cosmos-mcp stdio --workspace <目录>` | 通过本地父子进程绑定 `stdio` 协议提供完整 **16 项核心工具** |

## 凭据留存策略与隐私边界

DotWeb2PC 不向外部上传用量统计。本机 SQLite 记录调用元数据，检测到本地 CC Switch 数据库时默认自动同步，可在「设置 → 用量与 Token」中关闭。号池与状态凭据保存在本机（不涵盖用户主动选用的外部配置，如 ChatGPT Sites Secrets 或自托管网关；详见 [PRIVACY.md](PRIVACY.md) 与 [SECURITY.md](SECURITY.md)）：

- **Studio 号池管理（推荐）**：
  - **浏览器模式**：每个账号槽位在本地保留独立隔离的浏览器 Profile 目录，浏览器自身会保存登录态（外部/自定义浏览器 Profile 与 Safari 托管会话由对应浏览器与用户自行管理）；DotWeb2PC **不采集、不存储明文账号密码**。
  - **API 模式（`dot_api_client` / `DotApiDriver`）**：通过 `crypto_box` 将 ChatGPT **Access Token** 及可选 **会话 Cookie** 加密存储于本机状态目录（优先使用 Windows DPAPI / macOS Keychain 系统密钥库与 `AES-256-GCM` v2，系统密钥库不可用或 POSIX 环境下回退至本地 `0600` 独立根密钥文件，缺少 `cryptography` 依赖且允许回退时使用标准库认证加密）；槽位元数据（如标签、账号 ID、房间/页面 ID、邮箱展示名等）以本地 JSON（`dot_account_pool.json`，POSIX 下请求 `0600` 权限，Windows 下访问权限取决于文件和目录的 ACL）存储。
  - **清除方式**：Studio 号池支持**逐槽位删除**账号及其加密凭据（若凭据文件删除失败会明确报错提示；删除槽位不等于退出外部/自定义浏览器登录态）；如需移除全部本地状态与凭据，可执行 `cosmos-mcp uninstall --purge --json` 或手动清理状态目录。
- **独立 `dotctl` CLI 无 Studio 显式明文回退**：当 Studio 不可达时，`dotctl pool import` 不会静默回退写入明文凭据；仅在用户显式传入 `--allow-plaintext-local`（或设置环境变量 `DOTBOT_ALLOW_PLAINTEXT_LOCAL=1`）时，才会将会话凭据以未加密明文 JSON（`api-auth.json`）保存在 `DOTBOT_API_AUTH_FILE`、`DOTBOT_DATA_DIR` 或独立本地默认目录（如 `~/.local/share/dotbot/`）。若该文件位于 Studio `<状态目录>` 之外，不在 Studio 逐槽位删除或 `cosmos-mcp uninstall --purge` 的自动清理范围内，需用户手动删除。 这里的 `0600` 是 POSIX 系统上请求的文件权限位。Windows 上的实际访问权限由文件及父目录的 ACL 决定，请检查是否允许其他用户读取。

## 连接通道前置依赖与代理说明

本地控制台内置 3 类连接卡片（支持独立开关同时在线），下载或切换通道前可按下表核对本机依赖与代理要求：

| 连接通道 | 本机环境与加密密钥依赖 | 云端边缘 TLS 终结、鉴权配额与超时边界 | 网络与代理要求（含中国大陆实测边界） |
| :- | :- | :- | :- |
| **通道 1 首选：系统内置 OpenSSH 免登录直连**<br>（`--mode openssh` · `*.srv.us` 固定地址） | 直接调用 Windows 10/11、macOS、Linux 系统自带 OpenSSH（`ssh`）客户端与出站 TCP `22` 端口，零额外二进制安装；本机持久 `Ed25519` 密钥（私钥留存本机）+ OpenSSH `SSHv2`（`ChaCha20-Poly1305` / `AES-256-GCM` + `curve25519-sha256`）加密反向隧道 | 零注册，启动等待预算 `10s`；公网 `HTTPS/TLS` 经开源公共中继 `srv.us` 边缘终结后通过 `SSHv2` 加密隧道回源本机，再经本地隔离垫片阻断 `/studio` 与 `OAuth 2.1 + PKCE（SHA-256）`、[RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离二次鉴权，跨关机重启网址不变（恢复卡 PNG 采用 `scrypt + AES-256-GCM` 加密） | 国内家庭宽带通常**免代理直连**；卡片内置独立开关可与备用 `*.trycloudflare.com` 同时在线（校园网/企业网拦截 `22` 端口时亦可直接开启备用通道） |
| **通道 1 备用：Cloudflare 临时加密通道（trycloudflare 备用）**<br>（独立开关 / `--mode cloudflare` / `--mode trycloudflare`） | 依赖官方 `cloudflared` 客户端（`PATH` 未预装时首次自动从 [GitHub Releases](https://github.com/cloudflare/cloudflared/releases/latest) 或 `COSMOS_CLOUDFLARED_MIRROR` HTTPS 镜像强制经 **`SHA-256`** 校验和核验下载至状态目录 `bin/`），出站 `443` 端口建立 **`TLS + HTTP/2`**（`--protocol http2`）加密隧道 | 零注册，**每次重启必换域名**；公网 `HTTPS/TLS` 在 Cloudflare 边缘终结后经出站 TLS 隧道回源本机 `127.0.0.1`（非端到端零知识盲转），由本机 `GatewayContextASGI` 与回环校验（识别 `Cf-Ray` / `X-Forwarded-*`）阻断公网访问 `/studio` 管理面，强制执行本地 **`OAuth 2.1 + PKCE（SHA-256）`** 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离（令牌仅存 `SHA-256` 摘要）；[官方无在线率 SLA](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/)，单控制流（`ha-connections:1`）重连有 `4–21s` 空窗（返 `530`/`1033`），限 `200` 并发在途请求与 `125s` 边缘读超时 | 国内无代理拉取 GitHub 较慢时，需开系统代理、配置 `COSMOS_CLOUDFLARED_MIRROR` 或预装 `cloudflared`；跨境高丢包环境建议开启系统 HTTP 代理降低断流率 |
| **通道 2：`Cloudflare 专属固定网关`**<br>（`--mode workers_dev` / `cf_workers`） | 纯 Python 标准库 `ssl.create_default_context()` 校验证书链，建立出站 **`443 WSS`（`TLS 1.2 / TLS 1.3` 加密 WebSocket）** 二进制多路复用长连接，**零外部二进制依赖**（无需安装 `Node.js`、`wrangler` 或 `cloudflared`）；本机自动生成 **`256-bit`（64 位十六进制）`workers_tunnel_secret`**（Windows `icacls` / Unix `0600` 当前用户独占权限） | 免费 Cloudflare 账号 + 一次性最小权限 API Token（部署完成后立即调用 `shred_cloudflare_api_token` **全零覆写并销毁**，磁盘零明文留存；支持导出 **`scrypt（N=65536, r=8, p=1，兼容旧卡 N=16384 兜底读取）+ AES-256-GCM`** 加密恢复卡 PNG）；公网 `HTTPS/TLS` 在**用户本人名下的 Cloudflare 账号边缘（Worker + SQLite Hibernation Durable Object）**终结（Worker 入口白名单仅放行 OAuth 与 `/mcp*` 路由，`/_cosmos_tunnel` 采用常量时间比对校验 `Bearer` 隧道密钥），回源后本机拦截 `/studio` 等管理路径并执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离；受 [Workers Free](https://developers.cloudflare.com/workers/platform/limits/) 每日 `100,000` 次请求上限（超限返 `1027`）及 [边缘默认 `125s` 反代读超时](https://developers.cloudflare.com/support/troubleshooting/http-status-codes/cloudflare-5xx-errors/error-524/) 约束 | **中国大陆默认 `*.workers.dev` 遭全量 DNS 污染（裸连 `100%` 超时），未绑自定义域名时本机运行期间须保持系统 HTTP/HTTPS 代理（Clash / Mihomo / v2rayN 或 `HTTPS_PROXY` / `WSS_PROXY`）常开且规则覆盖 `*.workers.dev`**（首次 `/consent` 授权时浏览器亦需走代理；若设 `NO_PROXY` 须保留 `127.0.0.1,localhost,::1`）。**国内免代理方案**：在通道 2 绑定同账号下自定义域名（Active Zone）即可免代理直连 |
| **通道 3 主推：自有云服务器 24h 主站 / SSH 反向隧道**<br>（`--mode vps_hub` / `--mode vps`） | 本机 OpenSSH（`ssh`）客户端 + 一台开放 `80`/`443` 端口的 Linux 服务器；部署优先使用本机独立生成的 **`Ed25519`** SSH 密钥对（`secrets/vps_id_ed25519`，`0600` / 用户独占 ACL），首次一键部署填写的 SSH 密码**仅当次内存握手使用、绝不落盘**；`vps_hub` 经 CA 校验的出站 **`443 WSS`（`TLS 1.2/1.3`）** 与 **`256-bit`（64 位十六进制）`vps_node_secret`**（`hmac.compare_digest` 常量时间鉴权）挂载 `/_cosmos_node`，`vps` 建立系统 OpenSSH **`SSHv2`**（`ChaCha20-Poly1305` / `AES-256-GCM`）`-R` 加密反向隧道 | 一键在**用户自己的 Linux 云服务器**部署 **Caddy v2.11+** 自动签发并续期 **`TLS 1.2 / TLS 1.3` ACME 证书**（绑域名签发 Let's Encrypt 证书，未填域名签发公网 IP 短期 ACME 证书 + `sslip.io` 备用证书），**公网 TLS 完全在用户自有服务器上终结、零第三方云平台过境解密**（Caddy 拦截外网访问 `/studio` 与非 WebSocket `/_cosmos_node`，云端 `auth.json` 自动剥离 `local_api_token` 并设 `0600`，全程执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707)）；**零 Cloudflare 依赖、零单日请求上限、零 `125s` 边缘超时限制**，电脑关机主站仍在线 | 国内（配已备案域名）或港新等海外服务器**全程免代理直连** |
| **通道 3 子项：`Cloudflare Named Tunnel` 与通用自建 HTTPS 反代**<br>（`--mode cloudflare_token` / `--mode custom` / `reverse_proxy`） | `cloudflare_token` 依赖经 **`SHA-256`** 校验的官方 `cloudflared` 客户端（支持首次自动下载或 `COSMOS_CLOUDFLARED_MIRROR` 镜像）建立出站 `443` **`TLS + HTTP/2`**（`--protocol http2`）加密隧道，令牌按用户独占权限存于 `secrets/` 并在日志脱敏为 `[REDACTED_TUNNEL_TOKEN]`；`custom` / `reverse_proxy` 零额外隧道二进制依赖，直接对接自建 Caddy / Nginx 反代或 FRP 通道 | `cloudflare_token` 依赖 Cloudflare Zero Trust 账号、已激活托管域名（Active Zone）及后台指向 `http://127.0.0.1:8096` 的 Public Hostname 转发，公网 `HTTPS/TLS` 在用户自己的 Cloudflare Zero Trust 边缘终结（受边缘 `125s` 读超时约束）；`custom` / `reverse_proxy` 公网 **`HTTPS / TLS 1.2/1.3`** 在用户自控的 Caddy / Nginx 反代终结（或经 FRP TLS SNI 透传），本机校验受信任 `Host` 白名单（未知域名返 `421`）；两者回源本机后均阻断 `/studio` 并执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离 | 自定义域名免受 `trycloudflare.com` 污染；走 Cloudflare 时须在后台关闭 `Bot Fight Mode` 并对 `/mcp*` 与 OAuth 路径跳过托管质询，避免拦截 OpenAI 云端请求；自建反代取决于所选机房网络 |

> 完整分步配置与排障细节请参阅 **[docs/04_三大连接通道选型与网络排障手册.md](docs/04_三大连接通道选型与网络排障手册.md)**。

## 本地可视化控制台（`Cosmos Studio`）与会话级目录锁

<p align="center">
  <img src="assets/readme/studio-console.png" alt="DotWeb2PC Cosmos Studio 本地可视化控制台：展示三路网关独立开关、L1-L4 工作目录权限分层与活跃会话目录锁雷达" width="100%" />
</p>

首次访问项目目录时，服务端按大小写不敏感顺序自动识别目录内的 `./AGENTS.md`、`./agent.md` 或 `./CLAUDE.md`，并支持在控制台「工具与扩展」首屏切换轻提醒、自动附带全文或关闭。自动附带全文时，回传 `ctx_rev` 可避免重复附带未变化的规范。控制台同时内置 `think + blackboard` 思考工作台与多会话协同、`sid-xxxxxx` 会话级目录锁定雷达与 首页「多号池」卡片。

## 文档与工程规范

- **[实测兼容性与能力边界矩阵（COMPATIBILITY.md）](COMPATIBILITY.md)**
- **[02. 网页版 ChatGPT 工作区与个人只读接入教程](docs/02_%E7%BD%91%E9%A1%B5%E7%89%88ChatGPT%E5%B7%A5%E4%BD%9C%E5%8C%BA%E4%B8%8E%E4%B8%AA%E4%BA%BA%E5%8F%AA%E8%AF%BB%E6%8E%A5%E5%85%A5%E6%95%99%E7%A8%8B.md)** · **[03. 本地控制台面板与扩展包指南](docs/03_Cosmos_Studio%E9%9D%A2%E6%9D%BF%E4%B8%8E%E6%89%A9%E5%B1%95%E5%8C%85%E6%8C%87%E5%8D%97.md)** · **[04. 三大连接通道选型与网络排障手册](docs/04_%E4%B8%89%E5%A4%A7%E8%BF%9E%E6%8E%A5%E9%80%9A%E9%81%93%E9%80%89%E5%9E%8B%E4%B8%8E%E7%BD%91%E7%BB%9C%E6%8E%92%E9%9A%9C%E6%89%8B%E5%86%8C.md)**
- **[AI 陪配单文件教程（docs/AI_SETUP_GUIDE.md）](docs/AI_SETUP_GUIDE.md)** · **[中文文档中心（docs/README.md）](docs/README.md)** · **[English Docs (`docs/en/README.md`)](docs/en/README.md)**
- 更多工程与安全文档：[English Primary README (`README.md`)](README.md) · [AGENTS.md](AGENTS.md) · [host_skills/SKILL.md](host_skills/SKILL.md) · [PRIVACY.md](PRIVACY.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md)

## 开源许可

本项目基于 [MIT License](LICENSE) 开源发布。
