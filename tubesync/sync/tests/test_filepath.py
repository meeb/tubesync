import json
import logging
import re
from io import BytesIO, StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from django.conf import settings
from django.core.management import call_command, CommandError
from django.template.loader import get_template
from django.test import TestCase
from django.utils import timezone
from common.utils import truncate_filename
from sync.models import Source, Media
from sync.choices import (
    Val, Fallback, SourceResolution,
    YouTube_AudioCodec, YouTube_VideoCodec,
    YouTube_SourceType,
)  # fmt: skip

from .fixtures import all_test_metadata

# temporary for compatibility with old testing code
metadata = all_test_metadata['boring']


class FilepathTestCase(TestCase):
    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)
        # Add a test source
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='testkey',
            name='testname',
            directory='testdirectory',
            media_format=settings.MEDIA_FORMATSTR_DEFAULT,
            index_schedule=3600,
            delete_old_media=False,
            days_to_keep=14,
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False,
            prefer_hdr=False,
            fallback=Val(Fallback.FAIL),
        )
        # Add some test media
        self.media = Media.objects.create(
            key='mediakey',
            source=self.source,
            metadata=metadata,
        )

    def test_source_media_format(self):
        # Check media format validation is working
        # Empty
        self.source.media_format = ''
        self.assertEqual(self.source.get_example_media_format(), '')
        # Invalid, bad key
        self.source.media_format = '{test}'
        self.assertEqual(self.source.get_example_media_format(), '')
        # Invalid, extra brackets
        self.source.media_format = '{key}}'
        self.assertEqual(self.source.get_example_media_format(), '')
        # Invalid, not a string
        self.source.media_format = 1
        self.assertEqual(self.source.get_example_media_format(), '')
        # fmt: off
        # Check all expected keys validate
        self.source.media_format = 'test-{yyyymmdd}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%Y%m%d'))
        self.source.media_format = 'test-{yyyy_mm_dd}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%Y-%m-%d'))
        self.source.media_format = 'test-{yyyy_0mm_dd}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%Y-0%m-%d'))
        self.source.media_format = 'test-{yyyy}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%Y'))
        self.source.media_format = 'test-{mm}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%m'))
        self.source.media_format = 'test-{dd}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + timezone.now().strftime('%d'))
        self.source.media_format = 'test-{source}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.slugname)
        self.source.media_format = 'test-{source_full}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.name)
        self.source.media_format = 'test-{title}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-some-media-title-name')
        self.source.media_format = 'test-{title_full}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-Some Media Title Name')
        self.source.media_format = 'test-{key}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-SoMeUnIqUiD')
        self.source.media_format = 'test-{format}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-1080p-vp9-opus')
        self.source.media_format = 'test-{playlist_title}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-Some Playlist Title')
        self.source.media_format = 'test-{ext}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.extension)
        self.source.media_format = 'test-{resolution}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.source_resolution)
        self.source.media_format = 'test-{height}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-720')
        self.source.media_format = 'test-{width}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-1280')
        self.source.media_format = 'test-{vcodec}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.source_vcodec.lower())
        self.source.media_format = 'test-{acodec}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-' + self.source.source_acodec.lower())
        self.source.media_format = 'test-{fps}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-24')
        self.source.media_format = 'test-{hdr}'
        self.assertEqual(self.source.get_example_media_format(),
                         'test-hdr')
        # fmt: on

    def test_documented_media_format_variables(self):
        # The "Available media name variables" table shown on the source
        # add/update pages must list exactly the variables that the media
        # format validation accepts and that real media fill in.
        template = get_template('sync/_mediaformatvars.html')
        documented = re.findall(r'<td>\{(\w+)\}</td>', template.template.source)
        self.assertEqual(len(documented), len(set(documented)))
        example_dict = self.source.example_media_format_dict
        self.assertEqual(set(documented), set(example_dict))
        self.assertEqual(set(documented), set(self.media.format_dict))
        for name in documented:
            with self.subTest(name=name):
                self.source.media_format = f'test-{{{name}}}'
                self.assertEqual(
                    self.source.get_example_media_format(), f'test-{example_dict[name]}'
                )

    def test_media_filename(self):
        # Check child directories work
        self.source.media_format = '{yyyy}/{key}.{ext}'
        self.assertEqual(
            self.media.directory_path,
            self.source.directory_path / '2017',
        )
        self.assertEqual(self.media.filename, '2017/mediakey.mkv')
        self.source.media_format = '{yyyy}/{yyyy_mm_dd}/{key}.{ext}'
        self.assertEqual(
            self.media.directory_path,
            self.source.directory_path / '2017/2017-09-11',
        )
        self.assertEqual(self.media.filename, '2017/2017-09-11/mediakey.mkv')
        # Check media specific media format keys work
        test_media = Media.objects.create(
            key='test',
            source=self.source,
            metadata=metadata,
            downloaded=True,
            download_date=timezone.now(),
            downloaded_format='720p',
            downloaded_height=720,
            downloaded_width=1280,
            downloaded_audio_codec='opus',
            downloaded_video_codec='vp9',
            downloaded_container='mkv',
            downloaded_fps=30,
            downloaded_hdr=True,
            downloaded_filesize=12345,
        )
        # Bypass media-file-exists on-save signal
        test_media.downloaded = True
        self.source.media_format = (
            '{title}_{key}_{resolution}-{height}x{width}-'
            '{acodec}-{vcodec}-{fps}fps-{hdr}.{ext}'
        )
        self.assertEqual(
            test_media.filename,
            'no-fancy-stuff-title_test_720p-720x1280-opus-vp9-30fps-hdr.mkv',
        )

    def test_media_filename_without_downloaded_fps(self):
        downloaded_media = Media.objects.create(
            key='nofps',
            source=self.source,
            metadata=metadata,
            downloaded=True,
            download_date=timezone.now(),
            downloaded_format='720p',
            downloaded_height=720,
            downloaded_width=1280,
            downloaded_audio_codec='opus',
            downloaded_video_codec='vp9',
            downloaded_container='mkv',
            downloaded_fps=None,
            downloaded_hdr=False,
            downloaded_filesize=12345,
        )
        for downloaded_fps in (None, 0):
            with self.subTest(downloaded_fps=downloaded_fps):
                downloaded_media.downloaded_fps = downloaded_fps
                self.assertEqual(downloaded_media.format_dict['fps'], '')
                self.assertEqual(
                    downloaded_media.format_dict['format'],
                    '720p-vp9-opus',
                )

    def test_media_filename_cleans_uploader_and_playlist_title(self):
        slash_metadata = json.loads(metadata)
        slash_metadata['uploader'] = 'AC/DC'
        slash_metadata['playlist_title'] = 'Live 24/7'
        slash_media = Media.objects.create(
            key='slashkey',
            source=self.source,
            metadata=json.dumps(slash_metadata),
        )
        self.source.media_format = '{uploader}_{playlist_title}_{key}.{ext}'
        self.assertEqual(slash_media.filename, 'ACDC_Live 247_slashkey.mkv')

    def test_source_slugname(self):
        cases = (
            ('Test_Name & Some+Thing!', 'test-name-and-someandthing'),
            ('Выполняем задание', 'выполняем-задание'),
            ('東京 チャンネル', '東京-チャンネル'),
            ('Я' * 81, 'я' * 80),
        )
        for name, expected in cases:
            with self.subTest(name=name):
                self.source.name = name
                self.assertEqual(self.source.slugname, expected)

    def test_media_filename_keeps_cyrillic_source_and_title(self):
        # Neither name may be stripped from the default format (issue #237)
        self.source.name = 'Мой канал'
        cyrillic_metadata = json.loads(metadata)
        cyrillic_metadata['title'] = 'Выполняем задание на Python | PDF в MP3'
        cyrillic_media = Media.objects.create(
            key='cyrillickey',
            source=self.source,
            metadata=json.dumps(cyrillic_metadata),
        )
        self.assertIn(
            '_мой-канал_выполняем-задание-на-python-pdf-в-mp3_cyrillickey_',
            cyrillic_media.filename,
        )

    def test_add_subscriptions_with_cyrillic_names(self):
        # The command uses the slug as the directory, which must be unique
        names = ('Первый канал', 'Второй канал')
        response = json.dumps({'subscriptions': [
            {'snippet': {'title': name, 'resourceId': {'channelId': f'UC{n}'}}}
            for n, name in enumerate(names)
        ]}).encode()  # fmt: skip
        with patch('urllib.request.urlopen', return_value=BytesIO(response)):
            call_command(
                'youtube-add-subscriptions',
                'https://example.com/subscriptions.json',
                stdout=StringIO(),
                stderr=StringIO(),
            )
        directories = Source.objects.filter(name__in=names).values_list('directory', flat=True)  # fmt: skip
        self.assertCountEqual(directories, ('первый-канал', 'второй-канал'))

    def test_add_subscriptions_deduplicates_names_and_directories(self):
        existing = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='existingkey',
            name='Existing',
            directory='foo-and-bar',
        )
        titles = ('Foo & Bar', 'Foo and Bar', 'Foo and Bar', '🎬')
        response = json.dumps({'subscriptions': [
            {'snippet': {'title': title, 'resourceId': {'channelId': f'UCsub{n}'}}}
            for n, title in enumerate(titles)
        ]}).encode()  # fmt: skip
        with patch('urllib.request.urlopen', return_value=BytesIO(response)):
            call_command(
                'youtube-add-subscriptions',
                'https://example.com/subscriptions.json',
                stdout=StringIO(),
                stderr=StringIO(),
            )
        subs = Source.objects.exclude(pk__in=(self.source.pk, existing.pk))
        self.assertEqual(subs.count(), len(titles))
        directories = list(subs.values_list('directory', flat=True))
        self.assertTrue(all(directories))
        self.assertEqual(len(set(directories)), len(titles))
        self.assertNotIn('foo-and-bar', directories)
        names = list(subs.values_list('name', flat=True))
        self.assertEqual(len(set(names)), len(names))

    def test_add_subscriptions_http_error(self):
        error = HTTPError('https://example.com', 500, 'Server Error', {}, None)
        with (
            patch('urllib.request.urlopen', side_effect=error),
            self.assertRaises(CommandError),
        ):
            call_command(
                'youtube-add-subscriptions',
                'https://example.com/subscriptions.json',
                stdout=StringIO(),
                stderr=StringIO(),
            )
        self.assertFalse(Source.objects.exclude(pk=self.source.pk).exists())

    def test_media_filename_truncates_to_filesystem_byte_limit(self):
        # Filesystems limit each name component to 255 bytes (issue #522).
        # Multi-byte titles reach that with far fewer characters, and the
        # download then fails with '[Errno 36] File name too long'.
        long_metadata = json.loads(metadata)
        long_metadata['title'] = '耳' * 120  # 3 bytes per char = 360 bytes
        long_title_media = Media.objects.create(
            key='longkey',
            source=self.source,
            metadata=json.dumps(long_metadata),
        )
        self.source.media_format = '{yyyy}/{title_full}_{key}.{ext}'
        filename = long_title_media.filename
        directory, _, name = filename.rpartition('/')
        # Directories from the format string survive untouched
        self.assertEqual('2017', directory)
        # The name component fits in the byte budget...
        self.assertLessEqual(len(name.encode('utf-8')), 216)
        # ... keeps its extension and key suffix material intact ...
        self.assertTrue(name.endswith('_longkey.mkv'))
        # ... and was not cut mid multi-byte character (encodes cleanly)
        name.encode('utf-8').decode('utf-8')

    def test_media_filename_unchanged_when_within_limit(self):
        self.source.media_format = '{yyyy}/{key}.{ext}'
        self.assertEqual(self.media.filename, '2017/mediakey.mkv')

    def test_truncate_filename_bytes_encoding_edge_cases(self):
        # Bytes known to cause encoding/decoding trouble must never produce
        # an invalid or over-budget name: the cut points land inside
        # multi-byte sequences on purpose here.

        cases = [
            # 4-byte astral plane (emoji): cut lands mid-sequence
            '🍣' * 100 + '_key.mkv',
            # combining characters (é as e + U+0301)
            ('e\u0301' * 150) + '_key.mkv',
            # zero-width joiner sequences (family emoji)
            ('👨\u200d👩\u200d👧\u200d👦' * 30) + '_key.mkv',
            # mixed 1-byte/3-byte at every boundary parity
            ('a耳' * 120) + '_key.mkv',
            # right-to-left text
            ('שלום' * 60) + '_key.mkv',
            # no extension at all
            '⽕' * 200,
            # dotfile-style name (suffix is empty for PurePosixPath)
            '.' + ('h' * 300),
            # very long "extension" exceeding the whole budget
            'name.' + ('x' * 300),
        ]
        for original in cases:
            with self.subTest(original=original[:24]):
                result = truncate_filename(original, max_bytes=208)
                # fits the byte budget
                self.assertLessEqual(len(result.encode('utf-8')), 208)
                # still valid UTF-8 round-trip (no partial sequences kept)
                self.assertEqual(
                    result,
                    result.encode('utf-8').decode('utf-8'),
                )
                # never empty
                self.assertTrue(result)

    def test_truncate_filename_bytes_long_extension_boundary(self):
        # An extension just under the byte budget leaves little or no room
        # for the stem; the result must still fit the byte budget.
        for ext_len in (199, 200, 201, 202, 203, 205, 207):
            original = ('a' * 50) + '.' + ('e' * ext_len)
            with self.subTest(ext_len=ext_len):
                result = truncate_filename(original, max_bytes=208)
                # fits the byte budget
                self.assertLessEqual(len(result.encode('utf-8')), 208)
                # still valid UTF-8 round-trip (no partial sequences kept)
                self.assertEqual(
                    result,
                    result.encode('utf-8').decode('utf-8'),
                )
                # never empty
                self.assertTrue(result)

    def test_truncate_filename_bytes_rejects_non_str(self):

        for bad in (None, 42, b'bytes.mkv', Path('p.mkv')):
            # ruff: ignore[SIM117]
            with self.subTest(bad=bad):
                with self.assertRaises(TypeError):
                    truncate_filename(bad)

    def test_directory_prefix(self):
        # Confirm the setting exists and is valid
        self.assertTrue(hasattr(settings, 'SOURCE_DOWNLOAD_DIRECTORY_PREFIX'))
        self.assertTrue(isinstance(settings.SOURCE_DOWNLOAD_DIRECTORY_PREFIX, bool))
        # Test the default behavior for "True", forced "audio" or "video" parent directories for sources
        with self.settings(SOURCE_DOWNLOAD_DIRECTORY_PREFIX=True):
            self.source.source_resolution = Val(SourceResolution.AUDIO)
            test_audio_prefix_path = Path(self.source.directory_path)
            self.assertEqual(test_audio_prefix_path.parts[-2], 'audio')
            self.assertEqual(test_audio_prefix_path.parts[-1], 'testdirectory')
            self.source.source_resolution = Val(SourceResolution.VIDEO_1080P)
            test_video_prefix_path = Path(self.source.directory_path)
            self.assertEqual(test_video_prefix_path.parts[-2], 'video')
            self.assertEqual(test_video_prefix_path.parts[-1], 'testdirectory')
        # Test the default behavior for "False", no parent directories for sources
        with self.settings(SOURCE_DOWNLOAD_DIRECTORY_PREFIX=False):
            test_no_prefix_path = Path(self.source.directory_path)
            self.assertEqual(test_no_prefix_path.parts[-1], 'testdirectory')

    def test_resolution_token_prefers_height_over_format_note(self):
        self.source.media_format = '{resolution}.{ext}'

        def create_media(key, metadata_key, downloaded_fields=None):
            downloaded_fields = downloaded_fields or dict()
            media = Media(key=key, source=self.source, **downloaded_fields)
            metadata_dict = media.metadata_loads(all_test_metadata[metadata_key])
            media.metadata = media.metadata_dumps(metadata_dict)
            media.save()
            return media

        media_50fps = create_media('test50fps', 'issue499_1080p50')
        self.assertEqual(media_50fps.format_dict['resolution'], '1080p')
        self.assertEqual(media_50fps.filename, '1080p.mkv')

        media_premium = create_media('testpremium', 'issue499_premium')
        self.assertEqual(media_premium.format_dict['resolution'], '1080p')
        self.assertEqual(media_premium.filename, '1080p.mkv')

        downloaded_premium = create_media(
            'downloadedpremium',
            'issue499_premium',
            downloaded_fields=dict(
                downloaded=True,
                download_date=timezone.now(),
                downloaded_format='PREMIUM',
                downloaded_height=1080,
                downloaded_width=1920,
                downloaded_audio_codec='opus',
                downloaded_video_codec='vp9',
                downloaded_container='mkv',
                downloaded_fps=50,
                downloaded_hdr=False,
                downloaded_filesize=123,
            ),
        )
        self.assertEqual(downloaded_premium.format_dict['resolution'], '1080p')
        self.assertEqual(downloaded_premium.filename, '1080p.mkv')

        self.source.source_resolution = Val(SourceResolution.AUDIO)
        downloaded_audio = create_media(
            'downloadedaudio',
            'issue499_1080p50',
            downloaded_fields=dict(
                downloaded=True,
                download_date=timezone.now(),
                downloaded_format=Val(SourceResolution.AUDIO),
                downloaded_width=1920,
                downloaded_audio_codec='OPUS',
                downloaded_video_codec='vp9',
                downloaded_container='ogg',
                downloaded_fps=50,
                downloaded_hdr=False,
                downloaded_filesize=123,
            ),
        )
        self.assertEqual(downloaded_audio.downloaded, True)
        self.assertEqual(downloaded_audio.downloaded_width, 1920)
        self.assertEqual(downloaded_audio.format_dict['ext'], 'ogg')
        self.assertEqual(downloaded_audio.format_dict['resolution'], 'audio')
        self.assertEqual(downloaded_audio.format_dict['height'], '0')
        self.assertEqual(downloaded_audio.format_dict['width'], '0')
        downloaded_audio.downloaded_height = 1080
        self.assertEqual(downloaded_audio.downloaded_height, 1080)
        self.assertEqual(downloaded_audio.format_dict['resolution'], 'audio')
        self.assertEqual(downloaded_audio.format_dict['height'], '0')
        self.source.source_resolution = Val(SourceResolution.VIDEO_1080P)
