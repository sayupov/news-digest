"""Full-article reader: fetches publisher pages and extracts clean readable prose."""
from __future__ import annotations

import html
import json
import logging
import re
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from html.parser import HTMLParser

from agent.network import FetchError, decode_html, fetch_with_meta

LOG = logging.getLogger("digest")

MAX_ARTICLE_CHARS = 7500
MIN_FULL_ARTICLE_CHARS = 300

# Hosts whose RSS links are opaque JS redirectors rather than readable articles.
SKIP_FULL_READ_HOSTS = (
    "news.google.com",
    "t.co",
    "t.me",
    "youtube.com",
    "youtu.be",
)

_SKIP_TAGS = frozenset({
    "script", "style", "noscript", "svg", "iframe", "nav", "header",
    "footer", "aside", "form", "button", "menu", "dialog", "template",
    "select", "option", "textarea", "canvas",
})
_BLOCK_TAGS = frozenset({"p", "h1", "h2", "h3", "h4", "li", "blockquote", "pre"})
_MAIN_TAGS = frozenset({"article", "main"})

_NOISE_ATTR_RE = re.compile(
    r"\b(cookie|consent|gdpr|newsletter|subscribe|sidebar|related|share|social|"
    r"comment|comments|breadcrumb|promo|banner|advert|ad-slot|navbar|footer|"
    r"popup|modal|paywall|signup|sign-up|login|toc|table-of-contents)\b",
    re.I,
)
_JUNK_LINE_RE = re.compile(
    r"^(share|subscribe|sign in|sign up|log in|read more|continue reading|"
    r"advertisement|sponsored|skip to content|menu|search|close|accept all|"
    r"поделиться|подписаться|войти|читать далее|реклама|меню|поиск)$",
    re.I,
)
_BLOCKED_PAGE_RE = re.compile(
    r"(verify you are human|checking your browser|enable javascript and cookies|"
    r"just a moment\.\.\.|access denied|attention required! \| cloudflare|"
    r"subscribe to continue reading|already a subscriber\? sign in)",
    re.I,
)
_LD_JSON_RE = re.compile(
    r'<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)


def _clean_text(value: str) -> str:
    value = html.unescape(re.sub(r"<[^>]+>", " ", value or ""))
    return re.sub(r"\s+", " ", value).strip()


def _extract_json_ld_body(html_text: str) -> str:
    """Extract ``articleBody`` from JSON-LD structured data when publishers provide it."""
    best = ""

    def visit(node) -> None:
        nonlocal best
        if isinstance(node, list):
            for item in node:
                visit(item)
        elif isinstance(node, dict):
            body = node.get("articleBody")
            if isinstance(body, str):
                cleaned = _clean_text(body)
                if len(cleaned) > len(best):
                    best = cleaned
            graph = node.get("@graph")
            if graph is not None:
                visit(graph)

    for match in _LD_JSON_RE.finditer(html_text):
        raw = match.group(1).strip()
        if not raw:
            continue
        try:
            visit(json.loads(raw))
        except ValueError:
            continue
    return best


class _ArticleHTMLParser(HTMLParser):
    """Lightweight stdlib HTML-to-prose extractor focused on main article content."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._main_depth = 0
        self._tag_stack: list[tuple[str, bool, bool]] = []  # (tag, added_skip, added_main)
        self._block_tag: str | None = None
        self._buf: list[str] = []
        self.main_blocks: list[str] = []
        self.all_blocks: list[str] = []

    def _flush(self) -> None:
        if not self._buf:
            return
        text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
        self._buf.clear()
        if len(text) < 25 or _JUNK_LINE_RE.match(text):
            return
        # Skip nav-like bullet fragments with no sentence structure.
        if self._block_tag == "li" and len(text) < 40 and "." not in text:
            return
        self.all_blocks.append(text)
        if self._main_depth > 0:
            self.main_blocks.append(text)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        attr_blob = " ".join(
            attr_map.get(k, "") for k in ("class", "id", "role", "aria-label")
        )
        is_noise = t in _SKIP_TAGS or bool(
            attr_blob and _NOISE_ATTR_RE.search(attr_blob) and t not in _MAIN_TAGS
        )
        is_main = (
            t in _MAIN_TAGS
            or attr_map.get("role", "").lower() == "main"
            or "articlebody" in attr_map.get("itemprop", "").lower()
        )
        if is_noise:
            self._skip_depth += 1
        if is_main and self._skip_depth == 0:
            self._main_depth += 1
        self._tag_stack.append((t, is_noise, is_main and self._skip_depth == 0))

        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._flush()
            self._block_tag = t

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._flush()
            self._block_tag = None

        # Unwind matching open tag (tolerant to imperfect HTML).
        for idx in range(len(self._tag_stack) - 1, max(-1, len(self._tag_stack) - 8), -1):
            st_tag, added_skip, added_main = self._tag_stack[idx]
            if st_tag == t:
                for _, s_flag, m_flag in self._tag_stack[idx:]:
                    if s_flag:
                        self._skip_depth = max(0, self._skip_depth - 1)
                    if m_flag:
                        self._main_depth = max(0, self._main_depth - 1)
                del self._tag_stack[idx:]
                break

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not self._block_tag:
            return
        if data:
            self._buf.append(data)

    def finalize(self) -> None:
        self._flush()


def _dedupe_blocks(blocks: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for block in blocks:
        key = block.casefold()
        if key in seen:
            continue
        seen.add(key)
        out.append(block)
    return out


def _truncate_clean(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    cut = text.rfind("\n\n", 0, limit)
    if cut < limit // 2:
        cut = text.rfind(". ", 0, limit)
        if cut >= limit // 2:
            cut += 1
    if cut < limit // 2:
        cut = text.rfind(" ", 0, limit)
    if cut < limit // 3:
        cut = limit
    return text[:cut].rstrip() + "…"


def extract_article_text(html_text: str, max_chars: int = MAX_ARTICLE_CHARS) -> str:
    """Extract clean article prose from raw HTML, returning ``""`` on gated/empty pages."""
    if not html_text or len(html_text) < 120:
        return ""
    if _BLOCKED_PAGE_RE.search(html_text[:6000]):
        return ""

    ld_body = _extract_json_ld_body(html_text)

    parser = _ArticleHTMLParser()
    try:
        parser.feed(html_text)
        parser.finalize()
    except Exception:  # noqa: BLE001
        pass

    main_text = "\n\n".join(_dedupe_blocks(parser.main_blocks))
    all_text = "\n\n".join(_dedupe_blocks(parser.all_blocks))
    html_body = main_text if len(main_text) >= MIN_FULL_ARTICLE_CHARS else all_text

    # Prefer whichever source extracted richer real content.
    chosen = ld_body if len(ld_body) > len(html_body) * 1.15 else html_body
    if len(chosen) < MIN_FULL_ARTICLE_CHARS:
        return ""
    if _BLOCKED_PAGE_RE.search(chosen[:1200]):
        return ""
    return _truncate_clean(chosen, max_chars)


def _should_skip_full_read(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in SKIP_FULL_READ_HOSTS)


def fetch_article(
    url: str,
    *,
    max_chars: int = MAX_ARTICLE_CHARS,
    timeout: int = 12,
) -> tuple[str, str]:
    """Fetch and extract article text for one URL; returns ``(article_text, read_mode)``."""
    if _should_skip_full_read(url):
        return "", "snippet"
    try:
        raw, content_type, final_url = fetch_with_meta(
            url,
            headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1"},
            attempts=1,
            timeout=timeout,
            max_bytes=2_000_000,
        )
        if content_type and not any(
            ct in content_type.lower() for ct in ("text/html", "application/xhtml", "text/plain")
        ):
            return "", "snippet"
        if _should_skip_full_read(final_url):
            return "", "snippet"
        text = extract_article_text(decode_html(raw, content_type), max_chars=max_chars)
        return (text, "full") if text else ("", "snippet")
    except (FetchError, ValueError, UnicodeError) as exc:
        LOG.info("статья не прочитана полностью (%s): %s", urllib.parse.urlsplit(url).hostname or "?", exc)
        return "", "snippet"


def enrich_articles(
    items: list[dict],
    *,
    max_workers: int = 4,
    max_chars: int = MAX_ARTICLE_CHARS,
    timeout: int = 12,
) -> list[dict]:
    """Concurrently fetch full article text for candidate items."""
    if not items:
        return items
    workers = max(1, min(max_workers, len(items)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(fetch_article, it["link"], max_chars=max_chars, timeout=timeout): it
            for it in items
        }
        for future in as_completed(futures):
            it = futures[future]
            try:
                text, mode = future.result()
            except Exception:  # noqa: BLE001
                text, mode = "", "snippet"
            it["article_text"] = text
            it["read_mode"] = mode

    full_count = sum(1 for it in items if it.get("read_mode") == "full")
    LOG.info("прочитано полных статей: %d из %d", full_count, len(items))
    return items
