"""Studio model selection. Only explicitly projected model metadata leaves this module."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
from typing import Any, Iterable
import unicodedata

from cosmos_mcp.core.fs_tx import MultiFileLock, atomic_write_json, atomic_write_text

_MAX_KNOWN_MARKETPLACES_BYTES = 256 * 1024
_MAX_PROJECT_LIST_BYTES = 32 * 1024 * 1024
_MAX_PROJECT_ROOTS = 500
_MAX_AGENT_HEAD_BYTES = 2 * 1024 * 1024
_AGENT_NAME_LINE = re.compile(r"""^name[ \t]*:[ \t]*(["']?)dot-astra\1[ \t]*(?:#.*)?$""")
_CODEX_PROJECT_HEADER = re.compile(r"""^[ \t]*\[projects\.(?:"((?:[^"\\]|\\.)*)"|'([^']*)')\][ \t]*(?:#.*)?$""", re.M)


class RelayRestoreError(OSError):
    """Raised when relay commit fails and one or more agent copies could not be restored."""

    def __init__(self, message: str, *, backup_dir: str | None = None, unrestored: list[str] | None = None) -> None:
        super().__init__(message)
        self.backup_dir = backup_dir
        self.unrestored = list(unrestored or [])


_DEFAULT_MODEL = "claude-opus-5-5"
_DEFAULT_EFFORT = "medium"
_RECOMMENDED_BY_HARNESS = {
    "claude_code": {"model": _DEFAULT_MODEL, "effort": _DEFAULT_EFFORT, "label": "Claude Opus 5.5"},
    "codex": {"model": "gpt-6.2-sol", "effort": _DEFAULT_EFFORT, "label": "GPT 6.2 Sol"},
}
_HARNESSES = frozenset(("claude_code", "codex"))
_DEFAULT_HARNESS = "claude_code"
_EFFORTS = frozenset(("low", "medium", "high", "xhigh", "max"))
_BUILTINS = (
    ("Opus", _DEFAULT_MODEL),
    ("Sonnet", "claude-sonnet-5-5"),
    ("Haiku", "claude-haiku-5-5"),
    ("Fable", "claude-fable-5-2"),
)
_MODEL_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.+:/@\[\]~-]{0,255}")
_PRIVATE_FIELD = re.compile(
    r"(?i)token|pass(?:word|wd|phrase)|secret|credential|authorization|cookie|bearer|"
    r"(?:api|private|access|auth|session|signing|client)[ _-]?key|"
    r"(?:^|[ ._-])(?:auth|keys?|pwds?|pats?|private|sensitive)(?:[ ._-]|$)|密码|密钥|令牌"
)
# Token usage/limits may be serialized as strings. Match whole field names,
# not arbitrary suffixes such as access_tokens or refreshTokens.
_TOKEN_COUNT = re.compile(
    r"(?:(?:min|max)(?:[ _-]?(?:input|output|completion))?|total|input|output|prompt|completion|"
    r"reasoning|cached|cache[ _-]?(?:read|write|creation)(?:[ _-]?input)?)[ _-]?tokens"
)
_CREDENTIAL = re.compile(
    r"(?i)(?:(?<![a-z0-9])sk[-_]|sk-(?:ant|proj)-|cmcp_|gh[pousr]_|github_pat_|eyJ[\w-]+\.|"
    r"bearer[\s:_=-]+|basic\s+|anthropic_|xox[baprs]-|glpat-|AIza[\w-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}|"
    r"(?:api|access|private|auth|session)[ _-]?key|password|passwd|passphrase|secret|authorization|"
    r"credential|token(?:$|[\s:_=-])|://[^/\s]+@|[a-f0-9]{32,}|密码|密钥|令牌)"
)


def _settings_path(path: str | Path | None) -> Path:
    return Path(path).expanduser() if path is not None else Path.home() / ".claude/settings.json"


def _relay_path(path: str | Path | None) -> Path:
    return Path(path).expanduser() if path is not None else Path.home() / ".local/share/dotbot/relay-config.json"


def _decode_object(raw: str) -> dict:
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj

    def nonfinite(_):
        raise ValueError

    obj = json.loads(raw.removeprefix("\ufeff"), object_pairs_hook=unique, parse_constant=nonfinite)
    if not isinstance(obj, dict):
        raise ValueError
    return obj


