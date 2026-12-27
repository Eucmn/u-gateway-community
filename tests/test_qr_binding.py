"""Offline QR and initial binding scenarios. No live client credentials or external traffic."""
from collections import Counter
import html
import json
import os
from pathlib import Path
import re
import secrets
import sys
import tempfile
import threading
from unittest.mock import patch
from test_qq_callback import Client, run, offline, BLOCKED


def check_guide(page, fields):
    # Capture exactly what is copied, including the manual clipboard fallback.
    prompt=html.unescape(re.search(r'<textarea id="manual-copy"[^>]*>(.*?)</textarea>',page,re.S)[1])
    assert 'writeText(area.defaultValue)' in page and 'area.value=area.defaultValue' in page
    assert '意见反馈' in page and '没有查到公开的自助领取入口' in page
    assert '本实例原有的私有配置' in prompt and '不要调用狐友接口' in prompt
    assert 'run.py' in prompt and 'compose.yaml' in prompt and '密钥管理器' in prompt
    assert '私下填写' in prompt and '不要覆盖已有值' in prompt
    assert re.findall(r'^- (HUYOU_\w+) ←',prompt,re.M)==list(fields)
    assert re.findall(r'\$env:(HUYOU_\w+) = Read-Host -MaskInput',page)==list(fields)
    assert re.findall(r'&& export (HUYOU_\w+)',html.unescape(page))==list(fields)
    blanks=re.findall(r'<pre class="command"><code>(.*?)</code></pre>',page,re.S)
    assert blanks[-1].splitlines()==[k+'=' for k in fields]
    assert json.loads(re.search(r'const KEY=([^;]+);',page)[1]) not in prompt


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
                assert 'HUYOU_' not in a.request('/setup')
                a.login(credentials,code_path)
                b.login(credentials,code_path)
                auth='/api/auth'
                create={'action':'create'}
                poll={'action':'poll'}
                bind='/api/bind-circle'
                listing='/api/circles'
                assert '尚未接通狐友' in a.request(auth,create,status=503)['error']
                guide=a.request('/setup')
                assert 'id="qr"' not in guide and 'data-client-guide' in guide and '还缺 3 项' in guide
                assert all(key in guide for key in bridge.CLIENT_FIELDS)
                assert 'docker compose up -d --force-recreate school' in guide and 'run.py' in guide
                check_guide(guide,bridge.CLIENT_FIELDS)
                print('PASS first setup names all missing fields only after local authentication')

                sample={k:secrets.token_hex(12) for k in bridge.CLIENT_FIELDS}
                for key in bridge.CLIENT_FIELDS:
                    with patch.dict(os.environ,{**sample,key:'  '}):
                        assert bridge.missing_client_fields()==(key,) and not bridge.configured()
                        guide=a.request('/setup')
                        assert '还缺 1 项' in guide and 'id="qr"' not in guide
                        assert [k for k in bridge.CLIENT_FIELDS if k in guide]==[key]
                        check_guide(guide,[key])
                        assert not any(v in guide for v in sample.values())
                        assert '该实例尚未接通狐友' in a.request(auth,create,status=503)['error']
                    with patch.dict(os.environ,{key:sample[key]}):
                        guide=a.request('/setup')
                        assert key not in guide and sample[key] not in guide
                        check_guide(guide,[k for k in bridge.CLIENT_FIELDS if k!=key])
                print('PASS all missing-field combinations, copy instructions, PowerShell/Bash/Compose examples, no secrets')

                calls=Counter()
                example={'circleId':'42','circleName':'示例校园','extra':'not-for-browser'}
                memberships=[example,{'circleId':'58','circleName':'第二校园'}]
                expected=[{'id':'42','name':'示例校园'},{'id':'58','name':'第二校园'}]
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
                    assert '另一登录会话' in b.request(auth,create,status=409)['error']
                    assert b.request(auth,poll)['state']=='expired'
                    assert calls==Counter(qr=1,init=2)
                    assert a.request(auth,poll)['state']=='waiting'
                    assert a.request(auth,poll)['state']=='waiting' and calls['check']==1
                    server.PENDING_AUTH.last_check-=6
                    assert a.request(auth,poll)=={'state':'authorized','items':expected}
                    with patch.dict(os.environ,{'HUYOU_CLIENT_SECRET':''}):
                        guide=a.request('/setup')
                        assert '还缺 1 项' in guide and 'id="circles"' not in guide
                        a.request(listing,{'refresh':True},status=503)
                        a.request(bind,{'circle_id':'42'},status=503)
                        assert not server.CIRCLE and bridge.SESSION.authorized
                    assert a.request(auth,poll)['state']=='expired'
                    print('PASS local session isolation, double-click reuse, bounded manual checks')
                    assert a.request(listing,{})['items']==expected
                    assert a.request(listing,{'refresh':True})['items'][0]['id']=='42'
                    assert b.request(listing,{})['refresh_required']
                    b.request(bind,{'circle_id':'42'},status=409)
                    a.request(bind,{'circle_id':'99'},status=403)
                    assert not server.CIRCLE
                    assert a.request(bind,{'circle_id':'42'})['ok']
                    a.request(bind,{'circle_id':'42'},status=409)
                    assert registry.info(school)['circle']=='42'
                    assert registry.info(school)['name']=='示例校园'
                    with patch.dict(os.environ,{'HUYOU_APP_ID':''}):
                        guide=a.request('/setup')
                        assert '已绑定的圈子会保留' in guide and 'id="switch"' not in guide
                        assert 'id="qr"' not in guide and 'id="refresh"' not in guide
                        assert bridge.SESSION.authorized and registry.info(school)['circle']=='42'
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
                    memberships.append(example)
                    a.request(auth,create)
                    server.PENDING_AUTH.session.created-=181
                    assert a.request(auth,poll)['state']=='expired'
                    assert b.request(auth,create)['state']=='waiting'
                    assert a.request(auth,poll)['state']=='expired'
                    rebound=b.request(auth,poll)
                    assert rebound['state']=='authorized' and 'items' not in rebound
                    assert registry.info(school)['circle']=='42'
                    print('PASS expired QR releases slot, reauthorization does not expose selection or change circle')
                    a.request(auth,create)
                    b.request(run.LOGOUT_PATH,{})
                    assert server.PENDING_AUTH is not None
                    a.request(run.LOGOUT_PATH,{})
                    assert server.PENDING_AUTH is None and bridge.SESSION.authorized
                    print('PASS local logout clears only its own pending QR and retains the verified account')
                assert not BLOCKED, BLOCKED
            finally:
                httpd.shutdown()
                thread.join()


if __name__=='__main__':
    main()
