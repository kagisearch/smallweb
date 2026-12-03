import atexit
import functools
import hashlib
import json
import logging
import math
import os
import random
import re
import unicodedata
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from html import escape
from typing import NamedTuple
from urllib.parse import parse_qs, urlencode, urlparse

import fastfeedparser
import numpy as np
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from feedwerk.atom import AtomFeed
from flask import (
    Flask,
    Response,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
)
from werkzeug.middleware.proxy_fix import ProxyFix

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class FeedEntry(NamedTuple):
    link: str
    title: str
    author: str
    description: str
    updated: datetime
    categories: list
    feed_url: str = ""
    # Precomputed search fields. Built once at ingest in update_entries() so the
    # per-entry filter is just set/substring lookups instead of unicode folding
    # and regex tokenization on every request.
    search_haystack: str = ""
    search_title_tokens: frozenset = frozenset()
    search_rest_tokens: frozenset = frozenset()
    search_link: str = ""


API_BASE = "https://kagi.com/api/v1/smallweb/feed"

# Category definitions — slug → label · description · emoji
CATEGORIES = OrderedDict(
    [
        (
            "ai",
            (
                "AI",
                "LLMs · agents · prompts · AI ethics · AI safety",
                "✨",
            ),
        ),
        (
            "programming",
            (
                "Programming",
                "Code · frameworks · devtools · APIs · tutorials · open source",
                "🧩",
            ),
        ),
        (
            "tech",
            (
                "Technology",
                "Tech news · gadgets · apps · platforms · social media",
                "\U0001f4f1",
            ),
        ),
        (
            "infra",
            (
                "Sysadmin & Security",
                "Servers · cloud · containers · networking · infosec · privacy",
                "\U0001f6e1\ufe0f",
            ),
        ),
        (
            "web",
            (
                "Web & Internet",
                "The open web · RSS · blogging · IndieWeb · web standards",
                "\U0001f578\ufe0f",
            ),
        ),
        (
            "hardware",
            ("Hardware", "Electronics · home lab · PCB design · keyboards · audio gear", "🎛️"),
        ),
        (
            "diy",
            (
                "DIY & Making",
                "Woodworking · metalworking · 3D printing · home · maker",
                "\U0001f6e0\ufe0f",
            ),
        ),
        (
            "retro",
            (
                "Retro",
                "Vintage computers · DOS · BBS · demoscene · old software",
                "\U0001f4be",
            ),
        ),
        (
            "science",
            (
                "Science",
                "Physics · biology · math · space · climate · research",
                "⚛️",
            ),
        ),
        (
            "humanities",
            (
                "Humanities",
                "History · philosophy · linguistics · archaeology · classics",
                "\U0001f3fa",
            ),
        ),
        (
            "education",
            (
                "Education",
                "Teaching · pedagogy · assessment · higher ed · edtech",
                "\U0001f393",
            ),
        ),
        (
            "essays",
            (
                "Essays",
                "Long-form reflective writing that defies topic categories",
                "\U0001fab6",
            ),
        ),
        (
            "art",
            (
                "Art",
                "Visual art · illustration · architecture · creative writing",
                "🌊",
            ),
        ),
        (
            "design",
            (
                "Design & UX",
                "UX · UI · typography · graphic design · accessibility",
                "\U0001f4d0",
            ),
        ),
        (
            "photography",
            (
                "Photography",
                "Photographic craft · technique · gear · film · photo essays",
                "🌄",
            ),
        ),
        (
            "books",
            (
                "Books & Reading",
                "Book reviews · novels · reading logs · comics · manga",
                "\U0001f4da",
            ),
        ),
        (
            "music",
            (
                "Music",
                "Albums · songs · artists · playlists · concerts",
                "\U0001f3b5",
            ),
        ),
        (
            "screen",
            (
                "Film & TV",
                "Movies · TV series · reviews · animation · theater",
                "\U0001f3ac",
            ),
        ),
        (
            "gaming",
            (
                "Games",
                "Video games · board games · tabletop RPGs · game dev",
                "🕹️",
            ),
        ),
        (
            "politics",
            (
                "Politics & Society",
                "Government · legislation · world affairs · civil rights",
                "🎤",
            ),
        ),
        (
            "economy",
            (
                "Economy",
                "Markets · finance · labor economics · trade · analysis",
                "🎲",
            ),
        ),
        (
            "work",
            (
                "Work & Business",
                "Careers · management · startups · freelancing · indie business",
                "\U0001f4bc",
            ),
        ),
        (
            "life",
            (
                "Life & Personal",
                "Diary · weeknotes · monthly recaps · parenting · pets",
                "☀️",
            ),
        ),
        (
            "food",
            (
                "Food & Drink",
                "Recipes · cooking · restaurants · coffee · wine · baking",
                "🧑‍🍳",
            ),
        ),
        (
            "travel",
            (
                "Travel & Outdoors",
                "Trip reports · hiking · nature · birdwatching · gardening",
                "✈️",
            ),
        ),
        (
            "health",
            (
                "Health & Fitness",
                "Fitness · nutrition · mental health · longevity",
                "🏃",
            ),
        ),
        (
            "links",
            (
                "Links & Roundups",
                "Link roundups · bookmarks · reading lists",
                "\U0001f517",
            ),
        ),
        (
            "uncategorized",
            (
                "Uncategorized",
                "Posts that don\u2019t fit neatly into any topic",
                "\U0001f4c2",
            ),
        ),
        ("spam", ("Spam", "Suspected spam or low-quality content", "\U0001f6ab")),
    ]
)

# Groups for dropdown display
CATEGORY_GROUPS = OrderedDict(
    [
        (
            "Tech & Science",
            [
                "ai",
                "science",
                "programming",
                "diy",
                "tech",
                "hardware",
                "infra",
                "web",
            ],
        ),
        (
            "Culture & Creative",
            [
                "art",
                "design",
                "essays",
                "humanities",
                "retro",
                "photography",
                "books",
                "music",
                "screen",
                "gaming",
            ],
        ),
        (
            "Life & World",
            [
                "life",
                "food",
                "travel",
                "politics",
                "economy",
                "education",
                "work",
                "health",
            ],
        ),
        ("Other", ["links", "uncategorized"]),
    ]
)

# Remap legacy category slugs from the feed API
CATEGORY_REMAP = {"sysadmin": "infra", "security": "infra", "society": "politics"}

liked_feed = None  # Initialize the variable to store the liked Atom feed
opml_cache = None  # will hold generated OPML xml

# NOTE(z64): List of emotes that can be used for likes.
# Used to build the list in the template, and perform validation on the server.
like_emoji_list = [
    "👍",
    "😍",
    "😀",
    "😘",
    "😆",
    "😜",
    "🫶",
    "😂",
    "😱",
    "🤔",
    "👏",
    "🚀",
    "🥳",
    "🔥",
]

# --- Backend seen-cookie dedup ------------------------------------------------
SEEN_COOKIE = "seen"
SEEN_MAX = 100


def _https_url(link):
    """Return the URL form that can be embedded from the HTTPS app."""
    return link.replace("http://", "https://", 1) if link.startswith("http://") else link


def _url_key(url):
    """Canonical identity used when HTTP feed links are displayed as HTTPS."""
    return _https_url(url or "")


def _urls_match(left, right):
    return _url_key(left) == _url_key(right)


def _hash_url(url):
    """8-char hex hash for compact cookie storage."""
    return hashlib.md5(_url_key(url).encode()).hexdigest()[:8]


def _get_seen(req):
    """Read seen hashes from cookie as a set."""
    raw = req.cookies.get(SEEN_COOKIE, "")
    return set(raw.split(",")) if raw else set()


def _is_prefetch():
    """Detect prefetch / prerender requests (browsers send Sec-Purpose header)."""
    purpose = request.headers.get("Sec-Purpose", "") or request.headers.get("Purpose", "")
    return "prefetch" in purpose.lower() or "prerender" in purpose.lower()


def _set_seen_cookie(response, seen, new_url):
    """Append new_url hash to seen cookie, keeping last SEEN_MAX entries.

    Skips the update for prefetch/prerender requests to avoid a race condition
    where the speculative request overwrites the cookie set by the main navigation.
    """
    if _is_prefetch():
        return response
    h = _hash_url(new_url)
    seen_list = [x for x in seen if x and x != h]
    seen_list.append(h)
    if len(seen_list) > SEEN_MAX:
        seen_list = seen_list[-SEEN_MAX:]
    response.set_cookie(SEEN_COOKIE, ",".join(seen_list), max_age=86400, samesite="Lax")
    return response


# --- Embeddings for "Show similar" ------------------------------------------
embeddings_cache = {}  # url → set (for membership checks only)
_emb_matrix = None     # normalized numpy matrix (N x dim), float32
_emb_urls = []         # url list aligned with matrix rows
_emb_url_to_idx = {}   # url → row index


