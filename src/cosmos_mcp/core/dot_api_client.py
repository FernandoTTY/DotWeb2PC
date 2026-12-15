"""Direct ChatGPT / Dot HTTP API client (Python stdlib only, zero third-party deps).

Implements JWT decoding, flexible session/cookie credential parsing, sensitive
data redaction, session token refresh, Dot discovery, and room messaging.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
import re
import ssl
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen
import uuid

BASE_ORIGIN = "https://chatgpt.com"
SESSION_URL = f"{BASE_ORIGIN}/api/auth/session"
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/158.0.0.0 Safari/537.36"
)

_BEARER_RE = re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_COOKIE_HDR_RE = re.compile(r"\b((?:set-)?cookie\s*[:=]\s*)[^\r\n]+", re.IGNORECASE)

_STRUCTURED_CRED_KEYS = frozenset(
    {
        "accesstoken",
        "access_token",
        "cookies",
        "cookieheader",
        "cookie_header",
        "account",
        "accountid",
        "account_id",
        "chatgpt_account_id",
        "roomid",
        "room_id",
        "user",
        "email",
        "expires",
        "expiresat",
        "expires_at",
    }
)


def redact_sensitive(text: str) -> str:
    """Redact Bearer tokens, JWT strings, and Cookie headers from text."""
    raw = str(text if text is not None else "")
    if not raw:
        return ""
    out = _BEARER_RE.sub("Bearer [REDACTED]", raw)
    out = _JWT_RE.sub("[REDACTED_JWT]", out)
    out = _COOKIE_HDR_RE.sub(r"\1[REDACTED]", out)
    return out


class DotApiError(RuntimeError):
    """Structured error raised by direct ChatGPT / Dot API calls."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "HTTP_ERROR",
        status: int | None = None,
        retry_after_ms: int | None = None,
    ) -> None:
        safe_msg = redact_sensitive(message)
        super().__init__(safe_msg)
        self.code = str(code or "HTTP_ERROR")
        self.status = int(status) if status is not None else None
        self.retry_after_ms = int(retry_after_ms) if retry_after_ms is not None else None


def _iso_from_unix(ts: int | float | None) -> str | None:
    if ts is None or isinstance(ts, bool):
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).isoformat()
    except (ValueError, OSError, OverflowError):
        return None


def _normalize_iso_timestamp(value: Any) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return _iso_from_unix(value)
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def decode_jwt_payload(jwt_str: str) -> dict[str, Any] | None:
    """Decode a JWT's payload via base64url and extract standard OpenAI claims."""
    if not isinstance(jwt_str, str):
        return None
    token = jwt_str.strip()
    if not token:
        return None
    parts = token.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    payload_b64 = parts[1].strip()
    padded = payload_b64 + ("=" * (-len(payload_b64) % 4))
    try:
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None

    raw_exp = payload.get("exp")
    exp_val: int | float | None = (
        raw_exp if isinstance(raw_exp, (int, float)) and not isinstance(raw_exp, bool) else None
    )

    auth_claim = payload.get("https://api.openai.com/auth")
    auth_acct = (
        str(auth_claim.get("chatgpt_account_id") or "").strip()
        if isinstance(auth_claim, dict)
        else ""
    )
    top_acct = str(payload.get("chatgpt_account_id") or "").strip()
    chatgpt_account_id = auth_acct or top_acct or None

    profile_claim = payload.get("https://api.openai.com/profile")
    profile_email = (
        str(profile_claim.get("email") or "").strip()
        if isinstance(profile_claim, dict)
        else ""
    )
    top_email = str(payload.get("email") or "").strip()
    email = profile_email or top_email or None

    result = dict(payload)
    result["exp"] = exp_val
    result["chatgpt_account_id"] = chatgpt_account_id
    result["email"] = email
    return result


def _normalize_cookie_string(text: str) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r"^cookie\s*:\s*", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[\r\n]+", "; ", s)
    s = re.sub(r";\s*;", ";", s)
    s = re.sub(r"^;\s*|;\s*$", "", s)
    return s.strip()


def _cookies_list_to_header(items: list[Any]) -> str:
    pairs: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        val = item.get("value")
        val_str = str(val).strip() if val is not None else ""
        if name and val_str != "":
            pairs[name] = val_str
    return "; ".join(f"{k}={v}" for k, v in pairs.items())


