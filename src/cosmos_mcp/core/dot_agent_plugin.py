"""Local Dot Agent preferences, instruction projection and opt-in kit sync.

The switches select guidance and integration hints. They never grant permissions,
change service security policy, disable tunnel isolation, or execute the bridge.
"""
from __future__ import annotations

from datetime import datetime, timezone
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import time
from typing import Any

from cosmos_mcp.core.config import (
    DEFAULT_ENABLED_PACKS,
    load_config,
    parse_bool_flag,
    parse_pack_spec,
    resolve_state_root,
)
from cosmos_mcp.core.fs_tx import MultiFileLock, atomic_write_json, atomic_write_text, get_file_lock

_LOGGER = logging.getLogger(__name__)


class DotPluginConsistencyError(OSError):
    """Raised when kit sync succeeded but persisting plugin config failed."""


class DotKitChangedError(RuntimeError):
    """Raised when a kit target is modified externally during manual sync."""


class DotKitBlockedError(ValueError):
    """Raised when one or more kit targets are occupied by non-regular files."""

    def __init__(self, blocked_files: list[str]) -> None:
        self.blocked_files = list(blocked_files)
        names = "、".join(self.blocked_files)
        super().__init__(f"守则文件位置被目录或符号链接占用（{names}），请先手动处理后再同步。")


class DotKitRecoveryError(OSError):
    """Raised when sync aborts and one or more files need attention."""

    def __init__(
        self,
        recovery_dir: str | Path,
        files: list[str],
        *,
        saved_files: list[str] | None = None,
        check_in_place: list[str] | None = None,
        unrestored_targets: list[str] | None = None,
        reason: str = "changed",
    ) -> None:
        self.recovery_dir = str(recovery_dir)
        self.reason = reason
        actual_files = list(dict.fromkeys(saved_files if saved_files is not None else files))
        self.files = actual_files
        self.saved_files = list(actual_files)
        self.check_in_place = list(dict.fromkeys(check_in_place or ()))
        self.unrestored = list(
            dict.fromkeys(
                unrestored_targets
                if unrestored_targets is not None
                else [*actual_files, *self.check_in_place]
            )
        )
        lead = (
            "同步时磁盘读写或权限出错，部分内容未能放回原位"
            if reason == "io_error"
            else "同步时守则文件被同时修改，部分内容未能放回原位"
        )
        details: list[str] = []
        if self.saved_files:
            saved_names = "、".join(self.saved_files)
            details.append(f"已保存在：{self.recovery_dir}（文件：{saved_names}）")
        if self.check_in_place:
            in_place_names = "、".join(self.check_in_place)
            details.append(f"需检查原位置：{in_place_names}")
        if details:
            body = "；".join(details)
            message = f"{lead}，{body}。请检查后手动放回。"
        else:
            message = f"{lead}，请检查工作目录：{self.recovery_dir}。"
        super().__init__(message)

_VERSION = "1.0.0"
_HARNESSES = ("claude_code", "codex")
_DEFAULT_HARNESS = "claude_code"
_BROWSERS = ("api", "builtin", "firefox", "chrome", "edge", "safari")
_DEFAULT_BROWSER = "api"
_GUIDE_VARIANTS = {
    "claude_code": "ASTRA-GUIDE-CLAUDE.md",
    "codex": "ASTRA-GUIDE-CODEX.md",
}
ASTRA_GUIDE_LOCAL_FILENAME = "ASTRA-GUIDE.local.md"
RELAY_LOCAL_FILENAME = "RELAY-LOCAL.md"
LOCAL_OVERLAY_START = "<!-- LOCAL-OVERLAY-START -->"
LOCAL_OVERLAY_END = "<!-- LOCAL-OVERLAY-END -->"
_PROTECTED_LOCAL_FILES = frozenset({
    ASTRA_GUIDE_LOCAL_FILENAME,
    RELAY_LOCAL_FILENAME,
})
_LOCAL_OVERLAY_BLOCK_RE = re.compile(
    r"(?:\r?\n)*^[ \t]*" + re.escape(LOCAL_OVERLAY_START) + r"[ \t]*$.*?^[ \t]*" + re.escape(LOCAL_OVERLAY_END) + r"[ \t]*$(?:\r?\n)*",
    re.DOTALL | re.MULTILINE,
)
_MARKDOWN_HEADING_RE = re.compile(r"^#{1,6}(?:\s+|$)")
_FRONTMATTER_KEY_RE = re.compile(r"^(model|effort)([ \t]*:.*)$")

_BUNDLE = Path(__file__).resolve().parents[1] / "bundled" / "dot_agent"
_FILES = {
    "ASTRA-GUIDE.md": 0o644,
    "ASTRA-GUIDE-CLAUDE.md": 0o644,
    "ASTRA-GUIDE-CODEX.md": 0o644,
    "onmac": 0o755,
    "onwin": 0o755,
    "dotctl.py": 0o755,
    "RELAY-CLAUDE.md": 0o644,
    "RELAY-CODEX.md": 0o644,
    "SKILL-CLAUDE.md": 0o644,
    "SKILL-CODEX.md": 0o644,
    "BROWSER-ADAPTERS.md": 0o644,
}
_OPTIONAL_MINIMAL_FILES = frozenset({
    "dotctl.py",
    "RELAY-CLAUDE.md",
    "RELAY-CODEX.md",
    "SKILL-CLAUDE.md",
    "SKILL-CODEX.md",
    "BROWSER-ADAPTERS.md",
})
_NEW_UPGRADE_FILES = frozenset({"onwin", "SKILL-CLAUDE.md", "SKILL-CODEX.md"})
_LEGACY_GUIDE_SHA256: dict[str, frozenset[str]] = {
    "claude_code": frozenset({
        "7d65b32da5659b8edf21b74f3b818f001acfe3f61657dac457d5381d9e00782c",
        "7aff05be3cef7e244e6cab45416d00db46e93efa0c30d7c085bc61900c401727",
        "4d54a66ac30f2bfe5e9bfc34301e768a49b1e9748a88e8318a8f8d3b065cb80b",
        "d4f1e2e0df3ddd2272f33e22737dcb59189c87f69cd827e9a2faa077b6bda18c",
        "6af81053448239dcc02fcdbe3067e2dbff9e775426835c2cd9bfcba86a44d2f6",
        "2c2f4a01ede5243428ed230e76022cb658200129c6fc8d1b0598d92c6c90626c",
    }),
    "codex": frozenset({
        "6a35334022917949b6d15d7f8e838900a5e0465d570fd95c67ccbb138a9fb6f6",
        "556cd95cf9d1417abd951fbc45297c8618ca508707df51fda2ba0fca8120902f",
        "aae13dab0a2372d7287c84a6ba481da61bf71663403348895ca78718aaa6a4d4",
        "3f18dc2659fd6a6ab3d9212c7042c052dba787ac9a82c98dcd499132dd13790a",
        "19ae2ee99e026f088ef6b847858656aab205a8b4e8ade4e9490394468aeaeb31",
        "b1a5779d759ab49fa759fa4343f725997056b5ae712cdbc2257224508abdd3d7",
    }),
}
_ALL_LEGACY_GUIDE_SHA256 = frozenset().union(*_LEGACY_GUIDE_SHA256.values())
_LEGACY_BUNDLED_SHA256: dict[str, frozenset[str]] = {
    "ASTRA-GUIDE-CLAUDE.md": _LEGACY_GUIDE_SHA256["claude_code"],
    "ASTRA-GUIDE-CODEX.md": _LEGACY_GUIDE_SHA256["codex"],
    "onmac": frozenset({
        "85abcffe327d3fb44d55b1a6171c975bc597ac6b77fa0c33b8ac5ea3503eb423",
    }),
    "dotctl.py": frozenset({
        "1e3c577f8ac333d82e1147713f9f53f41af13794b27da5bebf9f011b45067e18",
        "67f0d03bce147195a0c53b87e6388ac44224e13c3f92a82d47593ff59e95e527",
        "68f954e749a7045d00c369314b5a2febfd049c71130604fff121d82ebd7746c7",
        "b16132bfc56198ec7a0ce21e822615c814f846c5997e75a4eb9a1993b02fe539",
        "ef009870abf497c30be3f78fb686b09d641dbb6d9dca3651686d4bf6efe0306d",
        "cd204963f0c950a3d4cbf0b287d4c784a54d8e87dce32c36980b28c8e4687771",
        "83ba6e1ea33d8ac8c1b932d04a2e7b901aff7cf30414e3a7ddc1f980d670a578",
        "c0a003886c89611f59c24032ef6c6608669be9291dadfbb6fba5f85612e407d6",
        "647a229bb53b772c3365806d24680a354f5bcc3669e7273943709792ea143e46",
        "9b44b76238bb8df2a95e72b0a9591fe1804cd4b3f45fe62aa9823f4ff2e83707",
        "6ff3a7200fe9d8ce16bca2db5b12df971676272dc6daad814b2b461409d38043",
        "6de6bc87705e4b62f07f028c181e9b25016b88f4b3053aa5d4464cb88d44569d",
        "aad9ffbe621b82d5c572c7597ef3e42d398a867b16d931c73f6989a8621a36c3",
        "611529b91209e87f8c35692edf147b8b0b738a917ca2b19ef6704250f4ebd8c6",
        "f9d767c72813b376afc670bb304af3a4836780b7ac8c2c178fb22134f8aa69ee",
        "6ca55434be5739904d7bc638215d2ac859cea059e33a294feb8af92de2ab7ed9",
        "54bce4cd3e0dc83c462ca78fc7ea543fe7ed34549ebe5ae584cdb691563446bd",
        "c7862222935564d64626228c036e4bdb26e24e927ced2fc539da9cb6feb38395",
        "3e3105b16fef4a5080dd34fcbed2c1f8dbf6b9bc754fc7382e6c43967c17e713",
        "8b88161a1b47d02146238b0ad67ca3238f9dff730e9c7449150cb4bedc5523ae",
        "d8f69a25bf7f3d57f86836e237c6bcc82eac4c499766012cb9356feb28a2bcb1",
        "7039d06d7d97047bca9a81672e52c90ce06acf98a463b71bbfd793a897357fa1",
        "d279468610ffc91828c712a0a328bb7e4bc96469a15f9486afebde5d68094843",
        "4a89bd4d7b31ca8f1650733034b01951b7088734ad768bf17923b1ad4bef0fcb",
        "cabb887cc1d8c4ce40d0fe0a6f270a2172d0a3ea20b56538a91a706626c04748",
        "480002f3ec583f16649806cc31125edfd8972e6408766a33e9776b81b02f82e3",
        "11d52a1a376e3c29a735f9621c177dc4d56b8cd841b554b0ab82bb10d476913a",
        "00f4acbd88f598a0639ab507a3a390ad2acf05213356e14fd66c3fac2f984c4f",
        "e31cc04ad1857914fc089533e4f6a169ffadfea71aaee2d151ed99976f340372",
        "9e206caa10373afea1e83f833254aaa05332fe928c1256a8fbc01ce3e2465430",
        "c98403335ffb9332b04e34c1ea381fde0b7c57f8084d6a4e0377399297396dd1",
        "c5fd7b63b469b6871231bcf4db9ded9ecabc87730e5d5ceeb437bb474c1cb1de",
        "b9a8717d8e8d47951924ae197190770c252947d879e53699034ac0bea97b361f",
        "f41d2efab51cbf08d19e169ffa6d8e2aaafccc9974c011d2dbc932f48402002b",
    }),
    "RELAY-CLAUDE.md": frozenset({
        "e982570899b001410c52355b795af1664fff505945c31514b752f39f1a0ea5f9",
        "39998249f78a8f33efe294d578598feb6419c6fd5f0811c866b353b02dbaadb2",
        "ef1ba248ae49c55a2745a1c0c02dc081ae7aa533d4433690d5fb887279221199",
        "7446b272d67956099509ef84727cc567afa0bb7bf5445965f3296373ca3fe05d",
        "043e0a60623f2969932b922ae1fce528ebcfca664f566be94f5b791e2af6f10d",
        "260223bb54d44760a74386b9460b90ef005b149bf5ae8dc3f0a5b6ef72edb51f",
        "451211ab37dada6d6e45132d695bb44444d1824aa4386937b615fdf2330b5bf8",
    }),
    "RELAY-CODEX.md": frozenset({
        "64d1f4ccc17be3a58dca9392e74b616b28fd774a2638cbd44039ef7c2a222c57",
        "5f411f88270c5f7ea30f9368f9b05b8b78fab4a38798ecb3b9e34cecbcf56a52",
        "8e3f4e3db8626231a2ed698c696405ae244dfe889d24837c070593a404a10c78",
        "2b5735fa8bad928df1986f3ce84dcc31f2e1b16307ac24563145d05352f5c4ad",
        "cf451084fb74e534d8f524285f757f4b2c61b7948ca01095f471866618c8b8f1",
        "79fc2b015f360e521f986441bc08a572947be3969ea355696f62f154f1502c99",
    }),
    "SKILL-CLAUDE.md": frozenset({
        "7bdae52ad89ce72de2a9b7d892df5de7cc744f0db4ffc5a3090199fe97bd2313",
        "2efea4dedfbe8e8b778a828a12a11294bb2560725e39da35a9b5433ce18123d3",
    }),
    "SKILL-CODEX.md": frozenset({
        "b77ce00412e37027f284494d52c38a5bd6c1a7c617a7d98cf90487d5d3f36831",
        "f81fac4e732fcb09c5f5dc0ad7d3539950c79f12a4e4320567718b168f8b2e2a",
    }),
    "BROWSER-ADAPTERS.md": frozenset({
        "11097852693d02584d1d27ce92e9fb575b616a5c222c5e3228fc9c4f3970509d",
        "ffbaed3d74a5d44303cfe866a500207dc9226e1bc601bbdf39f0c1178d2c7dc3",
        "986b95ca3341a540c0216520ae548347965b09817951dc627c715548dff37006",
    }),
}
_RELAY_TEMPLATES = ("RELAY-CLAUDE.md", "RELAY-CODEX.md")
_INSTALL_NAME = "dot-astra"
_MAX_INSTALLED_COPY_BYTES = 2 * 1024 * 1024
_INSTALL_BACKUP_DIRNAME = "dot-install-backups"
_INSTALL_BACKUP_KEEP = 10
# SHA-256 of _installed_body() for every earlier released template that the
# Agent deploy prompt copies into Claude Code / Codex. Whenever one of these
# templates changes, add the digest of the old body here; otherwise installed
# copies of that release are treated as hand-edited and left alone on sync.
_LEGACY_INSTALLED_BODY_SHA256: dict[str, frozenset[str]] = {
    "RELAY-CLAUDE.md": frozenset({
        "15ba4ce5c06086c75699c42cd128a1503e3fa0807ca0ed80255deaec31c1bddd",
        "1ea7f7be7dc49e5efad352551a32086ec441d6bf9fd8f4f66951f2c5d67c2b9f",
        "ec6ec42024c65e7d6a26b5a40829675c20843332a58dfad987f844f465b7087d",
    }),
    "SKILL-CLAUDE.md": frozenset({
        "cee2e0ba20f085eeae273d986ecab819f73eb068b15c31cfb468d1449be7bb70",
        "852a4e3bc252d8dc5c8925fe0679420d4817db09ac53e73208a0aba80b75c5de",
    }),
    "SKILL-CODEX.md": frozenset({
        "745365b750ff70b236587d32763fe75d9b9382654f9077ffb59d54630ddde0c7",
        "3f527603848caad11d6530d7fdf80e48a720b7d2a8d05c19b9c7cacd498505c8",
    }),
}
_FRONTMATTER_NAME_RE = re.compile(r"""^name[ \t]*:[ \t]*(["']?)([^"'#\r\n]*?)\1[ \t]*(?:#.*)?$""")
_FEATURES = {
    "agent_instructions": ("Astra 工作守则", "在 MCP 初始化和工具提示中提供精简工作守则。"),
    "vps_tunnel_shim": ("VPS 隧道隔离", "内置 /studio 隔离补丁；关闭提示不影响安全隔离。"),
    "dot_usage_labeling": ("Dot 用量归因", "内置 ChatGPT Dot / GPT-6.3 Astra 客户端用量识别。"),
    "l4_persist": ("开发权限保持", "遵循本机 reset_l4_on_reboot 设置，不自动提升权限。"),
    "browser_pack": ("浏览器自检", "按本机浏览器扩展包配置提示使用 pc_browser_use。"),
    "onmac_bridge": ("Mac 工具链桥接", "随附 onmac。在 Linux 虚拟机里使用时，可通过 SSH 调用宿主 Mac 的 Xcode、Flutter、Rust 等工具链；在真机上使用保持开启也不影响。"),
    "onwin_bridge": ("Windows 工具链桥接", "随附 onwin。在 Linux 虚拟机里使用时，可通过 SSH 调用宿主 Windows 的 MSVC、.NET、PowerShell 等工具链；在真机上使用保持开启也不影响。"),
}
_GUIDES = {
    "claude_code": (
        "Astra 工作守则（Claude Code）：作为 Claude Code 子代理，在用户明确授权的范围内直接动手完成任务，"
        "不自行缩减范围，也不扩大授权。先读项目 CLAUDE.md、相关原文与 ~/.claude/skills 技能再改，只动分配的文件。"
        "改完必须运行对应的验证命令，汇报完整路径、实际命令和关键输出；"
        "未能验证的部分写明原因。保护凭据，不擅改 ~/.claude 设置，部署、对外操作或删除须有明确授权。"
    ),
    "codex": (
        "Astra 工作守则（Codex）：作为 Codex 子代理，在用户明确授权的范围内直接动手完成任务，"
        "不自行缩减范围，也不扩大授权。先读项目 AGENTS.md（兼顾 CLAUDE.md）、相关原文与 ~/.codex/skills（及 .agents/skills）技能再改，只动分配的文件。"
        "改完必须运行对应的验证命令，汇报完整路径、实际命令和关键输出；"
        "未能验证的部分写明原因。保护凭据，不擅改 ~/.codex 配置与记忆，部署、对外操作或删除须有明确授权。"
    ),
}
_GUIDE = _GUIDES[_DEFAULT_HARNESS]


