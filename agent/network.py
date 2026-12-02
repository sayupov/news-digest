"""Safe HTTPS networking with SSRF protection, manual redirect validation, and retries."""
from __future__ import annotations

import http.client
import ipaddress
import logging
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib

LOG = logging.getLogger("digest")
UA = (
    "Mozilla/5.0 (compatible; NewsAnalystAgent/6.0; "
    "+https://github.com/sayupov/news-digest)"
)
MAX_RESPONSE = 3_000_000


class FetchError(RuntimeError):
    """Raised when an HTTP(S) request fails or violates safety checks."""


class HTTPStatusError(FetchError):
    """Raised on non-2xx HTTP status codes."""

    def __init__(self, status: int, host: str):
        self.status, self.host = status, host
        super().__init__(f"HTTP {status} от {host}")


def safe_url(value: str) -> bool:
    """Allow only public HTTPS URLs on default port without credentials."""
    try:
        u = urllib.parse.urlsplit(value)
        host = (u.hostname or "").lower()
        if (
            u.scheme != "https"
            or not host
            or u.username
            or u.password
            or u.port not in (None, 443)
        ):
            return False
        if host == "localhost" or host.endswith((".local", ".internal")):
            return False
        try:
            return ipaddress.ip_address(host.strip("[]")).is_global
        except ValueError:
            return "." in host and not any(c.isspace() for c in host)
    except ValueError:
        return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


OPENER = urllib.request.build_opener(_NoRedirect)


def _delay(attempt: int, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            return min(max(0.0, float(retry_after)), 20.0)
        except ValueError:
            pass
    base = min(2.0 * (2 ** attempt), 20.0)
    return base + random.uniform(0, min(base * 0.3, 3))


def fetch_with_meta(
    url: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    attempts: int = 2,
    timeout: int = 20,
    max_bytes: int = MAX_RESPONSE,
) -> tuple[bytes, str, str]:
    """Fetch HTTPS resource safely and return ``(raw_bytes, content_type, final_url)``."""
    if not safe_url(url):
        raise FetchError("небезопасный или не HTTPS адрес")

    hdrs = {
        "User-Agent": UA,
        "Accept": (
            "application/rss+xml, application/atom+xml, text/calendar, "
            "application/json, text/html;q=0.9, */*;q=0.4"
        ),
        "Accept-Encoding": "gzip",
        "Accept-Language": "ru-KZ,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    }
    hdrs.update(headers or {})
    has_secret = (
        any(k.lower() in ("x-goog-api-key", "authorization") for k in hdrs)
        or "/bot" in urllib.parse.urlsplit(url).path
    )
    host = urllib.parse.urlsplit(url).hostname or "?"
    last: Exception = FetchError("запрос не выполнен")

    for attempt in range(attempts):
        delay = _delay(attempt)
        try:
            current = url
            for _ in range(5):
                req = urllib.request.Request(
                    current,
                    data=body,
                    headers=hdrs,
                    method="POST" if body is not None else "GET",
                )
                try:
                    resp = OPENER.open(req, timeout=timeout)
                except urllib.error.HTTPError as exc:
                    if exc.code in (301, 302, 303, 307, 308):
                        target = urllib.parse.urljoin(
                            current, exc.headers.get("Location", "")
                        )
                        if has_secret or not safe_url(target):
                            raise FetchError("редирект отклонён") from exc
                        current = target
                        continue
                    raise
                with resp:
                    content_type = resp.headers.get("Content-Type", "")
                    data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise FetchError("ответ слишком большой")
                if data[:2] == b"\x1f\x8b":
                    data = zlib.decompressobj(31).decompress(data, max_bytes + 1)
                    if len(data) > max_bytes:
                        raise FetchError("распакованный ответ слишком большой")
                return data, content_type, current
            raise FetchError("слишком много редиректов")
        except urllib.error.HTTPError as exc:
            last = HTTPStatusError(exc.code, host)
            if exc.code not in (408, 429, 500, 502, 503, 504):
                raise last from exc
            delay = _delay(
                attempt, exc.headers.get("Retry-After") if exc.headers else None
            )
        except FetchError:
            raise
        except (OSError, http.client.HTTPException):
            last = FetchError(f"таймаут или сбой сети ({host})")

        if attempt < attempts - 1:
            LOG.warning(
                "%s: повтор %d/%d через %.0f с",
                last,
                attempt + 1,
                attempts - 1,
                delay,
            )
            time.sleep(delay)
    raise last


def fetch(
    url: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
    attempts: int = 2,
    timeout: int = 20,
    max_bytes: int = MAX_RESPONSE,
) -> bytes:
    """Fetch HTTPS resource safely and return raw bytes."""
    data, _, _ = fetch_with_meta(
        url,
        body=body,
        headers=headers,
        attempts=attempts,
        timeout=timeout,
        max_bytes=max_bytes,
    )
    return data


def decode_html(payload: bytes, content_type: str = "") -> str:
    """Decode HTML bytes using HTTP Content-Type or ``<meta charset>`` with UTF-8 fallback."""
    charset = ""
    if content_type:
        m = re.search(r"charset=([^\s;\"']+)", content_type, re.I)
        if m:
            charset = m.group(1).strip()
    if not charset:
        head = payload[:2048].decode("ascii", errors="ignore")
        m = re.search(r'<meta[^>]+charset=["\']?\s*([a-zA-Z0-9_-]+)', head, re.I)
        if m:
            charset = m.group(1).strip()
    for enc in (charset, "utf-8", "cp1251"):
        if not enc:
            continue
        try:
            return payload.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return payload.decode("utf-8", errors="replace")
