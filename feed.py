"""
Feed logic shared by `/feed` (bot) and the daily digest (`digest.py`): no Telegram code.

Contents:
    - text cleaning: URL_RE, DOMAIN_RE, MENTION_RE, COMMAND_RE, UNSAFE_TEXT_PATTERNS,
      has_bare_domain, is_unsafe_description (strict, LLM descriptions), strip_control_bidi, html_to_text, fallback_description, sanitize_title;
    - MSK time: MSK, msk_day_bounds, msk_date, format_date_ru;
    - 24 h fetch cache: fetch_recent (hub RSS feeds, 5-minute reuse per hub, handler wait mode);
    - ranking (Decision 6): select_feed, select_digest_site, select_digest_hubs;
    - ranked-list persistence: create_list, load_page;
    - rendering (Decision 7): render_page / render_list_page -> (text, rows), where rows
      are `list[list[tuple[str, str]]]` of (button text, callback data);
    - callback codec (Decision 5): encode_summary, encode_more, decode_list_callback;
    - InFlightRegistry (Decision 13) and the single module instance REGISTRY;
    - view_source(list_kind) for habr_store.record_view.

Paging offsets. `hl:m:{list_id}:{offset}` carries a 0-based multiple of 10.
    - digest lists (`digest_site`, `digest_hubs`): the digest message itself shows
      positions 1-5, so a page opened by offset covers items [offset+5, offset+15):
      offset 0 -> positions 6-15, offset 10 -> 16-25;
    - `feed` lists: page 1 (positions 1-10) is sent by the command, so a page covers
      items [offset, offset+10) and the first "more" button carries offset 10;
      offset 0 is not a valid "more" offset for a feed list.
The codec accepts an offset only if it is a multiple of 10 valid for the list kind and
the page start lies within the list.

Clock: `_now()` is the single patchable clock source; FETCH_CACHE_TTL is patchable too.
"""

import html
import logging
import re
import threading
import unicodedata
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, NamedTuple

from bs4 import BeautifulSoup

import habr_api
import habr_store

logger = logging.getLogger(__name__)

# =============================================================================
# Constants and user-facing texts
# =============================================================================

MSK = timezone(timedelta(hours=3))

FEED_WINDOW = timedelta(hours=24)
FETCH_CACHE_TTL = timedelta(minutes=5)
LIST_MAX_AGE = timedelta(days=habr_store.RANKED_LIST_TTL_DAYS)
PAGE_SIZE = 10
BUTTONS_PER_ROW = 5
DIGEST_TOP = 5            # positions shown by the digest message itself
TITLE_MAX_LEN = 200
CALLBACK_MAX_BYTES = 64

TEXT_STALE_BUTTON = 'Кнопка устарела'
TEXT_NO_SUBSCRIPTIONS = 'Подписок пока нет — /subscribe'
TEXT_FEED_EMPTY = 'За последние сутки в твоих хабах ничего нового'
TEXT_FEED_END = 'Это все новые статьи за сутки'
TEXT_DIGEST_END = 'Это все статьи за {date}'
TEXT_MORE_BUTTON = 'Ещё 10 ▶'
TEXT_ALREADY_RUNNING = 'Саммари уже готовится'
TEXT_WAITER = 'Саммари уже готовится, пришлю сюда'
TEXT_NO_TITLE = 'Без названия'

DIGEST_KINDS = ('digest_site', 'digest_hubs')
FEED_KIND = 'feed'

_MONTHS_GENITIVE = (
    'января', 'февраля', 'марта', 'апреля', 'мая', 'июня',
    'июля', 'августа', 'сентября', 'октября', 'ноября', 'декабря',
)

_VIEW_SOURCES = {'digest_site': 'digest', 'digest_hubs': 'digest', 'feed': 'feed'}

# ASCII digits only, no leading zeros, bounded lengths (Decision 5); applied with fullmatch
_LIST_CALLBACK_RE = re.compile(r'hl:([sm]):([1-9][0-9]{0,8}):(0|[1-9][0-9]{0,3})')
_MAX_LIST_ID = 10 ** 9 - 1
_MAX_POS_OR_OFFSET = 10 ** 4 - 1


def _now() -> datetime:
    """Single clock source (aware UTC); patched in tests."""
    return datetime.now(timezone.utc)


