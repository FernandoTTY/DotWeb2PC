"""SEO, GEO & Discoverability Documentation Contract Suite (Seat C).

Verifies structural search/LLM discoverability invariants across repository docs & registry metadata:
1. Standard `# H1` Markdown heading on line 1 of `README.md`, `README_CN.md`, `README_EN.md`, and `COMPATIBILITY.md`;
2. Non-empty semantic `alt` attributes on every `<img>` tag across root READMEs and `docs/`;
3. 100% valid internal relative file links across `README.md`, `README_CN.md`, `README_EN.md`, `COMPATIBILITY.md`, and `docs/`;
4. Official MCP Registry `server.json` schema hygiene (`description` <= 100 chars, valid JSON) and `pyproject.toml` keyword coverage;
5. Zero ZWNJ (`\\u200c`), zero `---` horizontal dividers in root READMEs, and current setup, privacy and navigation sections.
"""
from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path
import re
import tomllib
from urllib.parse import unquote

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_root_readmes_and_compatibility_have_line1_h1_and_navigation() -> None:
    readmes = {
        "README.md": ("30-Second Quick Start", "Credential Storage & Privacy Boundaries", "README_CN.md"),
        "README_CN.md": ("30 秒上手", "凭据留存策略与隐私边界", "README.md"),
        "README_EN.md": ("Quick Start", "Credential Storage & Privacy Boundaries", "README.md"),
    }
    for rel in (*readmes, "COMPATIBILITY.md"):
        fp = REPO_ROOT / rel
        assert fp.is_file(), f"Missing required root documentation file: {rel}"
        txt = fp.read_text(encoding="utf-8")
        assert "\u200c" not in txt, f"Forbidden ZWNJ character in {rel}"
        first_line = txt.splitlines()[0].strip()
        brand = "DotWeb2PC" if rel in readmes else "WebAI2PC"
        assert first_line.startswith(f"# {brand} "), f"Unexpected H1 in {rel}: {first_line!r}"
        if rel in readmes:
            assert "ChatGPT Dot" in first_line and "MCP" in first_line
            assert "\n---\n" not in txt, f"Horizontal rule `---` forbidden in {rel}"
            start, privacy, sibling = readmes[rel]
            for heading in (start, privacy):
                assert f"## {heading}" in txt.splitlines(), f"{rel} missing section {heading}"
            for target in (sibling, "COMPATIBILITY.md", "docs/en/README.md"):
                assert f"]({target})" in txt or f'href="{target}"' in txt, f"{rel} missing link to {target}"


def _visible_doc_text(text: str) -> str:
    """Strip examples, respecting the quote container of each fenced block."""
    visible = []
    fence = None
    comment = False
    for raw in text.splitlines():
        quote = re.match(r"^(?: {0,3}>[ \t]?)*", raw)[0]
        depth = quote.count(">")
        line = raw[len(quote):]
        if fence and depth < fence[1]:
            fence = None
        if fence:
            marker, level = fence
            if level == depth and re.fullmatch(r" {0,3}" + marker[0] + "{%d,}" % len(marker) + r"[ \t]*", line):
                fence = None
            visible.append("")
            continue
        if not comment:
            if line.startswith(("    ", "\t")):
                visible.append("")
                continue
            line = re.sub(r"^ {0,3}(?:[-+*]|\d+[.)])[ \t]+", "", line)
            if match := re.match(r" {0,3}(```+|~~~+)", line):
                fence = (match[1], depth)
                visible.append("")
                continue
        # Do not interpret the opening of a code block inside a comment,
        # or a comment delimiter quoted in an inline code example.
        parts = []
        while line:
            if comment:
                _, end, line = line.partition("-->")
                comment = not end
            elif match := re.search(r"<!--|(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", line):
                parts.append(line[:match.start()] + " ")
                comment = match[0] == "<!--"
                line = line[match.end():]
            else:
                parts.append(line)
                break
        visible.append("".join(parts))
    return re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", " ", "\n".join(visible), flags=re.DOTALL)


class _HtmlLink(HTMLParser):
    def handle_starttag(self, tag, attrs):
        self.tag = tag
        self.attrs = dict(attrs)


def _markdown_target(text: str, start: int, reference: bool):
    """A destination ends at whitespace or an unmatched closing parenthesis."""
    pos = re.compile(r"[ \t]*(?:\n[ \t]*)?").match(text, start).end()
    if text.startswith("<", pos):
        end = text.find(">", pos + 1)
        if end < 0 or "\n" in text[pos:end]:
            return None
        return text[pos + 1:end], end + 1
    depth, end = 0, pos
    while end < len(text) and not text[end].isspace():
        ch = text[end]
        if ch == "\\" and end + 1 < len(text):
            end += 2
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            if not depth:
                break
            depth -= 1
        end += 1
    if end == pos or depth or (not reference and end == len(text)):
        return None
    return re.sub(r"\\([()[\]\\])", r"\1", text[pos:end]), end


