import base64, contextlib, importlib.util, pathlib, sys, tempfile, threading, unittest, json, types
from unittest import mock
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'scripts'))
import signed_release as signed
class SignedReleaseTests(unittest.TestCase):
 def test_private_diagnostics_retries_transient_failure_without_rebuilding_or_leaking_error(self):
  error=signed.builder.SafeError('GitHub API request failed (HTTP 500); fixture-sensitive-detail')
  with mock.patch.object(signed,'_diagnostics_once',side_effect=[error,None]) as operation,mock.patch.object(signed.time,'sleep') as sleep,mock.patch('builtins.print') as output:
   signed.diagnostics(pathlib.Path('fixture'))
   self.assertEqual(operation.call_count,2);sleep.assert_called_once_with(2)
   self.assertNotIn('fixture-sensitive-detail',str(output.call_args_list))
 def test_private_diagnostics_never_retries_auth_or_policy_failures(self):
  for message in ['GitHub API request failed (HTTP 401).','GitHub API request failed (HTTP 403).','Source repository must remain private.']:
   with mock.patch.object(signed,'_diagnostics_once',side_effect=signed.builder.SafeError(message)) as operation,mock.patch.object(signed.time,'sleep') as sleep:
    with self.assertRaises(signed.builder.SafeError):signed.diagnostics(pathlib.Path('fixture'))
    self.assertEqual(operation.call_count,1);sleep.assert_not_called()
 def test_private_diagnostics_transient_retries_are_bounded_and_fail_closed(self):
  with mock.patch.object(signed,'_diagnostics_once',side_effect=signed.builder.SafeError('HTTP 503 fixture-sensitive-detail')) as operation,mock.patch.object(signed.time,'sleep') as sleep:
   with self.assertRaisesRegex(signed.builder.SafeError,'bounded retries') as error:signed.diagnostics(pathlib.Path('fixture'))
   self.assertEqual(operation.call_count,4);self.assertEqual([c.args[0] for c in sleep.call_args_list],[2,5,15]);self.assertNotIn('fixture-sensitive-detail',str(error.exception))
 def test_private_diagnostics_network_timeout_is_retried(self):
  with mock.patch.object(signed,'_diagnostics_once',side_effect=[TimeoutError('fixture-sensitive-detail'),None]) as operation,mock.patch.object(signed.time,'sleep'):
   signed.diagnostics(pathlib.Path('fixture'));self.assertEqual(operation.call_count,2)
 def test_public_token_cannot_be_sent_to_private_or_external_destination(self):
  for path in ['/repos/MinhOmega/sabo-lab-next/releases','https://attacker.invalid/','/repos/other/repo/releases']:
   with self.assertRaises(signed.builder.SafeError):signed.public_api(path)
 def test_published_release_cannot_be_overwritten(self):
  with mock.patch.object(signed,'find_release',return_value={'draft':False}),mock.patch.object(signed,'public_api') as api:
   with self.assertRaises(signed.builder.SafeError):signed.prepare('app-v0.3.11')
   api.assert_not_called()
 def test_publish_requires_both_signed_platforms(self):
  with mock.patch.object(signed,'find_release',return_value={'draft':True,'assets':[]}),mock.patch.object(signed,'public_api') as api:
   with self.assertRaises(signed.builder.SafeError):signed.finalize('app-v0.3.11')
   api.assert_not_called()
 def test_version_tag_is_strict(self):
  for tag in ['app-v0.3.11;echo secret','latest','app-v../file','app-v0.3.11-beta']:
   with self.assertRaises(signed.builder.SafeError):signed.prepare(tag)
 def test_build_must_use_platform_matching_runner(self):
  other='macos' if signed.os.name=='nt' else 'windows'
  with tempfile.TemporaryDirectory() as d:
   with self.assertRaises(signed.builder.SafeError):signed.run_build(pathlib.Path(d),other)
 def test_failed_bootstrap_validation_blocks_bundle_and_keeps_pinned_revision(self):
  platform='windows' if signed.os.name=='nt' else 'macos';calls=[];revision='a'*40
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':revision,'repository':'MinhOmega/sabo-lab-next'}))
   (desktop/'package.json').write_text('{"version":"0.3.14"}')
   def run(args,**kwargs):
    calls.append(args);self.assertEqual(kwargs['env']['SABO_BUILD_REVISION'],revision)
    self.assertNotIn('TAURI_SIGNING_PRIVATE_KEY',kwargs['env'])
    return types.SimpleNamespace(returncode=1 if 'crates/sabo-bootstrap/Cargo.toml' in args else 0)
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.dict(signed.os.environ,{'TAURI_SIGNING_PRIVATE_KEY':'fixture-only-secret'}):
    with self.assertRaises(signed.builder.SafeError):signed.run_build(root,platform)
   self.assertTrue(any('crates/sabo-bootstrap/Cargo.toml' in c for c in calls))
   self.assertFalse(any('tauri' in c for c in calls))
   self.assertEqual(json.loads((root/'private-output/build-info.json').read_text())['status'],'failed')
 def test_changed_contract_gate_stops_before_dependencies_tests_or_signing(self):
  platform='windows' if signed.os.name=='nt' else 'macos';calls=[]
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}));(desktop/'package.json').write_text('{"version":"0.4.6"}')
   def run(args,**kwargs):calls.append(args);return types.SimpleNamespace(returncode=1)
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run):
    with self.assertRaises(signed.builder.SafeError):signed.run_build(root,platform)
   self.assertEqual(len(calls),1);self.assertIn('scripts/check-test-contracts.py',calls[0]);self.assertFalse(any('tauri' in c for c in calls));self.assertEqual(json.loads((root/'private-output/build-info.json').read_text())['failedStage'],1)
 def test_even_a_successful_verification_bundle_cannot_be_uploaded_publicly(self):
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);out=root/'private-output';out.mkdir();(out/'build-info.json').write_text(json.dumps({'status':'success','version':'0.3.19','verificationOnly':True}))
   with mock.patch.object(signed,'find_release') as lookup,mock.patch.object(signed,'upload') as upload:
    with self.assertRaises(signed.builder.SafeError):signed.upload_bundle(root,'app-v0.3.19')
    lookup.assert_not_called();upload.assert_not_called()
 def test_verification_workflow_cannot_publish_binary_or_feed(self):
  workflow=(ROOT/'.github/workflows/verify-delivery.yml').read_text()
  self.assertIn('signed_release.py verify',workflow)
  self.assertIn('permissions:\n      contents: read',workflow)
  self.assertNotIn('GH_TOKEN:',workflow)
  self.assertNotIn('signed_release.py upload',workflow)
  self.assertNotIn('signed_release.py finalize',workflow)
  self.assertNotIn('pull_request:',workflow)
 def test_actions_are_pinned_node24_and_public_cache_is_disabled(self):
  for name in ['self-test.yml','signed-desktop.yml','windows-private-source.yml','verify-delivery.yml']:
   source=(ROOT/'.github/workflows'/name).read_text()
   self.assertNotIn('ubuntu-latest',source)
   self.assertIn('actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1',source)
   self.assertNotIn('uses: actions/cache@',source)
   if 'actions/setup-node@' in source:self.assertIn('package-manager-cache: false',source)
 def test_overlay_skips_duplicate_frontend_build_while_preserving_release_config(self):
  platform='windows' if signed.os.name=='nt' else 'macos';seen_overlay={}
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}))
   (desktop/'package.json').write_text('{"version":"0.8.1"}')
   tauri_conf=desktop/'src-tauri/tauri.conf.json';tauri_conf.parent.mkdir(parents=True)
   tauri_conf.write_text(json.dumps({'build':{'beforeBuildCommand':'npm run build'}}),encoding='utf-8')
   overlay=root/'updater-config.json'
   if platform=='macos':
    bundle=root/'target/aarch64-apple-darwin/release/bundle/macos';(bundle/'Sabo Lab.app').mkdir(parents=True)
    artifact=bundle/'Sabo Lab.app.tar.gz'
   else:
    bundle=root/'target/x86_64-pc-windows-msvc/release/bundle/nsis';bundle.mkdir(parents=True)
    artifact=bundle/'Sabo Lab_0.8.1_x64-setup.exe'
   artifact.write_bytes(b'app')
   pathlib.Path(str(artifact)+'.sig').write_text(base64.b64encode(b'untrusted comment: x\nsig\ntrusted comment: timestamp:1 file:x version:0.8.1\nsig\n').decode())
   def run(args,**kwargs):
    if 'scripts/prepare-app-release.py' in args:
     overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
    if 'tauri' in args:
     seen_overlay.update(json.loads(overlay.read_text(encoding='utf-8')))
    return types.SimpleNamespace(returncode=0)
   @contextlib.contextmanager
   def keychain(log):yield 'A'*40
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.object(signed.macos_signing,'keychain',side_effect=keychain),mock.patch.object(signed.macos_signing,'verify',return_value={'ok':True}),mock.patch.dict(signed.os.environ,{'TAURI_SIGNING_PRIVATE_KEY':'fixture-key'}):
    signed.run_build(root,platform)
   self.assertEqual(seen_overlay['build']['beforeBuildCommand'],'')
   self.assertEqual(seen_overlay['bundle'],{'createUpdaterArtifacts':True})
   self.assertEqual(seen_overlay['plugins'],{'updater':{'pubkey':'fixture-pub'}})
   custom=root/'custom-overlay.json'
   custom.write_text(json.dumps({'build':{'beforeBuildCommand':'keep-me'}}),encoding='utf-8')
   signed.disable_duplicate_frontend_build(custom,tauri_conf)
   self.assertEqual(json.loads(custom.read_text(encoding='utf-8'))['build']['beforeBuildCommand'],'keep-me')
   other_overlay=root/'other-overlay.json'
   other_overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True}}),encoding='utf-8')
   other_conf=root/'other-tauri.conf.json'
   other_conf.write_text(json.dumps({'build':{'beforeBuildCommand':'npm run build && node gen.js'}}),encoding='utf-8')
   signed.disable_duplicate_frontend_build(other_overlay,other_conf)
   self.assertNotIn('build',json.loads(other_overlay.read_text(encoding='utf-8')))
   signed.disable_duplicate_frontend_build(other_overlay,root/'missing-tauri.conf.json')
   self.assertNotIn('build',json.loads(other_overlay.read_text(encoding='utf-8')))
 def test_release_policy_keeps_thin_lto_and_default_nsis_compression(self):
  platform='windows' if signed.os.name=='nt' else 'macos';seen_overlay={};seen_envs=[]
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}))
   (desktop/'package.json').write_text('{"version":"0.8.3"}')
   overlay=root/'updater-config.json'
   direct=root/'release-overlay.json'
   direct.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
   signed.apply_verify_nsis_zlib(direct,False,'windows')
   self.assertEqual(json.loads(direct.read_text(encoding='utf-8')),{'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}})
   signed.apply_verify_nsis_zlib(root/'missing-overlay.json',True,'windows')
   self.assertFalse((root/'missing-overlay.json').exists())
   if platform=='macos':
    bundle=root/'target/aarch64-apple-darwin/release/bundle/macos';(bundle/'Sabo Lab.app').mkdir(parents=True)
    artifact=bundle/'Sabo Lab.app.tar.gz'
   else:
    bundle=root/'target/x86_64-pc-windows-msvc/release/bundle/nsis';bundle.mkdir(parents=True)
    artifact=bundle/'Sabo Lab_0.8.3_x64-setup.exe'
   artifact.write_bytes(b'app')
   pathlib.Path(str(artifact)+'.sig').write_text(base64.b64encode(b'untrusted comment: x\nsig\ntrusted comment: timestamp:1 file:x version:0.8.3\nsig\n').decode())
   def run(args,**kwargs):
    seen_envs.append(kwargs['env'])
    if 'scripts/prepare-app-release.py' in args:
     overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
    if 'tauri' in args:
     seen_overlay.update(json.loads(overlay.read_text(encoding='utf-8')))
    return types.SimpleNamespace(returncode=0)
   @contextlib.contextmanager
   def keychain(log):yield 'A'*40
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.object(signed.macos_signing,'keychain',side_effect=keychain),mock.patch.object(signed.macos_signing,'verify',return_value={'ok':True}),mock.patch.dict(signed.os.environ,{'TAURI_SIGNING_PRIVATE_KEY':'fixture-key'}):
    signed.run_build(root,platform,verification=False)
   status=json.loads((root/'private-output/build-info.json').read_text(encoding='utf-8'))
   self.assertEqual(status['buildPolicy']['releaseLto'],'thin')
   self.assertTrue(all(e['CARGO_PROFILE_RELEASE_LTO']=='thin' for e in seen_envs))
   self.assertNotIn('windows',seen_overlay['bundle'])
   self.assertEqual(seen_overlay['bundle'],{'createUpdaterArtifacts':True})
   self.assertEqual(seen_overlay['plugins'],{'updater':{'pubkey':'fixture-pub'}})
 def test_verify_policy_uses_thin_lto_and_applies_nsis_zlib_only_for_windows(self):
  platform='windows' if signed.os.name=='nt' else 'macos';seen_overlay={};seen_envs=[]
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}))
   (desktop/'package.json').write_text('{"version":"0.8.3"}')
   win_overlay=root/'win-verify-overlay.json'
   win_overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
   signed.apply_verify_nsis_zlib(win_overlay,True,'windows')
   win_data=json.loads(win_overlay.read_text(encoding='utf-8'))
   self.assertEqual(win_data['bundle']['windows']['nsis']['compression'],'zlib')
   self.assertTrue(win_data['bundle']['createUpdaterArtifacts'])
   self.assertEqual(win_data['plugins'],{'updater':{'pubkey':'fixture-pub'}})
   preset_overlay=root/'preset-overlay.json'
   preset_overlay.write_text(json.dumps({'bundle':{'windows':{'nsis':{'compression':'lzma'}}}}),encoding='utf-8')
   signed.apply_verify_nsis_zlib(preset_overlay,True,'windows')
   self.assertEqual(json.loads(preset_overlay.read_text(encoding='utf-8'))['bundle']['windows']['nsis']['compression'],'lzma')
   mac_overlay=root/'mac-verify-overlay.json'
   mac_overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
   signed.apply_verify_nsis_zlib(mac_overlay,True,'macos')
   self.assertEqual(json.loads(mac_overlay.read_text(encoding='utf-8')),{'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}})
   overlay=root/'updater-config.json'
   if platform=='macos':
    bundle=root/'target/aarch64-apple-darwin/release/bundle/macos';(bundle/'Sabo Lab.app').mkdir(parents=True)
    artifact=bundle/'Sabo Lab.app.tar.gz'
   else:
    bundle=root/'target/x86_64-pc-windows-msvc/release/bundle/nsis';bundle.mkdir(parents=True)
    artifact=bundle/'Sabo Lab_0.8.3_x64-setup.exe'
   artifact.write_bytes(b'app')
   pathlib.Path(str(artifact)+'.sig').write_text(base64.b64encode(b'untrusted comment: x\nsig\ntrusted comment: timestamp:1 file:x version:0.8.3\nsig\n').decode())
   def run(args,**kwargs):
    seen_envs.append(kwargs['env'])
    if 'scripts/prepare-app-release.py' in args:
     overlay.write_text(json.dumps({'bundle':{'createUpdaterArtifacts':True},'plugins':{'updater':{'pubkey':'fixture-pub'}}}),encoding='utf-8')
    if 'tauri' in args:
     seen_overlay.update(json.loads(overlay.read_text(encoding='utf-8')))
    return types.SimpleNamespace(returncode=0)
   @contextlib.contextmanager
   def keychain(log):yield 'A'*40
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.object(signed.macos_signing,'keychain',side_effect=keychain),mock.patch.object(signed.macos_signing,'verify',return_value={'ok':True}),mock.patch.dict(signed.os.environ,{'TAURI_SIGNING_PRIVATE_KEY':'fixture-key','GITHUB_RUN_ID':'88'}):
    signed.run_build(root,platform,verification=True,mode='full')
   status=json.loads((root/'private-output/build-info.json').read_text(encoding='utf-8'))
   self.assertEqual(status['buildPolicy']['releaseLto'],'thin')
   self.assertTrue(all(e['CARGO_PROFILE_RELEASE_LTO']=='thin' for e in seen_envs))
   self.assertTrue(seen_overlay['bundle']['createUpdaterArtifacts'])
   self.assertEqual(seen_overlay['plugins'],{'updater':{'pubkey':'fixture-pub'}})
   if platform=='windows':
    self.assertEqual(seen_overlay['bundle']['windows']['nsis']['compression'],'zlib')
   else:
    self.assertNotIn('windows',seen_overlay['bundle'])
 def test_parallel_stages_flush_captured_output_even_on_unexpected_error(self):
  with tempfile.TemporaryDirectory() as d:
   log_path=pathlib.Path(d)/'build-detail.txt'
   def fake_stage(args,cwd,env,buf,timeout,label):
    if label=='frontend-tests':
     buf.write(b'partial-stage-5\n');buf.flush()
     raise OSError('unexpected host failure')
    buf.write(b'complete-stage-6\n');buf.flush()
    return {'name':label,'startedAt':'now','durationSeconds':0.1,'returnCode':0,'failure':None,'success':True}
   pair=[(5,pathlib.Path(d),['node','--test'],'frontend-tests'),(6,pathlib.Path(d),['python','-m','unittest'],'python-tests')]
   with log_path.open('wb') as log,mock.patch.object(signed.build_runtime,'run_stage',side_effect=fake_stage):
    with self.assertRaises(OSError):signed.run_parallel_stages(pair,{},log)
   detail=log_path.read_bytes()
   self.assertIn(b'\nSTAGE 5\npartial-stage-5\n',detail)
   self.assertIn(b'\nSTAGE 6\ncomplete-stage-6\n',detail)
   self.assertLess(detail.index(b'\nSTAGE 5\n'),detail.index(b'\nSTAGE 6\n'))
 def test_parallel_stage_5_or_6_failure_stops_before_core_tests_and_signing(self):
  platform='windows' if signed.os.name=='nt' else 'macos'
  for fail_stages,expected_failed in [({5},5),({6},6),({5,6},5)]:
   with self.subTest(fail_stages=fail_stages),tempfile.TemporaryDirectory() as d:
    root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
    (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}))
    (desktop/'package.json').write_text('{"version":"0.8.2"}')
    calls=[];barrier=threading.Barrier(2,timeout=5)
    def run(args,**kwargs):
     calls.append(args);self.assertNotIn('TAURI_SIGNING_PRIVATE_KEY',kwargs['env'])
     if args==['node','--test']:
      barrier.wait();kwargs['stdout'].write(b'stage-5-output\n')
      return types.SimpleNamespace(returncode=1 if 5 in fail_stages else 0)
     if 'unittest' in args:
      barrier.wait();kwargs['stdout'].write(b'stage-6-output\n')
      return types.SimpleNamespace(returncode=1 if 6 in fail_stages else 0)
     return types.SimpleNamespace(returncode=0)
    with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.dict(signed.os.environ,{'TAURI_SIGNING_PRIVATE_KEY':'fixture-key'}):
     with self.assertRaises(signed.builder.SafeError):signed.run_build(root,platform)
    status=json.loads((root/'private-output/build-info.json').read_text(encoding='utf-8'))
    self.assertEqual(status['failedStage'],expected_failed)
    self.assertEqual([s['name'] for s in status['stages']],signed.STAGE_NAMES[:6])
    self.assertFalse(any('crates/sabo-core/Cargo.toml' in c for c in calls))
    self.assertFalse(any('tauri' in c for c in calls))
    detail=(root/'private-output/build-detail.txt').read_bytes()
    self.assertLess(detail.index(b'\nSTAGE 5\nstage-5-output\n'),detail.index(b'\nSTAGE 6\nstage-6-output\n'))
