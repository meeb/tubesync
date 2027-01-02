from django_huey import db_periodic_task
from huey import crontab as huey_crontab

from common.hat_syslog import (
    get_archive_policy_file,
    prune_archive_files,
    read_archive_policy,
)
from common.logger import log
from sync.choices import TaskQueue, Val


@db_periodic_task(
    huey_crontab(minute=47, strict=True),
    priority=20,
    expires=10 * 60,
    queue=Val(TaskQueue.FS),
)
def prune_hat_syslog_archives():
    policy_file = get_archive_policy_file()
    if not policy_file.exists():
        return
    try:
        policy = read_archive_policy(policy_file)
    except (OSError, ValueError, TypeError) as e:
        log.warning(f'Unable to read hat-syslog archive policy file {policy_file}: {e}')
        return
    if policy is None or policy.keep_archives is None:
        return
    try:
        deleted = prune_archive_files(policy.keep_archives)
    except OSError as e:
        log.warning(f'Unable to prune hat-syslog archives: {e}')
        return
    if deleted:
        log.info(
            f'Pruned {len(deleted)} hat-syslog archive(s), '
            f'keeping newest {policy.keep_archives}.'
        )
