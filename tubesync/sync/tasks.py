'''
    Start, stop and manage scheduled tasks. These are generally triggered by Django
    signals (see signals.py).
'''


import contextlib
import functools
import os
import random
import requests
import signal
import time
import uuid

from collections import deque as queue
from io import BytesIO
from pathlib import Path
from datetime import datetime, timedelta
from shutil import rmtree

from django import db
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.tasks import TaskResultStatus, task as django_task
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_huey import lock_task as huey_lock_task, task as huey_task
from django_huey import db_periodic_task, db_task, signal as huey_signal
from huey import crontab as huey_crontab, signals as huey_signals
from huey.contrib.djhuey import HUEY
from huey.exceptions import (
    CancelExecution, RateLimitExceeded, RetryTask, TaskLockedException
)

from common.batched import batched
from common.huey import (
    AttemptsTask, BackoffAlgorithm, DjangoBackgroundTasksBackoff,
    register_huey_signals,
)
from common.logger import log
from common.models import TaskHistory
from common.errors import (
    HueyConsumerError,
    DownloadFailedException, FormatUnavailableError,
    NoFormatException, NoMediaException, NoThumbnailException,
    QuerySetEmptyError,
)
from common.utils import (  django_queryset_generator as qs_gen,
                            remove_enclosed, seconds_to_timestr, )
from common.yt_dlp import retry_django_db
from .choices import Val, IndexSchedule, TaskQueue
from .models import Source, Media, MediaServer, Metadata
from .utils import get_remote_image, resize_image_to_height, filter_response
from .youtube import YouTubeError


class TaskExpiredError(Exception):
    pass


class HueyBackoff(BackoffAlgorithm):
    key = 'Django-Tasks-Backend:huey'
    retry_delay: int | float = 60
    retry_backoff: float = 1.15

    @classmethod
    def calculate(cls, attempt: int) -> float:
        return cls.retry_delay * (cls.retry_backoff ** max(0, attempt - 1))


atomic = db.transaction.atomic
cleanup_threads = register_huey_signals()


def get_task_map():
    TASK_MAP = {
        'index_source': Source,
        'download_media_image': Media,
        'download_media_file': Media,
        'download_media_metadata': Media,
        'save_all_media_for_source': Source,
        'rename_all_media_for_source': Source,
        'refresh_formats': Media,
    }
    return { f"sync.tasks.{k}": v for k,v in TASK_MAP.items() }

def map_task_to_instance(task):
    '''
        Reverse-maps a scheduled backgrond task to an instance. Requires the task name
        to be a known task function and the first argument to be a UUID. This is used
        because UUID's are incompatible with background_task's "creator" feature.
    '''
    TASK_MAP = get_task_map()
    MODEL_URL_MAP = {
        Source: 'sync:source',
        Media: 'sync:media-item',
    }
    # Unpack
    task_func = task.name
    model = TASK_MAP.get(task_func, None)
    if not model:
        return None, None
    url = MODEL_URL_MAP.get(model, None)
    if not url:
        return None, None
    task_args = task.task_params
    if len(task_args) != 2:
        return None, None
    # kwargs never used
    # ruff: ignore[RUF059]
    args, kwargs = task_args
    if len(args) == 0:
        return None, None
    instance_uuid_str = args[0]
    try:
        instance_uuid = uuid.UUID(instance_uuid_str)
    except (TypeError, ValueError, AttributeError):
        return None, None
    try:
        instance = model.objects.get(pk=instance_uuid)
        return instance, url
    except model.DoesNotExist:
        return None, None


def get_error_message(task):
    '''
        Extract an error message from a failed task. This is the last line of the
        last_error field with the method name removed.
    '''
    if not task.has_error():
        return ''
    stacktrace_lines = task.last_error.strip().split('\n')
    if len(stacktrace_lines) == 0:
        return ''
    error_message = stacktrace_lines[-1].strip()
    if ':' not in error_message:
        return ''
    return error_message.split(':', 1)[1].strip()


def update_task_status(task, status):
    if not task:
        return False
    if not hasattr(task, '_verbose_name'):
        task._verbose_name = remove_enclosed(
            task.verbose_name, '[', ']', ' ',
        )
    if status is None:
        task.verbose_name = task._verbose_name
    else:
        task.verbose_name = f'[{status}] {task._verbose_name}'
    try:
        retry_django_db(3)(task.save)(update_fields={'verbose_name'})
    except db.DatabaseError as e:
        if 'Save with update_fields did not affect any rows.' != str(e):
            raise
    return True


def get_source_completed_tasks(source_id, only_errors=False):
    '''
        Returns a queryset of TaskHistory objects for a source by source ID.
    '''
    qs = get_model_tasks(source_id)
    if only_errors:
        qs = qs.filter(failed_at__isnull=False)
    return qs.order_by('-failed_at')


def get_model_tasks(model_pk, /, name=None, qs=None):
    if qs is None:
        qs = TaskHistory.objects.all()
    if name is not None:
        qs = qs.filter(name__endswith=name)
    #return qs.filter(task_params__0__0=model_pk)
    return qs.filter(task_params__istartswith=f'[["{model_pk}"')


def get_running_tasks(arg_dt=None, /):
    max_run_time = getattr(settings, 'MAX_RUN_TIME', 3600)
    return TaskHistory.objects.running(
        now=arg_dt,
        within=timedelta(seconds=max_run_time),
    )


def get_running_tasks_by_name(arg_str, instance_id, /):
    name = arg_str
    if '.' not in name:
        name = f'sync.tasks.{name}'
    tqs = get_model_tasks(instance_id, qs=get_running_tasks())
    return tqs.filter(name=name)


def get_media_download_task(media_id):
    tqs = get_running_tasks_by_name('download_media_file', media_id)
    return tqs.first() or False


def get_media_thumbnail_task(media_id):
    tqs = get_running_tasks_by_name('download_media_image', media_id)
    return tqs.first() or False


def get_source_index_task(source_id):
    tqs = get_running_tasks_by_name('index_source', source_id)
    return tqs.first() or False


def get_tasks(task_name, id=None, /, instance=None):
    assert not (id is None and instance is None)
    arg = str(id or instance.pk)
    return get_running_tasks_by_name(str(task_name), arg)


def get_first_task(task_name, id=None, /, *, instance=None):
    tqs = get_tasks(task_name, id, instance).order_by('scheduled_at')
    return tqs.first() or False


def get_media_metadata_task(media_id):
    return get_first_task('sync.tasks.download_media_metadata', media_id)


class DelayedDjangoTask:
    def __init__(self, wrapped_task, delay: timedelta | datetime):
        self._wrapped_task = wrapped_task
        self._delay = delay
        functools.update_wrapper(self, wrapped_task)

    def _apply_delay(self):
        if isinstance(self._delay, timedelta):
            run_after = timezone.now() + self._delay
        else:
            run_after = self._delay
        return self._wrapped_task.using(run_after=run_after)

    def enqueue(self, *args, **kwargs):
        return self._apply_delay().enqueue(*args, **kwargs)

    async def aenqueue(self, *args, **kwargs):
        return await self._apply_delay().aenqueue(*args, **kwargs)

    def using(self, **kwargs):
        if 'run_after' not in kwargs:
            return self.__class__(self._wrapped_task.using(**kwargs), self._delay)

        run_after = kwargs.pop('run_after', None)

        if run_after is None:
            return self._wrapped_task.using(**kwargs)

        if isinstance(run_after, (timedelta, datetime)):
            return DelayedDjangoTask(self._wrapped_task.using(**kwargs), run_after)

        raise TypeError('run_after must be a timedelta, datetime, or None.')


    def __getattr__(self, name):
        return getattr(self._wrapped_task, name)


