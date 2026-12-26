"""Offline QR and initial binding scenarios. No live client credentials or external traffic."""
from collections import Counter
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
from unittest.mock import patch
from test_qq_callback import Client, run, offline, BLOCKED


def main():
    if not __debug__:
        raise RuntimeError('Run without -O')
    for name in list(os.environ):
        if name.startswith('HUYOU_'):
            del os.environ[name]
    sys.addaudithook(offline)
    with tempfile.TemporaryDirectory() as directory, run.instance_lock(Path(directory)):
        args = run.arguments(['--data-dir',directory,'--no-background'])
        school, code_path = run.initialize(args)
        import server
        import registry
        import bridge
        with server.ExclusiveHTTPServer(('127.0.0.1',0), server.Handler) as httpd:
            args.port = server.SCHOOL_PORT = httpd.server_port
            httpd.RequestHandlerClass = run.make_handler(server,args,code_path)
            thread=threading.Thread(target=httpd.serve_forever,kwargs={'poll_interval':.05},daemon=True)
            thread.start()
            try:
                credentials={'username':'qr_user','password':secrets.token_urlsafe(24)}
                a, b = Client(args), Client(args)
                a.login(credentials,code_path)
                b.login(credentials,code_path)
                auth='/api/auth'
                create={'action':'create'}
                poll={'action':'poll'}
                bind='/api/bind-circle'
                listing='/api/circles'
                assert '尚未接通狐友' in a.request(auth,create,status=503)['error']
                assert 'id="qr"' not in a.request('/setup')
                print('PASS fresh unconfigured installation reports unavailable, no upstream access')

                calls=Counter()
                example={'circleId':'42','circleName':'示例校园'}
                memberships=[example]
                def offline_core(self,path,params=None,**kwargs):
                    if 'qrcode' in path:
                        calls['qr']+=1
                        data={'serialno':str(calls['qr']),'codeBase64':'b2ZmbGluZQ=='}
                    elif 'show_reduced' in path:
                        calls['profile']+=1
                        data={'userId':'888'}
                    elif 'joined/list' in path:
                        calls['list']+=1
                        data={'list':memberships}
                    else:
                        raise AssertionError('unexpected call')
                    return {'status':100000,'data':data}

                def transport(self,url,data=None,*args,**kwargs):
                    if data is None:
                        calls['init']+=1
                        return b''
                    calls['check']+=1
                    return json.dumps({'code':100 if calls['check']==1 else 0}).encode()

                with patch.dict(os.environ, {k:secrets.token_hex(12) for k in
                        ('HUYOU_APP_ID','HUYOU_CLIENT_ID','HUYOU_CLIENT_SECRET')}), \
                     patch.object(bridge.Session,'core',offline_core), \
                     patch.object(bridge.Session,'request',transport), \
                     patch.object(bridge.Session,'cookies',return_value={'pchytk':'fixture','pchypp':'fixture'}):
                    page=a.request('/setup')
                    assert 'id="qr"' in page and 'HUYOU_' not in page and 'setInterval' not in page
                    first=a.request(auth,create)
                    assert first['image'] == a.request(auth,create)['image'] and calls['qr']==1
                    assert b.request(auth,poll)['state']=='expired'
                    assert a.request(auth,poll)['state']=='waiting'
                    assert a.request(auth,poll)['state']=='waiting' and calls['check']==1
                    server.PENDING_AUTH.last_check-=6
                    assert a.request(auth,poll)['state']=='authorized'
                    assert a.request(auth,poll)['state']=='expired'
                    print('PASS local session isolation, double-click reuse, bounded manual checks')
                    assert a.request(listing,{})['items']==[{'id':'42','name':'示例校园'}]
                    assert a.request(listing,{'refresh':True})['items'][0]['id']=='42'
                    assert b.request(listing,{})['refresh_required']
                    b.request(bind,{'circle_id':'42'},status=409)
                    a.request(bind,{'circle_id':'99'},status=403)
                    assert not server.CIRCLE
                    assert a.request(bind,{'circle_id':'42'})['ok']
                    a.request(bind,{'circle_id':'42'},status=409)
                    assert registry.info(school)['circle']=='42'
                    assert registry.info(school)['name']=='示例校园'
                    assert calls==Counter(qr=1,init=2,check=2,profile=1,list=1),calls
                    print('PASS selected school persisted, only one simulated circle read, no implicit resubmission')
                    prior=bridge.SESSION
                    memberships.clear()
                    a.request(auth,create)
                    a.request(auth,poll,status=403)
                    assert bridge.SESSION is prior and server.PENDING_AUTH is None
                    a.request(auth,create)
                    a.request(auth,{'action':'logout'})
                    assert a.request(auth,poll)['state']=='expired'
                    assert not bridge.SESSION.authorized
                    print('PASS wrong account rejected, previous account preserved, logout cancels pending QR')
                assert not BLOCKED, BLOCKED
            finally:
                httpd.shutdown()
                thread.join()


if __name__=='__main__':
    main()