def _build_embedding_matrix(emb):
    """Build a pre-normalized numpy matrix from the raw embeddings dict."""
    global _emb_matrix, _emb_urls, _emb_url_to_idx
    urls = list(emb.keys())
    mat = np.array([emb[u] for u in urls], dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    mat /= norms
    _emb_matrix = mat
    _emb_urls = urls
    _emb_url_to_idx = {u: i for i, u in enumerate(urls)}


def update_embeddings():
    """Fetch pre-computed embeddings from the API."""
    global embeddings_cache
    try:
        resp = requests.get(
            API_BASE + "/embeddings", timeout=30
        )
        resp.raise_for_status()
        data = resp.json()
        emb = data.get("embeddings", {})
        if emb:
            embeddings_cache = emb
            _build_embedding_matrix(emb)
            logger.info("Loaded %d embeddings", len(emb))
    except Exception as e:
        logger.error("Failed to fetch embeddings: %s", e)


def find_similar(url, seen, cache):
    """Find the most similar unseen entry to `url` using cached embeddings."""
    idx = _emb_url_to_idx.get(url)
    if idx is None or _emb_matrix is None:
        return None

    scores = _emb_matrix @ _emb_matrix[idx]
    scores[idx] = -1.0  # exclude self

    entry_map = {e.link: e for e in cache}
    order = np.argsort(scores)[::-1]
    for i in order:
        candidate_url = _emb_urls[i]
        if candidate_url not in entry_map:
            continue
        if _hash_url(candidate_url) not in seen:
            return entry_map[candidate_url]

    return None


def generate_liked_feed():
    """Generate Atom feed for liked posts."""
    global liked_feed
    liked_feed = AtomFeed(
        "Kagi Small Web Liked", feed_url="https://kagi.com/smallweb/liked"
    )
    for entry in urls_liked_cache:
        liked_feed.add(
            title=entry.title,
            content=entry.description,
            content_type="html",
            url=entry.link,
            updated=entry.updated,
            author=entry.author,
        )


def _find_feed_file(name):
    """Locate a feed list file (check CWD first, then parent for local dev)."""
    for path in (name, os.path.join("..", name)):
        if os.path.isfile(path):
            return path
    return None


def _build_opml_outline(feed_url):
    """Build an OPML outline element from a simple feed URL."""
    parsed = urlparse(feed_url)
    domain = parsed.hostname or ""
    domain = domain.removeprefix("www.")
    html_url = f"{parsed.scheme}://{parsed.hostname}"
    safe = escape(domain, quote=True)
    return (
        f'    <outline text="{safe}" title="{safe}" '
        f'type="rss" xmlUrl="{escape(feed_url, quote=True)}" '
        f'htmlUrl="{escape(html_url, quote=True)}"/>'
    )


def generate_opml_feed() -> str:
    """Return OPML subscription list built from the curated feed URL files."""
    outlines = []

    # Blog feeds — one URL per line
    path = _find_feed_file("smallweb.txt")
    if path:
        with open(path) as f:
            for line in f:
                feed_url = line.split("#")[0].strip()
                if feed_url:
                    outlines.append(_build_opml_outline(feed_url))

    # YouTube feeds — format: URL # Channel Name https://...
    path = _find_feed_file("smallyt.txt")
    if path:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split("#", 1)
                feed_url = parts[0].strip()
                if not feed_url:
                    continue
                # Extract channel name and URL from comment
                title = "YouTube"
                html_url = "https://www.youtube.com"
                if len(parts) > 1:
                    comment = parts[1].strip()
                    # "Channel Name https://www.youtube.com/channel/XXX"
                    idx = comment.find("https://")
                    if idx > 0:
                        title = comment[:idx].strip()
                        html_url = comment[idx:].strip()
                    elif comment:
                        title = comment.strip()
                safe = escape(title, quote=True)
                outlines.append(
                    f'    <outline text="{safe}" title="{safe}" '
                    f'type="rss" xmlUrl="{escape(feed_url, quote=True)}" '
                    f'htmlUrl="{escape(html_url, quote=True)}"/>'
                )

    # Comic feeds — one URL per line
    path = _find_feed_file("smallcomic.txt")
    if path:
        with open(path) as f:
            for line in f:
                feed_url = line.split("#")[0].strip()
                if feed_url:
                    outlines.append(_build_opml_outline(feed_url))

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<opml version="1.0">\n'
        "  <head>\n"
        "    <title>Kagi Small Web OPML</title>\n"
        "  </head>\n"
        "  <body>\n" + "\n".join(outlines) + "\n  </body>\n</opml>"
    )


DIR_DATA = "data"
if not os.path.isdir(DIR_DATA):
    os.makedirs(DIR_DATA)
PATH_LIKES = os.path.join(DIR_DATA, "likes.json")
# Keep the legacy filename in sync while older deployments/rollbacks still
# expect favorites.json on disk.
PATH_FAVORITES_LEGACY = os.path.join(DIR_DATA, "favorites.json")
PATH_NOTES = os.path.join(DIR_DATA, "notes.json")
PATH_FLAGGED = os.path.join(DIR_DATA, "flagged_content.json")


def serialize_notes(notes: dict) -> dict:
    """Convert notes_dict to JSON-serializable format (datetime -> ISO string)."""
    return {
        url: [[content, ts.isoformat()] for content, ts in entries]
        for url, entries in notes.items()
    }


def deserialize_notes(data: dict) -> dict:
    """Convert JSON data back to notes_dict format (ISO string -> datetime)."""
    return {
        url: [(content, datetime.fromisoformat(ts)) for content, ts in entries]
        for url, entries in data.items()
    }


def _load_json(path, deserializer=None):
    """Load JSON data from path, applying optional deserializer."""
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if deserializer:
                data = deserializer(data)
            logger.info("Loaded %s (%d entries)", path, len(data))
            return data
    except Exception as e:
        logger.error("Failed to load %s: %s", path, e)
        return None


def save_likes():
    """Persist likes to the canonical file and the legacy favorites file."""
    payload = {u: dict(emojis) for u, emojis in likes_dict.items()}
    for path in [PATH_LIKES, PATH_FAVORITES_LEGACY]:
        try:
            with open(path, "w", encoding="utf-8") as file:
                json.dump(payload, file)
        except OSError as e:
            logger.error("Cannot write likes file %s: %s", path, e)


def _rebuild_liked_cache():
    """Refresh the cached liked entries and Atom feed."""
    global urls_liked_cache
    urls_liked_cache = [e for e in (urls_cache + urls_yt_cache) if e.link in likes_dict]
    generate_liked_feed()


def _apply_like(url, emoji="👍", count=1):
    """Apply one or more reactions to a URL and persist the result."""
    global likes_dict, time_saved_likes

    entry = likes_dict.get(url)
    if not isinstance(entry, OrderedDict):
        entry = OrderedDict()

    if emoji not in entry and len(entry) >= 3:
        entry.popitem(last=False)

    entry[emoji] = entry.get(emoji, 0) + count
    likes_dict[url] = entry

    _rebuild_liked_cache()

    # Save to disk immediately (multi-instance deployment requires immediate persistence)
    time_saved_likes = datetime.now()
    save_likes()

    return entry


def _apply_unlike(url, emoji="👍"):
    """Remove one reaction from a URL and persist the result."""
    global time_saved_likes

    entry = likes_dict.get(url, OrderedDict())
    if emoji not in entry:
        return entry

    if entry[emoji] <= 1:
        del entry[emoji]
    else:
        entry[emoji] -= 1
    if not entry:
        del likes_dict[url]

    _rebuild_liked_cache()

    time_saved_likes = datetime.now()
    save_likes()

    return entry


def time_ago(timestamp):
    delta = datetime.now() - timestamp
    seconds = delta.total_seconds()

    if seconds < 60:
        return "now"
    elif seconds < 3600:
        return f"{int(seconds // 60)} minutes"
    elif seconds < 86400:
        return f"{int(seconds // 3600)} hours"
    else:
        return f"{int(seconds // 86400)} days"


_TAG_RE = re.compile(r"<[^>]+>")


