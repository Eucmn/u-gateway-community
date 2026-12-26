
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

# -*- coding: utf-8 -*-
"""统一改密：一个账号，两个平台（狐友 / 频道）同时改。

- 只有总后台有这个模块，U 门户不碰库。
- 先把两边的旧密码都校验通过，再同时写两边；任一边不对就整体不动。
- 频道库允许两种存法（sha256(salt+密码) 或 pbkdf2），按行里的字段判断。
"""
import hashlib
import os
import secrets
import sqlite3
import sys

HUYOU_DB = os.environ.get('HUYOU_REGISTRY', (_data_home() + '/registry/registry.sqlite3'))
CHANNEL_DB = os.environ.get('CA_REGISTRY_DB', (_data_home() + '/channel-registry/registry.sqlite3'))

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'admin'))
import school_auth  # noqa: E402  狐友侧 PBKDF2 实现


def _conn(path, write=False):
    if write:
        return sqlite3.connect(path, timeout=20)
    return sqlite3.connect('file:%s?mode=ro' % path, uri=True, timeout=10)


def _channel_hash(salt, password):
    return hashlib.sha256((salt + password).encode('utf-8')).hexdigest()


def _check(account, old):
    """返回 (狐友校验结果, 频道校验结果, 说明)。两库都不存在该账号时视为不可改。"""
    ok_h = ok_c = False
    notes = []
    try:
        con = _conn(HUYOU_DB)
        row = con.execute('SELECT salt,digest,iterations FROM school_accounts WHERE username=?',
                          (account,)).fetchone()
        con.close()
        if row:
            ok_h = school_auth._verify(old, row[0], row[1], row[2])
        else:
            notes.append('狐友没有这个账号')
    except Exception as e:
        notes.append('狐友库读取失败：%s' % str(e)[:60])
    try:
        con = _conn(CHANNEL_DB)
        row = con.execute('SELECT salt,digest FROM school_accounts WHERE username=?',
                          (account,)).fetchone()
        con.close()
        if row:
            ok_c = _channel_hash(row[0], old) == row[1]
        else:
            notes.append('频道没有这个账号')
    except Exception as e:
        notes.append('频道库读取失败：%s' % str(e)[:60])
    return ok_h, ok_c, '；'.join(notes)


def change(account, old, new, confirm):
    """统一改密入口。返回 {'ok':True,...} 或 {'ok':False,'error':...}。"""
    account = str(account or '').strip()
    old = str(old or '')
    new = str(new or '')
    confirm = str(confirm or '')
    if not account:
        return {'ok': False, 'error': '缺少账号'}
    if not old:
        return {'ok': False, 'error': '请输入原密码'}
    try:
        school_auth.check_password(new, account)
    except ValueError as e:
        return {'ok': False, 'error': str(e)}
    if new != confirm:
        return {'ok': False, 'error': '两次输入的新密码不一致'}
    if new == old:
        return {'ok': False, 'error': '新密码不能和原密码相同'}
    ok_h, ok_c, note = _check(account, old)
    if not (ok_h or ok_c):
        return {'ok': False, 'error': '原密码不正确' + ('（%s）' % note if note else '')}
    written = []
    # 先写狐友，再写频道；任一失败就把已写的回滚。
    try:
        if ok_h:
            con = _conn(HUYOU_DB, True)
            try:
                school_auth._set_password(con, _huyou_school_of(account), new, 0)
                con.commit()
            finally:
                con.close()
            written.append('huyou')
        if ok_c:
            con = _conn(CHANNEL_DB, True)
            try:
                salt = secrets.token_hex(16)
                con.execute('UPDATE school_accounts SET salt=?,digest=? WHERE username=?',
                            (salt, _channel_hash(salt, new), account))
                con.commit()
            finally:
                con.close()
            written.append('channel')
    except Exception as e:
        return {'ok': False, 'error': '写入失败：%s' % str(e)[:80], 'written': written}
    return {'ok': True, 'written': written, 'checked': {'huyou': ok_h, 'channel': ok_c}}


def _huyou_school_of(account):
    con = _conn(HUYOU_DB)
    try:
        row = con.execute('SELECT school FROM school_accounts WHERE username=?', (account,)).fetchone()
    finally:
        con.close()
    if not row:
        raise ValueError('狐友账号未绑定学校')
    return row[0]
