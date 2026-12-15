# DotWeb2PC setup guide for users and local agents

> [简体中文](../AI_SETUP_GUIDE.md) · **English** · [Docs Home](README.md) · [Project README](../../README.md)

**Two messages go to different places.** Send Studio's deployment prompt to Claude Code or Codex on your computer. Only the connection instruction that the local agent returns goes to ChatGPT Work.

## 1. Agree on the scope

- **Local agent:** Check the operating system, checkout and folders the user has allowed. Prepare only the approved environment, verify the gateway and sync supporting files. If Studio is already running, skip to Section 3. Do not overwrite existing settings.
- **Assistant without local shell access:** Walk the user through Section 2 on their computer. Do not ask for screenshots containing private URLs, passphrases or pairing codes.
- **User:** Sign in, check the domain and permissions, and approve OAuth yourself. Do not give the agent credentials. Use `/mcp/readonly` for inspection. Use `/mcp` only if the work requires edits or execution and the workspace permits it.

## 2. Launch the local console

1. Use the current **DotWeb2PC** checkout, or clone or fully extract a ZIP from the project repository the user verified. Do not substitute an older upstream WebAI2PC release. Source installs need Python 3.10+. On Windows without Python, use the matching `*win64-full.zip` if available.
2. On Windows, double-click `一键启动_Cosmos_MCP.bat`. On macOS or Linux, run `chmod +x start_cosmos_mcp.sh && ./start_cosmos_mcp.sh` in the project folder.
3. Open `http://127.0.0.1:8096/` or your configured port. A successful `/healthz` check means the local service is up, not that the plugin is connected.

## 3. Connect ChatGPT Dot using the Setup Wizard

1. **Generate the deployment prompt.** In **Setup Wizard**, choose Claude Code or Codex, the built-in browser (Firefox ESR), relay model, workspace and authentication (OAuth by default). A VPS and domain are optional. Click **Generate 1-Click Agent Prompt**, review it and click **Copy Prompt**. Naming a candidate folder does not grant access.
2. **Send it to your local agent.** Give the prompt to the Claude Code or Codex instance you selected. Review its plan. The agent checks the workspace and gateway, sets up the relay model, syncs `dotctl.py`, browser notes, agent guidelines and toolchain scripts, and returns a connection instruction.
3. **Authorize and test in person.** Sign in to ChatGPT and open Dot in the built-in browser's normal login window, without a debug port. In a new ChatGPT Work chat in that same window, paste the **connection instruction** and select `Plugin Creator` from the `@` menu before sending. Create the private `DotWeb2PC` MCP plugin, check its domain and scope, and approve OAuth 2.1 yourself. Each account needs separate approval using the same plugin name.

Back in the wizard, click **Test Connection**, then **Copy First Message**. Send it in a new Dot chat (default: `@DotWeb2PC call pc_get_status`). Check both the device and the allowed workspace folders before considering setup complete.

**Direct API privacy note:** Direct API mode may automatically read an Access Token from the signed-in session, switch to API messaging and attempt automatic renewal before expiry. MCP plugin authorization is separate from browser session access. Never send passwords, tokens, cookies or pairing codes in chat. See the [privacy notice](../../PRIVACY_EN.md).

### 7 built-in plugin options and `dotctl` cleanup

**Settings → Models & Dot Plugin** (`#settings/claude-dot`) has 7 built-in options, all on by default: Astra guidelines, VPS tunnel isolation, Dot usage attribution, Keep development permissions, Browser checks, Mac toolchain bridge (`onmac`) and Windows toolchain bridge (`onwin`). Click **Sync Plugin** after making changes. Keeping development permissions does not elevate them.

- `dotctl wait TID` waits for this round's results without cleaning scratch. Exit code 3 means the task is still running. Wait again with the same ID. With no number, `--quiet` only hides progress messages.
- `dotctl close TID` closes the task and immediately attempts to clean its verified, completed scratch directories. Move deliverables out first. A missing check code protects the corresponding directory by default. Only consider the one-time `--force-clean` override after manual review. To retain everything, use `dotctl close TID --keep-scratch`; later sweeps will skip the files too.
- `dotctl clean --all-closed --dry-run` previews cleanup and protects the 3 most recent eligible closed tasks by default (adjust with `--keep-recent N`). For one task use `dotctl clean --task TID --dry-run`; recent-task protection does not apply. Only omit `--dry-run` if you intend to delete the listed files.