def _doc_link_targets(text: str, *, source: str = ""):
    # Track nested labels, so [![alt](image)](target) checks both destinations.
    text = _visible_doc_text(text)
    tokens = re.compile(r"""<[a-z][\w:-]*(?:[^<>"']|"[^"]*"|'[^']*')*>|\\.|[\[\]]""", re.IGNORECASE)
    stack = []
    skip = 0
    for match in tokens.finditer(text):
        if match.start() < skip:
            continue
        tag = match[0]
        if tag.startswith("\\"):
            continue
        if tag == "[":
            stack.append(match.start())
            continue
        if tag == "]":
            if not stack:
                continue
            begin = stack.pop()
            reference = text.startswith(":", match.end()) and not text[text.rfind("\n", 0, begin) + 1:begin].strip()
            if reference or text.startswith("(", match.end()):
                if result := _markdown_target(text, match.end() + 1, reference):
                    target, skip = result
                    yield target.strip()
            continue
        parser = _HtmlLink()
        parser.feed(tag)
        parser.close()
        if not hasattr(parser, "attrs"):
            continue
        if source and parser.tag == "img":
            assert len((parser.attrs.get("alt") or "").strip()) >= 8, (
                f"{source} has `<img>` missing a descriptive `alt` attribute: {tag}"
            )
        for attr in ("href", "src"):
            if value := parser.attrs.get(attr):
                yield value.strip()


def test_doc_targets_include_quote_styles_and_reference_definitions() -> None:
    source = """[inline](one.md) <a href='two.md'>doc</a> <img src="three.png">
[guide][id] and [shortcut] and [collapsed][]
[id]: four.md "Title"
[shortcut]: <docs/with spaces.md>
[collapsed]:
  five.md
"""
    assert list(_doc_link_targets(source)) == [
        "one.md", "two.md", "three.png", "four.md", "docs/with spaces.md", "five.md",
    ]


def test_doc_link_visibility_and_reference_boundaries() -> None:
    cases = (
        ("<a href='good.md'>doc</a>", ["good.md"]),
        ("<a href='gone.md'>doc</a>", ["gone.md"]),
        ("""<img alt="descriptive picture" src='good.png'>""", ["good.png"]),
        ("""<img alt="descriptive picture" src='gone.png'>""", ["gone.png"]),
        ('[title][id]\n\n[id]: gone.md "Title"', ["gone.md"]),
        ("[id]\n\n[id]: gone.md", ["gone.md"]),
        ("[id][]\n\n[id]:\n  gone.md", ["gone.md"]),
        ("![picture][id]\n\n[id]: <gone.png>", ["gone.png"]),
        ('[id][]\n\n[id]: <good.md> "Title"', ["good.md"]),
        ("<img src='good.png' alt='descriptive picture'>", ["good.png"]),
        ("`<a href='gone.md'>`", []),
        ("`[id]: gone.md`", []),
        ("<a data-href='gone.md' href='good.md'>doc</a>", ["good.md"]),
        ("> [title][id]\n>\n> [id]: gone.md", ["gone.md"]),
        ("~~~md\n[id]: gone.md\n~~~", []),
        ("<!-- <a href='gone.md'> -->", []),
    )
    for raw, expected in cases:
        assert list(_doc_link_targets(raw, source="fixture")) == expected, raw


def test_doc_resolution_markdown_and_html_boundaries(tmp_path: Path) -> None:
    for name in ("good.md", "good.png", "guide(v2).md", "good landing.md"):
        (tmp_path / name).touch()
    cases = (
        ("[v2](guide(v2).md)", True),
        ("[good](<good landing.md>)", True),
        ("    [sample](gone.md)", True),
        (r"\[sample](gone.md)", True),
        ("[first\nsecond](gone.md)", False),
        ("> ~~~md\n> example\n\n[live](gone.md)", False),
        ("<!-- example\n~~~\n-->\n\n[live](gone.md)", False),
        ("`<!--` [live](gone.md)", False),
        ("<a href=good.md>yes</a>", True),
        ("<img alt='acceptable description' src='gone.md'>", False),
        ("> [id]\n>\n> [id]:\n>    gone.md", False),
        ("- [id]: gone.md\n\n[id]", False),
        ("[external](HTTPS://example.com/)", True),
        ("<img src='good.png'>", False),
        ("[![img](good.png)](gone.md)", False),
        ("~~~~\n~~~\n[x](gone.md)\n~~~~", True),
        ("[inside](good.md?lang=en#section)", True),
        ("[inside](good%20landing.md)", True),
        ('> [title][id]\n>\n> [id]: <gone.md> "title"', False),
        (r"[some \] title](gone.md)", False),
    )
    for raw, expected in cases:
        try:
            _check_doc_links(raw, tmp_path / "index.md", tmp_path)
        except AssertionError:
            assert not expected, raw
        else:
            assert expected, raw
    assert list(_doc_link_targets("[![img](good.png)](gone.md)")) == ["good.png", "gone.md"]