def _root(state_dir: str | Path | None) -> Path:
    return resolve_state_root() if state_dir is None else Path(state_dir).expanduser()


def _config_path(root: Path) -> Path:
    return root / "config" / "dot_agent_plugin.json"


def _check_harness(harness: Any) -> str:
    if not isinstance(harness, str) or harness not in _HARNESSES:
        raise ValueError("harness 仅支持 claude_code 或 codex。")
    return harness


def _check_switches(data: Any) -> None:
    if not isinstance(data, dict) or type(data.get("enabled", True)) is not bool:
        raise ValueError("enabled 必须是布尔值。")
    if "harness" in data:
        _check_harness(data["harness"])
    flags = data.get("features", {})
    if not isinstance(flags, dict) or any(k not in _FEATURES or type(v) is not bool for k, v in flags.items()):
        raise ValueError("features 只能包含已知功能及其布尔开关。")


def _load(root: Path) -> dict:
    try:
        data = json.loads(_config_path(root).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        data = {}
    except ValueError:
        raise ValueError("Dot Agent 插件配置不是有效的 JSON。") from None
    _check_switches(data)
    return {
        "enabled": data.get("enabled", True),
        "harness": data.get("harness", _DEFAULT_HARNESS),
        "features": {key: data.get("features", {}).get(key, True) for key in _FEATURES},
    }


def _guide(flags: dict, harness: str = _DEFAULT_HARNESS) -> str:
    parts = [_GUIDES[_check_harness(harness)]]
    if flags["onmac_bridge"]:
        parts.append("本机缺少 Flutter、Dart、Rust 或 Xcode 时，在已配置的共享项目中用 onmac <项目目录> <命令及参数> 验证。")
    if flags["onwin_bridge"]:
        parts.append("本机缺少 MSVC、.NET SDK、PowerShell 或 Windows SDK 时，在已配置的共享项目中用 onwin <项目目录> <命令及参数> 验证。")
    if flags["browser_pack"]:
        parts.append("如已启用 pc_browser_use，网页改动要实际操作、检查截图并关闭本次页面。")
    return "\n".join(parts)


def get_effective_agent_instructions(state_dir: str | Path | None) -> str:
    """No service configuration access or writes on the protocol hot path."""
    try:
        config = _load(_root(state_dir))
    except (ValueError, OSError):
        # Bad or unreadable preferences must not turn instructions on or break MCP.
        return ""
    flags = config["features"]
    return _guide(flags, config["harness"]) if config["enabled"] and flags["agent_instructions"] else ""


def _detect_kit_harness(root: Path) -> str | None:
    guide_path = root / "ASTRA-GUIDE.md"
    if not guide_path.exists() and not guide_path.is_symlink():
        return None
    if guide_path.is_symlink() or not guide_path.is_file():
        return "custom"
    try:
        current = guide_path.read_bytes()
    except OSError:
        return "custom"
    digest = hashlib.sha256(current).hexdigest()
    for harness_key in _HARNESSES:
        variant_path = _BUNDLE / _GUIDE_VARIANTS[harness_key]
        if not variant_path.is_file() and harness_key == _DEFAULT_HARNESS:
            variant_path = _BUNDLE / "ASTRA-GUIDE.md"
        if variant_path.is_file() and not variant_path.is_symlink():
            try:
                if current == variant_path.read_bytes():
                    return harness_key
            except OSError:
                pass
        if digest in _LEGACY_GUIDE_SHA256.get(harness_key, ()):
            return harness_key
    return "custom"


def _active_kit_names() -> list[str]:
    names: list[str] = []
    for name in _FILES:
        if name in _PROTECTED_LOCAL_FILES:
            continue
        if name in _OPTIONAL_MINIMAL_FILES:
            p = _BUNDLE / name
            if not p.exists() and not p.is_symlink():
                continue
        names.append(name)
    return names


def _matches_bundled_or_legacy(
    name: str,
    data: bytes,
    guide_variants_bytes: list[bytes],
) -> tuple[bool, bool]:
    """Return (is_managed, is_current) for a single kit file's bytes."""
    if name in _RELAY_TEMPLATES:
        stripped = _strip_overlay_bytes(data)
        if stripped != data:
            # A merged RELAY-LOCAL block is the user's, not an edit of the
            # template; _preserve_kit_relay_blocks keeps it before a sync.
            return _matches_bundled_or_legacy(name, stripped, guide_variants_bytes)[0], False
    if name == "ASTRA-GUIDE.md":
        if data in guide_variants_bytes:
            return True, True
        if hashlib.sha256(data).hexdigest() in _ALL_LEGACY_GUIDE_SHA256:
            return True, False
        return False, False
    bundled = _BUNDLE / name
    if bundled.is_symlink() or not bundled.is_file():
        return False, False
    try:
        if data == bundled.read_bytes():
            return True, True
    except OSError:
        return False, False
    if hashlib.sha256(data).hexdigest() in _LEGACY_BUNDLED_SHA256.get(name, ()):
        return True, False
    return False, False


def _strip_overlay_bytes(data: bytes) -> bytes:
    if LOCAL_OVERLAY_START.encode("utf-8") not in data:
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    return compose_with_local_overlay(_lf(text), "").encode("utf-8")


def _kit_managed_state(root: Path) -> tuple[bool, bool]:
    """Return (is_managed, needs_update) for the synced kit in root.

    An older synced kit whose files match known legacy bundled hashes and/or is
    missing newly added files (such as onwin) is treated as managed + needs_update
    rather than user-customized.
    """
    guide_variants_bytes: list[bytes] = []
    for harness_key in _HARNESSES:
        variant_path = _BUNDLE / _GUIDE_VARIANTS[harness_key]
        if variant_path.is_file() and not variant_path.is_symlink():
            try:
                guide_variants_bytes.append(variant_path.read_bytes())
            except OSError:
                return False, False
    if not guide_variants_bytes:
        return False, False

    needs_update = False
    for name in _active_kit_names():
        target = root / name
        if target.is_symlink():
            return False, False
        if not target.exists():
            if name in _NEW_UPGRADE_FILES:
                needs_update = True
                continue
            return False, False
        if not target.is_file():
            return False, False
        try:
            current = target.read_bytes()
        except OSError:
            return False, False
        managed, is_current = _matches_bundled_or_legacy(name, current, guide_variants_bytes)
        if not managed:
            return False, False
        if not is_current:
            needs_update = True
    return True, needs_update


def _is_kit_managed(root: Path) -> bool:
    """Return True iff all active kit files are managed (current or known legacy)."""
    return _kit_managed_state(root)[0]


def _is_kit_needs_update(root: Path) -> bool:
    """Return True iff the kit is managed and has legacy files or missing upgrade files."""
    return _kit_managed_state(root)[1]


def _is_kit_present(root: Path) -> bool:
    return any((root / name).exists() or (root / name).is_symlink() for name in _active_kit_names())


def _blocked_kit_files(root: Path) -> list[str]:
    blocked: list[str] = []
    for name in _active_kit_names():
        target = root / name
        try:
            st = os.lstat(target)
        except FileNotFoundError:
            continue
        except OSError:
            blocked.append(name)
            continue
        if not stat.S_ISREG(st.st_mode):
            blocked.append(name)
    return blocked


def _snapshot_target(target: Path) -> dict[str, Any] | None:
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode):
        raise DotKitBlockedError([target.name])
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise DotKitBlockedError([target.name]) from None
        raise
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode):
            raise DotKitBlockedError([target.name])
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
    finally:
        os.close(fd)
    return {
        "ino": fst.st_ino,
        "size": fst.st_size,
        "mtime_ns": fst.st_mtime_ns,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": data,
    }


def _are_snapshots_managed(snapshots: dict[Path, dict[str, Any] | None]) -> bool:
    if set(target.name for target in snapshots) != set(_active_kit_names()):
        return False
    guide_variants_bytes: list[bytes] = []
    for harness_key in _HARNESSES:
        variant_path = _BUNDLE / _GUIDE_VARIANTS[harness_key]
        if variant_path.is_file() and not variant_path.is_symlink():
            try:
                guide_variants_bytes.append(variant_path.read_bytes())
            except OSError:
                return False
    if not guide_variants_bytes:
        return False
    for target, snap in snapshots.items():
        name = target.name
        if snap is None:
            if name in _NEW_UPGRADE_FILES:
                continue
            return False
        managed, _ = _matches_bundled_or_legacy(name, snap["bytes"], guide_variants_bytes)
        if not managed:
            return False
    return True


