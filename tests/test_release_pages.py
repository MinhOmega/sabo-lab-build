"""Release listings span several pages, with drafts listed before published releases."""
import base64,io,json,os,pathlib,sys,tempfile,unittest
from unittest import mock
ROOT=pathlib.Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT/'scripts'))
import signed_release as signed

def release(version,draft=False):
 names=['latest.json']
 for _,_,_,_,suffix in signed.TARGETS.values():names+=['SaboLab-'+version+'-'+suffix,'SaboLab-'+version+'-'+suffix+'.sig']
 return {'id':1,'tag_name':'app-v'+version,'draft':draft,'prerelease':False,'published_at':'2026-11-04T00:00:00Z','assets':[{'name':name,'id':i} for i,name in enumerate(names)]}

class ReleasePagesTests(unittest.TestCase):
 def setUp(self):
  self.rows=[];self.calls=[]
  patcher=mock.patch.object(signed,'public_api',side_effect=self.api);patcher.start();self.addCleanup(patcher.stop)
 def api(self,path,method='GET',data=None,**_):
  self.calls.append((method,path))
  if method!='GET':return {}
  page=int(path.rsplit('page=',1)[1]);return self.rows[(page-1)*100:page*100]
 def test_finalize_history_reads_published_releases_behind_many_drafts(self):
  current=release('0.5.0',draft=True)
  self.rows=[current]+[release('0.1.'+str(i),draft=True) for i in range(150)]+[release('0.4.'+str(i)) for i in range(20)]
  signature=base64.b64encode(b'trusted comment: timestamp:1\tfile:fixture\tversion:0.5.0')
  opener=mock.Mock();opener.open.side_effect=lambda *_,**__:io.BytesIO(signature)
  uploaded={}
  folder=tempfile.TemporaryDirectory();self.addCleanup(folder.cleanup)
  self.addCleanup(os.chdir,os.getcwd());os.chdir(folder.name)
  with mock.patch.dict(os.environ,{'GH_TOKEN':'test-only'}),mock.patch.object(signed.urllib.request,'build_opener',return_value=opener),mock.patch.object(signed,'ensure_empty_release_tag'),mock.patch.object(signed,'upload',side_effect=lambda _,path:uploaded.update({path.name:json.loads(path.read_text())})):
   signed.finalize('app-v0.5.0')
  self.assertEqual([row['version'] for row in uploaded['history.json']['releases']],['0.5.0']+['0.4.'+str(i) for i in range(19,9,-1)])
  self.assertEqual(self.calls[-1][0],'PATCH')
 def test_find_release_looks_past_the_first_page_and_stops_when_found(self):
  self.rows=[release('0.1.'+str(i),draft=True) for i in range(100)]+[release('0.4.'+str(i)) for i in range(150)]
  self.assertEqual(signed.find_release('app-v0.4.0')['tag_name'],'app-v0.4.0');self.assertEqual(len(self.calls),2)
  self.assertIsNone(signed.find_release('app-v9.9.9'))
 def test_listing_is_bounded_and_never_returns_a_partial_history(self):
  self.rows=[release('0.1.'+str(i),draft=True) for i in range(600)]
  with self.assertRaises(signed.builder.SafeError):signed.release_history(release('0.5.0',draft=True),signed.public_releases())
  self.assertEqual(len(self.calls),5)
if __name__=='__main__':unittest.main()
