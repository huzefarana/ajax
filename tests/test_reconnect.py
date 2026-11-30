import copy
import json
import os
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from salesflo_qb.config import Config
from salesflo_qb.domain import DataError
from salesflo_qb.salesflo.client import Client
from salesflo_qb.salesflo.reconnect import reconnect, signed_in_location
from salesflo_qb.salesflo import session_store

ORIGIN='https://synthetic.invalid'


def cookie(**values):
    result={'name':'PHPSESSID','value':'SYNTHETIC_SESSION_SECRET','domain':'synthetic.invalid',
            'path':'/OB/','expires':-1,'secure':True,'httpOnly':True}
    result.update(values)
    return result


@pytest.fixture
def config_file(tmp_path):
    path=tmp_path/'config.local.json'
    path.write_text(json.dumps({'origin':ORIGIN,'list_method':'POST','detail_method':'GET',
                                'cookies':{'legacy':'OLD_SECRET'},'headers':{'Cookie':'old=OLD_SECRET','Authorization':'OLD_SECRET'}}))
    return path


def test_cookie_scope_and_expiry_are_preserved_without_personal_browser_data():
    values=[cookie(),cookie(domain='unrelated.invalid'),cookie(path='/OB/login/'),cookie(expires=0),
            cookie(path='/OB/grid/',value='SPECIFIC_PATH_SECRET')]
    scoped=session_store.scoped_cookies(values,ORIGIN)
    assert len(scoped)==2
    client=Client(Config(ORIGIN,'POST','GET',{}, {},browser_cookies=scoped))
    try:
        jar=list(client.session.cookies)
        assert [c.path for c in jar]==['/OB/','/OB/grid/']
        assert all(c.domain=='synthetic.invalid' and c.secure for c in jar)
        assert all(c.expires is None for c in jar)
    finally: client.close()


@pytest.mark.parametrize('change',[{'name':'bad\r\nname'},{'value':'bad\r\nvalue'},{'path':'not-a-path'}])
def test_invalid_cookie_is_rejected_without_revealing_values(change):
    with pytest.raises(DataError) as error: session_store.scoped_cookies([cookie(**change)],ORIGIN)
    assert 'SYNTHETIC_SESSION_SECRET' not in str(error.value)


@pytest.mark.skipif(os.name!='nt',reason='Windows DPAPI is only available on Windows')
def test_windows_protected_session_roundtrip_and_legacy_headers_are_not_reused(config_file):
    original=config_file.read_bytes()
    session_store.save_session(config_file,ORIGIN,[cookie()])
    encrypted=session_store.session_path(config_file).read_bytes()
    assert b'SYNTHETIC_SESSION_SECRET' not in encrypted and encrypted.startswith(session_store.MAGIC)
    config=Config.read(config_file)
    assert config.browser_cookies[0]['value']=='SYNTHETIC_SESSION_SECRET'
    assert config.cookies=={} and 'Cookie' not in config.headers and 'Authorization' not in config.headers
    assert config_file.read_bytes()==original
    assert Config.read(config_file,use_saved_session=False).cookies=={'legacy':'OLD_SECRET'}


def test_bad_protected_session_does_not_fall_back_to_another_legacy_account(config_file):
    session_store.session_path(config_file).parent.mkdir(parents=True,exist_ok=True)
    session_store.session_path(config_file).write_bytes(b'corrupt')
    with pytest.raises(DataError,match='Reconnect'): Config.read(config_file)
    assert Config.read(config_file,use_saved_session=False).origin==ORIGIN


def test_failed_session_replacement_keeps_previous_file(config_file,monkeypatch):
    target=session_store.session_path(config_file)
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_bytes(b'PREVIOUS_PROTECTED_SESSION')
    def fail(*args,**kwargs): raise PermissionError('locked')
    monkeypatch.setattr(Path,'replace',fail)
    with pytest.raises(DataError,match='previous'):
        session_store.save_session(config_file,ORIGIN,[cookie()],protector=lambda data:b'SYNTHETIC_ENCRYPTED_DATA')
    assert target.read_bytes()==b'PREVIOUS_PROTECTED_SESSION'
    assert not list(target.parent.glob('.salesflo-session-*'))


