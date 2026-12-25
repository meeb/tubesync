import asyncio
import importlib.util
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from hat.syslog.server import common


PATCH_DIR = (
    Path(__file__).resolve().parents[2]
    / 'patches'
    / 'hat'
    / 'syslog'
    / 'server'
)
PATCH_PATH = PATCH_DIR / 'database.py'
BACKEND_PATCH_PATH = PATCH_DIR / 'backend.py'


def _load_patched_database():
    spec = importlib.util.spec_from_file_location(
        'tubesync_hat_syslog_database_patch', PATCH_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class HatSyslogDatabasePatchTestCase(unittest.TestCase):
    columns = (
        'rowid',
        'entry_timestamp',
        'facility',
        'severity',
        'version',
        'msg_timestamp',
        'hostname',
        'app_name',
        'procid',
        'msgid',
        'data',
        'msg',
    )

    def setUp(self):
        self.db_mod = _load_patched_database()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(lambda: self.conn.close())
        self.conn = self.db_mod._ext_connect(Path(tmp.name) / 'syslog.db', False)

    def _rows(self, start, count, ids=None):
        return [
            (
                ids[i] if ids is not None else start + i,
                1700000000.0 + i,
                16,
                6,
                1,
                1700000000.0,
                'host',
                'app',
                str(i),
                'test',
                '{}',
                f'message {i}',
            )
            for i in range(count)
        ]

    def test_archive_insert_uses_single_transaction(self):
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.db_mod._ext_insert(
            self.conn, self.columns, self._rows(1, 200), True
        )
        commits = [
            sql for sql in statements if sql.strip().upper() == 'COMMIT'
        ]
        self.assertEqual(len(commits), 1)
        self.assertFalse(self.conn.in_transaction)
        count = self.conn.execute('SELECT COUNT(*) FROM log').fetchone()[0]
        self.assertEqual(count, 200)

    def test_failed_archive_insert_rolls_back_all_rows(self):
        self.db_mod._ext_insert(self.conn, self.columns, self._rows(1, 1))
        ids = list(range(100, 150))
        ids[10] = 1
        with self.assertRaises(sqlite3.IntegrityError):
            self.db_mod._ext_insert(
                self.conn, self.columns, self._rows(100, 50, ids=ids), True
            )
        self.assertFalse(self.conn.in_transaction)
        rows = self.conn.execute('SELECT rowid FROM log').fetchall()
        self.assertEqual(rows, [(1,)])

        self.db_mod._ext_insert(
            self.conn, self.columns, self._rows(200, 2), True
        )
        count = self.conn.execute('SELECT COUNT(*) FROM log').fetchone()[0]
        self.assertEqual(count, 3)

    def test_caller_transaction_is_left_open(self):
        self.conn.execute('BEGIN')
        self.db_mod._ext_insert(
            self.conn, self.columns, self._rows(1, 5), True
        )
        self.assertTrue(self.conn.in_transaction)
        self.conn.execute('ROLLBACK')
        count = self.conn.execute('SELECT COUNT(*) FROM log').fetchone()[0]
        self.assertEqual(count, 0)

    def test_live_insert_keeps_autocommit(self):
        statements = []
        self.conn.set_trace_callback(statements.append)
        self.db_mod._ext_insert(self.conn, self.columns, self._rows(1, 200))
        commits = [
            sql for sql in statements if sql.strip().upper() == 'COMMIT'
        ]
        self.assertEqual(commits, [])
        self.assertFalse(self.conn.in_transaction)
        count = self.conn.execute('SELECT COUNT(*) FROM log').fetchone()[0]
        self.assertEqual(count, 200)


def _load_patched_backend(db_mod):
    spec = importlib.util.spec_from_file_location(
        'tubesync_hat_syslog_backend_patch', BACKEND_PATCH_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.database = db_mod
    module.register_delay = 0.01
    return module


class HatSyslogBackendPatchTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.backend_mod = _load_patched_backend(_load_patched_database())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.backend = await self.backend_mod.create_backend(
            Path(tmp.name) / 'syslog.db', 2, 3, True, False
        )
        self.addAsyncCleanup(self.backend.async_close)

    def _msg(self, i):
        return common.Msg(
            facility=common.Facility.LOCAL0,
            severity=common.Severity.INFORMATIONAL,
            version=1,
            timestamp=time.time(),
            hostname='host',
            app_name='app',
            procid=str(i),
            msgid='test',
            data='',
            msg=f'message {i}',
        )

    async def _send(self, start, count):
        for i in range(start, start + count):
            await self.backend.register(time.time(), self._msg(i))

    async def _count(self):
        entries = await self.backend.query(common.Filter())
        return len(entries)

    async def test_cleanup_does_not_block_new_messages(self):
        await self._send(0, 6)
        orig_archive_db = self.backend._archive_db
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_archive_db(first_id):
            started.set()
            await release.wait()
            return await orig_archive_db(first_id)

        self.backend._archive_db = slow_archive_db
        await asyncio.wait_for(started.wait(), timeout=2)

        await self._send(6, 3)
        for _ in range(100):
            if await self._count() == 9:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(await self._count(), 9)

        release.set()
        for _ in range(100):
            if await self._count() <= 5:
                break
            await asyncio.sleep(0.02)
        self.assertLessEqual(await self._count(), 5)

    async def test_cleanup_error_keeps_backend_alive(self):
        attempts = []

        async def failing_archive_db(first_id):
            attempts.append(first_id)
            raise RuntimeError('archive failed')

        self.backend._archive_db = failing_archive_db
        await self._send(0, 6)
        for _ in range(50):
            if attempts:
                break
            await asyncio.sleep(0.02)
        self.assertTrue(attempts)
        await asyncio.sleep(0.2)

        self.backend._archive_db = self.backend_mod.Backend._archive_db.__get__(
            self.backend
        )
        await self._send(6, 2)
        for _ in range(50):
            if self.backend.last_id == 8:
                break
            await asyncio.sleep(0.02)
        self.assertEqual(self.backend.last_id, 8)


if __name__ == '__main__':
    unittest.main()
