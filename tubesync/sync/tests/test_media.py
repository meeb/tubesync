import json
import logging

from datetime import datetime
from xml.etree import ElementTree

from django.conf import settings
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from common.utils import mkdir_p
from sync.choices import (
    Val, Fallback, SourceResolution,
    YouTube_AudioCodec, YouTube_VideoCodec,
    YouTube_SourceType,
)
from sync.filtering import filter_media
from sync.models import Source, Media
from sync.utils import delete_file, write_text_file

from .fixtures import all_test_metadata

metadata = all_test_metadata['boring']


class MediaTestCase(TestCase):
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
            fallback=Val(Fallback.FAIL)
        )
        # Add some test media
        self.media = Media.objects.create(
            key='mediakey',
            source=self.source,
            metadata=metadata,
        )
        # Fix a created datetime for predictable testing
        self.media.created = datetime(year=2020, month=1, day=1, hour=1,
                                      minute=1, second=1, tzinfo=timezone.UTC)

    def test_nfo(self):
        expected_tree = ElementTree.fromstring(all_test_metadata['expected_nfo'])
        nfo_tree = ElementTree.fromstring(self.media.nfoxml)
        # Check each node with attribs in expected_tree is present in test_nfo
        for expected_node in expected_tree:
            # Ignore checking <genre>, only tag we may have multiple of
            if expected_node.tag == 'genre':
                continue
            # Find the same node in the NFO XML tree
            nfo_node = nfo_tree.find(expected_node.tag)
            self.assertEqual(expected_node.attrib, nfo_node.attrib)
            self.assertEqual(expected_node.tag, nfo_node.tag)
            self.assertEqual(expected_node.text, nfo_node.text)

    def test_nfo_runtime_is_in_minutes(self):
        for duration, expected in (
            (None, None),
            (0, None),
            (29, None),
            (30, '1'),
            (59, '1'),
            (89, '1'),
            (90, '2'),
            (401.0, '7'),
            (90000, '1500'),
        ):
            with self.subTest(duration=duration):
                self.media.duration = duration
                nfo_tree = ElementTree.fromstring(self.media.nfoxml)
                self.assertEqual(expected, nfo_tree.findtext('runtime'))

    def test_failed_format_removes_stored_formats(self):
        self.media.ingest_metadata({
            'extractor_key': 'Youtube',
            'formats': [{'format_id': '18'}, {'format_id': '22'}],
        })
        self.assertEqual(self.media.new_metadata.format.count(), 2)
        self.media.failed_format('18')
        self.assertEqual(self.media.new_metadata.format.count(), 1)
        self.assertEqual(self.media.formats, [{'format_id': '22'}])
        self.assertEqual(self.media.loaded_metadata['formats_epoch'], 0)

        self.media.save_to_metadata('formats_epoch', 12345)
        self.media.failed_format('22')
        self.assertEqual(self.media.new_metadata.format.count(), 0)
        self.assertEqual(self.media.formats, [])
        self.assertEqual(self.media.loaded_metadata['formats_epoch'], 0)


    def test_metadata_clear_removes_stored_formats(self):
        self.media.ingest_metadata({
            'extractor_key': 'Youtube',
            'id': 'mediakey',
            'formats': [{'format_id': '18'}],
        })
        self.assertEqual(self.media.formats, [{'format_id': '18'}])
        self.media.metadata_clear(save=True)
        self.media.refresh_from_db()
        self.assertIsNone(self.media.metadata)
        self.assertEqual(self.media.formats, [])


