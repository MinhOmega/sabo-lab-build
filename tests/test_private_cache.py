import hashlib
import contextlib
import io
import json
import os
import pathlib
import random
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import types
import unittest
import urllib.error
from unittest import mock
sys.path.insert(0,str(pathlib.Path(__file__).parents[1]/'scripts'))
import private_cache as cache
SHA='a'*40

def config(compression='gzip'):return {'schema':1,'key':'b'*64,'platform':'windows','target':'x86_64-pc-windows-msvc','workspaceNames':['desktop','desktop_lib','sabo-core','sabo_core','sabo-doctor','sabo_doctor','fake-agent','fake_agent'],'compression':compression,'tag':'ci-deps-cache-v1-windows-'+('b'*32)}
def write(p,data=b'fixture'):
 p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);return p
class CacheTests(unittest.TestCase):
 def test_local_workspace_and_automatic_target_names_are_detected(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'crates/a/Cargo.toml',b'[package]\nname="sabo-core"\nversion="0.1.0"\n[lib]\nname="private_alias"\n');write(root/'crates/a/src/bin/sabo-doctor.rs');write(root/'crates/a/tests/fake-agent.rs')
   names=cache.workspace_names(root)
   for name in ('sabo-core','sabo_core','private_alias','sabo-doctor','sabo_doctor','fake-agent','fake_agent'):self.assertIn(name,names)
 def test_workspace_outputs_source_signing_bundles_and_windows_path_escapes_are_forbidden(self):
  c=config()
  for name in ['source/apps/main.rs','credentials.toml','target/release/app.exe','target/release/bundle/nsis/app.exe','target/debug/deps/libdesktop_lib-ab.rlib','target/debug/deps/libDESKTOP_LIB-ab.rlib','target/debug/deps/sabo_doctor-ab.exe','target/debug/.fingerprint/sabo-core-ab/lib-a','target/debug/build/desktop-ab/out/key','target/debug/deps/../escape','target/debug/deps/.. /escape','target/debug/deps/CON.txt','target\\debug\\deps\\file','target/debug/deps/a:stream','target//debug/deps/a','target/./debug/deps/a','registry/credentials/token','registry/src/x/.git/config','registry/src/index/serde/src/lib.rs','target/aarch64-apple-darwin/release/deps/libserde-ab.rlib']:
   self.assertFalse(cache.allowed(name,c),name)
  for name in ['target/debug/deps/libserde-ab.rlib','target/x86_64-pc-windows-msvc/release/deps/libtauri-ab.rlib','target/debug/.fingerprint/serde-ab/lib-serde','target/debug/build/libsqlite3-sys-ab/out/sqlite.lib','registry/cache/index/serde.crate','registry/index/index.crates.io-1/.cache/se/rd/serde']:
   self.assertTrue(cache.allowed(name,c),name)
 def test_dependency_key_survives_application_version_bump_but_tracks_dependencies_and_toolchain(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);p=root/'source/apps/desktop/Cargo.toml';write(p,b'[package]\nname="desktop"\nversion="0.3.19"\n[dependencies]\nserde="1"\n')
   lock=root/'source/apps/desktop/Cargo.lock';write(lock,b'version=4\n[[package]]\nname="desktop"\nversion="0.3.19"\n[[package]]\nname="serde"\nversion="1.0.0"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="abc"\n')
   with mock.patch.object(cache.subprocess,'run',return_value=types.SimpleNamespace(stdout='rustc fixture')):
    old=cache.plan(root,'windows');p.write_text(p.read_text().replace('0.3.19','0.3.20'));lock.write_text(lock.read_text().replace('0.3.19','0.3.20'));new=cache.plan(root,'windows');self.assertEqual(old['key'],new['key'])
    lock.write_text(lock.read_text().replace('checksum="abc"','checksum="changed"'));self.assertNotEqual(old['key'],cache.plan(root,'windows')['key'])
   with mock.patch.object(cache.subprocess,'run',return_value=types.SimpleNamespace(stdout='different rustc')):self.assertNotEqual(new['key'],cache.plan(root,'windows')['key'])
 def test_archive_omits_local_crates_even_when_commit_mtime_predates_old_build(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);public=write(root/'target/debug/deps/libserde-ab.rlib',b'public dependency');private=write(root/'target/debug/deps/libdesktop_lib-ab.rlib',b'old private app')
   os.utime(private,(1,1));os.utime(public,(2,2));write(root/'target/debug/.fingerprint/desktop-ab/lib-desktop',b'old workspace');write(root/'source/main.rs',b'new app');write(root/'target/release/bundle/private.exe',b'signed app')
   archive=root/'cache.tar.gz';count,total=cache.pack(root,config(),archive);self.assertEqual(count,1);self.assertEqual(total,len(b'public dependency'))
   cache.extract(archive,root/'expanded',config());self.assertEqual((root/'expanded/target/debug/deps/libserde-ab.rlib').read_bytes(),b'public dependency');self.assertFalse((root/'expanded/source').exists());self.assertFalse((root/'expanded/target/debug/deps/libdesktop_lib-ab.rlib').exists())
 def test_hardlinked_dependency_outputs_are_stored_as_independent_regular_files(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);first=write(root/'target/debug/deps/libserde-ab.rlib',b'compiled public dependency')
   second=first.with_suffix('.lib');os.link(first,second)
   private=write(root/'target/debug/deps/libdesktop_lib-ab.rlib',b'private app');os.link(private,private.with_suffix('.lib'))
   archive=root/'cache.tar.gz';count,total=cache.pack(root,config(),archive)
   self.assertEqual(count,2);self.assertEqual(total,len(first.read_bytes())*2)
   with tarfile.open(archive,'r:gz') as t:
    items=t.getmembers();self.assertEqual(len(items),2);self.assertTrue(all(x.isfile() for x in items));self.assertTrue(all(not x.linkname for x in items))
   cache.extract(archive,root/'expanded',config())
   self.assertEqual((root/'expanded/target/debug/deps/libserde-ab.lib').read_bytes(),first.read_bytes())
   self.assertFalse((root/'expanded/target/debug/deps/libdesktop_lib-ab.lib').exists())
 def test_pack_revalidates_candidate_and_refuses_symlink_or_replaced_file(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);candidate=write(root/'target/debug/deps/libserde-ab.rlib',b'public dependency')
   foreign=write(root/'private-source',b'not a dependency')
   try:
    link=candidate.with_suffix('.link');link.symlink_to(foreign)
   except OSError:
    link=None  # Windows hosts without symlink privilege still test the race below.
   if link is not None:
    with mock.patch.object(cache,'cache_files',return_value=iter([(link,'target/debug/deps/libserde-ab.link')])):
     with self.assertRaises(cache.builder.SafeError):cache.pack(root,config(),root/'symlink.tar.gz')
   real_open=cache.os.open
   def swap(path,flags):
    path.rename(path.with_suffix('.old'));path.write_bytes(b'replaced dependency');return real_open(path,flags)
   with mock.patch.object(cache.os,'open',side_effect=swap):
    with self.assertRaises(cache.builder.SafeError):cache.pack(root,config(),root/'race.tar.gz')
 def test_symlinks_traversal_duplicates_private_crates_and_oversize_entries_are_rejected(self):
  for name,kind in [('target/debug/deps/../outside',tarfile.REGTYPE),('target/debug/deps/link',tarfile.SYMTYPE),('target/debug/deps/link',tarfile.LNKTYPE),('target/debug/deps/libdesktop_lib-ab.rlib',tarfile.REGTYPE)]:
   with self.subTest(name=name,kind=kind),tempfile.TemporaryDirectory() as d:
    root=pathlib.Path(d);archive=root/'cache.tar.gz'
    with tarfile.open(archive,'w:gz') as t:
     item=tarfile.TarInfo(name);item.type=kind;item.linkname='/outside';item.size=1 if kind==tarfile.REGTYPE else 0;t.addfile(item,io.BytesIO(b'x') if item.size else None)
    with self.assertRaises(cache.builder.SafeError):cache.extract(archive,root/'expanded',config())
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);archive=root/'cache.tar.gz'
   with tarfile.open(archive,'w:gz') as t:
    for _ in range(2):
     item=tarfile.TarInfo('target/debug/deps/libserde-ab.rlib');item.size=1;t.addfile(item,io.BytesIO(b'x'))
   with self.assertRaises(cache.builder.SafeError):cache.extract(archive,root/'expanded',config())
 def test_archive_byte_limits_stop_pack_before_an_unbounded_upload(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'target/debug/deps/libserde-ab.rlib',b'x'*100)
   with mock.patch.object(cache,'MAX_EXPANDED',10):
    with self.assertRaises(cache.builder.SafeError):cache.pack(root,config(),root/'deps.tar.gz')
 def test_platform_archive_budgets_bound_writer_and_preserve_the_mac_limit(self):
  w=config();m={**w,'platform':'macos'}
  self.assertEqual(cache.archive_limit(w),2*1024**3);self.assertEqual(cache.part_limit(w),16)
  self.assertEqual(cache.archive_limit(m),1024**3);self.assertEqual(cache.part_limit(m),8)
  with self.assertRaises(cache.builder.SafeError):cache.archive_limit({'platform':'unknown'})
  output=io.BytesIO();writer=cache.LimitedWriter(output,4);writer.write(b'abcd')
  with self.assertRaises(cache.builder.SafeError):writer.write(b'e')
  self.assertEqual(output.getvalue(),b'abcd')
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache,'MAX_ARCHIVE_BY_PLATFORM',{'windows':8192,'macos':4096}):
   root=pathlib.Path(d);write(root/'target/debug/deps/libserde-ab.rlib',random.Random(1).randbytes(5000))
   cache.pack(root,w,root/'windows.tar.gz')
   self.assertGreater((root/'windows.tar.gz').stat().st_size,4096)
   with self.assertRaises(cache.builder.SafeError):cache.pack(root,m,root/'macos.tar.gz')
 def test_windows_cache_over_eight_parts_round_trips_without_relaxing_restore_policy(self):
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache,'PART_SIZE',512),mock.patch.object(cache,'MAX_ARCHIVE_BY_PLATFORM',{'windows':8192,'macos':4096}):
   base=pathlib.Path(d);root=base/'build';root.mkdir();c=config();assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   payload=random.Random(2).randbytes(5000);write(root/'target/debug/deps/libserde-ab.rlib',payload)
   write(root/'target/debug/deps/libdesktop_lib-ab.rlib',b'private current app')
   def upload(_id,path):
    data=path.read_bytes();assets[path.name]=data;release['assets'].append({'name':path.name,'id':len(assets),'size':len(data)})
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,c),'saved')
   manifest=json.loads(assets['cache-manifest.json']);self.assertGreater(len(manifest['parts']),8);self.assertLessEqual(len(manifest['parts']),16)
   self.assertEqual(release['assets'][-1]['name'],'cache-manifest.json')
   restored=base/'next';restored.mkdir();write(restored/'source/main.rs',b'new source')
   def download(asset,path,limit):
    data=assets[asset['name']];self.assertLessEqual(len(data),limit);path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):
    self.assertEqual(cache.restore(restored,c),'hit')
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),payload)
   self.assertFalse((restored/'target/debug/deps/libdesktop_lib-ab.rlib').exists())
   self.assertEqual((restored/'source/main.rs').read_bytes(),b'new source')
   original_manifest=assets['cache-manifest.json']
   for mutation in [lambda m:m.update(archiveBytes=8193),lambda m:m.update(parts=m['parts']*2)]:
    bad=json.loads(original_manifest);mutation(bad);assets['cache-manifest.json']=json.dumps(bad).encode();attempt=base/('bad-'+str(len(bad['parts']))+'-'+str(bad['archiveBytes']));attempt.mkdir()
    with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download) as fetch:
     with self.assertRaises(cache.builder.SafeError):cache.restore(attempt,c)
     self.assertEqual(fetch.call_count,1);self.assertFalse((attempt/'target').exists())
 def test_restore_keeps_expanded_limit_when_windows_compressed_budget_is_larger(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'target/debug/deps/libserde-ab.rlib',b'x'*1024);archive=root/'deps.tar.gz';cache.pack(root,config(),archive)
   with mock.patch.object(cache,'MAX_EXPANDED',512):
    with self.assertRaises(cache.builder.SafeError):cache.extract(archive,root/'expanded',config())
 def test_download_never_forwards_pat_to_signed_asset_url(self):
  payload=b'public fixture bytes';asset={'id':7,'size':len(payload),'digest':'sha256:'+hashlib.sha256(payload).hexdigest()};calls=[]
  def open(req,**kw):
   calls.append(req)
   if len(calls)==1:raise urllib.error.HTTPError(req.full_url,302,'redirect',{'Location':'https://release-assets.githubusercontent.com/signed?opaque=fixture'},None)
   return io.BytesIO(payload)
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache.builder,'token',return_value='fixture-only-pat'),mock.patch.object(cache.urllib.request,'build_opener',return_value=types.SimpleNamespace(open=open)):
   digest=cache.download_asset(asset,pathlib.Path(d)/'asset',128)
  self.assertEqual(digest,hashlib.sha256(payload).hexdigest());self.assertIn('Authorization',calls[0].headers);self.assertNotIn('Authorization',calls[1].headers)
 def test_redirect_credentials_external_host_and_truncated_payload_are_rejected(self):
  for url in ['http://release-assets.githubusercontent.com/a','https://evil.invalid/a','https://user:pass@release-assets.githubusercontent.com/a','https://release-assets.githubusercontent.com:443/a']:
   with self.subTest(url=url),tempfile.TemporaryDirectory() as d,mock.patch.object(cache.builder,'token',return_value='fixture'),mock.patch.object(cache.urllib.request,'build_opener',return_value=types.SimpleNamespace(open=mock.Mock(side_effect=urllib.error.HTTPError('api',302,'redirect',{'Location':url},None)))):
    with self.assertRaises(cache.builder.SafeError):cache.download_asset({'id':7,'size':1},pathlib.Path(d)/'asset',128)
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache.builder,'token',return_value='fixture'),mock.patch.object(cache.urllib.request,'build_opener',return_value=types.SimpleNamespace(open=lambda *a,**k:io.BytesIO(b'x'))):
   with self.assertRaises(cache.builder.SafeError):cache.download_asset({'id':7,'size':3},pathlib.Path(d)/'asset',128)
 def test_failed_build_never_creates_or_uploads_cache(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'private-output/build-info.json',json.dumps({'status':'failed','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   with mock.patch.object(cache.builder,'ensure_private') as check,mock.patch.object(cache.builder,'upload_asset') as upload:
    with self.assertRaises(cache.builder.SafeError):cache.save(root,config())
    check.assert_not_called();upload.assert_not_called()
 def test_cache_is_private_immutable_and_completion_marker_is_uploaded_last(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode());write(root/'target/debug/deps/libserde-ab.rlib')
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value={'id':1}) as api,mock.patch.object(cache.builder,'upload_asset') as upload,mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,config()),'saved');self.assertEqual(upload.call_args_list[-1].args[1].name,'cache-manifest.json');self.assertTrue(api.call_args.kwargs['data']['draft'])
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value={'draft':True,'name':cache.MARKER,'assets':[{'name':'cache-manifest.json'}]}),mock.patch.object(cache,'pack') as pack:
    self.assertEqual(cache.save(root,config()),'already-saved');pack.assert_not_called()
 def test_manifest_corruption_never_changes_target_or_source(self):
  c=config();meta={'schema':1,'key':'wrong','workspaceNames':c['workspaceNames'],'sourceCommit':SHA,'parts':[]}
  release={'draft':True,'name':cache.MARKER,'assets':[{'name':'cache-manifest.json','id':1,'size':12}]}
  def download(asset,dest,limit):dest.write_text(json.dumps(meta));return 'unused'
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):
   root=pathlib.Path(d);write(root/'source/main.rs',b'current source')
   with self.assertRaises(cache.builder.SafeError):cache.restore(root,c)
   self.assertFalse((root/'target').exists());self.assertEqual((root/'source/main.rs').read_bytes(),b'current source')
 def test_real_pack_private_save_and_restore_round_trip_without_source_or_app_artifacts(self):
  with tempfile.TemporaryDirectory() as d:
   base=pathlib.Path(d);root=base/'build';root.mkdir();c=config();assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   write(root/'target/debug/deps/libserde-ab.rlib',b'compiled public dependency');write(root/'target/debug/deps/libdesktop_lib-ab.rlib',b'NEVER RESTORE OLD APPLICATION');write(root/'cargo-home/registry/cache/index/serde.crate',b'public crate archive');write(root/'cargo-home/registry/index/index.crates.io-1/.cache/se/rd/serde',b'sparse index entry');write(root/'cargo-home/registry/src/index/serde/src/lib.rs',b'unpacked crate source skipped')
   def upload(_id,path):
    data=path.read_bytes();assets[path.name]=data;release['assets'].append({'name':path.name,'id':len(assets),'size':len(data)})
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,c),'saved')
   restored=base/'next-build';restored.mkdir();write(restored/'source/main.rs',b'NEW CURRENT APPLICATION')
   def download(asset,path,limit):
    data=assets[asset['name']];self.assertLessEqual(len(data),limit);path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):self.assertEqual(cache.restore(restored,c),'hit')
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),b'compiled public dependency');self.assertFalse((restored/'target/debug/deps/libdesktop_lib-ab.rlib').exists());self.assertEqual((restored/'source/main.rs').read_bytes(),b'NEW CURRENT APPLICATION');self.assertEqual((restored/'cargo-home/registry/cache/index/serde.crate').read_bytes(),b'public crate archive');self.assertEqual((restored/'cargo-home/registry/index/index.crates.io-1/.cache/se/rd/serde').read_bytes(),b'sparse index entry');self.assertFalse((restored/'cargo-home/registry/src/index/serde/src/lib.rs').exists())
 def test_cache_failure_diagnostics_never_echo_signed_urls_or_credentials(self):
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache.sys,'argv',['private_cache.py','restore','--root',d,'--platform','windows']),mock.patch.object(cache,'plan',side_effect=cache.builder.SafeError('signed-url?token=fixture-private-value')):
   output=io.StringIO()
   with contextlib.redirect_stdout(output):self.assertEqual(cache.main(),0)
   text=(pathlib.Path(d)/'cache-restore.json').read_text();self.assertNotIn('fixture-private-value',text+output.getvalue());self.assertEqual(json.loads(text)['error']['code'],'CACHE_SERVICE_UNAVAILABLE')
 def test_pruning_never_deletes_diagnostics_public_releases_or_other_platform(self):
  c=config();rows=[{'id':n,'name':cache.MARKER,'tag_name':'ci-deps-cache-v1-windows-'+str(n),'draft':True,'created_at':str(n)} for n in range(1,5)]
  rows += [{'id':20,'name':cache.MARKER,'tag_name':'signed-windows-ci-example','draft':True},{'id':21,'name':cache.MARKER,'tag_name':'ci-deps-cache-v1-macos-example','draft':True},{'id':22,'name':cache.MARKER,'tag_name':'ci-deps-cache-v1-windows-public','draft':False}]
  with mock.patch.object(cache.builder,'api',side_effect=lambda p,**k:rows if not k else {}) as api:cache.prune(c)
  deletes=[int(call.args[0].rsplit('/',1)[1]) for call in api.call_args_list if call.kwargs.get('method')=='DELETE'];self.assertEqual(sorted(deletes),[1,2])
 def test_parallel_multipart_restore_preserves_order_digests_and_cleans_up_on_error(self):
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache,'PART_SIZE',256),mock.patch.object(cache,'MAX_ARCHIVE_BY_PLATFORM',{'windows':8192,'macos':4096}):
   base=pathlib.Path(d);root=base/'build';root.mkdir();c=config();assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   payload=random.Random(7).randbytes(2048);write(root/'target/debug/deps/libserde-ab.rlib',payload)
   def upload(_id,path):
    data=path.read_bytes();assets[path.name]=data;release['assets'].append({'name':path.name,'id':len(assets),'size':len(data)})
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,c),'saved')
   manifest=json.loads(assets['cache-manifest.json']);part_count=len(manifest['parts']);self.assertGreaterEqual(part_count,4)
   restored=base/'parallel-ok';restored.mkdir();lock=threading.Lock();active=0;max_active=0;max_parts_on_disk=0;barrier=threading.Barrier(2,timeout=5)
   def out_of_order_download(asset,path,limit):
    nonlocal active,max_active,max_parts_on_disk
    name=asset['name'];data=assets[name];self.assertLessEqual(len(data),limit)
    if name.endswith('.part'):
     with lock:
      active+=1;max_active=max(max_active,active)
     try:
      index=int(name.split('-')[1].split('.')[0])
      if index<2:barrier.wait()
      # Reverse delay so later parts finish before earlier ones.
      time.sleep((part_count-index)*0.005)
      path.write_bytes(data)
      with lock:
       on_disk=len(list(path.parent.glob('deps-*.part')))
       max_parts_on_disk=max(max_parts_on_disk,on_disk)
      return hashlib.sha256(data).hexdigest()
     finally:
      with lock:active-=1
    path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=out_of_order_download):
    self.assertEqual(cache.restore(restored,c),'hit')
   self.assertGreaterEqual(max_active,2);self.assertLessEqual(max_active,4);self.assertLessEqual(max_parts_on_disk,4)
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),payload)
   bad_digest=base/'parallel-bad-digest';bad_digest.mkdir()
   def corrupt_part(asset,path,limit):
    data=assets[asset['name']];path.write_bytes(data)
    return '0'*64 if asset['name']=='deps-02.part' else hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=corrupt_part):
    with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_PART_DIGEST'):cache.restore(bad_digest,c)
   self.assertFalse((bad_digest/'target').exists());self.assertEqual(list(bad_digest.iterdir()),[])
   for label,mutate,size_override in [('bad-hex',lambda m:m['parts'][1].update(sha256='not-a-hex-digest'),None),
                                      ('non-str-sha',lambda m:m['parts'][1].update(sha256=12345),None),
                                      ('bool-bytes',lambda m:m['parts'][1].update(bytes=True),1)]:
    with self.subTest(case=label):
     bad_policy=base/('parallel-bad-policy-'+label);bad_policy.mkdir()
     mutated=json.loads(assets['cache-manifest.json']);mutate(mutated)
     assets_bad={**assets,'cache-manifest.json':json.dumps(mutated).encode()}
     rel_bad={**release,'assets':[({**a,'size':size_override} if size_override is not None and a['name']=='deps-01.part' else a) for a in release['assets']]}
     def fetch_policy(asset,path,limit):
      data=assets_bad[asset['name']];path.write_bytes(data);return hashlib.sha256(data).hexdigest()
     with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=rel_bad),mock.patch.object(cache,'download_asset',side_effect=fetch_policy) as fetch:
      with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_PART_POLICY'):cache.restore(bad_policy,c)
      self.assertEqual(fetch.call_count,1);self.assertFalse((bad_policy/'target').exists())
 def test_compression_mode_and_plan_fallback_to_gzip_when_zstd_missing(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);write(root/'source/apps/desktop/Cargo.toml',b'[package]\nname="desktop"\nversion="0.3.19"\n[dependencies]\nserde="1"\n')
   write(root/'source/apps/desktop/Cargo.lock',b'version=4\n[[package]]\nname="serde"\nversion="1.0.0"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="abc"\n')
   with mock.patch.object(cache.subprocess,'run',return_value=types.SimpleNamespace(stdout='rustc fixture')):
    with mock.patch.object(cache.shutil,'which',return_value=None):
     self.assertEqual(cache.compression_mode(),'gzip')
     plan_gz=cache.plan(root,'windows')
    with mock.patch.object(cache.shutil,'which',return_value='/usr/bin/zstd'):
     self.assertEqual(cache.compression_mode(),'zstd')
     plan_zst=cache.plan(root,'windows')
   self.assertEqual(plan_gz['compression'],'gzip');self.assertEqual(plan_zst['compression'],'zstd')
   self.assertNotEqual(plan_gz['key'],plan_zst['key'])
   # Gzip fallback round-trip works end-to-end even when zstd is absent.
   build_root=root/'build-gz';build_root.mkdir();assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(build_root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode())
   write(build_root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   write(build_root/'target/debug/deps/libserde-ab.rlib',b'gzip fallback payload')
   def upload(_id,path):
    data=path.read_bytes();assets[path.name]=data;release['assets'].append({'name':path.name,'id':len(assets),'size':len(data)})
   def download(asset,path,limit):
    data=assets[asset['name']];self.assertLessEqual(len(data),limit);path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.shutil,'which',return_value=None),mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(build_root,plan_gz),'saved')
   self.assertEqual(json.loads(assets['cache-manifest.json'])['compression'],'gzip')
   restored=root/'restore-gz';restored.mkdir()
   with mock.patch.object(cache.shutil,'which',return_value=None),mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):
    self.assertEqual(cache.restore(restored,plan_gz),'hit')
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),b'gzip fallback payload')
 @unittest.skipUnless(shutil.which('zstd'),'zstd binary not available')
 def test_zstd_pack_restore_round_trip_and_policy_enforcement(self):
  zstd_path=shutil.which('zstd')
  with tempfile.TemporaryDirectory() as d:
   base=pathlib.Path(d);root=base/'build';root.mkdir();c=config('zstd');assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   payload=random.Random(11).randbytes(64*1024)
   write(root/'target/debug/deps/libserde-ab.rlib',payload)
   write(root/'target/debug/deps/libdesktop_lib-ab.rlib',b'private crate')
   write(root/'cargo-home/registry/cache/index/serde.crate',b'crate bytes')
   write(root/'cargo-home/registry/index/index.crates.io-1/.cache/se/rd/serde',b'index bytes')
   write(root/'cargo-home/registry/src/index/serde/src/lib.rs',b'skipped src')
   lock=threading.Lock()
   def upload(_id,path):
    data=path.read_bytes()
    with lock:
     assets[path.name]=data;release['assets'].append({'name':path.name,'id':len(assets),'size':len(data)})
   def download(asset,path,limit):
    data=assets[asset['name']];self.assertLessEqual(len(data),limit);path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,c),'saved')
   manifest=json.loads(assets['cache-manifest.json'])
   self.assertEqual(manifest['compression'],'zstd')
   self.assertEqual(release['assets'][-1]['name'],'cache-manifest.json')
   restored=base/'restored';restored.mkdir()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):
    self.assertEqual(cache.restore(restored,c),'hit')
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),payload)
   self.assertEqual((restored/'cargo-home/registry/cache/index/serde.crate').read_bytes(),b'crate bytes')
   self.assertEqual((restored/'cargo-home/registry/index/index.crates.io-1/.cache/se/rd/serde').read_bytes(),b'index bytes')
   self.assertFalse((restored/'target/debug/deps/libdesktop_lib-ab.rlib').exists())
   self.assertFalse((restored/'cargo-home/registry/src/index/serde/src/lib.rs').exists())
   # Compression mismatch in manifest must raise CACHE_MANIFEST_POLICY before downloading parts.
   for label,cfg_test,mutated_comp in [('zstd-vs-gzip',config('zstd'),'gzip'),('zstd-vs-missing',config('zstd'),None),('gzip-vs-zstd',config('gzip'),'zstd')]:
    with self.subTest(mismatch=label):
     m=json.loads(assets['cache-manifest.json'])
     if mutated_comp is None:m.pop('compression',None)
     else:m['compression']=mutated_comp
     bad_assets={**assets,'cache-manifest.json':json.dumps(m).encode()}
     def dl_bad(asset,path,limit):
      data=bad_assets[asset['name']];path.write_bytes(data);return hashlib.sha256(data).hexdigest()
     target_dir=base/('mismatch-'+label);target_dir.mkdir()
     with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=dl_bad) as fetch:
      with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_MANIFEST_POLICY'):cache.restore(target_dir,cfg_test)
      self.assertEqual(fetch.call_count,1);self.assertFalse((target_dir/'target').exists())
   # Enforce CACHE_COMPRESSED_LIMIT during streaming zstd pack (both small and multi-chunk).
   for label,nbytes,limit in [('small-buffered',5000,2048),('streaming-large',512*1024,64*1024)]:
    with self.subTest(limit_case=label),mock.patch.object(cache,'MAX_ARCHIVE_BY_PLATFORM',{'windows':limit,'macos':limit}):
     lim_root=base/('lim-'+label);write(lim_root/'target/debug/deps/libserde-ab.rlib',random.Random(13).randbytes(nbytes))
     with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_COMPRESSED_LIMIT'):cache.pack(lim_root,c,base/(label+'.tar.zst'))
   # Enforce CACHE_ARCHIVE_POLICY during zstd extract (traversal, symlink, private crate, registry/src, duplicate).
   def make_zst_tar(entries,dest):
    raw=io.BytesIO()
    with tarfile.open(fileobj=raw,mode='w|') as t:
     for name,kind in entries:
      item=tarfile.TarInfo(name);item.type=kind;item.linkname='/outside';item.size=1 if kind==tarfile.REGTYPE else 0
      t.addfile(item,io.BytesIO(b'x') if item.size else None)
    res=subprocess.run([zstd_path,'-q','--no-progress'],input=raw.getvalue(),capture_output=True,check=True)
    dest.write_bytes(res.stdout)
   for label,entries in [('traversal',[('target/debug/deps/../outside',tarfile.REGTYPE)]),('symlink',[('target/debug/deps/link',tarfile.SYMTYPE)]),('private',[('target/debug/deps/libdesktop_lib-ab.rlib',tarfile.REGTYPE)]),('registry-src',[('registry/src/index/serde/src/lib.rs',tarfile.REGTYPE)]),('duplicate',[('target/debug/deps/libserde-ab.rlib',tarfile.REGTYPE),('target/debug/deps/libserde-ab.rlib',tarfile.REGTYPE)])]:
    with self.subTest(zstd_policy=label):
     arc=base/(label+'.tar.zst');make_zst_tar(entries,arc)
     with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_ARCHIVE_POLICY'):cache.extract(arc,base/('ext-'+label),c)
   # Corrupt zstd archive must raise CACHE_ARCHIVE_CORRUPT.
   corrupt=base/'corrupt.tar.zst';corrupt.write_bytes(b'not a valid zstd frame')
   with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_ARCHIVE_CORRUPT'):cache.extract(corrupt,base/'ext-corrupt',c)
   # Read OSError in target/ during zstd pack must propagate as OSError, not CACHE_COMPRESS_FAILED.
   err_root=base/'read-err';write(err_root/'target/debug/deps/libserde-ab.rlib',b'bytes')
   with mock.patch.object(cache.os,'open',side_effect=PermissionError('denied')):
    with self.assertRaises(PermissionError):cache.pack(err_root,c,base/'read-err.tar.zst')
 def test_symlinked_cache_base_directory_fails_closed(self):
  with tempfile.TemporaryDirectory() as d:
   base=pathlib.Path(d);outside=base/'outside';outside.mkdir()
   write(outside/'debug/deps/libserde-ab.rlib',b'outside target')
   root=base/'build';root.mkdir()
   try:
    (root/'target').symlink_to(outside,target_is_directory=True)
   except OSError:
    self.skipTest('symlink privilege unavailable')
   with self.assertRaisesRegex(cache.builder.SafeError,'CACHE_FILE_CHANGED'):
    list(cache.cache_files(root,config()))
 def test_parallel_part_upload_preserves_order_bounds_disk_and_uploads_manifest_last(self):
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache,'PART_SIZE',256),mock.patch.object(cache,'MAX_ARCHIVE_BY_PLATFORM',{'windows':8192,'macos':4096}):
   base=pathlib.Path(d);root=base/'build';root.mkdir();c=config();assets={};release={'id':1,'draft':True,'name':cache.MARKER,'assets':[]}
   write(root/'private-output/build-info.json',json.dumps({'status':'success','sourceCommit':SHA}).encode());write(root/'request.json',json.dumps({'sourceCommit':SHA}).encode())
   payload=random.Random(19).randbytes(2048);write(root/'target/debug/deps/libserde-ab.rlib',payload)
   lock=threading.Lock();active=0;max_active=0;max_parts_on_disk=0;upload_order=[];barrier=threading.Barrier(2,timeout=5)
   def concurrent_upload(_id,path):
    nonlocal active,max_active,max_parts_on_disk
    name=path.name;data=path.read_bytes()
    if name.endswith('.part'):
     with lock:
      active+=1;max_active=max(max_active,active)
      on_disk=len(list(path.parent.glob('deps-*.part')))
      max_parts_on_disk=max(max_parts_on_disk,on_disk)
     try:
      index=int(name.split('-')[1].split('.')[0])
      if index<2:barrier.wait()
      # Reverse delay so later parts finish uploading before earlier parts.
      time.sleep(max(0,8-index)*0.005)
      with lock:
       assets[name]=data;release['assets'].append({'name':name,'id':len(assets),'size':len(data)});upload_order.append(name)
     finally:
      with lock:active-=1
    else:
     with lock:
      self.assertEqual(active,0,'manifest uploaded while part uploads still active')
      assets[name]=data;release['assets'].append({'name':name,'id':len(assets),'size':len(data)});upload_order.append(name)
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value=release),mock.patch.object(cache.builder,'upload_asset',side_effect=concurrent_upload),mock.patch.object(cache,'prune'):
    self.assertEqual(cache.save(root,c),'saved')
   self.assertGreaterEqual(max_active,2);self.assertLessEqual(max_active,4);self.assertLessEqual(max_parts_on_disk,4)
   self.assertEqual(upload_order[-1],'cache-manifest.json')
   manifest=json.loads(assets['cache-manifest.json'])
   self.assertGreaterEqual(len(manifest['parts']),6)
   self.assertEqual([p['name'] for p in manifest['parts']],[f'deps-{i:02d}.part' for i in range(len(manifest['parts']))])
   concat=b''.join(assets[p['name']] for p in manifest['parts'])
   self.assertEqual(manifest['archiveBytes'],len(concat))
   self.assertEqual(manifest['archiveSha256'],hashlib.sha256(concat).hexdigest())
   # Verify round-trip restore succeeds from parallel-uploaded parts.
   restored=base/'restored';restored.mkdir()
   def download(asset,path,limit):
    data=assets[asset['name']];self.assertLessEqual(len(data),limit);path.write_bytes(data);return hashlib.sha256(data).hexdigest()
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=release),mock.patch.object(cache,'download_asset',side_effect=download):
    self.assertEqual(cache.restore(restored,c),'hit')
   self.assertEqual((restored/'target/debug/deps/libserde-ab.rlib').read_bytes(),payload)
   # If any part upload fails, cache-manifest.json MUST NEVER be uploaded and temp parts must be cleaned up.
   uploaded_on_fail=[];fail_lock=threading.Lock()
   def failing_upload(_id,path):
    with fail_lock:uploaded_on_fail.append(path.name)
    if path.name=='deps-02.part':raise cache.builder.SafeError('Private asset upload failed (HTTP 500).')
    time.sleep(0.01)
   with mock.patch.object(cache.builder,'ensure_private'),mock.patch.object(cache.builder,'release_for',return_value=None),mock.patch.object(cache.builder,'api',return_value={'id':2}),mock.patch.object(cache.builder,'upload_asset',side_effect=failing_upload),mock.patch.object(cache,'prune') as prune_mock:
    with self.assertRaisesRegex(cache.builder.SafeError,'HTTP 500'):cache.save(root,c)
    prune_mock.assert_not_called()
   self.assertNotIn('cache-manifest.json',uploaded_on_fail)
   self.assertEqual(list(root.glob('sabo-cache-save-*')),[])
