"""Optional web access for Steve (config.json -> "web").

When enabled, any prompt going into the AI gets augmented:
  - contains a URL           -> the page text is fetched and attached
  - "look up X" / "search X" / "google X" -> DuckDuckGo results attached

Only public internet addresses are fetched, so chat can't make Steve poke
around the local network: every address a host name resolves to must be
globally routable (ip.is_global - this refuses LAN, loopback, link-local,
CGNAT/Tailscale 100.64.0.0/10 and other reserved ranges). Redirects are
followed by hand, at most MAX_REDIRECTS hops, and every hop is checked the
same way. The connection goes to the exact IP that was checked, so a DNS
answer that changes between the check and the connect (DNS rebinding)
can't sneak a private address in.
"""

import http.client
import ipaddress
import re
import socket
import ssl
import urllib.parse
from html import unescape

from state import load_config

URL_RE = re.compile(r"https?://[^\s\]>\"']+")
SEARCH_RE = re.compile(r"\b(?:look up|search(?: for| up)?|google)[:\s]+(.{3,200})", re.I)
TAG_RE = re.compile(r"<[^>]+>")
# a real browser UA - DDG serves bot-detection pages to obvious bots
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"}
MAX_REDIRECTS = 3
REDIRECT_CODES = (301, 302, 303, 307, 308)


class BlockedURL(Exception):
    """The URL (or a redirect it led to) points somewhere private/local."""


def _cfg():
    return load_config().get("web", {})


def _ip_ok(addr):
    """True only for globally routable addresses."""
    try:
        ip = ipaddress.ip_address(str(addr).split("%", 1)[0])
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped:          # ::ffff:10.0.0.1 -> 10.0.0.1
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _resolve(host, port):
    """Resolve host and return the list of IPs to try, in resolver order.
    Raises BlockedURL if the host is empty/localhost, can't be resolved, or
    ANY of its addresses isn't public (a mixed public/private answer is
    refused outright)."""
    if not host or host.lower().rstrip(".") == "localhost":
        raise BlockedURL(f"refused host {host!r}")
    infos = None
    for _ in (1, 2):        # retry once - transient DNS failure != private
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            break
        except OSError:
            continue
    if not infos:
        raise BlockedURL(f"could not resolve {host!r}")    # fail closed
    addrs = list(dict.fromkeys(info[4][0] for info in infos))     # dedupe, keep order
    bad = [a for a in addrs if not _ip_ok(a)]
    if bad:
        raise BlockedURL(f"{host!r} resolves to non-public address {bad[0]}")
    return addrs


def _blocked(url):
    """True if the URL points anywhere private/local (kept for callers that
    only want a yes/no)."""
    try:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https"):
            return True
        _resolve(u.hostname or "", u.port or (443 if u.scheme == "https" else 80))
        return False
    except (BlockedURL, ValueError):
        return True