def river_date(timestamp):
    """Format date for river cards: '2h ago', 'Mar 22', 'Jan 5, 2025'."""
    now = datetime.now()
    delta = now - timestamp
    seconds = delta.total_seconds()
    if seconds < 3600:
        mins = max(1, int(seconds // 60))
        return f"{mins}m ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)}h ago"
    if timestamp.year == now.year:
        return timestamp.strftime("%b %-d")
    return timestamp.strftime("%b %-d, %Y")


def make_excerpt(html, max_len=200):
    """Strip HTML tags and truncate at word boundary."""
    text = _TAG_RE.sub("", html or "")
    text = " ".join(text.split())  # collapse whitespace
    if len(text) <= max_len:
        return text
    truncated = text[:max_len]
    # cut at last space to avoid mid-word truncation
    last_space = truncated.rfind(" ")
    if last_space > max_len // 2:
        truncated = truncated[:last_space]
    return truncated + "\u2026"


prefix = os.environ.get("URL_PREFIX", "")
app = Flask(__name__, static_url_path=prefix + "/static")
app.wsgi_app = ProxyFix(app.wsgi_app, x_proto=1)
app.jinja_env.filters["time_ago"] = time_ago


@functools.lru_cache(maxsize=None)
def _static_file_hash(filename, mtime):
    """Content hash of one static file; `mtime` only keys the cache."""
    with open(os.path.join(app.static_folder, filename), "rb") as f:
        return hashlib.md5(f.read()).hexdigest()[:10]


@app.url_defaults
def _version_static_urls(endpoint, values):
    """Give every static URL a content-hash ?v=.

    Pages are never cached, so a changed file reaches each reader on their next
    page load under a new URL, whatever the browser does with its cache.
    """
    if endpoint != "static" or "v" in values:
        return
    filename = values.get("filename", "")
    try:
        mtime = os.path.getmtime(os.path.join(app.static_folder, filename))
    except OSError:
        return
    values["v"] = _static_file_hash(filename, mtime)


# The client code this process serves. An open deck tab never reloads, so
# /api/deck reports this and deck.js reloads once it stops matching.
ASSET_VERSION = hashlib.md5(
    "".join(
        _static_file_hash(name, 0)
        for name in sorted(os.listdir(app.static_folder))
        if name.endswith((".js", ".css"))
    ).encode()
).hexdigest()[:10]

master_feed = False


_WORD_RE = re.compile(r"\w+", re.UNICODE)
_QUERY_TOKEN_RE = re.compile(r'"([^"]+)"|(\S+)')
_TITLE_PREFIX_MIN = 4


def _fold(text):
    # Lowercase + strip diacritics so 'cafe' matches 'café'.
    return "".join(
        c
        for c in unicodedata.normalize("NFKD", text)
        if not unicodedata.combining(c)
    ).lower()


def _build_search_fields(title, author, description, link):
    """Precompute the per-entry search fields used by _entry_matches."""
    title_norm = _fold(title)
    rest_norm = _fold(" ".join((author, description)))
    # Slug separators -> spaces so phrase searches match URL paths like
    # /seasons-of-time-by-nathalie-rubens.
    link_norm = link.lower().replace("-", " ").replace("_", " ")
    return (
        " ".join((title_norm, rest_norm, link_norm)),
        frozenset(_WORD_RE.findall(title_norm)),
        frozenset(_WORD_RE.findall(rest_norm)),
        link_norm,
    )


def _parse_search_query(query):
    # "quoted" segments become phrases (substring match); bare words are
    # tokenized with \w+ so trailing punctuation doesn't disqualify a match.
    phrases, words = [], []
    for m in _QUERY_TOKEN_RE.finditer(query):
        phrase, word = m.group(1), m.group(2)
        if phrase:
            p = _fold(phrase).strip()
            if p:
                phrases.append(p)
        elif word:
            words.extend(_WORD_RE.findall(_fold(word)))
    return phrases, words


def _entry_matches(entry, phrases, words):
    """Match against precomputed entry.search_* fields. Parse query once upstream."""
    if not phrases and not words:
        return True

    if phrases:
        haystack = entry.search_haystack
        for phrase in phrases:
            if phrase not in haystack:
                return False

    if words:
        title_tokens = entry.search_title_tokens
        rest_tokens = entry.search_rest_tokens
        link_norm = entry.search_link
        for word in words:
            if word in title_tokens or word in rest_tokens or word in link_norm:
                continue
            # Title-only prefix match for longer tokens: 'photo' -> 'photography'.
            if len(word) >= _TITLE_PREFIX_MIN and any(
                t.startswith(word) for t in title_tokens
            ):
                continue
            return False
    return True


def _apply_search_filter(cache, search_query):
    """Narrow the pool to entries matching ?search.

    Shared by index() and api_deck() so the deck queues from the same result set
    the page was rendered from.
    """
    if not search_query.strip():
        return cache
    phrases, words = _parse_search_query(search_query)
    if not phrases and not words:
        return cache
    return [entry for entry in cache if _entry_matches(entry, phrases, words)]


def _build_redirect_params():
    """Build query string from request.args, excluding 'url'."""
    params = {k: v for k, v in request.args.items() if k != "url"}
    return urlencode(params)


def _similar_candidate_cache(req):
    """Mirror the current page filters for similar-post selection.

    Uses the same helpers as index() and the deck: this used to hand-inline the
    mode, search and category logic, which is how one copy could be fixed while
    the other silently kept the old behaviour.
    """
    cache, current_mode = _select_mode_cache(req.args)
    cache = _apply_search_filter(cache, req.args.get("search", "").lower())
    current_cat = _resolve_current_cat(req, current_mode)
    return _apply_cat_filters(cache, current_cat, _excluded_cats(req))


def _render_no_results(
    current_mode,
    title="",
    search_query="",
    current_cat="",
    category_counts=None,
    no_results_cat="",
    feed_unavailable=False,
):
    """Render the index template with no results."""
    return render_template(
        "index.html",
        url="",
        short_url="",
        query_string="",
        title=title,
        author="",
        domain="",
        prefix=prefix + "/",
        videoid="",
        current_mode=current_mode,
        likes_count=0,
        notes_count=0,
        notes_list=[],
        flag_content_count=0,
        search_query=search_query,
        no_results=True,
        no_results_cat=no_results_cat,
        feed_unavailable=feed_unavailable,
        reactions_dict=OrderedDict(),
        reactions_list=[],
        likes_total=0,
        next_link="",
        next_doc_url="",
        next_host="",
        categories=CATEGORIES,
        category_groups=CATEGORY_GROUPS,
        current_cat=current_cat,
        category_counts=category_counts or {},
        post_categories=[],
    )


def update_all():
    global \
        urls_cache, \
        urls_liked_cache, \
        urls_yt_cache, \
        urls_gh_cache, \
        urls_comic_cache, \
        urls_flagged_cache, \
        master_feed, \
        likes_dict, \
        liked_feed

    url = API_BASE + "/"

    try:
        logger.info("begin update_all")

        try:
            resp = requests.get(url, timeout=30)
            resp.raise_for_status()
            check_feed = fastfeedparser.parse(resp.content)
            if check_feed.entries:
                master_feed = check_feed
        except requests.RequestException as e:
            logger.error("Failed to fetch master feed: %s", e)

        new_entries = update_entries(url + "?nso")  # no same origin sites feed

        if not urls_cache or new_entries:
            # Filter out YouTube URLs from main feed
            urls_cache = [
                entry
                for entry in new_entries
                if "youtube.com" not in entry.link and "youtu.be" not in entry.link
            ]

        new_entries = update_entries(url + "?yt")  # youtube sites

        if not urls_yt_cache or new_entries:
            # Filter out YouTube Shorts links
            urls_yt_cache = [
                entry for entry in new_entries if "/shorts/" not in entry.link
            ]

        new_entries = update_entries(url + "?gh")  # github sites

        if not urls_gh_cache or new_entries:
            urls_gh_cache = new_entries

        new_entries = update_entries(url + "?comic")  # comic sites

        if not urls_comic_cache or new_entries:
            urls_comic_cache = new_entries

        # Prune likes_dict to only include URLs present in urls_cache or urls_yt_cache
        current_urls = set(entry.link for entry in urls_cache + urls_yt_cache)
        likes_dict = {
            u: count for u, count in likes_dict.items() if u in current_urls
        }

        # Build urls_liked_cache from liked entries in urls_cache and urls_yt_cache
        urls_liked_cache = [
            e for e in (urls_cache + urls_yt_cache) if e.link in likes_dict
        ]

        # Build urls_flagged_cache from flagged entries in all caches
        urls_flagged_cache = [
            e
            for e in (urls_cache + urls_yt_cache + urls_gh_cache + urls_comic_cache)
            if e.link in flagged_content_dict
        ]

        # Generate the liked feed
        generate_liked_feed()

        # Update cached OPML
        global opml_cache
        opml_cache = generate_opml_feed()

    except Exception as e:
        logger.error("Error during update_all: %s", e)
    finally:
        logger.info("end update_all")


def _extract_content(entry):
    """Extract HTML from fastfeedparser's content list-of-dicts."""
    content = entry.get("content")
    if isinstance(content, list) and content:
        return content[0].get("value", "")
    return ""


def update_entries(url):
    try:
        response = requests.get(url, timeout=30)
        response.raise_for_status()
    except requests.RequestException as e:
        logger.error("Failed to fetch %s: %s", url, e)
        return []

    feed = fastfeedparser.parse(response.content)
    entries = feed.entries

    if entries:
        formatted_entries = []
        for entry in entries:
            link = entry.get("link", "")
            # Dropped at ingest so a post that can never be shown in the iframe
            # is absent from every mode, the feeds and search alike.
            if not _is_embeddable(link):
                continue
            updated = datetime.now(timezone.utc).replace(tzinfo=None)
            updated_str = entry.get("updated") or entry.get("published")
            if updated_str:
                try:
                    updated = datetime.fromisoformat(
                        updated_str.replace("Z", "+00:00")
                    ).replace(tzinfo=None)
                except (ValueError, TypeError):
                    pass

            # Parse category tags from Atom <category> elements
            categories = []
            for tag in entry.get("tags", []):
                term = tag.get("term", "")
                term = CATEGORY_REMAP.get(term, term)
                if term in CATEGORIES and term not in categories:
                    categories.append(term)

            # Extract source feed URL from <link rel="via"> if present
            via_url = ""
            for lnk in entry.get("links", []):
                if lnk.get("rel") == "via":
                    via_url = lnk.get("href", "")
                    break

            title = entry.get("title", "")
            author = entry.get("author", "")
            description = entry.get("description", "") or _extract_content(entry)
            haystack, title_tokens, rest_tokens, link_norm = _build_search_fields(
                title, author, description, link
            )
            formatted_entries.append(
                FeedEntry(
                    link=link,
                    title=title,
                    author=author,
                    description=description,
                    updated=updated,
                    categories=categories,
                    feed_url=via_url,
                    search_haystack=haystack,
                    search_title_tokens=title_tokens,
                    search_rest_tokens=rest_tokens,
                    search_link=link_norm,
                )
            )

        cache = [e for e in formatted_entries if e.link.startswith("https://")]
        logger.info("%d entries from %s", len(cache), url)
        return cache
    else:
        return []


def load_public_suffix_list(file_path):
    public_suffix_list = set()
    with open(file_path, "r") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("//"):
                public_suffix_list.add(line)
    return public_suffix_list


# Load the list from your actual file path
public_suffix_list = load_public_suffix_list("public_suffix_list.dat")


def get_registered_domain(url):
    parsed_url = urlparse(url)
    netloc_parts = parsed_url.netloc.split(".")
    for i in range(len(netloc_parts)):
        possible_suffix = ".".join(netloc_parts[i:])
        if possible_suffix in public_suffix_list:
            return ".".join(netloc_parts[:i]) + "." + possible_suffix
    return parsed_url.netloc


# Domains that refuse to be framed (Tumblr sends X-Frame-Options: deny), so an
# iframe pointed at them renders blank. They get an interstitial instead.
NO_EMBED_DOMAINS = {"tumblr.com"}


def _is_embeddable(link):
    """False for a blocked domain or any of its subdomains.

    Matches on the host suffix rather than get_registered_domain(), which keeps
    every label before the public suffix ('bogleech.tumblr.com', not
    'tumblr.com') because callers want the full host for display.
    """
    host = (urlparse(link).hostname or "").lower()
    return not any(
        host == domain or host.endswith("." + domain) for domain in NO_EMBED_DOMAINS
    )


def _select_mode_cache(args):
    """Pick the per-mode cache and mode id from request args."""
    if "recent" in args:
        return sorted(urls_cache, key=lambda e: e.updated, reverse=True), 6
    if "yt" in args:
        return urls_yt_cache, 1
    # `?app` is kept as a legacy alias for older native-app builds.
    if "liked" in args or "app" in args:
        return urls_liked_cache, 2
    if "gh" in args:
        return urls_gh_cache, 3
    if "comic" in args:
        return urls_comic_cache, 4
    if "flagged" in args:
        return urls_flagged_cache, 5
    return urls_cache, 0


def _resolve_current_cat(req, current_mode):
    """Resolve category: URL param > sticky cookie (blog mode only).

    A search is an explicit request that the sticky cookie does not narrow: it
    is a leftover from earlier browsing, and silently applying it answers a
    search for "kagi" with "no posts in Life & Personal". An explicit ?cat= is
    part of this request, so that still applies.
    """
    if "cat" in req.args:
        return req.args["cat"]
    if req.args.get("search", "").strip():
        return ""
    if current_mode == 0:
        cookie_cat = req.cookies.get("sw_sticky_cat", "")
        return cookie_cat if cookie_cat in CATEGORIES else ""
    return ""


def _excluded_cats(req):
    """Read user-hidden categories from cookie."""
    return _parse_excluded_cats(req.cookies.get("sw_excluded_cats", ""))


def _parse_excluded_cats(raw):
    """Known category slugs from a comma-separated list."""
    return set(slug for slug in raw.split(",") if slug in CATEGORIES)


def _drop_excluded_cats(cache, excluded_cats):
    """Drop posts in any user-hidden category; untagged posts count as uncategorized."""
    return [
        entry
        for entry in cache
        if not excluded_cats.intersection(entry.categories or ["uncategorized"])
    ]


def _apply_cat_filters(cache, current_cat, excluded_cats):
    """Drop spam, user-hidden categories, and anything outside the chosen one."""
    if current_cat != "spam":
        cache = [entry for entry in cache if "spam" not in entry.categories]

    if excluded_cats and not current_cat:
        cache = _drop_excluded_cats(cache, excluded_cats)

    if current_cat and current_cat in CATEGORIES:
        if current_cat == "uncategorized":
            cache = [
                entry
                for entry in cache
                if not entry.categories or "uncategorized" in entry.categories
            ]
        else:
            cache = [entry for entry in cache if current_cat in entry.categories]

    return cache


LIKED_SLOT_CHANCE = 0.09
SAME_CAT_CHANCE = 0.6


def _domain_key(link):
    """Host without a leading www., so both spellings count as one blog."""
    host = (urlparse(link).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _entry_cats(entry):
    """An entry's categories; untagged posts count as uncategorized."""
    return entry.categories or ["uncategorized"]


def _pick_by_domain(candidates):
    """Pick a domain uniformly, then a post within it uniformly."""
    by_domain = {}
    for entry in candidates:
        by_domain.setdefault(_domain_key(entry.link), []).append(entry)
    return random.choice(random.choice(list(by_domain.values())))


def _pick_category(candidates, skip_cats):
    """Pick a category outside `skip_cats`, weighted by sqrt(posts in it).

    Returns None when no candidate has a category outside `skip_cats`.
    """
    counts = {}
    for entry in candidates:
        for slug in _entry_cats(entry):
            if slug not in skip_cats:
                counts[slug] = counts.get(slug, 0) + 1
    if not counts:
        return None
    slugs = list(counts)
    weights = [math.sqrt(counts[slug]) for slug in slugs]
    return random.choices(slugs, weights=weights)[0]


def _pick_liked(candidates):
    """Pick a liked candidate, weighted by sqrt(reactions). None if there is none."""
    liked = []
    weights = []
    for entry in candidates:
        total = sum(likes_dict.get(entry.link, {}).values())
        if total > 0:
            liked.append(entry)
            weights.append(math.sqrt(total))
    if not liked:
        return None
    return random.choices(liked, weights=weights)[0]


def _pick_next_entry(cache, url, seen, post_cats, current_cat, current_mode):
    """Pick the post that follows `url`, or None when there is nothing to show.

    An empty `url` means there is no current post (first page load,
    /api/random); `post_cats` is then empty too.
    """
    if not cache:
        return None

    current_key = _url_key(url)
    if current_mode == 6:
        # Recent mode: next is the following entry in chronological order
        cur_idx = next(
            (i for i, e in enumerate(cache) if _url_key(e.link) == current_key),
            -1,
        )
        if cur_idx >= 0 and cur_idx + 1 < len(cache):
            return cache[cur_idx + 1]
        return None

    # Exclude current URL from next candidates, then pick unseen
    next_pool = [e for e in cache if _url_key(e.link) != current_key]
    if not next_pool:
        # Single-post pool (e.g. a search with one match): loop back to the
        # same post so the Next button never disappears.
        return cache[0]
    seen_plus = seen | {_hash_url(url)}
    next_candidates = [e for e in next_pool if _hash_url(e.link) not in seen_plus]
    if not next_candidates:
        next_candidates = next_pool
    # Liked slot, blogs only. It draws from the candidates, so it stays inside
    # whatever search, category and mode produced `cache`.
    if current_mode == 0 and random.random() < LIKED_SLOT_CHANCE:
        liked = _pick_liked(next_candidates)
        if liked:
            return liked
    if current_cat:
        return _pick_by_domain(next_candidates)
    # Browsing all: usually stay in the current post's categories.
    if post_cats and random.random() < SAME_CAT_CHANCE:
        same_cat = [
            e for e in next_candidates
            if any(c in e.categories for c in post_cats)
        ]
        if same_cat:
            return _pick_by_domain(same_cat)
    # Otherwise move to another category, or to any category when the
    # current post's are the only ones left.
    cat = _pick_category(next_candidates, set(post_cats))
    if cat is None:
        cat = _pick_category(next_candidates, set())
    return _pick_by_domain([e for e in next_candidates if cat in _entry_cats(e)])


@app.route("/")
def index():
    global urls_cache, urls_yt_cache, urls_liked_cache, urls_gh_cache, urls_flagged_cache

    url = request.args.get("url")
    source_url = url or ""
    should_redirect_to_chosen_url = not url
    search_query = request.args.get("search", "").lower()
    title = None
    post_cats = []
    cache, current_mode = _select_mode_cache(request.args)

    # Reference to the per-mode cache before any filtering, so an explicit
    # ?url= lookup always finds the requested post even when the sticky
    # category or excluded-category filters would hide it.
    mode_cache = cache

    if (
        search_query.strip()
    ):  # Only perform search if query is not empty or just whitespace
        cache = _apply_search_filter(cache, search_query)
        if not cache:
            return _render_no_results(
                current_mode,
                title="No results found",
                search_query=search_query,
            )

    # Category counts (before filtering, so user sees totals)
    category_counts = {}
    if current_mode == 0:
        for entry in cache:
            for cat_slug in entry.categories:
                category_counts[cat_slug] = category_counts.get(cat_slug, 0) + 1
            if not entry.categories:
                category_counts["uncategorized"] = (
                    category_counts.get("uncategorized", 0) + 1
                )

    current_cat = _resolve_current_cat(request, current_mode)
    excluded_cats = _excluded_cats(request)
    cache = _apply_cat_filters(cache, current_cat, excluded_cats)

    if current_cat and current_cat in CATEGORIES and not cache:
        return _render_no_results(
            current_mode,
            current_cat=current_cat,
            category_counts=category_counts,
            no_results_cat=current_cat,
            # So the page can say what actually came up empty.
            search_query=search_query,
        )

    if url is not None:
        # Look up against the unfiltered mode cache so the requested post
        # always opens even when sticky/excluded category filters would hide it.
        selected_entry = next(
            (e for e in mode_cache if _urls_match(e.link, url)),
            None,
        )
        if selected_entry is not None:
            source_url = selected_entry.link
            title, author, description, post_cats = (
                selected_entry.title,
                selected_entry.author,
                selected_entry.description,
                selected_entry.categories,
            )

    seen = _get_seen(request)

    if title is None:
        if cache:
            if current_mode == 6:
                # Recent mode: pick the first (newest) entry
                chosen = cache[0]
            else:
                chosen = _pick_next_entry(
                    cache, "", seen, [], current_cat, current_mode
                )
            url, title, author, post_cats = (
                chosen.link,
                chosen.title,
                chosen.author,
                chosen.categories,
            )
            source_url = chosen.link
            # The requested ?url is gone from the pool (dropped from the feed,
            # or a domain we refuse to embed). Without this the address bar
            # keeps naming a post the page does not show, so every link, share
            # and history entry from here on describes the wrong thing.
            should_redirect_to_chosen_url = True
        else:
            return _render_no_results(
                current_mode,
                current_cat=current_cat,
                category_counts=category_counts,
                feed_unavailable=True,
            )

    if should_redirect_to_chosen_url and url:
        params = request.args.to_dict(flat=True)
        params["url"] = _https_url(source_url)
        redirect_resp = redirect(prefix + "/?" + urlencode(params), code=302)
        # The target is picked per request, so a cached redirect would pin one
        # reader to one post forever.
        redirect_resp.headers["Cache-Control"] = "no-store"
        return redirect_resp

    # -------------------------------------------------
    # Build deterministic "next post" link (no-JS fallback path)
    # -------------------------------------------------
    next_link = None
    next_entry = _pick_next_entry(
        cache,
        source_url,
        seen,
        post_cats,
        current_cat,
        current_mode,
    )
    if next_entry:
        next_params = request.args.to_dict(flat=True)
        next_params["url"] = _https_url(next_entry.link)
        next_link = prefix + "/?" + urlencode(next_params)

    url = _https_url(source_url)
    short_url = re.sub(r"^https?://(www\.)?", "", url)
    short_url = short_url.rstrip("/")

    domain = get_registered_domain(url)
    domain = re.sub(r"^(www\.)?", "", domain)

    videoid = ""

    if "youtube.com" in short_url:
        parsed_url = urlparse(url)
        query_params = parse_qs(parsed_url.query)
        if "v" in query_params:
            videoid = query_params["v"][0]
            current_mode = 1

    # get likes
    reactions_dict = likes_dict.get(source_url, OrderedDict())
    likes_total = sum(reactions_dict.values())

    # Preserve all query parameters except 'url'
    query_string = _build_redirect_params()
    if query_string:
        query_string = "?" + query_string

    # count notes
    notes_count = len(notes_dict.get(source_url, []))
    notes_list = notes_dict.get(source_url, [])

    # get flagged content
    flag_content_count = flagged_content_dict.get(source_url, 0)

    # Build (slug, label, emoji) tuples for the current post's categories
    post_categories = [
        (s, CATEGORIES[s][0], CATEGORIES[s][2]) for s in post_cats if s in CATEGORIES
    ]

    # GitHub API enrichment for Code mode
    gh_meta = None
    if current_mode == 3:
        gh_match = re.match(r"https?://github\.com/([^/]+)/([^/]+)", url)
        if gh_match:
            owner, repo = gh_match.group(1), gh_match.group(2)
            try:
                gh_resp = requests.get(
                    f"https://api.github.com/repos/{owner}/{repo}",
                    timeout=5,
                    headers={"Accept": "application/vnd.github.v3+json"},
                )
                if gh_resp.status_code == 200:
                    data = gh_resp.json()
                    owner_data = data.get("owner") or {}
                    gh_meta = {
                        "description": data.get("description") or "",
                        "stargazers_count": data.get("stargazers_count", 0),
                        "language": data.get("language") or "",
                        "forks_count": data.get("forks_count", 0),
                        "topics": data.get("topics", []),
                        "open_issues_count": data.get("open_issues_count", 0),
                        "homepage": data.get("homepage") or "",
                        "avatar_url": owner_data.get("avatar_url") or "",
                        "owner": owner,
                        "repo": repo,
                    }
            except requests.RequestException:
                pass

    # Build feed URL for <link rel="alternate">
    if current_mode == 6:
        feed_url = prefix + "/feed?recent"
    elif current_mode == 1:
        feed_url = prefix + "/feed?yt"
    elif current_mode == 2:
        feed_url = prefix + "/feed?liked"
    elif current_mode == 3:
        feed_url = prefix + "/feed?gh"
    elif current_mode == 4:
        feed_url = prefix + "/feed?comic"
    elif current_cat:
        feed_url = prefix + "/feed?cat=" + current_cat
    else:
        feed_url = prefix + "/feed"

    # Calculate counts
    all_count = len(urls_cache) if urls_cache else 0
    liked_count = len(urls_liked_cache) if urls_liked_cache else 0
    videos_count = len(urls_yt_cache) if urls_yt_cache else 0
    code_count = len(urls_gh_cache) if urls_gh_cache else 0
    comics_count = len(urls_comic_cache) if urls_comic_cache else 0

    # NOTE(z64): Some invalid reactions may be left over in the pkl file; filter them out.
    reactions_list = []
    for emoji, count in reactions_dict.items():
        if emoji in like_emoji_list:
            reactions_list.append((emoji, count))

    # Client-side deck: only for modes whose content is a plain iframe.
    deck_enabled = current_mode in DECK_MODES
    deck_params = {k: v for k, v in request.args.items() if k != "url"}
    deck_url = prefix + "/api/deck"
    like_target_url = prefix + "/api/like-target"
    if deck_params:
        encoded_deck_params = urlencode(deck_params)
        deck_url += "?" + encoded_deck_params
        like_target_url += "?" + encoded_deck_params

    resp = make_response(
        render_template(
            "index.html",
            url=url,
            source_url=source_url,
            short_url=short_url,
            query_string=query_string,
            qs=request.query_string.decode(),
            title=title,
            author=author,
            domain=domain,
            prefix=prefix + "/",
            videoid=videoid,
            current_mode=current_mode,
            notes_count=notes_count,
            notes_list=notes_list,
            flag_content_count=flag_content_count,
            search_query=search_query,
            all_count=all_count,
            liked_count=liked_count,
            videos_count=videos_count,
            code_count=code_count,
            comics_count=comics_count,
            next_link=next_link,
            reactions_list=reactions_list,
            likes_total=likes_total,
            like_emoji_list=like_emoji_list,
            reactions_dict=reactions_dict,
            categories=CATEGORIES,
            category_groups=CATEGORY_GROUPS,
            current_cat=current_cat,
            category_counts=category_counts,
            post_categories=post_categories,
            feed_url=feed_url,
            gh_meta=gh_meta,
            has_embedding=(
                bool(embeddings_cache) and source_url in embeddings_cache
            ),
            seen_max=SEEN_MAX,
            seen_hash=_hash_url(source_url),
            deck_enabled=deck_enabled,
            deck_url=deck_url,
            like_target_url=like_target_url,
            asset_version=ASSET_VERSION,
        )
    )
    # Next link, reactions and the seen cookie are all computed per request from
    # cookies this response never declares a Vary on. Storing it anywhere would
    # replay one reader's post to the next.
    resp.headers["Cache-Control"] = "no-store"
    return _set_seen_cookie(resp, seen, source_url)


RIVER_PAGE_SIZE = 50


@app.route("/river")
@app.route(f"{prefix}/river")
def river():
    """River view: reverse-chronological card stream."""
    # Pick cache based on mode
    if "yt" in request.args:
        cache = sorted(urls_yt_cache, key=lambda e: e.updated, reverse=True)
        mode = "yt"
        feed_url = prefix + "/feed?yt"
    elif "gh" in request.args:
        cache = sorted(urls_gh_cache, key=lambda e: e.updated, reverse=True)
        mode = "gh"
        feed_url = prefix + "/feed?gh"
    elif "comic" in request.args:
        cache = sorted(urls_comic_cache, key=lambda e: e.updated, reverse=True)
        mode = "comic"
        feed_url = prefix + "/feed?comic"
    else:
        cache = sorted(urls_cache, key=lambda e: e.updated, reverse=True)
        mode = ""
        feed_url = prefix + "/feed"

    # Exclude spam
    cache = [e for e in cache if "spam" not in e.categories]

    # Topic filtering
    topic = request.args.get("topic", "")
    if topic and topic in CATEGORIES:
        if topic == "uncategorized":
            cache = [e for e in cache if not e.categories or "uncategorized" in e.categories]
        else:
            cache = [e for e in cache if topic in e.categories]
        feed_url = prefix + f"/feed?cat={topic}"

    # Pagination
    page = request.args.get("page", "1")
    try:
        page = max(1, int(page))
    except ValueError:
        page = 1

    total = len(cache)
    start = (page - 1) * RIVER_PAGE_SIZE
    end = start + RIVER_PAGE_SIZE
    entries = cache[start:end]
    has_next = end < total

    # Build cards with pre-computed display fields
    cards = []
    for entry in entries:
        domain = get_registered_domain(entry.link)
        domain = re.sub(r"^(www\.)?", "", domain)
        desc = entry.description or ""
        excerpt = make_excerpt(desc, 200)
        # Topic badge: first non-spam category
        badge = None
        for cat_slug in entry.categories:
            if cat_slug in CATEGORIES and cat_slug != "spam":
                badge = (cat_slug, CATEGORIES[cat_slug][0], CATEGORIES[cat_slug][2])
                break
        # Build Small Web URL: /?url=<post>&mode_param
        sw_params = {"url": entry.link}
        if mode == "yt":
            sw_params["yt"] = ""
        elif mode == "gh":
            sw_params["gh"] = ""
        elif mode == "comic":
            sw_params["comic"] = ""
        sw_url = prefix + "/?" + urlencode(sw_params)
        cards.append({
            "link": entry.link,
            "sw_url": sw_url,
            "title": entry.title,
            "domain": domain,
            "date": river_date(entry.updated),
            "excerpt": excerpt,
            "badge": badge,
            "feed_url": entry.feed_url,
        })

    # Build next page URL preserving params
    next_page_url = None
    if has_next:
        params = {k: v for k, v in request.args.items() if k != "page"}
        params["page"] = str(page + 1)
        next_page_url = prefix + "/river?" + urlencode(params)

    return render_template(
        "river.html",
        cards=cards,
        page=page,
        has_next=has_next,
        next_page_url=next_page_url,
        mode=mode,
        topic=topic,
        prefix=prefix + "/",
        categories=CATEGORIES,
        category_groups=CATEGORY_GROUPS,
        feed_url=feed_url,
        total=total,
    )


@app.route("/similar")
@app.route(f"{prefix}/similar")
def similar():
    url = request.args.get("url", "")
    if not url or url not in embeddings_cache:
        return redirect(prefix + "/")

    seen = _get_seen(request) | {_hash_url(url)}
    result = find_similar(url, seen, _similar_candidate_cache(request))
    params = request.args.to_dict(flat=True)
    params.pop("url", None)

    if result:
        params["url"] = result.link
    # If no similar found, redirect to random (no url param)

    return redirect(prefix + "/?" + urlencode(params) if params else prefix + "/")


@app.post("/like")
@app.post(f"{prefix}/like")
# Keep `/favorite` working until older clients switch to `/like`.
@app.post("/favorite")
@app.post(f"{prefix}/favorite")
def like():
    url = request.form.get("url")

    emoji = "👍"
    emoji_from_form = request.form.get("emoji")
    if emoji_from_form and emoji_from_form in like_emoji_list:
        emoji = emoji_from_form

    if url:
        _apply_like(url, emoji=emoji, count=1)

        # Always try to redirect to a similar post after a like
        if url in embeddings_cache:
            seen = _get_seen(request) | {_hash_url(url)}
            sim = find_similar(url, seen, _similar_candidate_cache(request))
            if sim:
                params = request.args.to_dict(flat=True)
                params["url"] = sim.link
                cat = request.form.get("cat")
                if cat and "cat" not in params:
                    params["cat"] = cat
                return redirect(prefix + "/?" + urlencode(params))

        next_url = request.form.get("next")
        if next_url:
            return redirect(next_url)
        query_string = _build_redirect_params()
        redirect_path = f"{prefix}/?url={url}"
        if query_string:
            redirect_path += f"&{query_string}"
        return redirect(redirect_path)
    else:
        # If no URL, just redirect to prefix
        return redirect(prefix + "/")


@app.post("/api/like")
@app.post(f"{prefix}/api/like")
def api_like():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "expected JSON object"}), 400

    raw_url = payload.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return jsonify({"ok": False, "error": "missing url"}), 400

    emoji = "👍"
    emoji_from_input = payload.get("emoji")
    if emoji_from_input and emoji_from_input in like_emoji_list:
        emoji = emoji_from_input

    entry = _apply_like(url, emoji=emoji, count=1)
    return jsonify(
        {
            "ok": True,
            "url": url,
            "emoji": emoji,
            "reaction_count": entry.get(emoji, 0),
            "likes_total": sum(entry.values()),
        }
    )


@app.post("/api/unlike")
@app.post(f"{prefix}/api/unlike")
def api_unlike():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "expected JSON object"}), 400

    raw_url = payload.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return jsonify({"ok": False, "error": "missing url"}), 400

    emoji = "👍"
    emoji_from_input = payload.get("emoji")
    if emoji_from_input and emoji_from_input in like_emoji_list:
        emoji = emoji_from_input

    entry = _apply_unlike(url, emoji=emoji)
    return jsonify(
        {
            "ok": True,
            "url": url,
            "emoji": emoji,
            "reaction_count": entry.get(emoji, 0),
            "likes_total": sum(entry.values()),
        }
    )