def delayed_django_task(*, run_after: timedelta, **task_kwargs):
    if not isinstance(run_after, timedelta):
        raise TypeError('run_after must be a datetime.timedelta instance.')

    def decorator(func):
        wrapped = django_task(**task_kwargs)(func)
        return DelayedDjangoTask(wrapped, run_after)

    return decorator


@retry_django_db(3)
def save_model(instance):
    with atomic(durable=False):
        instance.save()
    if 'sqlite' != db.connection.vendor:
        return

    # work around for SQLite and its many
    # "database is locked" errors
    arg = getattr(settings, 'SQLITE_DELAY_FLOAT', 1.5)
    time.sleep(random.expovariate(arg))


@retry_django_db(3)
def update_model(instance, **kwargs):
    qs = instance.__class__.objects.all()
    return qs.filter(
        pk=instance.pk,
    ).update(**kwargs)


@db_periodic_task(
    huey_crontab(minute=11, strict=True,),
    priority=0,
    expires=5*60,
    queue=Val(TaskQueue.NET),
)
def retry_long_running_tasks():
    max_run_time = getattr(settings, 'MAX_RUN_TIME', 3600)
    snapshot_running_task_ids.enqueue(
        timedelta(seconds=600 + max_run_time).total_seconds(),
        TaskResultStatus.READY,
    )


@db_periodic_task(
    huey_crontab(minute=29, strict=True,),
    priority=10,
    expires=10*60,
    queue=Val(TaskQueue.DB),
)
def delete_deleted_sources():
    result = cleanup_huey_storage.enqueue()
    log.info('Cleanup of Huey storage scheduled: %s', result.id)
    now = timezone.now()
    end_time = now + timedelta(minutes=5)
    qs = Source.objects.filter(
        key__endswith='/deleted',
    )
    for source in qs_gen(qs):
        if timezone.now() > end_time:
            log.info('delete_deleted_sources: beyond end_time')
            return
        log.info(f'Deleting: {source.pk}')
        result = source.delete()
        log.debug(f'Result: {result!r}')


@db_periodic_task(
    huey_crontab(minute=40, strict=True,),
    priority=100,
    expires=15*60,
    queue=Val(TaskQueue.DB),
)
def upcoming_media():
    qs = Media.objects.filter(
        manual_skip=True,
        published__isnull=False,
        published__gte=(
            # previous hour
            timezone.now() - timedelta(hours=1, minutes=1)
        ),
    )
    for media in qs_gen(qs):
        valid, hours = media.wait_for_premiere()
        if valid:
            save_model(media)
        log.debug(f'upcoming_media: wait_for_premiere: {media.key}: {valid=} {hours=}')


@db_periodic_task(
    huey_crontab(minute=59, strict=True,),
    priority=100,
    expires=30*60,
    queue=Val(TaskQueue.DB),
)
def schedule_indexing():
    now = timezone.now()
    next_hour = now + timedelta(hours=1, minutes=1)
    qs = Source.objects.filter(
        index_schedule__gt=Val(IndexSchedule.NEVER),
    )
    for source in qs_gen(qs):
        scan_feed.using(
            run_after=now + timedelta(seconds=random.randint(30, 60*30)),
        ).enqueue(
            str(source.pk),
            deadline=next_hour.isoformat(),
        )
        previous_run = next_hour - timedelta(
            seconds=source.index_schedule
        )
        skip_source = (
            not source.is_active or
            source.target_schedule >= next_hour or
            (source.last_crawl and source.last_crawl >= previous_run)
        )
        if skip_source:
            continue
        try:
            # clear all existing media locks
            media_qs = Media.objects.filter(source=source).only('uuid')
            for media in qs_gen(media_qs):
                huey_lock_task(
                    f'media:{media.uuid}',
                    queue=Val(TaskQueue.DB),
                ).clear()
        except QuerySetEmptyError as e:
            msg = f'missing media from "{source.name}": {source.pk}: {e.key}'
            log.exception(msg, exc_info=e)
        # schedule a new indexing task
        log.info(f'Scheduling an indexing task for source "{source.name}": {source.pk}')
        TaskHistory.schedule(
            index_source,
            str(source.pk),
            delay=300,
            expires=40*60,
            remove_duplicates=True,
            vn_fmt=_('Index media from source "{}"'),
            vn_args=(source.name,),
        )


@db_periodic_task(
    huey_crontab(minute='*/12', strict=True,),
    priority=0,
    expires=5*60,
    queue=Val(TaskQueue.NET),
)
def requeue_db_locked_tasks():
    from sqlite3 import OperationalError

    from django.tasks import task_backends
    from django.tasks.exceptions import TaskResultDoesNotExist
    from django_tasks_db.models import DBTaskResult
    from huey.contrib.djhuey import tasks_backend

    needle = 'database is locked'
    DBTaskResult.objects.failed().filter(
        exception_class_path='django.db.utils.OperationalError',
        traceback__contains=needle,
    ).update(status=TaskResultStatus.READY)

    HUEY = tasks_backend.HUEY
    with HUEY.lock_task('sync.tasks.requeue_db_locked_tasks'):
        instances = tuple(b for k in task_backends if isinstance((b := task_backends[k]), tasks_backend.HueyBackend) and b.supports_get_result)
        instance = next(iter(instances)) if instances else None
        requeued: set[str] = set()
        shim = tasks_backend._shim

        stats = getattr(HUEY, '_stats', None)
        if not (instance and stats):
            return

        name = f'{OperationalError.__name__}('
        _total, errors = stats.search_events(limit=10_000, q=name, signal=huey_signals.SIGNAL_ERROR)
        for event in errors:
            task_id = event.get('task_id')
            if not task_id or task_id in requeued:
                continue

            try:
                result = instance.get_result(task_id)
            except TaskResultDoesNotExist:
                continue

            if TaskResultStatus.FAILED != result.status:
                continue

            has_locked_error = any(
                err.exception_class is OperationalError
                and needle.casefold() in err.traceback.casefold()
                for err in result.errors
            )
            if not has_locked_error:
                continue

            kwargs = dict(
                id=result.id,
                eta=result.task.run_after,
                expires=None,
                priority=result.task.priority,
                retries=None,
                retry_backoff=None,
                retry_delay=None,
                timeout=None,
            )
            kwargs['delay'] = 1 if kwargs['eta'] is None else None

            msg = shim.s(
                result.task.module_path,
                tuple(result.args),
                result.kwargs,
                **kwargs,
            )

            HUEY.add_schedule(msg)
            requeued.add(task_id)


def schedule_media_servers_update():
    # Schedule a task to update media servers
    log.info('Scheduling media server updates')
    for mediaserver in MediaServer.objects.all():
        rescan_media_server(
            str(mediaserver.pk),
            delay=rescan_media_server.settings.get('delay'),
        )


def contains_http429(q, task_id, /):
    from huey.exceptions import TaskException

    try:
        q.result(preserve=True, id=task_id)
    except TaskException as e:
        return 'HTTPError 429: Too Many Requests' in str(e)
    return False