class MediaFilterTestCase(TestCase):
    def setUp(self):
        # Disable general logging for test case
        # logging.disable(logging.CRITICAL)
        # Add a test source
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key="testkey",
            name="testname",
            directory="testdirectory",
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
            key="mediakey",
            source=self.source,
            metadata=metadata,
            skip=False,
            published=timezone.make_aware(
                datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
            ),
        )
        # Fix a created datetime for predictable testing
        self.media.created = datetime(
            year=2020, month=1, day=1, hour=1, minute=1, second=1,
            tzinfo=timezone.UTC,
        )

    def test_filter_unpublished_skip(self):
        # Check if unpublished that we skip download it
        self.media.skip = False
        self.media.published = False
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_published_unskip(self):
        # Check if we had previously skipped it, but now it's published, we won't skip it
        self.media.skip = True
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_filter_filter_text_nomatch(self):
        # Check that if we don't match the filter text, we skip
        self.media.source.filter_text = "No fancy stuff"
        self.media.skip = False
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_filter_text_match(self):
        # Check that if we match the filter text, we don't skip
        self.media.source.filter_text = "(?i)No fancy stuff"
        self.media.skip = True
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_filter_filter_text_invert_nomatch(self):
        # Check that if we don't match the filter text, we don't skip
        self.media.source.filter_text = "No fancy stuff"
        self.media.source.filter_text_invert = True
        self.media.skip = True
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_filter_filter_text_invert_match(self):
        # Check that if we match the filter text and do skip
        self.media.source.filter_text = "(?i)No fancy stuff"
        self.media.source.filter_text_invert = True
        self.media.skip = False
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_max_cap_skip(self):
        # Check if it's older than the max_cap, we don't download it (1 second so it will always fail)
        self.media.source.download_cap = 1
        self.media.skip = False
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_max_cap_unskip(self):
        # Make sure it's newer than the cap so we download it, ensure that we are published in the last seconds
        self.media.source.download_cap = 3600
        self.media.skip = True
        self.media.published = timezone.now()
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_filter_below_min(self):
        # Filter videos shorter than the minimum limit
        self.media.skip = False
        self.media.source.filter_seconds_min = True
        self.media.source.filter_seconds = 500
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_above_min(self):
        # Video is longer than the minimum, allow it
        self.media.skip = True
        self.media.source.filter_seconds_min = True
        self.media.source.filter_seconds = 300
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_filter_above_max(self):
        # Filter videos longer than the maximum limit
        self.media.skip = False
        self.media.source.filter_seconds_min = False
        self.media.source.filter_seconds = 300
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertTrue(self.media.skip)

    def test_filter_below_max(self):
        # Video is below the maximum, allow it
        self.media.skip = True
        self.media.source.filter_seconds_min = False
        self.media.source.filter_seconds = 500
        self.media.published = timezone.make_aware(
            datetime(year=2020, month=1, day=1, hour=1, minute=1, second=1)
        )
        changed = filter_media(self.media)
        self.assertTrue(changed)
        self.assertFalse(self.media.skip)

    def test_download_finished_clears_stale_video_fields_for_audio(self):
        filepath = self.media.filepath.parent / 'downloaded-audio.ogg'
        filepath.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(lambda: filepath.unlink(missing_ok=True))
        filepath.write_bytes(b'test-audio')

        self.media.downloaded_format = '1080p'
        self.media.downloaded_height = 1080
        self.media.downloaded_width = 1920
        self.media.downloaded_video_codec = 'vp9'
        self.media.downloaded_fps = 50
        self.media.downloaded_hdr = True

        self.media.download_finished('249', 'ogg', downloaded_filepath=filepath)

        self.assertTrue(self.media.downloaded)
        self.assertEqual(self.media.downloaded_format, Val(SourceResolution.AUDIO))
        self.assertEqual(self.media.downloaded_container, 'ogg')
        self.assertIsNone(self.media.downloaded_height)
        self.assertIsNone(self.media.downloaded_width)
        self.assertIsNone(self.media.downloaded_video_codec)
        self.assertIsNone(self.media.downloaded_fps)
        self.assertFalse(self.media.downloaded_hdr)


class TVShowNFOTestCase(TestCase):
    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL_ID),
            key='UCaaaaaaaaaaaaaaaaaaaaaQ',
            name='Tom & Jerry <Official>',
            directory='tvshow-nfo-directory',
            write_nfo=True,
        )
        self.source.make_directory()
        self.nfo_path = self.source.directory_path / 'tvshow.nfo'
        self.addCleanup(lambda: self.nfo_path.unlink(missing_ok=True))

    def test_tvshow_nfo_escapes_xml_characters(self):
        call_command('create-tvshow-nfo', self.source.key, name=['Q&A', 'Channel'])
        nfo_tree = ElementTree.fromstring(self.nfo_path.read_text())
        self.assertEqual(nfo_tree.find('title').text, 'Tom & Jerry <Official>')
        self.assertEqual(nfo_tree.find('studio').text, 'Q&A Channel')