@app.post("/api/likes")
@app.post(f"{prefix}/api/likes")
def api_likes():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "expected JSON object"}), 400

    raw_url = payload.get("url")
    url = raw_url.strip() if isinstance(raw_url, str) else ""
    if not url:
        return jsonify({"ok": False, "error": "missing url"}), 400

    emoji = "👍"
    emoji_from_input = payload.get("emoji")
    if emoji_from_input and emoji_from_input in like_emoji_list:
        emoji = emoji_from_input

    try:
        count = int(payload.get("count", 1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "count must be an integer"}), 400

    if count < 1:
        return jsonify({"ok": False, "error": "count must be greater than 0"}), 400

    entry = _apply_like(url, emoji=emoji, count=count)
    return jsonify(
        {
            "ok": True,
            "url": url,
            "emoji": emoji,
            "requested": count,
            "applied": count,
            "reaction_count": entry.get(emoji, 0),
            "likes_total": sum(entry.values()),
        }
    )


@app.post("/note")
@app.post(f"{prefix}/note")
def note():
    global notes_dict, time_saved_notes
    url = request.form.get("url")
    note_content = request.form.get("note_content")

    # Add the new note to the notes list for this URL
    if url and note_content:
        timestamp = datetime.now()
        if url not in notes_dict:
            notes_dict[url] = []
        notes_dict[url].append((note_content, timestamp))

        # Save to disk
        if (datetime.now() - time_saved_notes).total_seconds() > 60:
            time_saved_notes = datetime.now()
            try:
                with open(PATH_NOTES, "w", encoding="utf-8") as file:
                    json.dump(serialize_notes(notes_dict), file)
            except OSError as e:
                logger.error("Cannot write notes file: %s", e)

    query_string = _build_redirect_params()
    redirect_path = f"{prefix}/?url={url}"
    if query_string:
        redirect_path += f"&{query_string}"
    return redirect(redirect_path)


