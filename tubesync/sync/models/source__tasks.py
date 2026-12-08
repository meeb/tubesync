from __future__ import annotations

import re
from collections import defaultdict
from xml.etree import ElementTree as ET

from curl_cffi import Session
from curl_cffi.requests.exceptions import RequestException

from common.curl_cffi_sessions import ChromeSession


def _local_name(tag: str) -> str:
    return tag.rsplit('}', 1)[-1]


def _element_to_dict(element: ET.Element):
    children = list(element)
    text = (element.text or '').strip()

    result = {f'@{_local_name(key)}': value for key, value in element.attrib.items()}

    if not children and not result:
        return text

    grouped = defaultdict(list)
    for child in children:
        grouped[_local_name(child.tag)].append(_element_to_dict(child))

    for name, values in grouped.items():
        result[name] = values[0] if len(values) == 1 else values

    if text:
        result['#text'] = text

    return result


def _clean_entry(entry: dict) -> dict:
    entry = dict(entry)
    group = entry.pop('group', {})
    if not isinstance(group, dict):
        group = {}

    description = group.pop('description', None)
    if description is not None:
        entry.setdefault('description', description)

    thumbnail = group.pop('thumbnail', None)
    if isinstance(thumbnail, dict) and '@url' in thumbnail:
        entry.setdefault('thumbnail', thumbnail['@url'])

    video = dict(group)
    for key in ('author', 'channelId', 'id', 'link'):
        video[key] = entry.pop(key, None)

    entry.setdefault('video', video)
    return entry


def get_feed_url(
    key: str,
    source_url: str,
    is_playlist: bool,
    session: Session,
) -> str:
    query_arg = f'playlist_id={key}'

    if key.startswith('UC'):
        query_arg = f'channel_id={key}'
    elif not is_playlist:
        urls = (source_url, source_url.replace('/c/', '/'))

        for url in urls:
            try:
                response = session.get(url, timeout=10)
                response.raise_for_status()
                html = response.text
            except RequestException:
                continue

            match = re.search(
                r'property="og:url"\s+content="[^"]+/channel/(UC[^"]+)"',
                html,
            )
            if match:
                query_arg = f'channel_id={match.group(1)}'
                break

    return f'https://www.youtube.com/feeds/videos.xml?{query_arg}'


def get_feed(key: str, source_url: str, is_playlist: bool):
    try:
        with ChromeSession() as session:
            feed_url = get_feed_url(
                key=key,
                source_url=source_url,
                is_playlist=is_playlist,
                session=session,
            )
            response = session.get(feed_url, timeout=20)
            response.raise_for_status()
            root = ET.fromstring(response.content)
    except (RequestException, ET.ParseError):
        return False

    if _local_name(root.tag) != 'feed':
        return False

    feed = _element_to_dict(root)
    if not isinstance(feed, dict):
        return False

    entries = feed.pop('entry', [])
    if isinstance(entries, dict):
        entries = [entries]
    elif not isinstance(entries, list):
        entries = []

    return True, feed, [_clean_entry(entry) for entry in entries]
