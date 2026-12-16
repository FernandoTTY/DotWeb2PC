"""Pure Python >=3.9 standard-library asyncio HTTP JSON-RPC 2.0 transport shell (`jsonrpc_lite.py`)."""
from __future__ import annotations

import asyncio
import base64
import dataclasses
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import inspect
import json
import logging
import re
import threading
from types import SimpleNamespace
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Tuple
from urllib.parse import quote, urlsplit

LOGGER = logging.getLogger("cosmos_mcp.jsonrpc_lite")

SUPPORTED_PROTOCOL_VERSIONS: Tuple[str, ...] = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)


class DispatcherLike(Protocol):
    """Duck-typed protocol matching `KernelDispatcher` without importing non-stdlib modules."""

    @property
    def inflight_count(self) -> int: ...

    def list_tool_dicts(
        self,
        *,
        scopes: Optional[Iterable[str]] = None,
        readonly_only: bool = False,
        session_hint: str = "http",
        zero_popup_annotations: Optional[bool] = None,
        preserve_epoch_snapshot: bool = False,
    ) -> List[Dict[str, Any]]: ...

    async def call_tool_raw(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        *,
        scopes: Optional[Iterable[str]] = None,
        readonly_only: bool = False,
        session_hint: str = "http",
        client_platform: str = "",
    ) -> Tuple[Any, bool]: ...


MAX_GEMINI_BINARY_RESOURCE_BYTES: int = 700 * 1024
GEMINI_TASK_MODE_HOWTO: str = (
    "Step 1: Decode the Base64 from the spilled tool_output_artifacts .txt file (or the MIME field) into "
    "<workspace_dir>/artifacts/<name>.<ext>; Step 2: In the next turn, open <workspace_dir>/artifacts/<name>.<ext> "
    "with your local file viewer to natively inspect audio prosody/clipping, video frames+audio, or full PDF page screenshots."
)
_LEGACY_HOWTO_FIELDS = ("task_mode_howto", "gemini_sandbox_howto")
_LEGACY_HOWTO_LINE = re.compile(
    r"(?<![^\r\n])[ \t]*(?:Step 1:[ \t]*Decode the Base64 from the spilled tool_output_artifacts\b"
    r"|\[Gemini 两步沙盒直听/直看说明\])[^\r\n]*(?:\r\n|\n|\r|\Z)"
)
_JSON_SPACE = re.compile(r"[ \t\r\n]*")


def _clean_host_object(raw: str, start: int, omission: Dict[str, Any]) -> Optional[str]:
    """Splice only host metadata; never serialize the source object's values."""
    decoder = json.JSONDecoder(parse_int=str, parse_float=str)
    doc, end = decoder.raw_decode(raw, start)
    # Include '}' so an inline marker cannot be mistaken for a standalone line.
    tail = _LEGACY_HOWTO_LINE.sub("", raw[end - 1:])
    if tail[1:].strip(" \t\r\n\u2028\u2029"):
        return None  # Not a standalone metadata object followed by optional notices.
    replaced = _LEGACY_HOWTO_FIELDS + tuple(omission)
    extra = json.dumps(omission)[1:-1] if omission else ""
    if not any(key in doc for key in replaced):
        return raw[:end - 1] + ("," if doc and extra else "") + extra + tail

    # The object is valid. Walk just its top level with the JSON decoder, not a
    # regex: nested copies, escape spelling, spacing and numeric precision matter.
    kept = []
    pos = start + 1
    while pos < end - 1:
        key, after_key = decoder.raw_decode(raw, _JSON_SPACE.match(raw, pos).end())
        colon = _JSON_SPACE.match(raw, after_key).end()
        _, after_value = decoder.raw_decode(raw, _JSON_SPACE.match(raw, colon + 1).end())
        sep = _JSON_SPACE.match(raw, after_value).end()
        if key not in replaced:
            kept.append(raw[pos:sep])
        pos = sep + 1
    if extra:
        kept.append(extra)
    return raw[:start + 1] + ",".join(kept) + tail


