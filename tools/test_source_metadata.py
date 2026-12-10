"""Byte coverage, unknown labels, private tracks, corruption and deletion gate."""
import tempfile,unittest,struct,json,zipfile,sys,hashlib,threading
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import source_metadata as m

def box(kind,data):return struct.pack('>I4s',len(data)+8,kind)+data
def fixture(path):
 ftyp=box(b'ftyp',b'isom\0\0\0\0isom');picture=b'\x65VIDEO-FRAMES';sei=b'\x06ORIGINAL-INBAND-SEI';v=struct.pack('>I',len(picture))+picture+struct.pack('>I',len(sei))+sei;a=b'AUDIO';tag=b'UNKNOWN-DJI-TELEMETRY';media=v+a+tag;offset=len(ftyp)+8
 def track(handler,data,off):
  stsz=box(b'stsz',b'\0'*4+struct.pack('>II',len(data),1))
  stsc=box(b'stsc',b'\0'*4+struct.pack('>IIII',1,1,1,1))
  stco=box(b'stco',b'\0'*4+struct.pack('>II',1,off))
  stsd=box(b'stsd',b'\0'*4+struct.pack('>I',1)+box(b'avc1',b'\0'*78+box(b'avcC',b'\x01\x64\x00\x1f\xff'))) if handler==b'vide' else b''
  stbl=box(b'stbl',stsd+stsz+stsc+stco)
  return box(b'trak',box(b'mdia',box(b'hdlr',b'\0'*8+handler)+box(b'minf',stbl)))
 moov=box(b'moov',track(b'vide',v,offset)+track(b'soun',a,offset+len(v))+track(b'meta',tag,offset+len(v)+len(a))+box(b'uuid',b'UNRECOGNIZED-CAMERA-TAG'))
 path.write_bytes(ftyp+box(b'mdat',media)+moov+box(b'uuid',b'EXTRA-UNKNOWN-LABEL'))
 return v,a,tag

