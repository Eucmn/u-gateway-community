"""Stage QR enrollment in memory until the card and circle are both verified."""

import json
import os
import time

from cryptography.fernet import Fernet

import bridge
import circle_membership
import registry
import school_auth


class PendingLogin(bridge.Session):
    def save(self):
        # The ordinary QR poll saves automatically. Enrollment must wait for selection.
        pass


def choices(session):
    result = session.core('/circle/manage/joined/list/v20', {'score': 0, 'count': 100})
    if result.get('status') != 100000:
        raise ValueError('读取管理圈子失败')
    return [{'id': str(item['circleId']), 'name': str(item.get('circleName', ''))}
            for item in (result.get('data') or {}).get('list', []) if item.get('circleId')]


def complete(cookie, code, target, circle, session):
    available = choices(session) if session.authorized else []
    if not session.authorized or not circle.isdigit() or circle not in {x['id'] for x in available}:
        raise ValueError('请扫码并选择有管理权限的圈子')

    created = []
    try:
        with registry.connect() as con:
            con.execute('BEGIN IMMEDIATE')
            sid, _, owner = circle_membership.session_scope(con, cookie)
            if school_auth.must_change(con, owner):
                raise ValueError('请先修改后台密码')
            if code:
                school, _ = school_auth.verify_code(con, code)
                if school != target or con.execute('SELECT 1 FROM tenants WHERE school=? OR circle=?', (school, circle)).fetchone():
                    raise ValueError('该圈子或学校已经绑定')
            else:
                # 免激活码这条路：学校就是刚才建好的那所空学校。
                school = target
                if con.execute('SELECT 1 FROM tenants WHERE school=? OR circle=?', (school, circle)).fetchone():
                    raise ValueError('该圈子已经绑定')
            if con.execute('SELECT 1 FROM school_memberships WHERE school IN (?,?)', (school, owner)).fetchone():
                raise ValueError('学校关联状态已变化，请刷新后重试')
            # 扫码开通建的占位校在绑定成功前是归档态（这样总后台看不到「点一下就登记」的空校），
            # 只对本次要转正的这一所放行。
            # 只有「扫码开通」这条路（不带激活码）才可能是占位校；激活码那条路 school 也等于 target，
            # 不能用 target 判断，否则会把超管归档的学校误解除归档。
            placeholder = (not code) and (school == target) and not circle_membership.visible_school(con, school)
            if not circle_membership.visible_school(con, school) and not placeholder:
                raise ValueError('该学校已归档')
            now = int(time.time())
            username = school_auth.account_of(con, owner)['username']
            con.execute('UPDATE school_cards SET bound_at=?,bound_account=? WHERE school=?', (now, username, school))
            con.execute('INSERT INTO tenants(school,circle,bound_at) VALUES (?,?,?)', (school, circle, now))
            con.execute('INSERT INTO school_memberships VALUES (?,?)', (school, owner))
            # 转正：取消归档，并用真实圈子名替换占位名。
            # 与 server.py 的 /api/bind-circle 同一口径，两处条件必须一致。
            real_name = next((x['name'] for x in available if x['id'] == circle), '')
            if placeholder:
                con.execute('UPDATE schools SET archived=0 WHERE id=?', (school,))
            if real_name:
                con.execute("UPDATE schools SET name=? WHERE id=? AND (name='待绑定圈子' OR name='')",
                            (real_name, school))
            import material_codes
            material_codes.ensure(con, school, circle, real_name or '')
            school_auth.activate(con, school, now)
            new_sid = circle_membership.rotate_session(con, sid, owner, school)
            path = registry.work(school)
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            key_file = path / 'vault.key'
            if not key_file.exists():
                write_new(key_file, Fernet.generate_key(), created)
            payload = {'uid': session.uid, 'cookies': [item.__dict__ for item in session.jar]}
            write_new(path / 'huyou-session.dpapi', Fernet(key_file.read_bytes()).encrypt(json.dumps(payload).encode()), created)
            con.execute('INSERT INTO events(circle,category,at,detail) VALUES (?,?,?,?)',
                        (school, 'configuration', now, '使用已有后台账号开通圈子'))
    except BaseException:
        for path in reversed(created):
            path.unlink(missing_ok=True)
        raise
    return new_sid


def write_new(path, content, created):
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError('该学校已有授权文件，请联系超级管理员核对') from None
    created.append(path)
    with os.fdopen(fd, 'wb') as stream:
        stream.write(content)