# =============================================================================
# Text cleaning (also used by summarizer and digest; names are a contract)
# =============================================================================

# Any scheme, not only http(s): tg://, ton:// and the like open things from plain text too
URL_RE = re.compile(r'(?:(?<![a-z0-9+.-])[a-z][a-z0-9+.-]{0,20}://|www\.)\S+', re.IGNORECASE)
# Not preceded by a word char, dot or @: e-mail addresses are not mentions
MENTION_RE = re.compile(r'(?<![\w.@])@\w+')
# Not preceded by a word char or slash: path parts like "a/b" are not commands
COMMAND_RE = re.compile(r'(?<![\w/])/[A-Za-z]\w*(?:@\w+)?')

# Bare domains ("evil.ru/login", "t.me/x", "bit.ly/abc"): Telegram auto-links a bare
# domain for any real TLD, even in plain text. Two strictness levels:
#   - DOMAIN_RE (every filter, also the lead fallback): "name.tld" followed by a path
#     or a port, for ANY TLD-looking suffix ("evil.icu/login", "evil.dev:8080/x"); or a
#     bare "name.tld" for _LINK_TLDS, common link TLDs that are not file extensions.
#     Loose on purpose: author text such as "Node.js" or "README.md" stays in the lead.
#   - has_bare_domain() (LLM descriptions only): ANY bare "name.tld" except the tech
#     names in _TECH_SUFFIXES / _TECH_NAMES ("Node.js", "config.yaml", "ASP.NET").
#     A false positive there only swaps the description for the cleaned lead.
_LINK_TLDS = (
    'ru', 'su', 'рф', 'com', 'org', 'me', 'ly', 'ua', 'by', 'kz', 'uz', 'info', 'biz',
    'xyz', 'top', 'site', 'online', 'club', 'shop', 'store', 'live', 'link', 'click',
    'win', 'tk', 'ml', 'ga', 'cf', 'gq', 'pw', 'ws', 'gl', 'gd', 'gg', 'cx', 'tv',
    'fm', 'uk', 'de', 'fr', 'cn', 'us', 'eu', 'pro', 'xn--[a-z0-9-]{1,59}',
)
_ANY_TLD = r'(?:[a-z]{2,24}|рф|xn--[a-z0-9-]{1,59})'
_DOMAIN_LABEL = r'[^\W_](?:[\w-]{0,61}[^\W_])?'
_DOMAIN_TAIL = r'(?:[/:][^\s]*)?'
_DOMAIN_START = rf'(?<![\w@.\-])(?:{_DOMAIN_LABEL}\.)+'
_DOMAIN_END = r'(?![\w\-]|\.\w)'
DOMAIN_RE = re.compile(
    rf'{_DOMAIN_START}'
    rf'(?:{_ANY_TLD}(?=/|:\d){_DOMAIN_TAIL}'
    rf'|(?:{"|".join(_LINK_TLDS)}){_DOMAIN_END}{_DOMAIN_TAIL})',
    re.IGNORECASE,
)
_BARE_DOMAIN_RE = re.compile(rf'{_DOMAIN_START}({_ANY_TLD}){_DOMAIN_END}', re.IGNORECASE)
# File extensions / language suffixes that are NOT delegated TLDs, plus .py (no open
# second-level registration). Real TLDs that double as extensions (md, sh, rs, io,
# net, ai, dev, app, zip, ...) are deliberately absent: anyone can register them.
_TECH_SUFFIXES = frozenset({
    'js', 'mjs', 'cjs', 'jsx', 'ts', 'tsx', 'json', 'yaml', 'yml', 'toml', 'xml', 'csv',
    'txt', 'ini', 'cfg', 'conf', 'env', 'lock', 'log', 'sql', 'html', 'htm', 'css', 'scss',
    'vue', 'svelte', 'java', 'kt', 'kts', 'cs', 'cpp', 'hpp', 'rb', 'php', 'swift',
    'dart', 'lua', 'exe', 'dll', 'dylib', 'jar', 'ipynb', 'proto', 'gradle', 'py',
})
# Whole names that are real domains but read as product names in tech text
_TECH_NAMES = frozenset({'asp.net', 'ado.net', 'socket.io'})