def wait_for_errors(model, /, *, queue_name=None, task_name=None):
    if task_name is None:
        task_name=tuple((
            'sync.tasks.download_media_file',
            'sync.tasks.download_media_metadata',
        ))
    elif isinstance(task_name, str):
        task_name = tuple((task_name,))
    tasks = list()
    for tn in task_name:
        ft = get_first_task(tn, instance=model)
        if ft:
            tasks.append(ft)
    for task in tasks:
        update_task_status(task, 'paused (429)')

    total_count = int()
    if queue_name:
        from django_huey import get_queue

        q = get_queue(queue_name)
        total_count += sum([ 1 if contains_http429(q, k) else 0 for k in q.all_results() ])
    delay = 10 * total_count
    time_str = seconds_to_timestr(delay)
    db_down_path = Path('/run/service/huey-database/down')
    fs_down_path = Path('/run/service/huey-filesystem/down')
    log.info(f'waiting for errors: 429 ({time_str}): {model}')
    while delay > 0:
        # this happenes when the container is shutting down
        # do not prevent that while we are delaying a task
        if db_down_path.exists() and fs_down_path.exists():
            break
        time.sleep(5)
        delay -= 5
    for task in tasks:
        update_task_status(task, None)
    if delay > 0:
        raise HueyConsumerError(_('queue consumer stopped'))


@django_task(takes_context=True, queue_name=Val(TaskQueue.LIMIT))
def cleanup_huey_storage(context):
    days_to_keep = getattr(settings, 'COMPLETED_TASKS_DAYS_TO_KEEP', 14)
    now = timezone.now()
    delta = now - timedelta(days=days_to_keep)
    workers = cleanup_threads
    if not all(
        (callable(getattr(workers, 'pop', None)),) +
        tuple(callable(getattr(w, 'join', None)) for w in workers) +
        tuple(callable(getattr(w, 'start', None)) for w in workers),
    ):
        return
    for worker in workers:
        with contextlib.suppress(RuntimeError):
            worker.start()

    log.info(f'Deleting completed tasks older than {days_to_keep} days '
             f'(end_at before {delta})')
    TaskHistory.objects.filter(end_at__lt=delta).delete()

    from huey.contrib.djhuey import HUEY
    results = (
        dict(key=k) | HUEY.get(peek=True, key=k)
        for k in HUEY.all_results()
        if k.startswith('djt.')
    )
    for d in results:
        if not (when := d.get('finished_at')):
            continue
        key = d.get('key')
        when = datetime.fromisoformat(when)
        if key and when and when < delta:
            HUEY.delete(key=key)
            HUEY.restore_by_id(id=key)

    while workers:
        worker = workers.pop()
        worker.join()


@django_task()
def transition_still_running_tasks(
    task_ids: list[str],
    snapshot_at_iso: str,
    policy_seconds: float,
    destination_status: str,
) -> int:
    from django_tasks_db.models import DBTaskResult

    snapshot_at = datetime.fromisoformat(snapshot_at_iso)

    if timezone.is_naive(snapshot_at):
        raise ValueError('snapshot_at_iso must include a timezone')
    if policy_seconds <= 0:
        raise ValueError('policy_seconds must be positive')
    if timezone.now() < snapshot_at + timedelta(seconds=policy_seconds):
        raise ValueError('Policy interval has not elapsed')

    status_field = DBTaskResult._meta.get_field('status')
    valid_statuses = {str(value) for value, _label in status_field.flatchoices}
    if destination_status not in valid_statuses:
        raise ValueError(f'Invalid task status: {destination_status!r}')

    return DBTaskResult.objects.running().filter(
        pk__in=task_ids
    ).update(status=destination_status)


@django_task(queue_name=Val(TaskQueue.LIMIT))
def snapshot_running_task_ids(
    policy_seconds: float,
    destination_status: TaskResultStatus,
) -> str | None:
    from django_tasks_db.models import DBTaskResult

    if policy_seconds <= 0:
        raise ValueError('policy_seconds must be positive')

    policy_delta = timedelta(seconds=policy_seconds)
    snapshot_at = timezone.now()
    task_ids = DBTaskResult.objects.running().values_list('pk', flat=True)

    if task_ids:
        return transition_still_running_tasks.using(
            run_after=snapshot_at + policy_delta
        ).enqueue(
            [str(id) for id in task_ids],
            snapshot_at.isoformat(),
            policy_delta.total_seconds(),
            str(Val(destination_status)),
        ).id


@db_task(priority=90, retries=2, retry_delay=150, queue=Val(TaskQueue.FS))
@huey_lock_task('sync.tasks.cleanup_old_media', queue=Val(TaskQueue.FS))
def cleanup_old_media(durable=True):
    found_locked_media = False
    with atomic(durable=durable):
        for source in qs_gen(Source.objects.filter(delete_old_media=True, days_to_keep__gt=0)):
            delta = timezone.now() - timedelta(days=source.days_to_keep)
            mqs = source.media_source.defer(
                'metadata',
            ).filter(
                downloaded=True,
                download_date__lt=delta,
            )
            for media in qs_gen(mqs):
                try:
                    with (
                        huey_lock_task(
                            f'index_media:{media.uuid}',
                            queue=Val(TaskQueue.FS),
                        ),
                        huey_lock_task(
                            f'media:{media.uuid}',
                            queue=Val(TaskQueue.DB),
                        ),
                        atomic(durable=False),
                    ):
                        log.info(f'Deleting expired media: {source} / {media} '
                                 f'(now older than {source.days_to_keep} days / '
                                 f'download_date before {delta})')
                        # .delete() also triggers a pre_delete/post_delete signals that remove files
                        media.delete()
                except TaskLockedException:
                    found_locked_media = True
                    continue
    schedule_media_servers_update()
    if found_locked_media:
        raise CancelExecution(_('some media was locked'), retry=True)


@db_task(priority=90, queue=Val(TaskQueue.FS))
def cleanup_removed_media(source_id, video_keys):
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the Source has been deleted, delete the task
        raise CancelExecution(_('no such source'), retry=False) from e
    if not source.delete_removed_media:
        return
    log.info(f'Cleaning up media no longer in source: {source}')
    mqs = Media.objects.defer(
        'metadata',
    ).filter(
        source=source,
    )
    with atomic(durable=True):
        for media in qs_gen(mqs):
            if media.key not in video_keys:
                log.info(f'{media.name} is no longer in source, removing')
                try:
                    with (
                        huey_lock_task(
                            f'index_media:{media.uuid}',
                            queue=Val(TaskQueue.FS),
                        ),
                        huey_lock_task(
                            f'media:{media.uuid}',
                            queue=Val(TaskQueue.DB),
                        ),
                        atomic(durable=False),
                    ):
                        media.delete()
                except TaskLockedException:
                    delete_media(
                        str(media.pk),
                        delay=delete_media.settings.get('delay'),
                    )
                    continue
    schedule_media_servers_update()