@app.post("/flag_content")
@app.post(f"{prefix}/flag_content")
def flag_content():
    global flagged_content_dict, time_saved_flagged_content
    url = request.form.get("url")

    # Check if user has already flagged this URL using cookie
    flagged_urls_cookie = request.cookies.get("flagged_urls", "")
    flagged_urls = set(flagged_urls_cookie.split("|")) if flagged_urls_cookie else set()
    already_flagged = url in flagged_urls

    if url and not already_flagged:
        # Increment flagged content count
        flagged_content_dict[url] = flagged_content_dict.get(url, 0) + 1

        # Add URL to user's flagged set
        flagged_urls.add(url)

        # Save to disk
        if (datetime.now() - time_saved_flagged_content).total_seconds() > 60:
            time_saved_flagged_content = datetime.now()
            try:
                with open(PATH_FLAGGED, "w", encoding="utf-8") as file:
                    json.dump(flagged_content_dict, file)
            except OSError as e:
                logger.error("Cannot write flagged content file: %s", e)

    query_string = _build_redirect_params()

    # Create response with updated cookie
    response = make_response(redirect(f"{prefix}/?{query_string}"))

    # Store flagged URLs in cookie (max 100 URLs to prevent cookie size issues)
    flagged_urls_list = list(flagged_urls)[-100:]
    response.set_cookie(
        "flagged_urls",
        "|".join(flagged_urls_list),
        max_age=31536000,
        httponly=True,
        secure=True,
        samesite="Lax",
    )

    return response