# Everything a broadcast description / fallback lead must not contain
UNSAFE_TEXT_PATTERNS = (URL_RE, DOMAIN_RE, MENTION_RE, COMMAND_RE)


def has_bare_domain(text: str) -> bool:
    """Strict check for LLM descriptions: any "name.tld" that is not a known tech name."""
    for match in _BARE_DOMAIN_RE.finditer(text):
        if match.group(1).lower() in _TECH_SUFFIXES or match.group(0).lower() in _TECH_NAMES:
            continue
        return True
    return False


def is_unsafe_description(text: str) -> bool:
    """A broadcast description must contain no link of any form, mention or command."""
    return any(p.search(text) for p in UNSAFE_TEXT_PATTERNS) or has_bare_domain(text)

# Bidi controls: LRM, RLM, ALM, embeddings/overrides, isolates
_BIDI_CHARS = frozenset(
    ['\u200e', '\u200f', '\u061c']
    + [chr(c) for c in range(0x202A, 0x202F)]
    + [chr(c) for c in range(0x2066, 0x206A)]
)
_KEEP_CONTROLS = frozenset('\n\t')
_WS_RE = re.compile(r'\s+')
_SPACE_BEFORE_PUNCT_RE = re.compile(r'\s+([,.;:!?])')
_BLOCK_TAGS = (
    'p', 'div', 'br', 'li', 'ul', 'ol', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
    'blockquote', 'pre', 'table', 'tr', 'td', 'th', 'figure', 'figcaption', 'hr', 'section',
)


# Cc = C0/C1 controls; Cf = format chars (zero-width, soft hyphen, BOM, bidi marks);
# Zl/Zp = line/paragraph separators
_STRIP_CATEGORIES = frozenset({'Cc', 'Cf', 'Zl', 'Zp'})


def strip_control_bidi(text: str) -> str:
    """
    Removes control characters (Cc), format characters (Cf: zero-width chars, soft
    hyphen, BOM; also ZWJ, so joined emoji fall apart into their parts), line and
    paragraph separators (Zl/Zp) and bidi controls. Newline and tab are kept; callers
    that need one line collapse whitespace themselves. Non-strings give ''.
    """
    if not isinstance(text, str):
        return ''
    return ''.join(
        ch for ch in text
        if ch in _KEEP_CONTROLS
        or (ch not in _BIDI_CHARS and unicodedata.category(ch) not in _STRIP_CATEGORIES)
    )


def _collapse_ws(text: str) -> str:
    return _WS_RE.sub(' ', text).strip()


def html_to_text(html_text: str) -> str:
    """HTML -> plain text: entities unescaped, tags stripped, whitespace collapsed."""
    if not isinstance(html_text, str) or not html_text:
        return ''
    soup = BeautifulSoup(html.unescape(html_text), 'html.parser')
    for tag in soup.find_all(('script', 'style')):
        tag.decompose()
    # Separate block elements only: inline markup like <b>Py</b>thon stays one word
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before(' ')
        tag.insert_after(' ')
    return _collapse_ws(soup.get_text())


def _cut_on_word(text: str, limit: int) -> str:
    """Cuts to <= limit chars on a word boundary, adding an ellipsis."""
    if len(text) <= limit:
        return text
    head = text[:max(limit - 1, 0)]
    if not text[len(head)].isspace() and ' ' in head:
        head = head.rsplit(' ', 1)[0]
    head = head.rstrip(' ,;:-—')
    return head + '…' if head else ''


def fallback_description(lead_html: str, limit: int = 250) -> str:
    """
    Short plain-text description from the raw lead HTML: control/bidi characters,
    URLs (also bare domains), @mentions and /commands removed, cut to <= `limit` chars on a word boundary.
    Empty lead -> ''.
    """
    text = strip_control_bidi(html_to_text(lead_html))
    for pattern in UNSAFE_TEXT_PATTERNS:
        text = pattern.sub(' ', text)
    # Removed fragments leave "word , next": glue punctuation back
    return _cut_on_word(_SPACE_BEFORE_PUNCT_RE.sub(lambda m: m.group(1), _collapse_ws(text)), limit)


def sanitize_title(title: Any, limit: int = TITLE_MAX_LEN) -> str:
    """User-visible title: unescaped, control/bidi removed, one line, <= limit chars."""
    if not isinstance(title, str):
        return TEXT_NO_TITLE
    text = _collapse_ws(strip_control_bidi(html.unescape(title)))
    if not text:
        return TEXT_NO_TITLE
    if len(text) > limit:
        text = text[:limit - 1].rstrip() + '…'
    return text


