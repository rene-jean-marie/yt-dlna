# -----------------------------------------------------------------------------
# yt-dlna - Reddit listing support
# -----------------------------------------------------------------------------
# yt-dlp only understands single Reddit posts (/comments/...). This module turns
# subreddit, user and multireddit listings (e.g. r/videos/top/?t=week) into a
# flat, yt-dlp-like playlist dict so sync.py can index them like any playlist.
#
# Access order: Reddit OAuth app credentials (reddit_client_id/reddit_client_secret
# in the service section) -> Netscape cookie file -> anonymous.
# -----------------------------------------------------------------------------

import re
import os
import time
import datetime
import threading
import http.cookiejar
import urllib.parse

import requests

import utils

_LOG_SRC = 'Reddit'
_USER_AGENT = 'linux:yt-dlna:1.0 (DLNA media gateway)'
_PAGE_SIZE = 100
_MAX_PAGES = 5

_token_lock = threading.Lock()
_token_cache = {}  # client_id -> (token, expires_at)

_HOST_RE = re.compile(r'^(?:https?://)?(?:[\w-]+\.)?reddit\.com(?=/|$)', re.I)
_SHORT_RE = re.compile(r'^/?(?:r|u|user)/[^/\s]+', re.I)


def _listing_path(url):
    """Returns (path, query) for a Reddit listing URL, or None if it is not one."""
    raw = (url or '').strip()
    if _HOST_RE.match(raw):
        parsed = urllib.parse.urlsplit(raw if '://' in raw else 'https://' + raw)
        path, query = parsed.path, parsed.query
    elif _SHORT_RE.match(raw):
        path, _, query = ('/' + raw.lstrip('/')).partition('?')
    else:
        return None
    path = path.rstrip('/')
    if path.endswith('.json'):
        path = path[:-5]
    # single posts are handled natively by yt-dlp
    if not path or '/comments/' in path + '/' or path.startswith('/video/'):
        return None
    if not re.match(r'^/(?:r|u|user)/[^/]+', path, re.I):
        return None
    # /u/name -> /user/name; a bare user listing means their submissions
    path = re.sub(r'^/u/', '/user/', path, flags=re.I)
    if re.fullmatch(r'/user/[^/]+', path, re.I):
        path += '/submitted'
    return path, query


def is_listing_url(url):
    return _listing_path(url) is not None


def _get_oauth_token(client_id, client_secret):
    with _token_lock:
        token, expires_at = _token_cache.get(client_id, (None, 0))
        if token and time.time() < expires_at - 60:
            return token
        resp = requests.post(
            'https://www.reddit.com/api/v1/access_token',
            auth=(client_id, client_secret),
            data={'grant_type': 'client_credentials'},
            headers={'User-Agent': _USER_AGENT},
            timeout=15
        )
        resp.raise_for_status()
        data = resp.json()
        if 'access_token' not in data:
            raise Exception(f"Reddit OAuth failed: {data.get('error', data)}")
        _token_cache[client_id] = (data['access_token'], time.time() + int(data.get('expires_in', 3600)))
        return data['access_token']


def _load_cookies(cookie_path):
    if not cookie_path:
        return None
    if not os.path.isabs(cookie_path):
        cookie_path = os.path.join(utils.CONFIG_DIR, cookie_path)
    if not os.path.exists(cookie_path):
        return None
    jar = http.cookiejar.MozillaCookieJar(cookie_path)
    jar.load(ignore_discard=True, ignore_expires=True)
    return jar


def _post_to_entry(post):
    """Maps a Reddit post to a flat playlist entry, or None if it has no video."""
    # crossposts carry the media on the original post
    src = (post.get('crosspost_parent_list') or [post])[0] or post
    media = src.get('secure_media') or src.get('media') or {}
    rv = media.get('reddit_video')

    if rv and rv.get('hls_url'):
        # HLS playlist carries audio + video and needs no Reddit login to play
        url = rv['hls_url']
        duration = rv.get('duration')
    elif src.get('post_hint') == 'rich:video' or media.get('oembed') or media.get('type'):
        url = src.get('url_overridden_by_dest') or src.get('url')
        duration = None
    else:
        return None
    if not url or not url.startswith(('http://', 'https://')):
        return None

    created = post.get('created_utc')
    upload_date = ''
    if created:
        upload_date = datetime.datetime.fromtimestamp(created, datetime.timezone.utc).strftime('%Y%m%d')

    return {
        'id': post.get('id'),
        'title': post.get('title') or 'Untitled',
        'url': url,
        'webpage_url': url,
        'uploader': f"u/{post['author']}" if post.get('author') else post.get('subreddit_name_prefixed', ''),
        'channel': post.get('subreddit_name_prefixed', ''),
        'duration': duration,
        'upload_date': upload_date,
        'timestamp': int(created) if created else None,
        'reddit_permalink': 'https://www.reddit.com' + post.get('permalink', ''),
    }


def fetch_listing(url, service_name='auto', limit_items=0, use_cookies=True, cookie_path=None):
    """Fetches a Reddit listing and returns {'title': ..., 'entries': [...]} of video posts."""
    parsed = _listing_path(url)
    if not parsed:
        raise ValueError(f"Not a Reddit listing URL: {url}")
    path, query = parsed

    config = utils.load_config()
    section = f"services:{(service_name or 'auto').strip().lower()}"
    client_id = config.get(section, 'reddit_client_id', fallback='').strip() or \
                config.get('services', 'reddit_client_id', fallback='').strip()
    client_secret = config.get(section, 'reddit_client_secret', fallback='').strip() or \
                    config.get('services', 'reddit_client_secret', fallback='').strip()

    session = requests.Session()
    session.headers['User-Agent'] = _USER_AGENT
    if client_id and client_secret:
        session.headers['Authorization'] = f"bearer {_get_oauth_token(client_id, client_secret)}"
        endpoint = f"https://oauth.reddit.com{path}"
        auth_desc = 'OAuth'
    else:
        jar = _load_cookies(cookie_path) if use_cookies else None
        if jar is not None:
            session.cookies.update(jar)
        endpoint = f"https://www.reddit.com{path}.json"
        auth_desc = 'cookies' if jar is not None else 'anonymous'

    params = dict(urllib.parse.parse_qsl(query))
    params.update({'raw_json': '1', 'limit': str(_PAGE_SIZE)})

    utils.log(_LOG_SRC, f"Fetching {path} ({auth_desc})", "reddit", level=4, type='D')

    entries = []
    for _ in range(_MAX_PAGES):
        resp = session.get(endpoint, params=params, timeout=20)
        if resp.status_code in (401, 403, 429):
            hint = ("rate limited" if resp.status_code == 429 else
                    "access denied - configure reddit_client_id/reddit_client_secret or a cookie file")
            raise Exception(f"Reddit HTTP {resp.status_code}: {hint}")
        resp.raise_for_status()
        data = resp.json().get('data', {})
        for child in data.get('children', []):
            if child.get('kind') != 't3':
                continue
            entry = _post_to_entry(child.get('data') or {})
            if entry:
                entry['playlist_index'] = len(entries) + 1
                entries.append(entry)
        if not data.get('after') or (limit_items > 0 and len(entries) >= limit_items):
            break
        params['after'] = data['after']

    return {'title': path.lstrip('/'), 'entries': entries}
