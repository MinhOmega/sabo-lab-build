import io, pathlib, sys, tarfile, tempfile, tomllib, types, unittest
from unittest import mock
sys.path.insert(0,str(pathlib.Path(__file__).parents[1]/'scripts'))
import builder as b
import private_cache as cache
MANIFEST=b'[workspace]\nresolver="3"\nmembers=["crates/sabo-core","apps/desktop/src-tauri"]\nexclude=["spikes/frida-gum-rust"]\n[workspace.package]\nedition="2021"\n[workspace.dependencies]\nserde="1.0.219"\n'
LOCK=b'version=4\n[[package]]\nname="sabo-core"\nversion="0.1.0"\n[[package]]\nname="serde"\nversion="1.0.219"\nsource="registry+https://github.com/rust-lang/crates.io-index"\nchecksum="abc"\n'

def tar(path,files=(),links=()):
 with tarfile.open(path,'w:gz') as t:
  for name,data in files:
   item=tarfile.TarInfo(name);item.size=len(data);t.addfile(item,io.BytesIO(data))
  for name,kind in links:
   item=tarfile.TarInfo(name);item.type=kind;item.linkname='/outside';t.addfile(item)
 return path

def write(p,data):
 p.parent.mkdir(parents=True,exist_ok=True);p.write_bytes(data);return p

def extracted(root): return {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file()}

