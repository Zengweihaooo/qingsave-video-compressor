"""Local media and cloud evidence ledger. Never moves, uploads or deletes media."""
import csv
from contextlib import closing, nullcontext
import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import sqlite3
import sys
import threading
import uuid
import video_timeline
import source_metadata
import media_catalog

VIDEO = {'.mp4', '.mov', '.osv', '.lrf', '.mkv', '.insv', '.360', '.webm', '.avi', '.m4v', '.mts', '.m2ts'}
DATE_FOLDER = re.compile(r'^\d{1,2}[.月-]\d{1,2}')
SCHEMA = '''
CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, role TEXT NOT NULL, sha256 TEXT, bytes INTEGER, camera_name TEXT, recorded TEXT, first_seen TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS file_hash ON files(role,sha256);
CREATE INDEX IF NOT EXISTS file_hash_nocase ON files(role,sha256 COLLATE NOCASE);
CREATE TABLE IF NOT EXISTS file_redirects(old_id TEXT PRIMARY KEY,canonical_id TEXT NOT NULL,merged_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS locations(file_id TEXT NOT NULL REFERENCES files(id),path TEXT NOT NULL,name TEXT NOT NULL,volume TEXT,availability TEXT NOT NULL DEFAULT 'unknown',size INTEGER,mtime_ns INTEGER,last_checked TEXT,PRIMARY KEY(file_id,path));
CREATE INDEX IF NOT EXISTS location_path ON locations(path);
CREATE TABLE IF NOT EXISTS evidence(id TEXT PRIMARY KEY,kind TEXT NOT NULL,reference TEXT NOT NULL,recorded_at TEXT NOT NULL,payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS links(source_id TEXT NOT NULL REFERENCES files(id),output_id TEXT NOT NULL REFERENCES files(id),evidence_id TEXT NOT NULL REFERENCES evidence(id),PRIMARY KEY(source_id,output_id,evidence_id));
CREATE TABLE IF NOT EXISTS validation(path TEXT PRIMARY KEY,file_id TEXT NOT NULL REFERENCES files(id),evidence_id TEXT NOT NULL REFERENCES evidence(id),expected_sha TEXT,expected_size INTEGER,expected_mtime INTEGER,state TEXT NOT NULL,checked_size INTEGER,checked_mtime INTEGER,checked_at TEXT,error TEXT);
CREATE TABLE IF NOT EXISTS cloud_groups(id TEXT PRIMARY KEY,path TEXT NOT NULL,state TEXT NOT NULL,expected_count INTEGER,expected_bytes INTEGER,observed_count INTEGER,observed_bytes INTEGER,evidence_id TEXT NOT NULL REFERENCES evidence(id),checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cloud_items(group_id TEXT NOT NULL REFERENCES cloud_groups(id),file_id TEXT NOT NULL REFERENCES files(id),name TEXT NOT NULL,bytes INTEGER NOT NULL,PRIMARY KEY(group_id,name));
CREATE TABLE IF NOT EXISTS upload_batches(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,cloud_parent TEXT NOT NULL,state TEXT NOT NULL DEFAULT 'prepared',manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS upload_events(id INTEGER PRIMARY KEY AUTOINCREMENT,batch_id TEXT NOT NULL REFERENCES upload_batches(id),state TEXT NOT NULL,at TEXT NOT NULL,evidence_id TEXT NOT NULL REFERENCES evidence(id));
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS timeline(file_id TEXT PRIMARY KEY REFERENCES files(id),payload TEXT NOT NULL,evidence_id TEXT NOT NULL REFERENCES evidence(id),checked_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS cloud_inventory(path TEXT PRIMARY KEY,kind TEXT NOT NULL,observed_at TEXT NOT NULL,evidence_id TEXT NOT NULL REFERENCES evidence(id));
CREATE TABLE IF NOT EXISTS local_removals(path TEXT NOT NULL,file_id TEXT NOT NULL REFERENCES files(id),evidence_id TEXT NOT NULL REFERENCES evidence(id),removed_at TEXT NOT NULL,bytes INTEGER,PRIMARY KEY(path,file_id,evidence_id));
PRAGMA user_version=2;
'''


def remote(path):
    return str(path).lower().startswith(('windows-desktop:', 'qingsave:'))


def _place(path):
    if re.match(r'^qingsave://[0-9a-f]{32}/windows/',path):
        return 'windows_desktop'
    if path.startswith('/Volumes/') or re.match(r'^qingsave://[0-9a-f]{32}/macos//Volumes/',path):
        return 'mac_drive'
    return 'unknown'


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')


def digest(path):
    h = hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda: f.read(8 * 1024 * 1024), b''):
            h.update(block)
    return h.hexdigest()


def rank(table,row):
    if table=='timeline':
        t=json.loads(row['payload'])
        quality=(bool(t.get('duration_seconds')),bool(t.get('timezone')))
    elif table=='locations':
        quality=row['availability']!='unknown'
    elif table=='metadata_archives':
        quality=row['observation_state']=='archive_verified'
    else:
        quality=row.get('state') in ('cloud_verified','hash_verified')
    stamp=next((row.get(k) for k in ('last_checked','checked_at','observed_at','created_at','removed_at') if row.get(k)),None)
    try:
        stamp=dt.datetime.fromisoformat(stamp.replace('Z','+00:00')).timestamp() if stamp else 0
    except ValueError:
        stamp=0
    return quality,stamp,repr(sorted(row.items()))


def merge_observation(c, table, row, keys):
    """Keep the same best observation for local rekeys and peer imports."""
    where=' AND '.join(k+'=?' for k in keys)
    key=tuple(row[k] for k in keys)
    existing=c.execute(f'SELECT * FROM {table} WHERE {where}',key).fetchone()
    if not existing:
        names=','.join(row)
        params=','.join('?' for _ in row)
        c.execute(f'INSERT INTO {table}({names}) VALUES({params})',tuple(row.values()))
    elif table!='upload_events' and rank(table,row)>rank(table,dict(existing)):
        sets=','.join(k+'=?' for k in row)
        c.execute(f'UPDATE {table} SET {sets} WHERE {where}',tuple(row.values())+key)


def cloud_status(observations):
    if any(x['state']=='cloud_verified' for x in observations):
        return 'cloud_verified'
    rank={'queued':1,'uploading':2,'paused':3,'client_completed':4,'failed':5,'cancelled':6}
    return max(observations,key=lambda x:(x.get('checked_at',''),rank.get(x['state'],0)))['state'] if observations else 'unknown'


