from typing import Any
import re
from .provider_base import as_dict, as_list, bounded_int, first_text, image_url, is_private_row
from .schemas import CatalogItem


def unwrap(body: Any) -> dict[str, Any]:
    # Upstream (or a proxy error page parsed as JSON) can answer a
    # list/string/number body; .get on it raised AttributeError out
    # of every caller that only expected a dict shape.
    if not isinstance(body, dict):
        return {}
    data = as_dict(body.get('data'))
    if not data:
        return body
    # The business verdict rides on the OUTER envelope
    # ({status_code: 1000006, data: {...generic shell...}}):
    # returning data alone swallowed it, so account search /
    # shelf / radio / detail all read a degraded shell as healthy.
    # Carry the outer status/error into the unwrapped body when
    # the inner body does not carry its own.
    carried = {key: body[key] for key in ('status_code', 'error_code')
               if _status_failed_value(body.get(key))
               and not _status_failed_value(data.get(key))}
    return {**data, **carried} if carried else data


def _status_failed_value(value) -> bool:
    # "00" / "0.0" / "+0" / "" are the same healthy zero a
    # re-serializing proxy sends; the tuple check read them as
    # failures and degraded healthy pages. True is not a
    # status; False == 0 is healthy.
    if value is None or value is False:
        return False
    if value is True:
        return True
    if isinstance(value, (int, float)):
        return value != 0
    text = str(value).strip()
    if not text:
        return False
    if re.fullmatch(r'[+-]?[0-9]+([.]0+)?', text):
        return int(text.split('.')[0]) != 0
    return True


def status_failed(body: dict[str, Any]) -> bool:
    return any(_status_failed_value(body.get(key))
               for key in ('status_code', 'error_code'))


def cursor_text(value) -> str:
    """Upstream cursor as a bounded string, or '' if unusable.

    Shared by the provider and the account search/feed pages:
    the account copies stringified only str/int, so a float
    cursor (123.0, re-serialized body) read as exhausted and
    paging stopped at page 1. An integral float is the same
    cursor; an overlong one is discarded rather than truncated
    into a different cursor."""
    if isinstance(value, bool) or value is None \
            or isinstance(value, (dict, list)):
        return ''
    if isinstance(value, float):
        return (str(int(value))
                if value.is_integer() and 0 <= value < 10 ** 20
                else '')
    text = first_text(value)
    if re.fullmatch('[0-9]+[.]0+', text):
        text = text.split('.')[0]
    return text if len(text) <= 512 else ''


def id_text(value) -> str:
    """Upstream id as text, identity-preserving or empty.

    A JSON float id (123456.0, from a proxy that re-serialized the
    body) used to stringify to "123456.0" and fail every id regex,
    dropping the song; an integral float below 10**20 converts
    back exactly. A >20-digit numeric id is not a luna id (every
    other id in this provider caps at 20 digits) and must not ride
    into favorites/resolve as a 30-digit identity. Bool/dict/list
    are never ids."""
    if isinstance(value, bool) or value is None \
            or isinstance(value, (dict, list)):
        return ''
    if isinstance(value, float):
        if not value.is_integer() or not 0 < value < 10 ** 20:
            return ''
        return str(int(value))
    if isinstance(value, int):
        return str(value) if 0 < value < 10 ** 20 else ''
    text = first_text(value)
    if re.fullmatch('[0-9]+[.]0+', text):
        text = text.split('.')[0]
    if text.isdigit() and len(text) > 20:
        return ''
    return text


def cursor_text(value) -> str:
    """Upstream cursor as a bounded string, or '' if unusable.

    A float cursor stringified to "123.0" and an unbounded
    5000-char cursor were stored and sent back verbatim on the
    next page (measured), drawing an error/empty page that could
    pin the feed degraded. An integral float is the same cursor;
    an overlong one is discarded (wrap/stall handling) rather
    than truncated into a different cursor. Shared by the
    provider feed/playlist paging and the account search/feed
    pages, which each had their own truncating copy."""
    if isinstance(value, bool) or value is None \
            or isinstance(value, (dict, list)):
        return ''
    if isinstance(value, float):
        return (str(int(value))
                if value.is_integer() and 0 <= value < 10 ** 20
                else '')
    text = first_text(value)
    if re.fullmatch('[0-9]+[.]0+', text):
        text = text.split('.')[0]
    return text if len(text) <= 512 else ''


def first_positive(*values) -> int:
    """First usable count/duration among spellings.

    `bounded_int(a or b)` let a malformed-but-truthy first spelling
    ("-5", "abc") shadow a valid second one: duration "-5" with a
    good duration_ms beside it read as unknown duration, and
    count_tracks="abc" hid track_count."""
    for value in values:
        if (number := bounded_int(value)) > 0:
            return number
    return 0