class MetadataTests(unittest.TestCase):
 def setUp(self):self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.src=self.root/'source.mp4';self.dst=self.root/'output.mp4';fixture(self.src)
 def tearDown(self):self.tmp.cleanup()
 def test_exact_unknown_metadata_and_telemetry_survive(self):
  fork=self.src.with_name('._'+self.src.name);fork.write_bytes(b'ORIGINAL-FINDER-TAGS')
  original=self.src.read_bytes();r=m.preserve(self.src,self.dst,m.sha(self.src));manifest=m.verify(self.root/r['name'],r,self.src)
  with zipfile.ZipFile(self.root/r['name']) as z:
   data=z.read('original-metadata.bin');self.assertIn(b'ORIGINAL-INBAND-SEI',data);self.assertIn(b'UNKNOWN-DJI-TELEMETRY',data);self.assertIn(b'EXTRA-UNKNOWN-LABEL',data);self.assertIn(b'UNRECOGNIZED-CAMERA-TAG',data);self.assertNotIn(b'VIDEO-FRAMES',data);self.assertNotIn(b'AUDIO',data);self.assertEqual(z.read('original-appledouble.bin'),fork.read_bytes())
  self.assertEqual(original,self.src.read_bytes());self.assertEqual(manifest['source_size'],len(original))
 def test_corruption_and_wrong_identity_rejected(self):
  r=m.preserve(self.src,self.dst,m.sha(self.src));p=self.root/r['name'];p.write_bytes(p.read_bytes()+b'x')
  with self.assertRaises(ValueError):m.verify(p,r,self.src)
 def test_fragment_and_invalid_layout_fail_closed(self):
  self.src.write_bytes(self.src.read_bytes()+box(b'moof',b''))
  with self.assertRaises(ValueError):m.preserve(self.src,self.dst,m.sha(self.src))
  self.assertFalse(Path(str(self.dst)+m.SUFFIX).exists())
 def test_archive_coverage_and_original_state_must_match(self):
  r=m.preserve(self.src,self.dst,m.sha(self.src));raw=self.src.read_bytes().replace(b'EXTRA-UNKNOWN-LABEL',b'EXTRA-UNKNOWN-ALTER');self.src.write_bytes(raw)
  with self.assertRaises(ValueError):m.verify(self.root/r['name'],r,self.src)
 def test_reuse_does_not_overwrite_other_source(self):
  r=m.preserve(self.src,self.dst,m.sha(self.src));old=(self.root/r['name']).read_bytes()
  with self.assertRaises(ValueError):m.preserve(self.src,self.dst,'0'*64)
  self.assertEqual(old,(self.root/r['name']).read_bytes())
 def test_delete_blocked_when_metadata_archive_is_missing(self):
  import compressor as c
  self.dst.write_bytes(b'encoded');record={'verified':True,'source':str(self.src),'output':str(self.dst),'source_sha256':m.sha(self.src),'output_sha256':m.sha(self.dst),'source_state':c.file_state(self.src),'output_state':c.file_state(self.dst),'metadata_preservation':{'name':'absent.zip','method':m.METHOD,'sha256':'0'*64}}
  with self.assertRaises((ValueError,OSError)):c.recycle(record,self.root/'record.json',threading.Event(),'permanent',fast=True)
  self.assertTrue(self.src.exists())
 def test_full_compression_worker_publishes_verified_metadata(self):
  import subprocess,queue,types
  import compressor as c
  subprocess.run([c.executable('ffmpeg'),'-v','error','-y','-f','lavfi','-i','testsrc2=size=128x96:rate=25','-f','lavfi','-i','sine=frequency=440','-t','1','-c:v','libx264','-c:a','aac','-metadata','comment=OriginalCameraLabel',str(self.src)],check=True)
  with self.src.open('ab') as f:f.write(box(b'uuid',b'UNRECOGNIZED-CAMERA-TAG'))
  owner=types.SimpleNamespace(cancel=threading.Event(),events=queue.Queue(),verification_mode='cpu',progress={},manifests=[],last_error=None)
  c.App.compress(owner,[(self.src,self.dst)],('压缩较猛','中等压缩','CPU（较慢）',False,False))
  self.assertIsNone(owner.last_error);self.assertTrue(self.dst.exists());self.assertTrue(self.src.exists())
  record=json.loads(Path(str(self.dst)+'.dji.json').read_text());self.assertTrue(record['metadata_preservation']['verified'])
  m.verify(self.dst.parent/record['metadata_preservation']['name'],record['metadata_preservation'],self.src)
 def test_staged_return_carries_bundle_and_removes_only_verified_staging(self):
  import temp_storage as staging,compressor as c
  self.dst.write_bytes(b'encoded');r=m.preserve(self.src,self.dst,m.sha(self.src));record={'verified':True,'source':str(self.src),'output':str(self.dst),'source_sha256':m.sha(self.src),'output_sha256':m.sha(self.dst),'metadata_preservation':r}
  c.save_record(Path(str(self.dst)+'.dji.json'),record)
  target=self.root/'final'/'renamed.mp4';entry={'source':str(self.src),'staged':str(self.dst),'target':str(target),'delete_mode':False}
  original_save=staging.save;original_free=staging.free
  try:
   staging.save=lambda:None;staging.free=lambda _:10**12
   staging._return_one(entry)
  finally:staging.save=original_save;staging.free=original_free
  saved=json.loads(Path(str(target)+'.dji.json').read_text());m.verify(target.parent/saved['metadata_preservation']['name'],saved['metadata_preservation'],self.src)
  self.assertFalse(Path(str(self.dst)+m.SUFFIX).exists());self.assertTrue(self.src.exists())
 def test_retime_moves_bundle_and_undo_restores_it(self):
  import retime
  folder=self.root/'11.26_ORG';folder.mkdir();src=folder/'20261126_120000_ORG_001.mp4';fixture(src)
  r=m.preserve(src,src,m.sha(src));Path(str(src)+'.dji.json').write_text(json.dumps({'source':str(src),'metadata_preservation':r}))
  result=retime.apply(folder,{'mode':'offset','offset_seconds':3600,'approx':False})
  renamed=folder/'20261126_130000_ORG_001.mp4';self.assertTrue(Path(str(renamed)+m.SUFFIX).exists())
  last=retime.last_batch([self.root]);retime.undo(last[0],last[1]);self.assertTrue(Path(str(src)+m.SUFFIX).exists())
if __name__=='__main__':unittest.main(verbosity=2)