# =============================================================================
# MSK dates
# =============================================================================


def format_date_ru(day: date) -> str:
    """date(2026, 11, 2) -> '2 ноября' (Russian month genitive)."""
    return f'{day.day} {_MONTHS_GENITIVE[day.month - 1]}'


def msk_date(moment: datetime) -> date:
    """MSK calendar date of an aware datetime."""
    return moment.astimezone(MSK).date()


def msk_day_bounds(day: date) -> tuple[datetime, datetime]:
    """UTC bounds [D 00:00 MSK, D+1 00:00 MSK) of the MSK day D."""
    start = datetime(day.year, day.month, day.day, tzinfo=MSK)
    return start.astimezone(timezone.utc), (start + timedelta(days=1)).astimezone(timezone.utc)


def view_source(list_kind: str) -> str:
    """Ranked-list kind -> article_views source."""
    try:
        return _VIEW_SOURCES[list_kind]
    except KeyError:
        raise ValueError(f'unknown ranked list kind: {list_kind!r}') from None


# =============================================================================
# 24 h fetch cache
# =============================================================================

_cache_lock = threading.Lock()
# lower-case hub alias -> (fetched at, light RSS items of that hub's feed)
_cache: dict[str, tuple[datetime, list[dict]]] = {}


def _unique_aliases(subscriptions) -> list[str]:
    """Subscribed aliases in their own case, deduplicated case-insensitively."""
    result, seen = [], set()
    for alias in subscriptions:
        if isinstance(alias, str) and alias.lower() not in seen:
            seen.add(alias.lower())
            result.append(alias)
    return result


def fetch_recent(subscriptions, now: datetime | None = None) -> list[dict]:
    """
    Items of the last 24 h from the RSS feeds of the `subscriptions` hubs for `/feed`.
    Each hub feed is cached separately for FETCH_CACHE_TTL, so users with overlapping
    hubs share requests and a deadline hit keeps the feeds fetched so far. Missing
    feeds are fetched with habr_api.fetch_rss_since in handler mode, one request per
    hub. RSS carries no score/comments: known metadata from habr_store (e.g. filled by
    the digest) is merged in, and new articles are stored without overwriting rows.
    Single-flight: concurrent callers wait for the running fetch. One handler deadline
    (habr_api.HANDLER_DEADLINE) bounds the whole call: this wait (also capped by
    HANDLER_WAIT_TIMEOUT) plus every feed request; then HabrBusy.
    HabrBusy / HabrUnavailable propagate.
    """
    now = now or _now()
    aliases = _unique_aliases(subscriptions)
    lists = {a.lower(): _fresh_cache(a.lower(), now) for a in aliases}
    if any(items is None for items in lists.values()):
        deadline = habr_api.handler_deadline()
        if not _cache_lock.acquire(timeout=habr_api.wait_budget(habr_api.HANDLER_WAIT_TIMEOUT, deadline)):
            raise habr_api.HabrBusy('feed fetch is already running')
        try:
            for stale in [k for k in _cache if _fresh_cache(k, now) is None]:
                del _cache[stale]
            for alias in aliases:
                key = alias.lower()
                if lists[key] is None:
                    lists[key] = _fresh_cache(key, now)          # fetched by the call we waited for
                if lists[key] is None:
                    light = habr_api.fetch_rss_since(now - FEED_WINDOW, hubs=[alias],
                                                     wait_timeout=habr_api.HANDLER_WAIT_TIMEOUT,
                                                     deadline=deadline)
                    # The network call is finished: only now is a DB transaction opened
                    habr_store.insert_missing_habr_articles(light)
                    _cache[key] = (now, light)
                    lists[key] = light
        finally:
            _cache_lock.release()
    return _with_stored_metadata(_merge_hub_items(lists.values()))


def _merge_hub_items(lists) -> list[dict]:
    """Per-hub light lists -> one item per habr_id with the union of their hubs, newest first."""
    merged: dict[int, dict] = {}
    for items in lists:
        for item in items:
            kept = merged.setdefault(item['habr_id'], {**item, 'hubs': []})
            kept['hubs'] += [h for h in item.get('hubs') or () if h not in kept['hubs']]
    return sorted(merged.values(), key=lambda i: i['published_at'], reverse=True)