def _read_object(path: Path) -> tuple[dict, str]:
    # Keep original bytes (including BOM/CRLF) for a surgical settings edit.
    try:
        raw = path.read_bytes().decode("utf-8")
        return _decode_object(raw), raw
    except FileNotFoundError:
        return {}, "{\n}\n"
    except (ValueError, RecursionError):
        raise ValueError("模型配置必须是无重复键的有效 UTF-8 JSON 对象。") from None


def _normalized(value: str) -> str:
    return unicodedata.normalize("NFKC", value).casefold()


def _private_values(*snapshots: dict) -> set[str]:
    """Only compare against this request's snapshots; never log/cache literals."""
    private = set()
    # The immediate keys of modelSettings are model IDs, not field names.
    model_maps = [doc.get("modelSettings") for doc in snapshots]
    work = [(data, False) for data in snapshots]
    while work:
        item, hidden = work.pop()
        if isinstance(item, dict):
            identifiers = any(item is mapping for mapping in model_maps)
            for key, value in item.items():
                field = _normalized(key)
                sensitive = (not identifiers and not _TOKEN_COUNT.fullmatch(field)
                             and bool(_PRIVATE_FIELD.search(field)))
                work.append((value, hidden or sensitive))
        elif isinstance(item, list):
            work.extend((v, hidden) for v in item)
        elif hidden and isinstance(item, str) and item.strip():
            literal = _normalized(item.strip())
            private.add(literal)
            scheme = re.fullmatch(r"(?:basic|bearer|token)\s+(\S+)", literal)
            if scheme:
                private.add(scheme[1])
    return private