def _cover_text(value) -> str:
    """Normalize one cover candidate before image_url judges it:
    protocol-relative //host/path and an upper-case scheme are the
    same https cover, not a missing one (both used to blank the
    artwork and suppress every later candidate). Whitespace /
    control / backslash anywhere makes it unusable, matching the
    schema's clean_url bar."""
    if isinstance(value, dict):
        value = (value.get('url') or value.get('picUrl')
                 or value.get('uri'))
    if isinstance(value, list):
        for entry in value:
            if text := _cover_text(entry):
                return text
        return ''
    if not isinstance(value, str):
        return ''
    text = value.strip()
    if not text or '\\' in text or any(
            ord(ch) <= 0x20 or ord(ch) == 0x7f for ch in text):
        return ''
    if text.startswith('//'):
        # //host/path only; a bare // or ///path has no host.
        if not re.match(r'//[A-Za-z0-9.-]+(?::[0-9]+)?/', text):
            return ''
        return 'https:' + text
    match = re.match(r'(https?)://', text, re.IGNORECASE)
    if match:
        return match.group(1).lower() + text[match.end(1):]
    return text


def _cover(raw):
    cover = as_dict(raw)
    uri = first_text(cover.get('uri'))
    template = first_text(cover.get('template_prefix'))
    if re.fullmatch(r'[\w/.-]+', uri) and '..' not in uri and re.fullmatch(r'[\w-]+', template):
        return f'https://p3-luna.douyinpic.com/img/{uri}~{template}-resize:480:480.png'
    raw_urls = cover.get('urls')
    if isinstance(raw_urls, (str, dict)):
        # urls as one bare string / one {url} dict, not a list.
        raw_urls = [raw_urls]
    urls = []
    for u in as_list(raw_urls):
        if isinstance(u, dict):
            u = u.get('url') or u.get('uri') or u.get('picUrl')
        if isinstance(u, str) and not u.rstrip('/').endswith('/img'):
            urls.append(u)
    # Try every candidate: the first url being plain-http/garbage
    # used to end the chain even when a later https url was fine.
    # The dict's own uri/url fields are candidates too: a cover
    # dict carrying only uri="//cdn/…" (no template, no urls) used
    # to fall through to image_url(raw), which re-extracted the
    # same protocol-relative uri and rejected it.
    for candidate in [*urls, cover.get('url'), cover.get('picUrl'),
                      cover.get('uri'), raw]:
        if url := image_url(_cover_text(candidate)):
            return url
    return ''


def _first_cover(*candidates) -> str:
    for candidate in candidates:
        if candidate and (url := _cover(candidate)):
            return url
    return ''


def qishui_playlist(raw: dict[str, Any]) -> CatalogItem | None:
    remote_id = (id_text(raw.get('id'))
                 or id_text(raw.get('playlist_id'))
                 or id_text(raw.get('playlistId')))
    title = first_text(raw.get('public_title'), raw.get('title'), raw.get('name'))
    if not re.fullmatch('[1-9][0-9]{0,19}', remote_id) or not title:
        return None
    if is_private_row(raw):
        return None
    return CatalogItem(id=remote_id, provider='qishui', kind='playlist', title=title,
        subtitle=first_text(
            raw.get('owner') if isinstance(raw.get('owner'), str)
            else (as_dict(raw.get('owner')).get('nickname')
                  or as_dict(raw.get('owner')).get('name')
                  or as_dict(raw.get('owner')).get('user_name')),
            raw.get('desc'), raw.get('description'))[:256],
        cover_url=_first_cover(raw.get('url_cover'),
                               raw.get('cover_url'),
                               raw.get('cover'),
                               raw.get('pic_url'),
                               raw.get('coverImgUrl')),
        # camelCase spellings are the same counts; reading only
        # snake_case zeroed play/track counts on those pages.
        play_count=first_positive(raw.get('count_play'),
                                  raw.get('play_count'),
                                  raw.get('playCount')),
        track_count=first_positive(raw.get('count_tracks'),
                                   raw.get('track_count'),
                                   raw.get('trackCount')))


def discover_playlists(body: dict[str, Any]) -> list[CatalogItem]:
    """discover/mix shape: inner_block[].resources[].entity.playlist.

    There is no top-level playlists/items list; parsing for one yields 0.
    Each call returns only ~8-10 playlists regardless of count, so callers
    reroll and dedupe to fill a shelf.
    """
    found: dict[str, CatalogItem] = {}
    unwrapped = unwrap(body)
    if status_failed(unwrapped):
        # Degraded shell (e.g. status_code 1000006): its generic
        # playlists must not be served as the account shelf.
        return []
    # A shelf page carries ~10 playlists; caps keep a malformed or
    # hostile body from turning into 200k parsed items (measured).
    blocks = unwrapped.get('inner_block')
    if isinstance(blocks, dict):
        blocks = list(blocks.values())
    for block in as_list(blocks)[:64]:
        resources = as_dict(block).get('resources')
        if isinstance(resources, dict):
            resources = list(resources.values())
        for resource in as_list(resources)[:256]:
            resource = as_dict(resource)
            entity = as_dict(resource.get('entity'))
            # Shell entity.playlist must not shadow a full
            # resource.playlist beside it (same nesting variant
            # class as track_entity).
            item = (qishui_playlist(as_dict(entity.get('playlist')))
                    or qishui_playlist(as_dict(resource.get('playlist')))
                    # Entity itself is the playlist row (no
                    # wrapper key) on some discover pages.
                    or (qishui_playlist(entity)
                        if 'track' not in entity else None))
            if item:
                found.setdefault(item.id, item)
    return list(found.values())


