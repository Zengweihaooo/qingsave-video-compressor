"""Plan or apply a Windows inventory to an existing QingSave catalogue."""
import argparse
from collections import Counter, defaultdict
from contextlib import closing, nullcontext
import datetime as dt
import json
from pathlib import Path, PurePosixPath
import re
import sqlite3
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import media_catalog
from upload_manager import Ledger
import video_timeline
from windows_inventory import CAMERA, DJI_DATED, MIN_VIDEO_BYTES, PLACES, agent_work


def camera_filename(name):
    stem = Path(name).stem
    return CAMERA.match(stem) or DJI_DATED.match(stem)


KEY = 'windows_inventory_volumes'


class ImportLedger(Ledger):
    """Use Ledger's backup and timeline logic without startup writes or nested commits."""
    def __init__(self, db, connection):
        self.data_dir = db.parent
        self.db_path = db
        self.connection = connection
        self.roots = [self.data_dir / 'inventory-backups' / uuid.uuid4().hex]
        self.mounted = lambda root: True

    def connect(self):
        return nullcontext(self.connection)


class Identities:
    def __init__(self, c):
        self.hashes = defaultdict(set)
        self.names = defaultdict(set)
        self.files = {}
        for f in c.execute('SELECT * FROM files'):
            self.add(dict(f))
        for r in c.execute('SELECT file_id,name,size FROM locations'):
            f = self.files[r['file_id']]
            if not f['camera_name'] and camera_filename(r['name']):
                self.names[f['role'], r['name'], f['bytes'] or r['size']].add(f['id'])

    def add(self, f):
        self.files[f['id']] = f
        if f['sha256']:
            self.hashes[f['role'], f['sha256'].lower()].add(f['id'])
        if f['camera_name']:
            self.names[f['role'], f['camera_name'], f['bytes']].add(f['id'])

    def match(self, c, path, item):
        name = PurePosixPath(path).name
        role = 'compressed' if re.search(r'(?:^|[_. -])(cmp|compressed)(?:[_. -]|$)',name,re.I) else 'original'
        camera = name if role=='original' and item["classification"]=="recording" and camera_filename(name) else None
        size, sha = item['size'], item.get('sha256')
        if sha is not None and not re.fullmatch('[a-f0-9]{64}', sha):
            raise ValueError('invalid hash')
        ids = self.hashes[role, sha]
        basis = 'sha256'
        if not ids:
            ids = {i for i in self.names[role,name,size] if not sha or not self.files[i]['sha256']}
            basis = 'camera name + bytes'
        if len(ids)>1:
            return None, 'ambiguous'
        if not ids:
            # Re-observation of this exact remote entry, never cross-path deduplication.
            ids = {r[0] for r in c.execute('SELECT file_id FROM locations WHERE path=? AND size=? AND mtime_ns=?',
                                         (path,size,item['mtime_ns']))
                   if self.files[r[0]]['role']==role and (not sha or not self.files[r[0]]['sha256'])}
            if len(ids)>1:
                return None, 'ambiguous'
            basis = 'same inventory entry'
        if ids:
            f = self.files[next(iter(ids))]
            if sha and not f['sha256']:
                f['sha256'] = sha
                self.add(f)
            return f, basis
        stamp = video_timeline.filename_start(name)
        f = dict(id=uuid.uuid4().hex,role=role,sha256=sha,bytes=size,camera_name=camera,
                 recorded=stamp.strftime('%Y%m%d_%H%M%S') if stamp else None)
        self.add(f)
        return f, 'new'


def save(ledger, c, f, item, path, volume, stamp, place, basis):
    fid = f['id']
    name = PurePosixPath(path).name
    c.execute('''INSERT INTO files(id,role,sha256,bytes,camera_name,recorded,first_seen)
        VALUES(:id,:role,:sha256,:bytes,:camera_name,:recorded,:stamp)
        ON CONFLICT(id) DO UPDATE SET sha256=coalesce(files.sha256,excluded.sha256),
        bytes=coalesce(files.bytes,excluded.bytes),recorded=coalesce(files.recorded,excluded.recorded)''',dict(f,stamp=stamp))
    c.execute("INSERT OR REPLACE INTO locations VALUES(?,?,?,?,'present',?,?,?)",
              (fid,path,name,volume,item['size'],item['mtime_ns'],stamp))
    proof = dict(file_id=fid,observed_at=stamp,place=place,basis='inventory: '+basis,
                 fingerprint=item['fingerprint'],sha256=item.get('sha256'),size=item['size'],mtime_ns=item['mtime_ns'])
    eid = ledger.evidence(c,'windows_inventory',path,proof)
    probe, error = item.get('probe'), item.get('error')
    if not probe and c.execute('SELECT 1 FROM timeline WHERE file_id=?',(fid,)).fetchone():
        # A failed remote probe must not erase a retained measurement.
        media_catalog.ingest(c,fid,eid,None,stamp,'inventory_error',path,item['size'],item['mtime_ns'],error=error)
    else:
        reference = f"{path}|{item['size']}|{item['mtime_ns']}"
        start = video_timeline.filename_start(name)
        if f['recorded'] and (not start or start.strftime('%Y%m%d_%H%M%S') != f['recorded']):
            name = f['recorded']
        ledger.save_timeline(fid, name, probe or None, reference, item.get('measured_at'), error)


