import json
import urllib.request
from django.core.management.base import BaseCommand, CommandError
from common.json_encoder import JSONEncoder
from sync.choices import Val, YouTube_SourceType # noqa
from sync.models import Source


class Command(BaseCommand):
    help = 'Adds sources for any new subscription information'

    def add_arguments(self, parser):
        parser.add_argument('url', type=str)

    def handle(self, *args, **options):
        url = options['url']
        existing_sources = set()
        for source in Source.objects.all().only('uuid', 'key'):
            existing_sources.add(source.key)
        self.stderr.write(f'Showing information for URL: {url}')
        info = dict()
        try:
            request = urllib.request.Request(url)
            with urllib.request.urlopen(request) as response:
                info = json.loads(response.read().decode())
        except urllib.error.HTTPError as e:
            raise CommandError(f'Failed to fetch subscriptions: {e}') from e
        subscriptions = info.get('subscriptions', [])
        keys = ('channelId', 'resourceId', 'title',)
        sources = [
            {
                k:v for k,v in s.get('snippet', {}).items() \
                if k in keys
            } for s in subscriptions \
            if s.get('snippet', {}).get(keys[1], {}).get(keys[0]) not in existing_sources
        ]
        d = json.dumps(sources, indent=4, sort_keys=True, cls=JSONEncoder)
        self.stdout.write(d)
        source_objs = [
            Source(key=s[keys[1]][keys[0]], name=s[keys[2]]) for s in sources
        ]
        names = set(Source.objects.values_list('name', flat=True))
        directories = set(Source.objects.values_list('directory', flat=True))
        for source in source_objs:
            base_name = source.name[:90]
            n = 2
            while source.name in names:
                source.name = f'{base_name} ({n})'
                n += 1
            names.add(source.name)
            source.source_type = YouTube_SourceType.CHANNEL_ID
            source.copy_channel_images = True
            base_dir = (source.slugname or source.key)[:90]
            directory = base_dir
            n = 2
            while directory in directories:
                directory = f'{base_dir}-{n}'
                n += 1
            source.directory = directory
            directories.add(directory)
            source.embed_thumbnail = True
            source.enable_sponsorblock = False
            source.prefer_60fps = False
            source.write_json = True
            source.write_subtitles = True
            source.save()
            self.stderr.write(f'Added a new source: {source.name}')
        self.stderr.write('Done')
