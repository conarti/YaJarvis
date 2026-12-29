"""Offline GitHub delivery checks. Disposable keys and a fake gh executable only."""
import base64
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('feed', Path(__file__).with_name('neon-feed.py'))
feed = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(feed)
COMMIT = 'a' * 40

FAKE_GH = r'''#!/usr/bin/env python3
import base64,hashlib,json,os,sys
from pathlib import Path
path=Path(os.environ['FAKE_GH_STATE']);s=json.loads(path.read_text());a=sys.argv[1:]
s['calls'].append(a)
def done(value, binary=False):
    path.write_text(json.dumps(s))
    sys.stdout.buffer.write(value if binary else json.dumps(value).encode());sys.exit(0)
def option(flag):return a[a.index(flag)+1]
repo='conarti/YaJarvis';base='https://github.com/'+repo
if a[0]=='api':
    assert option('--hostname')=='github.com' and option('--method')=='GET'
    endpoint=a[5];assert endpoint.startswith('repos/'+repo)
    tail=endpoint[len('repos/'+repo):].lstrip('/')
    if not tail:done(dict(full_name=s.get('repo',repo),private=False,archived=False,html_url=base))
    if tail.startswith('commits/'):done(dict(sha=s.get('commit',tail.split('/')[-1])))
    if tail=='releases?per_page=100':done([s['releases']]+([[dict(id=22,tag_name='neon-family-2')]] if s.get('newer_page') else []))
    if tail=='git/matching-refs/tags/neon-family-':done([s['refs']])
    if tail.startswith('git/tags/'):done(dict(object=dict(type='commit',sha=s.get('peeled','a'*40))))
    if tail.startswith('releases/assets/'):
        name=s['ids'][tail.split('/')[-1]]
        data=base64.b64decode(s['data'][name]);done(data+b'corrupt' if s.get('corrupt') else data,True)
    if tail.endswith('/assets?per_page=100'):
        result=[]
        for id,name in s['ids'].items():
            raw=base64.b64decode(s['data'][name]);result.append(dict(id=int(id),name=name,state='uploaded',size=len(raw),digest='sha256:'+hashlib.sha256(raw).hexdigest(),browser_download_url=base+'/releases/download/'+('untagged-synthetic' if s.get('untagged') and s['releases'][0]['draft'] else 'neon-family-1')+'/'+name))
        if s.get('extra') and result:result.append(dict(result[0],id=99,name='secret.txt'))
        done([result])
    if tail=='releases/11':done(s['releases'][-1])
    raise SystemExit('unexpected endpoint '+tail)
assert option('--repo')=='github.com/'+repo
assert '--clobber' not in a
if a[:2]==['release','create']:
    assert '--draft' in a and '--latest=false' in a and '--prerelease=false' in a
    assert option('--target')=='a'*40
    s['releases'].append(dict(id=11,tag_name=a[2],target_commitish=option('--target'),draft=True,prerelease=False,html_url=base+'/releases/tag/'+('untagged-synthetic' if s.get('untagged') else a[2])));done(b'',True)
if a[:2]==['release','upload']:
    assert s['releases'][-1]['draft']
    for number,name in enumerate(a[a.index('--')+1:],1):
        assert name=='stable.json' or name=='jarvisd' or name=='telegram.zip'
        s['data'][name]=base64.b64encode(Path(name).read_bytes()).decode();s['ids'][str(number)]=name
    if s.get('race'):s['releases'].append(dict(id=22,tag_name='neon-family-2'))
    done(b'',True)
if a[:2]==['release','edit']:
    assert '--draft=false' in a and '--latest=false' in a and '--prerelease=false' in a
    assert s['data'] and s['releases'][-1]['draft']
    s['releases'][-1]['draft']=False
    s['releases'][-1]['html_url']=base+'/releases/tag/'+a[2]
    if not s['refs']:s['refs']=[dict(ref='refs/tags/'+a[2],object=dict(type='commit',sha='a'*40))]
    done(b'',True)
raise SystemExit('unexpected gh call')
'''


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='feed-test-')
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.key = self.base / 'disposable-key.pem'
        self.pub = self.base / 'owner-public.pem'
        subprocess.run(['openssl','genpkey','-algorithm','Ed25519','-out',self.key],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        subprocess.run(['openssl','pkey','-in',self.key,'-pubout','-out',self.pub],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        self.der = feed.public_der(self.pub)
        self.local = self.base / 'local';self.local.mkdir()
        self.payload = self.bundle(1)
        self.bin = self.base/'bin';self.bin.mkdir()
        (self.bin/'gh').write_text(FAKE_GH);(self.bin/'gh').chmod(0o755)
        self.state = self.base/'gh-state.json'
        self.save(dict(calls=[],releases=[],refs=[],ids={},data={}))
        environment=patch.dict(os.environ,PATH=str(self.bin)+os.pathsep+os.environ['PATH'],FAKE_GH_STATE=str(self.state))
        environment.start();self.addCleanup(environment.stop)

    def load(self):return json.loads(self.state.read_text())
    def save(self,state):self.state.write_text(json.dumps(state))
    def set_state(self,**kwargs):
        state=self.load();state.update(kwargs);self.save(state)
    def sign(self,value):
        source=self.base/'message';payload=json.dumps(value,separators=(',',':')).encode();source.write_bytes(payload)
        signature=subprocess.check_output(['openssl','pkeyutl','-sign','-rawin','-inkey',self.key,'-in',source])
        return json.dumps(dict(payload=base64.b64encode(payload).decode(),signature=base64.b64encode(signature).decode())).encode()
    def bundle(self,number):
        release=self.local/str(number);release.mkdir();core=b'synthetic checked core'
        (release/'jarvisd').write_bytes(core)
        payload=dict(schema_version=1,approved=True,release_id=number,version='0.11.7-neon.25',models=['midi'],arch='arm64',modules=[],plugins=[],core=dict(url=f'{feed.BASE}/neon-family-{number}/jarvisd',sha256=hashlib.sha256(core).hexdigest(),bytes=len(core)))
        self.write(payload);return payload
    def write(self,payload):
        raw=self.sign(payload);(self.local/'stable.json').write_bytes(raw);(self.local/str(payload['release_id'])/'manifest.json').write_bytes(raw)
    def deliver(self):feed.upload(self.local,self.pub,1,COMMIT)
    def mutations(self):return [a for a in self.load()['calls'] if a[0]=='release']

    def test_validation_is_offline(self):
        feed.validate(self.local,self.der,1)
        self.assertEqual(self.load()['calls'],[])
        result=subprocess.run(['python3',feed.__file__,self.local,'--public-key',self.pub,'--approve','1'],capture_output=True,check=True)
        self.assertIn(b'Validation only',result.stdout);self.assertEqual(self.load()['calls'],[])

    def test_success_only_allowlisted_assets_draft_then_verified_publish(self):
        plugin=b'synthetic zip bytes';(self.local/'1/telegram.zip').write_bytes(plugin)
        self.payload['plugins']=[dict(id='telegram',version='1.0',repo='owner/telegram',url=feed.BASE+'/neon-family-1/telegram.zip',sha256=hashlib.sha256(plugin).hexdigest(),bytes=len(plugin))];self.write(self.payload)
        self.deliver();state=self.load()
        self.assertFalse(state['releases'][0]['draft'])
        self.assertEqual(set(state['data']),{'jarvisd','stable.json','telegram.zip'})
        self.assertEqual([a[1] for a in self.mutations()],['create','upload','edit'])
        for a in self.mutations():self.assertNotIn('--clobber',a)
        before=copy.deepcopy(state['data'])
        with self.assertRaises(ValueError):self.deliver()
        self.assertEqual(self.load()['data'],before)
        self.assertEqual(len(self.mutations()),3)

    def test_ten_retained_plugins_upload_only_core_and_stable(self):
        files={'plugin.json':'a'*64,'main.lua':'b'*64}
        self.payload['version']='0.11.7+neon.25'
        self.payload['retained']=[dict(id='retained-'+str(i),version='1.0',files=files) for i in range(10)]
        self.write(self.payload);self.deliver()
        self.assertEqual(set(self.load()['data']),{'jarvisd','stable.json'})

    def test_retained_schema_identity_and_vpn_requirements(self):
        valid=dict(id='vpn',version='1.0',files={name:'a'*64 for name in ('plugin.json','plugin','xray','geoip.dat','geosite.dat')})
        self.payload['retained']=[valid];self.write(self.payload);feed.validate(self.local,self.der,1)
        variants=[]
        bad=copy.deepcopy(valid);del bad['files']['xray'];variants.append([bad])
        bad=copy.deepcopy(valid);bad['files']['settings.json']='b'*64;variants.append([bad])
        bad=copy.deepcopy(valid);bad['files']['plugin.json']='invalid';variants.append([bad])
        variants.append([valid,valid]);variants.append([dict(valid,id='pc-control')])
        variants.append([dict(valid,id='plugin-'+str(i)) for i in range(65)])
        for retained in variants:
            self.payload['retained']=retained;self.write(self.payload)
            with self.assertRaises(ValueError):feed.validate(self.local,self.der,1)
        self.assertEqual(self.load()['calls'],[])

    def test_bad_approval_signature_urls_hash_and_extra_files(self):
        with self.assertRaises(ValueError):feed.validate(self.local,self.der,2)
        envelope=json.loads((self.local/'stable.json').read_bytes());envelope['signature']=base64.b64encode(b'x'*64).decode();(self.local/'stable.json').write_text(json.dumps(envelope))
        with self.assertRaises(ValueError):self.deliver()
        for url in ('https://stable.midi.belouscloud.ru/stable/1/jarvisd',feed.BASE+'/neon-family-2/jarvisd',feed.BASE+'/neon-family-1/jarvisd?x=1',feed.BASE.replace('conarti','other')+'/neon-family-1/jarvisd'):
            bad=copy.deepcopy(self.payload);bad['core']['url']=url;self.write(bad)
            with self.assertRaises(ValueError):self.deliver()
        self.write(self.payload);(self.local/'1/extra').write_text('private')
        with self.assertRaises(ValueError):self.deliver()
        (self.local/'1/extra').unlink();(self.local/'1/jarvisd').write_bytes(b'changed')
        with self.assertRaises(ValueError):self.deliver()
        self.assertEqual(self.mutations(),[])

    def test_symlink_and_duplicate_json_rejected(self):
        (self.local/'1/jarvisd').unlink();(self.local/'1/jarvisd').symlink_to(self.pub)
        with self.assertRaises(ValueError):self.deliver()
        with self.assertRaises(ValueError):feed.decode(b'{"approved":true,"approved":false}')
        self.assertEqual(self.mutations(),[])

    def test_repository_commit_and_tag_are_pinned(self):
        for bad in (dict(repo='other/YaJarvis'),dict(commit='b'*40),dict(refs=[dict(ref='refs/tags/neon-family-1',object=dict(type='commit',sha='b'*40))])):
            state=dict(calls=[],releases=[],refs=[],ids={},data={});state.update(bad);self.save(state)
            with self.assertRaises(ValueError):self.deliver()
            self.assertEqual(self.mutations(),[])
        for bad in ('main','a'*39,'A'*40,'a'*40+';echo'):
            with self.assertRaises(ValueError):feed.upload(self.local,self.pub,1,bad)
        self.assertEqual(self.mutations(),[])

    def test_existing_draft_published_release_and_newer_tag_block(self):
        for changes in (dict(releases=[dict(id=99,tag_name='neon-family-1',draft=True)]),dict(releases=[dict(id=99,tag_name='neon-family-1',draft=False)]),dict(releases=[dict(id=99,tag_name='neon-family-2')]),dict(refs=[dict(ref='refs/tags/neon-family-2',object=dict(type='commit',sha=COMMIT))])):
            state=dict(calls=[],releases=[],refs=[],ids={},data={});state.update(changes);self.save(state)
            with self.assertRaises(ValueError):self.deliver()
            self.assertEqual(self.mutations(),[])

    def test_annotated_tag_is_peeled(self):
        self.set_state(refs=[dict(ref='refs/tags/neon-family-1',object=dict(type='tag',sha='b'*40))])
        self.deliver();self.assertFalse(self.load()['releases'][0]['draft'])

    def test_draft_service_url_is_accepted_only_before_publish(self):
        self.set_state(untagged=True)
        self.deliver()
        self.assertFalse(self.load()['releases'][0]['draft'])

    def test_bad_download_or_extra_asset_leaves_unpublished_draft(self):
        for mode in ('corrupt','extra'):
            state=dict(calls=[],releases=[],refs=[],ids={},data={});state[mode]=True;self.save(state)
            with self.assertRaises(ValueError):self.deliver()
            self.assertTrue(self.load()['releases'][0]['draft'])
            self.assertEqual([a[1] for a in self.mutations()],['create','upload'])

    def test_newer_release_on_later_page_blocks_before_draft(self):
        self.set_state(newer_page=True)
        with self.assertRaises(ValueError):self.deliver()
        self.assertEqual(self.mutations(),[])

    def test_newer_release_appearing_after_upload_blocks_publish(self):
        self.set_state(race=True)
        with self.assertRaises(ValueError):self.deliver()
        self.assertTrue(self.load()['releases'][0]['draft'])
        self.assertEqual([a[1] for a in self.mutations()],['create','upload'])

    def test_failure_after_draft_cannot_be_automatically_retried(self):
        self.set_state(corrupt=True)
        with self.assertRaises(ValueError):self.deliver()
        before=len(self.mutations());self.set_state(corrupt=False)
        with self.assertRaises(ValueError):self.deliver()
        self.assertEqual(len(self.mutations()),before)

    def test_cli_requires_explicit_upload_commit_and_rejects_old_transport(self):
        for extra in (['--target-commit',COMMIT],['--upload'],['--ssh-alias','host'],['--ssh-config','file'],['--receive']):
            result=subprocess.run(['python3',feed.__file__,self.local,'--public-key',self.pub,'--approve','1',*extra],capture_output=True)
            self.assertNotEqual(result.returncode,0)
        self.assertEqual(self.load()['calls'],[])


if __name__=='__main__':unittest.main()