class RootCargoWorkspaceTests(unittest.TestCase):
 def test_root_manifests_are_shipped_and_nothing_else_at_root_or_outside_prefixes(self):
  kept=[('repo/Cargo.toml',MANIFEST),('repo/Cargo.lock',LOCK),('repo/README.md',b'# fixture'),('repo/.gitignore',b'/target'),('repo/apps/desktop/src-tauri/Cargo.toml',b'[package]'),('repo/apps/desktop/src/main.rs',b'fn main(){}'),('repo/crates/sabo-core/Cargo.toml',b'[package]'),('repo/crates/sabo-core/src/lib.rs',b'pub fn f(){}'),('repo/scripts/prepare-assets.py',b'print(1)'),('repo/reference/csharp-recovered/AI.Auto.Resources.FridaNative.dll',b'fixture')]
  dropped=[('repo/notes.txt',b'x'),('repo/rust-toolchain.toml',b'[toolchain]'),('repo/Cargo.toml.orig',b'x'),('repo/.cargo/config.toml',b'[build]'),('repo/package.json',b'{}'),('repo/spikes/frida-gum-rust/Cargo.toml',b'[package]'),('repo/tools/Cargo.toml',b'[package]'),('repo/reference/csharp-recovered/other.txt',b'x'),('repo/research/private-detail.txt',b'x')]
  self.assertEqual(b.shipped_root_files(),{'Cargo.toml','Cargo.lock','README.md','.gitignore'})
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d)/'source';b.unpack(tar(pathlib.Path(d)/'src.tar.gz',kept+dropped),root)
   self.assertEqual(extracted(root),{name[5:] for name,_ in kept})
   self.assertEqual({p.name for p in root.iterdir() if p.is_file()},b.shipped_root_files())
   for name,data in kept:self.assertEqual((root/name[5:]).read_bytes(),data,name)
   for name,_ in dropped:self.assertFalse((root/name[5:]).exists(),name)
   self.assertEqual({p.name for p in root.iterdir() if p.is_dir()},{'apps','crates','scripts','reference'})
 def test_archive_without_root_manifests_keeps_the_previous_selection(self):
  kept=[('repo/apps/main.rs',b'a'),('repo/crates/sabo-core/Cargo.toml',b'b'),('repo/README.md',b'c'),('repo/.gitignore',b'd'),('repo/reference/csharp-recovered/AI.Auto.Code.Frida.v2.FridaScript.js',b'e'),('repo/services/license/tests/license.test.mjs',b'f')]
  dropped=[('repo/notes.txt',b'x'),('repo/research/private-detail.txt',b'x'),('repo/services/license/.dev.vars',b'x'),('repo/reference/csharp-recovered/other.txt',b'x')]
  names=[name for name,_ in kept+dropped]
  previous={rel for rel in (b.valid_archive_path(name,'repo') for name in names) if rel.startswith(b.ALLOWED_PREFIXES) or rel in b.RECOVERED or rel in ('README.md','.gitignore')}
  self.assertEqual(previous,{name[5:] for name,_ in kept})
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d)/'source';b.unpack(tar(pathlib.Path(d)/'src.tar.gz',kept+dropped),root)
   self.assertEqual(extracted(root),previous);self.assertFalse((root/'research').exists())
   self.assertEqual({p.name for p in root.iterdir()},{'README.md','.gitignore','apps','crates','reference','services'})
 def test_linked_root_manifests_and_unsafe_paths_are_still_rejected(self):
  for name in ['repo/../Cargo.toml','repo/Cargo.toml/../../escape','repo/Cargo.toml/../Cargo.lock','/repo/Cargo.toml','repo\\Cargo.lock','repo/C:/Cargo.toml','other/Cargo.toml']:
   with self.subTest(name=name):
    with self.assertRaises(b.SafeError):b.valid_archive_path(name,'repo')
  for name,kind in [('repo/Cargo.toml',tarfile.SYMTYPE),('repo/Cargo.lock',tarfile.SYMTYPE),('repo/Cargo.toml',tarfile.LNKTYPE),('repo/Cargo.lock',tarfile.LNKTYPE),('repo/Cargo.toml',tarfile.FIFOTYPE),('repo/Cargo.lock',tarfile.CHRTYPE)]:
   with self.subTest(name=name,kind=kind),tempfile.TemporaryDirectory() as d:
    root=pathlib.Path(d)/'source'
    with self.assertRaises(b.SafeError):b.unpack(tar(pathlib.Path(d)/'src.tar.gz',links=[(name,kind)]),root)
    self.assertEqual(list(root.iterdir()),[])
  with tempfile.TemporaryDirectory() as d:
   root=pathlib.Path(d)/'source';archive=tar(pathlib.Path(d)/'src.tar.gz',[('repo/apps/main.rs',b'a')],[('repo/Cargo.toml',tarfile.SYMTYPE)])
   with self.assertRaises(b.SafeError):b.unpack(archive,root)
   self.assertFalse((root/'Cargo.toml').exists());self.assertFalse((root/'Cargo.toml').is_symlink());self.assertTrue((root/'apps/main.rs').is_file())
 def test_dependency_key_tracks_the_root_workspace_but_not_workspace_member_versions(self):
  with tempfile.TemporaryDirectory() as d,mock.patch.object(cache.subprocess,'run',return_value=types.SimpleNamespace(stdout='rustc fixture')):
   root=pathlib.Path(d);source=root/'source'
   write(source/'Cargo.toml',MANIFEST);write(source/'Cargo.lock',LOCK);write(source/'crates/sabo-core/Cargo.toml',b'[package]\nname="sabo-core"\nversion="0.1.0"\n[dependencies]\nserde={ workspace=true }\n');write(source/'apps/desktop/src-tauri/Cargo.toml',b'[package]\nname="desktop"\nversion="0.3.19"\n')
   for skipped in ('target/debug','vendor/serde','node_modules/x'):write(source/skipped/'Cargo.toml',MANIFEST)
   def plan(): return cache.dependency_config(source),cache.plan(root,'windows')['key']
   def after(path,old,new):
    original=path.read_text();self.assertIn(old,original);path.write_text(original.replace(old,new))
    try: return plan()
    finally: path.write_text(original)
   base=plan();config,key=base
   # Keys are `str(path.relative_to(source))`, so they use the host path separator.
   core=str((source/'crates/sabo-core/Cargo.toml').relative_to(source))
   self.assertEqual(set(config),{'Cargo.toml','Cargo.lock',core,str((source/'apps/desktop/src-tauri/Cargo.toml').relative_to(source))})
   self.assertEqual(set(config['Cargo.toml']),{'workspace'});self.assertEqual(set(config['Cargo.toml']['workspace']),{'resolver','members','exclude','package','dependencies'})
   self.assertEqual(config['Cargo.lock'],[{'name':'serde','version':'1.0.219','source':'registry+https://github.com/rust-lang/crates.io-index','checksum':'abc'}])
   self.assertEqual(config[core],{'dependencies':{'serde':{'workspace':True}}})
   for label,path,old,new in [
    ('workspace dependency version',source/'Cargo.toml','serde="1.0.219"','serde="1.0.220"'),
    ('workspace members',source/'Cargo.toml','"apps/desktop/src-tauri"]','"apps/desktop/src-tauri","crates/sabo-quests"]'),
    ('workspace exclude',source/'Cargo.toml','exclude=["spikes/frida-gum-rust"]','exclude=[]'),
    ('workspace package',source/'Cargo.toml','edition="2021"','edition="2024"'),
    ('root lock third-party pin',source/'Cargo.lock','checksum="abc"','checksum="changed"')]:
    with self.subTest(change=label):self.assertNotEqual(after(path,old,new),base)
   for label,path,old,new in [
    ('member package version',source/'apps/desktop/src-tauri/Cargo.toml','version="0.3.19"','version="0.3.20"'),
    ('root lock member version',source/'Cargo.lock','name="sabo-core"\nversion="0.1.0"','name="sabo-core"\nversion="0.1.1"'),
    ('manifest under target/vendor/node_modules',source/'vendor/serde/Cargo.toml','edition="2021"','edition="2024"')]:
    with self.subTest(change=label):self.assertEqual(after(path,old,new),base)
 def test_dependency_config_is_unchanged_for_sources_without_a_root_workspace(self):
  previous=('dependencies','dev-dependencies','build-dependencies','target','features','profile','patch')
  with tempfile.TemporaryDirectory() as d:
   source=pathlib.Path(d)/'source'
   write(source/'crates/sabo-core/Cargo.toml',b'[package]\nname="sabo-core"\nversion="0.1.0"\n[dependencies]\nserde="1"\n[features]\nx=[]\n');write(source/'crates/sabo-core/Cargo.lock',LOCK);write(source/'apps/desktop/src-tauri/Cargo.toml',b'[package]\nname="desktop"\nversion="0.3.19"\n');write(source/'apps/desktop/src-tauri/Cargo.lock',LOCK)
   config=cache.dependency_config(source)
   self.assertEqual(set(config),{str(p.relative_to(source)) for p in source.rglob('*') if p.name in ('Cargo.toml','Cargo.lock')})
   for path in sorted(source.rglob('Cargo.toml')):
    data=tomllib.loads(path.read_text(encoding='utf-8'))
    self.assertEqual(config[str(path.relative_to(source))],{k:v for k,v in data.items() if k in previous})
if __name__=='__main__':unittest.main()