def _cookies_dict_to_header(mapping: dict[str, Any]) -> str:
    pairs: list[str] = []
    for k, v in mapping.items():
        name = str(k or "").strip()
        val_str = str(v).strip() if v is not None else ""
        if name and val_str != "":
            pairs.append(f"{name}={val_str}")
    return "; ".join(pairs)


def _extract_cookie_value(cookie_header: str, target_name: str) -> str:
    if not cookie_header:
        return ""
    for part in cookie_header.split(";"):
        if "=" not in part:
            continue
        name, val = part.split("=", 1)
        if name.strip() == target_name:
            return val.strip()
    return ""


def _parse_cookies_field(value: Any) -> str:
    if isinstance(value, str):
        return _normalize_cookie_string(value)
    if isinstance(value, list):
        return _cookies_list_to_header(value)
    if isinstance(value, dict):
        return _cookies_dict_to_header(value)
    return ""


def parse_session_credential_input(raw_text: str | dict[str, Any] | list[Any]) -> dict[str, Any]:
    """Parse ChatGPT session JSON, bare JWT, Cookie list/dict/header, or mixed objects.

    Returns normalized dict:
    `{access_token, cookies, chatgpt_account_id, room_id, email, expires_at}`.
    """
    empty: dict[str, Any] = {
        "access_token": "",
        "cookies": "",
        "chatgpt_account_id": "",
        "room_id": "",
        "email": "",
        "expires_at": None,
    }
    if raw_text is None:
        return empty

    parsed: Any = None
    if isinstance(raw_text, str):
        trimmed = raw_text.strip()
        if not trimmed:
            return empty

        # 1. Bare JWT (optionally prefixed with "Bearer ").
        jwt_cand = re.sub(r"^bearer\s+", "", trimmed, flags=re.IGNORECASE).strip()
        if jwt_cand.startswith("eyJ") and decode_jwt_payload(jwt_cand) is not None:
            payload = decode_jwt_payload(jwt_cand) or {}
            return {
                "access_token": jwt_cand,
                "cookies": "",
                "chatgpt_account_id": str(payload.get("chatgpt_account_id") or "").strip(),
                "room_id": "",
                "email": str(payload.get("email") or "").strip(),
                "expires_at": _iso_from_unix(payload.get("exp")),
            }

        # 2. JSON string (object or array).
        if trimmed.startswith(("{", "[")):
            try:
                parsed = json.loads(trimmed)
            except ValueError:
                parsed = None

        # 2b. Embedded JSON object inside browser copy-paste (e.g. Chrome
        # "Pretty-print\n{...}" / "美化打印\n{...}" or Markdown code fences).
        if parsed is None and "{" in trimmed:
            decoder = json.JSONDecoder()
            fallback_obj: dict[str, Any] | None = None
            search_pos = 0
            for _ in range(8):
                brace_idx = trimmed.find("{", search_pos)
                if brace_idx < 0:
                    break
                try:
                    cand_obj, _ = decoder.raw_decode(trimmed, brace_idx)
                except ValueError:
                    search_pos = brace_idx + 1
                    continue
                if isinstance(cand_obj, dict):
                    cand_keys = {str(k).strip().lower() for k in cand_obj.keys()}
                    if cand_keys & _STRUCTURED_CRED_KEYS:
                        parsed = cand_obj
                        break
                    if fallback_obj is None:
                        fallback_obj = cand_obj
                search_pos = brace_idx + 1
            if parsed is None and fallback_obj is not None:
                parsed = fallback_obj

        # 2c. Embedded JWT / accessToken inside noisy or truncated session text.
        if parsed is None:
            jwt_candidates: list[str] = []
            for m in re.finditer(
                r'"access_?token"\s*:\s*"([^"]+)"', trimmed, flags=re.IGNORECASE
            ):
                jwt_candidates.append(m.group(1).strip())
            for m in _JWT_RE.finditer(trimmed):
                tok = m.group(0).strip()
                if tok not in jwt_candidates:
                    jwt_candidates.append(tok)
            for cand in jwt_candidates:
                payload = decode_jwt_payload(cand)
                if payload is not None:
                    return {
                        "access_token": cand,
                        "cookies": "",
                        "chatgpt_account_id": str(payload.get("chatgpt_account_id") or "").strip(),
                        "room_id": "",
                        "email": str(payload.get("email") or "").strip(),
                        "expires_at": _iso_from_unix(payload.get("exp")),
                    }

        # 3. Bare Cookie header string (must contain at least one name=value pair).
        if parsed is None:
            cookie_header = _normalize_cookie_string(trimmed)
            has_kv = any(
                "=" in part and bool(part.split("=", 1)[0].strip()) and bool(part.split("=", 1)[1].strip())
                for part in cookie_header.split(";")
            )
            if not has_kv:
                return empty
            return {
                "access_token": "",
                "cookies": cookie_header,
                "chatgpt_account_id": _extract_cookie_value(cookie_header, "_account"),
                "room_id": "",
                "email": "",
                "expires_at": None,
            }
    elif isinstance(raw_text, (dict, list)):
        parsed = raw_text
    else:
        return empty

    if isinstance(parsed, list):
        cookie_header = _cookies_list_to_header(parsed)
        return {
            "access_token": "",
            "cookies": cookie_header,
            "chatgpt_account_id": _extract_cookie_value(cookie_header, "_account"),
            "room_id": "",
            "email": "",
            "expires_at": None,
        }

    if isinstance(parsed, dict):
        lowered_keys = {str(k).strip().lower() for k in parsed.keys()}
        if not (lowered_keys & _STRUCTURED_CRED_KEYS):
            # Treat flat key-value mapping as a Cookie dict.
            cookie_header = _cookies_dict_to_header(parsed)
            return {
                "access_token": "",
                "cookies": cookie_header,
                "chatgpt_account_id": _extract_cookie_value(cookie_header, "_account"),
                "room_id": "",
                "email": "",
                "expires_at": None,
            }

        access_token = str(
            parsed.get("accessToken") or parsed.get("access_token") or ""
        ).strip()
        if access_token.lower().startswith("bearer "):
            access_token = access_token[7:].strip()

        cookies = ""
        for key in ("cookieHeader", "cookie_header", "cookies"):
            if key in parsed and parsed[key]:
                cookies = _parse_cookies_field(parsed[key])
                if cookies:
                    break

        jwt_payload = decode_jwt_payload(access_token) if access_token else None

        account_obj = parsed.get("account")
        acct_from_obj = (
            str(account_obj.get("id") or "").strip()
            if isinstance(account_obj, dict)
            else ""
        )
        chatgpt_account_id = (
            str(
                parsed.get("chatgpt_account_id")
                or parsed.get("account_id")
                or parsed.get("accountId")
                or acct_from_obj
                or ""
            ).strip()
            or (str(jwt_payload.get("chatgpt_account_id") or "").strip() if jwt_payload else "")
            or _extract_cookie_value(cookies, "_account")
        )

        room_id = str(parsed.get("room_id") or parsed.get("roomId") or "").strip()

        user_obj = parsed.get("user")
        user_email = (
            str(user_obj.get("email") or "").strip()
            if isinstance(user_obj, dict)
            else ""
        )
        email = (
            str(parsed.get("email") or user_email or "").strip()
            or (str(jwt_payload.get("email") or "").strip() if jwt_payload else "")
        )

        expires_at = (
            (_iso_from_unix(jwt_payload.get("exp")) if jwt_payload else None)
            or _normalize_iso_timestamp(parsed.get("expires_at"))
            or _normalize_iso_timestamp(parsed.get("expiresAt"))
            or _normalize_iso_timestamp(parsed.get("expires"))
        )

        return {
            "access_token": access_token,
            "cookies": cookies,
            "chatgpt_account_id": chatgpt_account_id,
            "room_id": room_id,
            "email": email,
            "expires_at": expires_at,
        }

    return empty


