import asyncio
import contextlib
import logging
import socket
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from hat.syslog import common


async def _wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


def _msg(i):
    return common.Msg(
        facility=common.Facility.LOCAL0,
        severity=common.Severity.INFORMATIONAL,
        version=1,
        timestamp=1700000000.0 + i,
        hostname='host',
        app_name='app',
        procid=str(i),
        msgid='test',
        data='',
        msg=f'message {i}',
    )


class HatSyslogDatabaseTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from hat.syslog.server import common as server_common, database

        self.db_mod = database
        self.filter_cls = server_common.Filter
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db_path = Path(self.tmp.name) / 'syslog.db'
        self.db = await database.create_database(self.db_path)

    async def asyncTearDown(self):
        await self.db.async_close()

    async def _ids(self):
        entries = await self.db.query(self.filter_cls())
        return sorted(e.id for e in entries)

    async def test_delete_with_archive_moves_rows_and_keeps_meta(self):
        await self.db.add([(1700000000.0 + i, _msg(i)) for i in range(10)])
        archive_path = Path(self.tmp.name) / 'archive.db'

        await self.db.delete(6, archive_path)

        self.assertEqual(await self._ids(), [6, 7, 8, 9, 10])
        self.assertEqual(await self.db.get_first_id(), 6)
        with contextlib.closing(sqlite3.connect(archive_path)) as conn:
            rowids = [r[0] for r in conn.execute('SELECT rowid FROM log ORDER BY rowid')]
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertEqual(rowids, [1, 2, 3, 4, 5])
        self.assertNotIn('meta', tables)

        meta_rows = await self.db._executor.spawn(
            lambda: self.db._conn.execute('SELECT unordered_id FROM meta').fetchall()
        )
        self.assertEqual(len(meta_rows), 1)

    async def test_failed_archive_rolls_back_all_rows(self):
        await self.db.add([(1700000000.0 + i, _msg(i)) for i in range(10)])
        archive_path = Path(self.tmp.name) / 'archive.db'
        with contextlib.closing(sqlite3.connect(archive_path)) as conn:
            self.db_mod._ext_init_log(conn, 'main')
            conn.execute(
                'INSERT INTO log (rowid, entry_timestamp) VALUES (3, 0)'
            )
            conn.commit()

        with self.assertRaises(sqlite3.IntegrityError):
            await self.db.delete(8, archive_path)

        self.assertEqual(await self._ids(), list(range(1, 11)))
        in_transaction = await self.db._executor.spawn(
            lambda: self.db._conn.in_transaction
        )
        self.assertFalse(in_transaction)

        with contextlib.closing(sqlite3.connect(archive_path)) as conn:
            rowids = [r[0] for r in conn.execute('SELECT rowid FROM log')]
        self.assertEqual(rowids, [3])

        await self.db.delete(4, None)
        self.assertEqual(await self._ids(), [4, 5, 6, 7, 8, 9, 10])


class HatSyslogBackendTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        if self.backend is not None:
            await self.backend.async_close()
        self.tmp.cleanup()

    async def test_chunked_cleanup_archives_rows_and_keeps_recent(self):
        from hat.syslog.server import backend as backend_mod, common as server_common

        self.tmp = tempfile.TemporaryDirectory()
        self.backend = None
        db_path = Path(self.tmp.name) / 'syslog.db'
        self.backend = await backend_mod.create_backend(
            db_path,
            low_size=4,
            high_size=1000,
            enable_archive=True,
            register_delay=0.01,
            cleanup_max_entries=3,
        )

        for i in range(10):
            await self.backend.register(1700000000.0 + i, _msg(i))
        self.assertTrue(await _wait_until(lambda: self.backend.last_id == 10))

        await self.backend._cleanup()

        entries = await self.backend.query(server_common.Filter())
        self.assertEqual(sorted(e.id for e in entries), [7, 8, 9, 10])
        self.assertEqual(self.backend.first_id, 7)
        self.assertEqual(self.backend.last_id, 10)

        archive_files = [
            p for p in Path(self.tmp.name).glob('syslog.db.*')
            if p.suffix.lstrip('.').isdigit()
        ]
        self.assertEqual(len(archive_files), 1)
        with contextlib.closing(sqlite3.connect(archive_files[0])) as conn:
            rowids = [r[0] for r in conn.execute('SELECT rowid FROM log ORDER BY rowid')]
        self.assertEqual(rowids, [1, 2, 3, 4, 5, 6])


class HatSyslogTcpHandlerTestCase(unittest.IsolatedAsyncioTestCase):
    async def test_syslog_handler_delivers_records_over_tcp(self):
        from hat.syslog import common as hat_common
        from hat.syslog.server import syslog as syslog_server
        from common.logs.syslog.hat import _default

        handler_cls = _default.handler
        if handler_cls.__name__.startswith('Mock'):
            self.skipTest('hat.syslog.handler is not available')

        with contextlib.closing(socket.socket()) as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]

        received = []

        async def on_msg(msg):
            received.append(msg.msg)

        srv = await syslog_server.create_syslog_server(
            hat_common.parse_address(f'tcp://127.0.0.1:{port}'),
            on_msg,
        )
        h = handler_cls(
            addr=f'tcp://127.0.0.1:{port}',
            queue_size=64,
            reconnect_delay=1,
            socket_timeout=2,
            close_timeout=1,
        )
        try:
            texts = ['tcp log 0', 'tcp log 1', 'tcp log 世界']
            for text in texts:
                record = logging.LogRecord(
                    name='app.test', level=logging.INFO,
                    pathname=__file__, lineno=1,
                    msg=text, args=None, exc_info=None,
                )
                h.emit(record)

            self.assertTrue(await _wait_until(lambda: len(received) >= len(texts)))
            self.assertEqual(sorted(received), sorted(texts))
        finally:
            loop = asyncio.get_running_loop()
            try:
                await asyncio.wait_for(loop.run_in_executor(None, h.close), timeout=10)
            finally:
                await srv.async_close()
