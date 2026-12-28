# DotWeb2PC 安装与接入指南（本地 Agent 与用户分工）

> **简体中文** · [English](en/AI_SETUP_GUIDE.md) · [中文文档](README.md) · [项目首页](../README_CN.md)

**两段文字，两个收件人。** Studio 生成的是给本地 Claude Code / Codex 的部署提示词。配置完成后，本地 Agent 返回的连接指令才发给 ChatGPT Work。

## 一、先确认范围

- **本地 Agent**：确认操作系统、项目目录和用户允许开放的文件夹。只在授权范围内准备本机环境、核验网关并同步配套文件。若已启动 Studio，直接进入第三节，不要重复启动或覆盖用户配置。
- **没有本机终端权限的助手**：请用户在本机执行第二节的操作，按实际界面逐步核对。不要要求用户发来包含连接地址、口令或配对码的截图。
- **用户本人**：在普通登录窗口登录、核对授权目标和权限，亲自完成 OAuth 确认。不要把凭据交给 Agent。只需查看文件时使用 `/mcp/readonly`；确需读写或执行时，先确认工作区允许，再使用 `/mcp`。

## 二、启动本地控制台

1. 使用当前 **DotWeb2PC** 源码目录，或从用户确认的本项目仓库克隆或下载 ZIP 并完整解压。不要把上游 WebAI2PC 的旧版安装包当作本项目。源码运行需 Python 3.10+；若 Windows 电脑没有 Python，可使用对应版本的 `*win64-full.zip`（如有）。
2. Windows 双击 `一键启动_Cosmos_MCP.bat`；macOS / Linux 在项目目录执行 `chmod +x start_cosmos_mcp.sh && ./start_cosmos_mcp.sh`。
3. 打开 `http://127.0.0.1:8096/`（若改过端口则按实际地址）。`/healthz` 只能确认本地服务就绪，不能证明插件已接通。

## 三、按首页向导接入 ChatGPT Dot

1. **生成部署提示词**：在「接入向导」选择开发环境（Claude Code 或 Codex）、内置浏览器（Firefox ESR）、传话模型、工作目录与认证方式（默认 OAuth）。没有 VPS 或域名也可配置。点「生成 Agent 一键部署提示词」，核对后点「复制提示词」。填写候选目录不会自动授予访问权限。
2. **交给本地 Agent 执行**：将提示词发给刚选的 Claude Code / Codex。核对它返回的步骤清单。由它检查工作目录与网关、配置传话模型、同步 `dotctl.py`、浏览器适配说明、工作守则和工具链桥接脚本，最后给出连接指令。
3. **本人授权并测试**：在内置浏览器的普通登录窗口（不带调试端口）登录 ChatGPT，打开 Dot。在同一个窗口新建 ChatGPT Work 对话，亲自粘贴**连接指令**，从 `@` 列表选中 `Plugin Creator` 再发送。创建仅本人可见的 `DotWeb2PC` MCP 插件，核对域名与权限后亲自完成 OAuth 2.1 授权。每个账号都要单独授权，插件名保持一致。

回到向导点「测试连接」，再点「复制首句唤醒词」，在 Dot 新对话中发送（默认 `@DotWeb2PC 调用 pc_get_status`）。核对返回的设备与开放目录。只有两项都正确，才算接通。

**直连 API 的隐私边界**：直连 API 模式可能从登录会话自动读取 Access Token，改用 API 收发消息，并在到期前尝试自动续期。MCP 插件授权与会话访问是两件事。不要把密码、Token、Cookie 或配对码发到聊天里。如果在「多号池」填了 FlareSolverr 地址，续期遇到 Cloudflare 验证时会把该号的 ChatGPT 会话 Cookie（不含 Cloudflare 自己的 Cookie）发给这个地址，所以只填本机（`127.0.0.1`）上的 FlareSolverr。 详见[隐私说明](../PRIVACY.md)。

### 7 项内置插件与 `dotctl` 清理规则

「设置 → 模型与 Dot 插件」（`#settings/claude-dot`）提供 7 项默认开启的内置优化：Astra 工作守则、VPS 隧道隔离、Dot 用量归因、开发权限保持、浏览器自检、Mac 工具链桥接（`onmac`）和 Windows 工具链桥接（`onwin`）。按需调整后点「同步插件」；升级后点一次，还会把已安装的传话代理与技能副本更新到新版，保留其中的传话模型、思考强度和个人补充（手动改过的副本不会动）。开发权限保持不会自动提升权限。