def build_auth_headers(
    access_token: str,
    chatgpt_account_id: str | None = None,
) -> dict[str, str]:
    """Build standard ChatGPT backend-api authorization headers."""
    tok = str(access_token or "").strip()
    headers = {
        "Authorization": f"Bearer {tok}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
        "oai-language": "en-US",
    }
    acct = str(chatgpt_account_id or "").strip()
    if acct:
        headers["chatgpt-account-id"] = acct
    return headers


def _parse_retry_after_ms(header_value: str | None) -> int | None:
    if not header_value:
        return None
    raw = str(header_value).strip()
    if not raw:
        return None
    try:
        secs = float(raw)
        if secs >= 0:
            return int(round(secs * 1000))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta_ms = int(round((dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds() * 1000))
        return max(0, delta_ms)
    except Exception:
        return None


def _make_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    if hasattr(ssl, "TLSVersion"):
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _http_json_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str],
    body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    data_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = Request(url, data=data_bytes, headers=headers, method=method)
    ctx = _make_ssl_context()
    try:
        with urlopen(req, timeout=timeout, context=ctx) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw_bytes = resp.read()
    except HTTPError as exc:
        status = int(getattr(exc, "code", 0) or 0)
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        snippet = redact_sensitive(err_body).strip()[:300]
        retry_after_ms: int | None = None
        if status == 401:
            code = "AUTH_EXPIRED"
        elif status == 403:
            code = "CF_CHALLENGE"
        elif status == 429:
            code = "RATE_LIMITED"
            hdrs = getattr(exc, "headers", None)
            retry_val = hdrs.get("Retry-After") if hdrs is not None else None
            retry_after_ms = _parse_retry_after_ms(retry_val)
        else:
            code = "HTTP_ERROR"
        msg = f"ChatGPT API HTTP {status} on {url}"
        if snippet:
            msg += f": {snippet}"
        raise DotApiError(msg, code=code, status=status, retry_after_ms=retry_after_ms) from None
    except (URLError, TimeoutError, OSError) as exc:
        raise DotApiError(
            f"Network error contacting {url}: {exc}",
            code="NETWORK_ERROR",
            status=None,
        ) from None

    if status == 204 or not raw_bytes:
        return status, None
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return status, None
    try:
        return status, json.loads(text)
    except ValueError:
        return status, text


