import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


def iter_hueystore_flags(options):
    value_flags = (
        '-addr',
        '-dir',
        '-fsync',
        '-leasetimeout',
        '-compactmin',
    )

    for flag in value_flags:
        yield flag, options[flag.removeprefix('-')]

    if options['memory']:
        yield '-memory', None
    if options['debug']:
        yield '-debug', None
    if options['hueystore_version']:
        yield '-version', None


class Command(BaseCommand):
    help = 'Run the hueystore storage server'

    def add_arguments(self, parser):
        config_path = settings.CONFIG_BASE_DIR
        data_dir = str(config_path / 'tasks' / 'data')
        lease_timeout = f'{settings.MAX_RUN_TIME}s'
        parser.add_argument('--addr', default='127.0.0.1:6377')
        parser.add_argument('--dir', default=data_dir)
        parser.add_argument(
            '--fsync',
            choices=('always', 'everysec', 'never'),
            default='everysec',
        )
        parser.add_argument('--leasetimeout', default=lease_timeout)
        parser.add_argument('--compactmin', type=int, default=16)
        parser.add_argument('--memory', action='store_true')
        parser.add_argument('--debug', action='store_true')
        # Django reserves --version for its own version option.
        parser.add_argument('--hueystore-version', action='store_true')

    def handle(self, *args, **options):
        argv = ['hueystore']

        for flag, value in iter_hueystore_flags(options):
            if value is None:
                argv.append(flag)
            else:
                argv.extend((flag, str(value)))

        try:
            os.execvp(argv[0], argv)
        except OSError as exc:
            raise CommandError(f'Could not execute Hueystore: {exc}') from exc