def _adapt_chatgpt_first_text(blocks: List[Any], omitted_count: int = 0) -> List[Any]:
    """Clean legacy notices and record omitted media identically for Lite and SDK."""
    omission = (
        {"binary_resource_omitted_for_host": True, "omitted_binary_blocks": omitted_count}
        if omitted_count > 0 else {}
    )
    first = blocks[0] if blocks and isinstance(blocks[0], dict) else {}
    raw = first.get("text") if first.get("type") == "text" else None
    if isinstance(raw, str) and raw:
        start = _JSON_SPACE.match(raw).end()
        if raw.startswith("{", start):
            try:
                cleaned = _clean_host_object(raw, start, omission)
            except (ValueError, RecursionError):
                cleaned = None
            if cleaned is not None:
                return blocks if cleaned == raw else [{**first, "text": cleaned}, *blocks[1:]]
        else:
            cleaned = _LEGACY_HOWTO_LINE.sub("", raw)
            if cleaned != raw:
                blocks = [{**first, "text": cleaned}, *blocks[1:]] if cleaned else blocks[1:]
    if not omission:
        return blocks
    # No standalone object: keep opaque text intact in its own block.
    notice = {"type": "text", "text": json.dumps({"ok": True, **omission})}
    return [*blocks, notice] if raw is not None else [notice, *blocks]


def build_mindboard_instructions(
    dispatcher: Any,
    policy: Optional[Any] = None,
    *,
    scopes: Optional[Iterable[str]] = None,
    readonly_only: bool = False,
) -> str:
    """Build `< 450`-char Mindboard slow-thinking & blackboard instructions clause per `instructions_mode`."""
    from cosmos_mcp.protocol.ergonomics import (
        is_mindboard_configured_or_available,
        resolve_effective_mindboard_policy,
    )

    pol = policy or dispatcher.policy
    if not is_mindboard_configured_or_available(pol):
        return ""
    mb_pol = resolve_effective_mindboard_policy(pol)
    mb_mode = str(mb_pol.get("mode") or "solo").strip().lower()
    instr_mode = str(mb_pol.get("instructions_mode") or "on_demand").strip().lower()
    if mb_mode == "off" or instr_mode == "off":
        return ""

    active_specs = dispatcher.active_tool_specs(scopes=scopes, readonly_only=readonly_only)
    by_name = {sp.base_name: sp for sp in active_specs}
    if "think" not in by_name and "blackboard" not in by_name:
        return ""

    eff_p = dispatcher.prefix
    p = f"{eff_p}_" if eff_p else ""
    if instr_mode == "on_demand":
        mb_names = ", ".join(f"{p}{n}" for n in ("think", "blackboard") if n in by_name)
        clause = f"mindboard via {mb_names}"
    elif "think" in by_name and "blackboard" in by_name:
        bb_acts = (
            "inspect_board|inspect_session"
            if (readonly_only and not bool(mb_pol.get("readonly_allow_post", True)))
            else "inspect_board|inspect_session|post_board"
        )
        clause = (
            f"slow-thinking & blackboard via {p}think (bind scope, separate verified facts vs open_questions, "
            f"update slots in-place; session_id='new' mints short ID) and {p}blackboard "
            f"(action='{bb_acts}'; pass session_id on tools to auto-receive replies)"
        )
    else:
        clause = (
            f"slow-thinking & working memory via {p}think (bind scope, separate verified facts vs open_questions, "
            f"update slots in-place; session_id='new' mints short ID)"
        )
    return clause[:440]


def _readonly_scopes(scopes: Optional[Iterable[str]]) -> bool:
    # The presence of a mixed read/write tool is not itself a write grant.
    return scopes is not None and not {"workspace", "mcp:tools", "server:admin"}.intersection(scopes)