def refresh_session_token(cookies: str, timeout: float = 15.0) -> dict[str, Any]:
    """Refresh ChatGPT access_token by GETting /api/auth/session with Cookies."""
    cookie_header = _normalize_cookie_string(cookies)
    if not cookie_header:
        raise DotApiError(
            "No cookies available to refresh ChatGPT session.",
            code="AUTH_EXPIRED",
            status=401,
        )
    headers = {
        "Cookie": cookie_header,
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json",
        "oai-language": "en-US",
    }
    status, data = _http_json_request(
        SESSION_URL,
        method="GET",
        headers=headers,
        timeout=timeout,
    )
    if not isinstance(data, dict):
        raise DotApiError(
            "Session response was not valid JSON; cookies may be expired.",
            code="AUTH_EXPIRED",
            status=status,
        )
    access_token = str(data.get("accessToken") or "").strip()
    if not access_token:
        raise DotApiError(
            "Session response did not include an accessToken; cookies may be expired.",
            code="AUTH_EXPIRED",
            status=status,
        )

    jwt_payload = decode_jwt_payload(access_token) or {}
    account_obj = data.get("account")
    acct_from_session = (
        str(account_obj.get("id") or "").strip()
        if isinstance(account_obj, dict)
        else ""
    )
    chatgpt_account_id = (
        acct_from_session
        or str(jwt_payload.get("chatgpt_account_id") or "").strip()
        or _extract_cookie_value(cookie_header, "_account")
    )
    user_obj = data.get("user")
    user_email = (
        str(user_obj.get("email") or "").strip()
        if isinstance(user_obj, dict)
        else ""
    )
    email = user_email or str(jwt_payload.get("email") or "").strip()
    expires_at = _iso_from_unix(jwt_payload.get("exp")) or _normalize_iso_timestamp(data.get("expires"))

    return {
        "access_token": access_token,
        "chatgpt_account_id": chatgpt_account_id,
        "email": email,
        "expires_at": expires_at,
    }


