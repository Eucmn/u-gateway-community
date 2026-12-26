"""Local, read-only quality-report reader for the checkout service."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import datetime as dt
import json
import math
import re
import socket
import sqlite3
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

TZ = ZoneInfo('Asia/Shanghai')
ROOT = Path((_data_home() + '/school'))
MAIN = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
FIELDS = {'流量质量': 'flowScore', '访问质量': 'accessScore',
          '用户行为': 'actionScore', '内容热度': 'hotScore'}


def classify(report, today):
    data = report['data']
    current = data['current']['circleScore']
    chart, = [item for item in data['trend']['charts'] if item['bizType'] == 8]
    dates = { (today - dt.timedelta(days=i)).strftime('%m-%d'):
              today - dt.timedelta(days=i) for i in range(5) }
    points = {}
    for dataset in chart['datasets']:
        key = FIELDS[dataset['name']]
        for row in dataset['values']:
            if row['timeLabel'] not in dates:
                continue
            point = points.setdefault(dates[row['timeLabel']], {})
            value = float(row['aggregate'])
            if key in point or not math.isfinite(value) or value < 0:
                raise ValueError('invalid score')
            point[key] = value
    values = {day: series for day, series in points.items()
              if set(series) == set(FIELDS.values())}
    updated = dt.datetime.fromtimestamp(int(current['updateTime']) / 1000, TZ).date()
    anchors = [day for day, series in values.items()
               if day in (updated, updated - dt.timedelta(days=1))
               and any(series.values())
               and all(math.isclose(value, float(current[key]), abs_tol=.005)
                       for key, value in series.items())
               and math.isclose(sum(series.values()), float(current['totalScore']), abs_tol=.02)]
    last = max(anchors)
    if any(day > last and any(row.values()) for day, row in values.items()):
        raise ValueError('published boundary unclear')
    days = [last - dt.timedelta(days=i) for i in (2, 1, 0)]
    if any(day not in values or not any(values[day].values()) for day in days):
        raise ValueError('missing or ambiguous daily score')
    scores = [[day.isoformat(), round(sum(values[day].values()), 2)] for day in days]
    return {'state': 'ineligible' if all(score >= 50 for _, score in scores) else 'eligible',
            'days': scores}


def read_report(school, today):
    import bridge
    import vault
    with sqlite3.connect(('file:' + _data_home() + '/registry/registry.sqlite3?mode=ro'), uri=True) as con:
        row = con.execute('SELECT t.circle FROM tenants t JOIN schools s ON s.id=t.school '
                          'WHERE t.school=? AND s.archived=0', (school,)).fetchone()
    if not row or not str(row[0]).isdigit():
        raise ValueError('unbound')
    folder = ROOT if school == MAIN else ROOT / 'tenants' / school
    vault.KEY = folder / 'vault.key'
    session = bridge.Session(folder / 'huyou-session.dpapi')
    session.restore()
    if not session.authorized:
        raise ValueError('unauthorized')
    report = session.core('/circle/data/report/v20', {
        'circle_id': row[0], 'type': 4, 'start_date': (today-dt.timedelta(days=4)).isoformat(),
        'end_date': today.isoformat()})
    if report.get('status') != 100000:
        raise ValueError('report failed')
    return classify(report, today)


def serve():
    sys.path.insert(0, 'releases/code/V1.0/huyou-login')
    listener = socket.socket(fileno=3)
    cache = {}
    while True:
        conn, _ = listener.accept()
        with conn:
            conn.settimeout(2)
            try:
                with conn.makefile('rb') as request:
                    school = request.readline(96).decode().strip()
                if not re.fullmatch(r'[0-9a-f]{16,40}', school):
                    raise ValueError('invalid school')
                today = dt.datetime.now(TZ).date()
                now = time.monotonic()
                result, expires = cache.get(school, ({}, 0))
                if expires <= now:
                    try:
                        result = read_report(school, today)
                    except Exception:
                        result = {'state': 'unavailable'}
                    cache[school] = result, now + 30
                conn.sendall(json.dumps(result).encode() + b'\n')
            except (OSError, ValueError):
                continue


if __name__ == '__main__':
    serve()