class QuickVerificationTests(unittest.TestCase):
 def build(self,mode,verification=True):
  platform='windows' if signed.os.name=='nt' else 'macos';calls=[]
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}));(desktop/'package.json').write_text('{"version":"0.7.7"}')
   def run(args,**kwargs):
    calls.append(args);self.assertNotIn('TAURI_SIGNING_PRIVATE_KEY',kwargs['env']);return types.SimpleNamespace(returncode=0)
   with mock.patch.object(signed.build_runtime,'execute',side_effect=run),mock.patch.dict(signed.os.environ,{'GITHUB_RUN_ID':'77'},clear=False):
    signed.os.environ.pop('TAURI_SIGNING_PRIVATE_KEY',None)
    signed.run_build(root,platform,verification=verification,mode=mode)
   return calls,json.loads((root/'private-output/build-info.json').read_text())
 def test_quick_runs_every_check_but_never_bundles_or_needs_signing_key(self):
  calls,status=self.build('quick')
  self.assertEqual(len(calls),len(signed.STAGE_NAMES)-1);self.assertFalse(any('tauri' in c for c in calls))
  self.assertEqual(status['status'],'success');self.assertEqual(status['mode'],'quick');self.assertFalse(status['updaterSigned'])
  self.assertTrue(status['tag'].startswith('verify-quick-'));self.assertTrue(status['verificationOnly'])
 def test_every_private_crate_is_tested_under_its_own_stage_name(self):
  # 22/12/2026: task-api, transport and navigation tests never ran in CI.
  calls,status=self.build('quick')
  stage={'crates/%s/Cargo.toml'%crate:name for crate,name in [('sabo-core','core-tests'),('sabo-quests','quest-tests'),('sabo-routines','routine-tests'),('sabo-bootstrap','native-bootstrap-tests'),('sabo-task-api','task-api-tests'),('sabo-transport','transport-tests'),('sabo-navigation','navigation-tests')]}
  self.assertEqual({arg for call in calls for arg in call if arg.startswith('crates/')},set(stage))
  for manifest,name in stage.items():
   self.assertIn(manifest,calls[signed.STAGE_NAMES.index(name)]);self.assertIn(name,[s['name'] for s in status['stages']])
 def test_quick_mode_cannot_produce_a_release_build(self):
  with tempfile.TemporaryDirectory() as d:
   with self.assertRaises(signed.builder.SafeError):signed.run_build(pathlib.Path(d),'macos',verification=False,mode='quick')
 def test_full_verification_still_requires_signing_key_and_records_mode(self):
  platform='windows' if signed.os.name=='nt' else 'macos'
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d);desktop=root/'source/apps/desktop';desktop.mkdir(parents=True)
   (root/'request.json').write_text(json.dumps({'sourceCommit':'a'*40,'repository':'MinhOmega/sabo-lab-next'}));(desktop/'package.json').write_text('{"version":"0.7.7"}')
   with mock.patch.object(signed.build_runtime,'execute',return_value=types.SimpleNamespace(returncode=0)) as run,mock.patch.dict(signed.os.environ,{},clear=False):
    signed.os.environ.pop('TAURI_SIGNING_PRIVATE_KEY',None)
    with self.assertRaisesRegex(signed.builder.SafeError,'signing key'):signed.run_build(root,platform,verification=True,mode='full')
   self.assertEqual(run.call_count,len(signed.STAGE_NAMES)-1)
 def test_workflow_gives_signing_key_only_to_full_mode(self):
  workflow=(ROOT/'.github/workflows/verify-delivery.yml').read_text()
  steps=workflow.split('\n      - ')
  quick=[s for s in steps if '--mode quick' in s];full=[s for s in steps if '--mode full' in s]
  self.assertEqual(len(quick),1);self.assertEqual(len(full),1)
  self.assertIn("if: inputs.mode == 'quick'",quick[0]);self.assertNotIn('TAURI_SIGNING',quick[0]);self.assertNotIn('secrets.',quick[0])
  self.assertIn("if: inputs.mode == 'full'",full[0]);self.assertIn('TAURI_SIGNING_PRIVATE_KEY',full[0])
  self.assertEqual(workflow.count('TAURI_SIGNING_PRIVATE_KEY:'),1)
  self.assertIn('default: full',workflow);self.assertIn('run-name: Verify delivery (${{ inputs.mode }})',workflow)
  save=[s for s in steps if 'private_cache.py save' in s][0];self.assertIn("inputs.mode == 'full'",save)

