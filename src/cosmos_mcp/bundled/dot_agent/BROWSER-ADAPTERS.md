# DotWeb2PC 跨浏览器自动化适配指南

本文档面向用户的本地部署代理（Claude Code / Codex），说明如何按用户选定的浏览器适配打包的 `dotctl.py` 驱动层，同时复用同一套任务书、核对码、结束标记（sentinel）与并发状态机。

---

## 共同的页面 DOM 契约（所有浏览器复用）

无论底层传输协议是 WebDriver BiDi、CDP 还是 Safari Web Extension 桥接，ChatGPT Dot 页面（`https://chatgpt.com/dots/...`）的核心选择器完全一致：

| 用途 | CSS 选择器 / 判定逻辑 |
|---|---|
| 消息列表行 | `article.message-row`（属性 `data-message-id`、类 `.self`、属性 `data-dot-message="true"`、正文 `.message-body`、时间 `aria-describedby`） |
| 消息滚动容器 | `[data-role=messages-scroll]`（虚拟列表：离屏行需 `scrollIntoView({block: 'center'})` 后轮询读取 `.message-body`） |
| 输入框 | `[data-role=composer] .ProseMirror`（通过 `focus()` + `document.execCommand('insertText', false, line)` 与换行输入） |
| 发送按钮 | `[data-role=composer]` 所在 `form` 内的 `button[aria-label="Send"]` |
| 状态指示器 | `.typing-indicator`、`.typing-bubble`（打字中 `typingOnly`）、`.working-indicator`（Astra 工作中 `working`），通过 `data-visible="true"` 或 `data-active="true"` 判断 |
| Cloudflare / 登出检测 | 标题/正文含 `just a moment|请稍候|verify you are human|确认您是真人` 或存在 `iframe[src*="challenges.cloudflare.com"]` / `#challenge-form`；登出检测按钮文本 `Log in` |

---

## 0. 内置浏览器（Firefox ESR，默认推荐）

DotWeb2PC Studio 内置了一键下载管理的独立 **Firefox ESR**（由 Mozilla 官方发布并校验 `SHA256SUMS`，安装于 `<state>/browsers/firefox-esr/`，自动写入 `distribution/policies.json` 关闭自动更新、遥测与首次引导页），**不依赖系统浏览器、不受 Linux Snap 沙箱限制，也不影响日常浏览器**：

1. **安装内置浏览器**：在 Studio 主控台「多号池」卡片顶部点击 **安装内置浏览器**，或调用本机 Studio 接口 `POST /api/studio/builtin-browser/install` 并轮询 `GET /api/studio/builtin-browser` 直到 `installed: true`。
2. **创建槽位并启动登录**：在「多号池」创建 `browser: "builtin"` 的账号槽位（每个槽位拥有独立 profile 目录与 BiDi 调试端口，默认 `9333` 起分配），点击 **登录**（或调用 `POST /api/studio/dot-pool/launch`）由用户亲自登录 ChatGPT；登录完成、打开 Dot 页面后关闭这个窗口，之后由 `dotctl launch` 以自动化模式重新打开。
3. **自动联动 `dotctl.py`**：配置 `DOTWEB2PC_STUDIO_URL=http://127.0.0.1:<studio_port>` 后，`dotctl.py` 会从 `/api/studio/dot-pool/active`（或 `--account <ID>`）读取 `browser: "builtin"`、`executable` 与 `debug_port`，直接复用内置 Firefox WebDriver BiDi 驱动（启动参数同 Firefox：`-no-remote -profile <dir> --remote-debugging-port <port>`，环境变量 `MOZ_NO_REMOTE=1`）。
4. **自检**：在含 `websockets` 的独立虚拟环境中运行 `dotctl.py status`（或 `dotctl.py --account <ID> status`），确认 `logged_in: true`、`composer_ready: true`。

---

## 1. 本机 Firefox（开箱即用）

打包的 `dotctl.py` 原生基于 **Firefox WebDriver BiDi**，无需改写驱动代码：

1. **安装依赖**：在独立 venv 中安装 `websockets`（`pip install websockets`），验证 `python3 -m py_compile dotctl.py` 与 `dotctl.py --help`。
2. **独立 Profile**：默认位于 `~/.local/share/dotbot/firefox-profile`（可通过 `--profile` 或 `DOTBOT_PROFILE` 覆盖），启动参数为：
   ```bash
   firefox --no-remote --new-instance --profile <PROFILE_DIR> --remote-debugging-port 9333 https://chatgpt.com/
   ```
