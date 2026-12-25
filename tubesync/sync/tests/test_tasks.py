import logging
from datetime import timedelta
from unittest.mock import patch
from django.test import TestCase
from django.utils import timezone
from huey.exceptions import CancelExecution
from sync.choices import (
    Val, Fallback, SourceResolution,
    YouTube_SourceType, YouTube_VideoCodec, YouTube_AudioCodec,
)
from sync.models import Source, Media
from sync.tasks import (
    cleanup_old_media,
    upgrade_media,
)
from .fixtures import all_test_metadata


class TasksTestCase(TestCase):

    def setUp(self):
        # Disable general logging for test case
        logging.disable(logging.CRITICAL)

    def test_delete_old_media(self):
        src1 = Source.objects.create(key='aaa', name='aaa', directory='/tmp/a', delete_old_media=False, days_to_keep=14)
        src2 = Source.objects.create(key='bbb', name='bbb', directory='/tmp/b', delete_old_media=True, days_to_keep=14)

        now = timezone.now()

        m11 = Media.objects.create(source=src1, downloaded=True, key='a11', download_date=now - timedelta(days=5)) # noqa: F841
        m12 = Media.objects.create(source=src1, downloaded=True, key='a12', download_date=now - timedelta(days=25)) # noqa: F841
        m13 = Media.objects.create(source=src1, downloaded=False, key='a13') # noqa: F841

        m21 = Media.objects.create(source=src2, downloaded=True, key='a21', download_date=now - timedelta(days=5)) # noqa: F841
        m22 = Media.objects.create(source=src2, downloaded=True, key='a22', download_date=now - timedelta(days=25))
        m23 = Media.objects.create(source=src2, downloaded=False, key='a23') # noqa: F841
        self.assertEqual(src1.media_source.all().count(), 3)

        self.assertEqual(src2.media_source.all().count(), 3)

        cleanup_old_media.call_local(durable=False)

        self.assertEqual(src1.media_source.all().count(), 3)
        self.assertEqual(src2.media_source.all().count(), 3)
        self.assertEqual(Media.objects.filter(pk=m22.pk).exists(), False)
        self.assertEqual(Media.objects.filter(source=src2, key=m22.key, skip=True).exists(), True)

    def _make_video_source(self):
        return Source.objects.create(
            key='upsrc', name='upsrc', directory='upsrc',
            source_type=Val(YouTube_SourceType.CHANNEL),
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            prefer_60fps=False, prefer_hdr=False, fallback=Val(Fallback.FAIL),
        )

    def test_upgrade_media_from_720p_to_1080p(self):
        source = self._make_video_source()
        media = Media.objects.create(
            key='up720', source=source, metadata=all_test_metadata['boring'],
            downloaded=True, downloaded_height=720, downloaded_format='720p',
            downloaded_video_codec='VP9', downloaded_audio_codec='OPUS',
        )
        with patch('sync.tasks.download_media_file.call_local') as download_mock:
            upgrade_media.call_local(str(media.pk))
        download_mock.assert_called_once_with(str(media.pk), override=True)

    def test_upgrade_media_skips_when_downloaded_is_better(self):
        source = self._make_video_source()
        media = Media.objects.create(
            key='up2160', source=source, metadata=all_test_metadata['boring'],
            downloaded=True, downloaded_height=2160, downloaded_format='2160p',
            downloaded_video_codec='VP9', downloaded_audio_codec='OPUS',
        )
        with (
            patch('sync.tasks.download_media_file.call_local') as download_mock,
            self.assertRaises(CancelExecution),
        ):
            upgrade_media.call_local(str(media.pk))
        download_mock.assert_not_called()

    def test_upgrade_media_skips_audio_download(self):
        source = self._make_video_source()
        source.source_resolution = Val(SourceResolution.AUDIO)
        source.save()
        media = Media.objects.create(
            key='upaudio', source=source, metadata=all_test_metadata['boring'],
            downloaded=True, downloaded_height=None,
            downloaded_format=Val(SourceResolution.AUDIO), downloaded_audio_codec='OPUS',
        )
        with (
            patch('sync.tasks.download_media_file.call_local') as download_mock,
            self.assertRaises(CancelExecution),
        ):
            upgrade_media.call_local(str(media.pk))
        download_mock.assert_not_called()