def _lstat_state(path: Path) -> str:
    """Return 'absent' only for ENOENT/ENOTDIR, 'present' on lstat success, else 'unknown'."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return "absent"
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR):
            return "absent"
        return "unknown"
    return "present"


def _recovery_pending_path(root: Path) -> Path:
    return root / "dot-kit-recovery-pending.json"


def _write_recovery_pending(root: Path, error: DotKitRecoveryError) -> None:
    payload = {
        "dir": error.recovery_dir,
        "saved_files": list(error.saved_files),
        "check_in_place": list(error.check_in_place),
        "message": str(error),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        atomic_write_json(_recovery_pending_path(root), payload, mode_override=0o600)
    except OSError as exc:
        _LOGGER.warning("failed to persist dot kit recovery state: %s", exc)


def _clear_recovery_pending(root: Path) -> None:
    try:
        _recovery_pending_path(root).unlink(missing_ok=True)
    except OSError as exc:
        _LOGGER.warning("failed to clear dot kit recovery state: %s", exc)


def _load_recovery_pending(root: Path) -> dict[str, Any] | None:
    path = _recovery_pending_path(root)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    rec_dir = data.get("dir")
    saved_files = data.get("saved_files")
    check_in_place = data.get("check_in_place")
    message = data.get("message")
    if (
        not isinstance(rec_dir, str)
        or not rec_dir
        or not isinstance(saved_files, list)
        or not all(isinstance(item, str) for item in saved_files)
        or not isinstance(check_in_place, list)
        or not all(isinstance(item, str) for item in check_in_place)
        or not isinstance(message, str)
        or not message
    ):
        return None
    return {
        "dir": rec_dir,
        "saved_files": list(saved_files),
        "check_in_place": list(check_in_place),
        "message": message,
    }


def get_dot_agent_plugin_status(state_dir: str | Path | None) -> dict:
    root = _root(state_dir)
    config = _load(root)
    flags = config["features"]
    harness = config["harness"]
    service = load_config(root)
    raw_packs = (
        service.get("enabled_packs")
        if ("enabled_packs" in service and service.get("enabled_packs") is not None)
        else DEFAULT_ENABLED_PACKS
    )
    browser = "browser" in parse_pack_spec(raw_packs)
    resets = parse_bool_flag(service.get("reset_l4_on_reboot"), default=False)
    features = []
    for key, (name, description) in _FEATURES.items():
        if key == "browser_pack":
            description += " 本机已配置浏览器扩展包。" if browser else " 本机尚未配置浏览器扩展包。"
        elif key == "l4_persist":
            description += " 当前重启后重置 L4。" if resets else " 当前 reset_l4_on_reboot=false。"
        features.append({
            "id": key, "name": name, "description": description,
            "enabled": flags[key], "default": True,
        })
    blocked_files = _blocked_kit_files(root)
    kit_managed = _is_kit_managed(root)
    return {
        "ok": True, "enabled": config["enabled"], "harness": harness,
        "kit_harness": _detect_kit_harness(root),
        "kit_managed": kit_managed,
        "kit_needs_update": _is_kit_needs_update(root) if kit_managed else False,
        "kit_present": _is_kit_present(root),
        "kit_blocked": bool(blocked_files),
        "kit_blocked_files": blocked_files,
        "kit_recovery": _load_recovery_pending(root),
        "installed_copies": get_installed_copies_status(root),
        "available_harnesses": list(_HARNESSES), "version": _VERSION,
        "features": features, "guide_preview": _guide(flags, harness),
        "bundled_files": [name for name in _FILES if (_BUNDLE / name).is_file()],
    }


_LINK_FALLBACK_ERRNOS = frozenset(
    code
    for code in (
        getattr(errno, "EPERM", None),
        getattr(errno, "EOPNOTSUPP", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "ENOSYS", None),
        getattr(errno, "EXDEV", None),
    )
    if code is not None
)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


def _matches_meta(path: Path, expected: dict[str, Any]) -> bool:
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode):
        return False
    if (
        st.st_ino != expected["ino"]
        or st.st_size != expected["size"]
        or st.st_mtime_ns != expected["mtime_ns"]
    ):
        return False
    return hashlib.sha256(path.read_bytes()).hexdigest() == expected["sha256"]


class _ExclPlaceError(OSError):
    """Internal error from O_EXCL placement carrying creation state for caller cleanup."""

    def __init__(
        self,
        cause: OSError,
        created_ino: int | None,
        *,
        created: bool = True,
        fchmod_done: bool = False,
        expected_sha256: str | None = None,
    ) -> None:
        self.cause = cause
        self.created_ino = created_ino
        self.created = created
        self.fchmod_done = fchmod_done
        self.expected_sha256 = expected_sha256
        super().__init__(cause.errno, cause.strerror)


def _place_no_overwrite(
    src: Path,
    dst: Path,
    *,
    data: bytes | None = None,
    mode: int | None = None,
    sha256: str | None = None,
    need_meta: bool = False,
) -> dict[str, Any]:
    """Place src at dst without ever overwriting an existing target.

    Uses os.link(src, dst) first and falls back to O_WRONLY|O_CREAT|O_EXCL|O_NOFOLLOW
    with initial mode 0o000 when hard links are unsupported on the underlying filesystem.
    Never unlinks dst on failure; callers handle any partial inode in the sync workdir.
    """
    st = os.lstat(src)
    if stat.S_ISLNK(st.st_mode):
        os.symlink(os.readlink(src), dst)
        return {"kind": "symlink", "method": "symlink"}
    if not stat.S_ISREG(st.st_mode):
        err = errno.EISDIR if stat.S_ISDIR(st.st_mode) else errno.EINVAL
        raise OSError(err, "cannot atomically place non-regular file")
    pre_link_meta: dict[str, Any] | None = None
    if need_meta:
        pre_digest = (
            sha256
            if sha256 is not None
            else hashlib.sha256(data if data is not None else src.read_bytes()).hexdigest()
        )
        pre_link_meta = {
            "kind": "reg",
            "method": "link",
            "ino": st.st_ino,
            "size": st.st_size,
            "mtime_ns": st.st_mtime_ns,
            "sha256": pre_digest,
        }
    try:
        os.link(src, dst)
    except FileExistsError:
        raise
    except OSError as link_err:
        if link_err.errno not in _LINK_FALLBACK_ERRNOS:
            raise
        payload = data if data is not None else src.read_bytes()
        digest = sha256 if sha256 is not None else hashlib.sha256(payload).hexdigest()
        file_mode = mode if mode is not None else stat.S_IMODE(st.st_mode)
        open_flags = (
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_BINARY", 0)
        )
        initial_mode = 0o000 if os.name != "nt" else file_mode
        fd = os.open(dst, open_flags, initial_mode)
        created_ino: int | None = None
        fchmod_done = False
        fst: os.stat_result | None = None
        first_err: OSError | None = None
        replaced_err: FileExistsError | None = None
        try:
            created_ino = os.fstat(fd).st_ino
            _write_all(fd, payload)
            os.fsync(fd)
            if os.name != "nt" and hasattr(os, "fchmod"):
                os.fchmod(fd, file_mode)
                fchmod_done = True
            fst = os.fstat(fd)
            try:
                cur = os.lstat(dst)
            except FileNotFoundError:
                replaced_err = FileExistsError(
                    errno.EEXIST, "target replaced during exclusive write", str(dst)
                )
            else:
                if not stat.S_ISREG(cur.st_mode) or cur.st_ino != fst.st_ino:
                    replaced_err = FileExistsError(
                        errno.EEXIST, "target replaced during exclusive write", str(dst)
                    )
        except OSError as err:
            first_err = err
        finally:
            try:
                os.close(fd)
            except OSError as close_err:
                if first_err is None and replaced_err is None:
                    first_err = close_err
        if replaced_err is not None:
            raise replaced_err
        if first_err is not None:
            raise _ExclPlaceError(
                first_err,
                created_ino,
                created=True,
                fchmod_done=fchmod_done,
                expected_sha256=digest,
            ) from first_err
        if os.name != "nt" and not hasattr(os, "fchmod"):
            try:
                dst.chmod(file_mode)
                fchmod_done = True
            except OSError as err:
                raise _ExclPlaceError(
                    err,
                    created_ino,
                    created=True,
                    fchmod_done=fchmod_done,
                    expected_sha256=digest,
                ) from err
        if not need_meta:
            return {"kind": "reg", "method": "excl"}
        assert fst is not None
        return {
            "kind": "reg",
            "method": "excl",
            "ino": fst.st_ino,
            "size": fst.st_size,
            "mtime_ns": fst.st_mtime_ns,
            "sha256": digest,
        }

    if not need_meta:
        return {"kind": "reg", "method": "link"}
    assert pre_link_meta is not None
    return pre_link_meta


_BACKUP_RETENTION_KEEP_RECENT = 10
_BACKUP_RETENTION_MAX_AGE_SECONDS = 30 * 86400
_WORKDIR_NAME_RE = re.compile(r"^\d{8}T\d{6}_\d{6}Z(?:-[1-9]\d*)?$")


def _allocate_workdir(root: Path) -> Path:
    """Create a unique 0700 working directory under <root>/dot-kit-backups/<UTC>[-n]/."""
    backups_root = root / "dot-kit-backups"
    backups_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name != "nt":
        try:
            backups_root.chmod(0o700)
        except OSError:
            pass
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    for suffix in range(1000):
        cand = backups_root / (ts if suffix == 0 else f"{ts}-{suffix}")
        try:
            cand.mkdir(mode=0o700, exist_ok=False)
        except FileExistsError:
            continue
        if os.name != "nt":
            try:
                cand.chmod(0o700)
            except OSError:
                pass
        return cand
    raise OSError("unable to allocate unique sync working directory")


def _write_manifest(
    workdir: Path,
    *,
    outcome: str,
    files: list[dict[str, Any]],
    target_states: dict[str, str],
    needs_attention: list[str],
) -> None:
    """Best-effort write of manifest.json into workdir with 0600 permissions."""
    try:
        manifest_path = workdir / "manifest.json"
        payload = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "outcome": outcome,
            "needs_attention": list(dict.fromkeys(needs_attention)),
            "target_states": dict(target_states),
            "files": files,
        }
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        mfd = os.open(
            manifest_path,
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
            0o600,
        )
        try:
            _write_all(mfd, raw)
            if os.name != "nt" and hasattr(os, "fchmod"):
                try:
                    os.fchmod(mfd, 0o600)
                except OSError:
                    pass
            os.fsync(mfd)
        finally:
            os.close(mfd)
    except OSError:
        pass


def _cleanup_old_backups(
    backups_root: Path,
    *,
    keep_current: Path,
    keep_recent: int = _BACKUP_RETENTION_KEEP_RECENT,
    max_age_seconds: int = _BACKUP_RETENTION_MAX_AGE_SECONDS,
) -> None:
    """After a successful sync, prune old backup dirs beyond the newest keep_recent.

    Only removes timestamp-named directories whose mtime and manifest created_at are both
    older than max_age_seconds, whose manifest.json is a valid 'synced' dict with a list
    of files, and which contain no needs_attention entries anywhere.
    """
    try:
        entries = list(backups_root.iterdir())
    except OSError:
        return
    candidates: list[tuple[int, str, float, Path]] = []
    for entry in entries:
        if entry == keep_current:
            continue
        if not _WORKDIR_NAME_RE.match(entry.name):
            continue
        try:
            st = os.lstat(entry)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        candidates.append((st.st_mtime_ns, entry.name, st.st_mtime, entry))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    now = time.time()
    for _, _, mtime, directory in candidates[keep_recent:]:
        if (now - mtime) <= max_age_seconds:
            continue
        manifest_path = directory / "manifest.json"
        try:
            mst = os.lstat(manifest_path)
            if not stat.S_ISREG(mst.st_mode):
                continue
            meta = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(meta, dict):
            continue
        if meta.get("outcome") != "synced":
            continue
        if meta.get("needs_attention"):
            continue
        file_entries = meta.get("files")
        if not isinstance(file_entries, list):
            continue
        if any(not isinstance(item, dict) or item.get("needs_attention") for item in file_entries):
            continue
        created_at_raw = meta.get("created_at")
        if not isinstance(created_at_raw, str) or not created_at_raw.strip():
            continue
        try:
            created_dt = datetime.fromisoformat(created_at_raw.replace("Z", "+00:00"))
        except ValueError:
            continue
        if created_dt.tzinfo is None:
            continue
        if (now - created_dt.timestamp()) <= max_age_seconds:
            continue
        try:
            shutil.rmtree(directory, ignore_errors=True)
        except OSError:
            pass


def sync_bundled_kit(
    target_dir: str | Path | None = None,
    harness: str = _DEFAULT_HARNESS,
    *,
    backup_unmanaged: bool = False,
    require_managed: bool = False,
) -> dict:
    """Copy packaged resources into the target without running any code."""
    selected = _check_harness(harness)
    root = _root(target_dir)
    variant_names = set(_GUIDE_VARIANTS.values())
    active_variant = _GUIDE_VARIANTS[selected]
    sources: dict[str, Path] = {}
    for name in _FILES:
        if name in _PROTECTED_LOCAL_FILES:
            continue
        path = _BUNDLE / name
        if path.is_symlink():
            raise FileNotFoundError("Dot Agent 工具包资源不完整。")
        if not path.is_file():
            # Allow minimal isolated builds that only package core guide + onmac.
            if (name in _OPTIONAL_MINIMAL_FILES and (_BUNDLE / "ASTRA-GUIDE.md").is_file()):
                continue
            if (name in variant_names and selected == _DEFAULT_HARNESS
                    and (_BUNDLE / "ASTRA-GUIDE.md").is_file()):
                continue
            raise FileNotFoundError("Dot Agent 工具包资源不完整。")
        sources[name] = path
    files = {name: path.read_bytes().decode("utf-8") for name, path in sources.items()}
    # Standalone dotctl identifies the active host by this exact mirror, not
    # by the presence of a variant (both are installed). Keep the CLI itself
    # byte-identical across hosts so managed upgrades still recognize it.
    if selected == "codex" and (not files.get(active_variant)
                                or files[active_variant] == files.get(_GUIDE_VARIANTS[_DEFAULT_HARNESS])):
        raise ValueError("Codex 套件缺少可区分的工作守则。")
    if "ASTRA-GUIDE.md" in files and active_variant in files:
        files["ASTRA-GUIDE.md"] = files[active_variant]
    targets = [root / name for name in files]
    backup_dir_str: str | None = None
    with MultiFileLock(targets):
        blocked_files = _blocked_kit_files(root)
        if blocked_files:
            if require_managed:
                return {
                    "ok": True,
                    "harness": selected,
                    "skipped": "blocked",
                    "files": [],
                    "synced": [],
                }
            raise DotKitBlockedError(blocked_files)
        try:
            snapshots = {target: _snapshot_target(target) for target in targets}
        except DotKitBlockedError:
            if require_managed:
                return {
                    "ok": True,
                    "harness": selected,
                    "skipped": "blocked",
                    "files": [],
                    "synced": [],
                }
            raise
        managed_at_snapshot = _are_snapshots_managed(snapshots)
        if require_managed and not managed_at_snapshot:
            return {
                "ok": True,
                "harness": selected,
                "skipped": "unmanaged",
                "files": [],
                "synced": [],
            }
        root.mkdir(parents=True, exist_ok=True)
        should_backup = (
            backup_unmanaged
            and any(snap is not None for snap in snapshots.values())
            and not managed_at_snapshot
        )
        # Unified per-sync working directory on the same filesystem as targets.
        # Anything moved out of a target path stays here permanently (never unlinked),
        # so open file descriptors writing to moved-out inodes never lose data.
        workdir = _allocate_workdir(root)
        staged_dir = workdir / ".staged"
        staged_dir.mkdir(mode=0o700, exist_ok=False)

        records: dict[Path, dict[str, Any]] = {
            target: {
                "target": target,
                "snap": snapshots[target],
                "old_moved": None,
                "old_entry": None,
                "placed": None,
                "final_state": None,
            }
            for target in targets
        }
        moved_files: list[dict[str, Any]] = []
        changed = False
        rolled_back = False
        keep_for_recovery = False
        sync_succeeded = False
        seq = 0

        def _next_workdir_path(name: str, role: str) -> Path:
            nonlocal seq
            seq += 1
            return workdir / f"{name}.{role}.{seq}"

        def _record_moved(
            path: Path,
            target: Path,
            role: str,
            *,
            reason: str,
            needs_attention: bool = False,
        ) -> dict[str, Any]:
            entry: dict[str, Any] = {
                "path": path,
                "saved_name": path.name,
                "target": target.name,
                "target_path": str(target),
                "role": role,
                "reason": reason,
                "needs_attention": needs_attention,
            }
            moved_files.append(entry)
            return entry

        def _handle_excl_partial(
            target: Path,
            place_err: _ExclPlaceError,
            *,
            allow_restore: bool = True,
        ) -> str | None:
            """Move a failed O_EXCL target into workdir without deleting it.

            Returns:
              None: our 0o000 partial inode was moved into workdir (or target absent); target is vacant.
              "external": an external file had replaced target and was restored cleanly.
              "ours": target could not be moved out and may still hold partial content.
              "missing": external file remains in workdir needing attention.
              "unknown": ownership or contents could not be verified; needs attention.
            """
            if not place_err.created:
                return None
            partial = _next_workdir_path(target.name, "partial")
            try:
                os.replace(target, partial)
            except FileNotFoundError:
                if place_err.created_ino is None or place_err.fchmod_done:
                    return "unknown"
                return None
            except OSError:
                return "ours"
            entry = _record_moved(partial, target, "partial", reason="excl_write_failed")
            if place_err.created_ino is None:
                entry["needs_attention"] = True
                entry["reason"] = "excl_fstat_failed"
                return "unknown"
            try:
                pst = os.lstat(partial)
            except OSError:
                entry["needs_attention"] = True
                entry["reason"] = "partial_stat_failed"
                return "unknown"
            if stat.S_ISREG(pst.st_mode) and pst.st_ino == place_err.created_ino:
                if place_err.fchmod_done:
                    entry["needs_attention"] = True
                    entry["reason"] = "excl_verify_failed"
                    return "unknown"
                return None
            if not allow_restore:
                entry["needs_attention"] = True
                entry["reason"] = "external_edit_during_restore_failed"
                return "missing"
            restore_res = _try_restore_file(
                partial,
                target,
                moved_entry=entry,
                reason_exists="target_recreated_while_restoring_external_edit",
                reason_io="restore_external_edit_failed",
                attention_on_exists=True,
            )
            if restore_res == "restored":
                return "external"
            if restore_res == "exists":
                return "external"
            return "missing"

        def _try_restore_file(
            src: Path,
            target: Path,
            *,
            moved_entry: dict[str, Any],
            reason_exists: str,
            reason_io: str,
            attention_on_exists: bool = True,
        ) -> str:
            """Restore src to target without overwriting.

            Returns "restored", "exists", or "failed".
            """
            try:
                placed_info = _place_no_overwrite(src, target)
            except FileExistsError:
                moved_entry["reason"] = reason_exists
                if attention_on_exists:
                    moved_entry["needs_attention"] = True
                return "exists"
            except _ExclPlaceError as place_err:
                _handle_excl_partial(target, place_err, allow_restore=False)
                moved_entry["reason"] = reason_io
                moved_entry["needs_attention"] = True
                return "failed"
            except OSError:
                moved_entry["reason"] = reason_io
                moved_entry["needs_attention"] = True
                return "failed"
            if placed_info.get("method") == "link":
                # Target now holds the exact same inode; drop the duplicate workdir link
                # so cleanup chmod(0o600) cannot strip target permissions (e.g. onmac 0o755).
                try:
                    src.unlink(missing_ok=True)
                except OSError:
                    pass
            else:
                moved_entry["reason"] = "restored_via_copy_preserved_old_inode"
                moved_entry["needs_attention"] = False
            return "restored"

        def _restore_old(rec: dict[str, Any]) -> None:
            target: Path = rec["target"]
            old_moved: Path | None = rec["old_moved"]
            old_entry: dict[str, Any] | None = rec["old_entry"]
            if old_moved is None or old_entry is None:
                rec["final_state"] = "restored"
                return
            old_state = _lstat_state(old_moved)
            if old_state == "absent":
                rec["final_state"] = "restored"
                return
            if old_state == "unknown":
                old_entry["needs_attention"] = True
                old_entry["reason"] = "old_stat_failed"
                rec["final_state"] = "unknown"
                return
            res = _try_restore_file(
                old_moved,
                target,
                moved_entry=old_entry,
                reason_exists="superseded_by_external_edit",
                reason_io="restore_failed",
                attention_on_exists=False,
            )
            if res == "restored":
                rec["final_state"] = "restored"
            elif res == "exists":
                rec["final_state"] = "external"
            else:
                rec["final_state"] = "missing"

        def _rollback() -> None:
            nonlocal rolled_back
            if rolled_back:
                return
            rolled_back = True
            for target in reversed(targets):
                rec = records[target]
                if rec["final_state"] is not None:
                    continue
                placed: dict[str, Any] | None = rec["placed"]
                old_moved: Path | None = rec["old_moved"]
                old_entry: dict[str, Any] | None = rec["old_entry"]

                if placed is None:
                    if old_moved is not None:
                        _restore_old(rec)
                    else:
                        rec["final_state"] = "restored"
                    continue

                probe = _next_workdir_path(target.name, "rollback")
                try:
                    os.replace(target, probe)
                except FileNotFoundError:
                    if old_moved is not None:
                        _restore_old(rec)
                    else:
                        rec["final_state"] = "restored"
                    continue
                except OSError:
                    rec["final_state"] = "ours"
                    if old_entry is not None:
                        old_entry["needs_attention"] = True
                        old_entry["reason"] = "rollback_move_out_failed"
                    continue

                probe_entry = _record_moved(probe, target, "rollback", reason="rollback_probe")
                try:
                    is_ours = _matches_meta(probe, placed)
                except OSError:
                    # Cannot verify whether probe is ours or an external edit: keep probe
                    # in workdir flagged for attention, and restore old_moved if possible.
                    probe_entry["needs_attention"] = True
                    probe_entry["reason"] = "rollback_verify_failed"
                    if old_moved is not None:
                        _restore_old(rec)
                    else:
                        rec["final_state"] = "restored"
                    continue

                if is_ours:
                    probe_entry["reason"] = "rolled_back_staged"
                    if old_moved is not None:
                        _restore_old(rec)
                    else:
                        rec["final_state"] = "restored"
                else:
                    # Target was modified externally after we published it:
                    # put the user's newer version back without overwriting and
                    # leave any pre-sync snapshot preserved in workdir.
                    res = _try_restore_file(
                        probe,
                        target,
                        moved_entry=probe_entry,
                        reason_exists="target_recreated_while_restoring_external_edit",
                        reason_io="restore_external_edit_failed",
                        attention_on_exists=True,
                    )
                    if res == "restored":
                        rec["final_state"] = "external"
                    elif res == "exists":
                        rec["final_state"] = "external"
                    else:
                        rec["final_state"] = "missing"
                    if old_entry is not None:
                        old_entry["reason"] = "superseded_by_external_edit"

        def _manifest_file_records() -> list[dict[str, Any]]:
            result_files: list[dict[str, Any]] = []
            for entry in moved_files:
                path: Path = entry["path"]
                state = _lstat_state(path)
                if state == "absent":
                    continue
                needs_attn = bool(entry["needs_attention"])
                reason = entry["reason"]
                if state == "unknown":
                    needs_attn = True
                    if not entry["needs_attention"]:
                        reason = "stat_failed"
                result_files.append({
                    "saved_name": entry["saved_name"],
                    "target": entry["target"],
                    "target_path": entry["target_path"],
                    "role": entry["role"],
                    "reason": reason,
                    "needs_attention": needs_attn,
                })
            return result_files

        abort_error: OSError | None = None
        try:
            try:
                staged_info: dict[Path, tuple[bytes, str]] = {}
                for target in targets:
                    name = target.name
                    staged_path = staged_dir / name
                    atomic_write_text(staged_path, files[name], mode_override=_FILES[name])
                    if os.name != "nt":
                        # The general writer treats chmod as best-effort; here the
                        # executable bit is part of the kit's contract.
                        staged_path.chmod(_FILES[name])
                    raw_bytes = files[name].encode("utf-8")
                    staged_info[target] = (raw_bytes, hashlib.sha256(raw_bytes).hexdigest())

                for target in targets:
                    rec = records[target]
                    snap = rec["snap"]
                    staged_file = staged_dir / target.name
                    staged_bytes, staged_sha = staged_info[target]
                    if snap is not None:
                        try:
                            cur_st = os.lstat(target)
                        except FileNotFoundError:
                            rec["final_state"] = "external"
                            changed = True
                            break
                        if not stat.S_ISREG(cur_st.st_mode):
                            rec["final_state"] = "external"
                            changed = True
                            break
                        moved = _next_workdir_path(target.name, "old")
                        try:
                            os.replace(target, moved)
                        except FileNotFoundError:
                            rec["final_state"] = "external"
                            changed = True
                            break
                        moved_entry = _record_moved(moved, target, "old", reason="replaced_by_sync")
                        rec["old_moved"] = moved
                        rec["old_entry"] = moved_entry
                        try:
                            is_match = _matches_meta(moved, snap)
                        except OSError:
                            raise
                        if not is_match:
                            res = _try_restore_file(
                                moved,
                                target,
                                moved_entry=moved_entry,
                                reason_exists="target_recreated_while_restoring_external_edit",
                                reason_io="restore_external_edit_failed",
                                attention_on_exists=True,
                            )
                            rec["old_moved"] = None
                            rec["old_entry"] = None
                            if res == "restored" or res == "exists":
                                rec["final_state"] = "external"
                            else:
                                rec["final_state"] = "missing"
                            changed = True
                            break
                        try:
                            placed_meta = _place_no_overwrite(
                                staged_file,
                                target,
                                data=staged_bytes,
                                mode=_FILES[target.name],
                                sha256=staged_sha,
                                need_meta=True,
                            )
                        except FileExistsError:
                            moved_entry["reason"] = "superseded_by_external_edit"
                            rec["old_moved"] = None
                            rec["old_entry"] = None
                            rec["final_state"] = "external"
                            changed = True
                            break
                        except _ExclPlaceError as place_err:
                            partial_state = _handle_excl_partial(target, place_err)
                            if partial_state == "external":
                                moved_entry["reason"] = "superseded_by_external_edit"
                                rec["old_moved"] = None
                                rec["old_entry"] = None
                                rec["final_state"] = "external"
                            elif partial_state == "ours":
                                moved_entry["needs_attention"] = True
                                moved_entry["reason"] = "partial_move_out_failed"
                                rec["old_moved"] = None
                                rec["old_entry"] = None
                                rec["final_state"] = "ours"
                            elif partial_state == "missing":
                                moved_entry["needs_attention"] = True
                                moved_entry["reason"] = "partial_restore_failed"
                                rec["old_moved"] = None
                                rec["old_entry"] = None
                                rec["final_state"] = "missing"
                            elif partial_state == "unknown":
                                moved_entry["needs_attention"] = True
                                moved_entry["reason"] = "partial_verify_failed"
                                rec["old_moved"] = None
                                rec["old_entry"] = None
                                rec["final_state"] = "unknown"
                            raise place_err.cause from place_err
                        rec["placed"] = placed_meta
                        try:
                            staged_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                    else:
                        try:
                            placed_meta = _place_no_overwrite(
                                staged_file,
                                target,
                                data=staged_bytes,
                                mode=_FILES[target.name],
                                sha256=staged_sha,
                                need_meta=True,
                            )
                        except FileExistsError:
                            rec["final_state"] = "external"
                            changed = True
                            break
                        except _ExclPlaceError as place_err:
                            partial_state = _handle_excl_partial(target, place_err)
                            if partial_state is not None:
                                rec["final_state"] = partial_state
                            else:
                                rec["final_state"] = "restored"
                            raise place_err.cause from place_err
                        rec["placed"] = placed_meta
                        try:
                            staged_file.unlink(missing_ok=True)
                        except OSError:
                            pass
            except OSError as error:
                abort_error = error

            if changed or abort_error is not None:
                _rollback()
                target_states = {
                    target.name: records[target]["final_state"] or "restored"
                    for target in targets
                }
                file_records = _manifest_file_records()
                attention_files = [
                    item["saved_name"] for item in file_records if item["needs_attention"]
                ]
                check_in_place = [
                    name for name, state in target_states.items() if state in ("ours", "unknown")
                ]
                bad_state_targets = [
                    name
                    for name, state in target_states.items()
                    if state in ("ours", "missing", "unknown")
                ]
                all_clean = (
                    not attention_files
                    and not bad_state_targets
                    and all(state in ("restored", "external") for state in target_states.values())
                )
                if not all_clean:
                    keep_for_recovery = True
                    manifest_attention = list(dict.fromkeys([*attention_files, *bad_state_targets]))
                    _write_manifest(
                        workdir,
                        outcome="recovery_required",
                        files=file_records,
                        target_states=target_states,
                        needs_attention=manifest_attention,
                    )
                    unrestored_targets = list(
                        dict.fromkeys(
                            [
                                *(item["target"] for item in file_records if item["needs_attention"]),
                                *bad_state_targets,
                            ]
                        )
                    )
                    recovery_error = DotKitRecoveryError(
                        workdir,
                        attention_files,
                        saved_files=attention_files,
                        check_in_place=check_in_place,
                        unrestored_targets=unrestored_targets,
                        reason="io_error" if (abort_error is not None and not changed) else "changed",
                    )
                    _write_recovery_pending(root, recovery_error)
                    if abort_error is not None:
                        raise recovery_error from abort_error
                    raise recovery_error

                if file_records:
                    _write_manifest(
                        workdir,
                        outcome="error" if abort_error is not None else "changed",
                        files=file_records,
                        target_states=target_states,
                        needs_attention=[],
                    )
                if abort_error is not None:
                    raise abort_error
                if require_managed:
                    return {
                        "ok": True,
                        "harness": selected,
                        "skipped": "changed",
                        "files": [],
                        "synced": [],
                    }
                raise DotKitChangedError("同步期间守则文件被修改，已中止，未覆盖任何文件。请重试。")

            sync_succeeded = True
            _clear_recovery_pending(root)
            file_records = _manifest_file_records()
            if file_records:
                _write_manifest(
                    workdir,
                    outcome="synced",
                    files=file_records,
                    target_states={target.name: "synced" for target in targets},
                    needs_attention=[],
                )
        finally:
            try:
                shutil.rmtree(staged_dir, ignore_errors=True)
            except OSError:
                pass
            remaining: list[Path] | None = None
            try:
                remaining = [
                    p for p in workdir.iterdir()
                    if p.name not in (".staged", "manifest.json")
                ]
            except OSError:
                remaining = None
            if remaining is not None:
                if not remaining and not keep_for_recovery:
                    try:
                        shutil.rmtree(workdir, ignore_errors=True)
                    except OSError:
                        pass
                elif os.name != "nt":
                    target_inodes: set[tuple[int, int]] = set()
                    for t in targets:
                        try:
                            tst = os.lstat(t)
                            target_inodes.add((tst.st_dev, tst.st_ino))
                        except OSError:
                            pass
                    for item in remaining:
                        try:
                            ist = os.lstat(item)
                            if stat.S_ISREG(ist.st_mode):
                                if ist.st_nlink > 1 or (ist.st_dev, ist.st_ino) in target_inodes:
                                    continue
                                item.chmod(0o600)
                            elif stat.S_ISDIR(ist.st_mode):
                                item.chmod(0o700)
                        except OSError:
                            pass
        if sync_succeeded:
            if should_backup and any(entry["role"] == "old" for entry in moved_files):
                backup_dir_str = str(workdir)
            _cleanup_old_backups(root / "dot-kit-backups", keep_current=workdir)
    result: dict[str, Any] = {
        "ok": True, "harness": selected, "files": list(files), "synced": [str(p) for p in targets],
    }
    if backup_dir_str is not None:
        result["backup_dir"] = backup_dir_str
    return result


def _config_fingerprint(path: Path) -> tuple[int, int, int, bytes] | None:
    """Identity and bytes of the config file, or None when it does not exist."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return (st.st_ino, st.st_size, st.st_mtime_ns, b"".join(chunks))