def _connect_any(ips, port, timeout):
    """TCP-connect to the first of the already-checked IPs that answers
    (like socket.create_connection does for a host name, minus the second
    DNS lookup)."""
    err = None
    for ip in ips:
        try:
            return socket.create_connection((ip, port), timeout)
        except OSError as e:
            err = e
    raise err or OSError("no address to connect to")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that talks to fixed, already-checked IPs while still
    sending the original host name in the Host header."""

    def __init__(self, host, ips, port, timeout):
        super().__init__(host, port, timeout=timeout)
        self._ips = ips

    def connect(self):
        self.sock = _connect_any(self._ips, self.port, self.timeout)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Same for HTTPS: TCP to a checked IP, TLS SNI + certificate check
    against the original host name."""

    def __init__(self, host, ips, port, timeout):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._ips = ips

    def connect(self):
        sock = _connect_any(self._ips, self.port, self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def _open(url, timeout):
    """One request, no redirect handling. Returns (conn, response)."""
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https"):
        raise BlockedURL(f"refused scheme {u.scheme!r}")
    host = u.hostname or ""
    port = u.port or (443 if u.scheme == "https" else 80)
    ips = _resolve(host, port)
    cls = _PinnedHTTPSConnection if u.scheme == "https" else _PinnedHTTPConnection
    conn = cls(host, ips, port, timeout)
    path = u.path or "/"
    if u.query:
        path += "?" + u.query
    try:
        conn.request("GET", path, headers=dict(UA))
        return conn, conn.getresponse()
    except Exception:
        conn.close()
        raise


def _get(url, timeout, limit=500_000):
    """GET a page, following up to MAX_REDIRECTS redirects, each re-checked.
    Returns the text, or None for non-text content. Raises BlockedURL for a
    private target and OSError/HTTPException for network or HTTP errors."""
    for _ in range(MAX_REDIRECTS + 1):
        conn, r = _open(url, timeout)
        try:
            if r.status in REDIRECT_CODES:
                loc = r.getheader("Location")
                if not loc:
                    raise http.client.HTTPException(f"redirect {r.status} without Location")
                url = urllib.parse.urljoin(url, loc.strip())
                continue
            if r.status >= 400:
                raise http.client.HTTPException(f"HTTP {r.status} from {url}")
            ctype = r.getheader("Content-Type", "text/html") or "text/html"
            if "text" not in ctype and "json" not in ctype:
                return None
            return r.read(limit).decode("utf-8", "replace")
        finally:
            conn.close()
    raise http.client.HTTPException(f"too many redirects (more than {MAX_REDIRECTS})")


def _strip_html(html):
    html = re.sub(r"(?is)<(script|style|noscript).*?</\1>", " ", html)
    return re.sub(r"\s+", " ", unescape(TAG_RE.sub(" ", html))).strip()


def fetch_page(url, max_chars, timeout):
    try:
        html = _get(url, timeout)
    except BlockedURL as e:
        print(f"[web] blocked private/local url: {url} ({e})")
        return None
    return _strip_html(html)[:max_chars] if html else None


_ROW_RE = re.compile(r"(?is)<tr([^>]*)>(.*?)</tr>")
_LINK_RE = re.compile(r"""(?is)<a[^>]*href=["']([^"']+)["'][^>]*class=["']result-link["'][^>]*>(.*?)</a>""")
_SNIPPET_RE = re.compile(r"""(?is)<td[^>]*class=["']result-snippet["'][^>]*>(.*?)</td>""")


def _real_url(href):
    """DDG lite links go through //duckduckgo.com/l/?uddg=<real url>."""
    href = unescape(href)
    if href.startswith("//"):
        href = "https:" + href
    u = urllib.parse.urlparse(href)
    if u.hostname and u.hostname.endswith("duckduckgo.com") and u.path.startswith("/l/"):
        target = urllib.parse.parse_qs(u.query).get("uddg", [""])[0]
        if target:
            return target
    return href


def parse_ddg_lite(html, limit=8):
    """DuckDuckGo lite results page -> [{"title", "url", "snippet"}], ads
    (rows marked result-sponsored, and anything pointing back at
    duckduckgo.com) left out."""
    results = []
    current = None
    for attrs, row in _ROW_RE.findall(html):
        if "result-sponsored" in attrs:
            current = None
            continue
        m = _LINK_RE.search(row)
        if m:
            url = _real_url(m.group(1))
            host = (urllib.parse.urlparse(url).hostname or "").lower()
            if not host or host.endswith("duckduckgo.com"):
                current = None
                continue
            current = {"title": _strip_html(m.group(2)), "url": url, "snippet": ""}
            results.append(current)
            if len(results) >= limit:
                break
            continue
        m = _SNIPPET_RE.search(row)
        if m and current is not None and not current["snippet"]:
            current["snippet"] = _strip_html(m.group(1))
    return results


def search_results(query, timeout, limit=8):
    url = "https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote(query)
    html = _get(url, timeout)
    return parse_ddg_lite(html or "", limit)


def search_web(query, max_chars, timeout):
    results = search_results(query, timeout, limit=5)
    lines = [f"- {r['title']}: {r['snippet']}" for r in results if r["title"]]
    return "\n".join(lines)[:max_chars] or None


# ---------------- tools the AI can call on its own ----------------

TOOL_SPECS = [
    {
        "name": "web_search",
        "description": (
            "Search the web (DuckDuckGo). Use it whenever the answer depends on current or "
            "specific facts you aren't sure of: prices, releases, versions, news, docs, error "
            "messages, specs. Returns titles, URLs and snippets; open the most promising "
            "result with fetch_url when the snippet isn't enough."),
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "What to search for"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "fetch_url",
        "description": (
            "Read the text of a public web page (http/https). Use it for links people paste "
            "and for search results worth reading in full. Private/LAN addresses are refused."),
        "input_schema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "Full http(s) URL"}},
            "required": ["url"],
            "additionalProperties": False,
        },
    },
]