3. **后台防休眠与稳定性 `user.js`**（写入 `<PROFILE_DIR>/user.js`）：
   ```js
   // 避免后台/最小化窗口节流定时器导致长任务轮询变慢
   user_pref("dom.min_background_timeout_value", 10);
   user_pref("dom.timeout.enable_budget_timer_throttling", false);
   user_pref("dom.timeout.throttling_delay", 0);
   user_pref("browser.tabs.unloadOnLowMemory", false);
   // 若运行在 Linux 虚拟机或无 GPU 环境，关闭 WebGL/WebGPU 避免渲染进程卡死
   user_pref("webgl.disabled", true);
   user_pref("dom.webgpu.enabled", false);
   ```
4. **首次登录与过 Cloudflare**：先不带 `--remote-debugging-port` 普通启动一次该 profile，登录 ChatGPT 并打开你的 Dot 页面；完成后关闭窗口，再用 `dotctl launch` 启动并 `dotctl status` 验证 `composer_ready: true`。

---

## 2. Chrome / Edge（CDP 移植方案）

如果用户选择了 **Chrome** 或 **Edge**，本地 Agent 只需替换 `dotctl.py` 中的 `Bidi` 传输类与 `cmd_launch` / `cmd_restart`，**完整保留任务书、核对码、sentinel、自动陪同与并发调度逻辑**：

1. **独立用户数据目录与调试端口**：
   - 默认调试端口 `9222`（通过 `--port 9222` 或 `DOTBOT_PORT=9222` 配置）。
   - 启动参数：
     ```bash
     <chrome-or-edge-bin> \
       --user-data-dir="<PROFILE_DIR>" \
       --remote-debugging-port=9222 \
       --no-first-run --no-default-browser-check \
       --disable-background-timer-throttling \
       --disable-backgrounding-occluded-windows \
       --disable-renderer-backgrounding \
       https://chatgpt.com/
     ```
   - 常见可执行路径探测：
     - **macOS**：`/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`、`/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge`
     - **Linux**：`google-chrome` / `chromium` / `microsoft-edge`
     - **Windows**：`chrome.exe` / `msedge.exe`（`Program Files` 或 `LOCALAPPDATA`）
2. **CDP 方法映射（替换 `Bidi` 类）**：
   - **定位 Dot 标签页**：HTTP GET `http://127.0.0.1:<PORT>/json/list`，查找 `type == "page"` 且 `url` 包含 `/dots/` 的条目，取其 `webSocketDebuggerUrl` 建立 WebSocket 连接。
   - **执行页面脚本（替代 `Bidi.fn`）**：调用 `Runtime.evaluate`，传 `expression`（把原有 `JS_STATE` / `JS_READ_ROW` / `JS_INSERT` 等包装为 IIFE 并 `JSON.stringify`）、`awaitPromise: true`、`returnByValue: true`。
   - **键盘操作（替代 `Bidi.enter` / `Bidi.shift_enter`）**：调用 `Input.dispatchKeyEvent`（`keyDown` + `keyUp`，`key: "Enter"`, `code: "Enter"`, `windowsVirtualKeyCode: 13`，换行时附带 `modifiers: 8` 表示 Shift）。
   - **导航（替代 `browsingContext.navigate`）**：调用 `Page.navigate` 并等待 `composer` 出现。
3. **验证**：执行 `dotctl status` 确认 `logged_in: true`、`composer_ready: true`，再用 `dotctl run --dry-run` 与短自检任务验收。

---

## 3. Safari（macOS 14+ 描述文件隔离 + AppleScript 驱动与备选）

### 为什么不直接用原生 `safaridriver`

macOS 原生 `safaridriver` 存在以下硬性限制：
- 每次启动隔离的临时会话，**无法复用持久化 ChatGPT 登录态**（每次都要重新登录与过 Cloudflare）；
- **不支持多并发会话**，且后台窗口/非焦点标签页受限严重。

### 方案 A（随附，推荐）：Safari 描述文件 + AppleScript 驱动

从 **macOS 14 Sonoma / Safari 17** 起，Safari 原生提供「描述文件（Profiles）」，每个描述文件拥有独立的 Cookie、本地存储与登录态，正好对应一个 ChatGPT 账号。打包的 `dotctl.py` 已内置 `SafariAppleScript` 驱动，通过 `tell application "Safari" to do JavaScript ... in <tab>` 直接在用户已登录的标签页执行页面脚本，无需 `safaridriver`、无需 `websockets`、也不占用调试端口。

