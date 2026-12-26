PAUSED=True
MESSAGE='功能暂不可用，请联系超级管理员。'
def admin(session,actor):
    return bool(session.authorized and session.uid and str(actor)==str(session.uid))
