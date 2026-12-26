"""One-time pairing primitives. The listener must authenticate the QQ event."""

import hashlib
import re
import secrets
import time


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS notification_pair_codes(
        circle TEXT, bot TEXT, digest TEXT, expires INTEGER,
        PRIMARY KEY(circle, bot), UNIQUE(bot, digest))""")
    con.execute("""CREATE TABLE IF NOT EXISTS notification_private_targets(
        circle TEXT, bot TEXT, openid TEXT,
        PRIMARY KEY(circle, bot))""")


def receipt_schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS notification_pair_receipts(
        circle TEXT, bot TEXT, digest TEXT, PRIMARY KEY(circle, bot))""")


def status(con, circle, bot, code, *, now=None):
    schema(con)
    receipt_schema(con)
    digest = _digest(code)
    receipt = con.execute(
        'SELECT digest FROM notification_pair_receipts WHERE circle=? AND bot=?',
        (circle, bot),
    ).fetchone()
    if receipt and receipt[0] == digest and target(con, circle, bot):
        return 'bound'
    now = int(time.time() if now is None else now)
    pending = con.execute(
        'SELECT 1 FROM notification_pair_codes WHERE circle=? AND bot=? AND digest=? AND expires>?',
        (circle, bot, digest, now),
    ).fetchone()
    return 'pending' if pending else 'invalid'


def _digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def issue(con, circle, bot, *, now=None):
    schema(con)
    now = int(time.time() if now is None else now)
    code = f'{secrets.randbelow(9000) + 1000}'
    con.execute('INSERT OR REPLACE INTO notification_pair_codes VALUES(?,?,?,?)',
                (circle, bot, _digest(code), now + 600))
    return code


def accept(con, bot, code, user_openid, *, now=None, circle=None):
    schema(con)
    if not user_openid or len(user_openid) > 128 or len(code) > 64:
        return False
    now = int(time.time() if now is None else now)
    where = 'bot=? AND digest=? AND expires>?'
    args = (bot, _digest(code), now)
    if circle is not None:
        where += ' AND circle=?'
        args += (circle,)
    row = con.execute(
        'DELETE FROM notification_pair_codes WHERE ' + where + ' RETURNING circle', args
    ).fetchone()
    if not row:
        return False
    con.execute('INSERT OR REPLACE INTO notification_private_targets VALUES(?,?,?)',
                (row[0], bot, user_openid))
    receipt_schema(con)
    con.execute('INSERT OR REPLACE INTO notification_pair_receipts VALUES(?,?,?)',
                (row[0], bot, _digest(code)))
    return True


def target(con, circle, bot):
    schema(con)
    row = con.execute(
        'SELECT openid FROM notification_private_targets WHERE circle=? AND bot=?',
        (circle, bot),
    ).fetchone()
    return row[0] if row else None


def clear(con, circle, bot):
    schema(con)
    con.execute('DELETE FROM notification_pair_codes WHERE circle=? AND bot=?', (circle, bot))
    con.execute('DELETE FROM notification_private_targets WHERE circle=? AND bot=?', (circle, bot))
    receipt_schema(con)
    con.execute('DELETE FROM notification_pair_receipts WHERE circle=? AND bot=?', (circle, bot))


def accept_private_event(con, authenticated_bot, event_type, payload, *, now=None, circle=None, school=None):
    """Handle only verified QQ private messages from the bot's existing receiver."""
    if event_type not in {'C2C_MESSAGE_CREATE', 'C2C_MSG_RECEIVE'}:
        return False
    match = re.fullmatch(r'绑定[\s:：]*(?:([A-Za-z0-9_-]{1,80})\.)?([0-9]{4}|[A-Za-z0-9_-]{16})',
                         str(payload.get('content') or '').strip())
    author = payload.get('author')
    openid = author.get('user_openid') if isinstance(author, dict) else None
    expected_prefix = school if school is not None else circle
    if not match or not isinstance(openid, str) or (match[1] and match[1] != expected_prefix):
        return False
    return accept(con, authenticated_bot, match[2], openid, now=now, circle=circle)