@app.route("/get")
@app.route(f"{prefix}/get")
def get_page():
    return app.send_static_file("extension.html")


@app.route("/feed")
@app.route(f"{prefix}/feed")
def feed():
    """Per-mode Atom feed. Accepts the same query params as the main route."""
    if "recent" in request.args:
        cache = sorted(urls_cache, key=lambda e: e.updated, reverse=True)
        title = "Kagi Small Web - Recent"
        feed_url = "https://kagi.com/smallweb/feed?recent"
    elif "yt" in request.args:
        cache, title = urls_yt_cache, "Kagi Small Web - Videos"
        feed_url = "https://kagi.com/smallweb/feed?yt"
    # `?app` is kept as a legacy alias for older native-app builds.
    elif "liked" in request.args or "app" in request.args:
        cache, title = urls_liked_cache, "Kagi Small Web - Liked"
        feed_url = "https://kagi.com/smallweb/feed?liked"
    elif "gh" in request.args:
        cache, title = urls_gh_cache, "Kagi Small Web - Code"
        feed_url = "https://kagi.com/smallweb/feed?gh"
    elif "comic" in request.args:
        cache, title = urls_comic_cache, "Kagi Small Web - Comics"
        feed_url = "https://kagi.com/smallweb/feed?comic"
    else:
        cache, title = urls_cache, "Kagi Small Web"
        cat = request.args.get("cat", "")
        if cat and cat in CATEGORIES:
            title += f" - {CATEGORIES[cat][0]}"
            feed_url = f"https://kagi.com/smallweb/feed?cat={cat}"
            if cat == "uncategorized":
                cache = [
                    e
                    for e in cache
                    if not e.categories or "uncategorized" in e.categories
                ]
            else:
                cache = [e for e in cache if cat in e.categories]
        else:
            feed_url = "https://kagi.com/smallweb/feed"

    atom = AtomFeed(title, feed_url=feed_url)
    for entry in cache:
        atom.add(
            title=entry.title,
            content=entry.description,
            content_type="html",
            url=entry.link,
            updated=entry.updated,
            author=entry.author,
        )
    return Response(atom.to_string(), mimetype="application/atom+xml")