def load(path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def recorded_path(path):
    windows = PureWindowsPath(path)
    return windows if windows.drive else PurePosixPath(path)


def relocated_source(record, actual_output):
    source, output = (recorded_path(record[field]) for field in ('source', 'output'))
    expected_sha = record.get('source_sha256')
    if not expected_sha or source.anchor != output.anchor or not source.is_absolute() or not output.is_absolute():
        return None

    actual_base = Path(actual_output).parent
    original_base = output.parent
    while original_base not in source.parents:
        if original_base == original_base.parent or not actual_base.name:
            return None
        actual_base = actual_base.parent
        original_base = original_base.parent

    candidate = actual_base.joinpath(*source.relative_to(original_base).parts)
    if candidate == Path(record['source']):
        return None
    try:
        if candidate.is_symlink() or str(candidate) == str(actual_output):
            return None
        before = candidate.stat()
        if before.st_size != (record.get('source_state') or {}).get('size'):
            return None
        if digest(candidate) != expected_sha:
            return None
        after = candidate.stat()
        if (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns):
            return candidate
    except OSError:
        return None


class Ledger:
    def __init__(self, data_dir, roots=(), mounted=None):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / 'upload-management.sqlite3'
        self.roots = tuple(Path(p) for p in roots)
        self.mounted = lambda root: not remote(root) and (mounted or os.path.ismount)(root)
        self._scan_lock = threading.Lock()
        self.job = {'running': False, 'phase': '尚未扫描', 'processed': 0, 'total': 0, 'errors': []}
        with closing(self.connect()) as c,c:
            c.executescript(SCHEMA)
            media_catalog.initialize(c)
            c.execute('PRAGMA user_version=3')
            if c.execute("SELECT 1 FROM settings WHERE key='last_scan'").fetchone():
                self.job['phase'] = '已载入最近核对结果'
        try:
            self.db_path.chmod(0o600)
        except OSError:
            pass

    def connect(self):
        c = sqlite3.connect(str(self.db_path), timeout=30)
        c.row_factory = sqlite3.Row
        c.execute('PRAGMA foreign_keys=ON')
        c.execute('PRAGMA journal_mode=WAL')
        return c

    def volume(self, path):
        p = Path(path)
        return next((str(r) for r in self.roots if p == r or r in p.parents), None)

    def evidence(self, c, kind, reference, payload):
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        key = hashlib.sha256((kind + '\0' + reference + '\0' + text).encode()).hexdigest()
        c.execute('INSERT OR IGNORE INTO evidence VALUES(?,?,?,?,?)', (key, kind, reference, now(), text))
        return key

    @staticmethod
    def merge_identity(c, old_id, canonical_id):
        if old_id == canonical_id:
            return
        old, target = (c.execute('SELECT * FROM files WHERE id=?',(key,)).fetchone()
                       for key in (old_id, canonical_id))
        if old['role'] != target['role'] or (old['sha256'] is not None and target['sha256'] is not None
                and old['sha256'].lower() != target['sha256'].lower()):
            raise ValueError('文件角色或哈希冲突')
        Ledger.merge_fields(c, target, old)

        # Only these keys can collide when the file id changes. Compare both
        # observations under the new id, just as when importing a snapshot.
        for table, field, keys in (
            ('locations','file_id',('path',)),
            ('timeline','file_id',()),
            ('metadata_archives','output_id',('evidence_id','path','observed_at')),
            ('local_removals','file_id',('path','evidence_id')),
        ):
            c.execute(f'UPDATE OR IGNORE {table} SET {field}=? WHERE {field}=?',(canonical_id,old_id))
            for row in c.execute(f'SELECT * FROM {table} WHERE {field}=?',(old_id,)).fetchall():
                incoming = dict(row)
                incoming[field] = canonical_id
                merge_observation(c,table,incoming,(field,*keys))
            c.execute(f'DELETE FROM {table} WHERE {field}=?',(old_id,))
        for link in c.execute('SELECT * FROM links WHERE source_id=? OR output_id=?',(old_id,old_id)).fetchall():
            c.execute('INSERT OR IGNORE INTO links VALUES(?,?,?)',(canonical_id if link['source_id']==old_id else link['source_id'],canonical_id if link['output_id']==old_id else link['output_id'],link['evidence_id']))
        c.execute('DELETE FROM links WHERE source_id=? OR output_id=?',(old_id,old_id))
        # Volume markers are keyed only by path. These other primary keys
        # also exclude file_id, so reassigning them retains every observation.
        for table in ('validation','cloud_items','media_probes'):
            c.execute(f'UPDATE {table} SET file_id=? WHERE file_id=?',(canonical_id,old_id))
        c.execute('UPDATE file_redirects SET canonical_id=? WHERE canonical_id=?',(canonical_id,old_id))
        c.execute('INSERT OR REPLACE INTO file_redirects VALUES(?,?,?)',(old_id,canonical_id,now()))
        c.execute('DELETE FROM files WHERE id=?',(old_id,))

    @staticmethod
    def merge_fields(c, target, incoming):
        def prefer(key):
            return min((v for v in (target[key], incoming[key]) if v is not None), default=None)
        digest = target['sha256'] or incoming['sha256']
        c.execute('UPDATE files SET sha256=?,bytes=?,camera_name=?,recorded=?,first_seen=? WHERE id=?',
                  (digest.lower() if digest else None,prefer('bytes'),prefer('camera_name'),
                   prefer('recorded'),prefer('first_seen'),target['id']))

    def file(self, c, path, role, sha=None, size=None, camera=None):
        path = str(path)
        if role=='original' and not camera and re.match(r'^(CAM|DJI)_\d',recorded_path(path).name,re.I):
            camera=recorded_path(path).name
        sha = sha.lower() if sha and re.fullmatch('[a-fA-F0-9]{64}', sha) else None
        previous = c.execute("""SELECT f.id,f.sha256 FROM files f JOIN locations l ON l.file_id=f.id
            WHERE l.path=? AND f.role=? ORDER BY l.last_checked DESC,f.id""",(path,role)).fetchall()
        if sha:
            matches = {r['id'] for r in previous if r['sha256'] is None or r['sha256'].lower()==sha}
            matches.update(r[0] for r in c.execute(
                'SELECT id FROM files WHERE role=? AND sha256=? COLLATE NOCASE',(role,sha)))
            fid = min(matches) if matches else uuid.uuid4().hex
            for duplicate in sorted(matches - {fid}):
                self.merge_identity(c,duplicate,fid)
        else:
            fid = previous[0]['id'] if previous else uuid.uuid4().hex
        stamp = re.search(r'(20\d{6})_?(\d{6})', recorded_path(path).name)
        recorded = stamp[1] + '_' + stamp[2] if stamp else None
        c.execute('INSERT OR IGNORE INTO files VALUES(?,?,?,?,?,?,?)', (fid, role, sha, size, camera, recorded, now()))
        c.execute('UPDATE files SET sha256=COALESCE(sha256,?),bytes=COALESCE(?,bytes),camera_name=COALESCE(camera_name,?),recorded=COALESCE(recorded,?) WHERE id=?', (sha, size, camera, recorded, fid))
        c.execute('INSERT OR IGNORE INTO locations(file_id,path,name,volume) VALUES(?,?,?,?)', (fid, path, recorded_path(path).name, self.volume(path)))
        return fid

    def compression(self, c, record_path, record, actual_output=None):
        src, out = record.get('source'), actual_output or record.get('output')
        if not src or not out:
            return
        src_state, out_state = record.get('source_state') or {}, record.get('output_state') or {}
        candidate = None
        if actual_output and str(actual_output) != record.get('output'):
            candidate = relocated_source(record, actual_output)
        sid = self.file(c, src, 'original', record.get('source_sha256'), src_state.get('size'))
        if candidate is not None:
            sid = self.file(c, candidate, 'original', record.get('source_sha256'), src_state.get('size'))
        oid = self.file(c, out, 'compressed', record.get('output_sha256'), out_state.get('size'))
        eid = self.evidence(c, 'compression_record', str(record_path), record)
        c.execute('INSERT OR IGNORE INTO links VALUES(?,?,?)', (sid, oid, eid))
        for fid,kind,path,state in [(sid,'source',src,src_state),(oid,'output',out,out_state)]:
            if record.get(kind+'_probe'):
                media_catalog.ingest(c,fid,eid,record[kind+'_probe'],now(),'compression_record_'+kind,str(path),state.get('size'),state.get('mtime_ns'))
        # A filename/CMP folder or a completed task alone never qualifies an upload.
        valid = record.get('verified') is True and bool(record.get('output_sha256')) and isinstance(out_state.get('size'), int)
        if record.get('metadata_preservation'):
            m=record['metadata_preservation'];archive=Path(out).parent/m['name'];error=None
            try:source_metadata.verify(archive,m)
            except Exception as e:valid=False;error=str(e)
            c.execute('INSERT OR IGNORE INTO metadata_archives VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(oid,eid,m['name'],str(archive),m.get('method'),m.get('sha256'),m.get('source_sha256'),int(m.get('verified') is True),m.get('verified_at'),'archive_verified' if error is None else 'unavailable_or_invalid',now(),error))
        old = c.execute('SELECT * FROM validation WHERE path=?', (str(out),)).fetchone()
        keep_hash = valid and old and old['state'] == 'hash_verified' and old['expected_sha'] == record.get('output_sha256') and old['expected_size'] == out_state.get('size') and old['expected_mtime'] == out_state.get('mtime_ns')
        state = 'hash_verified' if keep_hash else ('recorded' if valid else 'unverified')
        c.execute('INSERT INTO validation(path,file_id,evidence_id,expected_sha,expected_size,expected_mtime,state) VALUES(?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET file_id=excluded.file_id,evidence_id=excluded.evidence_id,expected_sha=excluded.expected_sha,expected_size=excluded.expected_size,expected_mtime=excluded.expected_mtime,state=excluded.state', (str(out), oid, eid, record.get('output_sha256'), out_state.get('size'), out_state.get('mtime_ns'), state))

        return sid, oid

    def index_completed_compression(self, manifest):
        """Read a completed receipt and index both recordings without a library scan."""
        manifest = Path(manifest)
        output = manifest.with_name(manifest.name.removesuffix('.dji.json'))
        try:
            manifest_before = manifest.stat()
        except OSError:
            return False
        record = load(manifest)
        if not isinstance(record, dict) or record.get('verified') is not True:
            return False
        if not all(isinstance(record.get(key), str) and record[key] for key in ('source', 'output')):
            return False
        if recorded_path(record['output']).name != output.name:
            return False
        expected_sha = record.get('output_sha256')
        if not isinstance(expected_sha, str) or not re.fullmatch(r'[0-9a-f]{64}', expected_sha):
            return False

        def stamp(path):
            stat = path.stat()
            return stat.st_size, stat.st_mtime_ns

        try:
            output_stamp = stamp(output)
            paths = [manifest, output]
            metadata = record.get('metadata_preservation')
            if metadata:
                name = metadata['name']
                if name != Path(name).name or '/' in name or chr(92) in name:
                    return False
                paths.append(output.parent / name)
            states = [stamp(path) for path in paths]
            if states[0] != (manifest_before.st_size, manifest_before.st_mtime_ns):
                return False
            fingerprint = json.dumps(states)
        except OSError:
            return False

        key = 'indexed_compression:' + str(manifest)
        with self._scan_lock, self.connect() as c:
            previous = c.execute(
                "SELECT v.checked_size,v.checked_mtime,s.value FROM validation v "
                "LEFT JOIN settings s ON s.key=? WHERE v.path=? AND v.state='hash_verified' AND v.expected_sha=?",
                (key, str(output), expected_sha),
            ).fetchone()
            expected_size = (record.get('output_state') or {}).get('size')
            previously_checked = previous and (previous['checked_size'], previous['checked_mtime']) == output_stamp
            if previously_checked and previous['value'] == fingerprint:
                return False
            if output_stamp[0] != expected_size or (not previously_checked and digest(output) != expected_sha):
                c.execute("UPDATE validation SET state='changed',checked_size=?,checked_mtime=?,checked_at=?,error=? "
                          "WHERE path=? AND expected_sha=?",
                          (*output_stamp, now(), '成品大小或 SHA-256 与压缩记录不一致', str(output), expected_sha))
                return False
            if json.dumps([stamp(path) for path in paths]) != fingerprint:
                return False

            sid, oid = self.compression(c, manifest, record, str(output))
            validation = c.execute('SELECT state FROM validation WHERE path=?', (str(output),)).fetchone()
            if validation['state'] == 'unverified':
                return False
            if json.dumps([stamp(path) for path in paths]) != fingerprint:
                raise ValueError('自动索引时压缩成品或凭据发生变化')

            self.observe_locations(c, (sid, oid))
            c.execute("UPDATE locations SET availability='present',size=?,mtime_ns=?,last_checked=? WHERE file_id=? AND path=?",
                      (*output_stamp, now(), oid, str(output)))
            c.execute("UPDATE validation SET state='hash_verified',checked_size=?,checked_mtime=?,checked_at=?,error=NULL WHERE path=?",
                      (*output_stamp, now(), str(output)))
            for fid, field in ((sid, 'source'), (oid, 'output')):
                name = recorded_path(record[field]).name
                self.save_timeline(fid, name, record.get(field + '_probe'),
                                   f'{manifest} #{field}', connection=c)
            c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', (key, fingerprint))
        return True

    def sync_attached_compressions(self):
        """Find portable compression receipts on connected media drives."""
        indexed, errors = 0, []
        for root in self.roots:
            if not self.mounted(str(root)):
                continue
            for path in self.selected_paths(root):
                if not path.name.endswith('.dji.json'):
                    continue
                try:
                    indexed += self.index_completed_compression(path)
                except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
                    errors.append(f'{path}: {error}')
        return indexed, errors

    def selected_paths(self, root):
        # Scan active media across arbitrary folder names, not only date folders.
        # Backups and application dependencies remain outside the media catalogue.
        skip={'System Volume Information','$RECYCLE.BIN','.Trashes','.Spotlight-V100','.fseventsd','.git','.venv','vendor','node_modules','bin','runtime'}
        for current,dirs,names in os.walk(root,followlinks=False):
            if Path(current).name=='.qingsave':
                dirs[:]=[d for d in dirs if d.lower()!='exchange']
            dirs[:]=[d for d in dirs if d not in skip and not re.search(r'backup|备份|归档',d,re.I) and not d.endswith(('.sparsebundle','.app','.photoslibrary')) and not (Path(current)/d).is_symlink() and (not d.startswith('.') or d=='.qingsave')]
            for n in names:
                p=Path(current)/n
                if not n.startswith('._') and not p.is_symlink() and (p.suffix.lower() in VIDEO or n.endswith('.dji.json')):
                    yield p

    def import_history(self, c):
        for task in load(self.data_dir / 'queue.json', []) or []:
            if not task.get('source') or not task.get('output'):
                continue
            sid = self.file(c, task['source'], 'original', size=task.get('source_size'))
            oid = self.file(c, task['output'], 'compressed', size=task.get('output_size'))
            eid = self.evidence(c, 'queue_history', task.get('id', task['output']), task)
            c.execute('INSERT OR IGNORE INTO links VALUES(?,?,?)', (sid, oid, eid))
        p = self.data_dir / 'sd-imports.jsonl'
        if p.exists():
            for line in p.read_text(encoding='utf-8').splitlines():
                try:
                    rec = json.loads(line)
                    self.file(c, rec['dest'], 'original', rec.get('sha256'), rec.get('size'), Path(rec['relative']).name)
                    self.evidence(c, 'camera_import', str(p), rec)
                except (KeyError, ValueError):
                    continue

    def observe_locations(self, c, file_ids=None):
        query = 'SELECT * FROM locations'
        if file_ids is not None:
            query += ' WHERE file_id IN (?,?)'
        for loc in c.execute(query, file_ids or ()).fetchall():
            if remote(loc['path']):continue
            root = loc['volume']
            if not root or not self.mounted(root):
                state, size, mtime = ('deleted' if loc['availability']=='deleted' else 'offline'), None, None
            else:
                try:
                    p = Path(loc['path'])
                    if p.is_symlink():
                        raise OSError('symbolic link is not a media copy')
                    st = p.stat()
                    state, size, mtime = 'present', st.st_size, st.st_mtime_ns
                except FileNotFoundError:
                    state, size, mtime = ('deleted' if loc['availability']=='deleted' else 'missing'), None, None
                except OSError:
                    state, size, mtime = 'unreadable', None, None
            c.execute('UPDATE locations SET availability=?,size=?,mtime_ns=?,last_checked=? WHERE file_id=? AND path=?', (state, size, mtime, now(), loc['file_id'], loc['path']))

    def scan(self, hash_outputs=True):
        if not self._scan_lock.acquire(False):
            return dict(self.job)
        self.job = {'running': True, 'phase': '读取文件与历史记录', 'processed': 0, 'total': 0, 'errors': []}
        try:
            paths = []
            for root in self.roots:
                if self.mounted(str(root)):
                    try:
                        paths.extend(self.selected_paths(root))
                    except OSError as e:
                        self.job['errors'].append(str(e))
            with self.connect() as c:
                # Process sidecars before path-only history to recover content identity across moves.
                for p in paths:
                    if p.name.endswith('.dji.json'):
                        rec = load(p)
                        if isinstance(rec, dict):
                            actual = str(p)[:-len('.dji.json')]
                            if rec.get('output') and recorded_path(rec['output']).name == Path(actual).name:
                                self.compression(c, p, rec, actual)
                            else:
                                self.compression(c, p, rec)
                for p in paths:
                    if p.name.endswith('.dji.json'):
                        continue
                    role = 'partial' if p.name.startswith('.') else ('compressed' if re.search(r'(?:^|_)(?:CMP|compressed)(?:_|\.)', p.name, re.I) else ('proxy' if p.suffix.lower() == '.lrf' else 'original'))
                    try:
                        self.file(c, p, role, size=p.stat().st_size)
                    except OSError as e:
                        self.job['errors'].append(str(e))
                self.import_history(c)
                self.observe_locations(c)
                candidates = c.execute("SELECT v.*,l.size,l.mtime_ns FROM validation v JOIN effective_locations l ON l.file_id=v.file_id AND l.path=v.path WHERE l.availability='present' AND l.path NOT LIKE 'windows-desktop:%' AND l.path NOT LIKE 'qingsave:%' AND v.expected_sha IS NOT NULL AND v.state!='unverified'").fetchall()
            self.job.update(phase='校验压缩版内容' if hash_outputs else '核对压缩记录', total=len(candidates))
            for idx, row in enumerate(candidates):
                self.job.update(processed=idx, file=Path(row['path']).name)
                state, error = 'record_matches', None
                if row['size'] != row['expected_size']:
                    state, error = 'changed', '成品大小与压缩记录不一致'
                elif hash_outputs:
                    unchanged = row['state'] == 'hash_verified' and row['checked_size'] == row['size'] and row['checked_mtime'] == row['mtime_ns']
                    if unchanged:
                        state = 'hash_verified'
                    else:
                        try:
                            before = Path(row['path']).stat()
                            actual = digest(row['path'])
                            after = Path(row['path']).stat()
                            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                                state, error = 'changed', '校验时文件发生变化'
                            elif actual != row['expected_sha']:
                                state, error = 'changed', 'SHA256与压缩记录不一致'
                            else:
                                state = 'hash_verified'
                        except OSError as e:
                            state, error = 'unreadable', str(e)
                elif row['state'] == 'hash_verified' and row['checked_size'] == row['size'] and row['checked_mtime'] == row['mtime_ns']:
                    state = 'hash_verified'
                with self.connect() as c:
                    c.execute('UPDATE validation SET state=?,checked_size=?,checked_mtime=?,checked_at=?,error=? WHERE path=?', (state, row['size'], row['mtime_ns'], now(), error, row['path']))
            with self.connect() as c:
                c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)', ('last_scan', now()))
            self.job.update(phase='核对完成', processed=len(candidates))
        except Exception as e:
            self.job.update(phase='核对未完成')
            self.job['errors'].append(str(e))
        finally:
            self.job['running'] = False
            self._scan_lock.release()
        try:
            self.backup()
        except (OSError,ValueError,sqlite3.Error) as e:
            self.job['errors'].append('管理库备份：'+str(e))
        return dict(self.job)

    def start_scan(self):
        if not self.job['running']:
            def work():
                self.scan()
                if self.job['phase']=='核对完成':self.refresh_timelines()
            threading.Thread(target=work, daemon=True).start()
        return dict(self.job)

    def register_cloud(self, cloud_path, items, state, reference, observed_count=None, observed_bytes=None, verified_at=None):
        if state not in {'queued', 'uploading', 'client_completed', 'cloud_verified', 'paused', 'failed', 'cancelled'}:
            raise ValueError('未知云端状态')
        names = [x['name'] for x in items]
        if not items or len(names) != len(set(names)):
            raise ValueError('清单为空或文件名重复')
        expected_bytes = sum(int(x['size']) for x in items)
        if state == 'cloud_verified' and (observed_count != len(items) or observed_bytes != expected_bytes):
            raise ValueError('云端文件数量与精确字节数未同时匹配')
        payload = {'cloud_path': cloud_path, 'items': items, 'state': state, 'observed_count': observed_count, 'observed_bytes': observed_bytes, 'verified_at': verified_at}
        with self.connect() as c:
            eid = self.evidence(c, 'cloud_observation', reference, payload)
            # Keep immutable observations, including older verified subsets of a later-expanded folder.
            gid = hashlib.sha256((cloud_path + '\0' + eid).encode()).hexdigest()
            c.execute('INSERT OR IGNORE INTO cloud_groups VALUES(?,?,?,?,?,?,?,?,?)', (gid, cloud_path, state, len(items), expected_bytes, observed_count, observed_bytes, eid, verified_at or now()))
            for item in items:
                p = item.get('original_path') or item.get('local_path') or item['name']
                fid = self.file(c, p, 'compressed', item.get('sha256'), int(item['size'])) if Path(item['name']).suffix.lower() in VIDEO else None
                if fid:
                    c.execute('INSERT OR IGNORE INTO cloud_items VALUES(?,?,?,?)', (gid, fid, item['name'], int(item['size'])))
            return gid

    def import_legacy(self, document, reference):
        # Only structured snapshots with per-file membership can assert per-file cloud status.
        with self.connect() as c:
            for path, record in (document.get('records') or {}).items():
                if isinstance(record, dict) and record.get('source') and record.get('output'):
                    self.compression(c, path, record)
        for group in document.get('groups', []):
            with self.connect() as c:
                for task in group.get('tasks', []):
                    if task.get('source') and task.get('output'):
                        sid = self.file(c, task['source'], 'original', size=task.get('source_size'))
                        oid = self.file(c, task['output'], 'compressed', size=task.get('output_size'))
                        eid = self.evidence(c, 'upload_snapshot', reference, task)
                        c.execute('INSERT OR IGNORE INTO links VALUES(?,?,?)', (sid, oid, eid))
            items = []
            for f in group.get('files', []):
                item = dict(f)
                item['original_path'] = item.get('original_path') or str(Path(group.get('source_folder') or group.get('upload_folder', '')) / item['name'])
                items.append(item)
            if not items:
                continue
            receipts = document.get('cloud_verified', []) + document.get('cloud_verification', [])
            match = next((r for r in receipts if (group.get('name') is not None and r.get('name') == group.get('name')) or (group.get('date') is not None and r.get('date') == group.get('date'))), None)
            if not match:
                continue
            count = match.get('file_count', match.get('cloud_count'))
            size = match.get('bytes', match.get('cloud_bytes'))
            # A larger merged October folder proves a batch only via the historical snapshot receipt;
            # preserve it as evidence, without pretending its total is this batch's total.
            if count == len(items) and size == sum(f['size'] for f in items):
                self.register_cloud(match.get('cloud_path') or group.get('cloud_path'), items, 'cloud_verified', reference, count, size, match.get('at'))
            else:
                with self.connect() as c:
                    self.evidence(c, 'historical_merged_folder_receipt', reference, {'receipt': match, 'batch': group})

    def rows(self, query='', status='', limit=10000):
        with self.connect() as c:
            files = [dict(r) for r in c.execute('SELECT * FROM files ORDER BY recorded DESC,first_seen DESC')]
            locs = {}
            places={(r[0],r[1]):r[2] for r in c.execute("SELECT file_id,path,place FROM catalog_places WHERE path LIKE 'windows-desktop:%'")}
            for r in c.execute('SELECT * FROM distinct_locations'):
                observation=dict(r)
                observation['place']=places.get((r['file_id'],r['path']),_place(r['path']))
                if not remote(observation['path']) and observation['availability']!='deleted' and observation['volume'] and not self.mounted(observation['volume']):
                    observation['availability']='offline'
                locs.setdefault(r['file_id'], []).append(observation)
            links = {}
            for r in c.execute('SELECT DISTINCT source_id,output_id FROM links'):
                links.setdefault(r['source_id'], []).append(r['output_id'])
            cloud = {}
            for r in c.execute('SELECT i.*,g.path,g.state,g.checked_at FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id'):
                cloud.setdefault(r['file_id'], []).append(dict(r))
            valid = {}
            metadata = {}
            for record in c.execute("SELECT id,payload FROM evidence WHERE kind='compression_record'"):
                metadata[record['id']]=json.loads(record['payload']).get('metadata_preservation')
            for r in c.execute('SELECT * FROM validation'):
                valid.setdefault(r['file_id'], []).append(dict(r))
            timelines = {r['file_id']: json.loads(r['payload']) for r in c.execute('SELECT * FROM timeline')}
            technical={r['file_id']:dict(r) for r in c.execute('SELECT file_id,compression_state,is_qingsave_compressed,video_transcoded,latest_content_validation_state,probe_state,probe_measured_at,probe_source_kind,format_name,width,height,video_codec,avg_fps,video_reported_bitrate_bps,reported_format_bitrate_bps,calculated_file_average_bitrate_bps,calculated_bitrate_duration_basis,audio_stream_count,audio_codecs_json,audio_reported_bitrates_bps_json,other_stream_count,unknown_fields_json FROM catalog_files')}
        byid = {r['id']: r for r in files}
        rank = {'queued': 1, 'uploading': 2, 'client_completed': 3, 'cloud_verified': 4}
        result = []
        for f in files:
            if f['role'] not in {'original', 'compressed','partial','proxy','diagnostic'}:
                continue
            source_ids = [s for s, outs in links.items() if f['id'] in outs]
            # A linked output is shown on its original's row, with all locations still available.
            if f['role'] == 'compressed' and source_ids:
                continue
            output_ids = [f['id']] if f['role']=='compressed' else links.get(f['id'], [])
            outs = [{**byid[o], 'locations': locs.get(o, []), 'validation': valid.get(o, []), 'cloud': cloud.get(o, [])} for o in output_ids if o in byid]
            cloud_all = [x for out in outs for x in out['cloud']]
            cloud_state = cloud_status(cloud_all)
            if cloud_state=='cloud_verified' and any(not any(g['state']=='cloud_verified' for g in out['cloud']) for out in outs):
                cloud_state='partial_verified'
            eligible = any(not remote(v['path']) and v['state'] == 'hash_verified' and any(l['path'] == v['path'] and l['availability'] == 'present' and l['size'] == v['checked_size'] and l['mtime_ns'] == v['checked_mtime'] for l in out['locations']) and cloud_status(out['cloud']) not in {'cloud_verified','queued','uploading','paused','client_completed'} for out in outs for v in out['validation'])
            row = {**f, 'locations': locs.get(f['id'], []) if f['role']!='compressed' else [], 'outputs': outs, 'cloud_state': cloud_state, 'eligible': eligible}
            row['timeline'] = timelines.get(f['id']) or video_timeline.extract(f.get('recorded') or f.get('camera_name') or '', evidence='filename only; duration not measured')
            row['technical']=technical.get(f['id'],{})
            for output in outs:
                output['technical']=technical.get(output['id'],{})
                output['metadata_preservation']=next((metadata.get(v['evidence_id']) for v in output['validation'] if metadata.get(v['evidence_id'])),None)
                output['timeline'] = timelines.get(output['id']) or video_timeline.extract(output.get('recorded') or '', evidence='filename only; duration not measured')
                if not output['timeline'].get('camera_model') and row['timeline'].get('camera_model'):
                    output['timeline']={**output['timeline'],'camera_model':row['timeline']['camera_model'],'camera_model_source':'关联原片记录：'+row['timeline'].get('camera_model_source','')}
            row['camera_model']=row['timeline'].get('camera_model')
            if status=='local' and not any(not remote(l['path']) and l['availability']=='present' for l in row['locations']+[x for o in outs for x in o['locations']]):
                continue
            if status=='in_transfer' and cloud_state not in {'queued','uploading','paused','client_completed'}:
                continue
            if status == 'ready' and not eligible or status == 'cloud_verified' and cloud_state != 'cloud_verified':
                continue
            if query and query.casefold() not in json.dumps(row, ensure_ascii=False).casefold():
                continue
            result.append(row)
        return result[:limit]

    def record_local_removals(self, items, reference):
        """Record completed, authorized cleanup; this function never deletes media."""
        with self.connect() as c:
            eid=self.evidence(c,'authorized_local_cleanup',reference,items)
            for item in items:
                if remote(item['path']):raise ValueError('远端位置不能登记为本地清理')
                p=Path(item['path'])
                if p.exists() or p.is_symlink():raise ValueError('文件仍存在，不能登记为已清理')
                locs=c.execute('SELECT l.*,f.role FROM locations l JOIN files f ON f.id=l.file_id WHERE path=?',(str(p),)).fetchall()
                for loc in locs:
                    ids=[loc['file_id']] if loc['role']=='compressed' else [r[0] for r in c.execute('SELECT output_id FROM links WHERE source_id=?',(loc['file_id'],))]
                    verified=any(c.execute("SELECT 1 FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id WHERE i.file_id=? AND g.state='cloud_verified'",(fid,)).fetchone() for fid in ids)
                    if not verified:raise ValueError('缺少对应云端已核对副本，拒绝登记清理')
                    c.execute('INSERT OR IGNORE INTO local_removals VALUES(?,?,?,?,?)',(str(p),loc['file_id'],eid,now(),item.get('size')))
                    c.execute("UPDATE locations SET availability='deleted',last_checked=? WHERE file_id=? AND path=?",(now(),loc['file_id'],str(p)))
        self.backup()

    def inventory(self):
        with self.connect() as c:
            return [dict(r) for r in c.execute('SELECT path,kind,observed_at FROM cloud_inventory ORDER BY path DESC')]

    def save_timeline(self, file_id, name, probe_data=None, reference='filename', measured_at=None, probe_error=None, connection=None):
        rules=load(self.data_dir/'timeline-rules.json',{})
        probe_kind='failed_ffprobe' if probe_error else ('fresh_ffprobe' if measured_at else ('provided_probe_snapshot' if probe_data else 'retained_saved_probe'))
        with (nullcontext(connection) if connection is not None else self.connect()) as c:
            file=c.execute('SELECT * FROM files WHERE id=?',(file_id,)).fetchone()
            old=c.execute('SELECT t.payload,e.payload AS evidence FROM timeline t JOIN evidence e ON e.id=t.evidence_id WHERE file_id=?',(file_id,)).fetchone()
            if old and probe_data is None:
                prior=json.loads(old['payload']);old_probe=json.loads(old['evidence']).get('probe')
                if probe_error is None and json.loads(old['evidence']).get('probe_error'):
                    probe_error=json.loads(old['evidence'])['probe_error'];probe_kind='retained_failed_probe'
                measured_at=prior.get('probe_measured_at')
                if old_probe:
                    probe_data=old_probe;reference=prior.get('evidence',reference)
                elif prior.get('duration_seconds') is not None:
                    probe_data={'format':{'duration':prior['duration_seconds']}};reference=prior.get('evidence',reference)
            payload=video_timeline.extract(name,probe_data,reference,rules,file['camera_name'] or '')
            payload.update(probe_measured_at=measured_at,technical_facts_version=1)
            payload['rules_hash']=hashlib.sha256(json.dumps(rules,sort_keys=True).encode()).hexdigest()
            eid=self.evidence(c,'recording_timeline',reference,{'file_id':file_id,'timeline':payload,'probe':probe_data,'probe_error':probe_error})
            c.execute('INSERT OR REPLACE INTO timeline VALUES(?,?,?,?)',(file_id,json.dumps(payload,ensure_ascii=False),eid,now()))
            path=None;size=file['bytes'];mtime=None
            if '|' in reference:
                try:path,n,m=reference.rsplit('|',2);size=int(n);mtime=int(m)
                except ValueError:pass
            media_catalog.ingest(c,file_id,eid,probe_data if not probe_error else None,now(),probe_kind,path,size,mtime,error=probe_error,measured_at=measured_at if not probe_error else None,measured_at_basis='actual_ffprobe_capture' if measured_at and not probe_error else 'unknown_original_capture_time')
        return payload

    def backfill_media_facts(self):
        """Normalize saved evidence without inventing measurements for deleted files."""
        with self.connect() as c:
            rows=c.execute('SELECT f.id,f.bytes,t.payload,t.evidence_id,e.payload AS evidence,e.recorded_at FROM files f JOIN timeline t ON t.file_id=f.id JOIN evidence e ON e.id=t.evidence_id').fetchall()
            for row in rows:
                saved=json.loads(row['payload']);proof=json.loads(row['evidence']);reference=saved.get('evidence','');path=None;size=row['bytes'];mtime=None
                if '|' in reference:
                    try:path,n,m=reference.rsplit('|',2);size=int(n);mtime=int(m)
                    except ValueError:pass
                media_catalog.ingest(c,row['id'],row['evidence_id'],proof.get('probe') if not proof.get('probe_error') else None,row['recorded_at'],'saved_probe_evidence_timestamp',path,size,mtime,error=proof.get('probe_error'),measured_at=saved.get('probe_measured_at'),measured_at_basis='retained_original_capture' if saved.get('probe_measured_at') else 'unknown_original_capture_time')
        self.backup()
        return len(rows)

    def import_library_spec_cache(self):
        imported=0
        for root in self.roots:
            path=root/'.qingsave/library-cache.json';cache=load(path,{})
            for key,entry in cache.items():
                if not entry.get('ok'):continue
                try:relative,n,m=key.rsplit('|',2);size=int(n);mtime=int(m)
                except (ValueError,TypeError):continue
                old_path=str(root/relative)
                with self.connect() as c:
                    ids=c.execute('SELECT DISTINCT f.file_id FROM catalog_files f JOIN locations l ON l.file_id=f.file_id WHERE l.path=? AND f.recorded_file_bytes=? AND f.observed_present_copy_count=0 AND f.video_codec IS NULL AND (f.probe_state IS NULL OR f.probe_state IN (\'not_observed\',\'partial\'))',(old_path,size)).fetchall()
                    if len(ids)!=1:continue
                    fid=ids[0][0]
                    mtimes={r[0] for r in c.execute("SELECT mtime_ns FROM locations WHERE file_id=? AND path NOT LIKE 'windows-desktop:%' AND path NOT LIKE 'qingsave:%' AND mtime_ns IS NOT NULL",(fid,))}
                    for record in c.execute('SELECT source_id,output_id,full_record_json FROM catalog_compression WHERE source_id=? OR output_id=?',(fid,fid)):
                        payload=json.loads(record['full_record_json']);state=payload.get('source_state' if record['source_id']==fid else 'output_state') or {}
                        if state.get('mtime_ns') is not None:mtimes.add(state['mtime_ns'])
                    for record in c.execute("SELECT payload FROM evidence WHERE kind='camera_import' AND json_extract(payload,'$.sha256')=(SELECT sha256 FROM files WHERE id=?)",(fid,)):
                        stamp=json.loads(record[0]).get('mtime_ns')
                        if stamp is not None:mtimes.add(stamp)
                    if mtime not in mtimes:continue
                    # The cache stat binds the historic observation, never content identity or deletion authority.
                    proof={'cache_key':key,'cache_entry':entry,'matched_mtime_ns':mtime,'binding':'unique existing historical path, recorded byte count and known historic mtime; not content-hash proof; cache kind classification ignored'}
                    eid=self.evidence(c,'legacy_library_spec_cache',str(path),proof)
                    probe={'format':{'duration':entry.get('duration'),'size':size},'streams':[{'index':0,'codec_type':'video','codec_name':entry.get('codec'),'width':entry.get('width'),'height':entry.get('height'),'avg_frame_rate':str(entry.get('fps')),'tags':{'legacy_ambiguous_stream_or_format_bitrate_bps':str(entry.get('bitrate')),'legacy_fps_precision':'rounded library cache, not exact source rational'}}],'_catalog_unknown_reasons':{'video_bitrate':'legacy bitrate may be video or container; raw value retained as ambiguous tag only'}}
                    media_catalog.ingest(c,fid,eid,probe,now(),'historical_library_cache_path_size_match',old_path,size,mtime,measured_at_basis='unknown_original_capture_time')
                    imported+=1
        self.backup();return imported

    def refresh_timelines(self):
        if not self._scan_lock.acquire(blocking=False):
            return self.job
        try:
            self.job.update(running=True,phase='读取录制时间线',processed=0,errors=[])
            with self.connect() as c:
                rows=c.execute("SELECT f.*,l.path,l.size,l.mtime_ns,l.availability,l.volume FROM files f LEFT JOIN effective_locations l ON l.file_id=f.id WHERE (l.path IS NULL OR l.path NOT LIKE 'windows-desktop:%' AND l.path NOT LIKE 'qingsave:%') AND f.role IN ('original','compressed','proxy','partial','diagnostic') ORDER BY f.id,l.last_checked DESC").fetchall()
            grouped={}
            for r in rows:grouped.setdefault(r['id'],[]).append(r)
            self.job['total']=len(grouped)
            for fid,entries in grouped.items():
                r=entries[0];data=None;reference='filename only';measured_at=None;probe_error=None
                for loc in entries:
                    p=Path(loc['path']) if loc['path'] else None
                    if not p or loc['availability']!='present' or loc['volume'] and not self.mounted(loc['volume']):continue
                    try:
                        st=p.stat()
                        with self.connect() as c:
                            saved=c.execute('SELECT payload FROM timeline WHERE file_id=?',(fid,)).fetchone()
                        stamp=str(p)+'|'+str(st.st_size)+'|'+str(st.st_mtime_ns)
                        if saved and json.loads(saved[0]).get('technical_facts_version')==1 and json.loads(saved[0]).get('evidence')==stamp and json.loads(saved[0]).get('rules_version')==video_timeline.RULE_VERSION and json.loads(saved[0]).get('rules_hash')==hashlib.sha256(json.dumps(load(self.data_dir/'timeline-rules.json',{}),sort_keys=True).encode()).hexdigest():
                            data='cached';break
                        data=video_timeline.probe(p)
                        measured_at=now();probe_error=None
                        after=p.stat()
                        if (st.st_size,st.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('读取时文件变化')
                        reference=stamp;break
                    except Exception as e:
                        data=None;measured_at=None;probe_error=str(e)
                        self.job['errors'].append(str(p)+': '+str(e))
                if data!='cached':self.save_timeline(fid,r['recorded'] or r['camera_name'] or Path(r['path'] or '').name,data,reference,measured_at,probe_error)
                self.job['processed']+=1
            self.job['phase']='录制时间线已更新；缺少时长的保留待补全'
            self.backup()
        finally:
            self.job['running']=False;self._scan_lock.release()
        return self.job

    def start_timelines(self):
        if not self.job['running']:
            self.job.update(running=True,phase='准备读取录制时间线')
            threading.Thread(target=self.refresh_timelines,daemon=True).start()
        return self.job

    def summary(self):
        rows = self.rows()
        with self.connect() as c:
            last = c.execute("SELECT value FROM settings WHERE key='last_scan'").fetchone()
            count = c.execute('SELECT COUNT(*) FROM files').fetchone()[0]
            evidence = c.execute('SELECT COUNT(*) FROM evidence').fetchone()[0]
        return {'job': dict(self.job), 'last_scan': last[0] if last else None, 'db_path': str(self.db_path), 'logical_rows': len(rows), 'file_records': count, 'evidence_records': evidence, 'ready': sum(r['eligible'] for r in rows), 'in_transfer':sum(r['cloud_state'] in {'queued','uploading','paused','client_completed'} for r in rows), 'cloud_verified': sum(r['cloud_state']=='cloud_verified' for r in rows), 'local_rows':sum(any(not remote(l['path']) and l['availability']=='present' for l in r['locations']+[x for o in r['outputs'] for x in o['locations']]) for r in rows), 'roots': [{'path': str(r), 'mounted': bool(self.mounted(str(r)))} for r in self.roots]}

    def prepare(self):
        grouped = {}
        seen = set()
        with self.connect() as c:
            rows = c.execute("SELECT v.*,l.size,l.mtime_ns,f.sha256 FROM validation v JOIN effective_locations l ON l.file_id=v.file_id AND l.path=v.path JOIN files f ON f.id=v.file_id WHERE v.state='hash_verified' AND l.availability='present' AND l.path NOT LIKE 'windows-desktop:%' AND l.path NOT LIKE 'qingsave:%' AND NOT EXISTS (SELECT 1 FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id WHERE i.file_id=v.file_id AND g.state='cloud_verified') ORDER BY v.path").fetchall()
        with self.connect() as c:
            proven_metadata=set()
            for g in c.execute("SELECT g.path,e.payload FROM cloud_groups g JOIN evidence e ON e.id=g.evidence_id WHERE g.state='cloud_verified'"):
                for item in json.loads(g['payload']).get('items',[]):
                    if item.get('sha256'):
                        proven_metadata.add((g['path'],item['name'],item['sha256']))
        for r in rows:
            with self.connect() as c:
                previous=[dict(x) for x in c.execute('SELECT g.state,g.checked_at FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id WHERE i.file_id=?',(r['file_id'],))]
            if cloud_status(previous) in {'cloud_verified','queued','uploading','paused','client_completed'}:
                continue
            if r['file_id'] in seen:
                continue
            p = Path(r['path'])
            if not self.mounted(self.volume(p) or '') or not p.is_file():
                continue
            st = p.stat()
            if (st.st_size, st.st_mtime_ns) != (r['checked_size'], r['checked_mtime']):
                continue
            seen.add(r['file_id'])
            stamp = re.match(r'^(20\d{2})(\d{2})\d{2}', p.name)
            if not stamp:
                continue
            parent = '隐藏空间/视频/' + stamp[1] + '.' + stamp[2]
            grouped.setdefault((parent,p.parent.name), []).append({'kind':'video','local_path': str(p), 'name': p.name, 'size': st.st_size, 'mtime_ns': st.st_mtime_ns, 'sha256': r['sha256']})
            sidecar=Path(str(p)+'.dji.json')
            record=load(sidecar)
            if sidecar.is_file() and isinstance(record,dict) and record.get('verified') is True and record.get('output_sha256')==r['sha256']:
                side_state=sidecar.stat()
                side_hash=digest(sidecar)
                if (parent+'/'+p.parent.name,sidecar.name,side_hash) not in proven_metadata:
                    grouped[(parent,p.parent.name)].append({'kind':'verification_record','local_path':str(sidecar),'name':sidecar.name,'size':side_state.st_size,'mtime_ns':side_state.st_mtime_ns,'sha256':side_hash})
                metadata=record.get('metadata_preservation')
                if metadata:
                    archive=p.parent/metadata['name'];source_metadata.verify(archive,metadata)
                    if (parent+'/'+p.parent.name,archive.name,metadata['sha256']) not in proven_metadata:
                        grouped[(parent,p.parent.name)].append({'kind':'source_metadata','local_path':str(archive),'name':archive.name,'size':archive.stat().st_size,'mtime_ns':archive.stat().st_mtime_ns,'sha256':metadata['sha256']})
        manifest = {'created_at': now(), 'state':'prepared', 'upload_started':False, 'deletion_allowed':False, 'groups':[{'cloud_parent': k[0], 'folder': k[1], 'files': v, 'file_count':len(v), 'bytes':sum(x['size'] for x in v)} for k,v in grouped.items()]}
        manifest['video_count'] = sum(x.get('kind')=='video' for g in manifest['groups'] for x in g['files'])
        manifest['file_count'] = sum(g['file_count'] for g in manifest['groups'])
        manifest['bytes'] = sum(g['bytes'] for g in manifest['groups'])
        if not manifest['video_count']:
            manifest['id']=hashlib.sha256(b'[]').hexdigest()[:24]
            return manifest
        # Repeated clicks on an unchanged set return the same immutable preparation batch.
        stable = json.dumps(manifest['groups'],ensure_ascii=False,sort_keys=True)
        bid = hashlib.sha256(stable.encode()).hexdigest()[:24]
        manifest['id'] = bid
        with self.connect() as c:
            existing = c.execute('SELECT manifest FROM upload_batches WHERE id=?',(bid,)).fetchone()
            if existing:
                return json.loads(existing[0])
            c.execute('INSERT INTO upload_batches VALUES(?,?,?,?,?)',(bid,now(),'按拍摄年月分组','prepared',json.dumps(manifest,ensure_ascii=False)))
        folder = self.data_dir/'upload-manifests';folder.mkdir(exist_ok=True)
        (folder/(bid+'.json')).write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding='utf-8')
        return manifest

    def folder_snapshots(self):
        """Current complete folder snapshots for human cloud-detail readback, not upload actions."""
        grouped={}
        with self.connect() as c:
            entries=c.execute("SELECT v.*,l.size,l.mtime_ns FROM validation v JOIN effective_locations l ON l.path=v.path AND l.file_id=v.file_id WHERE v.state='hash_verified' AND l.availability='present' AND l.path NOT LIKE 'windows-desktop:%' AND l.path NOT LIKE 'qingsave:%' ORDER BY v.path").fetchall()
        for r in entries:
            p=Path(r['path'])
            if not self.mounted(self.volume(p) or ''):
                continue
            try:
                st=p.stat()
            except OSError:
                continue
            if (st.st_size,st.st_mtime_ns)!=(r['checked_size'],r['checked_mtime']):
                continue
            stamp=re.match(r'^(20\d{2})(\d{2})\d{2}',p.name)
            if not stamp:
                continue
            key=str(p.parent);g=grouped.setdefault(key,{'folder':key,'cloud_path':'隐藏空间/视频/'+stamp[1]+'.'+stamp[2]+'/'+p.parent.name,'files':[],'video_count':0})
            g['files'].append({'local_path':str(p),'kind':'video','name':p.name,'size':st.st_size,'sha256':r['expected_sha']});g['video_count']+=1
            record=Path(str(p)+'.dji.json')
            if record.is_file():
                g['files'].append({'local_path':str(record),'kind':'verification_record','name':record.name,'size':record.stat().st_size,'sha256':digest(record)})
                m=load(record,{}).get('metadata_preservation')
                if m:
                    archive=p.parent/m['name'];source_metadata.verify(archive,m)
                    g['files'].append({'local_path':str(archive),'kind':'source_metadata','name':archive.name,'size':archive.stat().st_size,'sha256':m['sha256']})
        result=[]
        for g in grouped.values():
            g['file_count']=len(g['files']);g['bytes']=sum(f['size'] for f in g['files']);result.append(g)
        return result

    def record_folder(self, folder, state, observed_count=None, observed_bytes=None, note=''):
        group=next((g for g in self.folder_snapshots() if g['folder']==folder),None)
        if group is None:
            raise ValueError('目录未连接、已变化或尚未通过压缩内容校验，请重新扫描')
        if state not in {'client_completed','cloud_verified','paused','failed','cancelled'}:
            raise ValueError('请选择记录状态')
        if not isinstance(note,str) or not note.strip() or len(note)>1000:
            raise ValueError('请填写核对来源或客户端观察说明（最多1000字）')
        gid=self.register_cloud(group['cloud_path'],group['files'],state,'user_ui_entry: '+note.strip(),observed_count,observed_bytes)
        self.backup()
        return {'id':gid,'state':state,'manual_entry':True,'note':'仅记录本人提供的观察；没有联网读取或控制百度客户端，没有删除文件'}

    def backup(self):
        """Use SQLite backup API, never copy a live WAL database as ordinary files."""
        root=next((r for r in reversed(self.roots) if self.mounted(str(r))),None)
        if root is None:
            return None
        from catalog_sync import atomic, backup, read, safe
        folder=safe(root/'.qingsave'/'upload-management',root)
        folder.mkdir(parents=True,exist_ok=True)
        target=folder/'upload-management.sqlite3'
        backup(self,target)
        rules=self.data_dir/'timeline-rules.json'
        if rules.is_file():
            atomic(folder/'timeline-rules.json',read(rules,4<<20))
        return str(target)

    def record_batch_event(self, batch_id, state, reference, observation):
        if state not in {'queued','uploading','client_completed'}:
            raise ValueError('云端已核对必须逐批使用数量与精确字节匹配的独立收据')
        with self.connect() as c:
            row=c.execute('SELECT manifest FROM upload_batches WHERE id=?',(batch_id,)).fetchone()
            if row is None:
                raise ValueError('未知上传批次')
            if any(remote(i.get('local_path','')) or remote(i.get('original_path','')) for g in json.loads(row[0])['groups'] for i in g['files']):
                raise ValueError('远端批次不能在本机登记上传')
            eid=self.evidence(c,'client_upload_observation',reference,observation)
            c.execute('INSERT INTO upload_events(batch_id,state,at,evidence_id) VALUES(?,?,?,?)',(batch_id,state,now(),eid))
            c.execute('UPDATE upload_batches SET state=? WHERE id=?',(state,batch_id))
        manifest=json.loads(row[0])
        for group in manifest['groups']:
            self.register_cloud(group['cloud_parent']+'/'+group['folder'],group['files'],state,reference)
        self.backup()

    def export(self, query='', status=''):
        out = io.StringIO(newline='');w = csv.writer(out)
        w.writerow(['记录ID','原相机文件名','原片曾用路径','原片当前位置状态','压缩文件路径','压缩校验','云端状态','云端路径','云端核对时间','录制开始_相机钟面','时长秒','录制结束_相机钟面','涵盖时间段_相机钟面','时区依据','相机型号','型号识别依据','拍摄地建议','当地开始','当地结束','当地时区','当地时间依据','时间线状态','缺失原因','说明'])
        for r in self.rows(query,status):
            w.writerow([r['id'],r['camera_name'] or '', '\n'.join(l['path'] for l in r['locations']), '\n'.join(l['availability'] for l in r['locations']), '\n'.join(l['path'] for o in r['outputs'] for l in o['locations']), '\n'.join(v['state'] for o in r['outputs'] for v in o['validation']),r['cloud_state'],'\n'.join(g['path'] for o in r['outputs'] for g in o['cloud']),'\n'.join(g['checked_at'] for o in r['outputs'] for g in o['cloud']),r['timeline']['start_camera'] or '',r['timeline']['duration_seconds'] if r['timeline']['duration_seconds'] is not None else '',r['timeline']['end_camera'] or '',r['timeline']['range_camera'] or '',r['timeline']['clock_note'],r['timeline'].get('camera_model') or '',r['timeline'].get('camera_model_source') or '',r['timeline'].get('local_place') or '',r['timeline'].get('local_start') or '',r['timeline'].get('local_end') or '',r['timeline'].get('local_timezone') or '',r['timeline'].get('local_confidence') or '',r['timeline']['status'],r['timeline'].get('missing_reason') or '','cloud_verified仅代表该批次数量及字节匹配；不代表云端哈希核验'])
        # Formula injection protection for user-supplied names when opened in spreadsheet software.
        parsed = list(csv.reader(io.StringIO(out.getvalue())))
        safe = io.StringIO(newline='');writer=csv.writer(safe)
        writer.writerows([["'"+cell if cell.startswith(('=','+','-','@','\t','\r')) else cell for cell in row] for row in parsed])
        return '\ufeff'+safe.getvalue()

    def export_catalog(self, local=False):
        """Flat one-file-per-row export, independent from the recording-pair UI."""
        with self.connect() as c:
            rows=[dict(r) for r in c.execute('SELECT * FROM catalog_files'+(' WHERE observed_present_copy_count>0' if local else '')+' ORDER BY filename_recorded_time DESC')]
        out=io.StringIO(newline='');w=csv.writer(out)
        if rows:
            w.writerow(rows[0].keys())
            for row in rows:
                cells=['' if value is None else str(value) for value in row.values()]
                w.writerow(["'"+cell if cell.startswith(('=','+','-','@','\t','\r')) else cell for cell in cells])
        return '\ufeff'+out.getvalue()


def sync_mac_mount():
    import applog

    roots = tuple(Path('/Volumes') / name for name in ('Data', 'Weihao'))
    ledger = Ledger(applog.DATA_DIR, roots)
    indexed, errors = ledger.sync_attached_compressions()
    from catalog_sync import sync_all
    sync_all(ledger)
    applog.write('时间线', f'接盘自动核对：新增或更新 {indexed} 组原片与压缩版')
    for error in errors:
        applog.write('时间线', error)


if __name__ == '__main__' and sys.platform == 'darwin':
    sync_mac_mount()
