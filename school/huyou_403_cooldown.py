"""Passive upstream diagnostics and startup staggering. No shared stop state."""
import hashlib,time
from contextlib import contextmanager

_list_denied=False

def list_restricted():
    return _list_denied

def observed(path, ok):
    global _list_denied
    if path=='/circle/bump/user/list/v20':
        _list_denied=not ok

def startup_delay(school, window=180):
    digest = hashlib.sha256(str(school).encode('utf-8')).digest()
    return int.from_bytes(digest[:8], 'big') % max(1, int(window))


def startup_wait(school, window=180):
    import threading
    thread=threading.current_thread()
    key=school if thread is threading.main_thread() else str(school)+':'+thread.name
    time.sleep(startup_delay(key, window))
# Only the HTTP handler can opt into this thread-local scope.
from contextvars import ContextVar
_foreground = ContextVar('huyou_interactive', default=False)

@contextmanager
def interactive():
    token = _foreground.set(True)
    try:
        yield
    finally:
        _foreground.reset(token)

def foreground():
    return _foreground.get()

def report_denial(exc, path):
    observed(path,False)
    headers = exc.headers or {}
    # No request parameters, body, cookies or credentials in logs.
    typ = str(headers.get("Content-Type", "")).split(";")[0][:45]
    server = str(headers.get("Server", ""))[:45]
    route = path.split("?")[0] if path in {
        "/circle/bump/user/list/v20","/circle/show/v21","/v8/login/qrcode/create",
        "/circle/manage/joined/list/v20","/v6/users/show_reduced"} else "other"
    print("[upstream403]", "manual" if foreground() else "background",route,
          "type=",repr(typ),"server=",repr(server),"retry_after=",repr(str(headers.get("Retry-After",""))[:32]),flush=True)