def _text(obj: Any, private: set[str], default: str = "") -> str:
    if not isinstance(obj, str) or not obj.strip():
        return default
    normalized = _normalized(obj)
    if (_CREDENTIAL.search(normalized) or any(v in normalized for v in private)
            or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", obj)):
        return default
    return obj


def _model(obj: Any, private: set[str]) -> str:
    value = _text(obj, private)
    if not _MODEL_ID.fullmatch(value) or "://" in value or re.search(r":[^/]*@", value):
        raise ValueError("模型 ID 无效或包含敏感内容。")
    return value


def _effort(value: Any) -> str | None:
    return value if isinstance(value, str) and value in _EFFORTS else None


def _check_harness(value: Any) -> str:
    if not isinstance(value, str) or value not in _HARNESSES:
        raise ValueError("传话模型 harness 无效。")
    return value


def _relay_view(data: dict, private: set[str]) -> dict:
    configured = data.get("configured", False)
    if type(configured) is not bool:
        raise ValueError("传话模型配置状态必须是布尔值。")
    if not configured:
        # Bundled relay agents ship with `model: inherit` until the user saves a
        # relay model, so an unconfigured relay is in effect "follow the main model".
        return {
            "configured": False, "relay_model": "inherit",
            "relay_effort": _DEFAULT_EFFORT, "harness": _DEFAULT_HARNESS, "updated_at": None,
        }
    model = _model(data.get("relay_model"), private)
    effort = _effort(_text(data.get("relay_effort"), private))
    if effort is None:
        raise ValueError("已配置的传话思考强度缺失或无效。")
    harness = _check_harness(data.get("harness", _DEFAULT_HARNESS))
    timestamp = _text(data.get("updated_at"), private)
    try:
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        timestamp = None
    return {
        "configured": True, "relay_model": model, "relay_effort": effort,
        "harness": harness, "updated_at": timestamp,
    }


def _model_view(settings: dict, relay: dict, private: set[str]) -> dict:
    """Project a public response solely from validated in-memory snapshots."""
    env = settings.get("env", {})
    picker = settings.get("modelPicker", {})
    metadata = settings.get("modelSettings", {})
    if (not all(isinstance(v, dict) for v in (env, picker, metadata))
            or not isinstance(picker.get("options", []), list)
            or not all(isinstance(v, dict) for v in metadata.values())):
        raise ValueError("模型设置、选项或环境配置格式无效。")
    for mid in metadata:
        _model(mid, private)
    main = _model(settings.get("model", env.get("ANTHROPIC_MODEL", _DEFAULT_MODEL)), private)
    rows: dict[str, dict] = {}

    def effort(mid: str) -> str | None:
        return _effort(_text(metadata.get(mid, {}).get("effortLevel"), private))

    def add(value: Any, source: str, label: Any, description: Any = "") -> None:
        mid = _model(value, private)
        if mid not in rows:
            rows[mid] = {
                "id": mid, "label": _text(label, private, mid), "description": _text(description, private),
                "source": source, "effort": effort(mid),
            }

    if picker.get("replaceBuiltInOptions") is not True:
        for family, fallback in _BUILTINS:
            mid = env.get(f"ANTHROPIC_DEFAULT_{family.upper()}_MODEL", fallback)
            add(mid, "builtin", f"Claude {family}")

    for item in picker.get("options", []):
        if isinstance(item, str):
            add(item, "custom", item)
        elif isinstance(item, dict):
            for key in ("model", "id", "value"):
                if key in item:
                    add(item[key], "custom", item.get("label"), item.get("description"))
                    break

    return {
        "ok": True, "main_model": main, "main_effort": effort(main) or "",
        "models": list(rows.values()), "relay": _relay_view(relay, private),
        "recommended": {"model": _DEFAULT_MODEL, "effort": _DEFAULT_EFFORT},
        "recommended_by_harness": {k: dict(v) for k, v in _RECOMMENDED_BY_HARNESS.items()},
    }


def list_claude_models(
    settings_path: str | Path | None = None, relay_config_path: str | Path | None = None,
) -> dict:
    """Return a fixed public schema, never raw settings, environment or option objects."""
    settings, _ = _read_object(_settings_path(settings_path))
    relay, _ = _read_object(_relay_path(relay_config_path))
    return _model_view(settings, relay, _private_values(settings, relay))


def _put_field(raw: str, keys: tuple[str, ...], value: str, indent: str, depth: int = 0) -> str:
    """Replace one JSON value, never re-serialize unrelated fields or escaped strings.

    Walk only members of the current object. raw_decode skips an entire nested
    value, so a "model" in a hook, string literal or option cannot be targeted.
    """
    def skip(i: int) -> int:
        while raw[i] in " \r\n\t":
            i += 1
        return i

    decoder = json.JSONDecoder()
    left = skip(1 if raw.startswith("\ufeff") else 0)
    if raw[left] != "{":
        raise ValueError("modelSettings 和各模型设置必须是 JSON 对象。")
    first = pos = skip(left + 1)
    end = left + 1
    span = None
    colon = ": "
    while raw[pos] != "}":
        name, key_end = decoder.raw_decode(raw, pos)
        start = skip(skip(key_end) + 1)
        _, end = decoder.raw_decode(raw, start)
        colon = raw[key_end:start]
        if name == keys[0]:
            if span is not None:
                raise ValueError("模型设置中有重复键，未覆盖原文件。")
            span = (start, end)
        pos = skip(end)
        if raw[pos] == ",":
            pos = skip(pos + 1)

    if span is not None:
        start, end = span
        if len(keys) > 1:
            new = _put_field(raw[start:end], keys[1:], value, indent, depth + 1)
        else:
            new = json.dumps(value, ensure_ascii=False)
        return raw[:start] + new + raw[end:]

    # A missing branch can be written as one new member using the local style.
    new_value: Any = value
    for key in reversed(keys[1:]):
        new_value = {key: new_value}
    newline = "\r\n" if "\r\n" in raw else "\n"
    gap = raw[left + 1:first]
    empty = first == pos
    if empty and "\n" in gap:
        gap = newline + indent * (depth + 1)
    if not empty and not gap and colon == ": ":
        gap = " "
    if "\n" in gap:
        encoded = json.dumps(new_value, ensure_ascii=False, indent=indent).replace("\n", gap)
    else:
        encoded = json.dumps(new_value, ensure_ascii=False, separators=("," + gap, colon))
    member = json.dumps(keys[0], ensure_ascii=False) + colon + encoded
    return raw[:end] + ("" if empty else ",") + gap + member + raw[end:]


def _validate_targets(paths: list[Path]) -> None:
    if (any(p.is_symlink() or (p.exists() and not p.is_file()) for p in paths)
            or len({p.resolve() for p in paths}) != len(paths)):
        raise ValueError("模型配置目标冲突，或不是普通文件。")


def set_claude_main_model(
    model_id: str, effort_level: str | None = None, settings_path: str | Path | None = None,
    relay_config_path: str | Path | None = None,
) -> dict:
    """Atomically edit only model and, if requested, its effortLevel."""
    if effort_level is not None and not _effort(effort_level):
        raise ValueError("思考强度无效。")
    path, other = _settings_path(settings_path), _relay_path(relay_config_path)
    with MultiFileLock([path, other]):
        _validate_targets([path, other])
        settings, raw = _read_object(path)
        relay, _ = _read_object(other)
        private = _private_values(settings, relay)
        _model_view(settings, relay, private)
        _model(model_id, private)
        match = re.search(r'\n([ \t]+)"', raw)
        indent = match.group(1) if match else "  "
        updated = _put_field(raw, ("model",), model_id, indent)
        if effort_level is not None:
            updated = _put_field(updated, ("modelSettings", model_id, "effortLevel"), effort_level, indent)
        result = _model_view(_decode_object(updated), relay, private)
        if updated != raw:
            atomic_write_text(path, updated, mode_override=0o600)
        return result


def _is_safe_agent_candidate(candidate: Path, allowed_root: Path) -> bool:
    try:
        st = candidate.lstat()
        if not stat.S_ISREG(st.st_mode):
            return False
        return candidate.resolve().is_relative_to(allowed_root)
    except OSError:
        return False


def codex_home() -> Path:
    raw = os.environ.get("CODEX_HOME", "").strip()
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _read_small_file(path: Path, limit: int) -> bytes | None:
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > limit:
            return None
        return path.read_bytes()
    except OSError:
        return None


def known_project_roots() -> list[Path]:
    """Project directories Claude Code (~/.claude.json) or Codex (config.toml) has opened."""
    names: list[str] = []
    raw = _read_small_file(Path.home() / ".claude.json", _MAX_PROJECT_LIST_BYTES)
    if raw is not None:
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeError):
            data = None
        projects = data.get("projects") if isinstance(data, dict) else None
        if isinstance(projects, dict):
            names.extend(k for k in projects if isinstance(k, str))
    raw = _read_small_file(codex_home() / "config.toml", _MAX_PROJECT_LIST_BYTES)
    if raw is not None:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeError:
            text = ""
        for match in _CODEX_PROJECT_HEADER.finditer(text):
            if match.group(1) is None:
                names.append(match.group(2))
                continue
            try:
                names.append(json.loads('"' + match.group(1) + '"'))
            except ValueError:
                continue
    roots: list[Path] = []
    for name in dict.fromkeys(names):
        root = Path(name)
        if not root.is_absolute() or ".." in root.parts:
            continue
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        roots.append(root)
        if len(roots) >= _MAX_PROJECT_ROOTS:
            break
    return roots


