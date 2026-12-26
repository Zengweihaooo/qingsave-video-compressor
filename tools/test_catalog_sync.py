"""Offline exchange tests. Only synthetic catalogues, no media or SSH server."""
from contextlib import closing
import gzip
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from time import perf_counter
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import catalog_sync as s
from upload_manager import Ledger, remote


class Exchange(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.a=Ledger(self.base/'a')
        self.b=Ledger(self.base/'b')
        self.root=self.base/'exchange'
        self.peer=self.root/s.identity(self.a)['device_id']

    def clip(self,ledger,digest='a',path='20260102_010203.mp4',role='original'):
        with closing(ledger.connect()) as c,c:
            fid=ledger.file(c,path,role,digest*64 if digest else None,20)
            c.execute("UPDATE locations SET availability='present',size=20,mtime_ns=10,last_checked=? WHERE file_id=?",(s.now(),fid))
            return fid

    def rows(self,ledger,sql):
        with closing(ledger.connect()) as c:
            return [tuple(r) for r in c.execute(sql)]

    def test_exchange_companions(self):
        self.clip(self.a)
        for ledger in (self.a,self.b):
            s.publish(ledger,self.root)
        extras=[self.root/('._'+s.identity(ledger)['device_id']) for ledger in (self.a,self.b)]
        extras.extend(self.root/name for name in ('.DS_Store','Thumbs.db','desktop.ini'))
        extras.extend(self.peer/('._'+name) for name in (s.META,s.CAT,s.RULES))
        for path in extras:
            path.write_bytes(b'ignored')
        self.assertEqual(s.merge(self.b,self.root),dict(merged=1,skipped=0,errors=0))
        self.assertEqual(self.rows(self.b,'SELECT count(*) FROM files'),[(1,)])
        self.assertTrue(all(path.exists() for path in extras))

    def test_invalid_device_directory(self):
        (self.root/'bad-device').mkdir(parents=True)
        self.assertEqual(s.merge(self.b,self.root)['errors'],1)

    def test_stale_portable_observations(self):
        old='2026-01-01T10:00:00+00:00'
        new='2026-01-01T12:00:00+01:00'
        self.clip(self.a,path=r'F:\clips\a.mp4')
        self.clip(self.a,path='/Volumes/Other/clips/a.mp4')
        self.clip(self.b,path='/Volumes/Sample/clips/a.mp4')
        with closing(self.a.connect()) as c,c:
            c.execute('UPDATE locations SET last_checked=?',(old,))
        with closing(self.b.connect()) as c,c:
            c.execute("UPDATE locations SET availability='missing',last_checked=?",(new,))
        for ledger in (self.a,self.b):
            s.publish(ledger,self.root)
        for ledger in (self.b,self.a):
            self.assertEqual(s.merge(ledger,self.root)['merged'],1)
            self.assertEqual(self.rows(ledger,'SELECT count(*) FROM locations'),[(3,)])
            self.assertEqual(self.rows(ledger,'SELECT state FROM catalog_places'),[('missing',)])
            self.assertEqual(self.rows(ledger,'SELECT observed_present_copy_count,observed_present_paths_json FROM catalog_files'),[(0,'[]')])
            self.assertFalse(ledger.rows(status='local'))
            self.assertEqual(s.catalog_health(ledger)['without_output'],1)
        # Re-publish a merged database to a third reader.
        s.publish(self.a,self.root)
        self.assertEqual(s.metadata(self.peer)['catalog_schema_version'],7)
        third=Ledger(self.base/'third')
        self.assertEqual(s.merge(third,self.root)['merged'],2)
        self.assertEqual(s.catalog_health(third)['without_output'],1)
        with closing(third.connect()) as c,c:
            c.execute("UPDATE locations SET last_checked='2026-01-01T11:30:00Z' WHERE availability='present'")
        self.assertEqual(s.catalog_health(third)['without_output'],0)

    def test_negative_evidence_scope_and_time(self):
        fid=self.clip(self.a,path='F:/clips/a.mp4')
        with closing(self.a.connect()) as c,c:
            c.execute("UPDATE locations SET last_checked='2026-01-02'")
            for path,stamp in [('/Volumes/Test/clips/a.mp4',None),('/Volumes/Test/clips/A.mp4','2026-01-03'),
                               ('windows-desktop://disk/clips/a.mp4','2026-01-03')]:
                c.execute("INSERT INTO locations VALUES(?,?,'a.mp4',NULL,'deleted',20,1,?)",(fid,path,stamp))
            query="SELECT count(*) FROM catalog_places WHERE state='present'"
            self.assertEqual(c.execute(query).fetchone()[0],1)
            c.execute("UPDATE locations SET last_checked='2026-01-01' WHERE last_checked IS NULL")
            self.assertEqual(c.execute(query).fetchone()[0],1)
            c.execute("UPDATE locations SET last_checked=NULL WHERE availability='present'")
            self.assertEqual(c.execute(query).fetchone()[0],0)
            c.execute("INSERT INTO locations VALUES(?,'windows-desktop://other/clips/a.mp4','a.mp4',NULL,'present',20,1,NULL)",(fid,))
            self.assertEqual(c.execute(query).fetchone()[0],1)

    def test_removal_blocks_local_upload(self):
        self.a.roots=(self.base,)
        self.a.mounted=lambda root:True
        clip=self.base/'20260102_010203_CMP_001.mp4'
        clip.write_bytes(b'x'*20)
        fid=self.clip(self.a,path=str(clip),role='compressed')
        with closing(self.a.connect()) as c,c:
            c.execute("UPDATE locations SET last_checked='2026-01-01',mtime_ns=?",(clip.stat().st_mtime_ns,))
            eid=self.a.evidence(c,'fixture','event',{})
            c.execute("INSERT INTO validation SELECT path,file_id,?, ?,20,mtime_ns,'hash_verified',20,mtime_ns,?,NULL FROM locations",(eid,'a'*64,s.now()))
            self.assertTrue(c.execute("SELECT 1 FROM effective_locations").fetchone())
            c.execute("INSERT INTO local_removals VALUES(?,?,?,?,20)",(s.scoped(str(clip),dict(device_id='a'*32,platform='macos')),fid,eid,'2026-01-02'))
        self.assertFalse(self.a.rows()[0]['eligible'])
        self.assertEqual(self.a.prepare()['video_count'],0)
        self.assertFalse(self.a.folder_snapshots())
        self.assertTrue(clip.exists())

    def test_inventory_evidence_and_device_labels(self):
        path='windows-desktop://disk/clip.mp4'
        self.clip(self.a,path=path)
        with closing(self.a.connect()) as c,c:
            stamp=c.execute('SELECT last_checked FROM locations').fetchone()[0]
            for label in ('first','second'):
                self.a.evidence(c,'windows_inventory',path,dict(observed_at=stamp,place='mechanical_drive',basis=label))
            for i,name in enumerate(('Desk','  ',None)):
                c.execute("INSERT INTO settings VALUES(?,?)",('sync:'+str(i)*32,json.dumps(dict(device_name=name,state='ok'))))
        self.assertEqual(self.rows(self.a,'SELECT place FROM catalog_places'),[('mechanical_drive',)])
        self.assertCountEqual([d['name'] for d in s.catalog_health(self.a)['devices']],['Desk','未知设备','未知设备'])

    def test_upgrade_v6_views(self):
        self.clip(self.a)
        with closing(self.a.connect()) as c,c:
            c.execute("UPDATE settings SET value='6' WHERE key='catalog_schema_version'")
            c.execute('DROP VIEW distinct_locations')
            c.execute('CREATE VIEW distinct_locations AS SELECT * FROM locations WHERE 0')
            c.execute('DROP VIEW effective_locations')
        self.assertEqual(s.catalog_health(self.a)['without_output'],0)
        upgraded=Ledger(self.a.data_dir)
        self.assertEqual(self.rows(upgraded,'SELECT state FROM catalog_places'),[('present',)])
        self.assertEqual(self.rows(upgraded,"SELECT value FROM settings WHERE key='catalog_schema_version'"),[('7',)])

    def test_merged_view_cost(self):
        with closing(self.a.connect()) as c,c:
            for i in range(3000):
                c.execute("INSERT INTO files VALUES(?,'original',?,20,NULL,NULL,'2026-01-01')",(str(i),f'{i:064x}'))
                disk=f'windows-desktop://disk/{i}.mp4'
                path=disk if i%2 else f'F:/{i}.mp4'
                c.execute("INSERT INTO locations VALUES(?,?,?,NULL,'present',20,1,'2026-01-01')",(i,path,i))
                c.execute("INSERT INTO locations VALUES(?,?,?,NULL,'missing',20,1,'2026-01-02')",(i,f'/Volumes/Sample/{i}.mp4',i))
                for kind in ('windows_inventory','camera_import','compression_record','other'):
                    self.a.evidence(c,kind,disk,dict(observed_at='2026-01-01',place='mechanical_drive',sha256='x'))
            c.commit()
            for query,expected in [
                ("SELECT count(*) FROM catalog_places WHERE state='present'",1500),
                ("SELECT count(*) FROM catalog_files WHERE observed_present_copy_count=0 AND compression_state='unknown'",3000),
            ]:
                start=perf_counter()
                self.assertEqual(c.execute(query).fetchone()[0],expected)
                self.assertLess(perf_counter()-start,1,query)

    def test_roundtrip(self):
        a,b=self.clip(self.a),self.clip(self.b,path='renamed.mp4')
        self.assertNotEqual(a,b)
        self.a.save_timeline(a,'20260102_010203.mp4',{'streams':[{'index':0,'codec_type':'video','codec_name':'hevc','duration':'5','tags':{'lens':'wide'}}]})
        self.b.save_timeline(b,'renamed.mp4')
        with self.a.connect() as c:
            c.execute("INSERT INTO file_redirects VALUES('first','second',?)",(s.now(),))
            c.execute("INSERT INTO file_redirects VALUES('second',?,?)",(a,s.now()))
            eid=self.a.evidence(c,'fixture','event',{})
            c.execute("INSERT INTO upload_batches VALUES('batch',?,'folder','queued','{}')",(s.now(),))
            c.execute("INSERT INTO upload_events VALUES(1,'batch','queued',?,?)",(s.now(),eid))
        for ledger in (self.a,self.b):
            self.assertEqual(s.publish(ledger,self.root),1)
            self.assertEqual(s.publish(ledger,self.root),0)
        for ledger in (self.b,self.a,self.a,self.b,self.a):
            self.assertFalse(s.merge(ledger,self.root)['errors'])
            s.publish(ledger,self.root)
        for ledger in (self.a,self.b):
            self.assertEqual(self.rows(ledger,'SELECT sha256 FROM files'),[('a'*64,)])
            self.assertEqual(len(self.rows(ledger,'SELECT path FROM locations')),2)
            self.assertEqual(self.rows(ledger,'SELECT count(*) FROM upload_events'),[(1,)])
            self.assertEqual(self.rows(ledger,'SELECT value FROM media_tags'),[('wide',)])
            self.assertEqual(s.catalog_health(ledger)['missing_duration'],0)
            self.assertEqual(s.merge(ledger,self.root)['skipped'],1)
            self.assertEqual(len(list((ledger.data_dir/'backups').glob('pre-sync-*'))),1)
        self.assertEqual(self.rows(self.b,"SELECT canonical_id FROM file_redirects WHERE old_id='first'"),[(min(a,b),)])

    def test_late_hash_roundtrip(self):
        old=self.clip(self.a,None,'old.mp4','compressed')
        self.a.register_cloud('folder',[dict(name='old.mp4',size=20)],'cloud_verified','receipt',1,20)
        s.publish(self.a,self.root)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        new=self.clip(self.b,'a','new.mp4','compressed')
        self.assertNotEqual(old,new)
        source=self.clip(self.b,'b','source.mp4')
        with closing(self.b.connect()) as c,c:
            for oid in (old,new):
                eid=self.b.evidence(c,'fixture',oid,{})
                c.execute('INSERT INTO links VALUES(?,?,?)',(source,oid,eid))
        self.clip(self.a,'a','old.mp4','compressed')
        for sender,receiver in ((self.a,self.b),(self.b,self.a)):
            s.publish(sender,self.root)
            self.assertEqual(s.merge(receiver,self.root)['merged'],1)
            target=min(old,new)
            self.assertEqual(self.rows(receiver,"SELECT id,sha256 FROM files WHERE role='compressed'"),[(target,'a'*64)])
            self.assertEqual(self.rows(receiver,'SELECT old_id,canonical_id FROM file_redirects'),[(max(old,new),target)])
            self.assertEqual(self.rows(receiver,'SELECT output_id FROM links'),[(target,)]*2)
            self.assertEqual(self.rows(receiver,'SELECT file_id FROM cloud_items'),[(target,)])
            self.assertEqual(receiver.rows()[0]['cloud_state'],'cloud_verified')
            self.assertEqual(self.rows(receiver,"SELECT name FROM locations JOIN files ON files.id=file_id WHERE role='compressed' ORDER BY name"),
                             [('new.mp4',),('old.mp4',)])
            self.assertFalse(self.rows(receiver,'PRAGMA foreign_key_check'))

    def test_three_devices_late_alias_both_orders(self):
        # A's first generation still lives on C when A publishes a redirect.
        old=self.clip(self.a,None,'old.mp4')
        s.publish(self.a,self.root)
        third=Ledger(self.base/'third')
        for ledger in (self.b,third):
            self.assertEqual(s.merge(ledger,self.root)['merged'],1)
        b=self.clip(self.b,'a','b.mp4')
        d=self.clip(third,'a','third.mp4')
        with closing(self.a.connect()) as c,c:
            first='0'*32
            c.execute("INSERT INTO files VALUES(?,'original',?,20,NULL,NULL,?)",(first,'a'*64,s.now()))
        self.assertEqual(self.clip(self.a,'a','old.mp4'),first)
        for ledger in (self.a,self.b,third):
            s.publish(ledger,ledger.data_dir/'out')
        for dest,order in ((self.b,(self.a,third)),(third,(self.b,self.a))):
            for peer in order:
                self.assertEqual(s.merge(dest,peer.data_dir/'out')['merged'],1)
            self.assertEqual(self.rows(dest,'SELECT id FROM files'),[(first,)])
            self.assertCountEqual(self.rows(dest,'SELECT old_id,canonical_id FROM file_redirects'),
                                  [(key,first) for key in (old,b,d)])
            self.assertEqual(self.rows(dest,'SELECT name FROM locations ORDER BY name'),
                             [('b.mp4',),('old.mp4',),('third.mp4',)])

    def test_either_device_hashes_first(self):
        for first in (0,1):
            root=self.base/str(first)
            peers=[Ledger(root/name) for name in ('a','b')]
            paths=['a.mp4','b.mp4']
            for i,peer in enumerate(peers):
                with closing(peer.connect()) as c,c:
                    c.execute("INSERT INTO files VALUES(?,'original',NULL,20,NULL,NULL,'2026-01-01')",(str(i)*32,))
                    c.execute("INSERT INTO locations(file_id,path,name) VALUES(?,?,?)",(str(i)*32,paths[i],paths[i]))
                s.publish(peer,root/'exchange')
            for i in (first,1-first):
                self.assertEqual(s.merge(peers[i],root/'exchange')['merged'],1)
                self.clip(peers[i],'a',paths[i])
                s.publish(peers[i],root/'exchange')
            self.assertEqual(s.merge(peers[first],root/'exchange')['merged'],1)
            for peer in peers:
                self.assertEqual(self.rows(peer,'SELECT id,sha256 FROM files'),[('0'*32,'a'*64)])
                self.assertEqual(self.rows(peer,'SELECT old_id,canonical_id FROM file_redirects'),[('1'*32,'0'*32)])
                self.assertEqual(self.rows(peer,'SELECT name FROM locations ORDER BY name'),[('a.mp4',),('b.mp4',)])

    def test_opposite_legacy_redirects(self):
        a,b=self.clip(self.a),self.clip(self.b)
        for ledger,old,live in ((self.a,b,a),(self.b,a,b)):
            with closing(ledger.connect()) as c,c:
                c.execute('INSERT INTO file_redirects VALUES(?,?,?)',(old,live,s.now()))
            s.publish(ledger,self.root)
        for ledger in (self.a,self.b):
            self.assertEqual(s.merge(ledger,self.root)['merged'],1)
            self.assertEqual(self.rows(ledger,'SELECT id FROM files'),[(min(a,b),)])
            self.assertEqual(self.rows(ledger,'SELECT old_id,canonical_id FROM file_redirects'),[(max(a,b),min(a,b))])

    def test_incompatible_live_alias(self):
        other=self.clip(self.b,'b','other.mp4')
        target=self.clip(self.b,'a','target.mp4')
        src=self.clip(self.a)
        with closing(self.a.connect()) as c,c:
            c.execute('INSERT INTO file_redirects VALUES(?,?,?)',(other,src,s.now()))
        s.publish(self.a,self.root)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        self.assertEqual(self.rows(self.b,'SELECT id,sha256 FROM files ORDER BY sha256'),
                         [(min(target,src),'a'*64),(other,'b'*64)])

    def test_local_hash_collision_preserves_observations(self):
        old=self.clip(self.a,None,'old.mp4','compressed')
        new=self.clip(self.a,'a','new.mp4','compressed')
        target=min(old,new)
        with closing(self.a.connect()) as c,c:
            eid=self.a.evidence(c,'fixture','duplicate',{})
            c.execute("INSERT INTO location_volumes VALUES('shared',?,'clip')",('a'*32,))
            for i,key in enumerate(sorted((old,new))):
                stamp='2026-01-0'+str(i+1)
                c.execute("INSERT INTO locations VALUES(?,'shared','clip',NULL,'present',20,1,?)",(key,stamp))
                c.execute("INSERT INTO local_removals VALUES('gone',?,?,?,20)",(key,eid,stamp))
                state='archive_verified' if i else 'unknown'
                c.execute("""INSERT INTO metadata_archives VALUES(?,?,'archive','archive',NULL,NULL,NULL,
                             1,NULL,?,'2026-01-01',NULL)""",(key,eid,state))
                c.execute("INSERT INTO timeline VALUES(?,?,?,?)",(key,json.dumps(dict(duration_seconds=i)),eid,stamp))
                s.media_catalog.ingest(c,key,eid,{},stamp,'fixture')
                c.execute("INSERT INTO cloud_groups VALUES(?,?,'queued',1,20,NULL,NULL,?,?)",(key,key,eid,stamp))
                c.execute("INSERT INTO cloud_items VALUES(?,?,'clip',20)",(key,key))
            self.assertEqual(self.a.file(c,'old.mp4','compressed','A'*64),target)
            self.assertEqual(tuple(c.execute('SELECT id,sha256 FROM files').fetchone()),(target,'a'*64))
            for table,column,expected in (
                ('local_removals','removed_at',stamp),('metadata_archives','observation_state','archive_verified'),
                ('timeline','payload',json.dumps(dict(duration_seconds=1))),('location_volumes','relative_path','clip')):
                self.assertEqual([r[0] for r in c.execute(f'SELECT {column} FROM {table}')],[expected])
            self.assertEqual(c.execute("SELECT last_checked FROM locations WHERE path='shared'").fetchone()[0],stamp)
            for table in ('media_probes','cloud_items'):
                self.assertEqual([r[0] for r in c.execute(f'SELECT file_id FROM {table}')],[target,target])
            self.assertFalse(c.execute('PRAGMA foreign_key_check').fetchall())

    def test_order_and_conflicts(self):
        self.clip(self.a,'a')
        self.clip(self.b,'b')
        self.clip(self.a,None,'other.mp4')
        self.clip(self.b,None,'other.mp4')
        for ledger in (self.a,self.b):
            s.publish(ledger,ledger.data_dir/'out')
        results=[]
        for i,pair in enumerate(((self.a,self.b),(self.b,self.a))):
            dest=Ledger(self.base/str(i))
            for ledger in pair:
                self.assertEqual(s.merge(dest,ledger.data_dir/'out')['merged'],1)
            results.append(self.rows(dest,'SELECT role,sha256,bytes FROM files ORDER BY sha256'))
        self.assertEqual(results[0],results[1])
        self.assertEqual(len(results[0]),4)

    def test_same_id_contradictory_hash(self):
        fid=self.clip(self.a)
        with self.b.connect() as c:
            c.execute("INSERT INTO files VALUES(?,'original',?,20,NULL,NULL,?)",(fid,'b'*64,s.now()))
        s.publish(self.a,self.root)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        self.assertEqual(len(self.rows(self.b,'SELECT id FROM files')),2)

    def test_remote_inert(self):
        fid=self.clip(self.a,'c',role='compressed')
        with self.a.connect() as c:
            eid=self.a.evidence(c,'fixture','validation',{})
            c.execute("""INSERT INTO validation SELECT path,file_id,?, ?,20,10,'hash_verified',20,10,?,NULL FROM locations""",(eid,'c'*64,s.now()))
        with patch.object(s,'PLATFORM','windows'):
            s.publish(self.a,self.root)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        with self.b.connect() as c:
            self.b.observe_locations(c)
            path,state,place=c.execute('SELECT path,state,place FROM catalog_places').fetchone()
        self.assertTrue(remote(path))
        self.assertEqual((state,place),('present','windows_desktop'))
        self.assertFalse(self.b.rows()[0]['eligible'])
        self.assertFalse(self.b.rows(status='local'))
        self.assertEqual(self.b.prepare()['video_count'],0)
        self.assertFalse(self.b.folder_snapshots())
        with self.assertRaises(ValueError):
            self.b.record_local_removals([dict(path=path)],'fixture')

    def test_volume_proof(self):
        for ledger in (self.a,self.b):
            root=ledger.data_dir/'drive'
            (root/'.qingsave').mkdir(parents=True)
            (root/'.qingsave'/'volume-id').write_text('b'*32)
            ledger.roots=(root,)
            sample=root/'same.mp4'
            sample.write_bytes(b'x'*20)
            self.clip(ledger,None,str(sample))
            with ledger.connect() as c:
                c.execute('UPDATE locations SET mtime_ns=?',(sample.stat().st_mtime_ns,))
            s.mark_volume(ledger,root)
        s.publish(self.a,self.root)
        s.merge(self.b,self.root)
        self.assertEqual(len(self.b.rows()),1)
        self.assertEqual(len(self.b.rows()[0]['locations']),1)
        self.assertEqual(len(self.rows(self.b,'SELECT * FROM catalog_places')),1)

    def test_verified_and_health(self):
        item=dict(name='out.mp4',size=20,sha256='c'*64)
        self.a.register_cloud('folder',[item],'cloud_verified','receipt',1,20)
        self.b.register_cloud('folder',[item],'queued','queue')
        fid=self.clip(self.a)
        with self.a.connect() as c:
            c.execute("UPDATE locations SET availability='missing'")
            eid=self.a.evidence(c,'fixture','link',{})
            c.execute("INSERT INTO links SELECT ?,id,? FROM files WHERE role='compressed'",(fid,eid))
        s.publish(self.b,self.root)
        s.merge(self.a,self.root)
        self.assertEqual(self.a.rows()[0]['cloud_state'],'cloud_verified')
        report=s.catalog_health(self.a)
        self.assertEqual(report['with_output']+report['unconfirmed'],0)
        self.assertEqual(report['missing_zone'],1)
        self.assertNotIn('names',report)

    def test_interruption_and_corruption(self):
        self.clip(self.a)
        s.publish(self.a,self.root)
        s.merge(self.b,self.root)
        self.clip(self.a,'b','new.mp4')
        save=s.save
        def fail(p,obj):
            if p.name==s.META:
                raise OSError()
            save(p,obj)
        with patch.object(s,'save',fail),self.assertRaises(OSError):
            s.publish(self.a,self.root)
        other=Ledger(self.base/'other')
        self.assertEqual(s.merge(other,self.root)['errors'],1)
        s.publish(self.a,self.root)
        cat=self.peer/s.CAT
        cat.write_bytes(cat.read_bytes()[:-3])
        self.assertEqual(s.merge(self.b,self.root)['errors'],1)
        self.assertEqual(len(self.b.rows()),1)
        s.publish(self.a,self.root)
        with patch.object(s,'LIMIT',32768):
            self.assertEqual(s.merge(self.b,self.root)['errors'],1)
        with patch.object(s,'combine',side_effect=RuntimeError()):
            self.assertEqual(s.merge(self.b,self.root)['errors'],1)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        self.assertEqual(len(self.b.rows()),2)

    def test_relay_and_file_symlink(self):
        self.clip(self.a)
        s.publish(self.a,self.root)
        relay=Ledger(self.base/'relay')
        self.assertEqual(s.merge(relay,self.root)['merged'],1)
        other=self.base/'other'
        s.publish(relay,other)
        self.assertEqual(s.merge(self.a,other)['merged'],1)
        self.assertEqual(len(self.rows(self.a,'SELECT path FROM locations')),1)
        cat=self.peer/s.CAT
        real=self.base/'real.gz'
        cat.rename(real)
        cat.symlink_to(real)
        self.assertEqual(s.merge(self.b,self.root)['errors'],1)
        self.assertFalse(self.b.rows())

    def test_event_collision_and_links(self):
        pairs=[]
        for i,ledger in enumerate((self.a,self.b)):
            fid=self.clip(ledger)
            oid=self.clip(ledger,'b','out.mp4','compressed')
            pairs.append((fid,oid))
            with ledger.connect() as c:
                eid=ledger.evidence(c,'fixture',str(i),{})
                c.execute("INSERT INTO upload_batches VALUES(?,?,'folder','queued','{}')",(str(i),s.now()))
                c.execute("INSERT INTO upload_events VALUES(1,?,'queued',?,?)",(str(i),s.now(),eid))
                c.execute("INSERT INTO links VALUES(?,?,?)",(fid,oid,eid))
                c.execute("INSERT INTO local_removals VALUES('old',?,?,?,20)",(fid,eid,s.now()))
                c.execute("INSERT INTO metadata_archives VALUES(?,?,'archive','archive',NULL,NULL,NULL,1,NULL,'archive_verified',?,NULL)",(oid,eid,s.now()))
        s.publish(self.a,self.root)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        fid,oid=map(min,zip(*pairs))
        self.assertEqual(self.rows(self.b,'SELECT distinct source_id,output_id FROM links'),[(fid,oid)])
        self.assertEqual(self.rows(self.b,'SELECT distinct output_id FROM metadata_archives'),[(oid,)])
        self.assertEqual(self.rows(self.b,'SELECT distinct file_id FROM local_removals'),[(fid,)])
        self.assertEqual(self.rows(self.b,'SELECT count(*) FROM upload_events'),[(2,)])
        self.assertEqual(self.rows(self.b,'PRAGMA foreign_key_check'),[])

    def test_linked_ancestor_and_configured_roots(self):
        real=self.base/'real'
        real.mkdir()
        alias=self.base/'alias'
        alias.symlink_to(real,target_is_directory=True)
        volume=alias/'volume'
        volume.mkdir()
        ledger=Ledger(alias/'data',[volume],mounted=lambda _:True)
        self.clip(ledger)
        self.assertTrue(s.catalog_health(ledger.backup())['integrity'])
        self.root.symlink_to(volume,target_is_directory=True)
        exchange=alias/'exchange'
        exchange.mkdir()
        self.assertEqual(s.publish(ledger,exchange),1)
        self.assertEqual(s.merge(self.b,exchange)['merged'],1)
        self.assertEqual(s.publish(self.a,self.root),1)
        self.assertTrue((volume/self.peer.name/s.META).is_file())

    def test_protected_volume_paths(self):
        self.a.roots=(self.base,)
        self.a.mounted=lambda _:True
        outside=self.base/'outside'
        outside.mkdir()
        private=self.base/'.qingsave'
        private.symlink_to(outside,target_is_directory=True)
        with self.assertRaises(ValueError):
            self.a.backup()
        private.unlink()
        private.mkdir()
        for name in ('upload-management','exchange'):
            (private/name).symlink_to(outside,target_is_directory=True)
        with self.assertRaises(ValueError):
            self.a.backup()
        with patch.object(s,'roots',return_value=[self.base]):
            self.assertEqual(s.sync_all(self.a)['errors'],1)
        self.assertFalse(list(outside.iterdir()))

    def test_linked_device_and_exchange_files(self):
        self.clip(self.a)
        s.publish(self.a,self.root)
        for path in (self.peer/s.META,self.peer/s.CAT,self.peer/s.RULES,self.peer):
            with self.subTest(path=path.name):
                real=self.base/path.name
                if path.name==s.RULES:
                    path.write_text('{}')
                path.rename(real)
                path.symlink_to(real,target_is_directory=real.is_dir())
                self.assertEqual(s.merge(self.b,self.root)['errors'],1)
                with self.assertRaises(ValueError):
                    s.publish(self.a,self.root)
                path.unlink()
                real.rename(path)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)

    def test_windows_reparse_tags(self):
        info=SimpleNamespace(st_mode=0,st_file_attributes=1024)
        self.assertTrue(s.is_link(info))
        for tag in (0xA000000C,0xA0000003):
            info.st_reparse_tag=tag
            self.assertTrue(s.is_link(info))
        info.st_reparse_tag=0x9000001A
        self.assertFalse(s.is_link(info))

    def test_bad_directory(self):
        self.root.mkdir()
        (self.root/'bad').mkdir()
        (self.root/('b'*32)).symlink_to(self.a.data_dir,target_is_directory=True)
        self.assertEqual(s.merge(self.b,self.root)['errors'],2)

    def test_legacy_copy(self):
        self.clip(self.a)
        s.publish(self.a,self.root)
        db=self.base/'old'
        cat=self.peer/s.CAT
        db.write_bytes(gzip.decompress(cat.read_bytes()))
        with closing(sqlite3.connect(db)) as c,c:
            c.execute("UPDATE settings SET value='4' WHERE key='catalog_schema_version'")
            c.execute('DROP TABLE location_volumes')
            c.execute('DROP TABLE media_tags')
        cat.write_bytes(gzip.compress(db.read_bytes()))
        meta=dict(s.metadata(self.peer),catalog_schema_version=4,bytes=cat.stat().st_size,sha256=s.sha(cat))
        s.save(self.peer/s.META,meta)
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)
        self.assertEqual(s.sha(cat),meta['sha256'])

    def test_rotation_lock_and_read_only(self):
        self.a.roots=(self.base,)
        self.a.mounted=lambda root:True
        p=Path(self.a.backup())
        old=p.read_bytes()
        self.clip(self.a)
        self.a.backup()
        self.assertEqual(p.with_suffix('.previous.sqlite3').read_bytes(),old)
        self.assertNotEqual(p.read_bytes(),old)
        for _ in range(3):
            s.before_merge(self.a)
        self.assertEqual(len(list((self.a.data_dir/'backups').glob('pre-sync-*'))),2)
        with s.exclusive(self.a):
            self.assertEqual(s.sync_all(self.a,self.root)['skipped'],1)
        data=p.read_bytes()
        self.assertTrue(s.catalog_health(p)['integrity'])
        self.assertEqual(p.read_bytes(),data)

    def test_multiple_targets_and_import(self):
        bad=self.base/'blocked'
        bad.write_text('fixture')
        good=self.base/'good'
        s.save(self.b.data_dir/'preferences.json',dict(catalog_sync=dict(automatic=False,folders=[str(bad),str(good)])))
        rec=dict(dest='20260102_010203.mp4',verified_at=s.now(),sha256='a'*64,relative='camera.mp4',size=20)
        (self.b.data_dir/'sd-imports.jsonl').write_text(json.dumps(rec)+'\n')
        report=s.sync_all(self.b)
        self.assertEqual(report['published'],1)
        self.assertGreater(report['errors'],0)
        self.assertEqual(s.sync_all(self.b)['published'],0)
        self.assertEqual(s.merge(self.a,good)['merged'],1)
        self.assertEqual(len(self.a.rows()),1)
        self.assertEqual(s.catalog_health(self.a)['without_output'],0)

    def test_auto_and_dry_run(self):
        (self.base/'.qingsave').mkdir()
        self.clip(self.a)
        with patch.object(s,'roots',return_value=[self.base]):
            self.assertEqual(s.sync_all(self.a)['published'],1)
        target=self.base/'.qingsave'/'exchange'
        before=self.b.db_path.read_bytes()
        with patch.object(sys,'argv',['catalog_sync.py','--data-dir',str(self.b.data_dir),'--exchange',str(target),'--dry-run']):
            self.assertEqual(s.main()['merged'],1)
        self.assertEqual(self.b.db_path.read_bytes(),before)
        self.assertFalse((self.b.data_dir/'catalog-device.json').exists())
        self.assertEqual(len(list(target.iterdir())),1)

    def test_months_and_unconfirmed(self):
        self.clip(self.a)
        self.a.register_cloud('folder',[dict(name='out.mp4',size=20,sha256='c'*64)],'queued','fixture')
        with self.a.connect() as c:
            c.execute("UPDATE locations SET availability='missing'")
        report=s.catalog_health(self.a,True)
        self.assertEqual(report['months']['202601']['without_output'],1)
        self.assertEqual(report['unconfirmed'],1)
        self.assertEqual(report['without_source'],1)
        self.assertEqual(report['names']['unconfirmed'],['out.mp4'])
        bad=self.base/'bad.db'
        bad.write_bytes(b'not sqlite'*100)
        self.assertFalse(s.catalog_health(bad)['integrity'])

    def test_rollback_after_writes(self):
        self.clip(self.a)
        s.publish(self.a,self.root)
        def fail(c,*args):
            c.execute("INSERT INTO settings VALUES('rollback','1')")
            raise ValueError()
        with patch.object(s,'combine',fail):
            self.assertEqual(s.merge(self.b,self.root)['errors'],1)
        self.assertFalse(self.rows(self.b,"SELECT 1 FROM settings WHERE key='rollback'"))
        self.assertEqual(s.merge(self.b,self.root)['merged'],1)

    def fake_sftp(self):
        """Keep remote bytes between batches, including a failed transfer."""
        self.root.mkdir(exist_ok=True)
        self.trace=[]
        self.interrupt=None
        self.conf=dict(host='fixture',folder='exchange',identity=str(self.base/'key'))
        self.counts=dict(published=0,merged=0,skipped=0,errors=0)

        def run(args,*,input,cwd,timeout,creationflags,**kwargs):
            self.assertIn('-oServerAliveInterval=10',args)
            self.assertIn('-oServerAliveCountMax=2',args)
            self.assertEqual(creationflags,getattr(s.subprocess,'CREATE_NO_WINDOW',0))
            remote_dir=self.root
            lines=[]
            for cmd in input.decode().splitlines():
                self.trace.append((cmd,timeout))
                op,arg,*rest=cmd.split()
                path=remote_dir/arg
                if op=='cd':
                    remote_dir=self.root if arg=='exchange' else path
                elif op=='mkdir':
                    path.mkdir()
                elif op=='ls':
                    for child in remote_dir.iterdir():
                        kind='d' if child.is_dir() else '-'
                        lines.append(f'{kind}rw------- 1 1 1 {child.stat().st_size} Jan 01 00:00 {child.name}')
                elif op in ('put','reput','get','reget'):
                    if op.endswith('put'):
                        src,dst=Path(cwd)/arg,remote_dir/rest[0]
                    else:
                        src,dst=path,Path(cwd)/rest[0]
                    prefix=dst.read_bytes() if op.startswith('re') else b''
                    data=src.read_bytes()
                    if self.interrupt==op+' '+src.name:
                        self.interrupt=None
                        dst.write_bytes(data[:len(data)//2])
                        return SimpleNamespace(returncode=1)
                    dst.write_bytes(prefix+data[len(prefix):])
                elif op=='rename':
                    path.replace(remote_dir/rest[0])
                elif op=='-rm':
                    path.unlink(missing_ok=True)
                else:
                    self.fail(cmd)
            return SimpleNamespace(returncode=0,stdout='\n'.join(lines).encode())

        mock=patch.object(s.subprocess,'run',run)
        mock.start()
        self.addCleanup(mock.stop)
        return lambda:s.sftp_sync(self.a,self.conf,self.counts)

    def test_sftp_slow_transfer(self):
        sync=self.fake_sftp()
        publish=s.publish
        def large(ledger,cache):
            publish(ledger,cache)
            folder=cache/self.peer.name
            with (folder/s.CAT).open('ab') as f:
                f.truncate(16<<20)
            s.save(folder/s.META,dict(s.metadata(folder),bytes=16<<20,sha256=s.sha(folder/s.CAT)))
        with patch.object(s,'publish',large):
            sync()
        limit=next(t for cmd,t in self.trace if cmd.startswith('put '+s.CAT))
        self.assertGreater(limit,(16<<20)/(37*1024))
        self.assertLessEqual(dict(self.trace)['ls -lan'],90)
        self.assertLessEqual(s.sftp_timeout(s.LIMIT),4*3600)

    def test_sftp_interrupted_publish(self):
        sync=self.fake_sftp()
        (self.a.data_dir/s.RULES).write_bytes(b'{}')
        self.interrupt='put '+s.CAT
        with self.assertRaises(OSError):
            sync()
        self.assertEqual(self.counts['published'],0)
        self.assertFalse((self.peer/s.META).exists())
        self.assertFalse(any((self.a.data_dir/'catalog-cache').glob('*.sent')))
        partial,=self.peer.glob('*.tmp')
        sync()
        commands=[cmd for cmd,_ in self.trace]
        self.assertIn(f'reput {s.CAT} {self.peer.name}/{partial.name}',commands)
        self.assertEqual([cmd.split('/')[-1] for cmd in commands if cmd.startswith('rename ')],
                         [s.CAT,s.RULES,s.META])
        self.assertEqual(s.sha(self.peer/s.CAT),s.metadata(self.peer)['sha256'])
        self.assertEqual(self.counts['published'],1)

    def test_sftp_changed_and_cleanup(self):
        self.clip(self.b)
        s.publish(self.b,self.root)
        sync=self.fake_sftp()
        self.peer.mkdir()
        old='a'*32+'.tmp'
        other=self.root/s.identity(self.b)['device_id']/old
        keep=[other,self.peer/('prefix '+old),self.peer/(old+'.bak'),
              self.peer/('a'*64+'.tmp'),self.peer/('qingsave-'+'g'*64+'.tmp')]
        for path in [*keep,self.peer/old]:
            path.write_bytes(b'keep')
        self.interrupt='put '+s.CAT
        with self.assertRaises(OSError):
            sync()
        self.assertTrue((self.peer/old).exists())
        first,=set(self.peer.glob('qingsave-*.tmp'))-set(keep)
        self.clip(self.a,'b','new.mp4')
        sync()
        self.assertFalse(first.exists())
        self.assertFalse((self.peer/old).exists())
        self.assertTrue(all(path.read_bytes()==b'keep' for path in keep))
        commands=[cmd for cmd,_ in self.trace]
        self.assertEqual(len({cmd for cmd in commands if cmd.startswith('put '+s.CAT)}),2)
        self.assertGreater(commands.index(f'-rm {self.peer.name}/{old}'),
                           next(i for i,c in enumerate(commands) if c.endswith('/'+s.META) and c.startswith('rename ')))

    def test_sftp_partial_sizes(self):
        sync=self.fake_sftp()
        for digest,case in zip('abc',('large','full','corrupt')):
            self.clip(self.a,digest,case+'.mp4')
            self.interrupt='put '+s.META
            with self.assertRaises(OSError):
                sync()
            local,=(self.a.data_dir/'catalog-cache').glob('*/'+self.peer.name+'/'+s.CAT)
            partial=self.peer/('qingsave-'+s.sha(local)+'.tmp')
            if case=='large':
                partial.write_bytes(local.read_bytes()+b'x')
            if case=='corrupt':
                partial.write_bytes(b'x'*local.stat().st_size)
            self.trace.clear()
            sync()
            self.assertEqual(any(c.startswith('put '+s.CAT) for c,_ in self.trace),case!='full')
            self.assertEqual(s.sha(self.peer/s.CAT),s.metadata(self.peer)['sha256'])

    def test_sftp_reget_checks_hash(self):
        self.clip(self.b)
        s.publish(self.b,self.root)
        sync=self.fake_sftp()
        self.interrupt='get '+s.CAT
        sync()
        self.assertFalse(self.a.rows())
        partial,=(self.a.data_dir/'catalog-cache').glob('*/*/*.part')
        partial.write_bytes(b'bad')
        sync()
        self.assertTrue(any(c.startswith('reget ') for c,_ in self.trace))
        self.assertFalse(self.a.rows())
        self.assertFalse(partial.exists())
        sync()
        self.assertEqual(len(self.a.rows()),1)

    @unittest.skipIf(os.name=='nt','POSIX executable fixture')
    def test_sftp(self):
        exe=self.base/'sftp'
        log=self.base/'commands'
        self.clip(self.b)
        s.publish(self.b,self.root)
        # A local executable emulates long listings and downloads, never opens a socket.
        exe.write_text("""#!/bin/sh
echo "$@" >> "$TRACE"
dir="$FIXTURE"
while read -r op arg dest; do
  echo "$op $arg $dest" | sed 's/ *$//' >> "$TRACE"
  case "$op" in
    cd) if [ "$arg" != exchange ]; then dir="$FIXTURE/$arg"; fi ;;
    ls) for path in "$dir"/*; do
        type=-
        if [ -d "$path" ]; then type=d; fi
        echo "${type}rwx------ 1 1 1 12 Jan 01 00:00 ${path##*/}"
        done ;;
    get) cp "$FIXTURE/$arg" "$dest" || exit 1 ;;
  esac
done
""")
        exe.chmod(0o700)
        conf=dict(host='fixture',folder='exchange',identity=str(self.base/'key'))
        for key in conf:
            for bad in ('-option','a\nquit','a;quit','../bad'):
                with self.assertRaises(ValueError):
                    s.sftp_args(dict(conf,**{key:bad}))
        with patch.dict(os.environ,PATH=str(self.base)+os.pathsep+os.environ['PATH'],TRACE=str(log),FIXTURE=str(self.root)):
            s.sftp_sync(self.a,conf,dict(published=0,merged=0,skipped=0,errors=0))
        self.assertEqual(len(self.a.rows()),1)
        batch=log.read_text()
        self.assertIn('get '+s.identity(self.b)['device_id']+'/'+s.CAT,batch)
        self.assertIn('BatchMode=yes',batch)
        self.assertIn('StrictHostKeyChecking=yes',batch)
        self.assertIn('ConnectTimeout=',batch)
        self.assertLess(batch.index('put '+s.CAT),batch.index('put '+s.META))
        self.assertTrue(batch.strip().endswith('/'+s.META))


if __name__=='__main__':
    unittest.main()
