import logging

from django.test import TestCase
from django_huey import DJANGO_HUEY, get_queue

from sync.choices import (
    Fallback,
    IndexSchedule,
    SourceResolution,
    Val,
    YouTube_AudioCodec,
    YouTube_SourceType,
    YouTube_VideoCodec,
)
from sync.models import Metadata, Source
from sync.tasks import save_db_batch


class SaveDbBatchTests(TestCase):
    TOTAL_RECORDS = 256

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        for qn in DJANGO_HUEY.get('queues', dict()):
            q = get_queue(qn)
            q.immediate_use_memory = True
            q.immediate = False

    def setUp(self):
        logging.disable(logging.CRITICAL)
        self.source = Source.objects.create(
            source_type=Val(YouTube_SourceType.CHANNEL),
            key='testkey',
            name='testname',
            directory='testdirectory',
            index_schedule=Val(IndexSchedule.NEVER),
            source_resolution=Val(SourceResolution.VIDEO_1080P),
            source_vcodec=Val(YouTube_VideoCodec.VP9),
            source_acodec=Val(YouTube_AudioCodec.OPUS),
            fallback=Val(Fallback.FAIL),
        )

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def _create_records(self):
        return [
            Metadata.objects.create(
                source=self.source,
                key=f'video_{i:04d}',
                site='Youtube',
                value={'title': f'Video {i}'},
            )
            for i in range(self.TOTAL_RECORDS)
        ]

    def test_save_db_batch_with_deleted_records(self):
        # 0, 30, 60, 90, 120, 150, 180, 210, 240, 256
        delete_counts = [*range(0, self.TOTAL_RECORDS, 30), self.TOTAL_RECORDS]

        for num_deleted in delete_counts:
            with self.subTest(num_deleted=num_deleted):
                Metadata.objects.filter(source=self.source).delete()
                records = self._create_records()

                if num_deleted:
                    deleted_pks = [obj.pk for obj in records[:num_deleted]]
                    Metadata.objects.filter(pk__in=deleted_pks).delete()

                for obj in records:
                    obj.site = 'UpdatedSite'

                batch = list(records)
                num_saved = save_db_batch(Metadata.objects, batch, ('site',))

                expected_saved = self.TOTAL_RECORDS - num_deleted
                self.assertEqual(num_saved, expected_saved)
                self.assertEqual(len(batch), 0)
                self.assertEqual(
                    Metadata.objects.filter(
                        source=self.source,
                        site='UpdatedSite',
                    ).count(),
                    expected_saved,
                )