def update_dot_agent_plugin_config(state_dir: str | Path | None, payload: dict) -> dict:
    """Persist a partial patch. Client data cannot select a destination directory."""
    _check_switches(payload)
    if (payload.get("action") not in (None, "sync_kit")
            or payload.keys() - {"enabled", "features", "action", "harness"}):
        raise ValueError("不支持的 Dot Agent 插件操作或参数。")
    root = _root(state_dir)
    path = _config_path(root)
    with get_file_lock(path):
        try:
            pst = os.lstat(path)
        except FileNotFoundError:
            pst = None
        if pst is not None and not stat.S_ISREG(pst.st_mode):
            raise ValueError("Dot Agent 插件配置目标不是普通文件。")
        config_before = _config_fingerprint(path)
        config = _load(root)
        old_harness = config["harness"]
        config["enabled"] = payload.get("enabled", config["enabled"])
        config["harness"] = payload.get("harness", config["harness"])
        config["features"].update(payload.get("features", {}))
        should_write_config = any(k in payload for k in ("enabled", "features", "harness"))
        kit_harness_before = _detect_kit_harness(root)
        kit_managed_before = _is_kit_managed(root)
        is_manual_sync = payload.get("action") == "sync_kit"
        need_sync = is_manual_sync or (
            "harness" in payload
            and kit_managed_before
            and (
                config["harness"] != old_harness
                or kit_harness_before != config["harness"]
                or _is_kit_needs_update(root)
            )
        )
        sync = None
        if need_sync:
            preserved = _preserve_kit_relay_blocks(root)
            sync = sync_bundled_kit(
                root,
                harness=config["harness"],
                backup_unmanaged=is_manual_sync,
                require_managed=not is_manual_sync,
            )
            sync.update({k: v for k, v in preserved.items() if v})
        did_sync = sync is not None and not sync.get("skipped")
        installed_sync = None
        if is_manual_sync:
            # The copies Claude Code / Codex actually load live outside the kit.
            try:
                installed_sync = sync_installed_copies(root)
            except (OSError, ValueError, UnicodeError, TimeoutError) as exc:
                _LOGGER.warning("Could not refresh installed Dot Agent copies: %s", exc)
                installed_sync = {"error": "已安装的传话/技能副本未能更新，请稍后再点「同步插件」。"}
        backup_suffix = (
            f"原守则已备份到：{sync['backup_dir']}。"
            if did_sync and sync.get("backup_dir")
            else ""
        )
        if should_write_config:
            # The file lock only serialises Studio requests; an outside editor
            # can still save the config while the kit syncs. Never write over
            # that save: stop and let the user retry from the fresh state.
            try:
                config_now = _config_fingerprint(path)
            except OSError as read_err:
                if did_sync:
                    raise DotPluginConsistencyError(
                        f"工具包已同步，但校验插件设置时读取失败，请重试。{backup_suffix}"
                    ) from read_err
                raise
            if config_now != config_before:
                if did_sync:
                    raise DotKitChangedError(
                        f"工具包已同步，但插件设置在保存期间被外部修改，未覆盖该修改。请刷新后重试。{backup_suffix}"
                    )
                raise DotKitChangedError("插件设置在保存期间被外部修改，未覆盖该修改。请刷新后重试。")
            try:
                atomic_write_json(path, config, mode_override=0o600)
            except OSError as write_err:
                if did_sync:
                    raise DotPluginConsistencyError(
                        f"工具包已同步，但保存插件设置失败，请重试。{backup_suffix}"
                    ) from write_err
                raise
        try:
            status = get_dot_agent_plugin_status(root)
        except (OSError, ValueError) as status_err:
            if did_sync:
                raise DotPluginConsistencyError(
                    f"工具包已同步，但读取插件状态失败，请刷新重试。{backup_suffix}"
                ) from status_err
            raise
        if sync is not None:
            status["sync"] = sync
        if installed_sync is not None:
            status["installed_sync"] = installed_sync
        return status


