PAUSED=True
MESSAGE='本实例不支持填充号操作。'
def admin(session,actor):
    return bool(session.authorized and session.uid and str(actor)==str(session.uid))