def fake_browser(*, stop=None, closed=False, url=None):
    state={'closed':False,'launch':None,'cookies_urls':None,'navigated':None}
    class Page:
        def __init__(self): self.url='about:blank'
        def goto(self,address,**kwargs): state['navigated']=address; self.url=url or ORIGIN+'/OB/index.php'
        def wait_for_timeout(self,milliseconds):
            if stop is not None: stop.set()
    class Context:
        @property
        def pages(self): return [] if closed else [self.page]
        def set_default_timeout(self,timeout): pass
        def new_page(self): self.page=Page(); return self.page
        def cookies(self,urls): state['cookies_urls']=urls; return [cookie()]
        def close(self): state['closed']=True
    class Chromium:
        def launch_persistent_context(self,profile,**kwargs):
            state['launch']={'profile':profile,**kwargs}
            return Context()
    class Manager:
        def __enter__(self): return SimpleNamespace(chromium=Chromium())
        def __exit__(self,*args): pass
    return Manager,state


def test_browser_signin_saves_without_requesting_invoice_access(config_file,tmp_path,monkeypatch):
    factory,state=fake_browser()
    events=[]
    def no_invoice_access(*args,**kwargs):
        pytest.fail('Sign-in must not request invoice access')
    monkeypatch.setattr(Client,'list',no_invoice_access)
    def save(path,origin,cookies):
        assert events==[]
        events.append('saved')
        assert path==config_file and origin==ORIGIN and cookies==[cookie()]
    result=reconnect(config_file,playwright_factory=factory,saver=save,profile_root=tmp_path/'profiles')
    assert result=={'origin':ORIGIN,'distributors':[]}
    assert events==['saved'] and state['closed']
    assert state['launch']['headless'] is False and state['launch']['channel']=='chrome'
    assert Path(state['launch']['profile']).parent==tmp_path/'profiles'
    assert state['cookies_urls']==[ORIGIN+'/OB/grid/',ORIGIN+'/OB/invoice_reports/']
    assert state['navigated']==ORIGIN+'/OB/login/'


@pytest.mark.parametrize('case',['cancel','close','timeout'])
def test_incomplete_signin_never_overwrites_the_saved_session(config_file,tmp_path,case):
    stop=Event()
    if case=='cancel': stop.set()
    factory,state=fake_browser(closed=case=='close')
    saved=[]
    with pytest.raises(DataError):
        reconnect(config_file,stop=stop,playwright_factory=factory,
                  saver=lambda *args:saved.append(args),profile_root=tmp_path/'profiles',timeout=0 if case=='timeout' else 10)
    assert not saved and state['closed']


def test_browser_still_on_login_waits_for_user_and_can_be_canceled(config_file,tmp_path):
    stop=Event()
    factory,state=fake_browser(stop=stop,url=ORIGIN+'/OB/login/')
    with pytest.raises(DataError,match='canceled'):
        reconnect(config_file,stop=stop,playwright_factory=factory,
                  saver=lambda *a:pytest.fail('Saved cookies before sign-in'),profile_root=tmp_path/'profiles')
    assert state['closed']


def test_session_save_failure_is_reported_and_browser_closed(config_file,tmp_path):
    factory,state=fake_browser()
    def fail_save(*args):
        raise DataError('Could not save the new Salesflo session. The previous saved session was kept.')
    with pytest.raises(DataError,match='Could not save'):
        reconnect(config_file,playwright_factory=factory,saver=fail_save,profile_root=tmp_path/'profiles')
    assert state['closed']


@pytest.mark.parametrize('url,accepted',[(ORIGIN+'/OB/index.php',True), (ORIGIN+'/OB/login/',False),
                                      ('http://synthetic.invalid/OB/index.php',False),
                                      ('https://other.invalid/OB/index.php',False),('about:blank',False)])
def test_only_expected_salesflo_navigation_triggers_the_check(url,accepted):
    assert signed_in_location(url,ORIGIN) is accepted