def _with_stored_metadata(light: list[dict]) -> list[dict]:
    """Light RSS items with score/comments taken from habr_store when a full fetch stored them."""
    stored = habr_store.get_habr_articles(i['habr_id'] for i in light)
    result = []
    for item in light:
        meta = stored.get(item['habr_id']) or {}
        result.append({**item, 'score': meta.get('score'), 'comments': meta.get('comments_count')})
    return result


def _fresh_cache(key: str, now: datetime) -> list[dict] | None:
    cache = _cache.get(key)
    if cache is None:
        return None
    age = now - cache[0]
    if timedelta(0) <= age < FETCH_CACHE_TTL:
        return cache[1]
    return None


# =============================================================================
# Ranking and filtering (Decision 6) — pure functions over normalized items
# =============================================================================


def _score(item: dict) -> int:
    value = item.get('score')
    return value if isinstance(value, int) else 0


def _comments(item: dict) -> int:
    value = item.get('comments')
    return value if isinstance(value, int) else 0


def _published(item: dict) -> datetime | None:
    value = item.get('published_at')
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value
    return None


def _subscribed(item: dict, subscriptions: set[str]) -> bool:
    """True if any COLLECTIVE hub of the item is subscribed (corporative never matches)."""
    for hub in item.get('hubs') or ():
        # (alias, type) tuples from habr_api; {alias, hub_type} dicts from habr_store
        alias, hub_type = (hub.get('alias'), hub.get('hub_type')) if isinstance(hub, dict) else hub
        if hub_type == 'collective' and isinstance(alias, str) and alias.lower() in subscriptions:
            return True
    return False


def _unique_unseen(items, seen: set[int], keep: Callable[[dict], bool]) -> list[dict]:
    result, taken = [], set()
    for item in items:
        habr_id = item.get('habr_id')
        if habr_id in seen or habr_id in taken or _published(item) is None or not keep(item):
            continue
        taken.add(habr_id)
        result.append(item)
    return result


def _lower_set(subscriptions) -> set[str]:
    return {s.lower() for s in subscriptions if isinstance(s, str)}


def select_feed(items, subscriptions, seen, now: datetime) -> list[dict]:
    """
    `/feed` list: published within [now-24h, ...), any collective hub subscribed,
    minus seen; ordered score DESC, published DESC.
    """
    subs = _lower_set(subscriptions)
    since = now - FEED_WINDOW
    selected = _unique_unseen(
        items, set(seen), lambda i: _published(i) >= since and _subscribed(i, subs),
    )
    return sorted(selected, key=lambda i: (_score(i), _published(i)), reverse=True)


def _day_filter(day: date) -> Callable[[dict], bool]:
    """Predicate 'published within the MSK day D' with the bounds computed once."""
    start, end = msk_day_bounds(day)
    return lambda item: start <= _published(item) < end


def _digest_order(items: list[dict]) -> list[dict]:
    return sorted(items, key=lambda i: (_score(i), _comments(i), _published(i)), reverse=True)


def select_digest_site(items, seen, day: date) -> list[dict]:
    """Digest site list: items of the MSK day D minus seen; score, comments, published DESC."""
    return _digest_order(_unique_unseen(items, set(seen), _day_filter(day)))


def select_digest_hubs(items, subscriptions, seen, day: date, site_top) -> list[dict]:
    """
    Digest hubs list: the same day set where any collective hub is subscribed, minus
    seen and minus `site_top` (items or habr_ids of the site top-5); each article once.
    """
    subs = _lower_set(subscriptions)
    excluded = set(seen) | {t['habr_id'] if isinstance(t, dict) else t for t in site_top}
    in_day = _day_filter(day)
    return _digest_order(
        _unique_unseen(items, excluded, lambda i: in_day(i) and _subscribed(i, subs)),
    )


# =============================================================================
# Ranked-list persistence
# =============================================================================


def create_list(user_id: int, kind: str, list_date: date, items) -> int:
    """Persists a ranked list snapshot (positions 1..N in the given order); returns list_id."""
    return habr_store.create_ranked_list(
        user_id, kind, list_date.isoformat(), [i['habr_id'] if isinstance(i, dict) else i for i in items],
    )


