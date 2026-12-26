"""Local-only integration of posting guards, school library and the receiving client."""
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from test_qq_callback import application, offline, run, BLOCKED, ORIGIN


def main():
    if not __debug__:
        raise RuntimeError('Run without -O')
    for name in list(os.environ):
        if name.startswith('HUYOU_'):
            del os.environ[name]
    sys.addaudithook(offline)
    credentials = {'username':'school_admin', 'password':secrets.token_urlsafe(24)}
    token = secrets.token_urlsafe(36)
    with tempfile.TemporaryDirectory() as directory, run.instance_lock(Path(directory)):
        with application(directory, ORIGIN, credentials) as (school, client):
            import bridge
            import server
            import collector
            from channel_submission import PATH
            page = client.request('/')
            assert 'window.localAdminId=' in page and '投稿到 QQ 频道' in page
            assert not any(tag in page for tag in ['总后台','频道采集','每日早报','普通发帖','__ADMIN_LOGOUT__'])
            for old in ('platform','channel-source','credit','morning-brief','workspaces'):
                client.request('/api/'+old,{},status=404)
            act = client.request('/api/activity',{})
            assert not act.get('enabled') and act.get('anonymous_use_admin')
            for field,value in [('enabled',True), ('normal_daily_limit',1), ('anonymous_use_admin',False)]:
                client.request('/api/config',dict(scope='posting', save=True,value={field:value}),status=400)
            client.request('/api/hot-topics',dict(action='manual',kind='anonymous',contents=['操场几点开放？']))
            print('PASS single school, old routes absent, normal posting blocked, manual intake')
            ui = '/api/qq-submission'
            assert client.request(ui,{})['posts']==[]
            with server.connect() as con:
                collector.schema(con)
                for circle,ident in [('42','123456'),('99','789012'),('42','123457')]:
                    item = dict(id=ident,content='本地样本 '+ident,author='never-export',author_name='private-name',
                                images=[{'url':'https://photo.cdn.sohucs.com/sample.jpg'}, {'url':'https://example.org/test'}])
                    con.execute('INSERT INTO circle_posts VALUES(?,?,?,?)',(circle,ident,json.dumps(item),5))
            def receive(action='list',status=200,auth=token,**fields):
                return client.request(PATH,dict(action=action, **fields),callback=True,
                                      headers={'Authorization':'Bearer '+auth},status=status)
            receive(status=403)
            assert not client.request(ui,{})['connected']
            os.environ['HUYOU_SUBMISSION_TOKEN']=token
            receive(status=403,auth='x'*48)
            client.request(PATH,dict(action='list'),status=403,headers={'Authorization':'Bearer '+token})
            assert not receive()['posts']
            state=client.request(ui,{})
            assert state['connected'] and len(state['posts'])==2
            post=state['posts'][0]
            assert len(post['images'])==1
            for forbidden in ('bot_config','huyou_status','import','publish'):
                receive(forbidden,400)
            receive(school='another-school',status=400)
            print('PASS receiver off by default, wrong token, browser, other school, unrelated actions denied')
            data=dict(action='submit',feed=post['id'],confirmed=True,content=post['content'],images=post['images'])
            client.request(ui,data,status=400)
            with patch.object(bridge,'SESSION',SimpleNamespace(authorized=True,uid='12345')):
                for override in [dict(confirmed=False),dict(content='changed'),dict(feed='789012')]:
                    client.request(ui,{**data,**override},status=400)
                client.request(ui,data)
                client.request(ui,data)
                result=receive(school=school)
                assert len(result['posts'])==1 and result['posts'][0]['id']==post['id']
                assert not any(x in json.dumps(result) for x in ('never-export','private-name',token,'789012'))
                images=receive('images',feed_ids=[post['id'],'789012'])['items']
                assert len(images)==1 and images[0]['images']==post['images']
                client.request(ui,{'action':'withdraw','feed':post['id']})
                assert not receive()['posts']
                client.request(ui,data)
                with server.connect() as con:
                    con.execute("UPDATE circle_posts SET value=? WHERE id=?",(json.dumps(dict(id=post['id'],content='changed')),post['id']))
                assert not receive()['posts']
                assert not receive('images',feed_ids=[post['id']])['items']
            assert not BLOCKED,BLOCKED
            print('PASS explicit approval, deduplication, one-way text and images, identity redaction, withdrawal and edit invalidation')


if __name__=='__main__':
    main()