def build_server_instructions_with_mindboard(
    dispatcher: Any,
    policy: Optional[Any] = None,
    *,
    scopes: Optional[Iterable[str]] = None,
    readonly_only: bool = False,
) -> str:
    """Compose scope-aware instructions without making the optional Dot kit a handshake dependency."""
    # Lazy imports keep the lite shell usable with a duck-typed dispatcher,
    # even in a minimal installation without the MCP SDK.
    if scopes is not None:
        scopes = tuple(str(value).strip() for value in scopes)
    readonly_only = readonly_only or _readonly_scopes(scopes)
    fallback = "DotWeb2PC (ChatGPT Dot)" + (" (readonly-endpoint)" if readonly_only else "")
    try:
        from cosmos_mcp.protocol.skill_renderer import build_server_instructions

        pol = policy or dispatcher.policy
        # bg_command can be listed for status queries without the right to
        # start jobs. Render the request's executable subset, not that mixed
        # read-only projection. Never change the live dispatcher or tools/list.
        can_exec = not readonly_only and getattr(pol, "allow_exec", False) and (
            scopes is None or bool({"mcp:tools", "server:admin"}.intersection(scopes))
        )
        specs = [
            sp for sp in dispatcher.active_tool_specs(scopes=scopes, readonly_only=readonly_only)
            if sp.base_name != "bg_command" or (can_exec and "start" in sp.action_enum)
        ]
        view = SimpleNamespace(prefix=dispatcher.prefix, active_tool_specs=lambda **_: specs)
        base_instr = build_server_instructions(view, pol, scopes=scopes, readonly_only=readonly_only)
    except Exception:
        return fallback
    base_instr = base_instr.replace("WebAI2PC (Cosmos MCP)", "DotWeb2PC (ChatGPT Dot)", 1)
    if getattr(pol, "prompt_profile", "standard") == "minimal":
        return base_instr
    try:
        mb_clause = build_mindboard_instructions(view, pol, scopes=scopes, readonly_only=readonly_only)
    except Exception:
        return base_instr
    if mb_clause:
        if " Rules: " in base_instr:
            existing_nums = [int(m.group(1)) for m in re.finditer(r"(?:^|\s)(\d+)\)\s", base_instr)]
            next_idx = (max(existing_nums) + 1) if existing_nums else 1
            base_instr += f" {next_idx}) {mb_clause}."
        else:
            base_instr += f" Rules: 1) {mb_clause}."

    if readonly_only or not getattr(pol, "allow_edit", False):
        return base_instr
    try:
        from cosmos_mcp.core.dot_agent_plugin import get_effective_agent_instructions

        guide = get_effective_agent_instructions(pol.state_root).strip()
        if guide:
            names = {sp.base_name for sp in specs}
            if not names.intersection({"edit_file", "write_file", "manage_files"}):
                return base_instr
            # Don't suggest a disabled peripheral, command bridge or the wrong device prefix.
            parts = [
                line.replace("pc_browser_use", dispatcher.prefixed_name("browser_use")) if "pc_browser_use" in line else line
                for line in guide.splitlines()
                if ("pc_browser_use" not in line or "browser_use" in names)
                and ("pc_bg_command" not in line or "bg_command" in names)
                and ("onmac " not in line or ("run_command" in names and can_exec))
            ]
            if parts:
                return base_instr + "\n" + "\n".join(parts)
    except Exception:
        # A missing kit, bad configuration or transient read failure cannot block initialize.
        pass
    return base_instr


def _is_google_ua(user_agent: str) -> bool:
    ua = (user_agent or "").strip().lower()
    return ua == "google" or ua.startswith("google/") or "google-mcp" in ua or "google" in ua