- `dotctl wait TID` 等待本轮结果，不清理 scratch。退出码 3 表示仍在进行，可用原任务号继续等待；`--quiet` 不带数字时只隐藏进度提示。
- `dotctl close TID` 结单后立即尝试清理该任务已核实完成的临时目录。先把交付物移出 scratch。缺核对码时，默认保留对应目录；只有人工核实后才考虑本次结单的 `--force-clean`。要保留全部临时文件，用 `dotctl close TID --keep-scratch`，后续批量清理也会跳过。
- `dotctl clean --all-closed --dry-run` 只预览，默认保护最近 3 个符合条件的已结任务（可用 `--keep-recent N` 调整）。`dotctl clean --task TID --dry-run` 只预览单个任务，不受最近 3 个的保护。去掉 `--dry-run` 才会删除。

### 上游 Gemini 兼容说明（不是 Dot 向导步骤）

仅在使用支持 Gemini 的上游 WebAI2PC 版本时参阅[上游教程](01_网页版Gemini与手机远程连接教程.md)。在 `https://gemini.google.com/customize/connectors` 的 **MCP Server URL** 字段填写连接地址。不要把 `/mcp` 直接粘贴到浏览器地址栏里打开。

## 四、按需配置 Cloudflare 固定网关（`#settings/gateways` 方式 2）

仅当用户选用自己的 Cloudflare 账号部署网关时执行以下步骤：

1. **进入网关设置页展开第 2 张卡片**：
   - 在本地控制台右上角点击 `设置` -> 左侧栏选择 `连接与网关`（浏览器地址为 `http://127.0.0.1:8096/#settings/gateways`；若已连上 `@DotWeb2PC`，可直接让 AI 帮忙打开此页）。
   - 找到 **第 2 类 · 无服务器固定网址：`Cloudflare 专属固定网关`**，点击卡片右侧的 `配置 ▾`（3 张网关卡片支持独立开关同时在线，部署期间不会断开正在使用的第 1 类通道）。
2. **三步完成 3 秒一键部署**：
   - **① 打开预填权限页生成令牌**：点击卡片内的 `第 1 步：打开 Cloudflare 预填权限页（支持 Google 快捷登录）`。在打开的 Cloudflare 网页登录账号（所需 Workers 权限已自动勾选），滚动到底部点击 `Continue to summary` -> `Create Token`，复制生成的 API 令牌。
   - **② 粘贴令牌（可选填自有域名）**：回到本地控制台，把令牌粘贴进 `第 2 步：粘贴 API 令牌（部署后立即销毁）` 输入框。若用户在 Cloudflare 名下有已激活的域名（Active Zone），可在右侧 `选填：自定义域名（Active Zone，国内免切代理）` 填入子域名（例如 `mcp.yourdomain.dpdns.org`）；若账号下有多个 Cloudflare 账户，在下拉框选定目标账户。
   - **③ 点击部署并替换网址**：点击蓝色按钮 `一键部署并开启（约 3 秒）`。系统会自动认领子域并部署免费 Cloudflare Workers + SQLite Durable Object 休眠网关，生成固定的 `https://*.workers.dev/mcp`（及 `/mcp/readonly`）。
