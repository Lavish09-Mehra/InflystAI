# ============================================================================
# article_fetcher.py
# Downloads a news article page and extracts readable text for the AI prompt.
#
# Why this exists:
#   News providers give us a source URL, but the LLM API itself cannot browse
#   the web. So the backend fetches the page, extracts the main paragraphs,
#   and sends that bounded excerpt to the model as part of the evidence.
#
# Safety / limits:
#   - Only public http(s) URLs are allowed (private/local IPs are blocked).
#   - Redirects are followed manually and each hop is validated.
#   - Requests have a timeout and a maximum download size.
#   - Non-HTML content (for example PDFs) is skipped.
#   - Failures are returned as data, never raised, so the analysis can still
#     run using the article's title/summary.
# ============================================================================

import ipaddress
import re
import socket
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx

MAX_REDIRECTS = 3
MAX_BYTES = 400_000
MAX_TEXT_CHARS = 2000

REQUEST_TIMEOUT = httpx.Timeout(8.0, connect=4.0)

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/122.0 Safari/537.36 EquityLens/1.0"
    ),
    "Accept": "text/html,application/xhtml+xml,text/plain;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REDIRECT_STATUSES = {301, 302, 303, 307, 308}
ALLOWED_CONTENT_MARKERS = ("text/html", "application/xhtml+xml", "text/plain")


def _normalize(text: str) -> str:
    """Collapse whitespace so extracted text is clean and compact."""
    return re.sub(r"\s+", " ", text).strip()


