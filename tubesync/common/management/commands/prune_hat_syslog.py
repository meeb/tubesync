from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from common.hat_syslog import (
    get_archive_policy_file,
    get_hat_syslog_dir,
    prune_archive_files,
    read_archive_policy,
)


class Command(BaseCommand):
    help = (
        'Delete old hat-syslog archive files (syslog.db.<n>) according to '
        'the archive policy.'
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--hat-dir',
            type=Path,
            default=None,
            help='Directory containing syslog.db and syslog.db.<n> archives '
            '(default: HAT_SYSLOG_DIR).',
        )
        parser.add_argument(
            '--policy-file',
            type=Path,
            default=None,
            help='Archive policy JSON file '
            '(default: HAT_SYSLOG_DIR/archive-policy.json).',
        )
        parser.add_argument(
            '--keep',
            type=int,
            default=None,
            help='Keep only the newest N archives; overrides the policy file.',
        )

    def handle(self, *args, **options):
        hat_dir = options['hat_dir'] or get_hat_syslog_dir()
        keep_archives = options['keep']
        if keep_archives is None:
            policy_file = options['policy_file'] or get_archive_policy_file()
            try:
                policy = read_archive_policy(policy_file)
            except (OSError, ValueError, TypeError) as e:
                raise CommandError(
                    f'Invalid archive policy file {policy_file}: {e}'
                ) from e
            if policy is None:
                self.stdout.write(
                    'No hat-syslog archive policy file found; nothing to do.'
                )
                return
            keep_archives = policy.keep_archives
        if keep_archives is None:
            self.stdout.write(
                'The hat-syslog archive policy does not limit archives; nothing to do.'
            )
            return
        try:
            deleted = prune_archive_files(keep_archives, hat_dir)
        except (OSError, ValueError, TypeError) as e:
            raise CommandError(f'Failed to prune hat-syslog archives: {e}') from e
        for archive in deleted:
            self.stdout.write(f'Deleted {archive}')
        self.stdout.write(
            self.style.SUCCESS(
                f'Deleted {len(deleted)} hat-syslog archive(s); '
                f'kept newest {keep_archives}.'
            )
        )
