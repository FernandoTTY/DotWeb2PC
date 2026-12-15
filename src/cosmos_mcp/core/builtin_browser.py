"""Managed built-in Mozilla Firefox ESR download, verification, installation, and lifecycle.

Stores official Firefox ESR builds under <state_dir>/browsers/firefox-esr/<version>/
so the multi-account pool works consistently across platforms without depending on
host-installed browsers or hitting Ubuntu snap sandbox restrictions.
"""
from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from cosmos_mcp.core.config import resolve_state_root
from cosmos_mcp.core.fs_tx import (
    atomic_write_json,
    canonical_lock_key,
    get_file_lock,
    get_user_private_lock_dir,
)

_LOGGER = logging.getLogger(__name__)

PRODUCT_DETAILS_URL = "https://product-details.mozilla.org/1.0/firefox_versions.json"
ARCHIVE_BASE_URL = "https://archive.mozilla.org/pub/firefox/releases"
ALLOWED_DOWNLOAD_HOSTS: frozenset[str] = frozenset(
    {
        "product-details.mozilla.org",
        "archive.mozilla.org",
        "download-installer.cdn.mozilla.net",
    }
)
# Test hooks only; production defaults strictly enforce HTTPS + ALLOWED_DOWNLOAD_HOSTS.
_EXTRA_ALLOWED_HOSTS: frozenset[str] = frozenset()
_ALLOW_HTTP_FOR_TESTS: bool = False

DEFAULT_LOCALE = "zh-CN"
FALLBACK_LOCALE = "en-US"
_USER_AGENT = "DotWeb2PC-BuiltinBrowser/1.0"
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)*(?:esr)?$")
_LOCALE_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Z]{2})?$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_KEEP_VERSIONS = 2

_POLICIES_PAYLOAD: dict[str, Any] = {
    "policies": {
        "DisableAppUpdate": True,
        "DisableTelemetry": True,
        "DisableFirefoxStudies": True,
        "DontCheckDefaultBrowser": True,
        "OverrideFirstRunPage": "",
        "OverridePostUpdatePage": "",
    }
}

_JOB_LOCK = threading.RLock()
_JOBS_BY_STATE: dict[str, dict[str, Any]] = {}
_ACTIVE_THREADS: dict[str, threading.Thread] = {}
_INSTALL_LOCK_WAIT_SECONDS = 0.5


class BuiltinBrowserError(RuntimeError):
    """Base error for managed built-in browser operations."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _root(state_dir: str | Path | None) -> Path:
    return resolve_state_root() if state_dir is None else Path(state_dir).expanduser().resolve()


def _state_key(root: Path) -> str:
    return os.path.normcase(os.path.realpath(str(root)))


def _browsers_dir(root: Path) -> Path:
    return root / "browsers"


def _downloads_dir(root: Path) -> Path:
    return _browsers_dir(root) / ".downloads"


def _esr_dir(root: Path) -> Path:
    return _browsers_dir(root) / "firefox-esr"


def _current_json_path(root: Path) -> Path:
    return _esr_dir(root) / "current.json"


def _job_json_path(root: Path) -> Path:
    return _browsers_dir(root) / "install_job.json"


def _install_lock_path(root: Path) -> Path:
    return _browsers_dir(root) / ".install.lock"


def _validate_locale(locale: str | None) -> str:
    if locale is None:
        return DEFAULT_LOCALE
    if not isinstance(locale, str):
        raise ValueError("语言代码格式无效，仅支持标准语言标识（如 zh-CN、en-US）。")
    cleaned = locale.strip()
    if not cleaned:
        return DEFAULT_LOCALE
    if not _LOCALE_RE.fullmatch(cleaned):
        raise ValueError("语言代码格式无效，仅支持标准语言标识（如 zh-CN、en-US）。")
    return cleaned


def detect_platform(
    platform_name: str | None = None,
    machine: str | None = None,
) -> str:
    """Map OS + CPU architecture to Mozilla archive platform identifier."""
    plat = str(platform_name if platform_name is not None else sys.platform).strip().lower()
    arch = str(machine if machine is not None else platform.machine()).strip().lower()

    if plat.startswith("linux"):
        if arch in ("x86_64", "amd64", "x64"):
            return "linux-x86_64"
        if arch in ("aarch64", "arm64"):
            return "linux-aarch64"
        raise ValueError(
            f"当前 Linux 架构（{arch or 'unknown'}）暂不支持内置浏览器，仅支持 x86_64 与 aarch64，请改用本机浏览器。"
        )
    if plat.startswith("darwin") or plat.startswith("mac"):
        return "mac"
    if plat.startswith("win"):
        if arch in ("amd64", "x86_64", "x64"):
            return "win64"
        if arch in ("arm64", "aarch64"):
            return "win64-aarch64"
        raise ValueError(
            f"当前 Windows 架构（{arch or 'unknown'}）暂不支持内置浏览器，仅支持 64 位 AMD64 与 ARM64，请改用本机浏览器。"
        )
    raise ValueError(
        f"当前操作系统（{plat or 'unknown'}）暂不支持内置浏览器，请改用本机浏览器。"
    )


def _archive_filename(plat: str, version: str) -> str:
    if plat in ("linux-x86_64", "linux-aarch64"):
        return f"firefox-{version}.tar.xz"
    if plat == "mac":
        return f"Firefox {version}.dmg"
    if plat in ("win64", "win64-aarch64"):
        return f"Firefox Setup {version}.exe"
    raise ValueError(f"不支持的平台标识：{plat}")


def _build_download_url(version: str, plat: str, locale: str, filename: str) -> str:
    encoded_file = urllib.parse.quote(filename)
    return f"{ARCHIVE_BASE_URL}/{version}/{plat}/{locale}/{encoded_file}"


def _build_sha256sums_url(version: str) -> str:
    return f"{ARCHIVE_BASE_URL}/{version}/SHA256SUMS"


def _effective_allowed_hosts(extra_hosts: frozenset[str] | set[str] | None = None) -> frozenset[str]:
    if extra_hosts:
        return ALLOWED_DOWNLOAD_HOSTS | _EXTRA_ALLOWED_HOSTS | frozenset(h.strip().lower().rstrip(".") for h in extra_hosts if h)
    if _EXTRA_ALLOWED_HOSTS:
        return ALLOWED_DOWNLOAD_HOSTS | _EXTRA_ALLOWED_HOSTS
    return ALLOWED_DOWNLOAD_HOSTS


def _is_allowed_download_url(
    raw_url: str,
    *,
    allowed_hosts: frozenset[str] | None = None,
    allow_http: bool | None = None,
) -> bool:
    parsed = urllib.parse.urlsplit((raw_url or "").strip())
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    eff_allow_http = _ALLOW_HTTP_FOR_TESTS if allow_http is None else bool(allow_http)
    if scheme == "https":
        pass
    elif scheme == "http" and eff_allow_http:
        pass
    else:
        return False
    hosts = _effective_allowed_hosts() if allowed_hosts is None else allowed_hosts
    return host in hosts


class _StrictDownloadRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Reject HTTP 30x redirects outside the HTTPS + Mozilla host allowlist."""

    def __init__(
        self,
        *,
        allowed_hosts: frozenset[str] | None = None,
        allow_http: bool | None = None,
    ) -> None:
        super().__init__()
        self._allowed_hosts = allowed_hosts
        self._allow_http = allow_http

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        abs_target = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_allowed_download_url(
            abs_target,
            allowed_hosts=self._allowed_hosts,
            allow_http=self._allow_http,
        ):
            _LOGGER.warning("Blocked disallowed built-in browser redirect target: %s", abs_target)
            raise BuiltinBrowserError("下载重定向目标不在允许的 Mozilla HTTPS 白名单内，已中止下载。")
        return super().redirect_request(req, fp, code, msg, headers, abs_target)