@app.route("/liked")
@app.route(f"{prefix}/liked")
# Keep `/appreciated` working for existing feed subscribers and older clients.
@app.route("/appreciated")
@app.route(f"{prefix}/appreciated")
def liked():
    global liked_feed
    return Response(liked_feed.to_string(), mimetype="application/atom+xml")


@app.route("/api/random")
@app.route(f"{prefix}/api/random")
def api_random():
    # Mode ids match _select_mode_cache.
    if "yt" in request.args:
        cache, current_mode = urls_yt_cache, 1
    # `?app` is kept as a legacy alias for older native-app builds.
    elif "liked" in request.args or "app" in request.args:
        cache, current_mode = urls_liked_cache, 2
    elif "gh" in request.args:
        cache, current_mode = urls_gh_cache, 3
    elif "comic" in request.args:
        cache, current_mode = urls_comic_cache, 4
    else:
        cache, current_mode = urls_cache, 0

    # A chosen topic and hidden topics are blog-mode only. Hidden topics mirror
    # the web's sw_excluded_cats cookie: ?exclude_cats=ai,web
    current_cat = ""
    excluded_cats = set()
    if cache is urls_cache:
        cat = request.args.get("cat", "")
        current_cat = cat if cat in CATEGORIES else ""
        excluded_cats = _parse_excluded_cats(request.args.get("exclude_cats", ""))
    # Same filter as the web, so spam is dropped in every mode.
    cache = _apply_cat_filters(cache, current_cat, excluded_cats)

    if not cache:
        return jsonify({"error": "no posts available"}), 404

    seen = _get_seen(request)
    entry = _pick_next_entry(cache, "", seen, [], current_cat, current_mode)
    domain = get_registered_domain(entry.link)
    domain = re.sub(r"^(www\.)?", "", domain)
    likes_total = sum(likes_dict.get(entry.link, OrderedDict()).values())

    response = jsonify({
        "url": entry.link,
        "title": entry.title,
        "author": entry.author,
        "domain": domain,
        "likes": likes_total,
        "categories": [
            [s, CATEGORIES[s][0], CATEGORIES[s][2]]
            for s in entry.categories if s in CATEGORIES
        ],
    })
    response.headers["Access-Control-Allow-Origin"] = "*"
    return _set_seen_cookie(response, seen, entry.link)


@app.route("/api/categories")
@app.route(f"{prefix}/api/categories")
def api_categories():
    """Blog-mode topics as shown in the Topics menu, for native clients.

    Group ids are slugs of the group names so clients can localise them;
    counts are blog posts per topic, spam excluded.
    """
    counts = {}
    for entry in urls_cache:
        if "spam" in entry.categories:
            continue
        for slug in entry.categories or ["uncategorized"]:
            counts[slug] = counts.get(slug, 0) + 1

    groups = [
        {
            "id": re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
            "label": name,
            "categories": [
                {
                    "slug": slug,
                    "label": CATEGORIES[slug][0],
                    "description": CATEGORIES[slug][1],
                    "emoji": CATEGORIES[slug][2],
                    "count": counts.get(slug, 0),
                }
                for slug in slugs
            ],
        }
        for name, slugs in CATEGORY_GROUPS.items()
    ]

    response = jsonify({"groups": groups})
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Cache-Control"] = "public, max-age=300"
    return response


DECK_MAX = 10
# Modes whose content is a plain iframe, so a post can be swapped in client-side.
DECK_MODES = {0, 2, 4, 5, 6}


def _deck_item(entry, base_params, next_link, current_mode):
    """Build one deck post: display fields plus its server-rendered header slots."""
    link = entry.link
    reactions_dict = likes_dict.get(link, OrderedDict())
    reactions_list = [
        (emoji, count)
        for emoji, count in reactions_dict.items()
        if emoji in like_emoji_list
    ]
    flag_content_count = flagged_content_dict.get(link, 0)

    domain = re.sub(r"^(www\.)?", "", get_registered_domain(link))
    url = _https_url(link)

    params = dict(base_params)
    params["url"] = url
    qs = urlencode(params)
    qs_no_url = urlencode(base_params)
    query_string = "?" + qs_no_url if qs_no_url else ""

    has_embedding = bool(embeddings_cache) and link in embeddings_cache
    post_categories = [
        (s, CATEGORIES[s][0], CATEGORIES[s][2])
        for s in entry.categories if s in CATEGORIES
    ]

    ctx = {
        "prefix": prefix + "/",
        "url": url,
        "source_url": link,
        "qs": qs,
        "query_string": query_string,
        "title": entry.title,
        "domain": domain,
        "next_link": next_link,
        "reactions_dict": reactions_dict,
        "reactions_list": reactions_list,
        "post_categories": post_categories,
        "flag_content_count": flag_content_count,
        "current_mode": current_mode,
        "has_embedding": has_embedding,
    }

    similar_href = ""
    if current_mode == 0 and has_embedding:
        similar_params = {"url": link}
        similar_params.update(base_params)
        similar_href = f"{prefix}/similar?{urlencode(similar_params)}"

    return {
        "url": url,
        "source_url": link,
        "title": entry.title,
        "author": entry.author,
        "domain": domain,
        "page_url": prefix + "/?" + qs,
        "next_link": next_link,
        "seen_hash": _hash_url(link),
        # Five or more flags replaces the embed with an interstitial.
        "flagged": flag_content_count >= 5,
        "similar_href": similar_href,
        "slots": {
            "reactions": render_template("partials/reactions.html", **ctx),
            "post-cats": render_template("partials/post_cats.html", **ctx),
            "url-display-phone": render_template("partials/url_display.html", **ctx),
            "share-dropdown": render_template("partials/share_links.html", **ctx),
            "mobile-more-dropdown": render_template("partials/mobile_more.html", **ctx),
            "flag-dropdown": render_template("partials/flag_panel.html", **ctx),
            "flag-btn-label": render_template("partials/flag_label.html", **ctx),
        },
    }