def _song_like(raw: dict[str, Any]) -> bool:
    return bool(raw and (id_text(raw.get('id'))
                         or id_text(raw.get('track_id')))
                and first_text(raw.get('name'), raw.get('title')))


def track_entity(resource: dict[str, Any]) -> dict[str, Any]:
    """First parseable track among the nesting spellings.

    The old chain stopped at the first non-empty dict: a shell
    track_wrapper.track ({id} only, no title) shadowed a full
    entity.track beside it, and an entity dict with unrelated
    keys shadowed resource.track entirely — both dropped a song
    the page actually carried."""
    resource = as_dict(resource)
    entity = as_dict(resource.get('entity'))
    candidates = [
        as_dict(as_dict(entity.get('track_wrapper')).get('track')),
        as_dict(entity.get('track')),
        as_dict(as_dict(resource.get('track_wrapper')).get('track')),
        as_dict(resource.get('track')),
        # Bare entity/resource only when it is not a playlist
        # wrapper: a playlist dict also has id+title and must not
        # be mistaken for a song.
        entity if 'playlist' not in entity else {},
        resource if 'playlist' not in resource
        and 'entity' not in resource else {},
    ]
    for candidate in candidates:
        if _song_like(candidate):
            return candidate
    return next((c for c in candidates if c), {})


def qishui_song(raw: dict[str, Any]) -> CatalogItem | None:
    raw = as_dict(raw)
    sid = id_text(raw.get('id')) or id_text(raw.get('track_id'))
    title = first_text(raw.get('name'), raw.get('title'))
    # A 100k-char or punctuation id is not a track the client can
    # resolve, favorite or queue (real luna ids are short numerics).
    if not re.fullmatch('[A-Za-z0-9_-]{1,64}', sid) or not title:
        return None
    # Keep only named artists, in order: an unnamed first artist
    # left metadata.artist empty while artist_id pointed at that
    # unnamed entry, even though the subtitle named the second
    # artist -- identity matching keyed on the wrong singer.
    artists = []
    names = []
    # A single-artist dict (not a list) is a spelling variant, not
    # "no artists": as_list dropped it and the song lost its singer
    # for identity matching.
    # Try each spelling until one yields a named singer: a
    # shell artists=[{id}] must not shadow a full artist beside
    # it via `or` (truthy shell wins). Bare-string entries carry
    # the same singer identity as the dict form. Duplicate
    # credits ("A / A", same id or no id) keep the first
    # sighting only; a same-name different-id singer is a
    # different singer and stays.
    for spelling in ('artists', 'artist', 'singers', 'singer'):
        raw_artists = raw.get(spelling)
        if isinstance(raw_artists, (dict, str)):
            raw_artists = [raw_artists]
        for a in as_list(raw_artists)[:32]:
            if isinstance(a, str):
                a = {'name': a}
            if not isinstance(a, dict):
                continue
            name = first_text(
                a.get('name'), a.get('simple_display_name'),
                a.get('nickname'),
                as_dict(a.get('user_info')).get('nickname'))
            if name and (id_text(a.get('id')),
                         name.casefold()) not in {
                    (id_text(x.get('id')), n.casefold())
                    for x, n in zip(artists, names)}:
                artists.append(a)
                names.append(name)
        if names:
            break
    album = as_dict(raw.get('album'))
    if isinstance(raw.get('album'), list):
        # First *usable* album, not first dict: a shell {} at
        # the head shadowed the named/covered album beside it.
        album = next((a for a in raw['album']
                      if isinstance(a, dict)
                      and (first_text(a.get('name'),
                                      a.get('title'))
                           or a.get('url_cover')
                           or a.get('cover_url')
                           or a.get('cover'))), album)
    meta = {'artist': names[0] if names else '', 'artist_id': id_text(artists[0].get('id')) if artists else '',
            # Joined credits like NetEase: without metadata.artists
            # the client fell back to metadata.artist (first singer
            # only) for identity search on multi-artist songs.
            'artists': ' / '.join(names),
            # A bare-string album is the same spelling variant as
            # the dict form, not a missing album.
            'album': first_text(album.get('name'),
                                album.get('title'),
                                raw.get('album_name'),
                                raw.get('album')
                                if isinstance(raw.get('album'), str)
                                else ''),
            'album_id': id_text(album.get('id'))
            or id_text(album.get('album_id'))}
    return CatalogItem(id=sid, provider='qishui', kind='song', title=title,
        subtitle=' / '.join(n for n in names if n),
        cover_url=_first_cover(album.get('url_cover'),
                               album.get('cover_url'),
                               album.get('cover'),
                               raw.get('url_cover'),
                               raw.get('cover_url'),
                               raw.get('cover')),
        duration_ms=first_positive(raw.get('duration'),
                                   raw.get('duration_ms')) or None,
        metadata={k: v for k, v in meta.items() if v})
