
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

#!/usr/bin/env python3
"""把每所学校的业务库拍一份只读快照，给总后台看板统计用。

背景：单校库是 WAL 模式，总后台账号对租户目录没有写权限，只读打开时会因为
建不了 -shm 而报 "attempt to write a readonly database"，26 所里 24 所读不到。
这里以 root 身份用 SQLite backup API 复制一份到 data/stats/，
总后台只读这份副本，完全不碰生产库，也不需要给总后台写权限。
"""
import os, sqlite3, sys, time

REG = (_data_home() + '/registry/registry.sqlite3')
ROOT = (_data_home() + '/school')
OUT = (_data_home() + '/stats')


def targets():
    con = sqlite3.connect(REG, timeout=10)
    try:
        schools = [r[0] for r in con.execute('SELECT id FROM schools')]
        legacy = {}
        for school, flag in con.execute('SELECT school,legacy FROM tenants'):
            try:
                legacy[str(school)] = bool(int(flag))
            except (TypeError, ValueError):
                legacy[str(school)] = False
    finally:
        con.close()
    out = []
    for sid in schools:
        if legacy.get(str(sid)):
            out.append((sid, ROOT + '/personas.sqlite3'))
        else:
            out.append((sid, ROOT + '/tenants/' + str(sid) + '/personas.sqlite3'))
    return out


def main():
    os.makedirs(OUT, exist_ok=True)
    try:
        import shutil as _sh
        _sh.chown(OUT, group='huyou-admin')
        os.chmod(OUT, 0o750)
    except OSError:
        pass
    ok, fail = 0, 0
    for sid, src in targets():
        if not os.path.exists(src):
            print('skip 缺库', sid)
            continue
        tmp = '%s/%s.sqlite3.tmp' % (OUT, sid)
        dst = '%s/%s.sqlite3' % (OUT, sid)
        try:
            s = sqlite3.connect('file:%s?mode=ro' % src, uri=True, timeout=5)
            d = sqlite3.connect(tmp)
            try:
                s.backup(d)
            finally:
                d.close()
                s.close()
            # 快照必须是普通回滚日志模式，否则只读打开时又要建 -shm，
            # 而总后台对快照目录同样没有写权限，会再次报 read-only database。
            d2 = sqlite3.connect(tmp, timeout=10)
            try:
                d2.execute('PRAGMA journal_mode=DELETE')
            finally:
                d2.close()
            try:
                import shutil as _sh
                _sh.chown(tmp, group='huyou-admin')
            except OSError:
                pass
            os.chmod(tmp, 0o640)
            os.replace(tmp, dst)
            ok += 1
        except Exception as e:
            fail += 1
            print('fail', sid, type(e).__name__, str(e)[:80])
            try:
                os.remove(tmp)
            except OSError:
                pass
    print('快照 成功 %d 失败 %d 于 %s' % (ok, fail, time.strftime('%F %T')))
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