def _build_strict_opener(
    *,
    allowed_hosts: frozenset[str] | None = None,
    allow_http: bool | None = None,
) -> urllib.request.OpenerDirector:
    """Build a strict urllib opener enforcing TLS 1.2+, HTTPS-only (in prod), and host allowlist."""
    ssl_ctx = ssl.create_default_context()
    if hasattr(ssl, "TLSVersion"):
        ssl_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.ProxyHandler())
    opener.add_handler(urllib.request.HTTPSHandler(context=ssl_ctx))
    opener.add_handler(
        _StrictDownloadRedirectHandler(allowed_hosts=allowed_hosts, allow_http=allow_http)
    )
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    eff_allow_http = _ALLOW_HTTP_FOR_TESTS if allow_http is None else bool(allow_http)
    if eff_allow_http:
        opener.add_handler(urllib.request.HTTPHandler())
    return opener


def _open_strict_url(
    url: str,
    *,
    timeout: float,
    allowed_hosts: frozenset[str] | None = None,
    allow_http: bool | None = None,
) -> Any:
    if not _is_allowed_download_url(url, allowed_hosts=allowed_hosts, allow_http=allow_http):
        _LOGGER.warning("Blocked disallowed built-in browser download URL: %s", url)
        raise BuiltinBrowserError("下载地址不在允许的 Mozilla HTTPS 白名单内，已拒绝访问。")
    opener = _build_strict_opener(allowed_hosts=allowed_hosts, allow_http=allow_http)
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    return opener.open(req, timeout=timeout)


def _http_get_bytes(url: str, *, timeout: float = 30.0, max_bytes: int = 16 * 1024 * 1024) -> bytes:
    with _open_strict_url(url, timeout=timeout) as resp:
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise BuiltinBrowserError("远端响应体积超出安全上限。")
            chunks.append(chunk)
        return b"".join(chunks)