### Upstream Gemini compatibility (not a Dot wizard step)

Only for upstream WebAI2PC builds with Gemini support, see the [upstream instructions](01_web_gemini_and_mobile.md). Use the **MCP Server URL** field at [Gemini Connectors](https://gemini.google.com/customize/connectors). Do not open `/mcp` in your browser address bar.

## 4. Optional Cloudflare fixed gateway (`#settings/gateways`, Option 2)

Follow these steps only if the user has chosen to deploy a gateway in their own Cloudflare account:

1. **Open Gateway Settings & Expand Card 2**:
   - In the local console, click `Settings` at the top-right -> `Connections & Gateways` on the left (`http://127.0.0.1:8096/#settings/gateways`; if `@DotWeb2PC` is already connected, ask the AI to open this page directly).
   - Locate **Option 2 · Serverless Fixed URL: `Cloudflare Dedicated Fixed Gateway`** and click `Configure ▾` on the right (all 3 gateway cards have independent toggles and run concurrently—deploying Option 2 will not disconnect Option 1).
2. **Deploy in 3 Steps (~3 Seconds)**:
   - **Step 1: Open the prefilled token page**: Click `Step 1: Open Prefilled Cloudflare Token Page (Google Sign-In Supported)`. Sign in to Cloudflare (required Workers permissions are pre-selected), scroll to the bottom, click `Continue to summary` -> `Create Token`, and copy the API token.
   - **Step 2: Paste the token (optional custom domain)**: Return to the local console and paste the token into `Step 2: Paste API Token (Shredded Immediately After Deploy)`. If you have an Active Zone domain under Cloudflare, optionally enter a subdomain in `Optional: Custom Domain (Active Zone)` (e.g., `mcp.yourdomain.dpdns.org`). If your token spans multiple Cloudflare accounts, select the target account from the dropdown.
   - **Step 3: Deploy & replace the URL**: Click the blue `One-Click Deploy & Enable (~3s)` button. The system claims a subdomain if needed, deploys the free Cloudflare Workers + SQLite Durable Object hibernation gateway, and outputs your fixed `https://*.workers.dev/mcp` (and `/mcp/readonly`) URL.
3. **Post-Deploy Token Safety, Channel Dependencies & Regional Proxy Rules**:
   - After deployment, `shred_cloudflare_api_token` clears the deployment token. You can export an identity recovery card as a PNG encrypted with `scrypt + AES-256-GCM`. Check the gateway using **Copy This Card URL**. If the address changed, generate a new prompt and repeat Section 3 to update and test the connection.
   - **Option 2 (`workers_dev` / `cf_workers`) Encryption, Dependencies & Proxy Boundary**: Uses pure Python stdlib `ssl.create_default_context()` certificate-chain verification over an outbound **`443 WSS` (`TLS 1.2 / TLS 1.3` encrypted WebSocket)** binary multiplexed connection (**zero external binary dependencies**; no `Node.js`, `wrangler`, or `cloudflared`), generating a current-user-only (Windows `icacls` / Unix `0600`) **`256-bit` (64-hex) `workers_tunnel_secret`** verified in constant time (`constantTimeEqual`) on `/_cosmos_tunnel`. Public `HTTPS/TLS` terminates at **your own Cloudflare account edge (Worker + SQLite Hibernation Durable Object)** (entry allowlist permits only OAuth and `/mcp*` routes), then locally blocks `/studio` and enforces **`OAuth 2.1 + PKCE (SHA-256)`** + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) audience isolation; subject to Cloudflare Workers Free `100,000` req/day cap (Error `1027`) and `125`s default edge read timeout. **Mainland China note**: default `*.workers.dev` suffers full DNS pollution (`100%` unproxied timeout), so without a custom domain your PC **must keep a local HTTP/HTTPS proxy (Clash / Mihomo / v2rayN, or `HTTPS_PROXY` / `WSS_PROXY`) continuously open with rules covering `*.workers.dev`** (`NO_PROXY` preserving `127.0.0.1,localhost,::1`); binding an Active Zone Custom Domain enables proxy-free direct connection in Mainland China.
   - **Encryption & Dependency Contrast with Option 1 & Option 3**: Option 1 primary ("Built-in OpenSSH Direct Connect", `*.srv.us`) needs only OS `ssh` + outbound TCP `22` (local `Ed25519` key + `SSHv2 ChaCha20-Poly1305 / AES-256-GCM` encrypted tunnel + `HTTPS/TLS` + local `OAuth 2.1 PKCE S256`, `10s` startup wait budget, proxy-free on typical Mainland home broadband); its independent backup **`Cloudflare Temporary Encrypted Tunnel (trycloudflare Backup)`** and Option 3 Sub-option B `--mode cloudflare_token` both use **`SHA-256`** verified official `cloudflared` over outbound port `443` **`TLS + HTTP/2`** (`--protocol http2`), auto-downloaded from GitHub Releases or `COSMOS_CLOUDFLARED_MIRROR` into `bin/` if absent (where `*.trycloudflare.com` terminates public TLS at Cloudflare edge with `Cf-Ray`/`X-Forwarded-*` `/studio` blocking, changes URL on reboot, has no SLA, `ha-connections:1` `4–21s` `530`/`1033` gaps, and `200` concurrency limit, while `cloudflare_token` stores its token under user-only ACLs with `[REDACTED_TUNNEL_TOKEN]` log redaction, requires Zero Trust forwarding to `http://127.0.0.1:8096`, and requires turning off `Bot Fight Mode`); Option 3 Sub-option A **`Self-Hosted 24h Cloud Server Hub` (`--mode vps_hub`) & `Self-Hosted SSH Reverse Tunnel` (`--mode vps`)** one-click deploy **Caddy v2.11+** on **your own Linux server** with automatic **`TLS 1.2 / TLS 1.3` ACME certificates** (Let's Encrypt domain cert or short-lived public-IP ACME + `sslip.io` fallback), **terminating public TLS 100% on your own server with zero third-party cloud decryption**, preferring a dedicated local `Ed25519` key `secrets/vps_id_ed25519` (first-time SSH password used in memory only and never saved to disk), attaching `/_cosmos_node` over `443 WSS` + **`256-bit` `vps_node_secret`** (`hmac.compare_digest` auth, remote `auth.json` stripped of `local_api_token`) or OpenSSH **`SSHv2`** `-R` reverse tunnel, with zero Cloudflare dependency, zero daily cap, zero `125s` timeout, and proxy-free direct connectivity on Mainland/HK/SG servers; Option 3 Sub-option B **Generic Self-Hosted HTTPS Reverse Proxy (`--mode custom` / `reverse_proxy`)** terminates `TLS 1.2/1.3` at your own Caddy / Nginx proxy (or FRP TLS SNI passthrough) with local `GatewayContextASGI` trusted `Host` allowlist checks (HTTP `421` for unknown hosts), and all channels block `/studio` and enforce `OAuth 2.1 + PKCE (SHA-256)` + [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) audience isolation.

   - **Only for `--mode vps`**: have the administrator set `ClientAliveInterval 15` and `ClientAliveCountMax 3` in the tunnel user's `Match User` block in `/etc/ssh/sshd_config`. Keep existing port and no-shell restrictions. Verify before reloading. New sessions normally release stale listeners in about 45 seconds; see the [troubleshooting guide](04_gateways_and_troubleshooting.md).

## 5. 4-Tier Security Permissions & Parent Read-Only Layering

In the left column "Open Workspace Directories" card on the local console home page, users can adjust open folders and permission tiers live (takes effect immediately, no restart required):

1. **4 Security Tiers**:
   - **`Read-Only` (`L1`)**: Allows reading files, searching code, and inspecting built-in skills only; blocks all file writes and command execution. Switch to Read-Only anytime from the home page's `Current Permissions` 4-tier bar or the system tray right-click menu.
   - **`Edit-Only` (`L2`)**: Allows reading and editing code plus `.docx`/`.xlsx` files inside writable workspaces; blocks terminal commands, Python scripts, and peripheral packs.
   - **`Workspace Dev` (`L3`, Recommended Default)**: Allows reading/writing files, moving files to recoverable trash, and running windowless commands/Python inside open writable workspaces; read-only reference directories remain strictly read-only.
   - **`Full-Disk Dev` (`L4`)**: Allows reading, writing, and running commands across any path on the machine while keeping sensitive credential directories isolated and preserving pre-edit snapshots and recoverable trash.
2. **Adding Directories & Parent Read-Only / Child Writable Layering**:
   - Click `Pick Folder` (or paste a path and click `Add`) to add a workspace directory.
   - To let the AI reference an entire monorepo while restricting edits to a single subfolder, check `Add as Read-Only Reference Directory` and add the outer parent folder first, then uncheck it and add the inner subproject folder. Permissions resolve automatically by longest path prefix.
   - Every file edit and cleanup action can be restored from the right column `Live Activity & Undo` (`Edit Undo` with diff preview and `Trash Bin`).

## 6. Asking Your Connected AI to Open Settings Pages Directly

Select your installed plugin in chat, for example:

- `@DotWeb2PC open the local gateway settings and walk me through configuring a fixed URL.`
- `@DotWeb2PC check my allowed workspace folders and current permission tier.`

Built-in help:
- Use `pc_get_status(guide="chatgpt_dot")` for setup instructions. Other topics include `"gateways"`, `"cloudflare"`, `"permissions"`, `"dot_pool"`, `"packs_and_skills"`, `"troubleshooting"` and `"all"`.
- On the main endpoint, `pc_get_status(open_page="claude-dot")` opens **Models & Dot Plugin**. Other pages include `"gateways"`, `"auth"`, `"studio"`, `"runtime"`, `"tools"`, `"skills"`, `"usage"`, `"appearance"` and `"tutorials"`. The read-only endpoint does not open a browser.
- `pc_skill_hub(action="load", skill="webai2pc-setup-tutorial")` (also available under `L1` Read-Only and `/mcp/readonly`) to load the complete built-in UI button reference tutorial.

## 7. Quick Troubleshooting Reference

1. **Double-clicking the Windows startup script does nothing or reports missing files**:
   - Extract the entire DotWeb2PC ZIP to a normal folder first, then run `一键启动_Cosmos_MCP.bat`. Do not launch it inside a ZIP preview.
2. **Authorization page on `*.workers.dev` fails to open or background WSS repeatedly times out in Mainland China**:
   - In Mainland China, `*.workers.dev` suffers full DNS pollution across carrier and public DNS (`100%` unproxied timeout). Without a custom domain, **keep your local HTTP/HTTPS proxy continuously open while running, with routing rules covering `*.workers.dev`** (if rule mode misses `*.workers.dev` during initial `/consent` login, you may temporarily switch to Global mode to approve, **but daily background runtime still requires proxy rules covering `*.workers.dev`**; also keep `127.0.0.1,localhost,::1` in `NO_PROXY` if set). For proxy-free direct connectivity in Mainland China, bind an Active Zone Custom Domain on Card 2 (with `Bot Fight Mode` off), or use Card 1 `*.srv.us` / Card 3 self-hosted server.
3. **One-click approve does not appear, or the consent page asks for a code/passphrase**:
   - Return to the normal login window. Verify the domain and requested permissions. If pairing is required, check **Details & Pairing** in local Studio and enter the code yourself only on the verified consent page, never in chat.
4. **You only need read access or the workspace restricts writes**:
   - In **Details & Pairing**, expand the read-only address and select **Copy Read-Only URL** for `/mcp/readonly`. Check that consent is read-only. If you need additional permissions, ask the workspace administrator first.
5. **Test Connection reports online, but the tools are missing in a new chat**:
   - Check that Work received the local agent's connection instruction and that you authorized the plugin in this account. Use **Copy First Message** in the wizard, select the right plugin and verify the `pc_get_status` result.
6. **Keeping the same fixed URL after migrating to a new PC or reinstalling OS**:
   - On the old PC, open `#settings/gateways` Card 1, click `Export Identity Recovery Card PNG`, and set a passphrase to save the image. On the new PC, click `Import Recovery Card PNG`, upload the image, and enter the passphrase to restore your original fixed URL without rebinding web connectors.
