"""Login membership for independently stored school workspaces.

Call write operations inside an immediate transaction on the registry.
The existing session's school remains the only worker routing key.
"""

import school_auth


_SCHEMA_READY = False

def schema(con):
    global _SCHEMA_READY
    if _SCHEMA_READY:
        return
    con.execute('''CREATE TABLE IF NOT EXISTS school_memberships (
        school TEXT PRIMARY KEY, owner_school TEXT NOT NULL,
        CHECK (school <> owner_school))''')
    con.execute('''CREATE TABLE IF NOT EXISTS school_session_owners (
        sid TEXT PRIMARY KEY, owner_school TEXT NOT NULL)''')
    _SCHEMA_READY = True


def linked_owner(con, school):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='school_memberships' AND type='table'").fetchone():
        return school
    row = con.execute('SELECT owner_school FROM school_memberships WHERE school=?', (school,)).fetchone()
    return row[0] if row else school


def unlink_for_delete(con, school):
    schema(con)
    if con.execute('SELECT 1 FROM school_memberships WHERE owner_school=?', (school,)).fetchone():
        raise ValueError('该账号还管理其他圈子，请先处理关联关系')
    con.execute('DELETE FROM school_memberships WHERE school=?', (school,))


def session_scope(con, cookie):
    """Return (session, selected school, original login school)."""
    sid, school = school_auth.school_of(con, cookie)
    if not sid:
        raise ValueError('请先登录')
    schema(con)
    row = con.execute('SELECT owner_school FROM school_session_owners WHERE sid=?',
                      (sid,)).fetchone()
    owner = row[0] if row else school
    if not can_access(con, owner, school) or not con.execute(
        'SELECT 1 FROM school_accounts WHERE school=?', (owner,)
    ).fetchone():
        raise ValueError('圈子授权已失效，请重新登录')
    return sid, school, owner


def can_access(con, owner, school):
    if owner == school:
        return True
    return con.execute('SELECT 1 FROM school_memberships WHERE school=? AND owner_school=?',
                       (school, owner)).fetchone() is not None


def visible_school_clause(con):
    return 'COALESCE(s.archived,0)=0' if any(
        row[1]=='archived' for row in con.execute('PRAGMA table_info(schools)')
    ) else '1=1'


def visible_school(con, school):
    return con.execute('SELECT 1 FROM schools s WHERE s.id=? AND '+visible_school_clause(con),
                       (school,)).fetchone() is not None


def list_circles(con, cookie):
    _, selected, owner = session_scope(con, cookie)
    rows = con.execute('''SELECT s.id,s.name FROM schools s
        WHERE '''+visible_school_clause(con)+''' AND (s.id=? OR s.id IN (
          SELECT school FROM school_memberships WHERE owner_school=?
        )) ORDER BY s.id<>?,s.name,s.id''', (owner, owner, selected))
    return [{'id': school, 'name': name, 'selected': school == selected}
            for school, name in rows]


def link_existing(con, cookie, username, password):
    _, _, owner = session_scope(con, cookie)
    target = school_auth.login(con, username, password)
    if target == owner:
        raise ValueError('这是当前登录账号')
    if can_access(con, owner, target):
        return target
    if school_auth.must_change(con, owner) or school_auth.must_change(con, target):
        raise ValueError('请先更新需要修改的后台密码')
    if con.execute('SELECT 1 FROM school_memberships WHERE school IN (?,?) OR owner_school=?',
                   (owner, target, target)).fetchone():
        raise ValueError('该账号已有圈子关联，请联系超级管理员')
    if not con.execute('SELECT 1 FROM tenants WHERE school=? AND circle IS NOT NULL',
                       (target,)).fetchone():
        raise ValueError('请先完成该圈子的绑定')
    if not visible_school(con, target):
        raise ValueError('该学校已归档')
    con.execute('INSERT INTO school_memberships VALUES (?,?)', (target, owner))
    return target


def switch(con, cookie, target):
    sid, school, owner = session_scope(con, cookie)
    if not can_access(con, owner, target):
        raise ValueError('没有该圈子的后台权限')
    if not visible_school(con, target):
        raise ValueError('该学校已归档')
    if school_auth.must_change(con, owner):
        raise ValueError('请先修改后台密码')
    return rotate_session(con, sid, owner, target) if target != school else sid


def rotate_session(con, sid, owner, target):
    old = con.execute('SELECT expires FROM school_sessions WHERE sid=?', (sid,)).fetchone()
    new = school_auth.create_session(con, target)
    con.execute('UPDATE school_sessions SET expires=? WHERE sid=?', (old[0], new))
    con.execute('INSERT INTO school_session_owners VALUES (?,?)', (new, owner))
    con.execute('DELETE FROM school_sessions WHERE sid=?', (sid,))
    con.execute('DELETE FROM school_session_owners WHERE sid NOT IN (SELECT sid FROM school_sessions)')
    return new