class ReleaseHistoryTests(unittest.TestCase):
 def release(self,version,draft=False,complete=True):
  names=['latest.json']
  if complete:
   for _,_,_,_,suffix in signed.TARGETS.values():names+=['SaboLab-'+version+'-'+suffix,'SaboLab-'+version+'-'+suffix+'.sig']
  return {'tag_name':'app-v'+version,'draft':draft,'prerelease':False,'published_at':'2026-11-04T00:00:00Z','assets':[{'name':name} for name in names]}
 def test_history_is_bounded_numeric_and_contains_current_draft_plus_ten_signed_releases(self):
  current=self.release('0.4.5',draft=True);rows=[self.release('0.3.'+str(i)) for i in range(9,25)];history=signed.release_history(current,rows)
  self.assertEqual(history['schema'],1);self.assertEqual(len(history['releases']),11);self.assertEqual(history['releases'][0]['version'],'0.4.5');self.assertEqual(history['releases'][1]['version'],'0.3.24');self.assertTrue(all(row['manifestUrl'].startswith('https://github.com/MinhOmega/sabo-lab-build/releases/download/app-v') for row in history['releases']))
 def test_history_excludes_other_drafts_unsigned_incomplete_and_unstable_tags(self):
  current=self.release('0.4.5',draft=True);bad=self.release('0.4.4');bad['prerelease']=True
  rows=[self.release('0.4.3',draft=True),self.release('0.4.2',complete=False),{**self.release('0.4.1'),'tag_name':'app-v0.4.1-beta'},bad,self.release('0.4.0')]
  self.assertEqual([r['version'] for r in signed.release_history(current,rows)['releases']],['0.4.5','0.4.0'])
if __name__=='__main__':unittest.main()
