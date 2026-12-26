"""Synthetic inventory and catalogue regression tests. No mounted media needed."""
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import compressor
import library
import windows_inventory as win
from upload_manager import Ledger
from import_windows_inventory import import_manifest

PROBE = {'format':{'duration':'7'},'streams':[{'codec_type':'video','codec_name':'hevc','duration':'6'}]}
FILM = b'film' * 4096
NAME = 'CAM_20990101112233_003_D.mp4'


class Inventory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root = self.base/'disk'
        self.root.mkdir()
        self.ledger = Ledger(self.base/'data',mounted=lambda root: True)
        self.db = self.ledger.db_path
        self.video = self.root/NAME
        self.video.write_bytes(FILM)
        volume = patch.object(win,'volume_info',return_value=(self.root,dict(serial='AB12',label='Test',
                       disk_type='HDD',filesystem='TestFS')))
        volume.start()
        self.addCleanup(volume.stop)
        self.measure = patch.object(win,'measure',return_value=(PROBE,None))
        self.probe = self.measure.start()
        self.addCleanup(self.measure.stop)

    def scan(self, **kw):
        return win.scan([self.root],self.base/'cache',**kw)

    def query(self,sql):
        with self.ledger.connect() as c:
            return [tuple(r) for r in c.execute(sql)]

    def test_work_and_tiny_including_legacy_manifest(self):
        excluded = ['Users/fixture/DoCuMeNts/Codex/date/work', 'Users/fixture/CODEXWORK/work',
                    'uSeRs/fixture/OneDrive - Test/Documents/cOdEx/work']
        allowed = ['media/Codex', 'Users/fixture/videos/CodexWork', 'Documents/Codex films',
                   'archive/Users/fixture/CodexWork', 'media/Documents/Codex',
                   'archive/Users/fixture/Documents/Codex', 'Users/fixture/videos/Documents/Codex',
                   'Users/fixture/OneDrive/videos/Documents/Codex']
        for folder in excluded + allowed:
            parent = self.root/folder
            parent.mkdir(parents=True)
            (parent/'DJI_123.OSV').write_bytes(FILM)
        self.video.write_bytes(FILM[:-1])
        d = self.scan()
        rows = d['volumes'][0]['files']
        self.assertEqual({r['path'] for r in rows}, {NAME, *(f+'/DJI_123.OSV' for f in allowed)})
        self.assertEqual(d['counts']['too_small'], 1)
        self.assertEqual(d['counts']['recording'], len(allowed))
        self.assertEqual(self.probe.call_count, len(allowed))
        # Simulate the old classifier calling every one of these a recording.
        template = next(r for r in rows if r['classification']=='recording')
        d['volumes'][0]['files'] = [dict(template, path=f+'/'+NAME) for f in excluded]
        d['volumes'][0]['files'].append(dict(template, size=3, path=NAME))
        for apply in (False, True):
            self.assertEqual(import_manifest(self.db,d,apply), {'agent_work':len(excluded),'too_small':1})
        self.assertFalse(self.query('select * from files'))

    def test_complete_scan_preserves_skipped_locations(self):
        for folder in ('Users/fixture/Documents/Codex', 'Users/fixture/ONEDRIVE/Documents/Codex',
                       'Users/fixture/CodexWork', 'media/Documents/Codex'):
            parent = self.root/folder
            parent.mkdir(parents=True)
            (parent/NAME).write_bytes(FILM)
        self.video.unlink()
        # Seed locations as recorded before the work-folder exclusion existed.
        with patch.object(win, 'agent_work', return_value=False), patch(
                'import_windows_inventory.agent_work', return_value=False):
            import_manifest(self.db, self.scan(), True)
        sql = "select * from locations where path like '%/Users/%' order by path"
        before = self.query(sql)
        self.assertEqual(len(before), 3)
        (self.root/'media/Documents/Codex'/NAME).unlink()
        scan = self.scan()
        self.assertTrue(scan['volumes'][0]['complete'])
        for apply in (False, True):
            self.assertEqual(import_manifest(self.db, scan, apply), {'missing':1})
            self.assertEqual(self.query(sql), before)
        self.assertEqual(self.query("select availability from locations where path like '%/media/%'"),
                         [('missing',)])

    def test_cloud_only(self):
        import_manifest(self.db, self.scan(), True)
        original = Path.lstat
        def offline(path):
            if path == self.video:
                from types import SimpleNamespace
                return SimpleNamespace(st_file_attributes=0x400400, st_size=len(FILM), st_mtime_ns=1)
            return original(path)
        with patch.object(Path, 'lstat', offline):
            d = self.scan()
        self.assertEqual(import_manifest(self.db,d,True), {'cloud_only':1})
        self.assertEqual(self.query('select availability from locations'), [('present',)])
        error = OSError()
        error.winerror = 362
        with patch.object(win, 'inspect_video', side_effect=error):
            failed = self.scan()
        for result in (d,failed):
            self.assertTrue(result['volumes'][0]['complete'])
            self.assertEqual(result['counts']['cloud_only'],1)
            self.assertEqual(result['counts']['errors'],0)
        with patch.object(win, 'inspect_video', side_effect=PermissionError):
            self.assertFalse(self.scan()['volumes'][0]['complete'])

    def test_scanner(self):
        self.video.write_bytes(b'1234'*1000000)
        (self.root/'movie.mkv').write_bytes(FILM)
        (self.root/'IMG_1234.mov').write_bytes(FILM)
        (self.root/'CAM_100_LRF.mp4').touch()
        (self.root/'DJI_123.LRF').touch()
        (self.root/'alias').symlink_to(self.root)
        for folder in ('Windows','AppData','$RECYCLE.BIN','Program Files','skip'):
            (self.root/folder).mkdir()
            (self.root/folder/NAME).touch()
        d = self.scan(exclusions=[self.root/'skip'], full=True)
        self.assertEqual(d['counts'],dict(too_small=0,cloud_only=0,recording=2,obs=0,other_date=0,other=1,errors=0,partial=1))
        item = next(i for i in d['volumes'][0]['files'] if i['path']==NAME)
        self.assertEqual(item['fingerprint'],library.sample_hash(self.video,self.video.stat().st_size))
        self.assertEqual(item['sha256'],hashlib.sha256(self.video.read_bytes()).hexdigest())
        self.assertEqual(win.classify(Path('x.mov'),{'streams':[{'tags':{'com.apple.quicktime.model':'test'}}]}),'recording')
        self.assertEqual(win.classify(Path('movie.mp4'),{}),'other')
        self.assertEqual(win.classify(Path('20990101_112233_CMP_002.mp4'),{}),'recording')

    def test_dated_dji_and_unknown_zone(self):
        self.video.unlink()
        periods = [{'from':'2026-01-01','to':'2026-12-04','timezone':'Europe/Lisbon','basis':'fixture'},
                   {'from':'2026-12-05','timezone':'Africa/Cairo','basis':'fixture'}]
        (self.db.parent/'timeline-rules.json').write_text(json.dumps(dict(camera_periods=periods)))
        stem = '2023-01-02_03-04-05_0123_'
        for suffix in ('D_DJI.MP4','(延时)D_Dji_compressed.mp4','d_dji_CmP.MP4'):
            path = self.root/(stem+suffix)
            path.write_bytes(FILM)
            self.assertEqual(compressor.clip_number(path),'0123')
            self.assertEqual(compressor.stamp(path),'20230102_030405')
        self.assertEqual(import_manifest(self.db,self.scan(),True),{'new':3})
        self.assertEqual(self.query('select role,recorded from files order by role'),
                         [('compressed','20230102_030405')]*2+[('original','20230102_030405')])
        self.assertFalse(self.query('select * from links'))
        for payload, in self.query('select payload from timeline'):
            t = json.loads(payload)
            self.assertEqual(t['camera_model'],'DJI')
            self.assertEqual(t['camera_counter'],'0123')
            self.assertEqual(t['start_camera'],'2023-01-02 03:04:05')
            self.assertEqual(t['duration_seconds'],6)
            self.assertIsNone(t['timezone'])
            self.assertIsNone(t['local_start'])
            self.assertIn('待确认',t['clock_note'])

    def test_obs_opt_in_and_counts(self):
        self.probe.return_value = ({'format':{'duration':'90001'}},None)
        for name in ('[tag] 2023-01-02.mkv','sample_obs.MP4','sample_OBS.mkv','2023-01-02_unknown.mov','movie.mov'):
            (self.root/name).write_bytes(FILM)
        d = self.scan()
        self.assertEqual(d['counts'],dict(too_small=0,cloud_only=0,recording=1,obs=3,other=2,other_date=1,errors=0,partial=0))
        self.assertEqual(import_manifest(self.db,d,True),{'new':1,'other':2,'obs':3})
        self.assertEqual(self.query('select count(*) from files'),[(1,)])
        self.assertEqual(import_manifest(self.db,d,True,include_class='obs'),{'new':3})
        self.assertEqual(self.query('select duration_seconds from media_probes'),[(90001,)]*4)
        self.assertEqual(import_manifest(self.db,d,True,include_class='obs'),{'unchanged_or_older':1})

    def test_ts_headers(self):
        for i,body in enumerate((b'export const x = 1',b'G',b'G'+bytes(187)+b'G',bytes(4)+b'G'+bytes(191)+b'G')):
            (self.root/f'clip{i}.TS').write_bytes(body.ljust(len(FILM), b" "))
        d = self.scan()
        self.assertEqual(d['counts']['other'],2)
        self.assertEqual(d['counts']['errors'],0)
        self.assertEqual(self.probe.call_count,3)

    def test_failed_probe_retries_once_per_scan(self):
        folder = self.root/'clips'
        folder.mkdir()
        self.video.rename(folder/NAME)
        self.probe.side_effect = [({}, 'ffprobe failed'), ({}, 'ffprobe failed'), (PROBE, None)]
        with patch.object(win.shutil, 'which', return_value='ffprobe'):
            self.scan(full=True)
            failed = win.scan([folder, self.root], self.base/'cache')
            self.assertEqual(failed['counts']['errors'], 2)
            self.assertEqual(self.probe.call_count, 2)
            recovered = self.scan()['volumes'][0]['files'][0]
            self.assertEqual(recovered['probe'], PROBE)
            self.assertIsNone(recovered['error'])
            self.assertEqual(recovered['sha256'], hashlib.sha256(FILM).hexdigest())
            self.assertEqual(self.scan()['volumes'][0]['files'][0], recovered)
            self.assertEqual(self.probe.call_count, 3)

    def test_reclassify_cached_probe(self):
        self.video.rename(self.root/'2023-01-02_03-04-05_0123_D_DJI.mp4')
        with patch.object(win,'classify',return_value='other'):
            self.scan(full=True)
        with patch.object(win,'fingerprint',side_effect=AssertionError):
            d = self.scan(full=True)
        self.assertEqual(d['counts']['recording'],1)
        self.assertEqual(self.probe.call_count,1)

    def test_resume_and_errors(self):
        (self.root/'DJI_999.mov').write_bytes(FILM)
        with patch.object(win.time,'monotonic',side_effect=[0,0,0,3]):
            d = self.scan(seconds=2)
        self.assertEqual(d['counts']['recording'],1)
        self.assertFalse(d['volumes'][0]['complete'])
        self.assertNotIn('sha256',d['volumes'][0]['files'][0])
        self.assertTrue(self.scan()['volumes'][0]['complete'])
        self.assertEqual(self.probe.call_count,2)
        with patch.object(win,'fingerprint',side_effect=OSError):
            self.video.write_bytes(FILM + b'changed')
            self.assertFalse(self.scan()['volumes'][0]['complete'])

    def test_import_backup_and_replay(self):
        (self.root/'film.mov').write_bytes(FILM)
        d = self.scan()
        self.assertEqual(import_manifest(self.db,d),{'new':1,'other':1})
        self.assertFalse((self.db.parent/'inventory-backups').exists())
        self.assertFalse(self.query('select * from files'))
        import_manifest(self.db,d,True)
        self.assertEqual(self.query('select place,label,state from catalog_places'),[('mechanical_drive','Test','present')])
        self.assertEqual(self.query('select duration_seconds from media_probes'),[(6,)])
        self.assertEqual(self.query("select json_extract(payload,'$.duration_seconds') from timeline"),[(6,)])
        self.assertEqual(self.query('select observed_present_copy_count from catalog_files'),[(0,)])
        with self.ledger.connect() as c:
            before = list(c.iterdump())
        import_manifest(self.db,d,True)
        with self.ledger.connect() as c:
            self.assertEqual(before,list(c.iterdump()))
        backups = list(self.db.parent.rglob('inventory-backups/*/.qingsave/upload-management/*.sqlite3'))
        self.assertEqual(len(backups),1)
        with sqlite3.connect(backups[0]) as c:
            self.assertEqual(c.execute('select count(*) from files').fetchone()[0],0)

    def test_rollback(self):
        (self.root/'DJI_456.mp4').write_bytes(FILM)
        d = self.scan()
        d['volumes'][0]['files'][1]['path'] = '../invalid'
        with self.assertRaises(ValueError):
            import_manifest(self.db,d,True)
        self.assertFalse(self.query('select * from files'))
        self.assertFalse(self.query('select * from media_probes'))

    def test_local_isolation(self):
        d = self.scan()
        import_manifest(self.db,d,True)
        fid,path = self.query('select file_id,path from locations')[0]
        with self.ledger.connect() as c:
            eid = self.ledger.evidence(c,'test','test',{})
            c.execute("insert into validation(path,file_id,evidence_id,expected_sha,state) values(?,?,?,?,'hash_verified')",
                      (path,fid,eid,'c'*64))
        previous = self.query('select * from locations')
        with patch.object(Path,'stat',autospec=True,side_effect=AssertionError) as stat:
            with self.ledger.connect() as c:
                self.ledger.observe_locations(c)
            with self.assertRaises(ValueError):
                self.ledger.record_local_removals([{'path':path}],'test')
            self.assertFalse(stat.called)
        self.ledger.scan()
        self.ledger.refresh_timelines()
        self.assertEqual(previous,self.query('select * from locations'))
        self.assertEqual(self.query('select state from validation'),[('hash_verified',)])
        self.assertEqual(self.ledger.prepare()['video_count'],0)
        self.assertFalse(self.ledger.folder_snapshots())
        self.assertFalse(self.ledger.rows(status='local'))
        self.assertEqual(self.ledger.rows()[0]['locations'][0]['availability'],'present')
        self.video.unlink()
        import_manifest(self.db,self.scan(seconds=0),True)
        self.assertEqual(previous,self.query('select * from locations'))
        import_manifest(self.db,self.scan(),True)
        self.ledger.scan()
        import_manifest(self.db,d,True)
        self.assertEqual(self.query('select place,state from catalog_places'),[('mechanical_drive','missing')])

    def test_path_reused(self):
        import_manifest(self.db,self.scan(full=True),True)
        self.video.write_bytes(b'next' * 4096)
        self.assertEqual(import_manifest(self.db,self.scan(full=True),True),{'new':1,'missing':1})
        self.assertEqual(self.query('select state from catalog_places order by state'),[('missing',),('present',)])

    def test_mac_and_unknown_volume(self):
        with self.ledger.connect() as c:
            self.ledger.file(c,'/Volumes/Synthetic/test.mov','original')
            c.execute("update locations set availability='present',volume='/Volumes/Synthetic'")
        d = self.scan()
        d['volumes'][0]['serial'] = 'unknown'
        self.assertEqual(import_manifest(self.db,d,True),{'unknown_volume':1})
        self.assertEqual(self.query('select place,label from catalog_places'),[('mac_drive','Synthetic')])

    def test_no_probe_keeps_timeline(self):
        with self.ledger.connect() as c:
            fid = self.ledger.file(c,'old.mov','original',size=len(FILM),camera=NAME)
        self.ledger.save_timeline(fid,NAME,PROBE)
        self.probe.return_value = ({},'ffprobe unavailable')
        self.assertEqual(import_manifest(self.db,self.scan(),True),{'camera name + bytes':1})
        self.assertEqual(self.query("select json_extract(payload,'$.duration_seconds') from timeline"),[(6,)])
        self.assertEqual(self.query("select count(*) from media_probes where probe_state='unreadable'"),[(1,)])

    def test_hash_and_role(self):
        sha = hashlib.sha256(self.video.read_bytes()).hexdigest()
        with self.ledger.connect() as c:
            fid = self.ledger.file(c,'renamed.mov','original',sha,len(FILM))
            self.ledger.file(c,'derived.mov','compressed',sha,len(FILM))
            self.ledger.file(c,NAME,'original','f'*64,len(FILM))
        counts = import_manifest(self.db,self.scan(full=True),True)
        self.assertEqual(counts,{'sha256':1})
        self.assertEqual(self.query('select file_id from catalog_places'),[(fid,)])

    def test_weak_and_ambiguous(self):
        with self.ledger.connect() as c:
            self.ledger.file(c,'a','original',size=5,camera=NAME)
            self.ledger.file(c,'b','original',size=len(FILM),camera='DJI_888.mov')
            self.ledger.file(c,'c','original',size=len(FILM),camera=NAME)
        d = self.scan()
        self.assertEqual(import_manifest(self.db,d),{'camera name + bytes':1})
        with self.ledger.connect() as c:
            self.ledger.file(c,'d','original',size=len(FILM),camera=NAME)
        self.assertEqual(import_manifest(self.db,d,True),{'ambiguous':1})
        self.assertFalse(self.query('select * from catalog_places'))

    def test_conflicting_sha(self):
        with self.ledger.connect() as c:
            self.ledger.file(c,'a','original','e'*64,len(FILM),NAME)
        self.assertEqual(import_manifest(self.db,self.scan(full=True),True),{'new':1})

    def test_card_and_cloud(self):
        d = self.scan(places={self.root:'sd_card'},full=True)
        import_manifest(self.db,d,True)
        self.assertEqual(self.query('select place from catalog_places'),[('sd_card',)])
        with self.ledger.connect() as c:
            self.ledger.evidence(c,'camera_import','test',dict(sha256=d['volumes'][0]['files'][0]['sha256'],
                                 verified_at='2199-01-01T00:00:00+00:00'))
        self.assertFalse(self.query('select * from catalog_places'))
        items = [dict(name='derived.mp4',size=9)]
        self.ledger.register_cloud('隐藏空间/test',items,'client_completed','test')
        self.ledger.register_cloud('隐藏空间/test',items,'cloud_verified','test',1,9)
        self.assertEqual(self.query('select place,state from catalog_places order by state'),
                         [('baidu_private','reported'),('baidu_private','verified')])


if __name__=='__main__':
    unittest.main()