3. **部署后的令牌安全、通道依赖与国内代理边界**：
   - 部署后，`shred_cloudflare_api_token` 清除部署令牌。可导出使用 `scrypt + AES-256-GCM` 加密的身份恢复卡 PNG。点击「复制此卡地址」核对网关。若连接地址有变，在接入向导重新生成部署提示词，按第三节更新连接并验证。
   - **通道 2（`workers_dev` / `cf_workers`）加密链路、依赖与代理要求**：本机采用纯 Python 标准库 `ssl.create_default_context()` 校验证书链，建立出站 **`443 WSS`（`TLS 1.2 / TLS 1.3` 加密 WebSocket）** 二进制多路复用长连接（**零外部二进制依赖**，免装 `Node.js`、`wrangler` 或 `cloudflared`），自动生成当前用户独占权限（Windows `icacls` / Unix `0600`）的 **`256-bit`（64 位十六进制）`workers_tunnel_secret`** 并在 Worker 端 `/_cosmos_tunnel` 做常量时间比对校验；公网 `HTTPS/TLS` 在**用户本人名下的 Cloudflare 账号边缘（Worker + SQLite Hibernation Durable Object）**终结（入口白名单仅放行 OAuth 与 `/mcp*` 路由），回源后本机拦截 `/studio` 并强制执行 **`OAuth 2.1 + PKCE（SHA-256）`** 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离；受 Cloudflare Workers Free 每日 `100,000` 次请求上限（超限返 `1027`）与边缘默认 `125` 秒反代读超时约束。**中国大陆网络特别注意**：`*.workers.dev` 在国内存在全量 DNS 污染（裸连 `100%` 超时），若未绑定自定义域名，**本机运行期间必须保持系统 HTTP/HTTPS 代理（Clash / Mihomo / v2rayN 或 `HTTPS_PROXY` / `WSS_PROXY`）常开且分流规则覆盖 `*.workers.dev`**（若设 `NO_PROXY` 须保留 `127.0.0.1,localhost,::1`）；绑定同账号下自定义域名（Active Zone）后可实现国内免代理直连。
   - **与通道 1 / 通道 3 的加密与依赖对照**：通道 1 首选「系统内置 OpenSSH 免登录直连」（`*.srv.us`）仅依赖系统自带 `ssh` 与出站 TCP `22` 端口（本机 `Ed25519` 密钥 + `SSHv2 ChaCha20-Poly1305 / AES-256-GCM` 加密隧道 + `HTTPS/TLS` + 本地 `OAuth 2.1 PKCE S256`，启动等待预算 `10` 秒，国内家庭宽带通常免代理直连）；卡片内配独立开关并存的备用 **`Cloudflare 临时加密通道（trycloudflare 备用）`** 及通道 3 子项 B `--mode cloudflare_token` 均依赖经 **`SHA-256`** 校验下载的官方 `cloudflared` 建立出站 `443` **`TLS + HTTP/2`**（`--protocol http2`）加密隧道（未装时首次从 GitHub Releases 或 `COSMOS_CLOUDFLARED_MIRROR` 自动校验下载至 `bin/`；其中 `*.trycloudflare.com` 公网 TLS 在 Cloudflare 边缘终结并经 `Cf-Ray`/`X-Forwarded-*` 拦截 `/studio`，重启必换域名、无 SLA、单控制流重连有 `4–21s` 空窗返 `530`/`1033` 且限 `200` 并发，`cloudflare_token` 令牌独占存储并脱敏为 `[REDACTED_TUNNEL_TOKEN]`，额外需 Zero Trust 指向 `http://127.0.0.1:8096` 的转发并关闭自定义域 `Bot Fight Mode`）；通道 3 子项 A **`自有云服务器 24h 主站`（`--mode vps_hub`）与 `自有服务器 SSH 反向隧道`（`--mode vps`）** 一键在**用户自己的 Linux 服务器**部署 **Caddy v2.11+** 自动签发续期 **`TLS 1.2 / TLS 1.3` ACME 证书**（Let's Encrypt 域名证书或公网 IP 短期 ACME + `sslip.io` 备用证书），**公网 TLS 完全在用户自有服务器上终结、零第三方云平台过境解密**，部署优先使用本机 `Ed25519` 密钥 `secrets/vps_id_ed25519`（首次 SSH 密码仅内存握手绝不落盘），`vps_hub` 经 `443 WSS` + **`256-bit` `vps_node_secret`**（`hmac.compare_digest` 常量时间鉴权、云端 `auth.json` 剥离 `local_api_token`）挂载 `/_cosmos_node`，`vps` 建立系统 OpenSSH **`SSHv2`** `-R` 反向隧道，零 Cloudflare 依赖、零日请求上限与 `125s` 超时限制，国内或港新机房全程免代理直连；通道 3 子项 B **通用自建 HTTPS 反代（`--mode custom` / `reverse_proxy`）** 由用户自控 Caddy / Nginx 终结 `TLS 1.2/1.3`（或 FRP TLS SNI 透传）并经本机受信任 `Host` 白名单校验（未知域名返 `421`），全通道统一阻断 `/studio` 并执行 `OAuth 2.1 + PKCE（SHA-256）` 与 [RFC 8707](https://datatracker.ietf.org/doc/html/rfc8707) 受众隔离。

   - **仅 `--mode vps`**：请 VPS 管理员在 `/etc/ssh/sshd_config` 的隧道用户 `Match User` 段设置 `ClientAliveInterval 15` 和 `ClientAliveCountMax 3`，保留端口与无 shell 限制，验证配置后再重载。新会话失联时通常约 45 秒释放端口，详见[排障手册](04_三大连接通道选型与网络排障手册.md)。

## 五、4 档安全权限与父目录只读分层

在本地控制台主控首页左栏「开放工作目录」卡片中，用户可以随时调整开放范围与权限档位（点击即生效，无需重启）：

