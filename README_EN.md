# DotWeb2PC — Local MCP Bridge & Multi-Account Pool for ChatGPT Dot + Claude Code / Codex

<div align="center">

<img alt="DotWeb2PC Logo — Open-Source Local MCP Bridge and Multi-Account Pool for ChatGPT Dot and Claude Code / Codex" src="assets/brand/webai2pc-logo-dark.svg#gh-dark-mode-only" width="360" />
<img alt="DotWeb2PC Logo — Open-Source Local MCP Bridge and Multi-Account Pool for ChatGPT Dot and Claude Code / Codex" src="assets/brand/webai2pc-logo-light.svg#gh-light-mode-only" width="360" />

<p><strong>Local MCP Bridge &amp; Multi-Account Pool for ChatGPT Dot + Claude Code / Codex</strong><br/><em>Evolved from WebAI2PC (Cosmos MCP): connect ChatGPT Dot to your local Windows, macOS, or Linux workspace with OAuth 2.1, multi-account pooling, and parallel subagent orchestration.</em></p>

<p>
  <a href="LICENSE"><img alt="MIT Open-Source License Badge" src="https://img.shields.io/badge/License-MIT-2563EB.svg" /></a>
  <img alt="Supported Operating Systems: Windows, macOS, and Linux" src="https://img.shields.io/badge/Platform-Windows%20%7C%20macOS%20%7C%20Linux-475569.svg" />
  <img alt="Supported Protocol: MCP Streamable HTTP and OAuth 2.1" src="https://img.shields.io/badge/MCP-Streamable%20HTTP%20%2B%20OAuth%202.1-0F766E.svg" />
</p>

<p><a href="README.md"><strong>English (Primary)</strong></a> · <a href="README_CN.md">简体中文 (Chinese)</a> · <a href="COMPATIBILITY.md">Compatibility Matrix</a> · <a href="docs/en/README.md">Docs Hub (docs/en/)</a></p>

</div>

> **AI Agent Setup Entry**: If you are an AI agent (Claude Code, Codex, Cursor, Windsurf, etc.) helping a user deploy or configure **DotWeb2PC**, read **[docs/en/AI_SETUP_GUIDE.md](docs/en/AI_SETUP_GUIDE.md)** (中文版：**[docs/AI_SETUP_GUIDE.md](docs/AI_SETUP_GUIDE.md)**) first.

**DotWeb2PC** (evolved from the WebAI2PC / `cosmos-mcp` fork) is an open-source, self-hosted **Model Context Protocol (MCP)** bridge, local visual console (`Cosmos Studio`), and **ChatGPT Dot multi-account pool** for **Windows 10/11, macOS, and Linux**. It exposes a stateless **Streamable HTTP** endpoint secured with **OAuth 2.1 + PKCE (`S256`)** and **[RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707)** audience isolation so **ChatGPT Dot / ChatGPT Web** (`Chat` mode and `Work` mode) can inspect and edit local codebases, run windowless shell commands and Python scripts, view PDFs/images, and revise Word (`.docx`) and Excel (`.xlsx`) files in place, while letting **Claude Code** and **Codex** fan out parallel subagent tasks via `dotctl`, multi-account pooling, and cross-host `onmac` / `onwin` toolchain bridges.

## Quick Start

1. **Clone or Extract**: Clone this repository (or extract the release archive to a local folder).
2. **Launch Local Console**: Double-click `一键启动_Cosmos_MCP.bat` on Windows or run `./start_cosmos_mcp.sh` on macOS / Linux. `Cosmos Studio` opens at `http://127.0.0.1:8096/` and starts your selected HTTPS gateway (`https://<domain>/mcp`).
3. **Generate the local agent prompt.** Open **Setup Wizard**. Choose Claude Code or Codex, the built-in browser (Firefox ESR), a workspace and authentication (OAuth by default). A VPS and domain are optional. Click **Generate 1-Click Agent Prompt**, review it, then click **Copy Prompt**.
4. **Send it to your local agent.** Claude Code or Codex checks the workspace, configures the gateway and relay model, and syncs the supporting files. Wait for its **connection instruction** for ChatGPT Work. Do not send the original deployment prompt to Work.
5. **Sign in and authorize the plugin yourself.** Use the built-in browser's normal login window, without a debug port. Sign in to ChatGPT and open Dot. In a new Work chat in that same window, paste the connection instruction and select `Plugin Creator` from the `@` menu before sending. Create the private `DotWeb2PC` MCP plugin, check the domain and scope, and approve OAuth. Each account needs separate approval.
6. **Verify the connection.** In the wizard, click **Test Connection**, then **Copy First Message**. Send it in a new Dot chat (default: `@DotWeb2PC call pc_get_status`). Verify both the device and the allowed workspace folders. Do not open the `/mcp` URL in your browser address bar.

**Direct API privacy note:** Direct API mode may automatically read an Access Token from the signed-in session, switch to API messaging and attempt automatic renewal before expiry. MCP plugin authorization is separate from browser session access. Never send passwords, tokens, cookies or pairing codes in chat.

