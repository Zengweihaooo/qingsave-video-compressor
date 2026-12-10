"""Independent SQL retrieval contract; no real media or owning database writes."""
import json,sys,tempfile,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from upload_manager import Ledger
import media_catalog as m

class CatalogTest(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory();self.l=Ledger(self.tmp.name)
 def tearDown(self):self.tmp.cleanup()
 def add(self,name='CAM_20261205120000_0001_D.MP4',role='original'):
  with self.l.connect() as c:return self.l.file(c,name,role)
 def ingest(self,fid,probe):
  with self.l.connect() as c:
   eid=self.l.evidence(c,'test_probe','isolated fixture',probe)
   return m.ingest(c,fid,eid,probe,'2026-12-10T12:00:00Z','fresh_ffprobe',size=1000,measured_at='2026-12-10T11:59:59Z',measured_at_basis='actual_ffprobe_capture')
 def row(self,fid):
  with self.l.connect() as c:return dict(c.execute('SELECT * FROM catalog_files WHERE file_id=?',(fid,)).fetchone())
 def test_no_bitrate_or_codec_guess_from_name(self):
  fid=self.add('20261205_120000_CMP_001.mp4','compressed');self.ingest(fid,{'format':{'duration':'10','bit_rate':'800'},'streams':[{'index':0,'codec_type':'video','codec_name':'hevc','width':1920,'height':1080,'avg_frame_rate':'30000/1001'}]});r=self.row(fid)
  self.assertIsNone(r['is_qingsave_compressed']);self.assertEqual(r['compression_state'],'compressed_name_or_history_only');self.assertIsNone(r['video_reported_bitrate_bps']);self.assertEqual(r['reported_format_bitrate_bps'],800);self.assertEqual(r['calculated_file_average_bitrate_bps'],800);self.assertAlmostEqual(r['avg_fps'],29.97002997)
 def test_all_streams_and_tag_search_remain_independent(self):
  fid=self.add();self.ingest(fid,{'format':{'duration':'5','tags':{'encoder':'Osmo 360'}},'streams':[{'index':0,'codec_type':'video','codec_name':'mjpeg','width':100,'height':100,'disposition':{'attached_pic':1}},{'index':2,'codec_type':'video','codec_name':'hevc','width':5760,'height':2880,'bit_rate':'99000000'},{'index':3,'codec_type':'audio','codec_name':'aac','bit_rate':'192000','sample_rate':'48000','channels':2},{'index':4,'codec_type':'data','codec_name':'bin_data','tags':{'handler_name':'DJI telemetry'}}]});r=self.row(fid);self.assertEqual(r['primary_video_index'],2);self.assertEqual(r['other_stream_count'],1)
  with self.l.connect() as c:self.assertEqual(c.execute("SELECT value FROM catalog_tags WHERE name='handler_name'").fetchone()[0],'DJI telemetry');self.assertEqual(c.execute('SELECT count(*) FROM catalog_streams').fetchone()[0],4)
 def test_copy_output_and_original_derivative_cloud_are_distinct(self):
  sid=self.add();oid=self.add('20261205_120000_CMP_001.mp4','compressed')
  with self.l.connect() as c:
   eid=self.l.evidence(c,'compression_record','fixture',{'verified':True,'video_copy':True,'source_sha256':'a'*64,'output_sha256':'b'*64})
   c.execute('INSERT INTO links VALUES(?,?,?)',(sid,oid,eid))
  self.assertEqual(self.row(oid)['is_qingsave_compressed'],1);self.assertEqual(self.row(oid)['video_transcoded'],0);self.assertEqual(self.row(sid)['is_qingsave_compressed'],0)
  with self.l.connect() as c:
   eid=self.l.evidence(c,'cloud_observation','fixture',{});c.execute('INSERT INTO cloud_groups VALUES(?,?,?,?,?,?,?,?,?)',('g','cloud','cloud_verified',1,10,1,10,eid,'2026-12-10'));c.execute('INSERT INTO cloud_items VALUES(?,?,?,?)',('g',oid,'clip.mp4',10))
  self.assertEqual(self.row(sid)['verified_cloud_observations_for_this_file'],0);self.assertEqual(self.row(sid)['compressed_derivatives_with_verified_cloud_copy'],1);self.assertEqual(self.row(oid)['cloud_content_hash_verified'],0)
 def test_legacy_probe_keeps_unknown_capture_time_and_idempotency(self):
  fid=self.add()
  with self.l.connect() as c:
   eid=self.l.evidence(c,'old_probe','fixture',{});p={'format':{'duration':'5'}}
   a=m.ingest(c,fid,eid,p,'2026-12-10','retained_saved_probe',size=1000);b=m.ingest(c,fid,eid,p,'2026-12-11','retained_saved_probe',size=1000);self.assertEqual(a,b)
   self.assertEqual(c.execute('select count(*) from media_probes').fetchone()[0],1)
  r=self.row(fid);self.assertIsNone(r['probe_measured_at']);self.assertEqual(r['probe_measured_at_basis'],'unknown_original_capture_time');self.assertIsNone(r['video_codec'])
 def test_proxy_suffix_and_unknown_false_verified_record(self):
  sid=self.add('20261205_120000_ORG_001_LRF.mp4');self.assertEqual(self.row(sid)['compression_state'],'proxy')
  oid=self.add('x_CMP_001.mp4','compressed')
  with self.l.connect() as c:
   eid=self.l.evidence(c,'compression_record','fixture',{'verified':True});c.execute('INSERT INTO links VALUES(?,?,?)',(sid,oid,eid))
  self.assertIsNone(self.row(oid)['is_qingsave_compressed']);self.assertEqual(self.row(oid)['metadata_preservation_state'],'legacy_or_unverified')
 def test_old_viewless_schema_migrates_without_losing_data(self):
  fid=self.add();again=Ledger(self.tmp.name);self.assertEqual(self.row(fid)['file_id'],fid)
  with again.connect() as c:self.assertEqual(c.execute('PRAGMA foreign_key_check').fetchall(),[])
 def test_file_average_uses_container_not_shorter_picture_duration(self):
  fid=self.add();self.ingest(fid,{'format':{'duration':'20'},'streams':[{'index':0,'codec_type':'video','codec_name':'hevc','duration':'10'},{'index':1,'codec_type':'audio','duration':'20'}]});r=self.row(fid)
  self.assertEqual(r['calculated_file_average_bitrate_bps'],400);self.assertEqual(r['container_duration_seconds'],20);self.assertEqual(r['probed_duration_seconds'],10);self.assertEqual(r['calculated_bitrate_duration_basis'],'format_duration')
 def test_metadata_zip_cloud_membership_is_independently_queryable(self):
  oid=self.add('20261205_120000_CMP_001.mp4','compressed');name='20261205_120000_CMP_001.mp4.source-metadata.zip';items=[{'name':'20261205_120000_CMP_001.mp4','size':10},{'name':name,'size':20,'sha256':'c'*64,'kind':'source_metadata'},{'name':'clip.mp4.dji.json','size':1}]
  self.l.register_cloud('hidden/video/day',items,'cloud_verified','fixture',3,31)
  with self.l.connect() as c:
   eid=self.l.evidence(c,'fixture','metadata check',{});c.execute('INSERT INTO metadata_archives VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(oid,eid,name,'/local/'+name,'bmff-metadata-byte-ranges-v2','c'*64,'a'*64,1,'2026-12-10','archive_verified','2026-12-10',None))
   self.assertEqual(c.execute('SELECT count(*) FROM catalog_cloud_artifacts').fetchone()[0],3)
   self.assertEqual(c.execute('SELECT verified_cloud_artifact_observations FROM catalog_metadata').fetchone()[0],1)
   self.assertEqual(c.execute("SELECT cloud_content_hash_verified FROM catalog_cloud_artifacts WHERE name=?",(name,)).fetchone()[0],0)
 def test_retained_probe_cannot_get_new_capture_timestamp(self):
  fid=self.add();probe={'format':{'duration':'5'},'streams':[{'codec_type':'video','codec_name':'hevc'}]}
  self.l.save_timeline(fid,'20261205_120000.mp4',probe,'fixture',measured_at='2026-12-05T12:00:00Z');self.l.save_timeline(fid,'20261205_120000.mp4')
  r=self.row(fid);self.assertEqual(r['probe_measured_at'],'2026-12-05T12:00:00Z');self.assertEqual(r['probe_source_kind'],'retained_saved_probe')

if __name__=='__main__':unittest.main(verbosity=2)