def import_manifest(db, manifest, apply=False, include_class=None):
    if manifest['version'] != 1:
        raise ValueError('unsupported version')
    counts = Counter()
    uri = db.resolve().as_uri() + ('?mode=rw' if apply else '?mode=ro')
    with closing(sqlite3.connect(uri,uri=True,timeout=30)) as c, c:
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        ledger = ImportLedger(db,c)
        row = c.execute('SELECT value FROM settings WHERE key=?',(KEY,)).fetchone()
        settings = json.loads(row[0]) if row else {}
        identities = Identities(c)
        changed = False
        for v in manifest['volumes']:
            serial, place = v['serial'], v['place']
            if serial=='unknown':
                counts['unknown_volume'] += 1
                continue
            if not re.fullmatch('[A-Za-z0-9_-]+',serial) or place not in PLACES:
                raise ValueError('invalid volume')
            volume = 'windows-desktop://'+serial
            stamp = dt.datetime.fromisoformat(v['observed_at'])
            if stamp.utcoffset()!=dt.timedelta(0):
                raise ValueError('UTC required')
            stamp = stamp.isoformat(timespec='microseconds')
            previous_scan = settings.get(volume,{})
            last = previous_scan.get('observed_at','')
            # A later opt-in can add OBS from the same observation, once.
            obs_only = stamp == last and include_class == 'obs' and not previous_scan.get('obs_included')
            if stamp < last or (stamp == last and not obs_only):
                counts['unchanged_or_older'] += 1
                continue
            if apply and not changed:
                # The writer lock holds the source stable while the backup connection reads.
                with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as reader:
                    if not ImportLedger(db,reader).backup():
                        raise RuntimeError('backup failed')
                media_catalog.initialize(c)
            changed = True
            settings[volume] = {k:value for k,value in v.items() if k!='files'}
            settings[volume]['observed_at'] = stamp
            settings[volume]['obs_included'] = include_class == 'obs'
            seen = {}
            for item in v['files']:
                rel = item['path']
                if (item['serial']!=serial or '\\' in rel or ':' in rel or
                        any(part in ('','.','..') for part in rel.split('/'))):
                    raise ValueError('invalid relative path')
                path = volume+'/'+rel
                if path in seen:
                    raise ValueError('duplicate path')
                seen[path] = None
                kind = item['classification']
                if obs_only and kind != 'obs':
                    continue
                if agent_work(rel):
                    counts['agent_work'] += 1
                    continue
                if kind == 'cloud_only':
                    counts['cloud_only'] += 1
                    continue
                if kind == 'too_small' or item['size'] < MIN_VIDEO_BYTES:
                    counts['too_small'] += 1
                    continue
                if kind != 'recording' and not (kind == 'obs' and include_class == 'obs'):
                    counts['obs' if kind == 'obs' else 'other'] += 1
                    continue
                f,basis = identities.match(c,path,item)
                counts[basis] += 1
                if f:
                    seen[path] = f['id']
                if apply and f:
                    save(ledger,c,f,item,path,volume,stamp,place,basis)
            if v['complete'] is True and not obs_only:
                previous = c.execute("SELECT file_id,path FROM locations WHERE volume=? AND availability='present'",(volume,)).fetchall()
                for r in previous:
                    # Complete scans still omit agent work folders.
                    if agent_work(r['path'].removeprefix(volume+'/')):
                        continue
                    if r['path'] not in seen or seen[r['path']] not in (None,r['file_id']):
                        counts['missing'] += 1
                        if apply:
                            c.execute("UPDATE locations SET availability='missing',last_checked=? WHERE file_id=? AND path=? AND availability='present'",
                                      (stamp,r['file_id'],r['path']))
            if apply:
                ledger.evidence(c,'windows_inventory_scan',volume,settings[volume])
        if apply and changed:
            c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(KEY,json.dumps(settings)))
    return dict(counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest',type=Path)
    parser.add_argument('--db',type=Path)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--include-class',choices=['obs'],help='also import OBS recordings')
    a = parser.parse_args()
    if not a.db:
        import applog
        a.db = applog.DATA_DIR/'upload-management.sqlite3'
    print(json.dumps(import_manifest(a.db,json.loads(a.manifest.read_bytes()),a.apply,a.include_class)))


if __name__=='__main__':
    try:
        main()
    except Exception as exc:
        raise SystemExit('Import failed: '+type(exc).__name__) from None