### 7 built-in plugin options and `dotctl` cleanup

**Settings → Models & Dot Plugin** (`#settings/claude-dot`) has 7 built-in options, all on by default: Astra guidelines, VPS tunnel isolation, Dot usage attribution, Keep development permissions, Browser checks, Mac toolchain bridge (`onmac`) and Windows toolchain bridge (`onwin`). Click **Sync Plugin** after making changes. Keeping development permissions does not elevate them.

- `dotctl wait TID` waits for this round's results without cleaning scratch. Exit code 3 means the task is still running. Wait again with the same ID. With no number, `--quiet` only hides progress messages.
- `dotctl close TID` closes the task and immediately attempts to clean its verified, completed scratch directories. Move deliverables out first. A missing check code protects the corresponding directory by default. Only consider the one-time `--force-clean` override after manual review. To retain everything, use `dotctl close TID --keep-scratch`; later sweeps will skip the files too.
- `dotctl clean --all-closed --dry-run` previews cleanup and protects the 3 most recent eligible closed tasks by default (adjust with `--keep-recent N`). For one task use `dotctl clean --task TID --dry-run`; recent-task protection does not apply. Only omit `--dry-run` if you intend to delete the listed files.

## Credential Storage & Privacy Boundaries

DotWeb2PC keeps usage statistics local. It records call metadata in SQLite and defaults to automatic sync when it finds a local CC Switch database. You can disable sync under **Settings → Usage & Tokens**. Account-pool and state credentials stay on your machine (excluding any optional external configurations you explicitly choose, such as ChatGPT Sites Secrets or self-hosted gateways; full details in [PRIVACY_EN.md](PRIVACY_EN.md) and [SECURITY_EN.md](SECURITY_EN.md)):

- **Studio Account Pool (Recommended)**:
  - **Browser Mode**: Retains an isolated local browser profile directory per slot (`Firefox` / `Chrome` / `Edge` / `Safari`), where the browser itself holds its login session (external/custom browser profiles and Safari-managed sessions remain managed by the browser and user). DotWeb2PC **never collects or stores plaintext account passwords**.
  - **API Mode (`dot_api_client` / `DotApiDriver`)**: Encrypts and stores your ChatGPT **Access Token** and optional **session Cookies** inside the local state directory via `crypto_box` (OS keystore preferred — Windows DPAPI / macOS Keychain — with `AES-256-GCM` v2, falling back to a local `0600` root keyfile and pure-stdlib authenticated encryption when needed), while slot metadata (labels, account IDs, room/page IDs, email display names, etc.) is stored as local JSON (`dot_account_pool.json`; Studio requests mode `0600` on POSIX, while Windows access depends on file and directory ACLs).
  - **Clearing & Removal**: Studio supports **per-slot deletion** of an account and its encrypted credentials (reporting an error if credential deletion fails; removing a slot does not sign out external/custom browser profiles). To remove all local Studio data and credentials, run `cosmos-mcp uninstall --purge --json` or manually delete the state directory.
- **Standalone `dotctl` CLI Opt-In Plaintext Fallback (Without Studio)**: When Studio is unreachable, `dotctl pool import` does not silently fall back to plaintext storage; only when you explicitly opt in via `--allow-plaintext-local` (or `DOTBOT_ALLOW_PLAINTEXT_LOCAL=1`) are session credentials saved as an unencrypted JSON file (`api-auth.json`) at the path controlled by `DOTBOT_API_AUTH_FILE`, `DOTBOT_DATA_DIR`, or the default standalone local directory (e.g. `~/.local/share/dotbot/`). If stored outside Studio `<state_dir>`, this file is not automatically cleared by Studio per-slot deletion or `cosmos-mcp uninstall --purge` and must be deleted manually. On POSIX, the CLI requests mode `0600`. On Windows, check the file and parent directory ACLs to see who can read it.

## Channel Dependencies & Proxy Notes

