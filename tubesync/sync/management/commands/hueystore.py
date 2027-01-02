import argparse
import math
import os
import socket
import time

from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

try:
    import redis
except ImportError:
    redis = None


def iter_hueystore_flags(options):
    value_flags = (
        '-addr',
        '-dir',
        '-fsync',
        '-leasetimeout',
        '-compactmin',
        '-maxevents',
    )

    for flag in value_flags:
        yield flag, options[flag.removeprefix('-')]

    if options['memory']:
        yield '-memory', None
    if options['debug']:
        yield '-debug', None
    if options['hueystore_version']:
        yield '-version', None


def make_readiness_check(host, port):
    if redis is not None:
        client = redis.Redis(
            host=host,
            port=port,
            password=os.environ.get('HUEYSTORE_PASSWORD') or None,
            protocol=2,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
        return client.ping

    def check_tcp():
        with socket.create_connection((host, port), timeout=0.5):
            return True

    return check_tcp


def non_negative_float(value):
    parsed = float(value)
    if not math.isfinite(parsed) or 0 > parsed:
        raise argparse.ArgumentTypeError(f'must be >= 0: {value}')
    return parsed


def notify_s6_when_ready(addr, timeout=30.0, notify_on_timeout=False, poll_interval=1.0):
    notify_fd = read_notification_fd()
    if notify_fd is None:
        return

    host, port = parse_addr(addr)

    pid = os.fork()
    if 0 < pid:
        os.close(notify_fd)
        os.waitpid(pid, 0)
        return

    # Double-fork so s6-svscan (PID 1) reaps the polling child instead of hueystore.
    if 0 < os.fork():
        os._exit(0)

    check_ready = make_readiness_check(host, port)
    deadline = timeout + time.monotonic()
    ready = False

    while deadline > time.monotonic():
        with suppress(Exception):
            if check_ready():
                ready = True
                break
        remaining = deadline - time.monotonic()
        if 0 >= remaining:
            continue
        time.sleep(min(poll_interval, remaining))

    if ready or notify_on_timeout:
        with suppress(OSError):
            os.write(notify_fd, b'\n')

    with suppress(OSError):
        os.close(notify_fd)

    os._exit(0)


def parse_addr(addr, default_host='127.0.0.1', default_port=6377):
    if addr.isdigit():
        parsed = urlsplit(f'//{default_host}:{addr}')
    else:
        parsed = urlsplit(f'//{addr}')

    host = parsed.hostname
    if host is None or host in ('0.0.0.0', '::', ''):
        host = default_host

    port = parsed.port
    if port is None:
        port = default_port

    return host, port


def positive_float(value):
    parsed = float(value)
    if not math.isfinite(parsed) or 0 >= parsed:
        raise argparse.ArgumentTypeError(f'must be > 0: {value}')
    return parsed


def read_notification_fd(path=None):
    path = Path('notification-fd') if path is None else Path(path)

    with suppress(OSError, ValueError):
        fd = int(path.read_text(encoding='utf-8').strip())
        if 2 < fd:
            os.fstat(fd)
            return fd

    return None


def valid_addr(value):
    try:
        parse_addr(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f'invalid address {value!r}: {exc}') from exc
    return value


class Command(BaseCommand):
    help = 'Run the hueystore storage server'

    def add_arguments(self, parser):
        config_path = settings.CONFIG_BASE_DIR
        data_dir = str(config_path / 'tasks' / 'data')
        lease_timeout = f'{settings.MAX_RUN_TIME}s'
        parser.add_argument('--addr', type=valid_addr, default='127.0.0.1:6377')
        parser.add_argument('--dir', default=data_dir)
        parser.add_argument(
            '--fsync',
            choices=('always', 'everysec', 'never'),
            default='everysec',
        )
        parser.add_argument('--leasetimeout', default=lease_timeout)
        parser.add_argument('--compactmin', type=int, default=16)
        parser.add_argument('--maxevents', type=int, default=100_000)
        parser.add_argument('--memory', action='store_true')
        parser.add_argument('--debug', action='store_true')
        parser.add_argument('--notify-on-timeout', action='store_true')
        parser.add_argument('--notify-timeout', type=non_negative_float, default=30.0)
        parser.add_argument('--notify-poll-interval', type=positive_float, default=1.0)
        # Django reserves --version for its own version option.
        parser.add_argument('--hueystore-version', action='store_true')

    def handle(self, *args, **options):
        argv = ['hueystore']

        for flag, value in iter_hueystore_flags(options):
            if value is None:
                argv.append(flag)
            else:
                argv.extend((flag, str(value)))

        if not options['hueystore_version']:
            notify_s6_when_ready(
                addr=options['addr'],
                timeout=options['notify_timeout'],
                notify_on_timeout=options['notify_on_timeout'],
                poll_interval=options['notify_poll_interval'],
            )

        try:
            os.execvp(argv[0], argv)
        except OSError as exc:
            raise CommandError(f'Could not execute Hueystore: {exc}') from exc