1. **前提开关（首次配置）**：
   - 打开 Safari「设置 → 高级」，勾选 **显示网页开发者功能**；
   - 在顶部菜单栏打开「开发」，勾选 **允许来自 Apple 事件的 JavaScript**；
   - 首次运行 `dotctl.py` 时，macOS 会弹出「自动化」授权提示，点击 **允许**（若误点拒绝，可在「系统设置 → 隐私与安全性 → 自动化」重新开启终端/Python 对 Safari 的控制权限）。
2. **单号用法**：
   - 在 Safari 中登录 ChatGPT 并打开你的 Dot 页面（`https://chatgpt.com/dots/...`），保持该标签页开启；
   - 运行 `dotctl.py --browser safari status`（或设置环境变量 `DOTBOT_BROWSER=safari`），只有一个 Dot 标签页时会自动记住该地址并校验 `composer_ready: true`。
3. **多号用法（多号池）**：
   - 在 Safari「设置 → 描述文件」为每个 ChatGPT 账号新建一个独立描述文件；
   - 通过菜单「文件 → 新建窗口」分别打开对应描述文件窗口、登录各自账号并打开各自的 Dot 页面；
   - 在 DotWeb2PC Studio「多号池」中新建 Safari 槽位，填写 **Safari 描述文件名称** 和该账号的 **Dot 页面地址**（`https://chatgpt.com/dots/...`）。由于所有描述文件的窗口都在同一个 Safari 进程内，`dotctl.py` 通过「Dot 页面地址」匹配对应标签页来区分账号（若打开多个 Dot 标签页且未填地址，将返回退出码 `5` 提示补充）；
   - 通过 `dotctl.py --account <ID> status` 进行自检与调用。
4. **Linux 虚拟机用法（`DOTBOT_SAFARI_SSH`）**：
   - 若 DotWeb2PC 运行在 Linux 虚拟机中、Safari 运行在宿主 Mac 上，配置免密 SSH 后设置环境变量 `DOTBOT_SAFARI_SSH=<mac主机>`，`dotctl.py` 会通过 `ssh -o BatchMode=yes -o ConnectTimeout=10 <mac主机> osascript - ...` 调用宿主 Mac 上的 Safari。
5. **自检命令**：
   ```bash
   dotctl.py --account <ID> status
   ```
   确认返回 `logged_in: true`、`composer_ready: true`。
6. **安全取舍（请如实评估）**：
   - 开启「允许来自 Apple 事件的 JavaScript」后，**任何获得 macOS「自动化」授权控制 Safari 的本机程序**都可以在 Safari 页面里执行脚本；
   - 仅建议在完全由本人掌控的电脑上开启，不需要自动化时可随时在 Safari「开发」菜单取消勾选关闭。
7. **已知限制**：
   - 要求 **macOS 14+（Safari 17+）** 才支持多描述文件隔离；
   - 目标账号的 Dot 标签页必须保持打开（`dotctl launch` / `restart` 在 Safari 模式下不会拉起或关闭 Safari 进程，只会打印手动操作步骤）；
   - 尚未在所有 macOS / Safari 小版本上逐一验证，首次使用请先运行 `dotctl.py --account <ID> status` 自检。

### 方案 B：轻量级 Safari Web Extension + 本地回环 Bridge（备选）

如果不希望开启 Apple 事件 JavaScript，也可以由本地 Agent 生成最小 Safari Web Extension 与本地回环桥接服务（放在 `~/.local/share/dotbot/safari-ext/`）：
- `manifest.json`（Manifest V3，仅授权 `https://chatgpt.com/dots/*`）与 `content.js`（注入 Dot 页面，携带随机 `X-Dot-Bridge-Token` 连接本地 `127.0.0.1:9334` 桥接，复用上表相同的 DOM 选择器）；
- 最小 JSON 桥接协议包含 `ping`（心跳）、`read_state`（读取页面状态与滚动补读虚拟行）和 `send_message`（写入 `.ProseMirror` 并发送）；
- 通过 `xcrun safari-web-extension-converter` 构建或开启「开发 → 允许未签名扩展」启用后，将 `dotctl.py` 传输层指向本地桥接即可复用任务书与并发状态机。

### 方案 C：不想开 Apple 事件 JavaScript 时的省心替代（独立 Firefox / Chrome）

如果不希望开启 Safari 的 Apple 事件 JavaScript，也不想折腾扩展签名，可以直接安装并启用一个**仅跑 Dot 后台窗口的独立 Firefox 或 Chrome profile**（参考第 1 节或第 2 节）：
- 后台浏览器与日常浏览器完全隔离，**不影响日常继续使用 Safari**；
- 开箱支持多号池独立目录隔离、后台防休眠与多并发。