def page_start(kind: str, offset: int) -> int:
    """0-based index of the first item of the page opened by `offset` (see module doc)."""
    return offset + DIGEST_TOP if kind in DIGEST_KINDS else offset


def next_offset(kind: str, offset: int, total: int) -> int | None:
    """Offset for the "more" button after the page opened by `offset`, None if nothing remains."""
    return offset + PAGE_SIZE if page_start(kind, offset) + PAGE_SIZE < total else None


def load_page(list_id: int, offset: int) -> dict | None:
    """
    List header plus the page opened by `offset`: `entries` = [(position, metadata|None)].
    None if the list does not exist. Metadata comes from habr_store (no network).
    """
    header = habr_store.get_ranked_list(list_id, offset=0, limit=0)
    if header is None:
        return None
    page = habr_store.get_ranked_list(list_id, offset=page_start(header['kind'], offset), limit=PAGE_SIZE)
    meta = habr_store.get_habr_articles(i['habr_id'] for i in page['items'])
    return {**header, 'offset': offset,
            'entries': [(i['position'], meta.get(i['habr_id'])) for i in page['items']]}


# =============================================================================
# Rendering (Decision 7)
# =============================================================================

Rows = list[list[tuple[str, str]]]


@dataclass(frozen=True)
class ArticlePreview:
    position: int
    title: str
    score: str
    comments: str
    description: str = ''

    @classmethod
    def from_meta(cls, position: int, meta: dict | None, description: str = ''):
        meta = meta or {}
        return cls(position, sanitize_title(meta.get('title')), _fmt_int(meta.get('score')),
                   _fmt_int(meta.get('comments_count', meta.get('comments'))), description)

    def line(self) -> str:
        return f'{self.position}. {self.title} — рейтинг {self.score}, комментарии {self.comments}'


class ArticleRows(list):
    """Keep (text, rows) for CLI/plain delivery and carry the same structured
    inputs to Telegram. Never parse rendered titles or model output as buttons.
    """

    def __init__(self, rows: Rows, list_id: int, heading: str, cards: list[ArticlePreview],
                 more: int | None, footer: str = ''):
        super().__init__(rows)
        self.list_id = list_id
        self.heading = heading
        self.cards = cards
        self.more = more
        self.footer = footer
        if more is not None:
            self.append(more_row(list_id, more))


def _fmt_int(value: Any) -> str:
    return str(value) if isinstance(value, int) else '—'


def render_line(position: int, meta: dict | None) -> str:
    """'11. Title — рейтинг 42, комментарии 7'; missing fields render as safe placeholders."""
    return ArticlePreview.from_meta(position, meta).line()


def number_rows(list_id: int, positions) -> Rows:
    """Numeric "summary" buttons in rows of 5."""
    buttons = [(str(p), encode_summary(list_id, p)) for p in positions]
    return [buttons[i:i + BUTTONS_PER_ROW] for i in range(0, len(buttons), BUTTONS_PER_ROW)]


def more_row(list_id: int, offset: int) -> list[tuple[str, str]]:
    return [(TEXT_MORE_BUTTON, encode_more(list_id, offset))]


def end_text(kind: str, list_date: date | str) -> str:
    if kind == FEED_KIND:
        return TEXT_FEED_END
    if isinstance(list_date, str):
        list_date = date.fromisoformat(list_date)
    return TEXT_DIGEST_END.format(date=format_date_ru(list_date))


def render_page(list_id: int, kind: str, list_date: date | str, entries, total: int,
                offset: int) -> tuple[str, Rows]:
    """
    One page: numbered lines, numeric buttons in rows of 5, `Ещё 10 ▶` only if more
    items remain, otherwise the end text. `entries` = [(position, metadata|None)].
    """
    cards = [ArticlePreview.from_meta(pos, meta) for pos, meta in entries]
    lines = [card.line() for card in cards]
    more = next_offset(kind, offset, total)
    footer = end_text(kind, list_date) if more is None else ''
    if footer:
        lines += ['', footer]
    heading = {'feed': 'Твои хабы за сутки', 'digest_site': 'Лучшее на Хабре',
               'digest_hubs': 'Твои хабы'}[kind]
    rows = ArticleRows(number_rows(list_id, [c.position for c in cards]),
                       list_id, heading, cards, more, footer)
    return '\n'.join(lines), rows


