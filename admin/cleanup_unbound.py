
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

#!/usr/bin/env python3
import argparse
import datetime
import os
import sqlite3
import time

DB_PATH = (_data_home() + '/registry/registry.sqlite3')
TENANT_ROOT = (_data_home() + '/school/tenants')
EXPIRE_SECONDS = 3 * 86400

TARGETS = [
    ('model_assignments', 'school'),
    ('notices', 'circle'),
    ('school_sessions', 'school'),
    ('events', 'circle'),
    ('school_accounts', 'school'),
    ('service_access', 'circle'),
    ('community_ids', 'circle'),
    ('school_cards', 'school'),
    ('schools', 'id'),
]


def main():
    ap = argparse.ArgumentParser(description='Clean up unbound shell circles older than 3 days.')
    ap.add_argument('--dry-run', action='store_true', help='Only print candidates without deleting.')
    args = ap.parse_args()

    now = time.time()
    cutoff = now - EXPIRE_SECONDS
    ts_str = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')

    con = sqlite3.connect(DB_PATH, timeout=30)
    try:
        rows = con.execute(
            """
            SELECT s.id, s.created, a.username
            FROM schools s
            LEFT JOIN school_accounts a ON a.school = s.id
            WHERE s.name = '待绑定圈子'
              AND s.archived = 0
              AND s.created > 0
              AND s.created < ?
              AND NOT EXISTS (
                  SELECT 1 FROM tenants t
                  WHERE t.school = s.id AND t.circle IS NOT NULL AND t.circle <> ''
              )
            """,
            (cutoff,),
        ).fetchall()

        candidates = []
        for sid, created, username in rows:
            if os.path.exists(os.path.join(TENANT_ROOT, sid)):
                print(f"[{ts_str}] SKIP sid={sid} (tenant dir exists)")
                continue
            candidates.append((sid, created, username))

        if not candidates:
            print(f"[{ts_str}] OK: 0 expired unbound circles to clean.")
            return

        sids = [c[0] for c in candidates]
        if args.dry_run:
            print(f"[{ts_str}] DRY-RUN would delete {len(sids)} unbound circles: {candidates}")
            return

        placeholders = ','.join('?' for _ in sids)
        deleted_summary = {}
        with con:
            for tbl, col in TARGETS:
                cur = con.execute(f"DELETE FROM [{tbl}] WHERE [{col}] IN ({placeholders})", sids)
                deleted_summary[tbl] = cur.rowcount

        print(f"[{ts_str}] CLEANED {len(sids)} unbound circles: {[(c[0], c[2]) for c in candidates]} | rows={deleted_summary}")
    finally:
        con.close()


if __name__ == '__main__':
    main()
