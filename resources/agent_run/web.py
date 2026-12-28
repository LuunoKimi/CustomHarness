"""Web search and page fetching using only the standard library.

``web_search`` queries DuckDuckGo's HTML endpoint (configurable through the
``[web] search_url`` setting in ``~/.run/config``) and parses result anchors
and snippets. ``web_fetch`` downloads an http/https page and extracts readable
text from HTML. Network failures raise :class:`WebError`, which the tool layer
turns into an error result for the model.
"""

from __future__ import annotations

import html as html_lib
import re
from html.parser import HTMLParser
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote_plus, unquote, urljoin, urlparse
from urllib.request import Request, urlopen

DEFAULT_SEARCH_URL = "https://html.duckduckgo.com/html/?q={query}"
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "agent-run"
)
MAX_FETCH_BYTES = 2_000_000
DEFAULT_TIMEOUT = 20.0


class WebError(Exception):
    """A web request failed or the page could not be processed."""


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #

def _fetch(
    url: str,
    timeout: float,
    max_bytes: int = MAX_FETCH_BYTES,
    headers: dict[str, str] | None = None,
) -> tuple[str, str, str, bool]:
    """Return (final_url, content_type, decoded_text, truncated)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise WebError(f"unsupported URL {url!r}: only http:// and https:// are allowed")
    request_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.5",
        "Accept-Language": "en-US,en;q=0.8",
    }
    if headers:
        request_headers.update(headers)
    try:
        request = Request(url, headers=request_headers)
        with urlopen(request, timeout=timeout) as response:
            ctype = response.headers.get_content_type() or ""
            charset = response.headers.get_content_charset() or ""
            final_url = response.geturl()
            raw = response.read(max_bytes + 1)
    except HTTPError as exc:
        raise WebError(f"HTTP {exc.code} {exc.reason} for {url}") from None
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise WebError(f"request to {url} failed: {reason}") from None
    except Exception as exc:  # http.client protocol errors and similar
        raise WebError(f"request to {url} failed: {type(exc).__name__}: {exc}") from None
    truncated = len(raw) > max_bytes
    raw = raw[:max_bytes]
    if not charset:
        match = re.search(rb"charset=[\"']?([\w.-]+)", raw[:4096], re.IGNORECASE)
        if match:
            charset = match.group(1).decode("ascii", "ignore")
    try:
        text = raw.decode(charset or "utf-8", errors="replace")
    except LookupError:
        text = raw.decode("utf-8", errors="replace")
    return final_url, ctype, text, truncated


# --------------------------------------------------------------------------- #
# HTML to text
# --------------------------------------------------------------------------- #

_SKIP_TAGS = {"script", "style", "noscript", "svg", "template", "canvas", "iframe"}
_BLOCK_TAGS = {
    "p", "div", "br", "li", "ul", "ol", "tr", "td", "th", "h1", "h2", "h3",
    "h4", "h5", "h6", "pre", "section", "article", "header", "footer", "nav",
    "main", "aside", "table", "blockquote", "hr", "form", "fieldset", "dl",
    "dt", "dd", "figure", "figcaption",
}


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.chunks: list[str] = []
        self._skip_depth = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth:
            return
        if tag in _BLOCK_TAGS:
            self.chunks.append("\n")
        if tag == "li":
            self.chunks.append("- ")

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        if tag in _BLOCK_TAGS and not self._skip_depth:
            self.chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in _SKIP_TAGS:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if self._skip_depth:
            return
        if tag in _BLOCK_TAGS:
            self.chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth:
            return
        self.chunks.append(data)


def _collapse(text: str) -> str:
    text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in text.split("\n"):
        line = re.sub(r"[ \t\f\v]+", " ", raw_line).strip()
        if line:
            lines.append(line)
        elif lines and lines[-1] != "":
            lines.append("")
    while lines and lines[-1] == "":
        lines.pop()
    return "\n".join(lines)


def extract_text_from_html(html_text: str) -> tuple[str, str]:
    parser = _TextExtractor()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    title = re.sub(r"\s+", " ", "".join(parser.title_parts)).strip()
    body = _collapse("".join(parser.chunks))
    return title, body


# --------------------------------------------------------------------------- #
# Search results
# --------------------------------------------------------------------------- #

_VOID_TAGS = {"br", "img", "hr", "meta", "link", "input", "source", "wbr", "area", "base", "col", "embed", "param", "track"}


class _SearchParser(HTMLParser):
    """Collects result__a anchors and result__snippet text from DDG HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._current: dict[str, Any] | None = None
        self._mode: str | None = None  # "title" | "snippet" | None
        self._snippet_depth = 0
        self._snippet_tag = ""

    def _start_current(self, href: str) -> None:
        self._flush_current()
        self._current = {"title": [], "snippet": [], "href": href or ""}

    def _flush_current(self) -> None:
        current = self._current
        self._current = None
        if not current:
            return
        title = re.sub(r"\s+", " ", "".join(current["title"])).strip()
        url = _clean_url(str(current["href"]))
        snippet = re.sub(r"\s+", " ", "".join(current["snippet"])).strip()
        if title and url:
            self.results.append({"title": title, "url": url, "snippet": snippet})

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        tag = tag.lower()
        attrd = {str(k).lower(): (v or "") for k, v in attrs}
        classes = attrd.get("class", "").split()
        if tag == "a" and "result__a" in classes:
            self._start_current(attrd.get("href", ""))
            self._mode = "title"
            return
        if "result__snippet" in classes and self._current is not None:
            self._mode = "snippet"
            self._snippet_tag = tag
            self._snippet_depth = 1
            return
        if self._mode == "snippet" and tag not in _VOID_TAGS:
            self._snippet_depth += 1

    def handle_startendtag(self, tag: str, attrs: Any) -> None:
        # A self-closing result__snippet (rare) carries no text.
        return

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if self._mode == "title" and tag == "a":
            self._mode = None
            return
        if self._mode == "snippet":
            self._snippet_depth -= 1
            if self._snippet_depth <= 0:
                self._mode = None

    def handle_data(self, data: str) -> None:
        if self._current is None or self._mode is None:
            return
        if self._mode == "title":
            self._current["title"].append(data)
        elif self._mode == "snippet":
            self._current["snippet"].append(data)

    def finish(self) -> list[dict[str, str]]:
        self._flush_current()
        return self.results


