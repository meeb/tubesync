from django import VERSION as DJANGO_VERSION
from pathlib import Path
from common.huey import hueystore_tasks, sqlite_tasks
from common.logs import level_from_environment, syslog
from common.utils import getenv, validate_oidc_settings
from sync.choices import TaskQueue


BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_BASE_DIR = BASE_DIR
DOWNLOADS_BASE_DIR = BASE_DIR


VERSION = '0.20.2'
DEBUG = 'true' == getenv('TUBESYNC_DEBUG').strip().lower()
ALLOWED_HOSTS = []
# This is not ever meant to be a public web interface so this isn't too critical
SECRET_KEY = getenv('DJANGO_SECRET_KEY', 'tubesync-django-secret')


INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'django_huey',
    'django_tasks_db',
    'huey.contrib.djhuey',
    'huey.contrib.djhuey.stats',
    'common',
    'sync',
]


MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'common.middleware.OIDCMiddleware',
]


ROOT_URLCONF = 'tubesync.urls'
FORCE_SCRIPT_NAME = None


TASKS = {
    'default': {
        'BACKEND': 'django_tasks_db.DatabaseBackend',
        'QUEUES': TaskQueue.values + ['default'],
    },
    'huey': {
        'BACKEND': 'huey.contrib.djhuey.tasks_backend.HueyBackend',
        'OPTIONS': {
            'enqueue_on_commit': True,
        },
    },
}
TASKS_HUEY_THREAD = True
TASKS_HUEY_WORKERS = 0

DJANGO_HUEY = {
    'default': TaskQueue.LIMIT.value,
    'queues': dict(),
    'verbose': True if DEBUG else None,
}
for queue_name in TaskQueue.values:
    queues = DJANGO_HUEY['queues']
    if TaskQueue.LIMIT.value == queue_name:
        queues[queue_name] = sqlite_tasks(queue_name, prefix='net')
    elif TaskQueue.NET.value == queue_name:
        queues[queue_name] = sqlite_tasks(queue_name, thread=True, workers=0)
    else:
        queues[queue_name] = sqlite_tasks(queue_name, thread=True)
for django_huey_queue in DJANGO_HUEY['queues'].values():
    connection = django_huey_queue.get('connection')
    if connection:
        filepath = Path('/.' + connection.get('filename') or '').resolve(strict=False)
        filepath.parent.mkdir(exist_ok=True, parents=True)
    consumer = django_huey_queue.get('consumer')
    if consumer:
        consumer['verbose'] = DJANGO_HUEY.get('verbose', None)


LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'filters': {
        'drop_huey_scheduler_checking_periodic_tasks': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'func_name': 'enqueue_periodic_tasks',
            'level': 'DEBUG',
            'msg_starts_with': 'Checking periodic tasks',
        },
        'drop_huey_scheduler_sleep': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'func_name': 'sleep_for_interval',
            'level': 'DEBUG',
            'msg_starts_with': 'Sleeping for ',
        },
        'drop_huey_scheduler_checking_worker_health': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'func_name': 'check_worker_health',
            'level': 'DEBUG',
            'msg_starts_with': 'Checking worker health.',
        },
        'drop_huey_scheduler_scheduler_is_up': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'func_name': 'check_worker_health',
            'level': 'DEBUG',
            'msg_starts_with': 'Scheduler is up and running.',
        },
        'drop_huey_scheduler_workers_are_up': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'func_name': 'check_worker_health',
            'level': 'DEBUG',
            'msg_starts_with': 'Workers are up and running.',
        },
        'drop_django_tasks_debug': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'logger_name': 'django.tasks',
            'level': 'DEBUG',
        },
        'drop_django_tasks_info': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'logger_name': 'django.tasks',
            'level': 'INFO',
        },
        'drop_peewee_debug': {
            '()': 'common.logs.RemoveSpecificLogFilter',
            'logger_name': 'peewee',
            'level': 'DEBUG',
        },
    },
    'formatters': {
        'default': {},
        'syslog': {
            'format': '%(asctime)s %(name)s: %(message)s',
            'datefmt': '%b %e %H:%M:%S',
        },
        'common': {
            'format':  '%(asctime)s [%(name)s/%(levelname)s] %(message)s',
            'datefmt': None,
        },
        'consumer_simple': {
            'format': '%(asctime)s %(message)s',
            'datefmt': '%H:%M:%S',
        },
        'worker_process': {
            'format': '[%(asctime)s] %(levelname)s:%(name)s:%(process)d:%(message)s',
            'datefmt': None,
        },
        'worker_thread': {
            'format': '[%(asctime)s] %(levelname)s:%(name)s:%(process)d:%(threadName)s:%(message)s',
            'datefmt': None,
        },
    },
    'handlers': {
        'hat_syslog': {
            'class': syslog.hat.handler,
            'host': '127.0.0.1',
            'port': 6514,
            'comm_type': 'TCP',
            'level': 'DEBUG',
            'formatter': 'default',
        },
        'hat_syslog_worker_process': {
            'class': syslog.hat.handler,
            'host': '127.0.0.1',
            'port': 6514,
            'comm_type': 'TCP',
            'level': 'DEBUG',
            'formatter': 'worker_process',
        },
        'hat_syslog_worker_thread': {
            'class': syslog.hat.handler,
            'host': '127.0.0.1',
            'port': 6514,
            'comm_type': 'TCP',
            'level': 'DEBUG',
            'formatter': 'worker_thread',
        },
        'stderr': {
            'class': 'logging.StreamHandler',
            'level': 'DEBUG' if DEBUG else level_from_environment('TUBESYNC_LOG_LEVEL', 'INFO'),
            'filters': ['drop_peewee_debug', 'drop_django_tasks_debug', 'drop_django_tasks_info'],
            'formatter': 'common',
        },
        'stderr_worker_process': {
            'class': 'logging.StreamHandler',
            'level': 'INFO' if DEBUG else 'WARNING',
            'formatter': 'worker_process',
        },
        'stderr_worker_thread': {
            'class': 'logging.StreamHandler',
            'level': 'INFO' if DEBUG else 'WARNING',
            'formatter': 'worker_thread',
        },
        'syslog': {
            'class': syslog.std.handler,
            'address': syslog.std.default_handler.address,
            'facility': syslog.std.default_handler.facility,
            'level': 'DEBUG',
            'formatter': 'syslog',
        },
    },
    'root': {
        'handlers': ['hat_syslog', 'stderr'],
        'level': 'DEBUG',
    },
    'loggers': {
        # The debug messages contain secrets of the login in progress
        'authlib': {
            'level': 'INFO',
        },
        'common.logs.syslog.hat': {
            'handlers': ['syslog'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'django_huey.management.commands.djangohuey': {
            'handlers': ['syslog'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'hat.syslog.handler': {
            'handlers': ['syslog'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'hat.syslog.server': {
            'handlers': ['syslog', 'stderr'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'huey': {
            'handlers': ['hat_syslog_worker_thread', 'stderr_worker_thread'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'huey.consumer.Scheduler': {
            'filters': [
                'drop_huey_scheduler_checking_periodic_tasks',
                'drop_huey_scheduler_sleep',
            ],
            'propagate': True,
        },
        'huey.consumer.worker.process': {
            'filters': [
                'drop_huey_scheduler_checking_worker_health',
                'drop_huey_scheduler_scheduler_is_up',
                'drop_huey_scheduler_workers_are_up',
            ],
            'handlers': ['hat_syslog_worker_process', 'stderr_worker_process'],
            'level': 'DEBUG',
            'propagate': False,
        },
        'huey.consumer.worker.thread': {
            'filters': [
                'drop_huey_scheduler_checking_worker_health',
                'drop_huey_scheduler_scheduler_is_up',
                'drop_huey_scheduler_workers_are_up',
            ],
            'handlers': ['hat_syslog_worker_thread', 'stderr_worker_thread'],
            'level': 'DEBUG',
            'propagate': False,
        },
    },
}


TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'common.context_processors.app_details',
            ],
        },
    },
]


STATICFILES_FINDERS = [
    'django.contrib.staticfiles.finders.FileSystemFinder',
    'django.contrib.staticfiles.finders.AppDirectoriesFinder',
]


WSGI_APPLICATION = 'tubesync.wsgi.application'


DATABASES = {}


DEFAULT_AUTO_FIELD = 'django.db.models.AutoField'


AUTHENTICATION_BACKENDS = [
    'django.contrib.auth.backends.ModelBackend',
    'common.backends.OIDCAdminBackend',
]


AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


LANGUAGE_CODE = 'en-us'
TIME_ZONE = getenv('TZ', 'UTC')
USE_I18N = True
# Removed in Django 5.0, set to True by default in Django 4.0
# https://docs.djangoproject.com/en/4.1/releases/4.0/#localization
if DJANGO_VERSION[0:3] < (4, 0, 0):
    USE_L10N = True
USE_TZ = True


STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'static'
#MEDIA_URL = '/media/'
MEDIA_ROOT = CONFIG_BASE_DIR / 'media'
DOWNLOAD_ROOT = DOWNLOADS_BASE_DIR / 'downloads'
DOWNLOAD_VIDEO_DIR = 'video'
DOWNLOAD_AUDIO_DIR = 'audio'


ROBOTS = '''
User-agent: *
Disallow: /
'''.strip()


USE_X_FORWARDED_HOST = True
USE_X_FORWARDED_PORT = True
X_FRAME_OPTIONS = 'SAMEORIGIN'


BASICAUTH_DISABLE = True
BASICAUTH_REALM = 'Authenticate to TubeSync'
BASICAUTH_ALWAYS_ALLOW_URIS = ('/healthcheck',)
BASICAUTH_USERS = {}


# OpenID Connect is used when there is an issuer, for example Authelia,
# Authentik or Pocket ID
OIDC_ISSUER = ''                            # Exactly as published by the provider
OIDC_CLIENT_ID = ''
OIDC_CLIENT_SECRET = ''
OIDC_ALLOWED_SUBJECTS = ()                  # 'sub' claims to accept (empty for no limit)
OIDC_ADMIN_SUBJECTS = ()                    # 'sub' claims to sign in to the Django admin
OIDC_CA_FILE = None                         # PEM file, when the provider has a private CA
OIDC_PUBLIC_URL = ''                        # Detected from the request when empty
OIDC_SESSION_AGE = 8*(60*60)                # Seconds until the provider is asked again
OIDC_ALWAYS_ALLOW_URIS = (
    '/healthcheck',
    '/oidc/login',
    '/oidc/callback',
    '/oidc/logout',
)


HEALTHCHECK_FIREWALL = True
HEALTHCHECK_ALLOWED_IPS = ('127.0.0.1',)


MAX_RUN_TIME = 12*(60*60)                   # Maximum amount of time in seconds a task can run
COMPLETED_TASKS_DAYS_TO_KEEP = 7            # Number of days to keep completed tasks
MAX_ENTRIES_PROCESSING = 0                  # Number of videos to process on source refresh (0 for no limit)

SOURCES_PER_PAGE = 100
MEDIA_PER_PAGE = 144
TASKS_PER_PAGE = 100


MEDIA_THUMBNAIL_WIDTH = 430                 # Width in pixels to resize thumbnails to
MEDIA_THUMBNAIL_HEIGHT = 240                # Height in pixels to resize thumbnails to


VIDEO_HEIGHT_CUTOFF = 240                   # Smallest resolution in pixels permitted to download
VIDEO_HEIGHT_IS_HD = 500                    # Height in pixels to count as 'HD'
VIDEO_HEIGHT_UPGRADE = True                 # Download again when a format with more pixels is available



# If True source directories are prefixed with their type (either 'video' or 'audio')
# e.g. /downloads/video/SomeSourceName
# If False, sources are placed directly in /downloads
# e.g. /downloads/SomeSourceName
SOURCE_DOWNLOAD_DIRECTORY_PREFIX = True


YOUTUBE_DL_CACHEDIR = None
YOUTUBE_DL_TEMPDIR = None
YOUTUBE_DL_SKIP_UNAVAILABLE_FORMAT = False
YOUTUBE_DEFAULTS = {
    'color': 'never',       # Do not use colours in output
    'age_limit': 99,        # 'Age in years' to spoof
    'ignoreerrors': False,  # When true, yt-dlp does not raise descriptive exceptions
    'cachedir': False,      # Disable on-disk caching
    'addmetadata': True,    # Embed metadata during postprocessing where available
    'updatetime': True,     # Set mtime in recent versions
    'update_self': False,   # Updates are handled by pip
    'geo_verification_proxy': getenv('geo_verification_proxy').strip() or None,
    'sleep_interval_requests': 3,
    'sleep_interval_subtitles': (60)*2,
    'max_sleep_interval': (60)*5,
    'sleep_interval': 0.25,
    'extractor_args': {
        'youtube': {
            'raise_incomplete_data': ['true'],
        },
        'youtubepot-bgutilhttp': {
            'base_url': ['http://127.0.0.1:4416'],
        },
        'youtubepot-bgutilscript': {
            'server_home': ['/app/bgutil-ytdlp-pot-provider/server'],
        },
    },
    'postprocessor_args': {
        'videoremuxer+ffmpeg': ['-bsf:v', 'setts=pts=DTS'],
        'merger+ffmpeg': ['-bsf', 'setts=ts=TS-STARTPTS'],
    },
    'js_runtimes': {
        'deno': {'path': None,},
        'node': {'path': '/usr/bin',},
        'quickjs': {'path': None,},
    },
}
COOKIES_FILE = CONFIG_BASE_DIR / 'cookies.txt'
AGE_RESTRICTED_COOKIES_FILE = CONFIG_BASE_DIR / 'cookies-age-restricted.txt'
YOUTUBE_INFO_SLEEP_REQUESTS = 1


RENAME_ALL_SOURCES = True
RENAME_SOURCES = list()


# When True, admin bulk actions on Media queue a `save_media` task for each
# changed item so flags are re-evaluated without waiting for the next source
# edit or indexing run
SAVE_MEDIA_AFTER_BULK_ACTION = False


# An example for changing the ordering for audio tracks.
#ENGLISH_LANGUAGE_CODE_ORDER = (
#    'en-orig',
#    'en-US', 'en-CA', 'en-PH', 'en-IE',
#    'en-GB', 'en-AU', 'en-NZ', 'en-ZA', 'en-IN',
#    'en-SG', 'en-HK', 'en-MY',
#    'en', 'eng',
#)


# WARNING WARNING WARNING
# Below this line, the logic and formulas must remain as they are.
# Changing them is very likely to break the software in weird ways.
# To change anything, you should adjust a variable above or in the
# 'local_settings.py' file instead.
# You have been warned!

try:
    from .local_settings import *
except ImportError as e:
    import sys

    sys.stderr.write(f'Unable to import local_settings: {e}\n')
    sys.exit(1)


validate_oidc_settings(OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET)
if OIDC_PUBLIC_URL.startswith('https://'):
    SESSION_COOKIE_SECURE = True


try:
    MAX_RUN_TIME = int(str(MAX_RUN_TIME), base=10)
except:
    # fall back to the default value from:
    # https://github.com/django-background-tasks/django-background-tasks/blob/12c8f328e4ba704bd7d91534bb6569e70197b949/background_task/settings.py#L28
    MAX_RUN_TIME = 3600

# Tasks scheduled with `background_task` need a chance to finish
MAX_RUN_TIME = max(600, MAX_RUN_TIME)

# Used by TASKS 'huey' backend
HUEY = hueystore_tasks(
    'tasks', thread=TASKS_HUEY_THREAD, workers=TASKS_HUEY_WORKERS,
    completed_tasks_days_to_keep=COMPLETED_TASKS_DAYS_TO_KEEP,
    max_run_time=MAX_RUN_TIME,
)  # fmt: skip
HUEY['consumer']['verbose'] = True if DEBUG else None

if 'huey.contrib.djhuey.stats' in INSTALLED_APPS:
    HUEY_STATS = {
        'retention_hours': (24) * COMPLETED_TASKS_DAYS_TO_KEEP,  # default: 48
        'max_events': 100_000,  # default: 2000
        'inflight_hours': max(1, MAX_RUN_TIME // (60*60)),  # default: 6
        'capture_args': True,  # default: False
        'flush_interval': 1,  # default: 0.5
        'flush_max': 1000,  # default: 200
    }
    _db_filename = HUEY['connection'].get('filename', None)
    if _db_filename is None:
        HUEY_STATS['backend'] = 'hueystore'
    else:
        HUEY_STATS.update({
            'filename': _db_filename,
            'create_tables': True,  # default: True
        })
        # Coordination the SQLite settings with stats
        HUEY['connection'].update({
            'fsync': False,
            'journal_mode': 'WAL',
            'timeout': 5,
        })

DOWNLOAD_MEDIA_DELAY = 1 + round(MAX_RUN_TIME / 100)


MEDIA_FORMATSTR_DEFAULT = '{yyyy_mm_dd}_{source}_{title}_{key}_{format}.{ext}'


DEFAULT_ENGLISH_LCO = (
    'en-orig',  # 1. Original Audio (YouTube Priority)
    'en-US',    # 2. American English (Base)
    'en-CA',    # 3. Canadian English (North American Family)
    'en-PH',    # 4. Philippine English (American-aligned)
    'en-IE',    # 5. Irish English (Rhotic/North Atlantic)
    'en-GB',    # 6. British English (Primary Commonwealth)
    'en-AU',    # 7. Australian English (Commonwealth)
    'en-NZ',    # 8. New Zealand English (Commonwealth)
    'en-ZA',    # 9. South African English (Commonwealth)
    'en-IN',    # 10. Indian English (Commonwealth)
    'en-SG',    # 11. Singapore English (Commonwealth)
    'en-HK',    # 12. Hong Kong English (Commonwealth)
    'en-MY',    # 13. Malaysia English (Commonwealth)
    'en-JM',    # 14. Jamaica
    'en-BZ',    # 15. Belize
    'en-TT',    # 16. Trinidad and Tobago
    'en-MT',    # 17. Malta
    'en-ZW',    # 18. Zimbabwe
    'en-KE',    # 19. Kenya
    'en-NG',    # 20. Nigeria
    'en-BW',    # 21. Botswana
    'en-GM',    # 22. Gambia
    'en-GH',    # 23. Ghana
    'en',       # 24. Standard 2-letter fallback (ISO 639-1)
    'en-021',   # 25. Northern America (Direct US/CA alignment)
    'en-019',   # 26. Americas (Hemispheric North/South alignment)
    'en-013',   # 27. Central America (Strong US influence)
    'en-029',   # 28. Caribbean (Mix of US/UK influence)
    'en-419',   # 29. Latin America & Caribbean
    'en-150',   # 30. Europe (General European English)
    'en-053',   # 31. Australia and New Zealand (Commonwealth Pacific)
    'en-009',   # 32. Oceania
    'en-035',   # 33. South-eastern Asia (Commonwealth Asia)
    'en-142',   # 34. Asia
    'en-030',   # 35. Eastern Asia
    'en-002',   # 36. Africa
    'en-011',   # 37. Western Africa
    'en-001',   # 38. World (International English)
    'eng',      # 39. Standard 3-letter fallback (ISO 639-2)
)

if 'patch_ensure_connection' in locals() and callable(patch_ensure_connection):
    patch_ensure_connection()