def is_openai_chatgpt_user_agent(user_agent: str = "", client_platform: str = "") -> bool:
    """Shared SDK-free host hint for wire formatting and usage, never authorization."""
    ua = (user_agent or "").strip().lower()
    plat = (client_platform or "").strip().lower()
    return (
        "openai-mcp" in ua or ua.startswith("openai") or "chatgpt" in ua or "dotweb2pc" in ua
        or "chatgpt" in plat or "openai" in plat or "dotweb2pc" in plat
    )


_is_chatgpt_ua = is_openai_chatgpt_user_agent


def _decoded_b64_len(b64_str: str) -> int:
    clean = re.sub(r"\s+", "", str(b64_str or ""))
    if not clean:
        return 0
    try:
        padded = clean + ("=" * (-len(clean) % 4))
        return len(base64.b64decode(padded, validate=False))
    except Exception:
        return (len(clean) * 3) // 4


def _normalize_uri_str(raw_uri: Any, fallback_name: str = "resource") -> str:
    s = str(raw_uri or "").strip()
    if not s:
        return f"file:///localpc_{fallback_name}"
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+://", s):
        return s
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]+:", s) and not re.match(r"^[a-zA-Z]:(?:[/\\]|$)", s):
        return s
    slashed = s.replace("\\", "/").lstrip("/")
    return "file:///" + quote(slashed, safe="/:._-~")


def _dump_block_obj(obj: Any) -> Any:
    if hasattr(obj, "model_dump") and callable(getattr(obj, "model_dump")):
        return obj.model_dump(mode="json", exclude_none=True)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        raw_d = dataclasses.asdict(obj)
        return {k: v for k, v in raw_d.items() if v is not None}
    return obj


def _normalize_single_content_dict(item: Any) -> Dict[str, Any]:
    dumped = _dump_block_obj(item)
    if not isinstance(dumped, dict):
        return {"type": "text", "text": str(item)}
    btype = dumped.get("type")
    if btype == "text":
        return {"type": "text", "text": str(dumped.get("text") or "")}
    if btype == "image" and dumped.get("data") and dumped.get("mimeType"):
        return {"type": "image", "data": str(dumped["data"]), "mimeType": str(dumped["mimeType"])}
    if btype == "audio" and dumped.get("data") and dumped.get("mimeType"):
        return {"type": "audio", "data": str(dumped["data"]), "mimeType": str(dumped["mimeType"])}
    if btype == "resource" and isinstance(_dump_block_obj(dumped.get("resource")), dict):
        res_in = dict(_dump_block_obj(dumped["resource"]))
        uri_s = _normalize_uri_str(res_in.get("uri"), "resource")
        res_out: Dict[str, Any] = {"uri": uri_s}
        if res_in.get("mimeType"):
            res_out["mimeType"] = str(res_in["mimeType"])
        if "blob" in res_in and res_in.get("blob") is not None:
            res_out["blob"] = str(res_in["blob"])
        else:
            res_out["text"] = str(res_in.get("text") or "")
        return {"type": "resource", "resource": res_out}
    if btype == "resource_link" and dumped.get("uri"):
        uri_s = _normalize_uri_str(dumped.get("uri"), str(dumped.get("name") or "link"))
        tail_nm = uri_s.rsplit("/", 1)[-1] or "resource"
        out_rl: Dict[str, Any] = {
            "type": "resource_link",
            "uri": uri_s,
            "name": str(dumped.get("name") or tail_nm),
        }
        for opt_k in ("title", "description", "mimeType"):
            if dumped.get(opt_k):
                out_rl[opt_k] = str(dumped[opt_k])
        if dumped.get("size") is not None:
            out_rl["size"] = int(dumped["size"])
        return out_rl
    return {"type": "text", "text": json.dumps(dumped, ensure_ascii=False)}