class _ReadableTextParser(HTMLParser):
    """Collect title, meta description, and paragraph text from HTML."""

    SKIP_TAGS = {
        "script",
        "style",
        "noscript",
        "svg",
        "nav",
        "header",
        "footer",
        "aside",
        "form",
        "button",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.description = ""
        self.paragraphs: list[str] = []
        self._in_title = False
        self._skip_depth = 0
        self._in_paragraph = False
        self._paragraph_parts: list[str] = []
        self._all_parts: list[str] = []

    def _maybe_description(self, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {
            key.lower(): (value or "") for key, value in attrs
        }
        name = (
            attr_map.get("name") or attr_map.get("property") or ""
        ).lower()
        content = attr_map.get("content") or ""
        if (
            content
            and not self.description
            and name
            in {
                "description",
                "og:description",
                "twitter:description",
            }
        ):
            self.description = _normalize(content)

    def _finish_paragraph(self) -> None:
        if not self._in_paragraph:
            return
        text = _normalize(" ".join(self._paragraph_parts))
        self._in_paragraph = False
        self._paragraph_parts = []
        if len(text) >= 40:
            self.paragraphs.append(text)

    def handle_starttag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = True
            return
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
            return
        if tag == "meta":
            self._maybe_description(attrs)
            return
        if tag == "p":
            # Some pages omit </p>; finalize the previous paragraph first.
            self._finish_paragraph()
            self._in_paragraph = True
            self._paragraph_parts = []
        elif tag == "br" and self._in_paragraph:
            self._paragraph_parts.append(" ")

    def handle_startendtag(
        self,
        tag: str,
        attrs: list[tuple[str, str | None]],
    ) -> None:
        if tag.lower() == "meta":
            self._maybe_description(attrs)

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag == "title":
            self._in_title = False
            return
        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if tag == "p":
            self._finish_paragraph()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._skip_depth > 0:
            return
        self._all_parts.append(data)
        if self._in_paragraph:
            self._paragraph_parts.append(data)


def _extract_article_text(html: str, max_chars: int = MAX_TEXT_CHARS) -> dict[str, str]:
    """Extract title, description, and readable text from an HTML page."""
    parser = _ReadableTextParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception:
        # Malformed HTML should not crash the analysis; use whatever parsed.
        pass
    parser._finish_paragraph()

    title = _normalize(" ".join(parser.title_parts))[:300]
    description = parser.description[:600]

    paragraph_text = "\n".join(parser.paragraphs).strip()
    fallback_text = _normalize(" ".join(parser._all_parts))

    # Prefer actual article paragraphs. If the page did not use <p> tags,
    # fall back to the visible text collected outside skipped tags.
    text = paragraph_text
    if len(text) < 120:
        text = fallback_text or paragraph_text
    text = re.sub(r"\n{2,}", "\n", text).strip()[:max_chars]

    return {
        "title": title,
        "description": description,
        "text": text,
    }


def _is_safe_public_url(url: str) -> bool:
    """
    Allow only http(s) URLs whose host resolves to public IP addresses.
    This blocks localhost / private-network URLs (basic SSRF protection).
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False
        if parsed.username or parsed.password:
            return False

        host = parsed.hostname
        if not host or host.lower() == "localhost":
            return False

        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        addresses = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )

        for info in addresses:
            raw_ip = info[4][0].split("%")[0]
            ip = ipaddress.ip_address(raw_ip)
            if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
                ip = ip.ipv4_mapped
            if not ip.is_global:
                return False

        return True
    except (ValueError, socket.gaierror, OSError):
        return False


def _download_html(url: str) -> tuple[str | None, str | None]:
    """
    Download a public HTML page.
    Returns (html, error). On failure html is None and error explains why.
    """
    current_url = url

    try:
        with httpx.Client(
            timeout=REQUEST_TIMEOUT,
            follow_redirects=False,
            headers=REQUEST_HEADERS,
        ) as client:
            for _ in range(MAX_REDIRECTS + 1):
                if not _is_safe_public_url(current_url):
                    return None, "URL is not a public http(s) address"

                try:
                    with client.stream("GET", current_url) as response:
                        if response.status_code in REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                return None, "redirect without location"
                            current_url = urljoin(current_url, location)
                            continue

                        if response.status_code != 200:
                            return None, f"HTTP {response.status_code}"

                        content_type = (
                            response.headers.get("content-type") or ""
                        ).lower()
                        if content_type and not any(
                            marker in content_type
                            for marker in ALLOWED_CONTENT_MARKERS
                        ):
                            return (
                                None,
                                f"unsupported content type: {content_type[:60]}",
                            )

                        chunks: list[bytes] = []
                        total = 0
                        for chunk in response.iter_bytes():
                            if not chunk:
                                continue
                            remaining = MAX_BYTES - total
                            if remaining <= 0:
                                break
                            piece = chunk[:remaining]
                            chunks.append(piece)
                            total += len(piece)
                            if total >= MAX_BYTES:
                                break

                        raw = b"".join(chunks)
                        encoding = response.encoding or "utf-8"
                        try:
                            html = raw.decode(encoding, errors="replace")
                        except LookupError:
                            html = raw.decode("utf-8", errors="replace")
                        return html, None

                except httpx.TimeoutException:
                    return None, "request timed out"
                except httpx.HTTPError as exc:
                    return None, f"request failed: {exc}"

    except Exception as exc:  # Defensive: never break the analysis
        return None, f"request failed: {exc}"

    return None, "too many redirects"


def fetch_article_content(
    url: str | None,
    max_chars: int = MAX_TEXT_CHARS,
) -> dict[str, Any]:
    """
    Fetch a news article URL and return readable text.

    Always returns a dict:
      {
        "ok": bool,
        "title": str,
        "description": str,
        "text": str,
        "error": str | None,
      }
    """
    if not isinstance(url, str) or not url.strip():
        return {
            "ok": False,
            "title": "",
            "description": "",
            "text": "",
            "error": "missing article URL",
        }

    try:
        html, error = _download_html(url.strip())
        if error is not None or html is None:
            return {
                "ok": False,
                "title": "",
                "description": "",
                "text": "",
                "error": error or "download failed",
            }

        extracted = _extract_article_text(html, max_chars=max_chars)
        if not extracted["text"] and not extracted["description"]:
            return {
                "ok": False,
                "title": extracted["title"],
                "description": "",
                "text": "",
                "error": "no readable article text found",
            }

        return {
            "ok": True,
            "title": extracted["title"],
            "description": extracted["description"],
            "text": extracted["text"] or extracted["description"],
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "title": "",
            "description": "",
            "text": "",
            "error": f"article extraction failed: {exc}",
        }
