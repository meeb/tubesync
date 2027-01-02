import cProfile
import difflib
import emoji
import gc
import io
import math
import os
import pstats
import string
import time

from collections import defaultdict
from functools import partial
from itertools import chain
from operator import attrgetter, itemgetter
from pathlib import Path
from urllib.parse import (
    unquote, urlencode, urlsplit, urlunsplit,
)  # fmt: skip

from django.core.exceptions import ImproperlyConfigured
from django.core.paginator import Paginator

from .errors import DatabaseConnectionError, QuerySetEmptyError


def get_usable_cpu_count() -> int:
    """
    Find a reasonable value for available CPUs.
    Checks: cgroups, scheduler, then physical count.
    """
    # Check Cgroup v2 (Modern Docker/K8s)
    cgroup_dir = Path('/sys/fs/cgroup')
    try:
        cpu_max_path = cgroup_dir / 'cpu.max'
        if cpu_max_path.exists():
            data = cpu_max_path.read_text().split()
            # Format: "$MAX $PERIOD" (e.g., "50000 100000")
            if 'max' != data[0]:
                quota = int(data[0])
                period = int(data[1])
                return max(1, math.ceil(quota / period))
    except (OSError, ValueError, IndexError):
        pass

    # Check Cgroup v1 (Legacy Docker/K8s)
    cgroup_cpu_dir = cgroup_dir / 'cpu'
    try:
        quota_path = cgroup_cpu_dir / 'cpu.cfs_quota_us'
        period_path = cgroup_cpu_dir / 'cpu.cfs_period_us'
        if quota_path.exists() and period_path.exists():
            quota = int(quota_path.read_text())
            period = int(period_path.read_text())
            if 0 < quota:
                return max(1, math.ceil(quota / period))
    except (OSError, ValueError):
        pass

    # Linux specific: Respects 'taskset' or CPU pinning
    try:
        affinity_count = len(os.sched_getaffinity(0))
        if 0 < affinity_count:
            return affinity_count
    except (AttributeError, NotImplementedError):
        pass

    # Returns total logical CPUs; defaults to 1
    return max(1, os.cpu_count() or 0)


def directory_and_stem(arg_path, /, all_suffixes=False):
    filepath = Path(arg_path)
    stem = Path(filepath.stem)
    while all_suffixes and stem.suffixes and '' != stem.suffix:
        stem = Path(stem.stem)
    return (filepath.parent, str(stem),)


def getenv(key, default=None, /, *, integer=False, string=True):
    '''
        Guarantees a returned type from calling `os.getenv`
        The caller can request the integer type,
          or use the default string type.
    '''

    args = dict(key=key, default=default, integer=integer, string=string)
    supported_types = dict(zip(args.keys(), (
        (str,), # key
        (
            bool,
            float,
            int,
            str,
            None.__class__,
        ), # default
        (bool,) * (len(args.keys()) - 2),
    )))
    unsupported_type_msg = 'Unsupported type for positional argument, "{}": {}'
    for k, t in supported_types.items():
        v = args[k]
        assert isinstance(v, t), unsupported_type_msg.format(k, type(v))

    d = str(default) if default is not None else None

    r = os.getenv(key, d)
    if r is None:
        if string: r = str()
        if integer: r = int()
    elif integer:
        r = int(float(r))
    return r


def glob_quote(filestr, /):
    _glob_specials = {
        '?': '[?]',
        '*': '[*]',
        '[': '[[]',
        ']': '[]]', # probably not needed, but it won't hurt
    }

    if not isinstance(filestr, str):
        raise TypeError(f'expected a str, got "{type(filestr)}"')

    return filestr.translate(str.maketrans(_glob_specials))


def is_empty_iterator(iterator):
    """
    Checks if an iterator is empty without fully consuming it.
    Returns: (is_empty_boolean, iterator)
    """
    returned_iterator = iterator
    try:
        first_item = next(iterator)
    except StopIteration:
        return True, iter([])
    else:
        # Put the first item back at the start of a new iterator
        # Chaining the single item with the original remaining stream
        returned_iterator = chain([first_item], iterator)
    return False, returned_iterator