class ImportExistingMediaTestCase(TestCase):

    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='importkey',
            name='importname',
            directory='importdirectory',
        )
        self.media = Media.objects.create(key='mediakey', source=self.source)
        # Saving media without metadata marks it as skipped
        Media.objects.filter(pk=self.media.pk).update(skip=False)
        mkdir_p(self.source.directory_path)
        self.addCleanup(self.source.directory_path.rmdir)

    def test_import_hdr10_media(self):
        video = self.source.directory_path / 'video [mediakey].mkv'
        video.touch()
        self.addCleanup(video.unlink, missing_ok=True)
        info = dict(id='mediakey', dynamic_range='HDR10')
        info_json_path = video.with_suffix('.info.json')
        write_text_file(info_json_path, json.dumps(info))
        self.addCleanup(info_json_path.unlink, missing_ok=True)
        call_command('import-existing-media')
        self.media.refresh_from_db()
        self.assertTrue(self.media.downloaded)
        self.assertTrue(self.media.downloaded_hdr)
        self.assertIsNone(delete_file(info_json_path))
        self.assertIsNone(delete_file(video))


class OtherMediaFilesTestCase(TestCase):

    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='fileskey',
            name='filesname',
            directory='filesdirectory',
            media_format='{title_full}.{ext}',
            delete_files_on_disk=True,
        )
        self.media = Media.objects.create(key='mediakey', source=self.source)
        mkdir_p(self.source.directory_path)
        self.addCleanup(self.source.directory_path.rmdir)

    def create_files(self, *names):
        for name in names:
            path = self.source.directory_path / name
            path.touch()
            self.addCleanup(path.unlink, missing_ok=True)

    def set_downloaded(self, filename):
        media_file = str(self.source.type_directory_path / filename)
        Media.objects.filter(pk=self.media.pk).update(
            title='Intro', downloaded=True, media_file=media_file,
        )
        self.media.refresh_from_db()

    def file_names(self):
        return sorted(path.name for path in self.source.directory_path.iterdir())

    def create_other_media(self, stem):
        names = (f'{stem}.mkv', f'{stem}.en.vtt', f'{stem}-poster.jpg')
        self.create_files(*names)
        Media.objects.create(
            key='otherkey', source=self.source,
            media_file=str(self.source.type_directory_path / names[0]),
        )
        return names

    def test_rename_keeps_files_of_media_with_dotted_name(self):
        other = self.create_other_media('Part 1.5')
        self.create_files('Part 1.mkv', 'Part 1.en.vtt')
        renamed = ('Intro.mkv', 'Intro.en.vtt')
        for name in (*renamed, 'Intro.5.mkv', 'Intro.5.en.vtt', 'Intro.5-poster.jpg'):
            self.addCleanup((self.source.directory_path / name).unlink, missing_ok=True)
        self.set_downloaded('Part 1.mkv')
        self.media.rename_files()
        self.assertEqual(self.file_names(), sorted((*renamed, *other)))

    def test_delete_keeps_files_of_media_with_dotted_name(self):
        other = self.create_other_media('Part 1.5')
        self.create_files('Part 1.mkv', 'Part 1.en.vtt', 'Part 1.nfo')
        self.set_downloaded('Part 1.mkv')
        self.media.delete()
        self.assertEqual(self.file_names(), sorted(other))

    def test_rename_keeps_files_of_media_with_longer_name(self):
        other = self.create_other_media('Part 10')
        self.create_files('Part 1.mkv', 'Part 1.en.vtt', 'Part 1-poster.jpg')
        renamed = ('Intro.mkv', 'Intro.en.vtt', 'Intro-poster.jpg')
        for name in (*renamed, 'Intro0.mkv', 'Intro0.en.vtt', 'Intro0-poster.jpg'):
            self.addCleanup((self.source.directory_path / name).unlink, missing_ok=True)
        self.set_downloaded('Part 1.mkv')
        self.media.rename_files()
        self.assertEqual(self.file_names(), sorted((*renamed, *other)))

    def test_delete_keeps_files_of_media_with_longer_name(self):
        other = self.create_other_media('Part 10')
        trickplay = self.source.directory_path / 'Part 1.trickplay'
        trickplay.mkdir()
        self.create_files(
            'Part 1.mkv', 'Part 1.nfo', 'Part 1.info.json', 'Part 1.jpg',
            'Part 1.en.vtt', 'Part 1.vtt', 'Part 1-poster.jpg',
            'Part 1-poster.webp', 'Part 1.trickplay/0.jpg',
        )
        self.set_downloaded('Part 1.mkv')
        self.media.delete()
        self.assertEqual(self.file_names(), sorted(other))