def save_db_batch(qs, objs, fields, /):
    assert callable(getattr(qs, 'bulk_update', False))
    assert callable(getattr(objs, '__len__', False))
    assert isinstance(fields, (tuple, list, set, frozenset))

    num_updated = 0
    num_objs = len(objs)
    with contextlib.suppress(db.DatabaseError), atomic(durable=False):
        num_updated = qs.bulk_update(objs=objs, fields=fields)
    if (num_updated == num_objs) and callable(func := getattr(objs, 'clear', False)):
        # this covers at least: list, set, deque
        func()
    elif (num_updated < num_objs) and callable(func := getattr(objs, 'pop', False)):
        # Fallback to saving each object one at a time.
        failure_budget = initial_budget = max(2, (num_objs * 8) // 100)
        num_saved = 0
        while objs:
            obj = func()
            try:
                with atomic(durable=False):
                    obj.save(update_fields=fields)
            except getattr(obj, 'NotUpdated', tuple()):
                continue
            except db.DatabaseError as e:
                if 0 >= failure_budget:
                    log.exception(
                        'Batch failure budget exceeded; initial_budget: %d',
                        initial_budget,
                    )
                    raise db.Error('failure budget exhausted') from e

                failure_budget -= 1
                log.exception(
                    'Save failed; remaining failure budget=%d: %r',
                    failure_budget,
                    getattr(obj, 'pk', None),
                )
            else:
                num_saved += 1
        return num_saved
    return num_updated


@db_task(delay=60, priority=80, retries=10, retry_delay=60, queue=Val(TaskQueue.DB))
def migrate_to_metadata(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        log.error(f'Task migrate_to_metadata(pk={media_id}) called but no '
                  f'media exists with ID: {media_id}')
        raise CancelExecution(_('no such media'), retry=False) from e

    migrating_lock = huey_lock_task(
        f'index_media:{media.uuid}',
        queue=Val(TaskQueue.FS),
    )
    try:
        data = Metadata.objects.get(
            media__isnull=True,
            source=media.source,
            key=media.key,
        )
    except Metadata.DoesNotExist as e:
        migrating_lock.acquired = False
        raise CancelExecution(_('no indexed data to migrate to metadata'), retry=False) from e

    with huey_lock_task(
        f'media:{media.uuid}',
        queue=Val(TaskQueue.DB),
    ):
        video = data.value
        fields = lambda f, m: m.get_metadata_field(f)
        timestamp = video.get(fields('timestamp', media), None)
        for key in ('epoch', 'availability', 'extractor_key',):
            field = fields(key, media)
            value = video.get(field)
            existing_value = media.get_metadata_first_value(key)
            if value is None:
                if 'epoch' == key:
                    value = timestamp
                elif 'extractor_key' == key:
                    value = data.site
            if value is not None:
                if existing_value and ('epoch' == key or value == existing_value):
                    continue
                media.save_to_metadata(field, value)
        # clean up the record created during indexing
        data.delete()
    migrating_lock.acquired = False


@django_task(backend='huey', takes_context=True)
@HUEY.rate_limit('sync.tasks.scan_feed', limit=5, per=60)
def scan_feed(context, source_id: str, /, deadline: str | None = None, max_attempts: int = 55):
    now = timezone.now()
    if deadline is not None:
        expired_dt = datetime.fromisoformat(deadline)
        if expired_dt <= now:
            raise TaskExpiredError(f'Task exceeded deadline: {expired_dt}')

    source = Source.objects.get(pk=source_id)
    if not source.is_active:
        return
    r = source.get_feed()
    if not r:
        if max_attempts <= context.attempt:
            raise TaskExpiredError('Task exceeded maximum attempts')

        raise RetryTask(delay=HueyBackoff.calculate(context.attempt))
    sr, videos = r[1], r[2]
    key_map = {d['videoId']: d for d in videos}
    feed_keys = set(key_map)
    qs = source.media_source.filter(key__in=feed_keys)
    new_keys = feed_keys.difference(qs.values_list('key', flat=True))
    for key in new_keys:
        md = dict(
            channel=sr.get('author', {}).get('name'),
            channel_url=sr.get('author', {}).get('uri'),
            description=key_map[key].get('description'),
            epoch=round((now - Media.posix_epoch).total_seconds()),
            formats_epoch=0,
            published=key_map[key].get('published'),
            title=key_map[key].get('title'),
            updated=key_map[key].get('updated'),
        )
        create_defaults = dict(manual_skip=True)
        media_defaults = dict()
        if md.get('published'):
            media_defaults['published'] = datetime.fromisoformat(md['published'])
        else:
            create_defaults['published'] = timezone.now()
        if md.get('title'):
            media_defaults['title'] = md['title'][:200]
        media, created = source.media_source.update_or_create(create_defaults=create_defaults, defaults=media_defaults, key=key)
        if created:
            media.ingest_metadata(md)
            download_media_thumbnails.call_local(str(media.pk))
            media.manual_skip = False
        save_model(media)


@db_task(delay=30, priority=80, queue=Val(TaskQueue.LIMIT))
def index_source(source_id):
    '''
        Indexes media available from a Source object.
    '''
    db.reset_queries()
    # deleting expired media should happen any time an index task is requested
    cleanup_old_media()
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the Source has been deleted, delete the task
        raise CancelExecution(_('no such source'), retry=False) from e
    # An inactive Source would return an empty list for videos anyway
    if not source.is_active:
        return False
    indexing_lock = huey_lock_task(
        f'source:{source.uuid}',
        queue=Val(TaskQueue.FS),
    )
    # be sure that this is locked
    if not indexing_lock.acquired:
        indexing_lock.acquired = True
    # update the target schedule column
    # ruff: ignore[B018]
    source.task_run_at_dt
    update_model(source, target_schedule=source.target_schedule)
    # Reset any errors
    source.has_failed = False
    # Index the source
    videos, published_keys = source.index_media()
    if not videos:
        source.has_failed = True
        update_model(source, has_failed=source.has_failed)
        indexing_lock.acquired = False
        raise NoMediaException(f'Source "{source}" (ID: {source_id}) returned no '
                               f'media to index, is the source key valid? Check the '
                               f'source configuration is correct and that the source '
                               f'is reachable')
    # Got some media, update the last crawl timestamp
    source.last_crawl = timezone.now()
    update_model(
        source,
        has_failed=source.has_failed,
        last_crawl=source.last_crawl,
    )
    num_videos = len(videos)
    log.info(f'Found {num_videos} media items for source: {source}')
    tvn_format = '{:,}' + f'/{num_videos:,}'
    db_batch_data = queue(list(), maxlen=150)
    db_fields_data = frozenset((
        'retrieved',
        'site',
        'value',
    ))
    db_batch_media = queue(list(), maxlen=30)
    db_fields_media = frozenset((
        'duration',
        'published',
        'title',
    ))
    fields = lambda f, m: m.get_metadata_field(f)
    task = get_source_index_task(source_id)
    if task:
        task._verbose_name = remove_enclosed(
            task.verbose_name, '[', ']', ' ',
            valid='0123456789/,',
            end=task.verbose_name.find('Index'),
        )
    vn = 0
    processed_keys = set()
    while len(videos) > 0:
        while len(db_batch_data) == db_batch_data.maxlen:
            for obj in db_batch_data:
                media_uuid = obj.value.pop('_media_uuid', None) if isinstance(obj.value, dict) else None
                if not media_uuid:
                    continue
                migrate_to_metadata(
                    media_uuid,
                    delay=obj.value.pop('_delay', None) if isinstance(obj.value, dict) else None,
                )
            save_db_batch(Metadata.objects, db_batch_data, db_fields_data)
        while len(db_batch_media) == db_batch_media.maxlen:
            save_db_batch(Media.objects, db_batch_media, db_fields_media)
        vn += 1
        video = videos.popleft()
        # Create or update each video as a Media object
        key = video.get(source.key_field, None)
        if not key or key in processed_keys:
            # Video has no unique key (ID), it can't be indexed.
            # Or the same key has already been processed.
            continue
        processed_keys.add(key)
        if 0 == (vn % 10):
            update_task_status(task, tvn_format.format(vn))
        media_defaults = dict()
        # create a dummy instance to use its functions
        media = Media(source=source, key=key)
        media_defaults['duration'] = float(video.get(fields('duration', media), None) or 0) or None
        media_defaults['title'] = str(video.get(fields('title', media), ''))[:200]
        site = video.get(fields('ie_key', media), None)
        timestamp = video.get(fields('timestamp', media), None)
        try:
            published_dt = media.ts_to_dt(timestamp)
        except AssertionError:
            pass
        else:
            if published_dt:
                media_defaults['published'] = published_dt
        # Retrieve or create the actual media instance
        media, new_media = source.media_source.only(
            'uuid',
            'source',
            'key',
            *db_fields_media,
        ).get_or_create(defaults=media_defaults, source=source, key=key)
        db_batch_media.append(media)
        # new_data returned from get_or_create never used
        # ruff: ignore[RUF059]
        data, new_data = source.videos.defer('value').filter(
            media__isnull=True,
        ).get_or_create(source=source, key=key)
        if site:
            data.site = site
        data.retrieved = source.last_crawl
        data.value = { k: v for k,v in video.items() if v is not None }
        data.value['_media_uuid'] = str(media.uuid)
        data.value['_delay'] = migrate_to_metadata.settings.get('delay')
        db_batch_data.append(data)
        migrating_lock = huey_lock_task(
            f'index_media:{media.uuid}',
            queue=Val(TaskQueue.FS),
        )
        if not migrating_lock.acquired:
            migrating_lock.acquired = True
        if not new_media:
            # update the existing media
            for key, value in media_defaults.items():
                setattr(media, key, value)
            log.debug(f'Indexed media: {vn}: {source} / {media}')
        else:
            # log the new media instances
            log.info(f'Indexed new media: {source} / {media}')
            priority = download_media_metadata.settings.get('default_priority', 50)
            if source.download_media:
                priority += 5
            else:
                priority -= 5
            log.info(f'Scheduling task to download metadata for: {media.url}')
            TaskHistory.schedule(
                download_media_metadata,
                str(media.pk),
                priority=priority,
                remove_duplicates=True,
                vn_fmt=_('Downloading metadata for: "{}": {}'),
                vn_args=(media.key, media.name,),
            )
            TaskHistory.schedule(
                download_media_thumbnails,
                str(media.pk),
                remove_duplicates=True,
                vn_fmt=_('Downloading thumbnails for: "{}": {}'),
                vn_args=(media.key, media.name,),
            )
    # Reset task.verbose_name to the saved value
    update_task_status(task, None)
    # Update any remaining items in the batches
    while 0 < len(db_batch_data):
        for obj in db_batch_data:
            media_uuid = obj.value.pop('_media_uuid', None) if isinstance(obj.value, dict) else None
            if not media_uuid:
                continue
            migrate_to_metadata(
                media_uuid,
                delay=obj.value.pop('_delay', None) if isinstance(obj.value, dict) else None,
            )
        save_db_batch(Metadata.objects, db_batch_data, db_fields_data)
    while 0 < len(db_batch_media):
        save_db_batch(Media.objects, db_batch_media, db_fields_media)
    # Cleanup of media no longer available from the source
    use_published = 'published' == str(
        getattr(settings, 'INDEXING_CLEANUP_UNAVAILABLE_POLICY', 'processed')
    ).strip().lower()
    cleanup_removed_media(str(source.pk), published_keys if use_published else processed_keys)
    # Clear references to indexed data
    videos = video = None
    db_batch_data.clear()
    db_batch_media.clear()
    # Let the checking task run
    indexing_lock.acquired = False
    # Create the checking task
    TaskHistory.schedule(
        save_all_media_for_source,
        str(source.pk),
        remove_duplicates=True,
        vn_fmt = _('Checking all media for "{}"'),
        vn_args=(
            source.name,
        ),
    )
    return True


@django_task(priority=100, queue_name=Val(TaskQueue.FS))
def make_source_directory(source_id):
    with contextlib.suppress(Source.DoesNotExist):
        source = Source.objects.get(pk=source_id)
        if not source.directory_exists():
            log.info(f'Creating directory: {source.directory_path}')
            source.make_directory()


@db_task(priority=100, retries=15, backoff_class=DjangoBackgroundTasksBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.FS))
def check_source_directory_exists(source_id):
    '''
        Checks the output directory for a source exists and is writable, if it does
        not attempt to create it. This is a task so if there are permission errors
        they are logged as failed tasks.
    '''
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the Source has been deleted, delete the task
        raise CancelExecution(_('no such source'), retry=False) from e
    # Check the source output directory exists
    if not source.directory_exists():
        # Try to create it
        source.make_directory()
        log.info(f'Created directory: {source.directory_path}')


@db_task(delay=10, priority=90, retries=15, backoff_class=DjangoBackgroundTasksBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.LIMIT))
def download_source_images(source_id):
    '''
        Downloads an image and save it as a local thumbnail attached to a
        Source instance.
    '''
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the source no longer exists, do nothing
        log.error(f'Task download_source_images(pk={source_id}) called but no '
                  f'source exists with ID: {source_id}')
        raise CancelExecution(_('no such source'), retry=False) from e
    keys = list()
    if source.index_videos:
        keys.append(source.get_index_url('videos'))
    if not source.is_playlist and source.index_streams:
        keys.append(source.get_index_url('streams'))
    qs = source.videos.filter(media__isnull=True, key__in=keys)
    if not qs.exists():
        raise CancelExecution(_('data not yet available'))
    avatar, banner, thumbnail = source.get_image_urls(qs)
    if not any((avatar, banner, thumbnail)):
        raise CancelExecution(_('data not yet available'))
    log.info(f'Thumbnail URL for source with ID: {source_id} / {source} '
        f'Avatar: {avatar} '
        f'Banner: {banner} '
        f'Thumbnail: {thumbnail}')
    images = (
        (thumbnail, ('thumbnail.jpg',)),
        (banner,    ('banner.jpg', 'background.jpg')),
        (avatar,    ('poster.jpg', 'season-poster.jpg')),
    )
    for url, file_names in images:
        if url is None:
            continue
        i = get_remote_image(url)
        image_file = BytesIO()
        i.save(image_file, 'JPEG', quality=85, optimize=True, progressive=True)
        for file_name in file_names:
            image_file.seek(0)
            file_path = source.directory_path / file_name
            with open(file_path, 'wb') as f:
                f.write(image_file.read())
        i = image_file = None

    log.info(f'Thumbnail downloaded for source with ID: {source_id} / {source}')


