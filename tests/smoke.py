"""Offline integration check of signup and school management against a disposable database."""
from pathlib import Path
import http.client
from contextlib import closing
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import threading

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import run

blocked = []


def offline(event, args):
    if ((event == 'socket.connect' and args[1][0] != '127.0.0.1')
            or (event == 'socket.getaddrinfo' and args[0] != '127.0.0.1')
            or event in ('subprocess.Popen','os.system','urllib.Request')):
        blocked.append(event)
        raise PermissionError('Offline test')


def main():
    if not __debug__:
        raise RuntimeError('Run without -O')
    for k in list(os.environ):
        if k.startswith('HUYOU_'):
            os.environ.pop(k)
    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory() as directory:
        args = run.arguments(['--data-dir',directory,'--no-background'])
        with run.instance_lock(args.data_dir):
            school, initial = run.initialize(args)
            import server
            import bridge
            import registry
            assert Path(bridge.__file__).parent.name == 'huyou-login'
            assert not bridge.configured() and not server.CIRCLE
            assert 'error' == bridge.Session().create()['state']
            with server.connect() as db:
                assert db.execute('select count(*) from settings').fetchone()[0] == 0
            with server.ExclusiveHTTPServer(('127.0.0.1',0),server.Handler) as httpd:
                server.SCHOOL_PORT = args.port = httpd.server_port
                httpd.RequestHandlerClass = run.make_handler(server,args,initial)
                thread = threading.Thread(target=httpd.serve_forever,daemon=True)
                thread.start()
                cookie = ''
                key = ''
                def request(path,body=None,status=200,origin=None):
                    nonlocal cookie
                    with closing(http.client.HTTPConnection('127.0.0.1',args.port,timeout=12)) as conn:
                        headers={'Content-Type':'application/json','Cookie':cookie,
                                 'X-Api-Key':key,'Origin':origin or f'http://127.0.0.1:{args.port}'}
                        conn.request('POST' if body is not None else 'GET',path,
                                     None if body is None else (b'' if not cookie and status in (401,403) and path!=run.LOGIN_PATH and 'username' not in body else json.dumps(body)),headers)
                        response=conn.getresponse()
                        content=response.read().decode()
                        if response.getheader('Set-Cookie'):
                            cookie=response.getheader('Set-Cookie').split(';')[0]
                        assert response.status==status,(path,status,response.status,content[:130] if content.startswith('{"error"') else '')
                        return content
                try:
                    assert json.loads(request('/healthz'))['ok']
                    login_page=request('/')
                    assert 'const first = true' in login_page
                    source_link=re.search(r'https://github\.com/[^/\s]+/u-gateway-community\b',
                                          (ROOT/'README.md').read_text(encoding='utf8'))[0]
                    assert f'href="{source_link}"' in login_page
                    request('/api/overview',{},401)
                    credentials=dict(username='local_admin',password=secrets.token_urlsafe(24))
                    request(run.SETUP_PATH,{},403,'https://other.invalid')
                    request(run.SETUP_PATH,credentials,401)
                    first_reply=json.loads(request(run.SETUP_PATH,dict(**credentials,code=initial.read_text().strip())))
                    assert first_reply['go']=='/setup'
                    assert not initial.exists()
                    request(run.SETUP_PATH,credentials,409)
                    assert '服务有效期' in request('/')
                    page=request('/setup')
                    assert 'data-local-onboarding' in page
                    key=json.loads(re.search(r'const KEY=([^;]+);',page)[1])
                    assert '该实例尚未接通狐友' in request('/api/auth',{'action':'create'},503)
                    assert not registry.access(school)['expires']
                    request('/api/knowledge/list',{},403)
                    request('/api/overview',{})
                    new=secrets.token_urlsafe(20)
                    request('/api/school-password',{'old':credentials['password'],'new_password':new})
                    request(run.LOGOUT_PATH,{})
                    request(run.LOGIN_PATH,credentials,401)
                    credentials['password']=new
                    assert json.loads(request(run.LOGIN_PATH,credentials))['go']=='/'
                    print('PASS local setup, authentication, password change, session, missing credentials, no expiry')
                    # Test the real bound dashboard with a local fixture only. No session is imported.
                    with registry.connect() as db:
                        db.execute("UPDATE tenants SET circle='42' WHERE school=?",(school,))
                        db.execute("UPDATE schools SET name=? WHERE id=?",('本地测试圈',school))
                    server.CIRCLE='42'
                    page=request('/')
                    assert '本地测试圈' in page and '长期有效' in page and '__API_TOKEN__' not in page
                    key=next(k for k in reversed(server.API_KEYS) if k in page)
                    for route in ['overview','notices','school-state','lock-state','comments','knowledge/list']:
                        result=json.loads(request('/api/'+route,{}))
                        assert 'error' not in result,route
                        print('PASS',route)
                    assert f'href="{source_link}"' in page
                    assert 'aria-label="运行提醒"' in page and 'id="bell-btn"' in page
                    assert 'id="tut-btn"' not in page and '/huyou-tutorial/' not in page
                    import notices
                    with registry.connect() as db:
                        first=notices.send(db,school,'管理员会话失效','离线测试',kind='offline_idle:1',sender='system')
                        notices.send(db,school,'匿名发帖队列无可发任务','离线测试',kind='posting_health',sender='system')
                    def reminders(**payload):
                        return json.loads(request('/api/notices',payload))
                    assert reminders()['count']==2
                    assert reminders(action='read',id=first)['count']==1
                    assert reminders(action='read')['count']==0
                    assert len(reminders()['items'])==2
                    print('PASS source links, local alerts, individual and bulk read')
                    entry={'q':'开放时间','a':'工作日','source':'本地测试'}
                    request('/api/knowledge/save',entry)
                    rows=json.loads(request('/api/knowledge/list',{}))['items']
                    assert len(rows)==1 and rows[0]['a']==entry['a']
                    request('/api/knowledge/delete',{'id':rows[0]['id']})
                    assert not json.loads(request('/api/knowledge/list',{}))['items']
                    print('PASS knowledge add, read, delete')
                    request('/api/platform',{},404)
                    with registry.connect() as db:
                        db.execute("UPDATE schools SET suspended=1 WHERE id=?",(school,))
                    request('/api/overview',{},401)
                    assert not blocked,blocked
                    print('PASS local fixture, no external requests')
                finally:
                    httpd.shutdown()
                    thread.join()
if __name__=='__main__':
    main()
