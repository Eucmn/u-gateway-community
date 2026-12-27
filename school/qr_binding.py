"""Short-lived, server-side selection state. Handlers call these under the school lock."""
from dataclasses import dataclass
import time

CHOICE_SECONDS = 60
QR_SECONDS = 180
CHECK_GAP = 5


@dataclass
class Scan:
    sid: str
    session: object
    image: str
    last_check: float = float('-inf')

    def active(self):
        return 0 <= time.monotonic() - self.session.created < QR_SECONDS

    def current(self, sid):
        return self.sid == sid and self.active()

    def result(self):
        return {'state':'waiting','image':self.image,
                'remaining':max(1,int(QR_SECONDS - (time.monotonic() - self.session.created)))}

    def check(self):
        now = time.monotonic()
        if now - self.last_check < CHECK_GAP:
            return {'state':'waiting','message':'刚刚已检查，请在手机上确认后再试。'}
        self.last_check = now
        return self.session.poll()


def forget(session):
    session._binding_choices = None


def selection(entries):
    """Only expose the verified circle IDs and names to the setup page."""
    return {'items':[{'id':k,'name':v} for k,v in entries.items()]}


def cached(session, sid):
    entry = getattr(session,'_binding_choices',None)
    if not entry or not sid or not session.authorized or not session.uid:
        return None
    owner, uid, since, choices = entry
    if owner != sid or uid != str(session.uid) or not 0 <= time.monotonic() - since < CHOICE_SECONDS:
        return None
    return choices


def choices(session, sid):
    """One short-lived list for the selecting administrator. No stale fallback."""
    current = cached(session,sid)
    if current is not None:
        return current
    forget(session)
    if not sid or not session.authorized or not session.uid:
        raise ValueError('请先用狐友管理员账号扫码。')
    uid = str(session.uid)
    reply = session.core('/circle/manage/joined/list/v20', {'score':0,'count':100})
    if (not isinstance(reply,dict) or reply.get('status') != 100000
            or not isinstance(reply.get('data'),dict) or not isinstance(reply['data'].get('list'),list)
            or not session.authorized or str(session.uid) != uid):
        raise ValueError('未能确认管理权限，未绑定圈子。')
    entries = {}
    for item in reply['data']['list']:
        if not isinstance(item,dict):
            raise ValueError('管理圈子列表不完整，未绑定圈子。')
        ident = str(item.get('circleId') or '')
        if not (ident.isascii() and ident.isdigit() and len(ident) <= 30 and int(ident) > 0):
            raise ValueError('管理圈子编号无效，未绑定圈子。')
        entries[ident] = str(item.get('circleName') or ident)
    session._binding_choices = (sid,uid,time.monotonic(),entries)
    return entries