def render_list_page(list_id: int, offset: int) -> tuple[str, Rows] | None:
    """Loads and renders the page opened by `offset`; None if the list does not exist."""
    page = load_page(list_id, offset)
    if page is None:
        return None
    return render_page(list_id, page['kind'], page['list_date'], page['entries'], page['total'], offset)


def build_feed(user_id: int, now: datetime | None = None) -> tuple[str, Rows]:
    """
    `/feed` first page. No subscriptions -> TEXT_NO_SUBSCRIPTIONS without any fetch;
    nothing new -> TEXT_FEED_EMPTY; otherwise a persisted `feed` list and its page 1.
    HabrBusy / HabrUnavailable from the fetch propagate to the handler.
    """
    now = now or _now()
    subscriptions = habr_store.list_subscriptions(user_id)
    if not subscriptions:
        return TEXT_NO_SUBSCRIPTIONS, []
    items = fetch_recent(subscriptions, now)
    selected = select_feed(items, subscriptions, habr_store.get_viewed_ids(user_id), now)
    if not selected:
        return TEXT_FEED_EMPTY, []
    list_id = create_list(user_id, FEED_KIND, msk_date(now), selected)
    page = selected[:PAGE_SIZE]
    entries = [(pos, {'title': i.get('title'), 'score': i.get('score'), 'comments_count': i.get('comments')})
               for pos, i in enumerate(page, start=1)]
    return render_page(list_id, FEED_KIND, msk_date(now), entries, len(selected), 0)


# =============================================================================
# Callback codec (Decision 5)
# =============================================================================


def _check_codec_args(list_id: int, value: int, minimum: int) -> None:
    if not (isinstance(list_id, int) and 1 <= list_id <= _MAX_LIST_ID):
        raise ValueError(f'list_id out of range: {list_id!r}')
    if not (isinstance(value, int) and minimum <= value <= _MAX_POS_OR_OFFSET):
        raise ValueError(f'position/offset out of range: {value!r}')


def encode_summary(list_id: int, position: int) -> str:
    _check_codec_args(list_id, position, 1)
    return f'hl:s:{list_id}:{position}'


def encode_more(list_id: int, offset: int) -> str:
    _check_codec_args(list_id, offset, 0)
    return f'hl:m:{list_id}:{offset}'


@dataclass(frozen=True)
class ListCallback:
    """A validated `hl:` click. `value` is the position (s) or the offset (m)."""
    action: str
    list_id: int
    value: int
    kind: str
    list_date: str
    total: int
    habr_id: int | None = None

    def next_summary(self) -> str | None:
        if self.action == 's' and self.value < min(self.total, _MAX_POS_OR_OFFSET):
            return encode_summary(self.list_id, self.value + 1)
        return None


def _stale(user_id: int, data: Any, reason: str) -> None:
    """Logs a rejected click (user id, reason, short repr only) and returns None."""
    logger.warning('Stale list button: user_id=%s, reason=%s, data=%.40r', user_id, reason, data)
    return None


def decode_list_callback(data: Any, user_id: int, now: datetime | None = None) -> ListCallback | None:
    """
    Validates `hl:s:{list_id}:{pos}` / `hl:m:{list_id}:{offset}` against the store:
    list exists, belongs to `user_id`, age <= 30 days, position exists (s) or offset is
    a multiple of 10 valid for the list kind with the page start inside the list (m).
    Any failure -> None (answer TEXT_STALE_BUTTON), logged at WARNING. Never touches
    Habr or the LLM; malformed data never reaches the store.
    """
    match = _LIST_CALLBACK_RE.fullmatch(data) if isinstance(data, str) else None
    if match is None:
        return _stale(user_id, data, 'format')
    action, list_id, value = match.group(1), int(match.group(2)), int(match.group(3))
    if list_id < 1:
        return _stale(user_id, data, 'format')

    header = habr_store.get_ranked_list(list_id, offset=0, limit=0)
    if header is None:
        return _stale(user_id, data, 'missing')
    if header['user_id'] != user_id:
        return _stale(user_id, data, 'foreign')
    try:
        created = datetime.fromisoformat(header['created_at'])
    except (TypeError, ValueError):
        return _stale(user_id, data, 'bad created_at')
    if created.tzinfo is None:
        return _stale(user_id, data, 'bad created_at')
    if (now or _now()) - created > LIST_MAX_AGE:
        return _stale(user_id, data, 'expired')

    total, kind = header['total'], header['kind']
    habr_id = None
    if action == 's':
        if not 1 <= value <= total:
            return _stale(user_id, data, 'position')
        item = habr_store.get_ranked_list(list_id, offset=value - 1, limit=1)
        if item is None or not item['items'] or item['items'][0]['position'] != value:
            return _stale(user_id, data, 'position')
        habr_id = item['items'][0]['habr_id']
    else:
        minimum = 0 if kind in DIGEST_KINDS else PAGE_SIZE
        if value % PAGE_SIZE or value < minimum or page_start(kind, value) >= total:
            return _stale(user_id, data, 'offset')
    return ListCallback(action, list_id, value, kind, header['list_date'], total, habr_id)