def _named_dot_astra(path: Path) -> bool:
    raw = _read_small_file(path, _MAX_AGENT_HEAD_BYTES)
    if raw is None:
        return False
    try:
        lines = raw.decode("utf-8-sig").splitlines()
    except UnicodeError:
        return False
    if not lines or lines[0].rstrip() != "---":
        return False
    for line in lines[1:]:
        if line.rstrip() in ("---", "..."):
            return False
        if _AGENT_NAME_LINE.match(line):
            return True
    return False


def _plain_agent_paths() -> list[Path]:
    """dot-astra.md the Agent deploy prompt installed: user level and every known project."""
    found: list[Path] = []
    for claude_dir in [Path.home() / ".claude", *(r / ".claude" for r in known_project_roots())]:
        agents_dir = claude_dir / "agents"
        try:
            if not agents_dir.is_dir():
                continue
            agents_resolved = agents_dir.resolve()
        except OSError:
            continue
        cand = agents_dir / "dot-astra.md"
        if _is_safe_agent_candidate(cand, agents_resolved) and _named_dot_astra(cand):
            found.append(cand)
    return found


def installed_relay_agent_paths() -> list[Path]:
    """Every installed Claude Code copy of the dot-astra relay agent (plain + plugin)."""
    return _agent_paths([*_plain_agent_paths(), *_agent_paths(None)])