def compose_with_local_overlay(
    base_text: str,
    local_text: str,
    *,
    heading: str = "## 个人版工作守则（本机环境与个人配置）",
) -> str:
    """Merge base template text with an optional local overlay section idempotently.

    Any existing ``<!-- LOCAL-OVERLAY-START -->...<!-- LOCAL-OVERLAY-END -->`` block
    in ``base_text`` is stripped first. If ``local_text`` is empty or whitespace-only,
    only the stripped base text is returned (ending with a newline when non-empty).
    """
    stripped_base = _LOCAL_OVERLAY_BLOCK_RE.sub("\n\n", base_text or "").rstrip()
    cleaned_local = (local_text or "").strip()
    if cleaned_local.startswith(LOCAL_OVERLAY_START) and cleaned_local.endswith(LOCAL_OVERLAY_END):
        cleaned_local = cleaned_local[len(LOCAL_OVERLAY_START):-len(LOCAL_OVERLAY_END)].strip()
    if not cleaned_local:
        return (stripped_base + "\n") if stripped_base else ""

    heading_text = (heading or "").strip()
    first_line = cleaned_local.splitlines()[0].strip()
    if _MARKDOWN_HEADING_RE.match(first_line) or not heading_text:
        body = cleaned_local
    else:
        body = f"{heading_text}\n\n{cleaned_local}"

    overlay_block = f"{LOCAL_OVERLAY_START}\n{body}\n{LOCAL_OVERLAY_END}"
    if not stripped_base:
        return overlay_block + "\n"
    return f"{stripped_base}\n\n{overlay_block}\n"


def _split_yaml_frontmatter(text: str) -> tuple[str, list[str], str, str, str] | None:
    """Split optional leading YAML frontmatter from Markdown text."""
    bom = "﻿" if text.startswith("﻿") else ""
    content = text[len(bom):]
    if not (content.startswith("---\n") or content.startswith("---\r\n")):
        return None
    newline = "\r\n" if content.startswith("---\r\n") else "\n"
    pos = content.index("\n") + 1
    lines: list[str] = []
    while pos < len(content):
        next_break = content.find("\n", pos)
        if next_break == -1:
            line = content[pos:]
            pos = len(content)
        else:
            line = content[pos : next_break + 1]
            pos = next_break + 1
        stripped = line.rstrip("\r\n")
        if stripped in ("---", "..."):
            return bom, lines, line, content[pos:], newline
        lines.append(line)
    return None


def _extract_frontmatter_model_effort(text: str) -> dict[str, str]:
    """Extract top-level ``model`` and ``effort`` lines from YAML frontmatter."""
    parsed = _split_yaml_frontmatter(text)
    if parsed is None:
        return {}
    _, lines, _, _, _ = parsed
    found: dict[str, str] = {}
    for raw_line in lines:
        stripped = raw_line.rstrip("\r\n")
        match = _FRONTMATTER_KEY_RE.match(stripped)
        if match:
            found[match.group(1)] = stripped
    return found


def _apply_frontmatter_model_effort(template_text: str, preserved: dict[str, str]) -> str:
    """Replace or insert top-level ``model`` / ``effort`` in template YAML frontmatter."""
    if not preserved:
        return template_text
    parsed = _split_yaml_frontmatter(template_text)
    if parsed is None:
        return template_text
    bom, lines, closing_line, rest, newline = parsed
    seen: set[str] = set()
    updated_lines: list[str] = []
    for raw_line in lines:
        line_ending = (
            "\r\n"
            if raw_line.endswith("\r\n")
            else ("\n" if raw_line.endswith("\n") else newline)
        )
        stripped = raw_line.rstrip("\r\n")
        match = _FRONTMATTER_KEY_RE.match(stripped)
        if match and match.group(1) in preserved:
            key = match.group(1)
            seen.add(key)
            updated_lines.append(preserved[key] + line_ending)
        else:
            updated_lines.append(raw_line)
    for key in ("model", "effort"):
        if key in preserved and key not in seen:
            updated_lines.append(preserved[key] + newline)
    return f"{bom}---{newline}{''.join(updated_lines)}{closing_line}{rest}"