def list_of_dictionaries(arg_list, /, arg_function=lambda x: x):
    assert callable(arg_function)
    _map_list = arg_list
    if callable(exhaust := getattr(arg_list, 'exhaust', None)):
        _map_list = exhaust()
    if isinstance(_map_list, list):
        _map_func = partial(lambda f, d: f(d) if isinstance(d, dict) else d, arg_function)
        return (True, list(map(_map_func, _map_list)),)
    return (False, arg_list,)


def mkdir_p(arg_path, /, *, mode=0o777):
    '''
        Reminder: mode only affects the last directory
    '''
    dirpath = Path(arg_path)
    return dirpath.mkdir(mode=mode, parents=True, exist_ok=True)


def multi_key_sort(iterable, specs, /, use_reversed=False, *, item=False, attr=False, key_func=None):
    result = list(iterable)
    if key_func is None:
        # itemgetter is the default
        if item or not (item or attr):
            key_func = itemgetter
        elif attr:
            key_func = attrgetter
    for key, reverse in reversed(specs):
        result.sort(key=key_func(key), reverse=reverse)
    if use_reversed:
        return list(reversed(result))
    return result


def validate_oidc_settings(issuer, client_id, client_secret, /):
    '''
        Refuse to start with a configuration that looks protected but is not.
    '''
    if not any((issuer, client_id, client_secret)):
        return
    if not all((issuer, client_id, client_secret)):
        raise ImproperlyConfigured(
            'OpenID Connect requires an issuer, a client ID and a client secret'
        )
    if not issuer.startswith('https://'):
        raise ImproperlyConfigured('The OpenID Connect issuer must use https://')


def parse_database_connection_string(database_connection_string: str):
    """
    Parses a connection string in a URL style format, such as:
        postgresql://tubesync:password@localhost:5432/tubesync
        mysql://someuser:somepassword@localhost:3306/tubesync
    into a Django-compatible settings.DATABASES dict format. 
    """
    django_backends = dict(
        postgresql='django.db.backends.postgresql',
        mysql='django.db.backends.mysql',
    )
    backend_options = defaultdict(dict)
    backend_options['postgresql'].update(dict(
        pool=dict(
            max_size=10, # default: None (static min_size pool)
            min_size=1, # default: 4
            num_workers=2, # default: 3
            timeout=180, # default: 30
        ),
    ))
    backend_options['mysql'].update(dict(
        charset='utf8mb4',
    ))
    db_overrides = defaultdict(dict)
    db_overrides['mysql'].update(dict(
        CONN_MAX_AGE=300,
    ))
    default_ports = defaultdict(int)
    default_ports['mysql'] = 3306
    default_ports['postgresql'] = 5432

    try:
        split_url = urlsplit(str(database_connection_string), allow_fragments=False)
    except Exception as e:
        raise DatabaseConnectionError(
            f'Failed to parse {database_connection_string!r} '
            f'as a database connection string: {e}'
        ) from e

    driver = split_url.scheme
    engine = django_backends.get(driver, None)
    if engine is None:
        raise DatabaseConnectionError(
            f'Database connection string '
            f'"{database_connection_string}" specified an '
            f'invalid driver, must be one of {tuple(django_backends)}'
        )

    # urlsplit parses the authority and credentials, including encoded
    # delimiters in the username or password.
    if (
        split_url.username is None
        or split_url.password is None
        or (split_url.hostname is None and driver != 'postgresql')
    ):
        raise DatabaseConnectionError(
            'Database connection string netloc must be in '
            'the format of user:pass@host'
        )

    # Reserved characters (such as '@' or ':') must be percent-encoded
    username = unquote(split_url.username)
    password = unquote(split_url.password)
    # An empty PostgreSQL host lets libpq use PGHOST or its default socket.
    hostname = split_url.hostname or ''

    try:
        port = split_url.port
    except ValueError as exc:
        raise DatabaseConnectionError(
            'Database connection string contained an invalid port, '
            f'ports must be integers: {exc}'
        ) from exc
    try:
        if port is None:
            port = split_url._replace(
                netloc=f'{split_url.netloc}:{default_ports[driver]}'
            ).port
        if not (0 < port < 2**16):
            raise ValueError('Port out of range')
    except ValueError as exc:
        raise DatabaseConnectionError(
            'Database connection string contained an invalid port, '
            f'ports must be between 1 and 65535, got {port or default_ports[driver]}'
        ) from exc

    database = split_url.path.removeprefix('/')
    if not database:
        raise DatabaseConnectionError(
            'Database connection string path must be a '
            'string in the format of /databasename'
        )    
    if '/' in database:
        raise DatabaseConnectionError(
            f'Database connection string path can only '
            f'contain a single string name, got: {database}'
        )

    db_dict = dict(
        DRIVER=driver,
        ENGINE=engine,
        USER=username,
        PASSWORD=password,
        HOST=hostname,
        PORT=port,
        NAME=database,
        CONN_HEALTH_CHECKS=True,
        CONN_MAX_AGE=0,
        OPTIONS=backend_options[driver],
    )
    db_dict.update(db_overrides[driver])

    return db_dict