def _agent_paths(paths: Iterable[str | Path] | None) -> list[Path]:
    if paths is None:
        found: list[Path] = []
        plugins_root = Path.home() / ".claude/plugins"
        known_path = plugins_root / "known_marketplaces.json"
        known = None
        try:
            st = known_path.lstat()
            if stat.S_ISREG(st.st_mode) and st.st_size <= _MAX_KNOWN_MARKETPLACES_BYTES:
                known = json.loads(known_path.read_bytes().decode("utf-8-sig"))
        except (OSError, ValueError, UnicodeError):
            known = None
        if isinstance(known, dict):
            for entry in known.values():
                if not isinstance(entry, dict):
                    continue
                source = entry.get("source")
                if not isinstance(source, dict) or source.get("source") != "directory":
                    continue
                raw_dir = source.get("path")
                if not isinstance(raw_dir, str) or not raw_dir.strip():
                    continue
                base = Path(raw_dir)
                if not base.is_absolute() or ".." in base.parts:
                    continue
                try:
                    if base.is_symlink() or not base.is_dir():
                        continue
                    base_resolved = base.resolve()
                except OSError:
                    continue
                direct = base / "agents/dot-astra.md"
                if _is_safe_agent_candidate(direct, base_resolved):
                    found.append(direct)
                try:
                    for cand in sorted(base.glob("plugins/*/agents/dot-astra.md")):
                        if _is_safe_agent_candidate(cand, base_resolved):
                            found.append(cand)
                except OSError:
                    pass
        cache_root = plugins_root / "cache"
        try:
            if not cache_root.is_symlink() and cache_root.is_dir():
                cache_resolved = cache_root.resolve()
                for cand in sorted(cache_root.glob("*/*/*/agents/dot-astra.md")):
                    if _is_safe_agent_candidate(cand, cache_resolved):
                        found.append(cand)
        except OSError:
            pass
        paths = found
    elif isinstance(paths, (str, Path)):
        paths = [paths]
    unique: dict[str, Path] = {}
    for raw_path in paths:
        path = Path(raw_path).expanduser()
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        unique.setdefault(key, path)
    return list(unique.values())


_YAML_KEY = re.compile(r"""( *)(["']?)([A-Za-z_][A-Za-z0-9_.-]*)\2 *:(?= |$) *""")
_YAML_ERROR = "Agent YAML 头部无效、含重复键或使用了不支持的结构。"


def _scalar(text: str) -> str:
    """Return the original single-line YAML token, excluding its comment."""
    if not text or text.startswith("#"):
        return ""
    if text.startswith('"'):
        try:
            _, end = json.JSONDecoder().raw_decode(text)
        except ValueError:
            raise ValueError(_YAML_ERROR) from None
    elif text.startswith("'"):
        quoted = re.match(r"'(?:[^']|'')*'", text)
        if not quoted:
            raise ValueError(_YAML_ERROR)
        end = quoted.end()
    else:
        value = text.partition(" #")[0].rstrip(" ")
        if not re.match(r"[\w./+]", value) or re.search(r":(?: |$)", value):
            raise ValueError(_YAML_ERROR)
        return value
    if not re.fullmatch(r" *(?: #.*)?", text[end:]):
        raise ValueError(_YAML_ERROR)
    return text[:end]


def _yaml_key_identities(key: str, quoted: bool) -> set[str | bool | None]:
    """Check both YAML 1.1 and 1.2 interpretations of each simple key.

    The identifier grammar above intentionally excludes numeric, timestamp,
    empty and ~ keys. Only booleans and null can resolve to non-strings here.
    """
    if not quoted:
        if key in ("true", "True", "TRUE"):
            return {True}
        if key in ("false", "False", "FALSE"):
            return {False}
        if key in ("null", "Null", "NULL"):
            return {None}
        # 1.1 booleans are also ordinary strings for 1.2 readers.
        if key in ("y", "Y", "yes", "Yes", "YES", "on", "On", "ON"):
            return {key, True}
        if key in ("n", "N", "no", "No", "NO", "off", "Off", "OFF"):
            return {key, False}
    return {key}