def sync_relay_with_local_overlay(
    template_path: Path | str,
    target_path: Path | str,
    local_overlay_path: Path | str | None = None,
    *,
    preserve_frontmatter_model: bool = True,
) -> dict[str, Any]:
    """Sync a relay template to target_path while preserving model/effort and merging local overlay."""
    tpl = Path(template_path).expanduser()
    tgt = Path(target_path).expanduser()
    overlay = Path(local_overlay_path).expanduser() if local_overlay_path is not None else None

    base_text = tpl.read_text(encoding="utf-8")
    preserved: dict[str, str] = {}
    if preserve_frontmatter_model and tgt.is_file() and not tgt.is_symlink():
        existing_text = tgt.read_text(encoding="utf-8")
        preserved = _extract_frontmatter_model_effort(existing_text)
        if preserved:
            base_text = _apply_frontmatter_model_effort(base_text, preserved)

    local_text = ""
    if overlay is not None and overlay.is_file() and not overlay.is_symlink():
        local_text = overlay.read_text(encoding="utf-8")

    composed = compose_with_local_overlay(base_text, local_text)
    tgt.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(tgt, composed, mode_override=0o644)
    return {
        "ok": True,
        "template": str(tpl),
        "target": str(tgt),
        "local_overlay": str(overlay) if overlay is not None else None,
        "overlay_applied": bool(local_text.strip()),
        "preserved_frontmatter": {
            key: line.split(":", 1)[1].strip()
            for key, line in preserved.items()
        },
    }


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _overlay_blocks(text: str) -> list[str]:
    return [m.group(0).strip() for m in _LOCAL_OVERLAY_BLOCK_RE.finditer(_lf(text or ""))]


def _block_inner(block: str) -> str:
    return block[len(LOCAL_OVERLAY_START):-len(LOCAL_OVERLAY_END)].strip()


def _normalized_overlay(text: str) -> str:
    composed = compose_with_local_overlay("", _lf(text or ""))
    return "\n".join(line.rstrip() for line in composed.split("\n")).strip()


def _preserve_kit_relay_blocks(root: Path) -> dict[str, Any]:
    """Keep personal blocks merged into the kit relay files before a sync rewrites them.

    The old Codex deploy prompt merged RELAY-LOCAL into ``RELAY-CODEX.md``; a
    sync puts the clean templates back (both relay files, whatever the
    harness). If RELAY-LOCAL.md is missing, the first block becomes
    RELAY-LOCAL.md (the Codex skill reads it on its own; an existing file is
    never touched). Any block that differs from RELAY-LOCAL.md is kept by
    backing up the whole old file to ``<state>/dot-install-backups/<UTC>/``.
    """
    local = root / RELAY_LOCAL_FILENAME
    local_present = local.exists() or local.is_symlink()
    local_norm = _normalized_overlay(_read_relay_local(root)) if local_present else None
    created: str | None = None
    at_risk: list[dict[str, Any]] = []
    for name in ("RELAY-CODEX.md", "RELAY-CLAUDE.md"):
        path = root / name
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_INSTALLED_COPY_BYTES:
                continue
            raw = path.read_bytes()
            blocks = [b for b in _overlay_blocks(raw.decode("utf-8")) if _block_inner(b)]
        except (OSError, UnicodeError):
            continue
        for block in blocks:
            if local_norm is None:
                flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL
                         | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
                try:
                    fd = os.open(local, flags, 0o600)
                except OSError:
                    at_risk.append({"path": path, "raw": raw})
                    break
                with os.fdopen(fd, "wb") as fh:
                    fh.write((_block_inner(block) + "\n").encode("utf-8"))
                created, local_norm = str(local), _normalized_overlay(block)
                continue
            if _normalized_overlay(block) != local_norm:
                at_risk.append({"path": path, "raw": raw})
                break
    backup = _write_install_backup(root, at_risk) if at_risk else None
    return {"relay_local_created": created, "relay_block_backup": str(backup) if backup else None}


def _installed_body(text: str) -> str:
    """Template body of an installed copy: no frontmatter, no personal block, normalized."""
    parsed = _split_yaml_frontmatter(text)
    body = parsed[3] if parsed is not None else text.lstrip("\ufeff")
    body = _LOCAL_OVERLAY_BLOCK_RE.sub("\n\n", _lf(body))
    return "\n".join(line.rstrip() for line in body.split("\n")).strip("\n")


def _installed_body_digest(text: str) -> str:
    return hashlib.sha256(_installed_body(text).encode("utf-8")).hexdigest()


def _frontmatter_name(text: str) -> str | None:
    parsed = _split_yaml_frontmatter(text)
    if parsed is None:
        return None
    for raw_line in parsed[1]:
        match = _FRONTMATTER_NAME_RE.match(raw_line.rstrip("\r\n"))
        if match:
            return match.group(2).strip()
    return None


def _display_path(path: Path) -> str:
    try:
        return "~/" + path.relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def _installed_copy_candidates() -> list[tuple[str, Path]]:
    """(template, path) of every Claude Code / Codex copy the deploy prompt may have installed."""
    from cosmos_mcp.core import claude_models

    found: list[tuple[str, Path]] = [
        ("RELAY-CLAUDE.md", path) for path in claude_models.installed_relay_agent_paths()
    ]
    roots = claude_models.known_project_roots()
    skill_bases = [("SKILL-CLAUDE.md", Path.home() / ".claude"), ("SKILL-CODEX.md", claude_models.codex_home())]
    skill_bases += [("SKILL-CLAUDE.md", root / ".claude") for root in roots]
    skill_bases += [("SKILL-CODEX.md", root / ".agents") for root in roots]
    for template, base in skill_bases:
        candidate = base / "skills" / _INSTALL_NAME / "SKILL.md"
        try:
            if stat.S_ISREG(candidate.lstat().st_mode):
                found.append((template, candidate))
        except OSError:
            continue
    unique: dict[str, tuple[str, Path]] = {}
    for template, path in found:
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        unique.setdefault(key, (template, path))
    return list(unique.values())


def _read_relay_local(root: Path) -> str:
    local = root / RELAY_LOCAL_FILENAME
    try:
        st = local.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_INSTALLED_COPY_BYTES:
            return ""
        return local.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return ""


def _render_installed_copy(template_text: str, current_text: str) -> str:
    """New template body under the copy's own frontmatter and personal block.

    The frontmatter (model, effort, description, tools, ...) is kept byte for
    byte and the copy's own LOCAL-OVERLAY block is carried over unchanged. A
    sync never pulls RELAY-LOCAL.md into a copy, so personal notes never land
    in a file that did not already hold them (e.g. a teammate's project file).
    """
    current = _split_yaml_frontmatter(current_text)
    template = _split_yaml_frontmatter(template_text)
    if current is None:
        raise ValueError("installed copy has no frontmatter")
    bom, lines, closing, _, newline = current
    head = f"{bom}---{newline}{''.join(lines)}{closing}"
    body = template[3] if template is not None else template_text
    blocks = _overlay_blocks(current_text)
    return head + compose_with_local_overlay(body, blocks[0] if blocks else "")


def _inspect_installed_copies() -> list[dict[str, Any]]:
    templates: dict[str, str] = {}
    items: list[dict[str, Any]] = []
    for template_name, path in _installed_copy_candidates():
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_size > _MAX_INSTALLED_COPY_BYTES:
                continue
            raw = path.read_bytes()
            text = raw.decode("utf-8")
        except (OSError, UnicodeError):
            items.append({"template": template_name, "path": path, "state": "unreadable"})
            continue
        if _frontmatter_name(text) != _INSTALL_NAME:
            continue
        if template_name not in templates:
            templates[template_name] = (_BUNDLE / template_name).read_bytes().decode("utf-8")
        template_text = templates[template_name]
        digest = _installed_body_digest(text)
        if ((digest != _installed_body_digest(template_text)
                and digest not in _LEGACY_INSTALLED_BODY_SHA256.get(template_name, ()))
                or len(_overlay_blocks(text)) > 1):
            items.append({"template": template_name, "path": path, "state": "customized"})
            continue
        rendered = _render_installed_copy(template_text, text)
        items.append({
            "template": template_name, "path": path, "raw": raw, "rendered": rendered,
            "state": "current" if rendered == text else "outdated",
        })
    return items


def _summarize_installed(items: list[dict[str, Any]]) -> dict[str, Any]:
    def paths(state: str) -> list[str]:
        return [_display_path(item["path"]) for item in items if item["state"] == state]

    return {
        "current": len(paths("current")),
        "outdated": paths("outdated"),
        "customized": paths("customized") + paths("unreadable"),
    }


def get_installed_copies_status(state_dir: str | Path | None) -> dict[str, Any]:
    """Which installed relay / skill copies are current, outdated or hand-edited."""
    del state_dir  # copies live in ~/.claude / ~/.codex / plugin dirs, not the state dir
    try:
        return _summarize_installed(_inspect_installed_copies())
    except Exception as exc:  # status must never fail because of a stray file
        _LOGGER.warning("Could not inspect installed Dot Agent copies: %s", exc)
        return {"current": 0, "outdated": [], "customized": [], "error": True}


