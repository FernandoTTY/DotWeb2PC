"""Pure-stdlib AI-accessible setup & Studio tutorial catalog + safe loopback UI launcher.

Zero third-party dependencies (`core` layer contract). Provides:
1. `TUTORIAL_TOPICS` & `get_tutorial_guide`: structured step-by-step instructions aligned 100%
   with the DotWeb2PC Local Console (`v1.2.2` `index.html` & `/tutorials`).
2. `render_public_tutorials_markdown`: pure static Markdown manual for `GET /tutorials.md` and
   `GET /llms.txt` with ZERO host paths, usernames, ports, or runtime state.
3. `resolve_local_studio_page` & `open_local_studio_page_safely`: strict allowlist-only local
   `http://127.0.0.1:<port>/...` URL resolver and windowless browser launcher.
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any, Callable, Dict, Tuple
from urllib.parse import urlsplit
import webbrowser

from cosmos_mcp.core.config import PRODUCT_VERSION

CREATE_NO_WINDOW = 0x08000000

CANONICAL_GUIDE_TOPICS: Tuple[str, ...] = (
    "overview",
    "cloudflare",
    "gateways",
    "permissions",
    "chatgpt_dot",
    "dot_pool",
    "packs_and_skills",
    "troubleshooting",
    "all",
)

ALLOWED_STUDIO_PAGE_KEYS: Tuple[str, ...] = (
    "studio",
    "workbench",
    "home",
    "permissions",
    "workspace",
    "gateways",
    "cloudflare",
    "workers_dev",
    "vps",
    "auth",
    "runtime",
    "system",
    "autostart",
    "claude-dot",
    "tools",
    "packs",
    "skills",
    "usage",
    "appearance",
    "theme",
    "tutorials",
    "docs",
)

# Strict allowlist mapping: key -> (canonical_page, path_or_hash_suffix, default_guide_topic)
_STUDIO_PAGE_MAP: Dict[str, Tuple[str, str, str]] = {
    "studio": ("studio", "/", "overview"),
    "workbench": ("studio", "/", "overview"),
    "home": ("studio", "/", "overview"),
    "permissions": ("permissions", "/", "permissions"),
    "workspace": ("permissions", "/", "permissions"),
    "gateways": ("gateways", "/#settings/gateways", "gateways"),
    "cloudflare": ("cloudflare", "/#settings/gateways", "cloudflare"),
    "workers_dev": ("cloudflare", "/#settings/gateways", "cloudflare"),
    "vps": ("gateways", "/#settings/gateways", "gateways"),
    "auth": ("auth", "/#settings/auth", "troubleshooting"),
    "runtime": ("runtime", "/#settings/runtime", "troubleshooting"),
    "system": ("runtime", "/#settings/runtime", "troubleshooting"),
    "autostart": ("runtime", "/#settings/runtime", "troubleshooting"),
    "claude_dot": ("claude-dot", "/#settings/claude-dot", "overview"),
    "tools": ("tools", "/#settings/tools", "packs_and_skills"),
    "packs": ("tools", "/#settings/tools", "packs_and_skills"),
    "skills": ("skills", "/#settings/skills", "packs_and_skills"),
    "usage": ("usage", "/#settings/usage", "overview"),
    "appearance": ("appearance", "/#settings/appearance", "overview"),
    "theme": ("appearance", "/#settings/appearance", "overview"),
    "tutorials": ("tutorials", "/tutorials", "overview"),
    "docs": ("tutorials", "/tutorials", "overview"),
}

_GUIDE_ALIASES: Dict[str, str] = {
    "overview": "overview",
    "quickstart": "overview",
    "start": "overview",
    "intro": "overview",
    "studio": "overview",
    "workbench": "overview",
    "home": "overview",
    "claude_dot": "overview",
    "usage": "overview",
    "appearance": "overview",
    "theme": "overview",
    "cloudflare": "cloudflare",
    "workers": "cloudflare",
    "workers_dev": "cloudflare",
    "cf_workers": "cloudflare",
    "cloudflare_workers": "cloudflare",
    "cf": "cloudflare",
    "gateways": "gateways",
    "gateway": "gateways",
    "trycloudflare": "gateways",
    "vps": "gateways",
    "vps_hub": "gateways",
    "srv_us": "gateways",
    "openssh": "gateways",
    "cloudflare_token": "gateways",
    "custom": "gateways",
    "reverse_proxy": "gateways",
    "self_hosted": "gateways",
    "tunnels": "gateways",
    "permissions": "permissions",
    "permission": "permissions",
    "workspace": "permissions",
    "workspaces": "permissions",
    "tiers": "permissions",
    "tier": "permissions",
    "safety": "permissions",
    "undo": "permissions",
    "trash": "permissions",
    "chatgpt_dot": "chatgpt_dot",
    "dot": "chatgpt_dot",
    "dotweb2pc": "chatgpt_dot",
    "chatgpt": "chatgpt_dot",
    "work": "chatgpt_dot",
    "host": "chatgpt_dot",
    "connectors": "chatgpt_dot",
    "connector": "chatgpt_dot",
    "dot_pool": "dot_pool",
    "pool": "dot_pool",
    "accounts": "dot_pool",
    "multi_account": "dot_pool",
    "account_pool": "dot_pool",
    "failover": "dot_pool",
    "packs_and_skills": "packs_and_skills",
    "tools": "packs_and_skills",
    "packs": "packs_and_skills",
    "skills": "packs_and_skills",
    "browser": "packs_and_skills",
    "desktop": "packs_and_skills",
    "prefix": "packs_and_skills",
    "recovery_card": "packs_and_skills",
    "troubleshooting": "troubleshooting",
    "troubleshoot": "troubleshooting",
    "faq": "troubleshooting",
    "proxy": "troubleshooting",
    "autostart": "troubleshooting",
    "runtime": "troubleshooting",
    "auth": "troubleshooting",
    "credentials": "troubleshooting",
    "pair_code": "troubleshooting",
    "all": "all",
    "full": "all",
    "manual": "all",
    "tutorials": "all",
    "llms": "all",
}


def _sanitize_port(port: Any) -> int:
    try:
        val = int(port)
    except (TypeError, ValueError):
        val = 8096
    if val < 1 or val > 65535:
        return 8096
    return val


def build_studio_deep_links(port: int = 8096) -> Dict[str, str]:
    """Return canonical loopback Studio deep links for a given local `port`."""
    eff_port = _sanitize_port(port)
    base = f"http://127.0.0.1:{eff_port}"
    return {
        "studio": f"{base}/",
        "gateways": f"{base}/#settings/gateways",
        "cloudflare": f"{base}/#settings/gateways",
        "auth": f"{base}/#settings/auth",
        "permissions": f"{base}/",
        "runtime": f"{base}/#settings/runtime",
        "claude-dot": f"{base}/#settings/claude-dot",
        "tools": f"{base}/#settings/tools",
        "skills": f"{base}/#settings/skills",
        "usage": f"{base}/#settings/usage",
        "appearance": f"{base}/#settings/appearance",
        "tutorials": f"{base}/tutorials",
    }


def _build_topic_templates(port_placeholder: str) -> Dict[str, Dict[str, Any]]:
    base = f"http://127.0.0.1:{port_placeholder}"
    return {
        "overview": {
            "topic": "overview",
            "title": "快速上手与 DotWeb2PC 本地控制台界面导览",
            "aliases": ("overview", "quickstart"),
            "recommended_page": "studio",
            "markdown": (
                "### 快速上手与本地控制台界面导览\n\n"
                "1. **连接 ChatGPT Dot 的默认流程**：\n"
                f"   - **在接入向导生成部署提示词**：打开本地控制台 `{base}/`，点 `接入向导` → `懒人式 Agent 一键部署` 步骤 1，按实际情况勾选 VPS / 域名、开发环境（Claude Code / Codex）、Dot 自动化浏览器、工作目录与认证方式，点击 `生成 Agent 一键部署提示词` 并复制。\n"
                "   - **交给本地 Agent 完成配置**：把提示词发给本地的 Claude Code 或 Codex。Agent 会同步配套文件、准备 Dot 专用的自动化浏览器窗口、部署传话子代理并核验网关，最后给出一段「连接指令」。\n"
                "   - **在 ChatGPT Work 授权并测试连接**：将 Agent 给出的连接指令发给 ChatGPT Work 创建仅自己可用的 DotWeb2PC 插件并亲自授权；回到向导点 `测试连接`，再发送首句唤醒词调用 `pc_get_status` 核对设备与工作目录。\n"
                "2. **三个本地页面分工**：\n"
                f"   - **主控首页**（`{base}/`）：包含 `接入向导`（懒人式 Agent 一键部署）、`ChatGPT 连接`、`多号池` 卡片（管理多个 ChatGPT 账号槽位与限额自动切号）、`开放工作目录`、`当前权限设置` 与 `实时动态与撤回`。\n"
                f"   - **系统设置页**（`{base}/#settings/gateways`）：左侧有 7 个分类页签：`连接与网关`（`#settings/gateways`）、`鉴权与凭据`（`#settings/auth`）、`环境与系统`（`#settings/runtime`）、`模型与 Dot 插件`（`#settings/claude-dot`）、`工具与扩展`（`#settings/tools`）、`技能管理`（`#settings/skills`）、`用量与 Token`（`#settings/usage`）。例如，打开 `{base}/#settings/claude-dot` 调整开发环境、传话模型与 7 项 Dot Astra Agent 优化插件（含 Mac 与 Windows 两个工具链桥接），打开 `{base}/#settings/usage` 查看用量；顶部导航可直接切换浅色/深色模式，点击 `← 返回主控台` 回到首页。\n"
                f"   - **交互式教程页**（`{base}/tutorials`）：分步引导单号接入、多号池轮换、模型与插件配置及常见问题排查。"
            ),
        },
        "cloudflare": {
            "topic": "cloudflare",
            "title": "配置第 2 类 Cloudflare 专属固定网关（加密鉴权、边缘终结与代理依赖说明）",
            "aliases": ("cloudflare", "workers", "workers_dev", "cf_workers", "cloudflare_workers", "cf"),
            "recommended_page": "cloudflare",
            "markdown": (
                "### 配置第 2 类：Cloudflare 专属固定网关（免费终身固定网址、加密链路与依赖边界）\n\n"
                f"1. **打开连接与网关设置页**：在本地浏览器打开 `{base}/#settings/gateways`（或在主控首页点击右上 `设置` -> `连接与网关`，或点击连接卡右上 `通道设置`），找到第 2 类卡片 **「Cloudflare 专属固定网关」**（命令行 `--mode workers_dev`，兼容 `cf_workers` / `cloudflare_workers`），点击卡片右侧 `配置 ▾` 展开详情。\n"
                "2. **生成一次性最小权限 API 令牌**：点击卡片内的 `第 1 步：打开 Cloudflare 预填权限页（支持 Google 快捷登录）`（跳转到 `https://dash.cloudflare.com/profile/api-tokens`），登录免费 Cloudflare 账号（无需绑信用卡），按页面预填的 Workers 脚本与账号读取权限生成并复制一次性 API Token。\n"
                "3. **一键部署固定网关（约 3 秒 · 零外部二进制依赖 · 真实加密与边缘终结边界）**：回到本地控制台，将令牌粘贴到 `第 2 步：粘贴 API 令牌（部署后立即销毁）` 输入框（多账户时在下拉框选择目标账户），点击 `一键部署并开启（约 3 秒）`。\n"
                "   - **纯 Python `443 WSS` 与 `256-bit` 隧道密钥鉴权**：采用纯 Python 标准库 `ssl.create_default_context()` 校验证书链，建立出站 **`443 WSS`（`TLS 1.2/1.3` 加密 WebSocket）** 多路复用长连接，**零外部二进制依赖**（无需安装 `Node.js`、`wrangler` 或 `cloudflared`）；本机以当前用户独占权限（Windows `icacls` / Unix `0600`）自动生成 **`256-bit`（64 位十六进制）`workers_tunnel_secret`**，Worker 端 `/_cosmos_tunnel` 采用常量时间比对（`constantTimeEqual`）防伪造挂载；自动生成形如 `https://cosmos-mcp-xxxx.<子域>.workers.dev/mcp` 的终身固定地址，受 Cloudflare Workers Free 每日 `100,000` 次请求上限（超限返 `1027`）及边缘默认反代读取超时 `125` 秒（`125s`）约束。\n"
                "   - **边缘终结边界、令牌即刻全零销毁与恢复卡**：公网 **`HTTPS / TLS`** 在**您自己名下的 Cloudflare 账号边缘（Worker + SQLite Hibernation Durable Object，路由白名单仅放行 OAuth 与 `/mcp*`）**终结，回源后本机拦截 `/studio` 等管理路径并强制执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 RFC `8707` 读写/只读受众隔离（访问令牌仅存 `SHA-256` 摘要）。一次性 Cloudflare API Token 在部署完成后**立即全零覆写销毁**（`shred_cloudflare_api_token`，磁盘零明文留存），并支持导出 **`scrypt + AES-256-GCM`** 加密恢复卡 PNG；后续只需拨动卡片右上角开关即可启停，且可与第 1 类或第 3 类通道同时在线。\n"
                "4. **中国大陆默认 `*.workers.dev` 常驻代理要求（重点）**：`*.workers.dev` 在国内运营商与公共 DNS 下存在全量 DNS 污染（无代理裸连 `100%` 超时）。若未绑定自定义域名，**本机运行期间必须保持系统 HTTP/HTTPS 代理（如 Clash / Mihomo / v2rayN，或环境变量 `HTTPS_PROXY` / `WSS_PROXY`）常开且分流规则覆盖 `*.workers.dev`**，以维持本机后台到边缘的 `443 WSS` 隧道；首次在浏览器打开 `/consent` 授权页时同样需走代理访问 `*.workers.dev`（若分流规则漏掉 `*.workers.dev` 可临时切全局完成首次授权，但切回规则模式后日常后台运行仍须保持代理规则覆盖 `*.workers.dev`）；若设置了 `NO_PROXY`，必须保留 `127.0.0.1,localhost,::1`。\n"
                "5. **国内免代理方案（绑定 Active Zone 自定义域名）**：在 `选填：自定义域名（Active Zone，国内免切代理）` 填入同一 Cloudflare 账号下已激活托管的域名（如 `mcp.yourdomain.dpdns.org`）保存部署，即可走未受 `workers.dev` 污染的边缘节点实现免代理直连（自定义域名请在 Cloudflare 后台关闭 `Bot Fight Mode` 并对 `/mcp*` 与 OAuth 路径跳过托管质询；或直接改用第 1 类默认 `*.srv.us` / 第 3 类自有云服务器）。"
            ),
        },
        "gateways": {
            "topic": "gateways",
            "title": "3 类连接通道加密鉴权、边缘终结对比、独立开关并存与自有云服务器 24h 主站",
            "aliases": ("gateways", "trycloudflare", "vps", "vps_hub", "srv_us", "openssh", "cloudflare_token", "custom", "reverse_proxy"),
            "recommended_page": "gateways",
            "markdown": (
                "### 3 类连接通道加密方式、边缘终结边界与多网关并存说明\n\n"
                f"打开 `{base}/#settings/gateways` 可管理全部 3 类连接通道；每张卡片右上角均有独立开关，支持多条通道同时在线，主控首页顶部可一键切换当前复制的网关地址：\n\n"
                "1. **第 1 类 · 默认免配置「系统内置 OpenSSH 免登录直连」（`--mode openssh`，兼容 `public_gateway` / `srv_us`）**：\n"
                "   - **首选系统 OpenSSH 固定地址通道（`*.srv.us` 中继，10 秒启动等待预算）**：直接调用 Windows 10/11、macOS、Linux 系统自带的 OpenSSH（`ssh`）客户端与出站 TCP `22` 端口（零额外二进制下载、零云账号注册，启动等待预算 `10` 秒），采用四重加密与鉴权链路：本机持久 `Ed25519` 非对称密钥认证（私钥留存本机不上传）+ OpenSSH `SSHv2` 加密反向隧道（优先协商 `ChaCha20-Poly1305` 或 `AES-256-GCM` 对称认证加密与 `curve25519-sha256` 密钥交换）+ 公网 `HTTPS/TLS` 传输（在开源公共中继 `srv.us` 边缘终结后经 `SSHv2` 加密隧道回源）+ 本机回环隔离垫片与 `OAuth 2.1 + PKCE S256` 二次鉴权及 RFC `8707` 受众隔离，分配跨关机重启不变的固定 HTTPS 地址，国内家庭宽带通常可**免代理直连**；支持通过 `导出身份恢复卡 PNG` / `导入恢复卡 PNG`（采用 `scrypt + AES-256-GCM` 加密）备份迁移本机固定节点身份。（与第 3 类连接自有 Linux 云服务器不同，本通道使用公共免注册中继，无需自备服务器。）\n"
                "   - **备用「Cloudflare 临时加密通道（trycloudflare 备用）」（独立开关并存 / `--mode cloudflare`，兼容别名 `--mode trycloudflare`）**：在卡片展开区配有独立开关 `开启备用（可与 OpenSSH 固定通道同时在线）`，既可与 OpenSSH 固定通道同时在线热备，也可在校园网/企业网封禁出站 `22` 端口或 `srv.us` 超过 `10` 秒未连通时启用。官方 `cloudflared` 客户端首次从 `https://github.com/cloudflare/cloudflared/releases/latest` 或 `COSMOS_CLOUDFLARED_MIRROR` HTTPS 镜像下载时强制通过 **`SHA-256`** 校验和核验（存至状态目录 `bin/`；国内无代理拉取 GitHub 慢时可开代理、设 `COSMOS_CLOUDFLARED_MIRROR` 或预装 `cloudflared`）；通过出站 `443` 端口建立 **`TLS + HTTP/2`**（`--protocol http2`）加密隧道，公网 **`HTTPS / TLS`** 在 Cloudflare 边缘终结后经出站 TLS 隧道回源本机 `127.0.0.1`（非端到端零知识盲转），本机 `GatewayContextASGI` 识别 `Cf-Ray` / `X-Forwarded-*` 阻断公网访问 `/studio` 管理面，强制执行本地 **`OAuth 2.1 + PKCE（SHA-256）`** 与 RFC `8707` 读写/只读受众隔离。注意该通道每次重启必换域名、无在线率 SLA、单控制流（`ha-connections:1`）重连有 `4–21` 秒空窗（返 HTTP `530`/`1033`）、限 `200` 并发在途请求与 `125` 秒（`125s`）边缘读超时，跨境高丢包环境建议开启系统 HTTP 代理。\n"
                "2. **第 2 类 · 无服务器固定网址「Cloudflare 专属固定网关」（`--mode workers_dev`，兼容 `cf_workers` / `cloudflare_workers`）**：\n"
                "   - **加密链路与边缘边界**：纯 Python 标准库 `ssl.create_default_context()` 校验证书链，建立出站 **`443 WSS`（`TLS 1.2/1.3` 加密 WebSocket）** 多路复用长连接，**零外部二进制依赖**（无需 `Node.js`、`wrangler` 或 `cloudflared`）；本机自动生成用户独占权限的 **`256-bit` `workers_tunnel_secret`**，Worker 端 `/_cosmos_tunnel` 采用常量时间比对校验密钥；一次性 Cloudflare API Token 在部署完成后**立即全零覆写销毁**（`shred_cloudflare_api_token`，零明文落盘），支持导出 **`scrypt + AES-256-GCM`** 加密恢复卡 PNG。公网 **`HTTPS / TLS`** 在**用户本人名下的 Cloudflare 账号边缘（Worker + SQLite Hibernation Durable Object，白名单仅放行 OAuth 与 `/mcp*`）**终结，回源后本机阻断 `/studio` 并执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 RFC `8707` 受众隔离；受 Workers Free 每日 `100,000` 次请求上限（超限返 `1027`）与边缘 `125` 秒（`125s`）读超时约束。\n"
                "   - **国内代理边界**：默认 `*.workers.dev` 在中国大陆遭全量 DNS 污染，未绑自定义域名时运行期间须保持系统 HTTP/HTTPS 代理常开且规则覆盖 `*.workers.dev`；绑定同账号 Active Zone 自定义域名后可国内免代理直连。\n"
                "3. **第 3 类 · 自有资产合一「自有云服务器 24h 主站 或 自有固定域名」（`self_hosted`）**：\n"
                "   - **子页签 A `自有服务器建 24h 主站`（`--mode vps_hub`）与 `SSH 反向隧道`（`--mode vps`）**：依赖一台开放 `80`/`443` 端口的 Linux 服务器与本机 `ssh` 客户端，**零 Cloudflare 依赖、零单日请求上限、零 `125s` 边缘超时限制**，国内（配已备案域名）或港新服务器全程免代理直连。一键在**用户自有 Linux 云服务器**部署 **Caddy v2.11+**，自动签发续期 **`TLS 1.2/1.3` ACME 证书**（有域名签 Let's Encrypt 证书，无域名自动签公网 IP 短期 ACME 证书 + `sslip.io` 备用证书），**公网 TLS 完全在用户自有服务器上终结，零第三方云平台过境解密**；部署优先使用本机独立生成的 **`Ed25519`** 密钥对（`secrets/vps_id_ed25519`，`0600` / 用户独占权限），首次填写的 SSH 密码**仅当次内存握手使用、绝不落盘**；`vps_hub` 模式下本机经 CA 校验的出站 **`443 WSS`（`TLS 1.2/1.3`）** 挂载 `/_cosmos_node` 并通过 **`256-bit` `vps_node_secret`**（`hmac.compare_digest` 常量时间比对）双向防伪，Caddy 拦截外网访问 `/studio` 与非 WebSocket `/_cosmos_node` 且云端自动剥离 `local_api_token`；`vps` 模式下通过系统内置 OpenSSH 建立 **`SSHv2`**（`ChaCha20-Poly1305 / AES-256-GCM`）`-R` 加密反向隧道；全程强制 **`OAuth 2.1 + PKCE（SHA-256）`** 与 RFC `8707`，支持 `target=\"auto\"` 跨机路由，本地电脑关机时云服务器主站仍 24 小时在线。\n"
                "   - **子页签 B `自有固定域名 / Cloudflare Named Tunnel / 通用 HTTPS 反代`（`--mode cloudflare_token` / `--mode custom` / `--mode reverse_proxy`）**：`cloudflare_token` 经 **`SHA-256`** 校验的官方 `cloudflared`（支持首次自动下载或 `COSMOS_CLOUDFLARED_MIRROR`）建立出站 `443` **`TLS + HTTP/2`** 隧道，令牌按用户独占权限存于 `secrets/` 并在日志脱敏为 `[REDACTED_TUNNEL_TOKEN]`，公网 TLS 在用户本人的 Cloudflare Zero Trust 边缘终结（需 Active Zone 域名、后台指向 `http://127.0.0.1:8096` 的 Public Hostname 转发，并在 Cloudflare 后台关闭 `Bot Fight Mode` 及对 `/mcp*` 与 OAuth 路径跳过托管质询）；`custom` / `reverse_proxy` 模式下公网 **`HTTPS / TLS 1.2/1.3`** 在用户自控的 Caddy / Nginx 反代终结（或经 FRP TLS SNI 透传），本机校验受信任 `Host` 白名单（未知域名返 `421`）、阻断 `/studio` 并执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 RFC `8707`。"
            ),
        },
        "permissions": {
            "topic": "permissions",
            "title": "开放工作目录、读写分层与 4 档权限实时切换",
            "aliases": ("permissions", "workspace", "tiers", "safety"),
            "recommended_page": "permissions",
            "markdown": (
                "### 工作目录管理、只读参考分层与 4 档安全权限\n\n"
                f"打开本地控制台首页 `{base}/`，在左下 **「开放工作目录」** 与右下 **「实时动态与撤回」** 卡片直接配置，无需重启服务：\n\n"
                "1. **添加主读写目录与只读参考目录**：\n"
                "   - 在输入框粘贴文件夹路径点 `添加`，或点击 `选文件夹` 调用系统目录选择框；也可点 `浏览目录树`（支持 `添加当前目录`、`设为主目录`、`新建` 子文件夹）或展开 `常用目录快选 ▸` 一键添加。\n"
                "   - **父只读 + 子读写分层**：添加前若打开 `以只读参考目录添加` 开关（或在已添加目录行切换读写/只读状态），该目录仅允许读取与检索；系统按最长路径前缀匹配权限，因此可将大仓库父目录设为只读参考，同时将其下某个子目录单独设为主读写目录。\n"
                "2. **主控首页左侧 `当前权限设置`（4 档单选，点击即生效）**：\n"
                "   - **`只读`（`L1`）**：仅允许读取文件、列目录与代码搜索，禁止修改任何文件或运行命令（同时保护 `.env` 等敏感凭据文件，仅放行 `.env.example` / `.env.template`）；可在主控台「当前权限设置」条或系统托盘右键随时切入只读。\n"
                "   - **`仅改文件`（`L2`）**：允许在开放工作目录内读取和修改文件，禁止执行终端命令与脚本。\n"
                "   - **`工作区开发`（`L3`）**：允许在开放工作目录内读写代码与无窗口运行命令/Python 脚本，越界路径与系统凭据目录自动拦截。\n"
                "   - **`全盘开发`（`L4`，默认推荐）**：允许跨目录读写文件与运行命令（本机服务自身密钥目录 `secrets/state/config` 仍保持隔离保护，文件清理依然进入安全回收箱）。\n"
                "3. **写前快照撤回与安全回收箱兜底**：\n"
                "   - AI 每次修改文件前均自动保存历史快照；在首页右下卡片切到 `修改撤回` 页签，可点击 `查看对比 Diff` 审阅变更并点击 `撤回此修改` 一键还原。\n"
                "   - AI 禁止执行永久物理删除命令，被清理的文件统一移入 `回收箱` 页签，可随时一键原位恢复。"
            ),
        },
        "chatgpt_dot": {
            "topic": "chatgpt_dot",
            "title": "通过本地 Agent 在 ChatGPT Work 接入 DotWeb2PC",
            "aliases": ("chatgpt_dot", "dot", "dotweb2pc", "chatgpt", "work", "host", "connectors", "connector"),
            "recommended_page": "studio",
            "markdown": (
                "### DotWeb2PC（ChatGPT Dot 专用）单号接入流程\n\n"
                f"1. **在接入向导生成部署提示词**：打开本地控制台 `{base}/`，点击 `接入向导` → `懒人式 Agent 一键部署` 步骤 1。按实际情况勾选 VPS / 域名（都没有也能用，会走内置 OpenSSH 网关 `srv.us` 或 Cloudflare Workers 网关），选择开发环境（Claude Code / Codex）、Dot 自动化浏览器（内置浏览器推荐 / Firefox / Chrome / Edge / Safari）、工作目录与认证方式（默认 OAuth；专用密钥 PAT 只填在服务端 Secrets 中），点击 `生成 Agent 一键部署提示词` 并复制。只需只读查阅时使用 `/mcp/readonly`，读写开发使用 `/mcp`。\n"
                "2. **交给本地 Agent 自动配置**：把复制的提示词发给本地的 **Claude Code** 或 **Codex**。本地 Agent 会同步配套文件（`dotctl.py`、浏览器适配说明、工作守则、Mac / Windows 工具链桥接脚本），先打开不带调试端口的「登录窗口」（你在里面登录 ChatGPT，并把自己的 Dot 页面打开一次；新号先完成 Dot 起名引导，这个窗口先别关），部署传话子代理并核验网关，最后输出一段「连接指令」。\n"
                "3. **在登录窗口创建并授权插件**：还在这个登录窗口里，亲自把连接指令粘贴到 **ChatGPT Work（Dot）** 新对话，从 `@` 列表选中 `Plugin Creator` 再发送（自动化写入的 `@Plugin Creator` 只是普通文字，Agent 不能代发），创建仅自己可用的 `DotWeb2PC` 插件，名称不要改。Business / Team 工作区只有所有者或管理员能创建自定义 MCP 插件，否则到 `Plugins → + → Add custom MCP server` 手动添加（名称 `DotWeb2PC`、填 MCP 地址、选 OAuth）。在授权页核对设备、域名与访问范围后亲自授权。不要在自动化窗口（带调试端口、由 `dotctl` 驱动）里登录或授权：Cloudflare 会反复验证，授权回调回不到 ChatGPT。不要把配对码或密钥发到对话里。\n"
                "4. **测试连接与首句验证**：回到向导点击 `测试连接`，然后在 ChatGPT Dot 新对话中发送 `@DotWeb2PC 请调用 pc_get_status，确认电脑名称与已开放的工作目录。`，核对返回的设备和工作目录均正确即算接通。接通后关闭登录窗口，之后由 `dotctl launch` 以自动化模式重新打开。\n"
                f"5. **模型与优化插件**：打开 `{base}/#settings/claude-dot`（设置 → `模型与 Dot 插件`）可调整开发环境、Dot 传话模型（Claude Code 推荐 `Claude Opus 5.5 · Medium`，Codex 推荐 `GPT 6.2 Sol · Medium`）以及 7 项 **Dot Astra Agent 优化插件**（Astra 工作守则、VPS 隧道隔离、Dot 用量归因、开发权限保持、浏览器自检、Mac 工具链桥接、Windows 工具链桥接；两个工具链桥接适用于 Linux 虚拟机调用宿主 Mac / Windows 工具链，真机保持开启也不影响，默认全部开启），改完点 `同步插件`。如需多账号轮换，请查看 `pc_get_status(guide=\"dot_pool\")`。"
            ),
        },
        "dot_pool": {
            "topic": "dot_pool",
            "title": "多号池配置与自动切号（多个 ChatGPT 账号轮换）",
            "aliases": ("dot_pool", "pool", "accounts", "multi_account", "account_pool", "failover"),
            "recommended_page": "studio",
            "markdown": (
                "### 多号池：多个 ChatGPT 账号轮换与限额自动切号\n\n"
                f"多号池位于本地控制台主控首页（`{base}/`）的 **「多号池」** 卡片（不在设置页中），用于在某个 ChatGPT 账号达到用量上限时自动切换到下一个可用账号。浏览器模式使用独立隔离 Profile（由浏览器自身保留会话与 Cookie，不保存明文密码；若导入外部 Profile 则仍位于本地浏览器目录）；API 模式通过 `core/crypto_box.py`（已安装 `cryptography` 时用 `AES-256-GCM`，缺省回退标准库 Encrypt-then-MAC，配合 DPAPI / Keychain / POSIX `0600` 本地根密钥）加密保存 Access Token 及可选会话 Cookie，并保存非敏感槽位元数据（`id`、标签、房间/Dot ID、过期时间等），支持在控制台逐槽位删除及通过 `cosmos-mcp uninstall --purge` 清理状态目录。\n\n"
                "1. **在接入向导提前开启（可选）**：在向导步骤 1 勾选「启用多号池（多个 ChatGPT 账号轮换）」并填写账号数量（2–10），生成的本地 Agent 提示词会自动带上号池配置步骤。\n"
                "2. **安装内置浏览器并添加账号槽位**：在主控台「多号池」卡片顶部点 `安装内置浏览器` 一键下载并校验安装独立的 Firefox ESR（不依赖本机浏览器，也可随时 `检查更新` 或 `卸载`）。随后点 `+ 添加账号`，默认选中 `内置浏览器（推荐）`（也可改选本机 Firefox / Chrome / Edge / Safari），填写账号别名、调试端口、优先级（越小越先）和状态。每个槽位使用独立的浏览器 Profile，登录态互不影响。保存后点槽位的 `登录` 打开登录窗口（不带调试端口），在里面登录该 ChatGPT 账号，并把这个号的 Dot 页面打开一次（新号先完成 Dot 起名引导）。\n"
                "3. **每个号都要单独接入并授权一次（关键）**：还在这个登录窗口里，亲自粘贴同一段连接指令并从 `@` 列表选中 `Plugin Creator` 再发送（Agent 不能用自动化代发），创建该账号自己的插件并亲自授权（Business / Team 工作区只有所有者或管理员能创建，否则到 `Plugins → + → Add custom MCP server` 手动添加）。插件名在每个号上必须完全一致（默认 `DotWeb2PC`；`dotctl` 每条消息都写 `@DotWeb2PC`，改用别的名字要同步设置 `DOTBOT_MCP_MENTION`），否则切到这个号时 Dot 找不到插件。授权后让 Dot 调用 `pc_get_status` 确认，再关闭登录窗口：内置浏览器 / Firefox 槽位会自动从该 Profile 的浏览历史记下这个号的「Dot 页面地址」，之后由 `dotctl --account <ID> launch` 以自动化模式重新打开、`dotctl --account <ID> status` 自检。自动化窗口（卡片上显示「运行中（自动化）」）只给 `dotctl` 用，不要在里面登录或授权：Cloudflare 会反复验证，授权回调回不到 ChatGPT；需要重新授权时先点 `关闭窗口` 再点 `登录`。只登录、不授权的号切过去后无法访问你的电脑。\n"
                "4. **自动切号、冷却与续跑**：打开卡片右上角的 `自动切号` 开关并设置 `冷却` 分钟数（默认 300）。`dotctl` 读到 Dot 回复里的用量上限提示时，会把当前号标为冷却并切到下一个可用号；也可随时手动点 `设为当前`、`标限切号` 或 `恢复待命`。切号后，未完成的那一轮用 `dotctl retry` 在新号上重发；任务上下文文档保存在本机，新号的 Dot 可以接着读取。自动切号要求 `dotctl` 能访问本机 Studio（Agent 部署时会配置 `DOTWEB2PC_STUDIO_URL`）。\n"
                "5. **在 macOS 上使用 Safari（macOS 14+）**：在 macOS 14（Sonoma）及以上，先在 Safari 通过「描述文件」为每个号建一个独立描述文件；槽位浏览器选「Safari（描述文件隔离 · macOS 14+）」，填写「Safari 描述文件名称」和这个号的「Dot 页面地址」；在 Safari 设置 → 高级 勾选「显示网页开发者功能」，再在「开发」菜单勾选「允许来自 Apple 事件的 JavaScript」，首次运行时在系统弹窗里允许终端控制 Safari。Safari 槽位的 `登录` 按钮不会自动开窗，而是显示操作步骤。"
            ),
        },
        "packs_and_skills": {
            "topic": "packs_and_skills",
            "title": "开启受管浏览器/桌面扩展包、多设备前缀与技能管理",
            "aliases": ("packs_and_skills", "tools", "skills", "browser", "desktop"),
            "recommended_page": "tools",
            "markdown": (
                "### 扩展工具包、多机前缀、技能管理与身份恢复卡\n\n"
                f"1. **开启 `browser` 与 `desktop` 扩展包（工具数 `16 -> 18`）**：\n"
                f"   - 打开 `{base}/#settings/tools`（设置 -> `工具与扩展`）。\n"
                "   - 打开 **「受管浏览器包」**（`browser`）：AI 可启动独立隔离浏览器完成网页查阅与截图，不触碰你的个人浏览器窗口。\n"
                "   - 打开 **「桌面窗口操控包」**（`desktop`）：提供离屏窗口画面感知与受控界面辅助，检测到你正在操作键鼠时自动礼让（注：切入 `只读` 档位时扩展包会自动暂时关闭以保障只读边界）。\n"
                "   - 网页端连接器会在会话初始化时缓存工具列表；新开启扩展包后，在 ChatGPT Dot 新开一个对话（或在连接器设置点刷新）即可看到新增工具（由默认 16 项增至最多 18 项）。\n"
                "2. **修改多设备工具前缀（`tool_prefix`）**：\n"
                f"   - 单台电脑保持默认 `pc`（工具名形如 `pc_read_file`）即可；若需要将多台电脑同时接入同一个网页对话，可在 `{base}/#settings/tools` 的 **「多设备工具前缀」** 输入如 `desk` 或 `laptop` 并点击 `保存工具前缀` 加以区分。\n"
                "3. **技能管理与三级 AST 安全体检**：\n"
                f"   - 打开 `{base}/#settings/skills`（设置 -> `技能管理`），可切换 `本机技能与详情`、`在线市场与体检安装`、`新建技能`、`安全回收箱` 四个子页签。\n"
                "   - 安装外部 GitHub / ClawHub / 本地目录技能时，先点 `执行 AST 体检` 审阅静态语法树安全报告，通过后再点 `确认安装此技能`。\n"
                "4. **换机或重装备份（身份恢复卡 PNG）**：\n"
                f"   - 在 `{base}/#settings/gateways` 第 1 类卡片内点击 `导出身份恢复卡 PNG`，设置加密口令即可下载包含固定节点密钥与网关配置的加密 PNG 图片；换电脑或重装系统后点击 `导入恢复卡 PNG` 输入口令即可恢复原有固定网址。"
            ),
        },
        "troubleshooting": {
            "topic": "troubleshooting",
            "title": "常见连接、代理依赖与运行问题排查速查",
            "aliases": ("troubleshooting",),
            "recommended_page": "runtime",
            "markdown": (
                "### 常见问题排查速查\n\n"
                "1. **双击启动脚本提示缺少文件或无法自举**：\n"
                "   - 下载 `.zip` 压缩包后，请先 **右键「全部解压缩」到普通文件夹**（如 `D:\\DotWeb2PC`），再进入解压后的文件夹双击 `一键启动_Cosmos_MCP.bat`，不要在压缩软件预览窗口内直接双击运行。\n"
                "2. **中国大陆使用 `*.workers.dev` 授权页打不开、后台隧道超时重连或 `NO_PROXY` 冲突**：\n"
                "   - `*.workers.dev` 在国内存在全量 DNS 污染（裸连 `100%` 超时）。未绑自定义域名时，**本机运行期间须保持系统 HTTP/HTTPS 代理（Clash / Mihomo / v2rayN 或 `HTTPS_PROXY` / `WSS_PROXY`）常开且分流规则覆盖 `*.workers.dev`**（首次 `/consent` 授权若规则漏掉 `*.workers.dev` 可临时切全局完成授权，但切回规则模式后日常仍须确保 `*.workers.dev` 走代理；若配置了 `NO_PROXY` 必须保留 `127.0.0.1,localhost,::1` 且勿写入 `*` 或 `*.workers.dev`）。国内免代理方案：在 `#settings/gateways` 第 2 类卡片绑定同账号下 Cloudflare Active Zone 自定义域名（并关闭该域名 `Bot Fight Mode`、跳过 `/mcp*` 与 OAuth 托管质询），或改用第 1 类 `*.srv.us` / 第 3 类自有云服务器。\n"
                "3. **首次启用 `*.trycloudflare.com` 或 `cloudflare_token` 下载 `cloudflared` 缓慢**：\n"
                "   - 两条隧道均需官方 `cloudflared` 二进制（首次自动从 GitHub Releases 下载至状态目录 `bin/`）；国内无代理环境可开启系统代理、配置环境变量 `COSMOS_CLOUDFLARED_MIRROR` 指向 HTTPS 镜像前缀，或预先将 `cloudflared` 装入系统 `PATH`（通道 2 `workers_dev` 与通道 1 `*.srv.us` 均无需 `cloudflared`）。\n"
                "4. **授权页上的「4 位核对码」与「6 位动态配对码」有什么区别**：\n"
                "   - **4 位核对码**：防钓鱼核对标识，同机浏览器自动回环验证时用于肉眼确认当前授权页确实连向你自己的电脑，无需手输密码。\n"
                "   - **6 位动态配对码**：当你在网页版 ChatGPT `Work` 模式的云端受控浏览器内点 `Take over` 打开授权页、在手机浏览器或异地电脑绑定，或使用开启严格隐私拦截的浏览器（如 Brave / Safari）无法走本机 `127.0.0.1` 回环时，在主控首页展开 `已连会话` → `异地 / 手机手动配对码（同机一键授权无需使用）`，点击 `复制 6 位码`，核对授权页与设备后由本人填写。\n"
                "5. **配置开机自启、防休眠与默认 Python 环境**：\n"
                f"   - 打开 `{base}/#settings/runtime`（设置 -> `环境与系统`），可开启 **「开机自动启动」**、**「插电防自动休眠」**（注意笔记本物理合盖仍会触发硬件休眠断网，合盖使用需在系统电源设置将合盖动作改为「不采取任何操作」）与 **「显示系统托盘状态图标」**，也可在此指定项目默认 Python / Conda 解释器路径。"
            ),
        },
    }


def _compose_all_tutorials_markdown(topics_map: Dict[str, Dict[str, Any]], *, port_note: str) -> str:
    sections = [
        f"# DotWeb2PC（ChatGPT Dot 专用）配置与使用教程 v{PRODUCT_VERSION}\n\n"
        f"> 本手册涵盖本地控制台、Cloudflare 固定网址、3 类网关、工作目录、4 档权限、ChatGPT Work 绑定与常见排障。{port_note}",
        topics_map["overview"]["markdown"],
        topics_map["cloudflare"]["markdown"],
        topics_map["gateways"]["markdown"],
        topics_map["permissions"]["markdown"],
        topics_map["chatgpt_dot"]["markdown"],
        topics_map["dot_pool"]["markdown"],
        topics_map["packs_and_skills"]["markdown"],
        topics_map["troubleshooting"]["markdown"],
        (
            "### 附：配置帮助\n\n"
            "首次连接时可在 ChatGPT Work 工作区附上这份教程和具体问题。已连接时可通过 `pc_get_status(guide=\"chatgpt_dot\")` 再次查看配置步骤。"
        ),
    ]
    return "\n\n".join(sections) + "\n"


def _build_catalog_for_port(port_str: str, *, is_public_static: bool = False) -> Dict[str, Dict[str, Any]]:
    base_topics = _build_topic_templates(port_str)
    note = (
        "（默认本地控制台地址为 `http://127.0.0.1:8096/`；若本地自定义过监听端口，请将 `8096` 替换为实际端口。）"
        if is_public_static
        else f"（当前实例本地控制台地址：`http://127.0.0.1:{port_str}/`）"
    )
    base_topics["all"] = {
        "topic": "all",
        "title": f"DotWeb2PC（ChatGPT Dot 专用）配置与排障手册 v{PRODUCT_VERSION}",
        "aliases": ("all", "full", "manual", "tutorials", "llms"),
        "recommended_page": "tutorials",
        "markdown": _compose_all_tutorials_markdown(base_topics, port_note=note),
    }
    return base_topics


# Canonical static catalog (default port 8096, zero runtime/host/user/path state)
TUTORIAL_TOPICS: Dict[str, Dict[str, Any]] = _build_catalog_for_port("8096", is_public_static=True)
_PUBLIC_STATIC_MARKDOWN: str = TUTORIAL_TOPICS["all"]["markdown"]


def render_public_tutorials_markdown() -> str:
    """Return 100% static, zero-instance-state Markdown manual for `/tutorials.md` and `/llms.txt`."""
    return _PUBLIC_STATIC_MARKDOWN


def normalize_guide_topic(guide: str) -> str:
    """Resolve a guide topic or alias to its canonical key in `CANONICAL_GUIDE_TOPICS` (or `""` if empty/unknown)."""
    clean = str(guide or "").strip().lower().replace("-", "_")
    if not clean:
        return ""
    return _GUIDE_ALIASES.get(clean, "")


def get_tutorial_guide(guide: str, port: int = 8096) -> Dict[str, Any]:
    """Return `{topic, title, recommended_page, markdown, available_guides}` formatted with local `port`."""
    eff_port = _sanitize_port(port)
    canonical = normalize_guide_topic(guide)
    catalog = _build_catalog_for_port(str(eff_port), is_public_static=False)
    if not canonical:
        entry = catalog["overview"]
        return {
            "topic": "overview",
            "requested_guide": str(guide or "").strip(),
            "unknown_guide_fallback": True,
            "title": entry["title"],
            "recommended_page": entry["recommended_page"],
            "markdown": entry["markdown"],
            "available_guides": list(CANONICAL_GUIDE_TOPICS),
        }
    entry = catalog[canonical]
    return {
        "topic": canonical,
        "title": entry["title"],
        "recommended_page": entry["recommended_page"],
        "markdown": entry["markdown"],
        "available_guides": list(CANONICAL_GUIDE_TOPICS),
    }


def resolve_local_studio_page(page_key: str, port: int = 8096) -> Dict[str, str]:
    """Strictly resolve `page_key` against the hardcoded loopback Studio allowlist.

    Never accepts arbitrary URLs, external hosts, or path traversal strings.
    """
    eff_port = _sanitize_port(port)
    raw = str(page_key or "").strip()
    clean = raw.lower().lstrip("#/").replace("-", "_")
    if clean.startswith("settings/"):
        clean = clean.split("/", 1)[1].strip()
    hit = _STUDIO_PAGE_MAP.get(clean)
    if hit is None:
        return {
            "page_key": raw,
            "canonical_page": "",
            "url": "",
            "guide_topic": "",
            "error": f"Unsupported local Studio page key {raw!r}. Allowed keys: {', '.join(ALLOWED_STUDIO_PAGE_KEYS)}",
        }
    canonical_page, suffix, default_guide = hit
    target_url = f"http://127.0.0.1:{eff_port}{suffix}"
    return {
        "page_key": clean,
        "canonical_page": canonical_page,
        "url": target_url,
        "guide_topic": default_guide,
    }


def _is_headless_or_browser_disabled() -> bool:
    dis = os.environ.get("COSMOS_DISABLE_BROWSER_OPEN", "").strip().lower()
    if dis in ("1", "true", "yes", "on"):
        return True
    if sys.platform.startswith("linux"):
        if not os.environ.get("DISPLAY", "").strip() and not os.environ.get("WAYLAND_DISPLAY", "").strip():
            return True
    return False


def _launch_loopback_url_windowless(target_url: str) -> bool:
    """Open validated `http://127.0.0.1:<port>/...` URL preserving `#hash` with zero console window."""
    parsed = urlsplit(target_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port:
        return False

    opened = False
    try:
        opened = bool(webbrowser.open(target_url, new=2))
    except Exception:
        opened = False

    if not opened and sys.platform == "win32":
        try:
            subprocess.Popen(
                ["cmd.exe", "/c", "start", "", target_url],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=CREATE_NO_WINDOW,
            )
            opened = True
        except Exception:
            opened = False
    return opened


def open_local_studio_page_safely(
    page_key: str,
    port: int = 8096,
    *,
    opener: Callable[[str], bool] | None = None,
) -> Dict[str, Any]:
    """Validate `page_key` against strict loopback allowlist and open in the local browser if supported."""
    eff_port = _sanitize_port(port)
    resolved = resolve_local_studio_page(page_key, port=eff_port)
    target_url = resolved.get("url", "")
    if not target_url:
        return {
            "ok": False,
            "opened": False,
            "reason": "invalid_page_key",
            "error_code": "ERR_INVALID_STUDIO_PAGE",
            "requested_page": str(page_key or "").strip(),
            "url": "",
            "allowed_pages": list(ALLOWED_STUDIO_PAGE_KEYS),
        }

    parsed = urlsplit(target_url)
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or parsed.port != eff_port:
        return {
            "ok": False,
            "opened": False,
            "reason": "non_loopback_rejected",
            "url": "",
        }

    if _is_headless_or_browser_disabled():
        return {
            "ok": True,
            "opened": False,
            "reason": "headless_or_disabled",
            "page": resolved["canonical_page"],
            "guide_topic": resolved["guide_topic"],
            "url": target_url,
        }

    eff_opener = opener if opener is not None else _launch_loopback_url_windowless
    was_opened = bool(eff_opener(target_url))
    return {
        "ok": True,
        "opened": was_opened,
        "reason": "" if was_opened else "browser_open_failed",
        "page": resolved["canonical_page"],
        "guide_topic": resolved["guide_topic"],
        "url": target_url,
    }