# =============================================================================
# In-flight summary registry (Decision 13)
# =============================================================================

CLICK_STARTED = 'started'
CLICK_ALREADY_RUNNING = 'already_running'
CLICK_WAITER = 'waiter'


class ClickResult(NamedTuple):
    kind: str             # CLICK_STARTED / CLICK_ALREADY_RUNNING / CLICK_WAITER
    text: str | None      # answer for the user; None when the caller starts generation


class SummaryOrigin(NamedTuple):
    """Navigation belongs to a particular reader, never to the shared summary."""
    message_id: int
    next_callback: str | None


class GenerationOutcome(NamedTuple):
    result: Any
    error: Exception | None
    waiters: set[int]
    origins: dict[int, SummaryOrigin] | None = None


@dataclass
class _Entry:
    owner_chat: int
    waiters: set[int]
    origins: dict[int, SummaryOrigin]


class InFlightRegistry:
    """
    One summary generation per habr_id. The first clicker owns the generation; another
    chat becomes a waiter that receives the same result; a repeated click from the owner
    or an existing waiter registers nothing new.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._entries: dict[int, _Entry] = {}

    def click(self, habr_id: int, chat_id: int, origin: SummaryOrigin | None = None) -> ClickResult:
        with self._lock:
            entry = self._entries.get(habr_id)
            if entry is None:
                self._entries[habr_id] = _Entry(chat_id, set(), {chat_id: origin} if origin else {})
                return ClickResult(CLICK_STARTED, None)
            if chat_id == entry.owner_chat or chat_id in entry.waiters:
                return ClickResult(CLICK_ALREADY_RUNNING, TEXT_ALREADY_RUNNING)
            entry.waiters.add(chat_id)
            if origin:
                entry.origins[chat_id] = origin
            return ClickResult(CLICK_WAITER, TEXT_WAITER)

    def origin(self, habr_id: int, chat_id: int) -> SummaryOrigin | None:
        with self._lock:
            entry = self._entries.get(habr_id)
            return entry.origins.get(chat_id) if entry else None

    def _pop(self, habr_id: int) -> _Entry:
        with self._lock:
            return self._entries.pop(habr_id, None) or _Entry(0, set(), {})

    def finish(self, habr_id: int) -> set[int]:
        """Clears the entry; returns the waiter chat ids (owner not included)."""
        return self._pop(habr_id).waiters

    def run(self, habr_id: int, generate: Callable[[], Any]) -> GenerationOutcome:
        """
        Runs `generate()` for a started click and ALWAYS clears the entry (finally).
        An Exception from `generate` is returned in the outcome so the owner and the
        waiters get the same error; BaseException still clears the entry, then propagates.
        """
        result, error = None, None
        try:
            result = generate()
        except Exception as e:  # noqa: BLE001 — handed to the caller with the waiters
            error = e
        finally:
            entry = self._pop(habr_id)
        return GenerationOutcome(result, error, entry.waiters, entry.origins or None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


REGISTRY = InFlightRegistry()


def _reset_for_tests() -> None:
    """Clears the fetch cache and the module REGISTRY (same object kept)."""
    global _cache_lock
    # A fresh lock: a test that failed mid-fetch must not leave the next one blocked
    _cache_lock = threading.Lock()
    _cache.clear()
    REGISTRY.clear()