@db_task(delay=60, priority=90, retries=5, retry_delay=60, queue=Val(TaskQueue.FS))
@atomic(durable=True)
def delete_media(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        raise CancelExecution(_('no such media'), retry=False) from e
    else:
        migrating_lock = huey_lock_task(
            f'index_media:{media.uuid}',
            queue=Val(TaskQueue.FS),
        )
        if migrating_lock.acquired:
            raise CancelExecution(_('media indexing in progress'), retry=True)
        with huey_lock_task(
            f'media:{media.uuid}',
            queue=Val(TaskQueue.DB),
        ):
            # remove thumbnail from storage
            if media.thumb_file_exists:
                # copy it before its gone
                if media.media_file_exists:
                    media.copy_thumbnail()
                media.thumb.delete(save=False)
            # intentionally not removing downloaded file here
            media.delete()


@db_task(delay=60, priority=70, retries=5, retry_delay=60, queue=Val(TaskQueue.FS))
@atomic(durable=True)
def rename_media(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        raise CancelExecution(_('no such media'), retry=False) from e
    else:
        migrating_lock = huey_lock_task(
            f'index_media:{media.uuid}',
            queue=Val(TaskQueue.FS),
        )
        if migrating_lock.acquired:
            raise CancelExecution(_('media indexing in progress'), retry=True)
        with huey_lock_task(
            f'media:{media.uuid}',
            queue=Val(TaskQueue.DB),
        ):
            media.rename_files()


@django_task(takes_context=True, priority=80, queue_name=Val(TaskQueue.FS))
@atomic(durable=True)
def save_media(context, media_id, *, attempt=1, task_ids=None):
    def schedule(next_try, msg, *, context=context, media_id=media_id, task_ids=task_ids):
        current_task_id = str(context.task_result.id)
        next_task = context.task_result.task
        if task_ids is None:
            task_ids = list()
        result = next_task.using(run_after=next_try).enqueue(
            media_id,
            attempt=1 + attempt,
            task_ids=[*task_ids, current_task_id],
        )
        log.debug(f'{msg}: retrying attempt=%d (with task_id: %s): %s', 1 + attempt, result.id, media_id)
        return result

    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist:
        msg = _('no such media')
        log.exception(f'{msg}: %s', media_id)
        return
    else:
        migrating_lock = huey_lock_task(
            f'index_media:{media.uuid}',
            queue=Val(TaskQueue.FS),
        )
        next_try = timezone.now() + timedelta(
            seconds=random.triangular(low=60*1, high=60*6, mode=60*4),
        )

        if migrating_lock.is_locked():
            msg = _('media indexing in progress')
            return schedule(context, media_id, next_try, msg).id

        from huey.contrib.djhuey import HUEY

        try:
            with (
                HUEY.rate_limit('sync.tasks.save_media', limit=12, per=30),
                huey_lock_task(f'media:{media.uuid}', queue=Val(TaskQueue.DB)),
            ):
                media.save()
        except RateLimitExceeded as rle:
            rle.delay = random.triangular(low=rle.delay, high=60*30, mode=60*10)
            msg = _('rate limit exceeded')
            next_try = timezone.now() + timedelta(seconds=rle.delay)
            return schedule(next_try, msg).id
        except TaskLockedException:
            msg = _('another media operation task is in progress')
            return schedule(next_try, msg).id


@db_task(delay=60, priority=50, retries=6, retry_delay=3600, queue=Val(TaskQueue.LIMIT))
def upgrade_media(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        raise CancelExecution(_('no such media'), retry=False) from e
    else:
        if not media.downloaded:
            raise CancelExecution(_('media not downloaded'))
        format_str = media.get_format_str()
        downloaded_dict = media.get_display_format(format_str)
        downloaded_height = int(downloaded_dict.get('height') or 0)
        if not downloaded_height:
            if media.source.is_audio:
                raise CancelExecution(_('upgrading audio is unsupported'), retry=False)
            raise CancelExecution(_('media height not available'))
        media.downloaded = False
        new_dict = media.get_display_format(format_str)
        media.downloaded = True
        format_height = int(new_dict.get('height') or 0)
        if not format_height or format_height <= downloaded_height:
            raise CancelExecution(_('downloaded media is better'))
        download_media_file.call_local(str(media.pk), override=True)


@db_task(delay=60, priority=60, retries=3, retry_delay=600, queue=Val(TaskQueue.LIMIT))
def download_media_metadata(media_id):
    '''
        Downloads the metadata for a media item.
    '''
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        log.error(f'Task download_media_metadata(pk={media_id}) called but no '
                  f'media exists with ID: {media_id}')
        raise CancelExecution(_('no such media'), retry=False) from e
    if media.manual_skip:
        log.info(f'Task for ID: {media_id} / {media} skipped, due to task being manually skipped.')
        return
    source = media.source
    wait_for_errors(
        media,
        queue_name=Val(TaskQueue.LIMIT),
        task_name='sync.tasks.download_media_metadata',
    )
    metadata_lock = huey_lock_task(
        f'index_media:{media.uuid}',
        queue=Val(TaskQueue.FS),
    )
    keep_metadata_lock = False
    try:
        metadata_lock.__enter__()
    except TaskLockedException as e:
        raise CancelExecution(_('media indexing in progress'), retry=True) from e
    try:
        metadata = media.index_metadata()
    except YouTubeError as e:
        e_str = str(e)
        raise_exception = True
        if ': Premieres in ' in e_str:
            now = timezone.now()
            published_datetime = None

            try:
                parts = e_str.split(': ', 1)[1].rsplit(' ', 2)
                log.debug(parts)
                unit = parts[-1].lower()
                log.debug(unit)
                number = lambda p: int(str(p[-2]), base=10)

                if 'days' == unit:
                    published_datetime = now + timedelta(days=number(parts))
                if 'hours' == unit:
                    published_datetime = now + timedelta(hours=number(parts))
                if 'minutes' == unit:
                    published_datetime = now + timedelta(minutes=number(parts))
                if published_datetime:
                    log.debug(number(parts))
                    media.published = published_datetime
                    media.manual_skip = True
                    save_model(media)
                    raise_exception = False
            except (ValueError, IndexError, OverflowError):
                log.exception('could not assign published_datetime')

        if raise_exception:
            raise
        log.debug(str(e))
    else:
        keep_metadata_lock = True
    finally:
        metadata_lock.acquired = keep_metadata_lock
    response = metadata
    if getattr(settings, 'SHRINK_NEW_MEDIA_METADATA', False):
        response = filter_response(metadata, True)
    media.ingest_metadata(response)
    pointer_dict = {'_using_table': True}
    media.metadata = media.metadata_dumps(arg_dict=pointer_dict)
    upload_date = media.upload_date
    # Media must have a valid upload date
    if upload_date:
        media.published = upload_date
    timestamp = media.get_metadata_first_value(
        ('release_timestamp', 'timestamp',),
        arg_dict=response,
    )
    if timestamp:
        try:
            published_dt = media.ts_to_dt(timestamp)
        except AssertionError:
            pass
        else:
            if published_dt:
                media.published = published_dt
    if timezone.is_naive(media.published):
        media.published = timezone.make_aware(media.published)

    # Store title in DB so it's fast to access
    if media.metadata_title:
        media.title = media.metadata_title[:200]

    # Store duration in DB so it's fast to access
    if media.metadata_duration:
        media.duration = media.metadata_duration

    # Don't filter media here, the post_save signal will handle that
    try:
        save_model(media)
    # ruff: ignore[TRY203]
    except Exception:
        raise
    else:
        log.info(f'Saved {len(media.metadata_dumps())} bytes of metadata for: '
                 f'{source} / {media}: {media_id}')
    finally:
        metadata_lock.acquired = False


@db_task(delay=10, priority=80, retries=15, backoff_class=DjangoBackgroundTasksBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.NET))
def download_media_image(media_id, url):
    '''
        Downloads an image from a URL and save it as a local thumbnail attached to a
        Media instance.
    '''
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        raise CancelExecution(_('no such media'), retry=False) from e
    if media.skip or media.manual_skip:
        # Media was toggled to be skipped after the task was scheduled
        log.warn(f'Download task triggered for media: {media} (UUID: {media.pk}) but '
                 f'it is now marked to be skipped, not downloading thumbnail')
        return False
    width = getattr(settings, 'MEDIA_THUMBNAIL_WIDTH', 430)
    height = getattr(settings, 'MEDIA_THUMBNAIL_HEIGHT', 240)
    try:
        try:
            i = get_remote_image(url)
        except requests.HTTPError as re:
            if 404 != re.response.status_code:
                raise
            raise NoThumbnailException(re.response.reason) from re
    except NoThumbnailException as e:
        log.exception(str(e.__cause__))
        return False
    if (i.width > width) and (i.height > height):
        log.info(f'Resizing {i.width}x{i.height} thumbnail to '
                 f'{width}x{height}: {url}')
        i = resize_image_to_height(i, width, height)
    image_file = BytesIO()
    i.save(image_file, 'JPEG', quality=85, optimize=True, progressive=True)
    image_file.seek(0)
    thumbnail_bytes = image_file.read()
    i = image_file = None
    if media.thumb_file_exists:
        media.thumb.delete(save=False)
    retry_django_db(3)(media.thumb.save)(
        'thumb',
        SimpleUploadedFile(
            'thumb',
            thumbnail_bytes,
            'image/jpeg',
        ),
        save=True
    )
    thumbnail_bytes = None
    log.info(f'Saved thumbnail for: {media} from: {url}')
    # After media is downloaded, copy the updated thumbnail.
    if media.downloaded and media.thumb_file_exists:
        media.copy_thumbnail()
    return True


@huey_signal(huey_signals.SIGNAL_COMPLETE, queue=Val(TaskQueue.NET))
def on_complete_download_media_image(signal_name, task_obj, exception_obj=None, /, *, huey=None):
    assert huey_signals.SIGNAL_COMPLETE == signal_name
    assert huey is not None
    if 'download_media_image' != task_obj.name:
        return
    result = huey.result(preserve=True, id=task_obj.id)
    # clear False/True from the results storage
    if result is False or result is True:
        huey.result(preserve=False, id=task_obj.id)


@db_task(delay=60, priority=70, timeout=max(0, settings.MAX_RUN_TIME-600), context=True, queue=Val(TaskQueue.LIMIT))
def download_media_file(media_id, override=False, *, task=None):
    '''
        Downloads the media to disk and attaches it to the Media instance.
    '''
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        raise CancelExecution(_('no such media'), retry=False) from e
    else:
        if not media.download_checklist(override):
            # any condition that needs to reschedule the task
            # should raise an exception to avoid this
            return

    wait_for_errors(
        media,
        queue_name=Val(TaskQueue.LIMIT),
    )
    with huey_lock_task(
        f'media:{media.uuid}',
        queue=Val(TaskQueue.DB),
    ):
        filepath = media.filepath
        container = format_str = None
        log.info(f'Downloading media: {media} (UUID: {media.pk}) to: "{filepath}"')
        worker_pid = os.getpid()
        msg = (
            f'Ended process: {worker_pid}. '
            f'Downloading media: {media} (UUID: {media.pk}) took longer than MAX_RUN_TIME '
            f'({terminate_queue_worker.settings.get('delay', 0)})'
        )
        watchdog_result = terminate_queue_worker(
            str(media.pk),
            worker_pid,
            Val(TaskQueue.LIMIT),
            msg,
            delay=terminate_queue_worker.settings.get('delay', 60 * 60),
        )
        try:
            format_str, container = media.download_media()
        except FormatUnavailableError as e:
            media.failed_format(e.format, cause=e.exc, exc=e)
            raise CancelExecution(_('format did not work'), retry=True) from e.__cause__
        except NoFormatException:
            # Try refreshing formats
            if media.has_metadata:
                log.debug(f'Scheduling a task to refresh metadata for: {media.key}: "{media.name}"')
                TaskHistory.schedule(
                    refresh_formats,
                    str(media.pk),
                    remove_duplicates=True,
                    vn_fmt = _('Refreshing formats for "{}"'),
                    vn_args=(media.key,),
                )
            raise
        else:
            if not os.path.exists(filepath):
                # Try refreshing formats
                if media.has_metadata:
                    log.debug(f'Scheduling a task to refresh metadata for: {media.key}: "{media.name}"')
                    TaskHistory.schedule(
                        refresh_formats,
                        str(media.pk),
                        remove_duplicates=True,
                        vn_fmt = _('Refreshing formats for "{}"'),
                        vn_args=(media.key,),
                    )
                # Expected file doesn't exist on disk
                err = (
                    f'Failed to download media: {media} (UUID: {media.pk}) to disk, '
                    f'expected outfile does not exist: {filepath}'
                )
                log.error(err)
                # Raising an error here triggers the task to be re-attempted (or fail)
                raise DownloadFailedException(err)

            # Media has been downloaded successfully
            media.download_finished(format_str, container, filepath)
            save_model(media)
            media.rename_files()
            media.copy_thumbnail()
            media.write_nfo_file()
            # Try to download a better format later, if the settings allow this
            if getattr(settings, 'VIDEO_HEIGHT_UPGRADE', False):
                upgrade_media(
                    str(media.pk),
                    delay=upgrade_media.settings.get('delay'),
                )
            # Schedule a task to update media servers
            schedule_media_servers_update()
        finally:
            watchdog_result.revoke()
            try:
                task = TaskHistory.objects.get(task_id=watchdog_result.id)
            except TaskHistory.DoesNotExist:
                pass
            else:
                if watchdog_result.is_revoked():
                    default_verbose_name = f'{task.name}: {task.task_id}'
                    update_model(
                        task,
                        verbose_name=f'[revoked] {task.verbose_name or default_verbose_name}',
                    )


@db_task(priority=90, retries=5, backoff_class=DjangoBackgroundTasksBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.NET))
def download_media_thumbnails(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        # Task triggered but the media no longer exists, do nothing
        raise CancelExecution(_('no such media'), retry=False) from e
    if media.thumb_file_exists:
        raise CancelExecution(_('thumbnail exists already'), retry=False)
    selected_thumbnail = media.download_thumbnails()
    if selected_thumbnail is not None:
        selected_thumbnail = Path(selected_thumbnail)
        log.info(f'Selected thumbnail file {selected_thumbnail.name} for: {media.key}')
        try:
            temp_dir = selected_thumbnail.resolve(strict=True).parent
        except FileNotFoundError:
            pass
        else:
            if '-thumbnails-' in temp_dir.name:
                rmtree(temp_dir, True)


@db_task(delay=30, expires=210, priority=100, queue=Val(TaskQueue.NET))
def rescan_media_server(mediaserver_id):
    '''
        Attempts to request a media rescan on a remote media server.
    '''
    try:
        mediaserver = MediaServer.objects.get(pk=mediaserver_id)
    except MediaServer.DoesNotExist as e:
        # Task triggered but the media server no longer exists, do nothing
        raise CancelExecution(_('no such server'), retry=False) from e
    # Request an rescan / update
    log.info(f'Updating media server: {mediaserver}')
    mediaserver.update()


@huey_task(delay=settings.MAX_RUN_TIME, expires=3600, priority=20, queue=Val(TaskQueue.NET))
def terminate_queue_worker(media_id, worker_pid, queue, log_message):
    proc_cmdline_path = Path(f'/proc/{worker_pid}/cmdline')
    try:
        os.kill(worker_pid, 0)
        if not proc_cmdline_path.exists():
            return
        raw_bytes = proc_cmdline_path.read_bytes()
    except OSError:
        log.exception('[Watchdog] Failed to read /proc command line')
    else:
        try:
            decoded_string = raw_bytes.replace(b'\x00', b'\x20').decode('utf-8')
        except UnicodeDecodeError:
            log.exception('[Watchdog] Failed decoding process command line payload')
        else:
            needles = ('djangohuey', f'--queue {queue}',)
            haystack = decoded_string.rstrip(' ')
            if haystack.endswith(needles[-1]) and all( needle in haystack for needle in needles ):
                try:
                    os.kill(worker_pid, signal.SIGKILL)
                except OSError:
                    log.exception('[Watchdog] Failed to kill: %d', worker_pid)
                else:
                    log.warning('[Watchdog] %s', log_message)
                    # clear the media lock
                    huey_lock_task(
                        f'media:{media_id}',
                        queue=Val(TaskQueue.DB),
                    ).clear()
            else:
                log.error(
                    '[Watchdog] Refusing kill: PID %d was recycled by another process. '
                    'Target media: %s Command line: "%s"',
                    worker_pid, media_id, haystack,
                )


class RefreshFormatsBackoff(BackoffAlgorithm):
    key = 'sync.tasks.refresh_formats'

    @staticmethod
    def calculate(attempt: int) -> int:
        return 600 + (3600 * attempt)

@db_task(priority=50, retries=15, backoff_class=RefreshFormatsBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.LIMIT))
def refresh_formats(media_id):
    try:
        media = Media.objects.get(pk=media_id)
    except Media.DoesNotExist as e:
        raise CancelExecution(_('no such media'), retry=False) from e
    else:
        wait_for_errors(
            media,
            queue_name=Val(TaskQueue.LIMIT),
        )
        save, retry, msg = media.refresh_formats()
        if save is not True:
            log.warning(f'Refreshing formats for "{media.key}" failed: {msg}')
            msg_arg = str(_('failed to refresh formats for:'))
            msg_arg += f' {media.key} / {media.uuid}: {msg}'
            exc = CancelExecution(msg=msg_arg, retry=retry)
            # store instance details
            exc.instance = dict(
                key=media.key,
                model='Media',
                uuid=str(media.pk),
            )
            # store the function results
            exc.reason = msg
            exc.save = save
            raise exc
        # the metadata has already been saved, trigger the post_save signal
        log.info(f'Saving refreshed formats for "{media.key}": {msg}')
        save_model(media)


@db_task(delay=300, priority=80, retries=5, retry_delay=600, queue=Val(TaskQueue.FS))
@atomic(durable=True)
def rename_all_media_for_source(source_id):
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the source no longer exists, do nothing
        log.error(f'Task rename_all_media_for_source(pk={source_id}) called but no '
                  f'source exists with ID: {source_id}')
        raise CancelExecution(_('no such source'), retry=False) from e
    # Check that the settings allow renaming
    rename_sources_setting = getattr(settings, 'RENAME_SOURCES', None) or tuple()
    create_rename_tasks = (
        (
            source.directory and
            source.directory in rename_sources_setting
        ) or
        getattr(settings, 'RENAME_ALL_SOURCES', False)
    )
    if not create_rename_tasks:
        return
    mqs = Media.objects.filter(
        source=source,
        downloaded=True,
    )
    for media in qs_gen(mqs):
        try:
            with (
                huey_lock_task(
                    f'index_media:{media.uuid}',
                    queue=Val(TaskQueue.FS),
                ),
                huey_lock_task(
                    f'media:{media.uuid}',
                    queue=Val(TaskQueue.DB),
                ),
                atomic(durable=False),
            ):
                media.rename_files()
        except TaskLockedException:
            # good luck to you in the queue!
            rename_media(
                str(media.pk),
                delay=rename_media.settings.get('delay'),
            )
            continue


@db_task(delay=600, priority=70, retries=15, backoff_class=DjangoBackgroundTasksBackoff, task_base=AttemptsTask, queue=Val(TaskQueue.FS))
@huey_lock_task('sync.tasks.save_all_media_for_source', queue=Val(TaskQueue.FS))
def save_all_media_for_source(source_id):
    '''
        Iterates all media items linked to a source and saves them to
        trigger the post_save signal for every media item. Used when a
        source has its parameters changed and all media needs to be
        checked to see if its download status has changed.
    '''
    db.reset_queries()
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist as e:
        # Task triggered but the source no longer exists, do nothing
        log.error(f'Task save_all_media_for_source(pk={source_id}) called but no '
                  f'source exists with ID: {source_id}')
        raise CancelExecution(_('no such source'), retry=False) from e

    # Keep out of the way of the index task!
    # SQLite will be locked for a while if we start
    # a large source, which reschedules a more costly task.
    indexing_lock = huey_lock_task(
        f'source:{source.uuid}',
        queue=Val(TaskQueue.FS),
    )
    if indexing_lock.acquired:
        raise CancelExecution(_('source indexing in progress'))

    refresh_qs = Media.objects.all().only(
        'pk',
        'uuid',
        'key',
        'title', # for name property
    ).filter(
        source=source,
        can_download=False,
        skip=False,
        manual_skip=False,
        downloaded=False,
        metadata__isnull=False,
    )
    save_qs = Media.objects.all().only(
        'pk',
        'uuid',
    ).filter(
        source=source,
    )
    saved_later = set()
    for media in qs_gen(refresh_qs):
        if media.has_metadata:
            saved_later.add(str(media.pk))
            TaskHistory.schedule(
                refresh_formats,
                str(media.pk),
                remove_duplicates=True,
                vn_fmt = _('Refreshing formats for "{}"'),
                vn_args=(media.key,),
            )

    # Trigger the post_save signal for each media item linked to this source as various
    # flags may need to be recalculated
    saved_now = {
        str(media.pk)
        for media in qs_gen(save_qs)
        if str(media.pk) not in saved_later
    }
    # Schedule these tasks in the future, so that the consumer enqueues them itself.
    for batch in batched(saved_now, 17):
        now = timezone.now()
        for n, media_id in enumerate(batch, start=1):
            when = now + timedelta(seconds=17 * n)
            save_media.using(run_after=when).enqueue(media_id)
        time.sleep(0.1)

    TaskHistory.schedule(
        rename_all_media_for_source,
        str(source.pk),
        remove_duplicates=True,
        vn_fmt = _('Renaming downloaded media from source "{}"'),
        vn_args=(source.name,),
    )


@db_task(delay=90, priority=99, queue=Val(TaskQueue.FS))
def delete_all_media_for_source(source_id, source_name, source_directory):
    source = None
    assert source_id
    assert source_name
    assert source_directory
    try:
        source = Source.objects.get(pk=source_id)
    except Source.DoesNotExist:
        # Task triggered but the source no longer exists, do nothing
        log.warning(f'Task delete_all_media_for_source(pk={source_id}) called but no '
                  f'source exists with ID: {source_id}')
        # this task can run after a source was deleted
    else:
        source_lock = huey_lock_task(
            f'source:{source.uuid}',
            queue=Val(TaskQueue.FS),
        )
        if source_lock.acquired:
            raise CancelExecution(_('already locked'), retry=True)
        source_lock.acquired = True
        update_model(
            source,
            key = source.key + '/deleted',
            name = f'[Deleting] {source.name}',
        )
    directory_path = Path(source_directory)
    remove = (
        (source and source.delete_removed_media) or
        (directory_path / '.to_be_removed').is_file()
    )
    mqs = Media.objects.all().defer(
        'metadata',
    ).filter(
        source=source or source_id,
    )

    for media in qs_gen(mqs):
        # remove thumbnail from storage
        if media.thumb_file_exists:
            # copy it before its gone
            if media.media_file_exists:
                media.copy_thumbnail()
            media.thumb.delete(save=False)
        # if requested, remove download from storage
        if remove and media.media_file_exists:
            media.media_file.delete(save=False)
        # no delay for these tasks
        delete_media(str(media.pk))

    try:
        with atomic(durable=True):
            mqs.update(manual_skip=True, skip=True)
            log.info(f'Deleting media for source: {source_name}')
            mqs.delete()
        if source:
            try:
                source = Source.objects.get(uuid=source.uuid)
            except Source.DoesNotExist:
                source = False
            else:
                with atomic(durable=True):
                    source.delete()
                    source = False
    finally:
        if source is not None:
            source_lock.acquired = False
    # Remove the directory, if the user requested that
    if remove:
        log.info(f'Deleting directory for: {source_name}: {directory_path}')
        rmtree(directory_path, True)