1. **4 档安全权限说明**：
   - **`只读`（`L1`）**：仅允许读取文件、检索代码与查阅内置技能，禁止修改任何文件或执行命令。在主控台「当前权限设置」4 档切换条或系统托盘右键菜单可随时切入只读。
   - **`仅改文件`（`L2`）**：允许在可读写工作目录内读取和修改代码及 `.docx` / `.xlsx` 文档，禁止执行终端命令、Python 脚本和外设扩展包。
   - **`工作区开发`（`L3`）**：允许在已开放的可读写工作目录内读写文件、移入安全回收箱、后台无窗口执行命令与 Python 脚本；只读参考目录内仅允许读取。
   - **`全盘开发`（`L4`，默认推荐）**：允许跨本机任意路径读写与运行命令，同时保留系统敏感密钥目录隔离、写前快照与安全回收箱保护。
2. **添加工作目录与父只读子读写分层**：
   - 点击 `选文件夹`（或粘贴路径点 `添加`）即可增加工作目录。
   - 若希望让 AI 参考整个大仓库但只修改其中某个子目录，可先勾选 `以只读参考目录添加` 添加外层父目录，再关闭该开关添加内部子项目目录；系统按最长路径前缀自动匹配读写权限。
   - 所有文件修改与清理均可在主控首页右栏 `实时动态与撤回` 的 `修改撤回`（查看 Diff 一键回退）与 `回收箱` 中恢复。

## 六、已连上连接器后直接让 AI 打开对应设置页的方法

完成绑定后，在聊天中选中实际插件名，例如：

- `@DotWeb2PC 帮我打开本机网关设置页，教我配置固定网址。`
- `@DotWeb2PC 帮我核对开放目录和当前权限。`

可用的内置帮助：
- 用 `pc_get_status(guide="chatgpt_dot")` 查看接入教程。其他主题包括 `"gateways"`、`"cloudflare"`、`"permissions"`、`"dot_pool"`、`"packs_and_skills"`、`"troubleshooting"` 和 `"all"`。
- 主端点上可用 `pc_get_status(open_page="claude-dot")` 打开「模型与 Dot 插件」。其他页面包括 `"gateways"`、`"auth"`、`"studio"`、`"runtime"`、`"tools"`、`"skills"`、`"usage"`、`"appearance"` 和 `"tutorials"`。只读端点不会打开浏览器。
- 调用 `pc_skill_hub(action="load", skill="webai2pc-setup-tutorial")`（在 `L1` 只读档位与 `/mcp/readonly` 端点下同样可用），加载完整的内置界面按钮对照教程。

## 七、常见卡点排障速查

1. **Windows 双击启动脚本没反应或提示找不到文件**：
   - 先把 DotWeb2PC 的 ZIP 完整解压到普通目录，再运行 `一键启动_Cosmos_MCP.bat`。不要在压缩包预览窗口里运行。
2. **中国大陆使用 `*.workers.dev` 时授权页打不开或后台隧道反复超时重连**：
   - `*.workers.dev` 在中国大陆运营商与公共 DNS 下存在全量 DNS 污染（无代理裸连 `100%` 超时）。若未绑定自定义域名，**本机后台运行期间必须保持系统 HTTP/HTTPS 代理常开且规则允许代理访问 `*.workers.dev`**（首次打开 `/consent` 授权页若规则漏掉 `*.workers.dev` 可临时切全局完成授权，但切回规则模式后日常仍须让规则覆盖 `*.workers.dev`，关闭代理或直连会导致 `443 WSS` 断连；若设了 `NO_PROXY` 务必保留 `127.0.0.1,localhost,::1`）。若需国内免代理直连，请在第 2 张卡片绑定同 Cloudflare 账号下的自定义域名（Active Zone，并关闭该域 `Bot Fight Mode`），或使用第 1 张卡片 `*.srv.us` / 第 3 张卡片自有云服务器。
3. **点击授权页时未出现一键允许，或提示需要输入口令**：
   - 回到普通登录窗口，核对授权页的域名与所需权限。确需配对时，在本机控制台「详情与配对」查看动态配对码，只在核实过的授权页中由本人输入。不要发到聊天里。
4. **只需要读取文件或工作区限制写入**：
   - 打开「详情与配对」中的「只读地址」，点「复制只读地址」获取 `/mcp/readonly`。确认授权范围为只读。如需更多权限，先联系工作区管理员。
5. **「测试连接」显示在线，但新对话找不到工具**：
   - 确认发送给 Work 的是本地 Agent 返回的连接指令，插件已在当前账号授权。再从向导复制首句唤醒词，选择正确插件，核对 `pc_get_status` 结果。
6. **换新电脑或重装系统后想保留原固定网址**：
   - 在旧电脑打开 `#settings/gateways` 第 1 张卡片底部点击 `导出身份恢复卡 PNG` 设口令保存图片；新电脑点击 `导入恢复卡 PNG` 上传图片并输入口令，即可原样恢复固定网址，无需重绑网页端连接器。
