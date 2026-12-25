import importlib.util
import sqlite3
import tempfile
import unittest
from pathlib import Path


PATCH_PATH = (
    Path(__file__).resolve().parents[2]
    / 'patches'
    / 'hat'
    / 'syslog'
    / 'server'
    / 'database.py'
)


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


if __name__ == '__main__':
    unittest.main()