def _write_install_backup(root: Path, items: list[dict[str, Any]]) -> Path:
    base = root / _INSTALL_BACKUP_DIRNAME
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    backup_dir = base / stamp
    backup_dir.mkdir(mode=0o700)
    manifest: dict[str, str] = {}
    for index, item in enumerate(items, start=1):
        path: Path = item["path"]
        name = f"{index:02d}-{path.parent.name}-{path.name}"
        fd = os.open(backup_dir / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(item["raw"])
        manifest[name] = str(path)
    fd = os.open(backup_dir / "manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    old = sorted(p for p in base.iterdir() if p.is_dir() and not p.is_symlink() and _WORKDIR_NAME_RE.match(p.name))
    for stale in old[:-_INSTALL_BACKUP_KEEP]:
        shutil.rmtree(stale, ignore_errors=True)
    return backup_dir


def sync_installed_copies(state_dir: str | Path | None) -> dict[str, Any]:
    """Refresh installed copies from the bundled templates, keeping personal settings.

    Only copies named ``dot-astra`` whose body is a known released template
    (with at most one personal block) are rewritten; hand-edited ones are
    reported and left alone. The previous bytes of every rewritten copy go to
    ``<state>/dot-install-backups/<UTC>/`` first.
    """
    root = _root(state_dir)
    candidates = [path for _, path in _installed_copy_candidates()]
    result: dict[str, Any] = {"updated": [], "current": 0, "customized": [], "failed": [], "backup_dir": None}
    if not candidates:
        return result
    with MultiFileLock(candidates):
        items = _inspect_installed_copies()
        summary = _summarize_installed(items)
        result["current"], result["customized"] = summary["current"], summary["customized"]
        updates = [item for item in items if item["state"] == "outdated"]
        if not updates:
            return result
        result["backup_dir"] = str(_write_install_backup(root, updates))
        for item in updates:
            path: Path = item["path"]
            try:
                if path.read_bytes() != item["raw"]:
                    result["failed"].append(_display_path(path))
                    continue
                atomic_write_text(path, item["rendered"])
            except OSError:
                result["failed"].append(_display_path(path))
                continue
            result["updated"].append(_display_path(path))
    return result


def flaresolverr_deploy_note(studio_url: str) -> str:
    """Deploy-prompt step: a local FlareSolverr for Cloudflare-blocked token renewal."""
    return (
        "安装本机 FlareSolverr（推荐；续期 Access Token 时 chatgpt.com 偶尔会弹 Cloudflare 验证，"
        "填了它的地址后 DotWeb2PC 会改由它代为通过，不用再手动登录）："
        "只监听 `127.0.0.1:8191`（它没有鉴权，绝不能对外暴露），日志级别设为 `LOG_LEVEL=warning`"
        "（默认 info 会把请求里的 ChatGPT Cookie 写进日志），并设为开机自启。"
        "有 Docker / Podman 时用官方镜像（支持 x86-64 与 ARM64）："
        "`docker run -d --name flaresolverr --restart unless-stopped -p 127.0.0.1:8191:8191 -e LOG_LEVEL=warning ghcr.io/flaresolverr/flaresolverr:latest`；"
        "没有容器时，Windows x64 / Linux x64 用官方发布页 https://github.com/FlareSolverr/FlareSolverr/releases 的可执行包（自带浏览器）；"
        "其余情况（macOS、ARM Linux）从源码运行：Python 3.11+ 虚拟环境里 `pip install -r requirements.txt`，"
        "需要已装 Chrome（Linux 也可用 Chromium），Linux 另需 Xvfb，macOS 另需 XQuartz；"
        "若自动下载的 chromedriver 与本机架构或浏览器主版本不符（ARM 上常见），自备同版本的 chromedriver，"
        "在启动前把上游 `utils.PATCHED_DRIVER_PATH` 指向它。"
        "非容器方式都要设环境变量 `HOST=127.0.0.1`（默认会监听 0.0.0.0）和 `LOG_LEVEL=warning`，"
        "再用计划任务（Windows，登录时启动）、launchd（macOS）或 systemd 用户服务（Linux）自启。"
        "装好后 `curl -s http://127.0.0.1:8191/` 应返回含 `FlareSolverr is ready!` 的 JSON，"
        "再在 Studio「多号池」卡片的 FlareSolverr 一栏填 `http://127.0.0.1:8191` 并保存"
        f"（或带鉴权调用 `POST {studio_url}/api/studio/dot-pool/settings`，请求体 `{{\"flaresolverr_url\": \"http://127.0.0.1:8191\"}}`，令牌从 `<state>/secrets/auth.json` 读取，绝不打印）。"
        "装不上不影响其余部署：说明原因后跳过，地址留空即保持原来的续期方式。"
    )


SUPPORTED_BROWSERS = _BROWSERS
DEFAULT_BROWSER = _DEFAULT_BROWSER

_BROWSER_LABELS = {
    "api": "直连 API（免浏览器，推荐）",
    "builtin": "内置浏览器（Firefox ESR）",
    "firefox": "Firefox",
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "safari": "Safari",
}

_HARNESS_LABELS = {
    "claude_code": "Claude Code",
    "codex": "Codex",
}

_DEFAULT_RELAY_MODELS = {
    "claude_code": "claude-opus-5-5",
    "codex": "gpt-6.2-sol",
}


def _validate_harness(harness: Any) -> str:
    if isinstance(harness, str) and harness in _HARNESSES:
        return harness
    raise ValueError("不支持的编程环境选项，仅支持 claude_code 或 codex。")


def _validate_browser(browser: Any) -> str:
    if isinstance(browser, str):
        norm = browser.strip().lower()
        if norm in SUPPORTED_BROWSERS:
            return norm
    raise ValueError("不支持的浏览器选项，仅支持 api、builtin、firefox、chrome、edge 或 safari。")


def build_agent_deploy_prompt(
    *,
    harness: str = _DEFAULT_HARNESS,
    browser: str = _DEFAULT_BROWSER,
    has_vps: bool = False,
    vps_host: str = "",
    has_domain: bool = False,
    domain: str = "",
    mcp_url: str = "",
    private_entry: bool = False,
    readonly: bool = False,
    use_pat: bool = False,
    workspace_dir: str = "",
    tool_prefix: str = "pc",
    local_cli: str = "",
    kit_dir: str = "~/.cosmos-mcp",
    relay_model: str = "",
    relay_effort: str = "medium",
    pool_accounts: int = 0,
    studio_port: int = 8096,
) -> dict[str, Any]:
    """Build the upgraded end-to-end local Agent one-click deployment prompt."""
    selected_harness = _validate_harness(harness)
    selected_browser = _validate_browser(browser)
    if type(pool_accounts) is not int or not (0 <= pool_accounts <= 10):
        raise ValueError("多号池账号数量必须是 0 到 10 之间的整数。")
    eff_studio_port = (
        studio_port
        if (type(studio_port) is int and 1 <= studio_port <= 65535)
        else 8096
    )
    use_pool = pool_accounts >= 2
    eff_prefix = (tool_prefix or "pc").strip() or "pc"
    eff_kit_dir = (kit_dir or "~/.cosmos-mcp").strip() or "~/.cosmos-mcp"
    eff_relay_model = (relay_model or "").strip() or _DEFAULT_RELAY_MODELS[selected_harness]
    eff_relay_effort = (relay_effort or "medium").strip() or "medium"
    harness_label = _HARNESS_LABELS[selected_harness]
    browser_label = _BROWSER_LABELS[selected_browser]
    agent_label = (local_cli or "").strip() or harness_label
    relay_template = "RELAY-CLAUDE.md" if selected_harness == "claude_code" else "RELAY-CODEX.md"
    skill_template = "SKILL-CLAUDE.md" if selected_harness == "claude_code" else "SKILL-CODEX.md"
    guide_file = _GUIDE_VARIANTS[selected_harness]
    relay_target = (
        ".claude/agents/dot-astra.md（或 ~/.claude/agents/dot-astra.md）"
        if selected_harness == "claude_code"
        else "~/.cosmos-mcp/RELAY-CODEX.md（由 ~/.codex/skills/dot-astra/SKILL.md 按需加载）"
    )
    skill_target = (
        "~/.claude/skills/dot-astra/SKILL.md（或项目内 .claude/skills/dot-astra/SKILL.md）"
        if selected_harness == "claude_code"
        else "~/.codex/skills/dot-astra/SKILL.md（或项目内 .agents/skills/dot-astra/SKILL.md）"
    )

    net_parts = [
        f"已有 VPS（{vps_host.strip()}）" if has_vps and vps_host.strip() else ("已有 VPS" if has_vps else "无 VPS"),
        f"已有自有域名（{domain.strip()}）" if has_domain and domain.strip() else ("已有自有域名" if has_domain else "无自有域名"),
    ]
    if private_entry:
        net_parts.append("启用私密路径入口（私密路径段仅由用户在安全配置页亲自填写，禁止写入日志或对话）")
    elif mcp_url.strip():
        net_parts.append(f"已提供 MCP 地址：{mcp_url.strip()}")
    else:
        net_parts.append("使用一键上手自动通道或待验证的 HTTPS 网关")
    if readonly:
        net_parts.append("仅连接只读端点，不申请写入或执行权限")
    if use_pat:
        net_parts.append("使用 PAT 令牌鉴权（切勿在对话或日志中回显明文令牌）")
    if workspace_dir.strip():
        net_parts.append(f"默认工作目录：{workspace_dir.strip()}")
    if use_pool:
        net_parts.append(f"启用多号池（{pool_accounts} 个 ChatGPT 账号轮换）")
    network_summary = "；".join(net_parts)

    if selected_browser == "api":
        studio_url = f"http://127.0.0.1:{eff_studio_port}"
        browser_steps = (
            "用户已选直连 API（免浏览器，推荐）：无需常驻浏览器。"
            f"推荐流程：在 DotWeb2PC Studio（{studio_url}）安装内置浏览器并直接创建 `browser: \"api\"` 槽位（默认绑定内置浏览器 `builtin` 与独立 profile），"
            "点击「登录获取凭据」（或调用 `POST /api/studio/dot-pool/launch` 传 `mode: \"login\", use_auth_browser: true`）打开内置浏览器；"
            "在窗口中登录 ChatGPT、打开 Dot 页面并完成 `@DotWeb2PC` MCP 插件授权，关闭浏览器窗口后系统自动提取 Access Token 并填入保存（也可点击「关闭并提取 Token」或调用 `POST /api/studio/dot-pool/accounts/<ID>/extract-token` 立即提取），"
            "开启「Token 到期前自动隐藏续期」（`auto_refresh_tokens: true`），到期前自动用隐藏浏览器续期，无需反复手动复制。"
            "兜底方式：也可让用户在日常浏览器登录 ChatGPT 后打开 `https://chatgpt.com/api/auth/session`，"
            "将返回的会话 JSON 手动粘贴导入号池（或运行 `dotctl.py pool import`；切勿把会话 JSON 或 accessToken 明文写入日志、代码或对话）。"
            f"配置 `DOTWEB2PC_STUDIO_URL={studio_url}` 后运行 `dotctl.py pool verify`、`dotctl.py status` 与 `dotctl.py run --dry-run`，"
            "确认 `driver: \"api\"`、`logged_in: true` 且 `composer_ready: true` 自检通过。"
            + flaresolverr_deploy_note(studio_url)
        )
    elif selected_browser == "builtin":
        studio_url = f"http://127.0.0.1:{eff_studio_port}"
        browser_steps = (
            f"用户已选内置浏览器（Firefox ESR）：先调用本机 Studio 接口 `POST {studio_url}/api/studio/builtin-browser/install`"
            "（鉴权令牌从 `<state>/secrets/auth.json` 读取，绝不要打印明文）下载并校验安装内置 Firefox ESR，"
            f"轮询 `GET {studio_url}/api/studio/builtin-browser` 直到 `job.status == \"done\"` 且 `installed == true`；"
            "在 Studio 号池创建 `browser: \"builtin\"` 槽位后，先以 `mode: \"login\"` 调用 `POST /api/studio/dot-pool/launch`"
            "（不带调试端口以避开 Cloudflare 反复挑战）打开独立登录窗口，让用户亲自登录 ChatGPT 并把该号的 Dot 页面打开一次"
            "（新号要先完成 Dot 起名引导），窗口先别关，最后一步在里面创建并授权插件；"
            f"配置 `DOTWEB2PC_STUDIO_URL={studio_url}` 与含 `websockets` 的独立虚拟环境。插件验收通过、用户关掉登录窗口后，"
            "才由 `dotctl.py --account <ID> launch` 以自动化模式重新打开，并运行 `dotctl.py --account <ID> status` 与 `dotctl.py run --dry-run` 自检通过。"
            "自动化窗口只给 dotctl 用，不要在里面登录或授权。"
        )
    elif selected_browser == "firefox":
        browser_steps = (
            "用户已选 Firefox：套件内置的 `dotctl.py` 开箱即用，直接走 Firefox WebDriver BiDi 协议。"
            "按 `BROWSER-ADAPTERS.md` 为独立 profile 写入 `user.js` 与会话保持配置，"
            "首次登录、打开 Dot 页面和插件授权都在不带调试端口的普通窗口里完成，关掉后"
            "再用独立虚拟环境安装 `websockets` 并启动 `dotctl.py launch`，确认 ChatGPT Dot 登录态和 `dotctl.py status`（以及 `dotctl.py run --dry-run`）自检通过。"
        )
    elif selected_browser in ("chrome", "edge"):
        browser_steps = (
            f"用户已选 {browser_label}：按 `BROWSER-ADAPTERS.md` 将 `dotctl.py` 的浏览器驱动层适配为 "
            "Chrome DevTools Protocol (CDP)（独立 `--user-data-dir` + `--remote-debugging-port`，通过 WebSocket 调用 "
            "`Runtime.evaluate` / `Input.*`），完整复用 `dotctl.py` 既有的 DOM 选择器、哨兵轮询（sentinel）、"
            "并发控制、多账号池与任务书协议，并验证消息发送与状态读取正常。"
        )
    else:
        browser_steps = (
            "用户已选 Safari：`dotctl.py` 支持 macOS Safari（通过 AppleScript 在已登录标签页执行脚本，使用 `--browser safari` "
            "或环境变量 `DOTBOT_BROWSER=safari`，或在号池槽位将浏览器选为 Safari）。"
            "请引导用户在 Safari「设置 → 高级」勾选「显示网页开发者功能」，再在菜单栏「开发」勾选「允许来自 Apple 事件的 JavaScript」，"
            "首次运行时在系统弹窗允许终端控制 Safari（请向用户说明安全取舍：开启后，获得自动化授权的本机程序可在 Safari 页面执行脚本）。"
            "单号直接在 Safari 打开 Dot 页面即可；多号需为每个账号各建一个 Safari 描述文件（macOS 14+），并在槽位填写「Safari 描述文件名称」和「Dot 页面地址」。"
            "若 DotWeb2PC 运行在 Linux 虚拟机里，设置 `DOTBOT_SAFARI_SSH=<宿主 Mac 的 SSH 主机名>` 以通过 SSH 调用宿主 Safari。"
            "若用户不想开启「允许来自 Apple 事件的 JavaScript」，回退为独立的 Firefox 或 Chrome profile 运行 `dotctl.py`，不影响日常 Safari 浏览。"
        )

    if eff_relay_model == "inherit":
        relay_model_text = (
            "`inherit`（跟随"
            + ("Claude Code 主对话" if selected_harness == "claude_code" else "Codex 主会话")
            + "当前所用模型，不固定为具体模型）"
        )
    else:
        relay_model_text = f"`{eff_relay_model}`"
    if selected_harness == "claude_code":
        relay_steps = (
            f"用户已选 Claude Code：读取套件中的 `{relay_template}` 并部署为 `{relay_target}`（执行层传话子代理），"
            f"同时将套件中的 `{skill_template}` 安装为 `{skill_target}`（主对话触发与编排 Skill，负责把 Dot/Astra 任务合并为单次后台调用、验收与结单），"
            f"配置中继子代理模型为 {relay_model_text}（thinking effort 设为 `{eff_relay_effort}`），"
            f"并同步 `{guide_file}` 为当前工作守则（保留默认授权边界与汇报规范）。"
        )
    else:
        relay_steps = (
            f"用户已选 Codex：将套件中的 `{skill_template}` 安装为 `{skill_target}`（主对话触发与编排 Skill，按需读取 `{relay_target}`，避免把整篇长规则常驻塞进 `AGENTS.md` 占用上下文），"
            f"推荐将中继模型配置为 {relay_model_text}（reasoning effort 设为 `{eff_relay_effort}`），"
            f"并同步 `{guide_file}` 为当前工作守则（保留默认授权边界与汇报规范）。"
        )

    bridge_steps = (
        "工具链桥接自检（`onmac` / `onwin`）：先判断本机是否运行在 Linux 虚拟机或 WSL 中"
        "（检查 `systemd-detect-virt`、共享目录如 `/mnt/shared`、`/mnt/hgfs`、`/media/sf_*` 或 WSL 的 `/mnt/c`）。"
        "若是虚拟机，先问清宿主是 macOS 还是 Windows，在用户同意后配置宿主免密 SSH 及对应的 `ONMAC_*` 或 `ONWIN_*` 环境变量，"
        "并用 `onmac <共享目录> uname -a` 或 `onwin <共享目录> cmd /c ver` 自检；若是真机则直接跳过此项，桥接开关保持开启也不影响。"
    )

    mcp_connect_hint = (
        "（私密路径段留作占位提示，提醒用户在插件安全配置页自行粘贴）"
        if private_entry
        else (f"（已验证 MCP 地址：{mcp_url.strip()}）" if mcp_url.strip() else "（填入第 3 步实测通过的 HTTPS MCP 地址）")
    )

    if selected_browser == "api":
        step1_text = (
            f"同步套件与配置 `dotctl.py`（直连 API 模式）：确认 `{eff_kit_dir}` 已同步 `dotctl.py`、`{relay_template}`、`{skill_template}`、`{guide_file}`、`onmac` 与 `onwin`，"
            f"确保 `dotctl.py`、`onmac`、`onwin` 具备可执行权限。{browser_steps} {bridge_steps}"
        )
    else:
        step1_text = (
            f"同步套件与部署 `dotctl.py` + 浏览器适配：确认 `{eff_kit_dir}` 已同步 `dotctl.py`、`BROWSER-ADAPTERS.md`、`{relay_template}`、`{skill_template}`、`{guide_file}`、`onmac` 与 `onwin`，确保 `dotctl.py`、`onmac`、`onwin` 具备可执行权限并为其准备好含 `websockets` 的独立 Python 虚拟环境。{browser_steps} {bridge_steps}"
        )

    step_items = [
        step1_text,
        f"部署中继子代理（Relay Agent）：{relay_steps}",
        f"配置并验证 DotWeb2PC MCP 连接与网关：按上述网络策略启动/核验 DotWeb2PC 本地服务与 HTTPS 网关，验证工具列表与 `{eff_prefix}_get_status` 调用成功。",
    ]
    if use_pool:
        studio_url = f"http://127.0.0.1:{eff_studio_port}"
        if selected_browser == "api":
            step_items.append(
                f"配置多号池（共 {pool_accounts} 个账号，直连 API 模式）：读取本机 Studio 地址 `{studio_url}`，"
                f"为 `dotctl.py` 与传话子代理设置环境变量 `DOTWEB2PC_STUDIO_URL={studio_url}`"
                "（鉴权令牌由 `dotctl.py` 从 `<state>/secrets/auth.json` 自动读取，绝不要打印令牌明文或写进对话）。"
                f"直接按 {pool_accounts} 个账号在 Studio「多号池」里创建 `browser: \"api\"` 槽位（默认绑定内置浏览器 `builtin` 与独立 profile，可调用 `/api/studio/dot-pool/accounts`，或引导用户在主控台「多号池」卡片点击「+ 添加账号」）；"
                "推荐流程：逐个槽位点击「登录获取凭据」（或调用 `POST /api/studio/dot-pool/launch` 传 `mode: \"login\", use_auth_browser: true`）打开内置浏览器，"
                "在窗口中登录 ChatGPT、打开 Dot 页面并完成 `@DotWeb2PC` MCP 插件授权，关闭浏览器窗口后系统自动提取 Access Token 并填入保存（也可点「关闭并提取 Token」），"
                "并开启「Token 到期前自动隐藏续期」（到期前自动用隐藏浏览器续期，无需反复手动复制）；"
                "兜底方式：也可逐个槽位导入对应账号从 `https://chatgpt.com/api/auth/session` 获取的会话 JSON（或运行 `dotctl.py pool import`）；确认「自动切号」已开启；"
                "同时告诉用户：每个号都要在自己的内置浏览器登录窗口里创建同名 DotWeb2PC 插件并完成 OAuth 授权，否则切到该号时 Dot 无法使用电脑；"
                "随后运行 `dotctl.py pool verify` 与 `dotctl.py --account <ID> status` 自检（确认凭据有效、Dot 就绪）。"
            )
        else:
            step_items.append(
                f"配置多号池（共 {pool_accounts} 个账号）：读取本机 Studio 地址 `{studio_url}`，"
                f"为 `dotctl.py` 与传话子代理设置环境变量 `DOTWEB2PC_STUDIO_URL={studio_url}`"
                "（鉴权令牌由 `dotctl.py` 从 `<state>/secrets/auth.json` 自动读取，绝不要打印令牌明文或写进对话）。"
                f"按 {pool_accounts} 个账号在 Studio「多号池」里创建槽位（可调用 `/api/studio/dot-pool/accounts`，或引导用户在主控台「多号池」卡片点击「+ 添加账号」）；"
                "逐个槽位用 `mode: \"login\"` 打开「登录窗口」让用户亲自登录对应账号（浏览器模式不保存明文密码或 Cookie，严禁让用户把密码发给 Agent；如切入 API 模式，Access Token 及可选会话 Cookie 将经系统级 `crypto_box`（AES-256-GCM 封装）加密保存，支持随时一键清除与卸载销毁），"
                "并在同一窗口把该号的 Dot 页面打开一次（新号先完成 Dot 起名引导；窗口关闭后 Studio 会从该 Profile 自动记下「Dot 页面地址」）；确认「自动切号」已开启；"
                "同时告诉用户：最后一步生成连接指令后，每个号都要在自己的登录窗口里创建自己的 DotWeb2PC 插件并完成授权，插件名在每个号上必须完全一致，否则切到这个号时 Dot 无法使用电脑；"
                "该号授权验收并关掉登录窗口后，再运行 `dotctl.py --account <ID> launch` 与 `dotctl.py --account <ID> status` 自检（确认已登录、Dot 页面就绪）。"
            )
    step_items.append(
        "生成「个人版工作守则」与本机环境 DIY 补齐（个人版与项目版分离存放）：工作守则分为两份——项目版工作守则（`ASTRA-GUIDE.md`，随版本升级统一更新，保持通用开发规范一致）与个人版工作守则（`ASTRA-GUIDE.local.md`，只记录你的个人工作环境与习惯，后续升级项目版时绝不覆盖）。先自动探测本机环境，再向我逐项确认以下 5 项设备与工作区情况：\n"
        "   1) 操作系统与是否运行在虚拟机 / WSL（若是虚拟机，确认宿主系统与共享目录映射，如 Linux 共享挂载点 <-> 宿主 `~/` 或盘符）；\n"
        "   2) 常用项目工作区根目录与 ChatGPT 中的 MCP 插件名称（默认 `@DotWeb2PC` 或我自定义的插件名）；\n"
        "   3) 宿主桥接脚本（`onmac` / `onwin`）路径及适用工具链（如 Flutter / Dart / Rust / Xcode / MSVC / .NET 等）；\n"
        "   4) 本机已安装与缺失的常用工具（如 `node`、`npm`、`rg`、`python3`、Playwright Python 路径）及缺失时的替代检查方式；\n"
        "   5) 我常用的项目级验证命令或特殊约束。\n"
        "   确认后，将结果分别写入独立的个人版文件：\n"
        f"   - 个人版工作守则：`{eff_kit_dir}/{ASTRA_GUIDE_LOCAL_FILENAME}`（或工作目录 `<DOTBOT_WORK_DIR>/{ASTRA_GUIDE_LOCAL_FILENAME}`，供 `dotctl.py` 每次派发 Astra 生成任务书或发布守则时自动与项目版 `ASTRA-GUIDE.md` 合并）；\n"
        + (
            f"   - 个人版传话配置：`{eff_kit_dir}/{RELAY_LOCAL_FILENAME}`（并合并到最终生效的 `{relay_target}` 传话代理文件末尾的 `{LOCAL_OVERLAY_START}` ... `{LOCAL_OVERLAY_END}` 区块中）。\n"
            if selected_harness == "claude_code"
            else f"   - 个人版传话配置：`{eff_kit_dir}/{RELAY_LOCAL_FILENAME}`（Codex 的 dot-astra 技能触发时会一并读取它，不要合并进 `RELAY-CODEX.md`）。\n"
        )
        + "   说明：个人版工作守则与项目版工作守则分开放，之后升级项目版守则或传话代理时不会被覆盖，使用时自动合并生效；"
        "升级后在 Studio 点「同步插件」，会把已安装的传话代理与技能副本更新到新版，并保留其中的传话模型、思考强度和个人补充。"
    )
    if selected_browser == "api":
        final_auth_tail = (
            "   交付后带我"
            + ("逐个账号" if use_pool else "")
            + "按直连 API 流程收尾：在 `api` 槽位点击「登录获取凭据」（或调用 `POST /api/studio/dot-pool/launch` 传 `mode: \"login\", use_auth_browser: true`）打开内置浏览器窗口，"
            "在窗口中登录 ChatGPT、打开 Dot 页面并亲自粘贴指令、从 `@` 列表选中 Plugin Creator 完成插件绑定与 OAuth 授权"
            "（Business / Team 工作区如无权限创建自定义插件，可手动通过 Plugins → + → Add custom MCP server 添加，名称 `DotWeb2PC`），"
            f"授权后在 Dot 里调用 `{eff_prefix}_get_status` 验收；"
            "验收通过后关闭该浏览器窗口，系统将自动提取 Access Token 并填入保存（也可点击「关闭并提取 Token」立即提取，手动粘贴 `/api/auth/session` JSON 仅作兜底），"
            "并开启「Token 到期前自动隐藏续期」（到期前自动隐藏续期，无需常驻浏览器自动化窗口）；"
            "最后运行 `dotctl.py status`"
            + ("（号池槽位加 `--account <ID>`）" if use_pool else "")
            + "验证显示 `driver=api`（`driver: \"api\"`）且 `dotctl.py pool verify` 通过，全部通过才算完成。"
        )
    else:
        final_auth_tail = (
            "   交付后带我"
            + ("逐个账号" if use_pool else "")
            + "完成授权：在该号的登录窗口（不带调试端口；若自动化窗口正开着，先调 `POST /api/studio/dot-pool/accounts/<ID>/stop` 关掉，再用 `mode: \"login\"` 重开）里，"
            "由我亲自粘贴指令、从 `@` 列表选中 Plugin Creator 后发送（脚本写入的文字不会变成真正的 @ 提及，严禁用 `dotctl.py` 或浏览器自动化代发）；"
            "Business / Team 工作区只有所有者或管理员能创建自定义 MCP 插件，否则改为手动：Plugins → + → Add custom MCP server（名称 `DotWeb2PC`、填 MCP 地址、选 OAuth）；"
            "授权页也只在登录窗口里点允许，绝不在自动化窗口授权（Cloudflare 会一直验证，授权回调回不到 ChatGPT）。"
            f"授权后在 Dot 里调用 `{eff_prefix}_get_status` 验收，通过后关闭登录窗口，"
            "再用 `dotctl.py launch` 以自动化模式打开并运行 `dotctl.py status`（号池槽位加 `--account <ID>`），全部通过才算完成。"
        )
    step_items.append(
        f"最后一步必须自动生成一段可直接复制的「开箱即用连接指令」，供我粘贴到 ChatGPT Dot（GPT Work）中直接完成接入{mcp_connect_hint}。"
        + (
            "启用多号池时，请明确提醒我每个账号都要粘贴同一段指令并单独完成授权。"
            if (use_pool and selected_browser == "api")
            else ("启用多号池时，请明确提醒我每个账号都要在自己的登录窗口里粘贴同一段指令并单独完成授权。" if use_pool else "")
        )
        + "该指令必须同时包含：\n"
        "   - 已核验的 MCP 接入步骤与权限说明（私密路径和 PAT 令牌不得明文出现在指令里）；\n"
        "   - 插件名称必须是 `DotWeb2PC`、不要改名（`dotctl.py` 每条消息都写 `@DotWeb2PC`，即环境变量 `DOTBOT_MCP_MENTION`；"
        "若我已有的插件用了别的名字，就让每个号都用那个名字，并为 `dotctl.py` 与传话子代理设置 `DOTBOT_MCP_MENTION=@<插件名>`）；\n"
        f"   - 一条首轮自检指令，让 ChatGPT Dot 通过 DotWeb2PC 调用 `{eff_prefix}_get_status`、读取 `{eff_kit_dir}/ASTRA-GUIDE.md`，并派发 1 个只读 Astra 完成端到端连通回声测试。\n"
        + final_auth_tail
    )

    lines = [
        f"你是我的本地自动化部署代理（{agent_label}）。我已经在配置面板选好了以下组合，请一次性帮我端到端完成部署、适配与自检：",
        f"- 编程环境（Harness）：{harness_label}（{selected_harness}）",
        f"- 浏览器（Browser）：{browser_label}（{selected_browser}）",
        f"- 网络与权限策略：{network_summary}",
        f"- 本地套件目录：{eff_kit_dir}",
        "",
        f"请严格按以下 {len(step_items)} 步自动完成，不要让我手动拼接脚本或逐条复制配置：",
    ]
    for idx, text in enumerate(step_items, start=1):
        lines.append(f"{idx}. {text}")

    return {
        "ok": True,
        "harness": selected_harness,
        "browser": selected_browser,
        "pool_accounts": pool_accounts,
        "relay_template": relay_template,
        "relay_target": relay_target,
        "relay_model": eff_relay_model,
        "relay_effort": eff_relay_effort,
        "guide_file": guide_file,
        "browser_adapter_doc": "BROWSER-ADAPTERS.md",
        "prompt": "\n".join(lines),
    }