def _parse_header(lines: list[str]) -> tuple[str, dict]:
    """Strict block mappings only. Reject unsupported YAML rather than guessing.

    Each mapping has its own duplicate-key set. Indentation may increase only
    after an empty non-target value; never treat nested examples as root keys.
    """
    levels: list[tuple[int, set[str | bool | None]]] = []
    fields = {}
    may_nest = False
    for index, line in enumerate(lines):
        text = line.removesuffix("\n").removesuffix("\r")
        if re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]", text):
            raise ValueError(_YAML_ERROR)
        if not text.lstrip(" ") or text.lstrip(" ").startswith("#"):
            continue
        match = _YAML_KEY.match(text)
        # YAML simple-key indicators must be within 1024 characters.
        if not match or text.index(":") - len(match[1]) > 1024:
            raise ValueError(_YAML_ERROR)
        indent, quote, key = match.groups()
        identities = _yaml_key_identities(key, bool(quote))
        width = len(indent)
        if not levels or (may_nest and width > levels[-1][0]):
            levels.append((width, set()))
        while levels and width < levels[-1][0]:
            levels.pop()
        if not levels or width != levels[-1][0] or not levels[-1][1].isdisjoint(identities):
            raise ValueError(_YAML_ERROR)
        levels[-1][1].update(identities)
        value = _scalar(text[match.end():])
        target = len(levels) == 1 and key in ("model", "effort")
        may_nest = not value and not target
        if target:
            fields[key] = (index, match.end(), value)
    return (" " * levels[0][0] if levels else ""), fields


def _frontmatter(raw: str, model: str, effort: str) -> str:
    """Patch scalar spans only; parse both the original and final header."""
    bom = "\ufeff" if raw.startswith("\ufeff") else ""
    lines = raw[len(bom):].splitlines(keepends=True)
    nl = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    if not lines or lines[0].rstrip(" \r\n") != "---":
        if lines and re.match(r"^\s*---(?:\s|$)", lines[0]):
            raise ValueError(_YAML_ERROR)
        lines[:0] = ["---" + nl, "---" + nl]
    for close in range(1, len(lines)):
        if lines[close].rstrip(" \r\n") in {"---", "..."}:
            break
    else:
        raise ValueError("Agent 的 YAML frontmatter 缺少结束标记。")

    header = lines[1:close]
    indent, fields = _parse_header(header)
    values = {"model": model, "effort": effort}
    for key, value in values.items():
        # YAML must not resolve a model such as 'on' or '123' as bool/int.
        old = fields[key][2] if key in fields else ""
        if old.startswith("'"):
            value = "'" + value + "'"
        elif (old.startswith('"') or not value[0].isalpha() or value.endswith(":")
              or value.lower() in {"y", "n", "on", "off", "yes", "no", "true", "false", "null"}):
            value = json.dumps(value)
        if key not in fields:
            header.append(f"{indent}{key}: {value}{nl}")
            continue
        index, start, _ = fields[key]
        prefix, suffix = header[index][:start], header[index][start + len(old):]
        if prefix.endswith(":"):
            prefix += " "
        if suffix.startswith("#"):
            suffix = " " + suffix
        header[index] = prefix + value + suffix

    _, result = _parse_header(header)
    if {k: v[2].strip("'\"") for k, v in result.items()} != values:
        raise ValueError(_YAML_ERROR)
    return bom + lines[0] + "".join(header) + "".join(lines[close:])