@app.route("/api/deck")
@app.route(f"{prefix}/api/deck")
def api_deck():
    """Upcoming posts with pre-rendered header slots, so Next needs no navigation."""
    cache, current_mode = _select_mode_cache(request.args)
    if current_mode not in DECK_MODES:
        return jsonify({"error": "mode does not support deck"}), 400

    # Unfiltered, so the current post's categories resolve even when it sits
    # outside the active search or category filter.
    mode_cache = cache
    # Same order as index(): search narrows the pool, then category filters.
    search_query = request.args.get("search", "").lower()
    cache = _apply_search_filter(cache, search_query)
    current_cat = _resolve_current_cat(request, current_mode)
    excluded_cats = _excluded_cats(request)
    cache = _apply_cat_filters(cache, current_cat, excluded_cats)
    if not cache:
        return jsonify({"error": "no posts available"}), 404

    try:
        count = int(request.args.get("count", 3))
    except ValueError:
        count = 3
    count = max(1, min(count, DECK_MAX))

    cur_url = request.args.get("url", "")
    cur_cats = next(
        (e.categories for e in mode_cache if _urls_match(e.link, cur_url)),
        [],
    )

    base_params = {
        k: v
        for k, v in request.args.items()
        if k not in ("count", "url", "exclude")
    }

    seen = _get_seen(request)
    entries = []
    # Posts already held by the client stay out of a refill, including after
    # the seen pool has been exhausted and selection starts recycling.
    queued = {
        _url_key(value)
        for value in request.args.getlist("exclude")
        if value
    }
    if cur_url:
        queued.add(_url_key(cur_url))
    if cur_url:
        seen = seen | {_hash_url(cur_url)}
    for _ in range(count):
        if current_mode == 6:
            cur_idx = next(
                (
                    i
                    for i, candidate in enumerate(cache)
                    if _urls_match(candidate.link, cur_url)
                ),
                -1,
            )
            entry = next(
                (
                    candidate
                    for candidate in cache[cur_idx + 1 :]
                    if _url_key(candidate.link) not in queued
                ),
                None,
            )
            if cur_idx < 0 or entry is None:
                break
            entries.append(entry)
            queued.add(_url_key(entry.link))
            seen = seen | {_hash_url(entry.link)}
            cur_url, cur_cats = entry.link, entry.categories
            continue

        remaining = [
            candidate
            for candidate in cache
            if _url_key(candidate.link) not in queued
        ]
        if not remaining:
            break
        entry = _pick_next_entry(
            remaining,
            cur_url,
            seen,
            cur_cats,
            current_cat,
            current_mode,
        )
        if entry is None:
            break
        entries.append(entry)
        queued.add(_url_key(entry.link))
        seen = seen | {_hash_url(entry.link)}
        cur_url, cur_cats = entry.link, entry.categories

    posts = []
    for i, entry in enumerate(entries):
        # Each post's no-JS "next" link is the page_url of the one queued behind it.
        next_link = None
        if i + 1 < len(entries):
            next_params = dict(base_params)
            next_params["url"] = _https_url(entries[i + 1].link)
            next_link = prefix + "/?" + urlencode(next_params)
        posts.append(_deck_item(entry, base_params, next_link, current_mode))

    response = jsonify({"posts": posts, "version": ASSET_VERSION})
    # Picked per request from the caller's seen cookie and exclude list, so a
    # stored copy would hand one reader the batch built for another.
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/like-target")
@app.route(f"{prefix}/api/like-target")
def api_like_target():
    """The post a like on ?url advances to: its nearest unseen neighbour.

    Mirrors the /like route's first choice so the instant path and the plain
    form POST land on the same post.
    """
    cache, current_mode = _select_mode_cache(request.args)
    url = request.args.get("url", "")
    if current_mode not in DECK_MODES or not url:
        return jsonify({"post": None})

    search_query = request.args.get("search", "").lower()
    cache = _apply_search_filter(cache, search_query)
    current_cat = _resolve_current_cat(request, current_mode)
    excluded_cats = _excluded_cats(request)
    cache = _apply_cat_filters(cache, current_cat, excluded_cats)

    seen = _get_seen(request) | {_hash_url(url)}
    sim = find_similar(url, seen, cache)
    if sim is None:
        return jsonify({"post": None})

    base_params = {k: v for k, v in request.args.items() if k != "url"}

    # Resolve the similar post's own next link too, so the no-JS anchor is not
    # left pointing at the post we came from.
    nxt = _pick_next_entry(
        cache,
        sim.link,
        seen | {_hash_url(sim.link)},
        sim.categories,
        current_cat,
        current_mode,
    )
    next_link = None
    if nxt:
        next_params = dict(base_params)
        next_params["url"] = _https_url(nxt.link)
        next_link = prefix + "/?" + urlencode(next_params)

    response = jsonify(
        {"post": _deck_item(sim, base_params, next_link, current_mode)}
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/opml")
@app.route(f"{prefix}/opml")
def opml():
    global opml_cache
    if opml_cache is None:  # first call before update_all ran?
        opml_cache = generate_opml_feed()
    return Response(opml_cache, mimetype="text/x-opml+xml")


# Cloud Run probe endpoints. Registered without the URL prefix because the
# probes talk to the container port directly, not through the kagi.com proxy.
# Both are intentionally contentless -- the deployment is
# --allow-unauthenticated, so the run.app URL exposes them publicly.


@app.route("/readyz")
def readyz():
    """Startup gate: 503 until this instance has feeds it can serve.

    Every feed is fetched at import time, and gunicorn's master binds the port
    before the worker gets that far, so a TCP probe passes on an instance that
    is still minutes away from serving a post. `urls_cache` is the cache every
    mode falls back to, so having it is what "ready" means.
    """
    if not urls_cache:
        return Response("feeds not loaded\n", status=503, mimetype="text/plain")
    return Response("ok\n", mimetype="text/plain")


@app.route("/healthz")
def healthz():
    """Liveness: 503 once the gcsfuse data mount has gone away.

    gcsfuse_run.sh daemonizes gcsfuse, so a mount that dies after startup
    leaves this process happily serving reads while every like, note and flag
    write fails into a swallowed exception. A dead FUSE daemon leaves the
    mountpoint in place but fails stat() with ENOTCONN, which is the cheapest
    signal available: one syscall, no GCS round trip.
    """
    try:
        os.stat(DIR_DATA)
    except OSError as e:
        logger.error("healthz: data dir %s is unusable: %s", DIR_DATA, e)
        return Response("data unavailable\n", status=503, mimetype="text/plain")
    return Response("ok\n", mimetype="text/plain")


time_saved_likes = datetime.now()
time_saved_notes = datetime.now()
time_saved_flagged_content = datetime.now()

urls_cache = []
urls_yt_cache = []
urls_liked_cache = []
urls_gh_cache = []
urls_comic_cache = []
urls_flagged_cache = []

likes_dict = (
    _load_json(
        PATH_LIKES,
        lambda d: {url: OrderedDict(emojis) for url, emojis in d.items()},
    )
    or _load_json(
        PATH_FAVORITES_LEGACY,
        lambda d: {url: OrderedDict(emojis) for url, emojis in d.items()},
    )
    or {}
)
urls_liked_cache = []  # Initialize empty in case urls_cache isn't loaded yet
generate_liked_feed()  # Initialize the liked feed

notes_dict = _load_json(PATH_NOTES, deserialize_notes) or {}

flagged_content_dict = _load_json(PATH_FLAGGED) or {}


# get feeds
update_all()
update_embeddings()

opml_cache = generate_opml_feed()

# Update feeds every 5 minutes
scheduler = BackgroundScheduler()
scheduler.start()
scheduler.add_job(update_all, "interval", minutes=5)
scheduler.add_job(update_embeddings, "interval", minutes=5)


def save_all_data():
    """Save all data before shutdown."""
    logger.info("Saving all data before shutdown...")
    try:
        save_likes()
        logger.info("Saved %d likes", len(likes_dict))
    except Exception as e:
        logger.error("Error saving likes: %s", e)

    try:
        with open(PATH_NOTES, "w", encoding="utf-8") as file:
            json.dump(serialize_notes(notes_dict), file)
            logger.info("Saved %d notes", len(notes_dict))
    except Exception as e:
        logger.error("Error saving notes: %s", e)

    try:
        with open(PATH_FLAGGED, "w", encoding="utf-8") as file:
            json.dump(flagged_content_dict, file)
            logger.info("Saved %d flagged items", len(flagged_content_dict))
    except Exception as e:
        logger.error("Error saving flagged content: %s", e)

atexit.register(save_all_data)
atexit.register(lambda: scheduler.shutdown())
