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
               if body.get(key) not in (None, 0, '0')
               and data.get(key) in (None, 0, '0')}
    return {**data, **carried} if carried else data


def status_failed(body: dict[str, Any]) -> bool:
    # True is not a status; False == 0 would slip the tuple check.
    return any(body.get(key) is True
               or body.get(key) not in (None, 0, '0', False)
               for key in ('status_code', 'error_code'))


def _cover(raw):
    cover = as_dict(raw)
    uri = first_text(cover.get('uri'))
    template = first_text(cover.get('template_prefix'))
    if re.fullmatch(r'[\w/.-]+', uri) and '..' not in uri and re.fullmatch(r'[\w-]+', template):
        return f'https://p3-luna.douyinpic.com/img/{uri}~{template}-resize:480:480.png'
    urls = [u for u in as_list(cover.get('urls'))
            if isinstance(u, str) and not u.rstrip('/').endswith('/img')]
    # Try every candidate: the first url being plain-http/garbage
    # used to end the chain even when a later https url was fine.
    for candidate in urls:
        if url := image_url(candidate):
            return url
    return image_url(raw) if not urls else ''


def _first_cover(*candidates) -> str:
    for candidate in candidates:
        if candidate and (url := _cover(candidate)):
            return url
    return ''


def qishui_playlist(raw: dict[str, Any]) -> CatalogItem | None:
    remote_id = first_text(raw.get('id'), raw.get('playlist_id'))
    title = first_text(raw.get('public_title'), raw.get('title'), raw.get('name'))
    if not re.fullmatch('[1-9][0-9]{0,19}', remote_id) or not title:
        return None
    if is_private_row(raw):
        return None
    return CatalogItem(id=remote_id, provider='qishui', kind='playlist', title=title,
        subtitle=first_text(as_dict(raw.get('owner')).get('nickname'), raw.get('desc'))[:256],
        cover_url=_first_cover(raw.get('url_cover'), raw.get('cover_url')),
        play_count=bounded_int(raw.get('count_play')),
        track_count=bounded_int(raw.get('count_tracks') or raw.get('track_count')))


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
    for block in as_list(unwrapped.get('inner_block'))[:64]:
        for resource in as_list(as_dict(block).get('resources'))[:256]:
            entity = as_dict(as_dict(resource).get('entity'))
            item = qishui_playlist(as_dict(entity.get('playlist')))
            if item:
                found.setdefault(item.id, item)
    return list(found.values())


def track_entity(resource: dict[str, Any]) -> dict[str, Any]:
    entity = as_dict(resource.get('entity')) or resource
    return as_dict(as_dict(entity.get('track_wrapper')).get('track')) or as_dict(entity.get('track'))


def qishui_song(raw: dict[str, Any]) -> CatalogItem | None:
    sid = first_text(raw.get('id'), raw.get('track_id'))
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
    for a in as_list(raw.get('artists'))[:32]:
        if not isinstance(a, dict):
            continue
        name = first_text(a.get('name'), a.get('simple_display_name'),
                          as_dict(a.get('user_info')).get('nickname'))
        if name:
            artists.append(a)
            names.append(name)
    album = as_dict(raw.get('album'))
    meta = {'artist': names[0] if names else '', 'artist_id': first_text(artists[0].get('id')) if artists else '',
            'album': first_text(album.get('name'), raw.get('album_name')), 'album_id': first_text(album.get('id'))}
    return CatalogItem(id=sid, provider='qishui', kind='song', title=title,
        subtitle=' / '.join(n for n in names if n),
        cover_url=_first_cover(album.get('url_cover'),
                               album.get('cover_url'),
                               raw.get('url_cover'),
                               raw.get('cover_url')),
        duration_ms=bounded_int(raw.get('duration') or raw.get('duration_ms')) or None,
        metadata={k: v for k, v in meta.items() if v})
