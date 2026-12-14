#!/usr/bin/env python3
"""
Mirror the local SQLite metrics into Supabase (Postgres) for dashboards and
ad-hoc querying. SQLite stays the primary store; Supabase is a durable mirror.

Writes go through PostgREST with the project's service_role key (server-side
secret — bypasses RLS). The tables (public.yt_metrics_*) have RLS enabled with
no policies, so only the service_role can touch them.

The Supabase project is shared with the medical-records app (prontuário), a
Small instance with ~1.8 GB RAM. Every write must stay small:
  - per-video reach is only re-sent for the last REACH_WINDOW_DAYS days (the
    collector re-fetches ~20 days per run, so older rows never change);
  - every table goes out in batches of BATCH_SIZE rows.
Re-sending the whole video_reach history (~300k rows) in one POST blew the 8 s
statement timeout every day and took 300–600 MB of the shared database's RAM.

Fully fail-soft: if SUPABASE_URL / SUPABASE_SERVICE_KEY are unset or a request
fails, it logs and moves on — the digest job never breaks because of the mirror.
Each table is mirrored independently, so one failure does not skip the others.

Env:
    SUPABASE_URL          e.g. https://<ref>.supabase.co
    SUPABASE_SERVICE_KEY  service_role secret (Dashboard → Settings → API)
"""

import json
import logging
import os
from datetime import date, timedelta

logger = logging.getLogger(__name__)

TABLE_PREFIX = 'yt_metrics_'
BATCH_SIZE = 2000
REACH_WINDOW_DAYS = 35


def _enabled():
    return bool(os.environ.get('SUPABASE_URL') and os.environ.get('SUPABASE_SERVICE_KEY'))


def _upsert(table, rows, on_conflict, batch_size=BATCH_SIZE):
    """Upsert rows into a Supabase table via PostgREST, in small batches."""
    if not rows:
        return
    import requests
    base = os.environ['SUPABASE_URL'].rstrip('/')
    key = os.environ['SUPABASE_SERVICE_KEY']
    url = f'{base}/rest/v1/{table}?on_conflict={on_conflict}'
    headers = {
        'apikey': key,
        'Authorization': f'Bearer {key}',
        'Content-Type': 'application/json',
        'Prefer': 'resolution=merge-duplicates,return=minimal',
    }
    for start in range(0, len(rows), batch_size):
        chunk = rows[start:start + batch_size]
        resp = requests.post(url, headers=headers, data=json.dumps(chunk), timeout=30)
        resp.raise_for_status()


def _fetch(conn, query, cols, params=()):
    rows = conn.execute(query, params).fetchall()
    return [dict(zip(cols, r)) for r in rows]


def _reach_cutoff(ref_day, window_days=REACH_WINDOW_DAYS):
    return (date.fromisoformat(ref_day) - timedelta(days=window_days)).isoformat()


def sync_to_supabase(conn, ref_day):
    """Upsert the metrics history into Supabase. Idempotent and fail-soft.
    channel_daily / channel_reach / snapshot are mirrored in full (a few hundred
    rows each); video_reach only for the recent window; video_window only for
    the current period_end."""
    if not _enabled():
        logger.info('SUPABASE_URL/SUPABASE_SERVICE_KEY not set — skipping Supabase mirror')
        return

    def daily():
        cols = ['date', 'views', 'engaged_views', 'watch_minutes',
                'avg_view_duration_sec', 'avg_view_percentage', 'subs_gained',
                'subs_lost', 'likes', 'comments', 'shares', 'consolidated',
                'updated_at']
        rows = _fetch(conn, f'SELECT {",".join(cols)} FROM channel_daily', cols)
        for r in rows:                        # SQLite stores 0/1; pg wants bool
            r['consolidated'] = bool(r['consolidated']) if r['consolidated'] is not None else None
        return rows, 'date'

    def reach():
        cols = ['date', 'thumbnail_impressions', 'thumbnail_ctr', 'updated_at']
        return _fetch(conn, f'SELECT {",".join(cols)} FROM channel_reach', cols), 'date'

    def video_reach():
        cols = ['date', 'video_id', 'thumbnail_impressions', 'thumbnail_ctr', 'updated_at']
        rows = _fetch(conn, f'SELECT {",".join(cols)} FROM video_reach WHERE date >= ?',
                      cols, (_reach_cutoff(ref_day),))
        return rows, 'date,video_id'

    def snapshot():
        cols = ['date', 'subscriber_count', 'total_views', 'video_count']
        return _fetch(conn, f'SELECT {",".join(cols)} FROM channel_snapshot', cols), 'date'

    def window():
        cols = ['period_end', 'video_id', 'title', 'views', 'watch_minutes',
                'subs_gained', 'subs_lost', 'avg_view_percentage']
        rows = _fetch(conn, f'SELECT {",".join(cols)} FROM video_window WHERE period_end = ?',
                      cols, (ref_day,))
        return rows, 'period_end,video_id'

    sent, failed = {}, []
    for name, build in [('channel_daily', daily), ('channel_reach', reach),
                        ('video_reach', video_reach), ('channel_snapshot', snapshot),
                        ('video_window', window)]:
        try:
            rows, on_conflict = build()
            _upsert(f'{TABLE_PREFIX}{name}', rows, on_conflict)
            sent[name] = len(rows)
        except Exception as e:
            failed.append(name)
            logger.warning(f'Supabase mirror failed for {name} ({e}); SQLite remains the source of truth')

    summary = ', '.join(f'{n} {name}' for name, n in sent.items())
    if failed:
        logger.warning(f'Supabase mirror partial: sent {summary or "nothing"}; failed {", ".join(failed)}')
    else:
        logger.info(f'Supabase mirror OK ({summary} rows)')
