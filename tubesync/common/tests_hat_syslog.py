import json
import os
import tempfile

from io import StringIO
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from common.hat_syslog import (
    ARCHIVE_POLICY_FILENAME,
    ArchivePolicy,
    find_archive_files,
    get_archive_policy_file,
    prune_archive_files,
    read_archive_policy,
    write_archive_policy,
)
from common.models import HatSyslogArchivePolicy
from common.tasks import prune_hat_syslog_archives


class HatSyslogArchivePolicyFileTestCase(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hat_dir = Path(self.tmp.name) / 'hat'
        self.hat_dir.mkdir()
        self.settings_override = override_settings(HAT_SYSLOG_DIR=self.hat_dir)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

    def _make_archive(self, index: int, mtime: int | None = None) -> Path:
        path = self.hat_dir / f'syslog.db.{index}'
        path.write_bytes(f'archive {index}'.encode())
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        return path

    def test_policy_file_roundtrip(self):
        self.assertIsNone(read_archive_policy())
        policy = ArchivePolicy(archive_enabled=False, keep_archives=2)
        write_archive_policy(policy)
        policy_file = get_archive_policy_file()
        self.assertEqual(policy_file, self.hat_dir / ARCHIVE_POLICY_FILENAME)
        self.assertEqual(read_archive_policy(), policy)
        self.assertEqual(
            json.loads(policy_file.read_text()),
            {'archive_enabled': False, 'keep_archives': 2},
        )

    def test_invalid_policy_file_is_rejected(self):
        policy_file = get_archive_policy_file()
        policy_file.write_text('[]')
        with self.assertRaises(TypeError):
            read_archive_policy()
        policy_file.write_text(json.dumps({'archive_enabled': 'yes'}))
        with self.assertRaises(TypeError):
            read_archive_policy()
        policy_file.write_text(json.dumps({'keep_archives': -1}))
        with self.assertRaises(ValueError):
            read_archive_policy()

    def test_find_archives_sorts_newest_by_mtime_and_ignores_other_files(self):
        old_high_index = self._make_archive(2, mtime=1000)
        new_low_index = self._make_archive(1, mtime=2000)
        (self.hat_dir / 'syslog.db').write_text('not an archive')
        (self.hat_dir / 'syslog.db.1-journal').write_text('sidecar')
        (self.hat_dir / 'syslog.db.0.new').write_text('temporary')
        self.assertEqual(
            find_archive_files(self.hat_dir),
            [new_low_index, old_high_index],
        )

    def test_prune_keeps_newest_archives_by_mtime(self):
        oldest = self._make_archive(1, mtime=1000)
        middle = self._make_archive(3, mtime=2000)
        newest = self._make_archive(2, mtime=3000)
        deleted = prune_archive_files(1, self.hat_dir)
        self.assertEqual(deleted, [middle, oldest])
        self.assertEqual(find_archive_files(self.hat_dir), [newest])

    def test_prune_keep_zero_deletes_all_archives(self):
        archives = [self._make_archive(i) for i in range(1, 4)]
        self.assertEqual(prune_archive_files(0, self.hat_dir), list(reversed(archives)))
        self.assertEqual(find_archive_files(self.hat_dir), [])

    def test_prune_rejects_negative_keep(self):
        with self.assertRaises(ValueError):
            prune_archive_files(-1, self.hat_dir)

    def test_policy_model_writes_and_deletes_policy_file(self):
        policy = HatSyslogArchivePolicy.objects.create(
            archive_enabled=False,
            keep_archives=4,
        )
        self.assertEqual(policy.pk, 1)
        self.assertEqual(
            read_archive_policy(),
            ArchivePolicy(archive_enabled=False, keep_archives=4),
        )
        policy.keep_archives = None
        policy.save()
        self.assertEqual(
            read_archive_policy(),
            ArchivePolicy(archive_enabled=False, keep_archives=None),
        )
        policy.delete()
        self.assertFalse(get_archive_policy_file().exists())

    def test_admin_saves_policy_file(self):
        user = get_user_model().objects.create_superuser(
            username='admin', email='admin@example.com', password='password'
        )
        self.client.force_login(user)
        response = self.client.get('/admin/common/hatsyslogarchivepolicy/add/')
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            '/admin/common/hatsyslogarchivepolicy/add/',
            {'archive_enabled': '', 'keep_archives': '7'},
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            read_archive_policy(),
            ArchivePolicy(archive_enabled=False, keep_archives=7),
        )
        response = self.client.get('/admin/common/hatsyslogarchivepolicy/add/')
        self.assertEqual(response.status_code, 403)

        policy = HatSyslogArchivePolicy.objects.get()
        response = self.client.post(
            '/admin/common/hatsyslogarchivepolicy/',
            {
                'action': 'delete_selected',
                '_selected_action': [str(policy.pk)],
                'post': 'yes',
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(HatSyslogArchivePolicy.objects.exists())
        self.assertFalse(get_archive_policy_file().exists())

    def test_admin_denies_staff_without_add_or_delete_permission(self):
        user = get_user_model().objects.create_user(
            username='staff', email='staff@example.com', password='password'
        )
        user.is_staff = True
        user.save()
        user.user_permissions.add(
            Permission.objects.get(codename='view_hatsyslogarchivepolicy')
        )
        self.client.force_login(user)

        response = self.client.get('/admin/common/hatsyslogarchivepolicy/add/')
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            '/admin/common/hatsyslogarchivepolicy/add/',
            {'archive_enabled': 'on', 'keep_archives': '7'},
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(HatSyslogArchivePolicy.objects.exists())
        self.assertFalse(get_archive_policy_file().exists())

        policy = HatSyslogArchivePolicy.objects.create(
            archive_enabled=False, keep_archives=2
        )
        response = self.client.get(
            f'/admin/common/hatsyslogarchivepolicy/{policy.pk}/delete/'
        )
        self.assertEqual(response.status_code, 403)
        response = self.client.post(
            '/admin/common/hatsyslogarchivepolicy/',
            {
                'action': 'delete_selected',
                '_selected_action': [str(policy.pk)],
                'post': 'yes',
            },
        )
        self.assertTrue(HatSyslogArchivePolicy.objects.filter(pk=policy.pk).exists())
        self.assertTrue(get_archive_policy_file().exists())

    def test_queryset_delete_removes_policy_file(self):
        HatSyslogArchivePolicy.objects.create(archive_enabled=False, keep_archives=2)
        self.assertTrue(get_archive_policy_file().exists())
        HatSyslogArchivePolicy.objects.all().delete()
        self.assertFalse(get_archive_policy_file().exists())

    def test_command_prunes_using_policy_file(self):
        archives = [
            self._make_archive(1, mtime=1000),
            self._make_archive(2, mtime=2000),
            self._make_archive(3, mtime=3000),
        ]
        write_archive_policy(ArchivePolicy(archive_enabled=True, keep_archives=2))
        stdout = StringIO()
        call_command('prune_hat_syslog', stdout=stdout)
        self.assertEqual(find_archive_files(self.hat_dir), [archives[2], archives[1]])
        self.assertIn(
            'Deleted 1 hat-syslog archive(s); kept newest 2.', stdout.getvalue()
        )

    def test_command_does_nothing_without_policy_file(self):
        archive = self._make_archive(1)
        stdout = StringIO()
        call_command('prune_hat_syslog', stdout=stdout)
        self.assertTrue(archive.exists())
        self.assertIn('No hat-syslog archive policy file found', stdout.getvalue())

    def test_command_keep_option_overrides_policy_file(self):
        archives = [self._make_archive(1), self._make_archive(2)]
        write_archive_policy(ArchivePolicy(keep_archives=None))
        call_command('prune_hat_syslog', '--keep', '1', stdout=StringIO())
        self.assertEqual(find_archive_files(self.hat_dir), [archives[1]])

    def test_command_rejects_invalid_policy_file(self):
        get_archive_policy_file().write_text('{')
        with self.assertRaises(CommandError):
            call_command('prune_hat_syslog', stdout=StringIO())

    def test_periodic_task_does_nothing_without_policy_file(self):
        archives = [self._make_archive(1), self._make_archive(2)]
        prune_hat_syslog_archives.call_local()
        self.assertEqual(find_archive_files(self.hat_dir), list(reversed(archives)))

    def test_periodic_task_prunes_when_policy_file_exists(self):
        archives = [
            self._make_archive(1, mtime=1000),
            self._make_archive(2, mtime=2000),
            self._make_archive(3, mtime=3000),
        ]
        write_archive_policy(ArchivePolicy(keep_archives=1))
        prune_hat_syslog_archives.call_local()
        self.assertEqual(find_archive_files(self.hat_dir), [archives[2]])