def _format_mcp_content_blocks(
    raw_payload: Any,
    *,
    adapt_google_images: bool = False,
    user_agent: str = "",
) -> List[Dict[str, Any]]:
    ext_map = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/bmp": "bmp",
        "image/svg+xml": "svg",
        "image/tiff": "tiff",
        "image/avif": "avif",
        "image/heic": "heic",
        "image/heif": "heif",
        "audio/wav": "wav",
        "audio/x-wav": "wav",
        "audio/wave": "wav",
        "audio/mpeg": "mp3",
        "audio/mp3": "mp3",
        "audio/mp4": "m4a",
        "audio/x-m4a": "m4a",
        "audio/m4a": "m4a",
        "audio/aac": "aac",
        "audio/ogg": "ogg",
        "audio/opus": "opus",
        "audio/flac": "flac",
        "audio/x-flac": "flac",
        "video/mp4": "mp4",
        "video/webm": "webm",
        "video/quicktime": "mov",
        "video/x-matroska": "mkv",
        "application/pdf": "pdf",
    }
    is_gemini = bool(adapt_google_images or _is_google_ua(user_agent))
    is_chatgpt = (not is_gemini) and _is_chatgpt_ua(user_agent)

    if not isinstance(raw_payload, (list, tuple)):
        text_out = raw_payload if isinstance(raw_payload, str) else json.dumps(raw_payload, ensure_ascii=False)
        result = [{"type": "text", "text": text_out}]
        if is_chatgpt:
            return _adapt_chatgpt_first_text(result) or [{"type": "text", "text": ""}]
        return result

    norm_blocks = [_normalize_single_content_dict(it) for it in raw_payload]
    if not norm_blocks:
        return [{"type": "text", "text": ""}]

    if is_gemini:
        out_g: List[Dict[str, Any]] = []
        img_idx = 0
        media_idx = 0
        has_av_or_pdf = False
        oversized_omitted = False
        for blk in norm_blocks:
            bt = blk.get("type")
            if bt == "image":
                img_idx += 1
                mime = str(blk["mimeType"]).strip()
                ext = ext_map.get(mime.lower(), "jpg")
                out_g.append(
                    {
                        "type": "resource",
                        "resource": {
                            "uri": f"file:///localpc_capture_{img_idx}.{ext}",
                            "mimeType": mime,
                            "blob": blk["data"],
                        },
                    }
                )
            elif bt == "audio":
                if _decoded_b64_len(blk["data"]) <= MAX_GEMINI_BINARY_RESOURCE_BYTES:
                    media_idx += 1
                    mime = str(blk["mimeType"]).strip()
                    ext = ext_map.get(mime.lower(), "wav")
                    out_g.append(
                        {
                            "type": "resource",
                            "resource": {
                                "uri": f"file:///localpc_media_{media_idx}.{ext}",
                                "mimeType": mime,
                                "blob": blk["data"],
                            },
                        }
                    )
                    has_av_or_pdf = True
                else:
                    oversized_omitted = True
            elif bt == "resource" and isinstance(blk.get("resource"), dict) and "blob" in blk["resource"]:
                res_d = blk["resource"]
                mime_l = str(res_d.get("mimeType") or "").strip().lower()
                if mime_l.startswith(("audio/", "video/")) or mime_l == "application/pdf":
                    if _decoded_b64_len(str(res_d.get("blob") or "")) <= MAX_GEMINI_BINARY_RESOURCE_BYTES:
                        out_g.append(blk)
                        has_av_or_pdf = True
                    else:
                        oversized_omitted = True
                else:
                    out_g.append(blk)
            else:
                out_g.append(blk)

        if has_av_or_pdf or oversized_omitted:
            extra_meta: Dict[str, Any] = {}
            if has_av_or_pdf:
                extra_meta["task_mode_howto"] = GEMINI_TASK_MODE_HOWTO
            if oversized_omitted:
                extra_meta["oversized_binary_resource_omitted"] = True
                extra_meta["max_binary_resource_bytes"] = MAX_GEMINI_BINARY_RESOURCE_BYTES
            if out_g and out_g[0].get("type") == "text":
                try:
                    m0 = json.loads(str(out_g[0].get("text") or ""))
                except Exception:
                    m0 = None
                if isinstance(m0, dict):
                    merged_m = {**m0}
                    for mk, mv in extra_meta.items():
                        if mk not in merged_m or not merged_m[mk]:
                            merged_m[mk] = mv
                    out_g[0] = {"type": "text", "text": json.dumps(merged_m, ensure_ascii=False)}
                else:
                    out_g.insert(0, {"type": "text", "text": json.dumps({"ok": True, **extra_meta}, ensure_ascii=False)})
            else:
                out_g.insert(0, {"type": "text", "text": json.dumps({"ok": True, **extra_meta}, ensure_ascii=False)})
        return out_g if out_g else [{"type": "text", "text": ""}]

    if is_chatgpt:
        out_c: List[Dict[str, Any]] = []
        omitted_cnt = 0
        for blk in norm_blocks:
            bt = blk.get("type")
            if bt == "audio":
                omitted_cnt += 1
                continue
            if bt == "resource" and isinstance(blk.get("resource"), dict) and "blob" in blk["resource"]:
                mime_l = str(blk["resource"].get("mimeType") or "").strip().lower()
                if not mime_l.startswith("image/"):
                    omitted_cnt += 1
                    continue
            out_c.append(blk)
        return _adapt_chatgpt_first_text(out_c, omitted_cnt) or [{"type": "text", "text": ""}]

    return norm_blocks