def _clean_url(href: str) -> str:
    href = html_lib.unescape(href.strip())
    if not href:
        return ""
    if href.startswith("//"):
        href = "https:" + href
    elif href.startswith("/"):
        href = urljoin("https://duckduckgo.com/", href)
    parsed = urlparse(href)
    host = parsed.netloc.lower()
    if host.endswith("duckduckgo.com"):
        if parsed.path.startswith("/l/"):
            query = parse_qs(parsed.query)
            target = (query.get("uddg") or [""])[0]
            if target:
                return unquote(target)
        if parsed.path.startswith("/y.js"):
            return ""
    return href


def parse_search_results(html_text: str) -> list[dict[str, str]]:
    parser = _SearchParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    results = parser.finish()
    if results:
        return results
    # Fallback for markup variations: anchors with result__a and href.
    pattern = re.compile(
        r"<a[^>]*class=\"[^\"]*result__a[^\"]*\"[^>]*href=\"([^\"]+)\"[^>]*>(.*?)</a>",
        re.IGNORECASE | re.DOTALL,
    )
    for href, inner in pattern.findall(html_text):
        title = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", html_lib.unescape(inner))).strip()
        url = _clean_url(href)
        if title and url:
            results.append({"title": title, "url": url, "snippet": ""})
    return results


def _search_url(template: str | None, query: str) -> str:
    template = (template or "").strip() or DEFAULT_SEARCH_URL
    encoded = quote_plus(query)
    if "{query}" in template:
        return template.replace("{query}", encoded)
    separator = "&" if "?" in template else "?"
    return f"{template}{separator}q={encoded}"


def web_search(
    query: str,
    max_results: Any = 5,
    search_url: str | None = None,
    timeout: float | None = None,
) -> str:
    query = (query or "").strip()
    if not query:
        raise WebError("query must not be empty")
    try:
        limit = int(max_results)
    except (TypeError, ValueError):
        limit = 5
    limit = max(1, min(limit, 10))
    url = _search_url(search_url, query)
    _final_url, _ctype, text, _truncated = _fetch(
        url, float(timeout or DEFAULT_TIMEOUT), headers={"Accept": "text/html,*/*;q=0.8"}
    )
    results = parse_search_results(text)
    if not results:
        return f"no web results for {query!r}"
    chosen = results[:limit]
    lines = [f"web results for {query!r} ({len(chosen)}):"]
    for index, item in enumerate(chosen, start=1):
        lines.append(f"{index}. {item['title']}")
        lines.append(f"   {item['url']}")
        if item.get("snippet"):
            lines.append(f"   {item['snippet']}")
    return "\n".join(lines)


def web_fetch(
    url: str,
    max_chars: Any = 20_000,
    timeout: float | None = None,
) -> str:
    url = (url or "").strip()
    if not url:
        raise WebError("url must not be empty")
    if url.startswith("//"):
        url = "https:" + url
    try:
        limit = int(max_chars)
    except (TypeError, ValueError):
        limit = 20_000
    limit = max(100, min(limit, 100_000))
    final_url, ctype, text, truncated = _fetch(url, float(timeout or DEFAULT_TIMEOUT))
    looks_html = ctype in ("text/html", "application/xhtml+xml") or text.lstrip()[:20].lower().startswith(
        ("<!doctype html", "<html")
    )
    if looks_html:
        title, body = extract_text_from_html(text)
        parts = [f"title: {title or '(none)'}", f"url: {final_url}"]
        if truncated:
            parts.append(f"note: response was cut at {MAX_FETCH_BYTES} bytes")
        parts.append("")
        parts.append(body or "(no readable text)")
        output = "\n".join(parts)
    elif (
        ctype.startswith("text/")
        or ctype in ("application/json", "application/xml", "application/javascript")
        or ctype.endswith("+json")
        or ctype.endswith("+xml")
        or not ctype
    ):
        parts = [f"url: {final_url}", f"content-type: {ctype or 'unknown'}"]
        if truncated:
            parts.append(f"note: response was cut at {MAX_FETCH_BYTES} bytes")
        parts.append("")
        parts.append(text)
        output = "\n".join(parts)
    else:
        raise WebError(f"unsupported content type {ctype!r} at {final_url}")
    if len(output) > limit:
        output = output[:limit] + f"\n… (truncated at {limit} chars)"
    return output
