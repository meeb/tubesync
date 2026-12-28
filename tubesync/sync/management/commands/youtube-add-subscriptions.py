import json
import urllib, urllib.error, urllib.request  # fmt: skip

from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError

from common.json_encoder import JSONEncoder

# ruff: ignore[F401]
from sync.choices import Val, YouTube_SourceType
from sync.models import Source


def unique_truncated(value, used, max_length, suffix_for, *, n=1):
    base = value[:max_length]
    candidate = base

    while candidate in used:
        n += 1
        suffix = suffix_for(n)
        if max_length < len(suffix):
            raise ValueError('Cannot make a unique value within the field length')
        candidate = f'{base[: max_length - len(suffix)]}{suffix}'

    return candidate


class Command(BaseCommand):
    help = 'Adds sources for any new subscription information'

    def add_arguments(self, parser):
        parser.add_argument('url', type=str)

    def handle(self, *args, url, **kwargs):
        source_directories = set(Source.objects.values_list('directory', flat=True))
        source_directory_limit = Source._meta.get_field('directory').max_length

        source_keys = set(Source.objects.values_list('key', flat=True))

        source_names = set(Source.objects.values_list('name', flat=True))
        source_name_limit = Source._meta.get_field('name').max_length

        validation_errors = []

        self.stderr.write(f'Showing information for URL: {url}')
        try:
            request = urllib.request.Request(url)
        except ValueError as e:
            raise CommandError('Invalid subscription URL') from e
        try:
            with urllib.request.urlopen(request) as response:
                body_bytes = response.read()
        except urllib.error.HTTPError as e:
            msg = f'HTTP {e.code} while fetching subscriptions'
            raise CommandError(msg) from e
        except urllib.error.URLError as e:
            msg = f'Failed to fetch subscriptions: {e.reason}'
            raise CommandError(msg) from e
        else:
            try:
                body = body_bytes.decode('utf-8')
                info = json.loads(body)
            except UnicodeDecodeError as e:
                raise CommandError('Response was not valid UTF-8') from e
            except json.JSONDecodeError as e:
                raise CommandError('Response was not valid JSON') from e
            else:
                if not isinstance(info, dict):
                    raise CommandError('Response JSON must be an object')

        subscriptions = info.get('subscriptions', [])
        if not isinstance(subscriptions, list):
            raise CommandError('Subscriptions must be a list')
        valid_subscriptions = []
        for index, entry in enumerate(subscriptions, start=1):
            if not isinstance(entry, dict):
                validation_errors.append(
                    f'Skipped subscription {index}: entry was not an object'
                )
                continue

            snippet = entry.get('snippet')
            if not isinstance(snippet, dict):
                validation_errors.append(
                    f'Skipped subscription {index}: snippet was missing or invalid'
                )
                continue

            resource_id = snippet.get('resourceId')
            if (
                not isinstance(resource_id, dict)
                or 'channelId' not in resource_id
                or 'title' not in snippet
            ):
                validation_errors.append(
                    f'Skipped subscription {index}: channel ID or title was missing'
                )
                continue

            valid_subscriptions.append(entry)

        keys = ('channelId', 'resourceId', 'title')
        sources = [
            {k: v for k, v in entry['snippet'].items() if k in keys}
            for entry in valid_subscriptions
        ]
        d = json.dumps(sources, indent=4, sort_keys=True, cls=JSONEncoder)
        self.stdout.write(d)
        source_objs = [
            Source(key=s[keys[1]][keys[0]], name=s[keys[2]]) for s in sources
        ]
        for source in source_objs:
            if not isinstance(source.key, str) or not source.key:
                validation_errors.append(
                    'Skipped a source with a missing or invalid channel ID'
                )
                continue
            if source.key in source_keys:
                continue
            if not isinstance(source.name, str):
                validation_errors.append(
                    f'Skipped {source.key}: title was not a string'
                )
                continue

            source.source_type = YouTube_SourceType.CHANNEL_ID
            source.copy_channel_images = True
            source.embed_thumbnail = True
            source.enable_sponsorblock = False
            source.prefer_60fps = False
            source.write_json = True
            source.write_subtitles = True

            # Set the name before deriving the directory from slugname.
            source.name = unique_truncated(
                source.name, source_names, source_name_limit,
                lambda n: f' ({n})',
            )  # fmt: skip

            source.directory = unique_truncated(
                source.slugname or source.key,
                source_directories,
                source_directory_limit,
                lambda n: f'-{n}',
            )

            try:
                source.full_clean()
            except ValidationError as e:
                validation_errors.append(f'Skipped {source.key}: {e}')
                continue

            source.save()
            source_directories.add(source.directory)
            source_keys.add(source.key)
            source_names.add(source.name)
            self.stderr.write(f'Added a new source: {source.name}')

        if validation_errors:
            errors_str = '\n'.join(validation_errors)
            self.stderr.write(self.style.WARNING(
                f'Some subscriptions were skipped:\n{errors_str}'
            ))  # fmt: skip

        self.stderr.write('Done')