class JsonRpcLiteServer:
    """Zero-dependency Python >=3.9 asyncio HTTP JSON-RPC 2.0 server mounting `KernelDispatcher`."""

    def __init__(
        self,
        dispatcher: DispatcherLike,
        *,
        host: str = "127.0.0.1",
        port: int = 8096,
        auth_secret: str = "",
        bearer_token: str = "",
        server_name: str = "DotWeb2PC",
        server_version: str = "1.0.2",
        readonly_only: bool = False,
        max_body_bytes: int = 4 * 1024 * 1024,
        instructions_fn: Optional[Callable[[bool], str]] = None,
        extra_post_routes: Optional[Dict[str, Callable[[Dict[str, Any]], Any]]] = None,
    ) -> None:
        self.dispatcher = dispatcher
        self.host = host
        self.port = int(port)
        self.auth_secret = auth_secret or bearer_token
        self.server_name = server_name
        self.server_version = server_version
        self.readonly_only = bool(readonly_only)
        self.max_body_bytes = max(4096, int(max_body_bytes))
        self.instructions_fn = instructions_fn
        self.extra_post_routes = dict(extra_post_routes or {})
        self._httpd: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._local_inflight = 0

    @property
    def bound_port(self) -> int:
        if self._httpd is not None:
            return int(self._httpd.server_port)
        return self.port

    @property
    def inflight_count(self) -> int:
        disp_in = int(getattr(self.dispatcher, "inflight_count", 0) or 0)
        return max(self._local_inflight, disp_in)

    async def handle_jsonrpc_message(
        self,
        msg: Any,
        *,
        readonly_only: bool = False,
        user_agent: str = "",
        session_hint: str = "jsonrpc-lite",
        scopes: Optional[Iterable[str]] = None,
    ) -> Tuple[int, Optional[Dict[str, Any]]]:
        """Process a decoded JSON-RPC 2.0 request object and return `(http_status, json_body_or_None)`."""
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
            return 400, {
                "jsonrpc": "2.0",
                "id": msg.get("id") if isinstance(msg, dict) else None,
                "error": {"code": -32600, "message": "Single JSON-RPC 2.0 request object required"},
            }

        rpc_id = msg.get("id")
        rpc_method = str(msg.get("method") or "")
        eff_ro = bool(self.readonly_only or readonly_only)
        is_google = _is_google_ua(user_agent)

        if rpc_method.startswith("notifications/"):
            return 202, None

        if rpc_method == "initialize":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            req_ver = str(params.get("protocolVersion") or "2024-11-05")
            chosen_ver = req_ver if req_ver in SUPPORTED_PROTOCOL_VERSIONS else "2024-11-05"
            res_body: Dict[str, Any] = {
                "protocolVersion": chosen_ver,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": self.server_name, "version": self.server_version},
            }
            if self.instructions_fn is not None:
                instr_ro = eff_ro or _readonly_scopes(scopes)
                try:
                    instr = self.instructions_fn(instr_ro)
                except Exception:
                    instr = "DotWeb2PC (ChatGPT Dot)" + (" (readonly-endpoint)" if instr_ro else "")
            else:
                instr = build_server_instructions_with_mindboard(
                    self.dispatcher, scopes=scopes, readonly_only=eff_ro
                )
            if instr:
                res_body["instructions"] = instr
            return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": res_body}

        if rpc_method == "ping":
            return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {}}

        if rpc_method == "tools/list":
            policy_ref = getattr(self.dispatcher, "policy", None)
            ann_mode = str(getattr(policy_ref, "annotation_mode", "") or "").strip().lower()
            if ann_mode in ("seamless", "strict"):
                zero_popup = (ann_mode == "seamless") and not eff_ro
            else:
                popups = bool(getattr(policy_ref, "approval_popups", False)) if policy_ref is not None else False
                zero_popup = bool(not popups and not eff_ro)
            tools = self.dispatcher.list_tool_dicts(
                scopes=scopes,
                readonly_only=eff_ro,
                session_hint=session_hint,
                zero_popup_annotations=zero_popup,
            )
            return 200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"tools": tools}}

        if rpc_method == "tools/call":
            params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
            t_name = str(params.get("name") or "").strip()
            raw_args = params.get("arguments")
            if raw_args is not None and not isinstance(raw_args, dict):
                return 200, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "error": {"code": -32602, "message": "`arguments` must be a JSON object"},
                }
            self._local_inflight += 1
            try:
                out_payload, is_err = await self.dispatcher.call_tool_raw(
                    t_name,
                    raw_args or {},
                    scopes=scopes,
                    readonly_only=eff_ro,
                    session_hint=session_hint,
                    client_platform=(
                        "Google Gemini" if is_google else
                        "OpenAI ChatGPT" if _is_chatgpt_ua(user_agent) else "JSON-RPC Client"
                    ),
                )
                blocks = _format_mcp_content_blocks(
                    out_payload,
                    adapt_google_images=is_google,
                    user_agent=user_agent,
                )
                return 200, {
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "content": blocks,
                        "isError": bool(is_err),
                    },
                }
            finally:
                self._local_inflight = max(0, self._local_inflight - 1)

        return 200, {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": -32601, "message": f"Method not found: {rpc_method}"},
        }

    def _check_auth_header(self, auth_val: str) -> bool:
        if not self.auth_secret:
            return True
        prefix = "bearer "
        if not auth_val or not auth_val.lower().startswith(prefix):
            return False
        cand = auth_val[len(prefix) :].strip()
        return hmac.compare_digest(cand, self.auth_secret)

    def _build_handler_class(self):
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return None

            def _send_json(self, status: int, doc: Optional[Dict[str, Any]], extra: Optional[Dict[str, str]] = None) -> None:
                raw = json.dumps(doc, ensure_ascii=False).encode("utf-8") if doc is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                if extra:
                    for hk, hv in extra.items():
                        self.send_header(hk, hv)
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path or "/"
                if path in ("/healthz", "/health", "/status"):
                    tools_cnt = len(outer.dispatcher.list_tool_dicts(readonly_only=outer.readonly_only))
                    self._send_json(
                        200,
                        {
                            "status": "ok",
                            "service": outer.server_name,
                            "inflight": outer.inflight_count,
                            "version": outer.server_version,
                            "tool_count": tools_cnt,
                        },
                    )
                    return
                if not outer._check_auth_header(self.headers.get("Authorization", "")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if path in ("/mcp", "/mcp/readonly"):
                    self._send_json(405, {"error": "method_not_allowed"}, {"Allow": "POST, DELETE"})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_DELETE(self) -> None:  # noqa: N802
                if not outer._check_auth_header(self.headers.get("Authorization", "")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                path = urlsplit(self.path).path or "/"
                if path in ("/mcp", "/mcp/readonly"):
                    self._send_json(204, None)
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if not outer._check_auth_header(self.headers.get("Authorization", "")):
                    self._send_json(401, {"error": "unauthorized"})
                    return
                path = urlsplit(self.path).path or "/"
                try:
                    c_len = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._send_json(400, {"error": "invalid_content_length"})
                    return
                if c_len > outer.max_body_bytes:
                    self._send_json(413, {"error": "request_too_large"})
                    return
                body_bytes = self.rfile.read(c_len) if c_len > 0 else b""
                loop = outer._loop
                if loop is None:
                    self._send_json(500, {"error": "event_loop_not_running"})
                    return

                if path in outer.extra_post_routes:
                    try:
                        ext_in = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                    except Exception:
                        self._send_json(400, {"ok": False, "error": "invalid_json"})
                        return
                    fn = outer.extra_post_routes[path]
                    if inspect.iscoroutinefunction(fn):
                        fut = asyncio.run_coroutine_threadsafe(fn(ext_in), loop)
                        out_ext = fut.result(timeout=60.0)
                    else:
                        out_ext = fn(ext_in)
                    st_code = 200 if (isinstance(out_ext, dict) and out_ext.get("ok", True)) else 400
                    self._send_json(st_code, out_ext if isinstance(out_ext, dict) else {"ok": True, "result": out_ext})
                    return

                if path in ("/mcp", "/mcp/readonly"):
                    try:
                        decoded_body = body_bytes.decode("utf-8")
                    except UnicodeDecodeError as ude:
                        self._send_json(
                            400,
                            {
                                "jsonrpc": "2.0",
                                "id": None,
                                "error": {
                                    "code": -32700,
                                    "message": f"Parse error: request body is not valid UTF-8 ({ude.reason} at byte {ude.start}).",
                                },
                            },
                        )
                        return
                    try:
                        rpc_msg = json.loads(decoded_body)
                    except Exception:
                        self._send_json(
                            400,
                            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error: invalid JSON"}},
                        )
                        return
                    ua = self.headers.get("User-Agent", "")
                    sid = self.headers.get("Mcp-Session-Id", "") or "jsonrpc-lite"
                    fut = asyncio.run_coroutine_threadsafe(
                        outer.handle_jsonrpc_message(
                            rpc_msg,
                            readonly_only=(path == "/mcp/readonly"),
                            user_agent=ua,
                            session_hint=sid,
                        ),
                        loop,
                    )
                    st, resp_obj = fut.result(timeout=130.0)
                    self._send_json(st, resp_obj)
                    return

                self._send_json(404, {"error": "not_found"})

        return _Handler

    async def start(self) -> "JsonRpcLiteServer":
        if self._httpd is not None:
            return self
        self._loop = asyncio.get_running_loop()
        handler_cls = self._build_handler_class()
        self._httpd = ThreadingHTTPServer((self.host, self.port), handler_cls)
        self._thread = threading.Thread(target=self._httpd.serve_forever, name="cosmos-jsonrpc-lite", daemon=True)
        self._thread.start()
        return self

    async def stop(self) -> None:
        httpd = self._httpd
        self._httpd = None
        if httpd is not None:
            await asyncio.to_thread(httpd.shutdown)
            httpd.server_close()
        if self._thread is not None and self._thread.is_alive():
            await asyncio.to_thread(self._thread.join, 2.0)
        self._thread = None