def list_dots(
    access_token: str,
    chatgpt_account_id: str | None = None,
    limit: int = 20,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """List Dot instances for the account via GET /backend-api/tbo."""
    url = f"{BASE_ORIGIN}/backend-api/tbo?limit={int(limit)}&include_room_preview=false"
    headers = build_auth_headers(access_token, chatgpt_account_id=chatgpt_account_id)
    _, data = _http_json_request(url, method="GET", headers=headers, timeout=timeout)
    items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else []
    result: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        result.append(
            {
                "dot_id": item.get("id"),
                "name": item.get("display_name") or item.get("name") or "",
                "room_id": item.get("messaging_room_id") or None,
                "status": item.get("status") or None,
                "active_root_thread_id": item.get("active_root_thread_id") or None,
                "is_primary": bool(item.get("is_primary")),
            }
        )
    return result


def pick_default_dot(dots: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Pick the best Dot with a room_id: active first, then is_primary, then first."""
    with_room = [
        d
        for d in (dots or [])
        if isinstance(d, dict) and isinstance(d.get("room_id"), str) and d["room_id"].strip()
    ]
    if not with_room:
        return None
    for d in with_room:
        if str(d.get("status") or "").strip().lower() == "active":
            return d
    for d in with_room:
        if bool(d.get("is_primary")):
            return d
    return with_room[0]


def get_room_messages(
    room_id: str,
    access_token: str,
    chatgpt_account_id: str | None = None,
    limit: int = 32,
    timeout: float = 15.0,
) -> list[dict[str, Any]]:
    """Fetch recent messages from a Dot messaging room."""
    encoded_room = quote(str(room_id or "").strip(), safe="")
    req_limit = max(1, min(int(limit), 32))
    url = f"{BASE_ORIGIN}/backend-api/messaging/rooms/{encoded_room}/messages?limit={req_limit}"
    headers = build_auth_headers(access_token, chatgpt_account_id=chatgpt_account_id)
    _, data = _http_json_request(url, method="GET", headers=headers, timeout=timeout)
    items = data.get("items") if isinstance(data, dict) and isinstance(data.get("items"), list) else []
    result: list[dict[str, Any]] = []
    for m in items:
        if not isinstance(m, dict):
            continue
        content = m.get("content") if isinstance(m.get("content"), dict) else {}
        attachments = content.get("attachments") if isinstance(content.get("attachments"), list) else []
        result.append(
            {
                "id": m.get("id"),
                "created_at": m.get("created_at"),
                "is_dot": str(m.get("account_user_id") or "").startswith("calpico-member-"),
                "text": content.get("text") or "",
                "attachments": list(attachments),
                "meta": m.get("message_metadata"),
                "request_id": m.get("request_id"),
            }
        )
    return result


def send_room_message(
    room_id: str,
    text: str,
    access_token: str,
    chatgpt_account_id: str | None = None,
    request_id: str | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    """Send a message to a Dot messaging room."""
    clean_room = str(room_id or "").strip()
    encoded_room = quote(clean_room, safe="")
    url = f"{BASE_ORIGIN}/backend-api/messaging/rooms/{encoded_room}/messages"
    req_id = str(request_id or "").strip() or str(uuid.uuid4())
    local_offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    timezone_offset_min = -int(local_offset.total_seconds() // 60)

    headers = build_auth_headers(access_token, chatgpt_account_id=chatgpt_account_id)
    payload = {
        "content": {"text": str(text)},
        "request_id": req_id,
        "idempotency_token": req_id,
        "timezone_offset_min": timezone_offset_min,
    }
    _, data = _http_json_request(
        url,
        method="POST",
        headers=headers,
        body=payload,
        timeout=timeout,
    )
    msg = (
        data.get("message")
        if isinstance(data, dict) and isinstance(data.get("message"), dict)
        else (data if isinstance(data, dict) else {})
    )
    return {
        "id": msg.get("id"),
        "created_at": msg.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "request_id": msg.get("request_id") or req_id,
        "room_id": clean_room,
    }


__all__ = [
    "BASE_ORIGIN",
    "DEFAULT_USER_AGENT",
    "DotApiError",
    "SESSION_URL",
    "build_auth_headers",
    "decode_jwt_payload",
    "get_room_messages",
    "list_dots",
    "parse_session_credential_input",
    "pick_default_dot",
    "redact_sensitive",
    "refresh_session_token",
    "send_room_message",
]
