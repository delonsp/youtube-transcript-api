import json
import os
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import supabase_sync  # noqa: E402


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError(f'{self.status} Server Error')


def make_db(days=60, videos=50):
    conn = sqlite3.connect(':memory:')
    conn.executescript('''
        CREATE TABLE channel_daily (date TEXT, views INT, engaged_views INT, watch_minutes REAL,
            avg_view_duration_sec REAL, avg_view_percentage REAL, subs_gained INT, subs_lost INT,
            likes INT, comments INT, shares INT, consolidated INT, updated_at TEXT);
        CREATE TABLE channel_reach (date TEXT, thumbnail_impressions INT, thumbnail_ctr REAL, updated_at TEXT);
        CREATE TABLE video_reach (date TEXT, video_id TEXT, thumbnail_impressions INT,
            thumbnail_ctr REAL, updated_at TEXT, PRIMARY KEY (date, video_id));
        CREATE TABLE channel_snapshot (date TEXT, subscriber_count INT, total_views INT, video_count INT);
        CREATE TABLE video_window (period_end TEXT, video_id TEXT, title TEXT, views INT,
            watch_minutes REAL, subs_gained INT, subs_lost INT, avg_view_percentage REAL);
    ''')
    from datetime import date, timedelta
    end = date(2026, 12, 12)
    for d in range(days):
        day = (end - timedelta(days=d)).isoformat()
        conn.execute('INSERT INTO channel_daily VALUES (?,1,1,1,1,1,1,0,1,1,1,1,?)', (day, day))
        conn.execute('INSERT INTO channel_reach VALUES (?,10,0.05,?)', (day, day))
        conn.executemany('INSERT INTO video_reach VALUES (?,?,10,0.05,?)',
                         [(day, f'v{v}', day) for v in range(videos)])
    conn.execute("INSERT INTO channel_snapshot VALUES ('2026-12-12',1,1,1)")
    conn.execute("INSERT INTO video_window VALUES ('2026-12-12','v1','t',1,1,1,0,50)")
    return conn


class SupabaseSyncTests(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {'SUPABASE_URL': 'https://example.invalid',
                                                'SUPABASE_SERVICE_KEY': 'k'})
        self.env.start()
        self.calls = []
        self.fail_tables = set()

        def post(url, headers, data, timeout):
            table = url.split('/rest/v1/')[1].split('?')[0]
            self.calls.append((table, len(json.loads(data))))
            return FakeResponse(500 if table in self.fail_tables else 200)

        self.requests = types.SimpleNamespace(post=post)
        self.mod = mock.patch.dict(sys.modules, {'requests': self.requests})
        self.mod.start()

    def tearDown(self):
        self.mod.stop()
        self.env.stop()

    def db(self, **kw):
        conn = make_db(**kw)
        self.addCleanup(conn.close)
        return conn

    def rows_sent(self, table):
        return sum(n for t, n in self.calls if t == table)

    def test_video_reach_only_recent_window_and_batched(self):
        conn = self.db(days=60, videos=100)
        supabase_sync.sync_to_supabase(conn, '2026-12-12')
        cutoff = supabase_sync._reach_cutoff('2026-12-12')
        expected = conn.execute('SELECT count(*) FROM video_reach WHERE date >= ?', (cutoff,)).fetchone()[0]
        self.assertEqual(self.rows_sent('yt_metrics_video_reach'), expected)
        self.assertLess(expected, 60 * 100)
        self.assertTrue(all(n <= supabase_sync.BATCH_SIZE for _, n in self.calls))
        self.assertGreater(sum(1 for t, _ in self.calls if t == 'yt_metrics_video_reach'), 1)

    def test_small_tables_still_sent_in_full(self):
        conn = self.db(days=60, videos=5)
        supabase_sync.sync_to_supabase(conn, '2026-12-12')
        self.assertEqual(self.rows_sent('yt_metrics_channel_daily'), 60)
        self.assertEqual(self.rows_sent('yt_metrics_channel_reach'), 60)
        self.assertEqual(self.rows_sent('yt_metrics_channel_snapshot'), 1)
        self.assertEqual(self.rows_sent('yt_metrics_video_window'), 1)

    def test_one_failure_does_not_skip_later_tables(self):
        self.fail_tables = {'yt_metrics_video_reach'}
        conn = self.db(days=10, videos=5)
        with self.assertLogs('supabase_sync', level='WARNING') as logs:
            supabase_sync.sync_to_supabase(conn, '2026-12-12')
        self.assertEqual(self.rows_sent('yt_metrics_channel_snapshot'), 1)
        self.assertEqual(self.rows_sent('yt_metrics_video_window'), 1)
        self.assertTrue(any('video_reach' in line for line in logs.output))

    def test_disabled_without_credentials(self):
        with mock.patch.dict(os.environ, {'SUPABASE_URL': ''}):
            supabase_sync.sync_to_supabase(self.db(days=1, videos=1), '2026-12-12')
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