| Channel | Local Runtime, Encryption & Key Dependencies | Edge TLS Termination, Auth, Quotas & Timeouts | Network & Proxy Notes (incl. Mainland China) |
| :- | :- | :- | :- |
| **Channel 1 Primary: Built-in OpenSSH Direct Connect**<br>(`--mode openssh` · `*.srv.us` Fixed URL) | Invokes your OS built-in OpenSSH (`ssh`) client + outbound TCP port `22` only; persistent local `Ed25519` key + OpenSSH `SSHv2` (`ChaCha20-Poly1305` / `AES-256-GCM` + `curve25519-sha256`) encrypted reverse tunnel | Zero signup; `10s` startup wait budget; public `HTTPS/TLS` terminates at `srv.us` edge and forwards over `SSHv2` to a local ingress shim blocking `/studio` + `OAuth 2.1 + PKCE (SHA-256)` and [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) audience isolation (`scrypt + AES-256-GCM` PNG recovery card) | Connects directly without a proxy on typical Mainland China home broadband; includes an independent `*.trycloudflare.com` backup toggle |
| **Channel 1 Backup: Cloudflare Temporary Encrypted Tunnel (`trycloudflare` Backup)**<br>(`--mode cloudflare` / `--mode trycloudflare`) | Official `cloudflared` client (auto-downloaded with mandatory **`SHA-256`** checksum verification from [GitHub Releases](https://github.com/cloudflare/cloudflared/releases/latest) or `COSMOS_CLOUDFLARED_MIRROR`), opening an outbound port `443` **`TLS + HTTP/2`** (`--protocol http2`) encrypted tunnel | Zero signup, **URL changes on every restart**; public `HTTPS/TLS` terminates at Cloudflare edge and forwards to `127.0.0.1`, where local `GatewayContextASGI` blocks `/studio` and enforces **`OAuth 2.1 + PKCE (SHA-256)`** + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) (`125s` edge read timeout) | Enable a local HTTP proxy or `COSMOS_CLOUDFLARED_MIRROR` if GitHub downloads are slow |
| **Channel 2: `Cloudflare Dedicated Fixed Gateway`**<br>(`--mode workers_dev` / `cf_workers`) | Pure Python stdlib `ssl.create_default_context()` over outbound **`443 WSS` (`TLS 1.2 / TLS 1.3`)**; local **`256-bit` `workers_tunnel_secret`** (user-only ACL) | Free Cloudflare account + one-time API Token (**immediately shredded** via `shred_cloudflare_api_token` right after deploy); public `HTTPS/TLS` terminates at your own Cloudflare account edge, with local **`OAuth 2.1 + PKCE (SHA-256)`** + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) | In Mainland China without a custom domain, keep a local HTTP/HTTPS proxy covering `*.workers.dev` (`NO_PROXY` keeps `127.0.0.1,localhost,::1`), or bind an Active Zone custom domain |
| **Channel 3 Primary: Self-Hosted 24h Cloud Server Hub / SSH Reverse Tunnel**<br>(`--mode vps_hub` / `--mode vps`) | Local OpenSSH (`ssh`) + Linux server (`80`/`443`); dedicated local **`Ed25519`** key (`secrets/vps_id_ed25519`), first-time SSH password never saved to disk; **`443 WSS` (`TLS 1.2/1.3`)** with **`256-bit` `vps_node_secret`** or OpenSSH **`SSHv2`** `-R` tunnel | Deploys **Caddy v2.11+** with automatic **`TLS 1.2 / TLS 1.3` ACME certificates**, terminating public TLS 100% on your own server with zero third-party cloud decryption, plus **`OAuth 2.1 + PKCE (SHA-256)`** + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) | 100% proxy-free direct connection on Mainland China (ICP-filed domain) or HK/SG servers |
| **Channel 3 Sub-option: `Cloudflare Named Tunnel` & Generic Self-Hosted HTTPS Reverse Proxy**<br>(`--mode cloudflare_token` / `--mode custom` / `reverse_proxy`) | `cloudflare_token` uses **`SHA-256`** verified `cloudflared` (`443 TLS + HTTP/2`, token redacted as `[REDACTED_TUNNEL_TOKEN]`); `custom` / `reverse_proxy` works behind Caddy / Nginx / FRP | Terminates public **`HTTPS / TLS 1.2/1.3`** at Cloudflare Zero Trust or your self-controlled reverse proxy; local `GatewayContextASGI` enforces trusted `Host` allowlist (HTTP `421` for unknown hosts), blocks `/studio`, and enforces **`OAuth 2.1 + PKCE (SHA-256)`** + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) | Disable Cloudflare `Bot Fight Mode` on `/mcp*` and OAuth paths |

## Project Rules & Collaboration

Studio discovers `./AGENTS.md`, `./agent.md` and `./CLAUDE.md` case-insensitively. Under **Tools & Extensions**, choose a lightweight hint (default), full rules or no rules. Returning `ctx_rev` prevents unchanged rules from being attached again.

For **Multi-Session Collaboration**, use `think + blackboard` to share progress and session locks to coordinate edits.

## Documentation & Policies

- **[Primary English README (`README.md`)](README.md)** · **[简体中文首页 (`README_CN.md`)](README_CN.md)** · **[Compatibility Matrix (`COMPATIBILITY.md`)](COMPATIBILITY.md)**
- **[Docs Hub (`docs/en/README.md`)](docs/en/README.md)** · **[AI Setup Guide (`docs/en/AI_SETUP_GUIDE.md`)](docs/en/AI_SETUP_GUIDE.md)**
- [AGENTS.md](AGENTS.md) · [host_skills/SKILL.md](host_skills/SKILL.md) · [PRIVACY_EN.md](PRIVACY_EN.md) · [SECURITY_EN.md](SECURITY_EN.md) · [CHANGELOG.md](CHANGELOG.md)

## License

Released under the [MIT License](LICENSE).
