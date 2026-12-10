"""Ledger regression: identity, offline state, proof gates, idempotency and immutability."""
import tempfile,unittest,sys,json,hashlib,os
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from upload_manager import Ledger
class LedgerTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.base=Path(self.tmp.name);self.vol=self.base/'disk';self.vol.mkdir();self.connected=True
  self.data=self.base/'data';self.l=Ledger(self.data,[self.vol],mounted=lambda _:self.connected)
  self.org=self.vol/'11.26_ORG'/'20261126_100000_ORG_001.mp4';self.org.parent.mkdir();self.org.write_bytes(b'original')
  self.out=self.vol/'11.26_CMP'/'20261126_100000_CMP_001.mp4';self.out.parent.mkdir();self.out.write_bytes(b'compressed')
  self.rec={'source':str(self.org),'output':str(self.out),'source_sha256':hashlib.sha256(self.org.read_bytes()).hexdigest(),'output_sha256':hashlib.sha256(self.out.read_bytes()).hexdigest(),'verified':True,'source_state':self.st(self.org),'output_state':self.st(self.out)}
  Path(str(self.out)+'.dji.json').write_text(json.dumps(self.rec))
 def st(self,p):
  s=p.stat();return {'size':s.st_size,'mtime_ns':s.st_mtime_ns}
 def tearDown(self):self.tmp.cleanup()
 def test_no_proof_no_upload(self):
  Path(str(self.out)+'.dji.json').unlink();self.l.scan();self.assertEqual(self.l.prepare()['video_count'],0)
 def test_original_metadata_bundle_is_required_upload_companion(self):
  import source_metadata as meta
  from test_source_metadata import fixture
  fixture(self.org);self.rec['source_sha256']=meta.sha(self.org);self.rec['source_state']=self.st(self.org)
  self.rec['metadata_preservation']=meta.preserve(self.org,self.out,self.rec['source_sha256'])
  Path(str(self.out)+'.dji.json').write_text(json.dumps(self.rec));self.l.scan()
  batch=self.l.prepare();self.assertEqual(batch['video_count'],1)
  self.assertEqual(len(batch['groups'][0]['files']),3)
  self.assertEqual(self.l.folder_snapshots()[0]['file_count'],3)
  archive=self.out.parent/self.rec['metadata_preservation']['name'];archive.write_bytes(b'corrupted')
  self.l.scan();self.assertEqual(self.l.prepare()['video_count'],0)
 def test_cleanup_receipt_requires_proof_and_absence_and_survives_scan(self):
  self.l.scan();items=[{'path':str(self.org),'size':8}]
  with self.assertRaises(ValueError):self.l.record_local_removals(items,'test-only cleanup')
  self.org.unlink()
  with self.assertRaises(ValueError):self.l.record_local_removals(items,'test-only cleanup')
  group=self.l.folder_snapshots()[0];self.l.register_cloud('cloud',group['files'],'cloud_verified','matched cloud',group['file_count'],group['bytes'])
  self.l.record_local_removals(items,'test-only cleanup');self.l.scan()
  self.assertEqual(self.l.rows()[0]['locations'][0]['availability'],'deleted')
  self.connected=False;self.assertEqual(self.l.rows()[0]['locations'][0]['availability'],'deleted')
 def test_record_only_not_hash_verified(self):
  self.l.scan(False);self.assertEqual(self.l.prepare()['video_count'],0)
 def test_hash_gate_detects_same_size_change(self):
  self.l.scan();self.assertEqual(self.l.prepare()['video_count'],1)
  self.out.write_bytes(b'corrupted!');self.l.scan();self.assertEqual(self.l.prepare()['video_count'],0)
 def test_offline_not_deleted(self):
  self.l.scan();self.connected=False;self.l.scan();r=self.l.rows()[0];self.assertTrue(all(x['availability']=='offline' for x in r['locations']));self.assertEqual(self.l.prepare()['video_count'],0)
 def test_missing_file_retains_identity(self):
  self.l.scan();fid=self.l.rows()[0]['id'];self.org.unlink();self.l.scan();r=self.l.rows()[0];self.assertEqual(r['id'],fid);self.assertEqual(r['locations'][0]['availability'],'missing')
 def test_client_completion_never_claims_verified(self):
  self.l.scan();items=[{'name':self.out.name,'local_path':str(self.out),'size':self.out.stat().st_size}]
  self.l.register_cloud('隐藏空间/视频/2026.11/11.26_CMP',items,'client_completed','UI observed')
  self.assertEqual(self.l.rows()[0]['cloud_state'],'client_completed');self.assertEqual(self.l.prepare()['video_count'],0)
  with self.assertRaises(ValueError):self.l.register_cloud('cloud',items,'cloud_verified','UI',1,999)
  self.l.register_cloud('cloud',items,'cloud_verified','UI exact count and bytes',1,10)
  self.assertEqual(self.l.prepare()['video_count'],0)
 def test_scan_and_manifest_idempotent(self):
  before=(self.org.read_bytes(),self.out.read_bytes(),self.st(self.org),self.st(self.out));self.l.scan();one=self.l.prepare();self.l.scan();two=self.l.prepare();self.assertEqual(one['id'],two['id']);self.assertEqual(self.l.summary()['logical_rows'],1);self.assertEqual(before,(self.org.read_bytes(),self.out.read_bytes(),self.st(self.org),self.st(self.out)))
 def test_hash_identity_survives_move_and_keeps_old_name(self):
  self.l.scan();old=self.l.rows()[0]['id'];new=self.org.with_name('20261126_120000_ORG_001.mp4');self.org.rename(new)
  rec={**self.rec,'source':str(new)};Path(str(self.out)+'.dji.json').write_text(json.dumps(rec));self.l.scan();rows=self.l.rows();self.assertEqual(len(rows),1);self.assertEqual(rows[0]['id'],old);self.assertEqual(len(rows[0]['locations']),2)
 def test_manual_folder_proof_requires_both_exact_totals(self):
  self.l.scan();g=self.l.folder_snapshots()[0]
  with self.assertRaises(ValueError):self.l.record_folder(g['folder'],'cloud_verified',g['file_count'],g['bytes']+1,'Baidu Details')
  self.l.record_folder(g['folder'],'cloud_verified',g['file_count'],g['bytes'],'Baidu Details manually read');self.assertEqual(self.l.prepare()['video_count'],0)
 def test_queued_upload_is_not_prepared_again(self):
  self.l.scan();manifest=self.l.prepare();self.l.record_batch_event(manifest['id'],'queued','UI queue',{'groups':['11.26_CMP']});self.assertEqual(self.l.prepare()['video_count'],0);self.assertEqual(self.l.summary()['ready'],0)
  items=manifest['groups'][0]['files'];self.l.register_cloud('隐藏空间/视频/2026.11/11.26_CMP',items,'failed','UI failure');self.assertEqual(self.l.prepare()['video_count'],1)
 def test_sd_history_reconciles_scanned_move_without_duplicates(self):
  old=self.org.with_name('old-source-name.mp4');self.org.rename(old)
  records=[{'dest':str(old),'relative':'DCIM/CAM_123.MP4','sha256':self.rec['source_sha256'],'size':8}]
  (self.data/'sd-imports.jsonl').write_text('\n'.join(json.dumps(x) for x in records))
  self.l.scan();new=old.with_name('new-source-name.mp4');old.rename(new)
  records.append({**records[0],'dest':str(new)})
  (self.data/'sd-imports.jsonl').write_text('\n'.join(json.dumps(x) for x in records));self.l.scan()
  with self.l.connect() as c:
   ids={r[0] for r in c.execute('SELECT file_id FROM locations WHERE path IN (?,?)',(str(old),str(new)))}
  self.assertEqual(len(ids),1)
 def test_legacy_cloud_subset_not_whole_date(self):
  self.l.scan();d={'groups':[{'name':'11.26_CMP','tasks':[],'files':[{'name':self.out.name,'original_path':str(self.out),'size':10}]}],'cloud_verified':[{'name':'11.26_CMP','file_count':1,'bytes':10,'cloud_path':'cloud','at':'2026-01-01'}]};self.l.import_legacy(d,'historical snapshot');self.l.import_legacy(d,'historical snapshot');self.assertEqual(self.l.summary()['cloud_verified'],1);self.assertEqual(self.l.prepare()['video_count'],0)
if __name__=='__main__':unittest.main(verbosity=2)