def tools_enabled():
    """Web tools are on when web access is on and web.autoSearch isn't false."""
    cfg = _cfg()
    return bool(cfg.get("enabled", True)) and bool(cfg.get("autoSearch", True))


def run_tool(name, args):
    """Run one AI tool call. Returns (text, is_error); never raises."""
    cfg = _cfg()
    timeout = int(cfg.get("timeout", 10))
    page_chars = int(cfg.get("toolMaxChars", 6000))
    args = args if isinstance(args, dict) else {}
    try:
        if name == "web_search":
            query = str(args.get("query") or "").strip()
            if not query:
                return "web_search needs a query", True
            results = search_results(query, timeout)
            print(f"[web] tool search '{query}' -> {len(results)} results")
            if not results:
                return f"No results for {query!r}.", False
            return "\n\n".join(f"{i}. {r['title']}\n{r['url']}\n{r['snippet']}"
                               for i, r in enumerate(results, 1)), False
        if name == "fetch_url":
            url = str(args.get("url") or "").strip()
            if not URL_RE.fullmatch(url):
                return "fetch_url needs a full http(s) URL", True
            try:
                html = _get(url, timeout)
            except BlockedURL:
                print(f"[web] tool fetch blocked: {url}")
                return "That address is private/local and can't be fetched.", True
            if not html:
                return "That page isn't text (or is empty).", True
            text = _strip_html(html)[:page_chars]
            print(f"[web] tool fetched {url} ({len(text)} chars)")
            return text or "The page had no readable text.", False
        return f"Unknown tool {name!r}", True
    except Exception as e:
        print(f"[web] tool {name} error: {e}")
        return f"{name} failed: {e}", True


def augment(prompt):
    """Return extra web context for this prompt, or None."""
    cfg = _cfg()
    # default true to match config.example.json and the admin UI's checkbox
    # (both treat "unset" as enabled) - a config missing the web block
    # entirely shouldn't silently disable web access
    if not cfg.get("enabled", True):
        return None
    max_chars = int(cfg.get("maxChars", 2000))
    timeout = int(cfg.get("timeout", 10))

    m = URL_RE.search(prompt)
    if m:
        url = m.group(0).rstrip(".,)")
        try:
            text = fetch_page(url, max_chars, timeout)
            if text:
                print(f"[web] fetched {url} ({len(text)} chars)")
                return f"[Content of {url}]: {text}"
        except Exception as e:
            print(f"[web] fetch error: {e}")
        return None

    m = SEARCH_RE.search(prompt)
    if m:
        query = m.group(1).strip(" ?!.\"'")
        try:
            results = search_web(query, max_chars, timeout)
            if results:
                print(f"[web] searched '{query}'")
                return f'[Web search results for "{query}"]:\n{results}'
        except Exception as e:
            print(f"[web] search error: {e}")
    return None