def set_dot_relay_config(
    relay_model: str, relay_effort: str, configured: bool = True,
    relay_config_path: str | Path | None = None,
    plugin_agent_paths: Iterable[str | Path] | None = None,
    settings_path: str | Path | None = None,
    harness: str = _DEFAULT_HARNESS,
) -> dict:
    """Validate every existing copy before writes; publish the relay config last."""
    selected_harness = _check_harness(harness)
    if not _effort(relay_effort) or type(configured) is not bool:
        raise ValueError("传话思考强度或配置状态无效。")
    path, other = _relay_path(relay_config_path), _settings_path(settings_path)
    agents = [] if selected_harness == "codex" else _agent_paths(plugin_agent_paths)
    # Plain installs are reached too, but best effort: one odd project copy
    # (unusual YAML, read-only folder) must not block saving the relay model.
    plain: list[Path] = []
    if selected_harness != "codex" and plugin_agent_paths is None:
        taken = {p.resolve() for p in agents}
        plain = [p for p in _plain_agent_paths() if p.resolve() not in taken]
    targets = [path, other, *agents]
    with MultiFileLock([*targets, *plain]):
        _validate_targets(targets)
        settings, _ = _read_object(other)
        previous, _ = _read_object(path)
        private = _private_values(settings, previous)
        _model_view(settings, previous, private)
        _model(relay_model, private)
        relay = {
            "configured": configured, "relay_model": relay_model, "relay_effort": relay_effort,
            "harness": selected_harness,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        result = _model_view(settings, relay, private)
        # Hold the proposed relay (including its timestamp) fixed. Dropping
        # legacy private collections must not unmask fields on the next read.
        persisted_private = _private_values(settings, relay)
        if persisted_private != private and _model_view(settings, relay, persisted_private) != result:
            raise ValueError("保存传话配置会使已隐藏的模型信息重新显示，未写入。")
        try:
            original_bytes = {p: p.read_bytes() for p in agents}
            originals = {p: raw_b.decode("utf-8") for p, raw_b in original_bytes.items()}
        except (FileNotFoundError, UnicodeError):
            raise ValueError("Agent 副本缺失或不是有效的 UTF-8 文件。") from None
        edits = {p: _frontmatter(raw, relay_model, relay_effort) for p, raw in originals.items()}
        for p in plain:
            try:
                if p.is_symlink() or not os.access(p.parent, os.W_OK) or not os.access(p, os.W_OK):
                    continue
                raw_b = p.read_bytes()
                raw = raw_b.decode("utf-8")
                edits[p] = _frontmatter(raw, relay_model, relay_effort)
            except (OSError, UnicodeError, ValueError):
                continue
            original_bytes[p], originals[p] = raw_b, raw
        written: list[Path] = []
        try:
            for p, text in edits.items():
                if text != originals[p]:
                    atomic_write_text(p, text)
                    written.append(p)
            atomic_write_json(path, relay, mode_override=0o600)
        except OSError as error:
            unrestored: list[Path] = []
            for p in reversed(written):
                try:
                    atomic_write_text(p, originals[p])
                except OSError:
                    unrestored.append(p)
            if unrestored:
                unrestored_names = [p.name for p in unrestored]
                backup_dir_str: str | None = None
                try:
                    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
                    backup_dir = path.parent / f"relay-restore-{ts}"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    backup_dir.mkdir(mode=0o700, exist_ok=True)
                    if os.name != "nt":
                        backup_dir.chmod(0o700)
                    manifest: dict[str, str] = {}
                    for idx, p in enumerate(unrestored, start=1):
                        backup_name = f"{idx:02d}-{p.name}"
                        dst = backup_dir / backup_name
                        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        with os.fdopen(fd, "wb") as fh:
                            fh.write(original_bytes[p])
                        if os.name != "nt":
                            dst.chmod(0o600)
                        manifest[backup_name] = str(p.resolve())
                    manifest_dst = backup_dir / "manifest.json"
                    manifest_fd = os.open(manifest_dst, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                    with os.fdopen(manifest_fd, "w", encoding="utf-8") as fh:
                        json.dump(manifest, fh, ensure_ascii=False, indent=2)
                        fh.write("\n")
                    if os.name != "nt":
                        manifest_dst.chmod(0o600)
                    backup_dir_str = str(backup_dir)
                except OSError:
                    backup_dir_str = None
                if backup_dir_str:
                    msg = (
                        f"传话模型配置写入失败，且部分 Agent 副本未能恢复（{'、'.join(unrestored_names)}），"
                        f"原始内容已备份至：{backup_dir_str}"
                    )
                else:
                    msg = f"传话模型配置写入失败，且部分 Agent 副本未能恢复：{'、'.join(unrestored_names)}"
                raise RelayRestoreError(msg, backup_dir=backup_dir_str, unrestored=unrestored_names) from error
            raise
        return result