def _check_doc_links(raw: str, fp: Path, root: Path) -> None:
    rel = fp.relative_to(root).as_posix()
    for target in _doc_link_targets(raw, source=rel):
        if not target or target.lower().startswith(("#", "http://", "https://", "mailto:", "plugin://")):
            continue
        clean_rel = unquote(target.split("#")[0].split("?")[0].strip(), errors="strict")
        if not clean_rel:
            continue
        resolved = (fp.parent / clean_rel).resolve()
        assert resolved.is_relative_to(root), f"Relative link escapes repository: {target} in {rel}"
        assert resolved.exists(), f"Broken relative link `{target}` in `{rel}` -> `{resolved}`"


def test_all_doc_img_tags_have_descriptive_alt_and_relative_links_resolve() -> None:
    doc_files = [
        REPO_ROOT / "README.md",
        REPO_ROOT / "README_CN.md",
        REPO_ROOT / "README_EN.md",
        REPO_ROOT / "COMPATIBILITY.md",
        REPO_ROOT / "PRIVACY.md",
        REPO_ROOT / "PRIVACY_EN.md",
        REPO_ROOT / "SECURITY.md",
        REPO_ROOT / "SECURITY_EN.md",
        *sorted((REPO_ROOT / "docs").rglob("*.md")),
    ]

    for fp in doc_files:
        _check_doc_links(fp.read_text(encoding="utf-8"), fp, REPO_ROOT)


def test_english_intent_guides_and_registry_metadata_aligned() -> None:
    # The landing page highlights Dot. Legacy upstream tutorials stay discoverable via the hub.
    featured = (
        "docs/en/chatgpt-local-file-and-office-access.md",
        "docs/en/self-hosted-remote-mcp-server-oauth2-guide.md",
        "docs/en/security-oauth2-and-directory-confinement.md",
    )
    hub_only = (
        "docs/en/connect-gemini-web-to-windows-pc.md",
        "docs/en/webai2pc-vs-cli-agents.md",
    )
    readme_txt = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    docs_en_hub = (REPO_ROOT / "docs/en/README.md").read_text(encoding="utf-8")

    assert "](docs/en/README.md)" in readme_txt
    for guide_rel in (*featured, *hub_only):
        gp = REPO_ROOT / guide_rel
        assert gp.is_file() and gp.stat().st_size > 1500, f"Missing or stub intent guide: {guide_rel}"
        g_txt = gp.read_text(encoding="utf-8")
        assert "\u200c" not in g_txt
        assert g_txt.splitlines()[0].startswith("# ")
        if guide_rel in featured:
            assert f"]({guide_rel})" in readme_txt, f"README.md missing link to `{guide_rel}`"
        assert f"]({gp.name})" in docs_en_hub, f"docs/en/README.md missing link to `{guide_rel}`"

    server_meta = json.loads((REPO_ROOT / "server.json").read_text(encoding="utf-8"))
    assert server_meta["name"] == "io.github.cosmosomo/webai2pc"
    assert "WebAI2PC" in server_meta["title"]
    assert 20 <= len(server_meta["description"]) <= 100, (
        f"MCP Registry server.json description must be <= 100 chars; got {len(server_meta['description'])}"
    )
    assert "MCP" in server_meta["description"] and "Gemini" in server_meta["description"]

    pyproj = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    kw_set = set(pyproj["project"]["keywords"])
    for req_kw in (
        "mcp",
        "mcp-server",
        "model-context-protocol",
        "remote-mcp",
        "gemini",
        "chatgpt",
        "computer-use",
        "windows",
        "macos",
        "linux",
        "oauth2",
        "streamable-http",
        "self-hosted",
    ):
        assert req_kw in kw_set, f"pyproject.toml keywords missing `{req_kw}`"
