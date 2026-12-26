"""Bounded, resumable collection of school-local seasonal material."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import datetime as dt
import hashlib
import json
import re
import sqlite3
import lifecycle
import sys
import time
from contextlib import closing
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
PAGES = 4
EXPIRED = re.compile(
    r"寻物|失物|招领|捡到|拾到|丢了|遗失|求转让|转让|出闲置|收购|求购|二手|出售|低价出|拼单|"
    r"扫码|联系方式|私信我|微信|VX|V信|QQ|手机号|电话|群号|https?://|[\w.+-]+@[\w.-]+|"
    r"(?<!\d)1[3-9]\d{9}(?!\d)|今天|明天|昨天|今晚|本周|下周|上周|"
    r"\d{1,2}[月/.-]\d{1,2}|(?:这个|下个)?(?:周|星期)[一二三四五六日天].{0,12}(?:活动|比赛|报名|集合|举行)",
    re.I,
)


def last_year(day):
    try:
        return day.replace(year=day.year - 1)
    except ValueError:
        return day.replace(year=day.year - 1, day=28)


def epoch(day):
    return int(dt.datetime.combine(day, dt.time(), TZ).timestamp() * 1000)


def priority_key(value, target):
    try:
        origin = dt.datetime.fromtimestamp(int(value["local_history_source_at_ms"]) / 1000, TZ).date()
        return abs((origin - last_year(dt.datetime.fromtimestamp(target, TZ).date())).days)
    except (KeyError, ValueError, TypeError, OverflowError, OSError):
        return 99999


def cooldown(error, now):
    header = error.headers.get("Retry-After") if error.headers else None
    try:
        return now + max(60, int(header))
    except (ValueError, TypeError):
        if header:
            try:
                return max(now + 60, int(parsedate_to_datetime(header).timestamp()))
            except (ValueError, TypeError, OverflowError):
                pass
    return now + 900


def _channel_key(value, target):
    return str(value.get("source_publish_at") or "")


def pools_in_order(pools, target):
    channel = sorted(pools.get("channel") or [], key=lambda item: _channel_key(item, target), reverse=True)
    history = sorted(pools.get("history") or [], key=lambda item: priority_key(item, target))
    regular = pools.get("regular") or []
    if channel:
        return channel, history + regular
    if history:
        return history, regular
    return regular, []


def due_days(con, circle, center):
    days = []
    for offset in range(-7, 8):
        day = center + dt.timedelta(days=offset)
        if con.execute("SELECT 1 FROM seasonal_scanned WHERE day=?", (day.isoformat(),)).fetchone():
            continue
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='history_collection_runs'").fetchone():
            if con.execute("SELECT 1 FROM history_collection_runs WHERE circle=? AND period=?",
                           (circle, day.strftime("%Y-%m"))).fetchone():
                continue
        days.append(day)
    return days


def collect(con, circle, now, page, make_candidate, budget=PAGES):
    from material_store import add, fingerprint, schema
    schema(con, circle)
    con.commit()
    from subject_policy import recent_topic_reason
    today = dt.datetime.fromtimestamp(now, TZ).date()
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS seasonal_scanned(day TEXT PRIMARY KEY)")
        con.execute("""CREATE TABLE IF NOT EXISTS seasonal_progress(
            circle TEXT PRIMARY KEY, week TEXT, cursor INTEGER, done INTEGER DEFAULT 0)""")
        con.execute("CREATE TABLE IF NOT EXISTS seasonal_seen(feed TEXT PRIMARY KEY)")
    week = (today - dt.timedelta(days=today.weekday())).isoformat()
    row = con.execute("SELECT week,cursor,done FROM seasonal_progress WHERE circle=?", (circle,)).fetchone()
    if row and row[0] != week and not row[2]:
        # Resume unfinished date coverage even if the week rolled over.
        week = row[0]
    if row and row[0] == week and row[2]:
        return 0
    center = last_year(dt.date.fromisoformat(week) + dt.timedelta(days=today.weekday()))
    if row and row[0] == week:
        # Keep the original window fixed while resuming.
        center = dt.date.fromisoformat(con.execute(
            "SELECT day FROM seasonal_window WHERE circle=?", (circle,)).fetchone()[0])
    with con:
        con.execute("CREATE TABLE IF NOT EXISTS seasonal_window(circle TEXT PRIMARY KEY, day TEXT)")
        con.execute("INSERT OR REPLACE INTO seasonal_window VALUES(?,?)", (circle, center.isoformat()))
    added = 0
    for _ in range(budget):
        days = due_days(con, circle, center)
        if not days:
            with con:
                con.execute("INSERT OR REPLACE INTO seasonal_progress VALUES(?,?,0,1)", (circle, week))
            break
        newest = days[-1]
        # Stop at gaps (already scanned dates), then jump directly to the next range.
        start = newest
        available = set(days)
        while start - dt.timedelta(days=1) in available:
            start -= dt.timedelta(days=1)
        upper = epoch(newest + dt.timedelta(days=1))
        lower = epoch(start)
        cursor = row[1] if row and row[0] == week and lower < -row[1] <= upper else -upper
        with con:
            con.execute("INSERT OR REPLACE INTO seasonal_progress VALUES(?,?,?,0)", (circle, week, cursor))
        feeds, next_cursor = page(cursor)
        if next_cursor is not None and (next_cursor >= 0 or next_cursor <= cursor):
            raise ValueError("cursor_not_advancing")
        boundary = lower if next_cursor is None else max(lower, -next_cursor)
        with con:
            for ident, stamp, feed in feeds:
                if not lower <= stamp < upper:
                    continue
                if not con.execute("INSERT OR IGNORE INTO seasonal_seen VALUES(?)", (ident,)).rowcount:
                    continue
                body = str(feed.get("content") or "")
                if EXPIRED.search(body) or recent_topic_reason(con, circle, body, now):
                    continue
                candidate = make_candidate(con, circle, ident, stamp, feed)
                if candidate and not con.execute(
                    "SELECT 1 FROM material_catalog WHERE circle=? AND digest=? AND digest<>'' LIMIT 1",
                    (circle, fingerprint(candidate[2])),
                ).fetchone():
                    added += add(con, circle, ident, candidate[2], now=now) == "added"
            for day in days:
                start_ms = epoch(day)
                if boundary <= start_ms and start <= day <= newest:
                    con.execute("INSERT OR IGNORE INTO seasonal_scanned VALUES(?)", (day.isoformat(),))
            row = (week, next_cursor if boundary > lower else 0, 0)
            con.execute("INSERT OR REPLACE INTO seasonal_progress VALUES(?,?,?,?)", (circle, *row))
        time.sleep(3)
    return added


def main():
    import filelock_compat as fcntl
    import bridge
    import registry
    import vault
    sys.path.append("releases/local-topics")
    import local_school_topics as local

    state = Path((_data_home() + '/school'))
    now = int(time.time())
    weekday = dt.datetime.fromtimestamp(now, TZ).weekday()
    week_budget = 36
    with (state / "seasonal-history.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(sqlite3.connect(state / "seasonal-history.sqlite3")) as lane:
            lane.execute("CREATE TABLE IF NOT EXISTS cooldown(until_at INT)")
            if lane.execute("SELECT 1 FROM cooldown WHERE until_at>?", (now,)).fetchone():
                return
            with registry.connect() as reg:
                schools = reg.execute("SELECT school,circle FROM tenants WHERE circle IS NOT NULL ORDER BY school").fetchall()
            for school, circle in schools:
                if not lifecycle.auto_allowed(school):
                    continue
                if week_budget <= 0:
                    break
                try:
                    circle = str(circle)
                    status = json.loads((Path((_data_home() + '/registry/online')) / (str(school) + ".json")).read_text())
                    if status.get("online") is not True or now - int(status.get("at") or 0) > 900:
                        continue
                    work = registry.work(school)
                    with closing(sqlite3.connect((work / "personas.sqlite3").as_uri() + "?mode=rw", uri=True, timeout=10)) as con:
                        pending = con.execute("SELECT 1 FROM sqlite_master WHERE name='seasonal_progress'").fetchone() and con.execute(
                            "SELECT 1 FROM seasonal_progress WHERE circle=? AND done=0", (circle,)).fetchone()
                        if not pending and int(hashlib.sha256(circle.encode()).hexdigest(), 16) % 7 > weekday:
                            continue
                        bridge.VAULT = work / "huyou-session.dpapi"
                        vault.KEY = work / "vault.key"
                        session = bridge.Session()
                        session.restore()
                        if not session.authorized:
                            continue
                        def read_page(cursor):
                            nonlocal week_budget
                            week_budget -= 1
                            return local.page(session, circle, cursor)
                        added = collect(con, circle, now, read_page, local.candidate, min(PAGES, week_budget))
                        print(f"{school}: queued={added}", flush=True)
                except (HTTPError, ValueError) as error:
                    if getattr(error, "code", None) == 429 or str(error) == "platform_status_429":
                        until = cooldown(error, int(time.time())) if isinstance(error, HTTPError) else int(time.time()) + 900
                        with lane:
                            lane.execute("DELETE FROM cooldown")
                            lane.execute("INSERT INTO cooldown VALUES(?)", (until,))
                        print(f"upstream cooldown until {until}", flush=True)
                        break
                    print(f"{school}: {error}", flush=True)
                except (OSError, sqlite3.Error) as error:
                    print(f"{school}: {type(error).__name__}", flush=True)


if __name__ == "__main__":
    main()