def get_client_ip(request):
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip


def append_uri_params(uri, params):
    uri = str(uri)
    qs = urlencode(params)
    return urlunsplit(('', '', uri, qs, ''))


def clean_filename(filename: str) -> str:
    if not isinstance(filename, str):
        raise TypeError(f'filename must be a str, got {type(filename)}')
    to_scrub = r'<>\/:*?"|%'
    for char in list(to_scrub):
        filename = filename.replace(char, '')
    clean_filename = ''
    for c in filename:
        if c in string.whitespace:
            c = ' '
        if ord(c) > 30:
            clean_filename += c
    return clean_filename.strip()


def clean_emoji(s: str) -> str:
    if not isinstance(s, str):
        raise TypeError(f'parameter must be a str, got {type(s)}')
    return emoji.replace_emoji(s)


def truncate_filename(filename: str, *, max_bytes=216, encoding='utf-8') -> str:
    """
    Shortens a filename to fit within `max_bytes` bytes (not characters)
    while keeping its extension intact. Filesystems limit name length in
    bytes (commonly 255), so multi-byte titles can exceed the limit with
    far fewer characters (see issue #522). The default budget leaves
    headroom for prefixes/suffixes appended later (e.g. `.fNNN`,
    `.part-FragNN` fragments written by yt-dlp during downloads).

    Bytes are removed from the middle of the stem, keeping its start
    (usually the beginning of the title) and its end (usually unique
    suffixes such as the media key and format details, e.g.
    `{title_full}_{key}_{format}` from the default media format), joined
    by `_..._`. Truncation never splits a multi-byte character: partial
    trailing/leading sequences are dropped when decoding.
    """
    if not isinstance(filename, str):
        raise TypeError(f'filename must be a str, got {type(filename)}')

    full_bytes = filename.encode(encoding)
    max_bytes = max(96, min(232, max_bytes))
    if max_bytes >= len(full_bytes):
        return filename

    marker = '_..._'
    marker_bytes = marker.encode(encoding)
    path = Path(filename)
    name, ext = clean_filename(path.stem), clean_filename(path.suffix)
    ext_bytes = ext.encode(encoding)
    stem_bytes = name.encode(encoding)

    # Very unlikely: The extension itself exceeds the total budget.
    # We have no choice but to blind-cut the original string.
    if max_bytes < len(ext_bytes):
        return full_bytes[:max_bytes].decode(encoding, errors='ignore')

    # Calculate how much room we have for the stem
    available_stem_bytes = max_bytes - len(ext_bytes)

    # SIMPLE TRUNCATION: Extension fits, but there's no room for the marker
    # plus at least one byte of content.
    # We prioritize the tail (resolution/fps) over the head (date) here.
    if available_stem_bytes < 1 + len(marker_bytes):
        # Guard against [-0:] slice returning the full string
        tail_bytes = stem_bytes[-available_stem_bytes:] if 0 < available_stem_bytes else b''
        tail = tail_bytes.decode(encoding, errors='ignore').lstrip()
        return tail + ext

    # SMART TRUNCATION: We have room for extension, marker, and stem content.
    # This creates the "sandwich" that preserves both ends and cuts the middle.
    stem_budget = available_stem_bytes - len(marker_bytes)

    # Allocate budget between head and tail.
    # tail_keep is capped at 1/3 of total budget to ensure the head isn't starved.
    tail_keep = min(stem_budget // 2, max_bytes // 3)
    head_keep = stem_budget - tail_keep

    head = stem_bytes[:head_keep].decode(encoding, errors='ignore').rstrip()
    # Guard against [-0:] slice returning the full string
    tail_bytes = stem_bytes[-tail_keep:] if 0 < tail_keep else b''
    tail = tail_bytes.decode(encoding, errors='ignore').lstrip()

    return head + marker + tail + ext


def seconds_to_timestr(seconds):
    seconds = seconds % (24 * 3600)
    hour = seconds // 3600
    seconds %= 3600
    minutes = seconds // 60
    seconds %= 60
    return f'{hour:02d}:{minutes:02d}:{seconds:02d}'


def time_func(func):
    def wrapper(*args, **kwargs):
        start = time.perf_counter()
        result = func(*args, **kwargs)
        end = time.perf_counter()
        return (result, (end - start, start, end,),)
    return wrapper


def profile_func(func):
    def wrapper(*args, **kwargs):
        s = io.StringIO()
        with cProfile.Profile() as pr:
            pr.enable()
            result = func(*args, **kwargs)
            pr.disable()
            ps = pstats.Stats(pr, stream=s)
            ps.sort_stats(
                pstats.SortKey.CUMULATIVE
            ).print_stats()
        return (result, (s.getvalue(), ps, s,),)
    return wrapper


def remove_enclosed(haystack, /, open='[', close=']', sep=' ', *, valid=None, start=None, end=None):
    if not haystack:
        return haystack
    assert open and close, 'open and close are required to be non-empty strings'
    o = haystack.find(open, start, end)
    sep = sep or ''
    n = close + sep
    c = haystack.find(n, len(open)+o, end)
    if -1 in {o, c}:
        return haystack
    if valid is not None:
        content = haystack[len(open)+o:c]
        found = set(content)
        valid = set(valid)
        invalid = found - valid
        # assert not invalid, f'Invalid characters {invalid} found in: {content}'
        if invalid:
            return haystack
    return haystack[:o] + haystack[len(n)+c:]


def resolve_priority_order(user_input, master_list, cutoff=0.6):
    """
    Normalizes and validates a user's preferred order against a master set.
    """
    resolved = []
    # Index for case-insensitive and underscore/hyphen normalization
    norm_map = {m.lower().replace('_', '-'): m for m in master_list}

    for item in user_input:
        # 1. Exact match (fastest)
        if item in master_list:
            if item not in resolved:
                resolved.append(item)
            continue

        # 2. Normalized match (handles 'en_US' -> 'en-US' or 'EN-US' -> 'en-US')
        norm_item = item.lower().replace('_', '-')
        if norm_item in norm_map:
            match = norm_map[norm_item]
            if match not in resolved:
                resolved.append(match)
            continue

        # 3. Fuzzy match (handles 'English' -> 'en' or 'USA' -> 'en-US')
        matches = difflib.get_close_matches(item, master_list, n=1, cutoff=cutoff)
        if matches and matches[0] not in resolved:
            resolved.append(matches[0])

    return resolved


def django_queryset_generator(query_set, /, *,
    page_size=100,
    chunk_size=None,
    use_chunked_fetch=False,
):
    qs = query_set.values_list('pk', flat=True)
    # Avoid the `UnorderedObjectListWarning`
    if not query_set.ordered:
        qs = qs.order_by('pk')
    collecting = gc.isenabled()
    try:
        gc.disable()
        if use_chunked_fetch:
            for key in qs._iterator(use_chunked_fetch, chunk_size):
                try:
                    yield query_set.filter(pk=key)[0]
                except IndexError as exc:
                    msg = f'missing primary key: {key}'
                    raise QuerySetEmptyError(msg, key=key) from exc
                key = None
                gc.collect(generation=1)
            key = None
        else:
            for page in iter(Paginator(qs, page_size)):
                for key in page.object_list:
                    try:
                        yield query_set.filter(pk=key)[0]
                    except IndexError as exc:
                        msg = f'missing primary key: {key}'
                        raise QuerySetEmptyError(msg, key=key) from exc
                    key = None
                    gc.collect(generation=1)
                key = None
                page = None
                gc.collect()
            page = None
        qs = None
    finally:
        gc.collect()
        if collecting:
            gc.enable()
