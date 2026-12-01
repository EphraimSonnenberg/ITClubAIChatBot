"""MyInstants (www.myinstants.com) sound buttons for Steve.

Discord's soundboard only has the server's own sounds and Discord's
defaults; MyInstants has hundreds of thousands of meme sounds. Steve can't
add those to the soundboard, so he plays them through his own voice
connection instead, the same way he speaks.

    search("vine boom")      -> [Instant(name, path), ...]
    fetch("vine boom")       -> (Instant, local mp3 path) for the top result
    fetch("/media/sounds/vine-boom.mp3")   -> that exact sound

The AI asks for one with a soundboard tag like [sound: myinstants: vine boom];
query_of() picks the search words out of that name.
"""

import html
import os
import re
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from collections import OrderedDict, namedtuple

from state import BASE

SITE = "https://www.myinstants.com"
PREFIX = "myinstants:"          # sound names starting with this are MyInstants searches
CACHE_DIR = BASE / "myinstants-cache"
MAX_BYTES = 3_000_000           # skip anything bigger: a sound button, not a song
MAX_CACHED_FILES = 300
SEARCH_TTL = 600                # seconds a search result is reused (autocomplete hits it a lot)
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; SteveBot/1.0)"}

Instant = namedtuple("Instant", "name path")   # path: "/media/sounds/<file>.mp3"

# Every result on a search page is a play button followed by its title link:
#   <button ... onclick="play('/media/sounds/vine-boom.mp3', ...)" ...>
#   ... <a href="/en/instant/..." class="instant-link ...">VINE BOOM SOUND</a>
_RESULT_RE = re.compile(
    r"play\('(/media/sounds/[^'\s]+?)'.*?class=\"instant-link[^\"]*\">([^<]*)</a>", re.S)
_SOUND_PATH_RE = re.compile(r"^/media/sounds/[\w.\-%]+\.mp3$", re.I)

_searches = OrderedDict()       # query -> (monotonic time, [Instant])
_lock = threading.Lock()


def query_of(name):
    """The search words in a "myinstants: ..." sound name, or None if the
    name isn't a MyInstants one."""
    if not isinstance(name, str) or not name.lower().startswith(PREFIX):
        return None
    return name[len(PREFIX):].strip() or None


def is_sound_path(text):
    return bool(_SOUND_PATH_RE.match(text or ""))


def _get(url, timeout, limit=None):
    req = urllib.request.Request(url, headers=_HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(limit) if limit else resp.read()


def parse_results(page):
    out, seen = [], set()
    for path, name in _RESULT_RE.findall(page):
        if is_sound_path(path) and path not in seen:
            seen.add(path)
            out.append(Instant(html.unescape(name).strip() or path.rsplit("/", 1)[-1], path))
    return out


def search(query, timeout=5.0):
    """MyInstants search results for `query`, best match first (cached)."""
    query = " ".join((query or "").split()).lower()
    if not query:
        return []
    now = time.monotonic()
    with _lock:
        hit = _searches.get(query)
        if hit and now - hit[0] < SEARCH_TTL:
            _searches.move_to_end(query)
            return hit[1]
    url = f"{SITE}/en/search/?name={urllib.parse.quote_plus(query)}"
    results = parse_results(_get(url, timeout).decode("utf-8", "replace"))
    with _lock:
        _searches[query] = (now, results)
        while len(_searches) > 200:
            _searches.popitem(last=False)
    return results


def download(path, folder=None, timeout=10.0):
    """Local copy of a /media/sounds/... file, downloaded once."""
    if not is_sound_path(path):
        raise ValueError(f"not a MyInstants sound: {path!r}")
    folder = CACHE_DIR if folder is None else folder
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, urllib.parse.unquote(path.rsplit("/", 1)[-1]))
    if os.path.exists(dest):
        os.utime(dest)            # recently used: keep it when pruning
        return dest
    data = _get(SITE + path, timeout, limit=MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{path} is too big for a sound effect")
    fd, tmp = tempfile.mkstemp(dir=folder, suffix=".part")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, dest)         # never leaves a half-written file behind
    _prune(folder)
    return dest


def _prune(folder):
    files = [os.path.join(folder, f) for f in os.listdir(folder) if f.endswith(".mp3")]
    if len(files) <= MAX_CACHED_FILES:
        return
    files.sort(key=os.path.getmtime)
    for f in files[:len(files) - MAX_CACHED_FILES]:
        try:
            os.unlink(f)
        except OSError:
            pass


def fetch(what, folder=None):
    """(Instant, local file) for a sound path or the top result of a search.
    Raises LookupError when a search finds nothing."""
    what = (what or "").strip()
    if is_sound_path(what):
        instant = Instant(what.rsplit("/", 1)[-1].rsplit(".", 1)[0], what)
    else:
        results = search(what)
        if not results:
            raise LookupError(f"no MyInstants sound found for {what!r}")
        instant = results[0]
    return instant, download(instant.path, folder)