def resolve_latest(
    *,
    platform_id: str | None = None,
    locale: str = DEFAULT_LOCALE,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Query Mozilla product-details for the latest Firefox ESR version and archive URLs."""
    plat = platform_id or detect_platform()
    eff_locale = _validate_locale(locale)
    try:
        raw = _http_get_bytes(PRODUCT_DETAILS_URL, timeout=timeout, max_bytes=2 * 1024 * 1024)
        data = json.loads(raw.decode("utf-8"))
    except BuiltinBrowserError:
        raise
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        _LOGGER.warning("Failed to reach Mozilla product-details service: %s", exc)
        raise BuiltinBrowserError("无法连接 Mozilla 版本服务，请检查网络或代理设置后重试。") from exc
    except (ValueError, UnicodeDecodeError) as exc:
        _LOGGER.warning("Malformed Mozilla product-details response: %s", exc)
        raise BuiltinBrowserError("Mozilla 版本信息格式异常。") from exc

    version = str((data or {}).get("FIREFOX_ESR") or "").strip()
    if not version or not _VERSION_RE.match(version):
        raise BuiltinBrowserError("未能从 Mozilla 获取有效的 Firefox ESR 版本号。")

    filename = _archive_filename(plat, version)
    return {
        "version": version,
        "platform": plat,
        "locale": eff_locale,
        "filename": filename,
        "download_url": _build_download_url(version, plat, eff_locale, filename),
        "sha256sums_url": _build_sha256sums_url(version),
    }


def _parse_sha256sums(text: str, rel_path: str) -> str | None:
    """Find the SHA-256 hex digest for `<plat>/<locale>/<filename>` in Mozilla SHA256SUMS."""
    target = rel_path.lstrip("./")
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, entry_path = parts[0].strip(), parts[1].strip()
        if entry_path.startswith("*"):
            entry_path = entry_path[1:]
        entry_path = entry_path.lstrip("./")
        if entry_path == target and _SHA256_HEX_RE.match(digest):
            return digest.lower()
    return None


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(256 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _download_stream(
    url: str,
    dest_part: Path,
    *,
    timeout: float = 60.0,
    on_progress: Any = None,
) -> tuple[int, int]:
    """Stream download `url` to `dest_part` while reporting progress."""
    dest_part.parent.mkdir(parents=True, exist_ok=True)
    downloaded = 0
    total = 0
    with _open_strict_url(url, timeout=timeout) as resp:
        raw_len = resp.headers.get("Content-Length")
        if raw_len and str(raw_len).strip().isdigit():
            total = int(str(raw_len).strip())
        if on_progress is not None:
            on_progress(0, total)
        with dest_part.open("wb") as out:
            last_report = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if on_progress is not None and (
                    downloaded - last_report >= 256 * 1024 or (total and downloaded >= total)
                ):
                    last_report = downloaded
                    on_progress(downloaded, total)
            out.flush()
            os.fsync(out.fileno())
    if on_progress is not None:
        on_progress(downloaded, total or downloaded)
    return downloaded, total or downloaded


def _is_within_dir(target: Path, base: Path) -> bool:
    try:
        target.resolve().relative_to(base.resolve())
        return True
    except ValueError:
        return False


def _safe_rmtree_managed(target: Path, root: Path) -> bool:
    """Permanently delete a managed browser directory/file strictly under `<state>/browsers/`.

    Refuses symlinks and any path outside `<state>/browsers/`.
    """
    browsers_root = _browsers_dir(root).resolve()
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(st.st_mode):
        _LOGGER.warning("Refusing to delete symlink inside managed browsers dir: %s", target)
        raise ValueError("拒绝删除符号链接路径。")
    resolved = target.resolve()
    if resolved == browsers_root or not _is_within_dir(resolved, browsers_root):
        _LOGGER.warning("Refusing to delete path outside managed browsers dir: %s", target)
        raise ValueError("目标路径不在受管目录内，已拒绝删除。")
    if stat.S_ISDIR(st.st_mode):
        shutil.rmtree(resolved)
    else:
        resolved.unlink(missing_ok=True)
    return True


def _find_running_esr_version_dirs(root: Path) -> set[str]:
    """Return set of version directory names under `<state>/browsers/firefox-esr/` currently used by live processes."""
    esr = _esr_dir(root)
    if not esr.is_dir():
        return set()
    esr_res = esr.resolve()
    in_use: set[str] = set()

    if sys.platform.startswith("linux"):
        proc_root = Path("/proc")
        if proc_root.is_dir():
            with contextlib.suppress(OSError):
                for entry in proc_root.iterdir():
                    if not entry.name.isdigit():
                        continue
                    try:
                        exe_target = os.readlink(entry / "exe")
                    except OSError:
                        continue
                    if exe_target.endswith(" (deleted)"):
                        exe_target = exe_target[: -len(" (deleted)")]
                    try:
                        rel = Path(exe_target).resolve().relative_to(esr_res)
                    except (ValueError, OSError):
                        continue
                    if rel.parts:
                        in_use.add(rel.parts[0])
        return in_use

    if sys.platform == "darwin":
        esr_str = str(esr_res)
        try:
            proc = subprocess.run(
                ["ps", "-axo", "pid=,args="],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                prefix = esr_str.rstrip("/") + "/"
                for line in proc.stdout.splitlines():
                    stripped = line.strip()
                    if not stripped:
                        continue
                    parts = stripped.split(None, 1)
                    args = parts[1] if len(parts) > 1 else ""
                    idx = args.find(prefix)
                    if idx >= 0:
                        tail = args[idx + len(prefix) :]
                        ver_part = tail.split("/", 1)[0].split(None, 1)[0].strip()
                        if ver_part:
                            in_use.add(ver_part)
                        else:
                            in_use.add("*")
        except (OSError, subprocess.SubprocessError):
            pass
        return in_use

    return in_use


def _is_install_lock_held(root: Path) -> bool:
    """Non-blocking probe of whether another thread or process currently holds `.install.lock`."""
    key = _state_key(root)
    with _JOB_LOCK:
        active_t = _ACTIVE_THREADS.get(key)
        if active_t is not None and active_t.is_alive():
            return True

    norm = canonical_lock_key(_install_lock_path(root))
    sha = hashlib.sha256(norm.encode("utf-8")).hexdigest()[:40]
    try:
        lock_file = get_user_private_lock_dir() / f"{sha}.lock"
        if not lock_file.is_file():
            return False
        fh = lock_file.open("r+b")
    except OSError:
        return False
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            return False
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            return False
    finally:
        with contextlib.suppress(OSError):
            fh.close()


def _validate_tar_members(tf: tarfile.TarFile, dest_dir: Path) -> None:
    """Explicitly reject absolute paths, `..`, device/FIFO files, and escaping links."""
    base_res = dest_dir.resolve()
    for member in tf.getmembers():
        name = member.name
        if not name or "\x00" in name:
            raise BuiltinBrowserError("安装包包含非法空路径或空字节条目。")
        norm_slashes = name.replace("\\", "/")
        if norm_slashes.startswith("/") or PurePosixPath(norm_slashes).is_absolute():
            raise BuiltinBrowserError("安装包包含非法绝对路径条目，已拒绝解压。")
        if re.match(r"^[A-Za-z]:", norm_slashes):
            raise BuiltinBrowserError("安装包包含非法带盘符路径条目，已拒绝解压。")
        parts = PurePosixPath(norm_slashes).parts
        if any(part == ".." for part in parts):
            raise BuiltinBrowserError("安装包包含越界路径条目，已拒绝解压。")
        if member.isdev() or member.ischr() or member.isblk() or member.isfifo():
            raise BuiltinBrowserError("安装包包含设备或特殊文件，已拒绝解压。")

        target_path = (base_res / norm_slashes).resolve()
        if target_path != base_res and not _is_within_dir(target_path, base_res):
            raise BuiltinBrowserError("安装包条目超出目标目录，已拒绝解压。")

        if member.issym() or member.islnk():
            link_target = member.linkname or ""
            link_norm = link_target.replace("\\", "/")
            if not link_norm or link_norm.startswith("/") or PurePosixPath(link_norm).is_absolute():
                raise BuiltinBrowserError("安装包包含绝对路径链接，已拒绝解压。")
            if member.islnk():
                resolved_link = (base_res / link_norm).resolve()
            else:
                resolved_link = ((base_res / norm_slashes).parent / link_norm).resolve()
            if resolved_link != base_res and not _is_within_dir(resolved_link, base_res):
                raise BuiltinBrowserError("安装包包含越界链接，已拒绝解压。")


def _extract_linux_tar_xz(archive_path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive_path, mode="r:xz") as tf:
        _validate_tar_members(tf, dest_dir)
        try:
            tf.extractall(path=dest_dir, filter="data")
        except TypeError:
            tf.extractall(path=dest_dir)
    exe = dest_dir / "firefox" / "firefox"
    if not exe.is_file() or exe.is_symlink():
        raise BuiltinBrowserError("解压完成但未找到 firefox 可执行文件。")
    if os.name != "nt":
        with contextlib.suppress(OSError):
            st = exe.stat()
            if not (st.st_mode & stat.S_IXUSR):
                exe.chmod(stat.S_IMODE(st.st_mode) | 0o755)
    return exe


def _extract_macos_dmg(archive_path: Path, dest_dir: Path, downloads_dir: Path) -> Path:
    mount_point = downloads_dir / f"mount-{uuid.uuid4().hex[:8]}"
    mount_point.mkdir(parents=True, exist_ok=True)
    attached = False
    try:
        proc = subprocess.run(
            [
                "hdiutil",
                "attach",
                "-nobrowse",
                "-readonly",
                "-mountpoint",
                str(mount_point),
                str(archive_path),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            _LOGGER.warning(
                "hdiutil attach failed rc=%s stdout=%s stderr=%s",
                proc.returncode,
                (proc.stdout or "").strip(),
                (proc.stderr or "").strip(),
            )
            raise BuiltinBrowserError("挂载 macOS 安装镜像失败，请稍后重试。")
        attached = True
        src_app = mount_point / "Firefox.app"
        if not src_app.is_dir():
            raise BuiltinBrowserError("DMG 镜像中未找到 Firefox.app。")
        dest_dir.mkdir(parents=True, exist_ok=True)
        dst_app = dest_dir / "Firefox.app"
        ditto_proc = subprocess.run(
            ["ditto", str(src_app), str(dst_app)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=180,
            check=False,
        )
        if ditto_proc.returncode != 0:
            _LOGGER.warning(
                "ditto copy failed rc=%s stdout=%s stderr=%s",
                ditto_proc.returncode,
                (ditto_proc.stdout or "").strip(),
                (ditto_proc.stderr or "").strip(),
            )
            raise BuiltinBrowserError("复制 Firefox.app 失败，请检查磁盘空间与权限后重试。")
    finally:
        if attached:
            detach = subprocess.run(
                ["hdiutil", "detach", str(mount_point)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
            )
            if detach.returncode != 0:
                subprocess.run(
                    ["hdiutil", "detach", str(mount_point), "-force"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=30,
                    check=False,
                )
        with contextlib.suppress(OSError):
            mount_point.rmdir()

    exe = dest_dir / "Firefox.app" / "Contents" / "MacOS" / "firefox"
    if not exe.is_file():
        raise BuiltinBrowserError("复制完成但未找到 Firefox.app 可执行文件。")
    return exe


def _extract_windows_setup(archive_path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "timeout": 240,
        "check": False,
    }
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    proc = subprocess.run([str(archive_path), f"/ExtractDir={dest_dir}"], **kwargs)
    if proc.returncode != 0:
        _LOGGER.warning("Windows Firefox setup extract failed rc=%s", proc.returncode)
        raise BuiltinBrowserError(f"解压 Firefox 安装程序失败（退出码 {proc.returncode}）。")
    exe = dest_dir / "core" / "firefox.exe"
    if not exe.is_file():
        raise BuiltinBrowserError("解压完成但未找到 core/firefox.exe。")
    return exe


def _write_policies_json(plat: str, ver_dir: Path, exe_path: Path) -> Path:
    if plat == "mac":
        dist_dir = ver_dir / "Firefox.app" / "Contents" / "Resources" / "distribution"
    else:
        dist_dir = exe_path.parent / "distribution"
    dist_dir.mkdir(parents=True, exist_ok=True)
    policies_path = dist_dir / "policies.json"
    atomic_write_json(policies_path, _POLICIES_PAYLOAD, mode_override=0o644)
    return policies_path


def _extract_archive(plat: str, archive_path: Path, dest_dir: Path, downloads_dir: Path) -> Path:
    if plat in ("linux-x86_64", "linux-aarch64"):
        return _extract_linux_tar_xz(archive_path, dest_dir)
    if plat == "mac":
        return _extract_macos_dmg(archive_path, dest_dir, downloads_dir)
    if plat in ("win64", "win64-aarch64"):
        return _extract_windows_setup(archive_path, dest_dir)
    raise BuiltinBrowserError(f"不支持的平台：{plat}")


def _read_current_record(root: Path) -> dict[str, Any] | None:
    path = _current_json_path(root)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _idle_job() -> dict[str, Any]:
    return {
        "status": "idle",
        "version": "",
        "platform": "",
        "locale": "",
        "bytes": 0,
        "total": 0,
        "percent": 0,
        "message": "",
        "error": "",
        "started_at": "",
        "updated_at": "",
        "finished_at": "",
    }


def _read_job_from_disk(root: Path) -> dict[str, Any]:
    path = _job_json_path(root)
    try:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return _idle_job()
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _idle_job()
    if not isinstance(data, dict):
        return _idle_job()
    base = _idle_job()
    for key in base:
        if key in data and data[key] is not None:
            base[key] = data[key]
    return base


def _get_job_snapshot(root: Path) -> dict[str, Any]:
    key = _state_key(root)
    with _JOB_LOCK:
        mem = _JOBS_BY_STATE.get(key)
        if mem is not None:
            return dict(mem)
    return _read_job_from_disk(root)


def _update_job(root: Path, **fields: Any) -> dict[str, Any]:
    key = _state_key(root)
    with _JOB_LOCK:
        cur = dict(_JOBS_BY_STATE.get(key) or _read_job_from_disk(root))
        cur.update(fields)
        total = int(cur.get("total") or 0)
        done_bytes = int(cur.get("bytes") or 0)
        if cur.get("status") == "done":
            cur["percent"] = 100
        elif total > 0:
            cur["percent"] = max(0, min(100, int(done_bytes * 100 / total)))
        else:
            cur["percent"] = 0
        cur["updated_at"] = _utc_now_iso()
        _JOBS_BY_STATE[key] = dict(cur)
    with contextlib.suppress(OSError):
        _browsers_dir(root).mkdir(parents=True, exist_ok=True)
        atomic_write_json(_job_json_path(root), cur, mode_override=0o600)
    return cur


def _dir_size_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for root_dir, _dirs, files in os.walk(path):
        for fname in files:
            fp = Path(root_dir) / fname
            with contextlib.suppress(OSError):
                st = os.lstat(fp)
                if stat.S_ISREG(st.st_mode):
                    total += int(st.st_size)
    return total


def _prune_old_versions(
    root: Path,
    *,
    keep_versions: set[str],
) -> list[str]:
    """Keep only the current and previous version directories; permanently remove older unused ones."""
    esr = _esr_dir(root)
    if not esr.is_dir():
        return []
    in_use = _find_running_esr_version_dirs(root)
    candidates: list[tuple[int, str, Path]] = []
    removed: list[str] = []
    for entry in esr.iterdir():
        if not entry.is_dir() or entry.is_symlink():
            continue
        name = entry.name
        if name in keep_versions or name in in_use or "*" in in_use:
            continue
        if ".tmp-" in name or ".old-" in name:
            try:
                if _safe_rmtree_managed(entry, root):
                    removed.append(name)
            except PermissionError:
                _LOGGER.warning("Skipping in-use temp browser dir during prune: %s", name)
            continue
        try:
            mtime_ns = int(entry.stat().st_mtime_ns)
        except OSError:
            mtime_ns = 0
        candidates.append((mtime_ns, name, entry))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    slots_left = max(0, _KEEP_VERSIONS - len(keep_versions))
    for _mtime, name, entry in candidates[slots_left:]:
        try:
            if _safe_rmtree_managed(entry, root):
                removed.append(name)
        except PermissionError:
            _LOGGER.warning("Skipping in-use old browser dir during prune: %s", name)
    return removed


def get_builtin_executable(state_dir: str | Path | None) -> Path | None:
    """Return the verified executable Path for the installed built-in Firefox ESR, or None."""
    root = _root(state_dir)
    rec = _read_current_record(root)
    if not rec:
        return None
    raw_exe = str(rec.get("executable") or "").strip()
    if not raw_exe:
        return None
    exe = Path(raw_exe)
    esr = _esr_dir(root)
    try:
        if not esr.is_dir():
            return None
        resolved_exe = exe.resolve()
        if not _is_within_dir(resolved_exe, esr):
            return None
        if not resolved_exe.is_file():
            return None
        if os.name != "nt" and not os.access(str(resolved_exe), os.X_OK):
            return None
        return resolved_exe
    except OSError:
        return None


def get_status(state_dir: str | Path | None) -> dict[str, Any]:
    """Return installation status, version, disk usage, and background install job state."""
    root = _root(state_dir)
    try:
        plat = detect_platform()
        supported = True
        unsupported_reason = ""
    except ValueError as exc:
        plat = ""
        supported = False
        unsupported_reason = str(exc)

    esr = _esr_dir(root)
    # Read job snapshot BEFORE current.json/executable so that observing
    # job["status"] == "done" (written after current.json in _install_worker)
    # guarantees installed/version reflect the completed install.
    job = _get_job_snapshot(root)
    # If a previous process died mid-install, only mark interrupted when neither
    # a local worker thread nor a cross-process `.install.lock` is active.
    key = _state_key(root)
    with _JOB_LOCK:
        active_t = _ACTIVE_THREADS.get(key)
        thread_alive = active_t is not None and active_t.is_alive()
    if (
        not thread_alive
        and job.get("status") in ("resolving", "downloading", "verifying", "extracting")
        and not _is_install_lock_held(root)
    ):
        # Re-read job once in case the worker finished and released the lock
        # between the first snapshot and the liveness check.
        fresh_job = _get_job_snapshot(root)
        if fresh_job.get("status") in ("resolving", "downloading", "verifying", "extracting"):
            job = dict(fresh_job)
            job["status"] = "error"
            job["message"] = "上次安装任务已中断，请重新点击安装。"
        else:
            job = fresh_job

    rec = _read_current_record(root) or {}
    exe = get_builtin_executable(root)
    installed = exe is not None

    return {
        "ok": True,
        "supported": supported,
        "platform": plat,
        "unsupported_reason": unsupported_reason,
        "installed": installed,
        "version": str(rec.get("version") or "") if installed else "",
        "locale": str(rec.get("locale") or "") if installed else "",
        "executable": str(exe) if exe is not None else "",
        "sha256": str(rec.get("sha256") or "") if installed else "",
        "installed_at": str(rec.get("installed_at") or "") if installed else "",
        "install_dir": str(esr),
        "disk_bytes": _dir_size_bytes(esr) if esr.is_dir() else 0,
        "job": job,
    }


def check_update(
    state_dir: str | Path | None,
    *,
    locale: str = DEFAULT_LOCALE,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Explicitly check Mozilla product-details for a newer Firefox ESR version."""
    root = _root(state_dir)
    eff_locale = _validate_locale(locale)
    latest = resolve_latest(locale=eff_locale, timeout=timeout)
    status = get_status(root)
    current_version = status["version"] if status["installed"] else ""
    latest_version = latest["version"]
    update_available = (not status["installed"]) or (current_version != latest_version)
    if not status["installed"]:
        msg = f"尚未安装内置浏览器，最新版本为 Firefox ESR {latest_version}。"
    elif update_available:
        msg = f"发现新版本 Firefox ESR {latest_version}（当前 {current_version}）。"
    else:
        msg = f"已是最新版本 Firefox ESR {current_version}。"
    return {
        "ok": True,
        "installed": status["installed"],
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": update_available,
        "platform": latest["platform"],
        "locale": latest["locale"],
        "message": msg,
    }


def _install_worker(
    root: Path,
    *,
    locale: str,
    timeout: float,
) -> None:
    key = _state_key(root)
    lock = get_file_lock(_install_lock_path(root))
    part_path: Path | None = None
    verified_archive: Path | None = None
    tmp_extract_dir: Path | None = None
    try:
        lock.acquire(timeout=_INSTALL_LOCK_WAIT_SECONDS)
    except TimeoutError:
        # Another process won the race for `.install.lock`; do not overwrite its job state.
        _LOGGER.info("Skipping built-in browser install worker: lock already held for %s", root)
        with _JOB_LOCK:
            if _ACTIVE_THREADS.get(key) is threading.current_thread():
                _ACTIVE_THREADS.pop(key, None)
        return

    try:
        _browsers_dir(root).mkdir(parents=True, exist_ok=True)
        downloads_dir = _downloads_dir(root)
        downloads_dir.mkdir(parents=True, exist_ok=True)
        esr_dir = _esr_dir(root)
        esr_dir.mkdir(parents=True, exist_ok=True)

        _update_job(root, status="downloading", bytes=0, total=0, message="正在获取最新版本信息…", error="")
        info = resolve_latest(locale=locale, timeout=min(timeout, 30.0))
        version = info["version"]
        plat = info["platform"]
        eff_locale = info["locale"]
        filename = info["filename"]
        download_url = info["download_url"]
        sha_url = info["sha256sums_url"]

        _update_job(
            root,
            status="downloading",
            version=version,
            platform=plat,
            locale=eff_locale,
            message=f"正在下载 Firefox ESR {version}…",
        )

        part_path = downloads_dir / f"{filename}.part"
        try:
            _download_stream(
                download_url,
                part_path,
                timeout=timeout,
                on_progress=lambda done, total: _update_job(
                    root,
                    status="downloading",
                    bytes=done,
                    total=total,
                    message=f"正在下载 Firefox ESR {version}…",
                ),
            )
        except urllib.error.HTTPError as http_err:
            if http_err.code == 404 and eff_locale != FALLBACK_LOCALE:
                eff_locale = FALLBACK_LOCALE
                download_url = _build_download_url(version, plat, eff_locale, filename)
                _update_job(
                    root,
                    status="downloading",
                    locale=eff_locale,
                    bytes=0,
                    total=0,
                    message=f"未找到 {locale} 语言包，改用 {eff_locale} 下载…",
                )
                try:
                    _download_stream(
                        download_url,
                        part_path,
                        timeout=timeout,
                        on_progress=lambda done, total: _update_job(
                            root,
                            status="downloading",
                            bytes=done,
                            total=total,
                            message=f"正在下载 Firefox ESR {version}（{eff_locale}）…",
                        ),
                    )
                except BuiltinBrowserError:
                    raise
                except urllib.error.HTTPError as fb_http_err:
                    _LOGGER.warning("Fallback archive download HTTP error %s", fb_http_err.code)
                    raise BuiltinBrowserError(f"下载失败（HTTP {fb_http_err.code}），请稍后重试。") from fb_http_err
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    _LOGGER.warning("Fallback archive download failed: %s", exc)
                    raise BuiltinBrowserError("下载安装包失败，请检查网络或代理设置后重试。") from exc
            else:
                _LOGGER.warning("Archive download HTTP error %s", http_err.code)
                raise BuiltinBrowserError(f"下载失败（HTTP {http_err.code}），请稍后重试。") from http_err
        except BuiltinBrowserError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            _LOGGER.warning("Archive download failed: %s", exc)
            raise BuiltinBrowserError("下载安装包失败，请检查网络或代理设置后重试。") from exc

        _update_job(root, status="verifying", message="正在校验安装包 SHA-256…")
        try:
            sha_raw = _http_get_bytes(sha_url, timeout=min(timeout, 30.0), max_bytes=8 * 1024 * 1024)
            sha_text = sha_raw.decode("utf-8", errors="replace")
        except BuiltinBrowserError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            _LOGGER.warning("Failed to download SHA256SUMS: %s", exc)
            raise BuiltinBrowserError("下载校验文件失败，请检查网络或代理设置后重试。") from exc

        rel_path = f"{plat}/{eff_locale}/{filename}"
        expected_sha = _parse_sha256sums(sha_text, rel_path)
        if not expected_sha:
            raise BuiltinBrowserError("校验文件中未找到对应版本的校验记录。")

        actual_sha = _compute_file_sha256(part_path)
        if not hmac.compare_digest(actual_sha, expected_sha):
            with contextlib.suppress(OSError):
                part_path.unlink(missing_ok=True)
            raise BuiltinBrowserError("安装包 SHA-256 校验不匹配，已删除损坏文件，请重新安装。")

        # Rename `.part` to its real filename after SHA-256 verification so hdiutil / Setup.exe / tarfile see the real extension.
        verified_archive = downloads_dir / filename
        os.replace(str(part_path), str(verified_archive))
        part_path = None

        _update_job(root, status="extracting", message=f"正在解压 Firefox ESR {version}…")
        tmp_extract_dir = esr_dir / f"{version}.tmp-{uuid.uuid4().hex[:8]}"
        extracted_exe = _extract_archive(plat, verified_archive, tmp_extract_dir, downloads_dir)
        _write_policies_json(plat, tmp_extract_dir, extracted_exe)
        rel_exe = extracted_exe.relative_to(tmp_extract_dir)

        prev_rec = _read_current_record(root)
        prev_version = str(prev_rec.get("version") or "").strip() if prev_rec else ""

        final_ver_dir = esr_dir / version
        displaced_dir: Path | None = None
        if final_ver_dir.exists():
            in_use_dirs = _find_running_esr_version_dirs(root)
            if version in in_use_dirs or "*" in in_use_dirs:
                raise BuiltinBrowserError(
                    f"内置浏览器 Firefox ESR {version} 正在运行中，请先关闭相关窗口后再重新安装。"
                )
            displaced_dir = esr_dir / f"{version}.old-{uuid.uuid4().hex[:8]}"
            try:
                os.replace(str(final_ver_dir), str(displaced_dir))
            except PermissionError as exc:
                _LOGGER.warning("PermissionError displacing in-use version dir %s: %s", version, exc)
                raise BuiltinBrowserError(
                    f"内置浏览器 Firefox ESR {version} 正在运行中，请先关闭相关窗口后再重新安装。"
                ) from exc

        try:
            os.replace(str(tmp_extract_dir), str(final_ver_dir))
            tmp_extract_dir = None
        except Exception:
            if displaced_dir is not None and displaced_dir.exists() and not final_ver_dir.exists():
                with contextlib.suppress(OSError):
                    os.replace(str(displaced_dir), str(final_ver_dir))
            raise

        final_exe = (final_ver_dir / rel_exe).resolve()
        if not final_exe.is_file():
            raise BuiltinBrowserError("切换版本目录后未找到可执行文件。")

        current_payload = {
            "version": version,
            "platform": plat,
            "locale": eff_locale,
            "executable": str(final_exe),
            "sha256": actual_sha,
            "installed_at": _utc_now_iso(),
        }
        atomic_write_json(_current_json_path(root), current_payload, mode_override=0o600)

        keep = {version}
        if prev_version and prev_version != version and (esr_dir / prev_version).is_dir():
            keep.add(prev_version)
        _prune_old_versions(root, keep_versions=keep)
        if displaced_dir is not None and displaced_dir.exists():
            with contextlib.suppress(PermissionError, OSError):
                _safe_rmtree_managed(displaced_dir, root)
        if verified_archive is not None:
            with contextlib.suppress(OSError):
                verified_archive.unlink(missing_ok=True)
            verified_archive = None

        _update_job(
            root,
            status="done",
            version=version,
            platform=plat,
            locale=eff_locale,
            message=f"内置浏览器 Firefox ESR {version} 安装完成。",
            error="",
            finished_at=_utc_now_iso(),
        )
    except Exception as exc:
        if part_path is not None:
            with contextlib.suppress(OSError):
                part_path.unlink(missing_ok=True)
        if verified_archive is not None:
            with contextlib.suppress(OSError):
                verified_archive.unlink(missing_ok=True)
        if tmp_extract_dir is not None and tmp_extract_dir.exists():
            with contextlib.suppress(Exception):
                _safe_rmtree_managed(tmp_extract_dir, root)
        if isinstance(exc, (BuiltinBrowserError, ValueError)):
            err_msg = str(exc) or "安装内置浏览器失败，请重试。"
        else:
            _LOGGER.exception("Unexpected error during built-in browser installation")
            err_msg = "安装内置浏览器时发生内部错误，请稍后重试。"
        _update_job(
            root,
            status="error",
            message=err_msg,
            error=err_msg,
            finished_at=_utc_now_iso(),
        )
    finally:
        with contextlib.suppress(Exception):
            lock.release()
        with _JOB_LOCK:
            if _ACTIVE_THREADS.get(key) is threading.current_thread():
                _ACTIVE_THREADS.pop(key, None)


def start_install(
    state_dir: str | Path | None,
    *,
    locale: str = DEFAULT_LOCALE,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Start a background installation of Firefox ESR (single concurrent job per state_dir)."""
    root = _root(state_dir)
    plat = detect_platform()
    eff_locale = _validate_locale(locale)
    key = _state_key(root)
    with _JOB_LOCK:
        existing = _ACTIVE_THREADS.get(key)
        if existing is not None and existing.is_alive():
            job = dict(_JOBS_BY_STATE.get(key) or _read_job_from_disk(root))
            return {
                "ok": True,
                "started": False,
                "already_running": True,
                "job": job,
                "message": "内置浏览器正在安装中，请等待当前任务完成。",
            }

        # Check cross-process lock availability quickly before spawning thread.
        if _is_install_lock_held(root):
            job = _read_job_from_disk(root)
            return {
                "ok": True,
                "started": False,
                "already_running": True,
                "job": job,
                "message": "已有另一个进程正在安装内置浏览器。",
            }

        now_iso = _utc_now_iso()
        initial_job = _idle_job()
        initial_job.update(
            {
                "status": "downloading",
                "platform": plat,
                "locale": eff_locale,
                "message": "正在准备下载内置浏览器…",
                "started_at": now_iso,
                "updated_at": now_iso,
            }
        )
        _JOBS_BY_STATE[key] = dict(initial_job)

        worker = threading.Thread(
            target=_install_worker,
            args=(root,),
            kwargs={"locale": eff_locale, "timeout": timeout},
            name=f"builtin-browser-install-{key[-8:]}",
            daemon=True,
        )
        _ACTIVE_THREADS[key] = worker
        worker.start()

    return {
        "ok": True,
        "started": True,
        "already_running": False,
        "job": initial_job,
        "message": "已开始在后台下载并安装内置浏览器。",
    }


def wait_for_install(state_dir: str | Path | None, timeout: float = 30.0) -> dict[str, Any]:
    """Wait for an active background install thread (helper for tests and CLI)."""
    root = _root(state_dir)
    key = _state_key(root)
    with _JOB_LOCK:
        worker = _ACTIVE_THREADS.get(key)
    if worker is not None:
        worker.join(timeout=timeout)
    return _get_job_snapshot(root)


def uninstall(state_dir: str | Path | None) -> dict[str, Any]:
    """Uninstall the built-in browser unless a builtin slot window or ESR process is currently running."""
    from cosmos_mcp.core import dot_account_pool

    root = _root(state_dir)
    key = _state_key(root)
    with _JOB_LOCK:
        worker = _ACTIVE_THREADS.get(key)
        if worker is not None and worker.is_alive():
            raise ValueError("内置浏览器正在安装中，请等待安装完成后再卸载。")

    lock = get_file_lock(_install_lock_path(root))
    try:
        lock.acquire(timeout=2.0)
    except TimeoutError as exc:
        raise ValueError("内置浏览器正在操作中，请稍后再试。") from exc

    try:
        with _JOB_LOCK:
            worker = _ACTIVE_THREADS.get(key)
            if worker is not None and worker.is_alive():
                raise ValueError("内置浏览器正在安装中，请等待安装完成后再卸载。")

        pool = dot_account_pool.get_pool_status(root)
        running_slots = [
            f"「{acc['label']}」（端口 {acc['debug_port']}）"
            for acc in pool.get("accounts") or []
            if acc.get("browser") == "builtin" and acc.get("window_running")
        ]
        if running_slots:
            joined = "、".join(running_slots)
            raise ValueError(f"有内置浏览器窗口正在运行（{joined}），请先关闭这些窗口后再卸载。")

        running_dirs = _find_running_esr_version_dirs(root)
        if running_dirs:
            raise ValueError("检测到内置浏览器进程仍在运行，请先关闭所有内置浏览器窗口后再卸载。")

        esr = _esr_dir(root)
        cur_json = _current_json_path(root)
        if cur_json.exists() or cur_json.is_symlink():
            with contextlib.suppress(OSError):
                cur_json.unlink(missing_ok=True)
        if esr.is_dir():
            for entry in list(esr.iterdir()):
                if entry.is_symlink():
                    continue
                try:
                    _safe_rmtree_managed(entry, root)
                except PermissionError as exc:
                    _LOGGER.warning("PermissionError removing %s during uninstall: %s", entry, exc)
                    raise ValueError(
                        "内置浏览器文件正被占用（可能有窗口仍在运行），请先关闭所有窗口后再卸载。"
                    ) from exc
        downloads = _downloads_dir(root)
        if downloads.is_dir():
            for entry in list(downloads.iterdir()):
                with contextlib.suppress(OSError):
                    if entry.is_symlink() or entry.is_file():
                        entry.unlink(missing_ok=True)
                    elif entry.is_dir():
                        _safe_rmtree_managed(entry, root)
        idle = _idle_job()
        with _JOB_LOCK:
            _JOBS_BY_STATE[key] = dict(idle)
        with contextlib.suppress(OSError):
            if _job_json_path(root).exists():
                atomic_write_json(_job_json_path(root), idle, mode_override=0o600)
        return {
            "ok": True,
            "uninstalled": True,
            "message": "已卸载内置浏览器。",
        }
    finally:
        lock.release()