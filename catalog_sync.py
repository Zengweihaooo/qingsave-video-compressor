"""QingSave exchange v1. Only catalogue observations and optional rules travel.

Files join by role/hash, then live id or redirects, then scoped path and size.
Redirects point at local live ids. Evidence (including original JSON), links,
cloud members, probes/streams/tags, archive observations and removals are a
union by primary key. Events use batch/state/time/evidence, never row numbers.
Batch state follows the latest event. Inventory and locations use observation
time. Verified cloud groups and hash checks outrank weaker states. Timelines
prefer duration and zone evidence, then time. Settings, dictionary and sync
receipts are local. Volume markers identify a shared relative path for display,
never authorize filesystem access. Received paths are always inert.
"""
import argparse
from contextlib import closing, contextmanager
import datetime as dt
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid

from upload_manager import Ledger, SCHEMA, media_catalog, merge_observation, now, rank, remote

ID = re.compile('[0-9a-f]{32}')
LIMIT = 1 << 30
CAT = 'catalog.sqlite3.gz'
META = 'meta.json'
RULES = 'timeline-rules.json'
PLATFORM = {'darwin':'macos', 'win32':'windows'}.get(sys.platform, 'linux')
TABLES = ('evidence','links','locations','validation','cloud_groups','cloud_items',
          'cloud_inventory','upload_batches','upload_events','timeline','media_probes',
          'media_streams','media_tags','metadata_archives','local_removals','location_volumes')


def is_link(info):
    if stat.S_ISLNK(info.st_mode):
        return True
    tag = getattr(info, 'st_reparse_tag', None)
    if tag is None:
        return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
    # Windows symlinks and junctions. Cloud placeholders are not links.
    return tag in (0xA000000C, 0xA0000003)


def safe(path, root=None):
    """Check descendants of a configured root or a previously checked parent."""
    path = Path(path)
    root = path.parent if root is None else Path(root)
    parts = path.relative_to(root).parts
    if '..' in parts:
        raise ValueError('路径越界')
    current = root.resolve()
    for name in parts:
        current /= name
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if is_link(info):
            raise ValueError('不支持链接')
    return current


def device_folder(folder):
    folder = safe(folder)
    for name in (META, CAT, RULES):
        safe(folder/name)
    return folder


def read(path, limit=65536):
    path = safe(path)
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError('文件类型错误')
    with path.open('rb') as f:
        data = f.read(limit+1)
    if len(data)>limit:
        raise ValueError('文件过大')
    return data


@contextmanager
def temporary(folder):
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        p = Path(f.name)
    try:
        yield p
    finally:
        p.unlink(missing_ok=True)


def atomic(path, data):
    path = safe(path)
    with temporary(path.parent) as p:
        with p.open('wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        p.replace(path)


def save(path, obj):
    atomic(path,json.dumps(obj,ensure_ascii=False).encode())


def identity(ledger):
    p = ledger.data_dir/'catalog-device.json'
    if not p.exists():
        save(p,dict(device_id=uuid.uuid4().hex,generation=0))
    dev = json.loads(read(p))
    if not ID.fullmatch(dev['device_id']):
        raise ValueError('设备标识无效')
    return dev


def options(ledger):
    p = ledger.data_dir/'preferences.json'
    prefs = json.loads(read(p)) if p.exists() else {}
    return {'device_name':'轻存 '+PLATFORM, 'automatic':True, 'folders':[], **prefs.get('catalog_sync',{})}


def check(c):
    if c.execute('PRAGMA quick_check').fetchone()[0]!='ok' or c.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('目录校验失败')


def snapshot(ledger, path):
    connection=ledger.connect()
    source=closing(connection) if isinstance(connection,sqlite3.Connection) else connection
    with source as src, closing(sqlite3.connect(path)) as dest:
        src.backup(dest,pages=256)
        dest.execute('PRAGMA journal_mode=DELETE')
        check(dest)


def backup(ledger, target):
    with temporary(target.parent) as p:
        snapshot(ledger,p)
        if safe(target).exists():
            with temporary(target.parent) as prior:
                shutil.copyfile(target,prior)
                prior.replace(safe(target.with_suffix('.previous.sqlite3')))
        p.replace(target)


def before_merge(ledger):
    folder = safe(ledger.data_dir/'backups')
    folder.mkdir(exist_ok=True)
    with temporary(folder) as p:
        snapshot(ledger,p)
        p.replace(folder/f'pre-sync-{time.time_ns()}.sqlite3')
    for old in sorted(folder.glob('pre-sync-*.sqlite3'))[:-2]:
        safe(old).unlink()


def sha(path):
    h = hashlib.sha256()
    with safe(path).open('rb') as f:
        for chunk in iter(lambda:f.read(1024*1024),b''):
            h.update(chunk)
    return h.hexdigest()


def publish(ledger, exchange):
    dev = identity(ledger)
    folder = device_folder(Path(exchange)/dev['device_id'])
    folder.mkdir(parents=True,exist_ok=True)
    name = options(ledger)['device_name']
    rules = ledger.data_dir/RULES
    data = read(rules, 4<<20) if rules.exists() else None
    with temporary(ledger.data_dir) as db, temporary(folder) as zipped:
        with closing(ledger.connect()) as c:
            # Hash and back up the same read snapshot without taking a writer lock.
            c.execute('BEGIN')
            version = int(c.execute("SELECT value FROM settings WHERE key='catalog_schema_version'").fetchone()[0])
            count = c.execute('SELECT count(*) FROM files').fetchone()[0]
            # Peer receipts must not cause endless new generations.
            h = hashlib.sha256((name+PLATFORM+str(version)).encode())
            h.update(data or b'')
            for table in ('files','file_redirects',*TABLES):
                h.update(table.encode())
                for row in c.execute('SELECT * FROM '+table):
                    h.update(repr(tuple(row)).encode())
            key = hashlib.sha256(os.fsencode(folder)).hexdigest()
            state = dev.setdefault('published',{})
            try:
                old = metadata(folder)
                if (old['device_name']==name and old['platform']==PLATFORM and old['files']==count
                        and old['catalog_schema_version']==version and state.get(key)==[h.hexdigest(),old['generation'],old['sha256']]
                        and safe(folder/CAT).stat().st_size==old['bytes'] and sha(folder/CAT)==old['sha256']
                        and (read(folder/RULES,4<<20) if safe(folder/RULES).exists() else None)==data):
                    return 0
            except (OSError,ValueError,TypeError,KeyError):
                pass
            with closing(sqlite3.connect(db)) as dest:
                c.backup(dest,pages=256)
                dest.execute('PRAGMA journal_mode=DELETE')
                dest.execute("DELETE FROM settings WHERE key LIKE 'sync:%'")
                dest.commit()
                check(dest)
        if db.stat().st_size>=LIMIT:
            raise ValueError('目录过大')
        with db.open('rb') as src, gzip.open(zipped,'wb',compresslevel=3) as out:
            shutil.copyfileobj(src,out,1024*1024)
        dev['generation']+=1
        save(ledger.data_dir/'catalog-device.json',dev)
        meta = dict(format='qingsave-exchange',version=1,device_id=dev['device_id'],
                    device_name=name,platform=PLATFORM,generation=dev['generation'],published_at=now(),
                    catalog_schema_version=version,sha256=sha(zipped),bytes=zipped.stat().st_size,files=count)
        zipped.replace(safe(folder/CAT))
        if data is None:
            safe(folder/RULES).unlink(missing_ok=True)
        else:
            atomic(folder/RULES,data)
        save(folder/META,meta)
        state[key]=[h.hexdigest(),meta['generation'],meta['sha256']]
        save(ledger.data_dir/'catalog-device.json',dev)
        return 1


def metadata(folder):
    m = json.loads(read(folder/META))
    if (m['format']!='qingsave-exchange' or m['version']!=1 or m['device_id']!=folder.name
            or not ID.fullmatch(folder.name) or m['platform'] not in ('windows','linux','macos')
            or not isinstance(m['device_name'],str) or len(m['device_name'])>128
            or any(type(m[k]) is not int or m[k]<0 for k in ('generation','bytes','files','catalog_schema_version'))
            or not re.fullmatch('[a-f0-9]{64}',m['sha256'])
            or not m['published_at'].endswith('+00:00') or not dt.datetime.fromisoformat(m['published_at'])):
        raise ValueError('交换信息错误')
    return m


@contextmanager
def incoming(folder,m,base):
    # Never open an exchange SQLite database in place or run its schema scripts.
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        db = Path(tmp)/'upload-management.sqlite3'
        gz = Path(tmp)/CAT
        path = safe(folder/CAT)
        s = path.stat()
        if not stat.S_ISREG(s.st_mode) or s.st_size!=m['bytes'] or s.st_size>LIMIT+1048576:
            raise ValueError('目录大小异常')
        with path.open('rb') as src, gz.open('wb') as out:
            shutil.copyfileobj(src,out,1024*1024)
        if sha(gz)!=m['sha256'] or gz.stat().st_size!=m['bytes']:
            raise ValueError('摘要不符')
        with gzip.open(gz,'rb') as src, db.open('wb') as out:
            while chunk:=src.read(min(1024*1024,LIMIT-out.tell())):
                if out.tell()+len(chunk)>=LIMIT:
                    raise ValueError('解压超限')
                out.write(chunk)
        with closing(sqlite3.connect(db)) as c:
            c.row_factory=sqlite3.Row
            c.execute('PRAGMA trusted_schema=OFF')
            if not db.stat().st_size:
                raise ValueError('空目录')
            required={'files','file_redirects','settings','catalog_dictionary',*TABLES}
            views={r[0].lower() for r in c.execute("SELECT name FROM sqlite_master WHERE type='view'")}
            if required & views or c.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' OR upper(sql) LIKE 'CREATE VIRTUAL%'").fetchone():
                raise ValueError('不支持的目录结构')
            check(c)
            if c.execute('SELECT count(*) FROM files').fetchone()[0]!=m['files']:
                raise ValueError('记录数不符')
            # Upgrade only the private copy, with schema trust still disabled.
            c.executescript(SCHEMA)
            columns={r[1] for r in c.execute('PRAGMA table_info(media_probes)')}
            if columns and 'measured_at' not in columns:
                c.execute('ALTER TABLE media_probes ADD COLUMN measured_at TEXT')
            if columns and 'measured_at_basis' not in columns:
                c.execute("ALTER TABLE media_probes ADD COLUMN measured_at_basis TEXT NOT NULL DEFAULT 'unknown_original_capture_time'")
            media_catalog.initialize(c)
            c.execute('PRAGMA query_only=ON')
            yield c


def scoped(path,m):
    if path is None or remote(path):
        return path
    return f"qingsave://{m['device_id']}/{m['platform']}/{path}"


def resolve(mapping,key):
    seen=set()
    while key in mapping:
        if key in seen:
            return None
        seen.add(key)
        key=mapping[key]
    return key


def identities(c,src,m):
    redirects=dict(c.execute('SELECT old_id,canonical_id FROM file_redirects'))
    other=dict(src.execute('SELECT old_id,canonical_id FROM file_redirects'))
    aliases={}
    for old in other:
        aliases.setdefault(resolve(other,old),[]).append(old)
    ids={}
    for row in src.execute('SELECT * FROM files ORDER BY id'):
        fid,role,digest,size,camera,recorded,first = tuple(row[k] for k in ('id','role','sha256','bytes','camera_name','recorded','first_seen'))
        if not isinstance(fid,str) or not fid or digest and not re.fullmatch('[a-fA-F0-9]{64}',digest):
            raise ValueError('文件标识错误')
        digest=digest.lower() if digest else None
        candidates=[fid,*sorted(aliases.get(fid,()))]
        matches={}
        if digest:
            matches={r['id']:r for r in c.execute(
                'SELECT * FROM files WHERE role=? AND sha256=? COLLATE NOCASE',(role,digest))}
        for key in candidates:
            live=c.execute('SELECT * FROM files WHERE id=? AND role=? AND (sha256 IS NULL OR ? IS NULL OR sha256=? COLLATE NOCASE)',
                           (resolve(redirects,key),role,digest,digest)).fetchone()
            if live:
                matches[live['id']]=live
                if not digest:
                    break
        if not matches:
            found=None
            for path,n in src.execute('SELECT path,coalesce(size,?) FROM locations WHERE file_id=? ORDER BY path',(size,fid)):
                marker=src.execute('SELECT volume_id,relative_path FROM location_volumes WHERE path=?',(path,)).fetchone()
                if marker:
                    found=c.execute('''SELECT f.* FROM files f JOIN locations l ON f.id=l.file_id
                        JOIN location_volumes v ON v.path=l.path WHERE v.volume_id=? AND v.relative_path=?
                        AND coalesce(l.size,f.bytes)=? AND f.role=? AND (f.sha256 IS NULL OR ? IS NULL OR f.sha256=? COLLATE NOCASE)
                        ORDER BY f.id LIMIT 1''',(*marker,n,role,digest,digest)).fetchone()
                    if found:
                        break
                found=c.execute('''SELECT f.* FROM files f JOIN locations l ON f.id=l.file_id
                    WHERE l.path=? AND coalesce(l.size,f.bytes)=? AND f.role=?
                    AND (f.sha256 IS NULL OR ? IS NULL OR f.sha256=? COLLATE NOCASE) ORDER BY f.id LIMIT 1''',
                    (scoped(path,m),n,role,digest,digest)).fetchone()
                if found:
                    break
            if found:
                matches[found['id']]=found
        # Include the incoming live id in the election even on a fresh peer.
        # An occupied, incompatible id must never displace a local record.
        # Older catalogues could choose opposite winners. Allow a smaller
        # incoming id to become live again only within its compatible group.
        if fid in redirects and resolve(redirects,fid) in matches and fid < min(matches):
            c.execute('DELETE FROM file_redirects WHERE old_id=?',(fid,))
            del redirects[fid]
        occupied=fid in redirects or c.execute('SELECT 1 FROM files WHERE id=?',(fid,)).fetchone()
        if not occupied and (not matches or fid < min(matches)):
            target=fid
        elif matches:
            target=min(matches)
        else:
            target=hashlib.sha256(repr((fid,role,digest)).encode()).hexdigest()[:32]
        if target in matches:
            Ledger.merge_fields(c,matches[target],row)
        else:
            c.execute('INSERT INTO files VALUES(?,?,?,?,?,?,?)',(target,role,digest,size,camera,recorded,first))
        for duplicate in sorted(matches.keys()-{target}):
            Ledger.merge_identity(c,duplicate,target)
            redirects[duplicate]=target
        ids[fid]=target
        for key in candidates:
            if key!=target and key not in redirects and not c.execute('SELECT 1 FROM files WHERE id=?',(key,)).fetchone():
                c.execute('INSERT INTO file_redirects VALUES(?,?,?)',(key,target,now()))
                redirects[key]=target
    for old in other:
        if resolve(other,old) in ids:
            ids.setdefault(old,ids[resolve(other,old)])
    # A later row can retire an earlier target in the same snapshot.
    return {key:resolve(redirects,value) for key,value in ids.items()}


def combine(c,src,m,own):
    ids=identities(c,src,m)
    for table in TABLES:
        info=c.execute('PRAGMA table_info('+table+')').fetchall()
        cols=[r['name'] for r in info]
        pk=[r['name'] for r in info if r['pk']]
        if table=='upload_events':
            cols.remove('id')
            pk=cols
        names=','.join(cols)
        insert=f"INSERT INTO {table}({names}) VALUES({','.join('?' for _ in cols)})"
        mutable=table in ('locations','timeline','validation','cloud_inventory','cloud_groups','metadata_archives','local_removals','location_volumes')
        for raw in src.execute(f'SELECT {names} FROM {table}'):
            r=dict(raw)
            for k in ('file_id','source_id','output_id'):
                if k in r:
                    r[k]=ids[r[k]]
            if table in ('locations','validation','local_removals','location_volumes','metadata_archives'):
                if not r['path']:
                    raise ValueError('空路径')
                r['path']=scoped(r['path'],m)
                if r['path'].startswith('qingsave://'+own+'/'):
                    continue  # never import a peer's claims as our own local paths
                if table=='locations':
                    r['volume']=scoped(r['volume'],m)
            if table=='location_volumes' and not ID.fullmatch(r['volume_id']):
                raise ValueError('卷标识错误')
            if table=='media_probes':
                r['source_path']=scoped(r['source_path'],m)
            if table=='cloud_groups' and r['state']=='cloud_verified':
                if (r['expected_count'] is None or r['expected_bytes'] is None or
                    (r['expected_count'],r['expected_bytes'])!=(r['observed_count'],r['observed_bytes'])):
                    raise ValueError('云端证据不完整')
            if table=='evidence':
                payload=json.loads(r['payload'])
                if r['kind'] in ('compression_record','cloud_observation','recording_timeline') and not isinstance(payload,dict):
                    raise ValueError('证据格式错误')
            if table=='upload_batches':
                manifest=json.loads(r['manifest'])
                for group in manifest.get('groups',[]):
                    for item in group['files']:
                        for k in ('local_path','original_path'):
                            if k in item:
                                item[k]=scoped(item[k],m)
                r['manifest']=json.dumps(manifest,ensure_ascii=False)
            if table=='timeline':
                rank(table,r)
            if table=='locations' and not isinstance(r['name'],str):
                raise ValueError('文件名错误')
            if mutable or table=='upload_events':
                merge_observation(c,table,r,pk)
            else:
                c.execute(insert+' ON CONFLICT DO NOTHING',tuple(r.values()))
    c.execute('''UPDATE upload_batches SET state=(SELECT state FROM upload_events
        WHERE batch_id=upload_batches.id ORDER BY julianday(at) DESC,state DESC,evidence_id DESC LIMIT 1)
        WHERE EXISTS(SELECT 1 FROM upload_events WHERE batch_id=upload_batches.id)''')
    if c.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('目录关联异常')


def receipt(c,key):
    row=c.execute('SELECT value FROM settings WHERE key=?',(key,)).fetchone()
    return json.loads(row[0]) if row else {}


def merge(ledger,exchange):
    own=identity(ledger)['device_id']
    result={'merged':0,'skipped':0,'errors':0}
    root=Path(exchange).resolve()
    if not root.exists():
        return result
    for folder in sorted(root.iterdir()):
        if folder.name==own or folder.name.startswith('._') or folder.name in ('.DS_Store','Thumbs.db','desktop.ini'):
            continue
        key='sync:'+folder.name
        m=None
        try:
            if not ID.fullmatch(folder.name):
                raise ValueError('设备目录名错误')
            folder=device_folder(folder)
            m=metadata(folder)
            with closing(ledger.connect()) as c:
                prior=receipt(c,key)
                if prior.get('generation',-1)>=m['generation'] and prior.get('state')=='已同步':
                    result['skipped']+=1
                    continue
                with incoming(folder,m,ledger.data_dir) as src:
                    with c:
                        c.execute('BEGIN IMMEDIATE')
                        if not c.execute("SELECT 1 FROM settings WHERE key='sync:initialized'").fetchone():
                            before_merge(ledger)
                        if receipt(c,key).get('generation',-1)>=m['generation']:
                            prior['state']='已同步'
                            c.execute('UPDATE settings SET value=? WHERE key=?',(json.dumps(prior),key))
                            result['skipped']+=1
                            continue
                        combine(c,src,m,own)
                        c.execute("INSERT OR IGNORE INTO settings VALUES('sync:initialized','1')")
                        c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',
                                  (key,json.dumps(dict(m,merged_at=now(),state='已同步'))))
                    result['merged']+=1
        except Exception:
            result['errors']+=1
            if ID.fullmatch(folder.name):
                with closing(ledger.connect()) as c,c:
                    info=receipt(c,key)
                    if m:
                        info.setdefault('device_name',m['device_name'])
                    info.update(state='同步失败，保留上次记录')
                    c.execute('INSERT OR REPLACE INTO settings VALUES(?,?)',(key,json.dumps(info)))
    return result


def catalog_health(ledger, names=False):
    """Read SQL observations only. Do not initialize a Ledger or stat media."""
    path=safe(getattr(ledger,'db_path',ledger))
    with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True)) as c:
        c.execute('PRAGMA query_only=ON')
        c.execute('PRAGMA trusted_schema=OFF')
        c.execute('BEGIN')
        try:
            if c.execute('PRAGMA integrity_check').fetchone()[0]!='ok':
                return {'integrity':False,'foreign_keys':None,'devices':[]}
        except sqlite3.DatabaseError:
            return {'integrity':False,'foreign_keys':None,'devices':[]}
        result={'integrity':True,'foreign_keys':sum(1 for _ in c.execute('PRAGMA foreign_key_check')),
                'devices':[], 'months':{}}
        for key,value in c.execute("SELECT key,value FROM settings WHERE key LIKE 'sync:%'"):
            if ID.fullmatch(key[5:]):
                d=json.loads(value)
                result['devices'].append(dict(device_id=key[5:],name=(d.get('device_name') or '').strip() or '未知设备',last_sync=d.get('merged_at'),state=d['state']))
        # Also works on read-only backups predating the effective_locations view.
        locations = media_catalog.EFFECTIVE_LOCATIONS
        present={r[0] for r in c.execute(f"SELECT file_id FROM ({locations}) WHERE availability='present'")}
        uploads=set()
        for fid,verified in c.execute("""SELECT i.file_id,g.state='cloud_verified' AND
            g.expected_count=g.observed_count AND g.expected_bytes=g.observed_bytes
            FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id JOIN evidence e ON e.id=g.evidence_id"""):
            uploads.add(fid)
            if verified:
                present.add(fid)
        outputs={}
        sources=set()
        for a,b in c.execute("SELECT source_id,output_id FROM links JOIN files ON output_id=id WHERE role='compressed'"):
            outputs.setdefault(a,set()).add(b)
            sources.add(b)
        issues={k:[] for k in ('with_output','without_output','unconfirmed','missing_duration','missing_zone','without_source')}
        durations={r[0] for r in c.execute('SELECT file_id FROM media_probes WHERE duration_seconds>0')} if c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_probes'").fetchone() else set()
        for fid,role,date,name,payload in c.execute("""SELECT id,role,recorded,
            coalesce(camera_name,(SELECT name FROM locations WHERE file_id=f.id LIMIT 1),id),payload
            FROM files f LEFT JOIN timeline t ON t.file_id=f.id"""):
            t=json.loads(payload or '{}')
            if fid in uploads and fid not in present:
                issues['unconfirmed'].append(name)
            if role=='compressed' and fid not in sources:
                issues['without_source'].append(name)
            if role!='original':
                continue
            if not t.get('duration_seconds') and fid not in durations:
                issues['missing_duration'].append(name)
            if not t.get('timezone'):
                issues['missing_zone'].append(name)
            if fid not in present and not outputs.get(fid,set()).intersection(present):
                k='with_output' if fid in outputs else 'without_output'
                issues[k].append(name)
                month=(date or t.get('start_camera') or '').replace('-','')[:6] or 'unknown'
                bucket=result['months'].setdefault(month,dict(with_output=0,without_output=0))
                bucket[k]+=1
        result.update({k:len(v) for k,v in issues.items()})
        if names:
            result['names']=issues
        return result


def sftp_args(config):
    alias=config['host']
    folder=config['folder']
    key=config['identity']
    if (not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]*',alias)
            or not re.fullmatch(r'[\w./][\w./-]*',folder) or '..' in folder.split('/')
            or not re.fullmatch(r'[\w/\\][\w .:/\\-]*',key) or not Path(key).is_absolute()):
        raise ValueError('请检查别名、远端目录和密钥绝对路径')
    return ['sftp','-q','-b','-','-oBatchMode=yes','-oStrictHostKeyChecking=yes',
            '-oConnectTimeout=10','-oServerAliveInterval=10','-oServerAliveCountMax=2',
            '-i',key,alias]


def sftp_timeout(size):
    # Allow 10 KiB/s plus connection and filesystem overhead.
    return min(4*3600, 60 + (size+10239)//10240)


def sftp_sync(ledger,config,result):
    args=sftp_args(config)
    cache=safe(ledger.data_dir/'catalog-cache'/hashlib.sha256(repr(args+[config['folder']]).encode()).hexdigest(),ledger.data_dir)
    cache.mkdir(parents=True,exist_ok=True)
    own=identity(ledger)['device_id']

    def run(commands,cwd=cache,size=0):
        batch='cd '+config['folder']+'\n'+'\n'.join(commands)+'\n'
        r=subprocess.run(args,input=batch.encode(),cwd=cwd,stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL,timeout=sftp_timeout(size),
                         creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        if r.returncode:
            raise OSError('SFTP 失败')
        return r.stdout.decode('utf8','replace').splitlines()

    def listing(directory=None):
        commands=['cd '+directory] if directory else []
        entries={}
        for line in run(commands+['ls -lan']):
            # Preserve the entire name so a suffix cannot match a cleanup pattern.
            fields=line.split(None,8)
            if len(fields)==9 and fields[4].isdecimal():
                entries[fields[8]]=(fields[0][0],int(fields[4]))
        return entries

    directories={name for name,(kind,_) in listing().items() if kind=='d'}
    for peer in sorted(directories-{own}):
        if not ID.fullmatch(peer):
            continue
        try:
            files={name:size for name,(kind,size) in listing(peer).items() if kind=='-'}
            if not {META,CAT}<=files.keys():
                raise ValueError('快照不完整')
            dest=device_folder(cache/peer)
            dest.mkdir(exist_ok=True)
            with tempfile.TemporaryDirectory(dir=ledger.data_dir) as d:
                tmp=Path(d)/peer
                tmp.mkdir()
                run([f'get {peer}/{META} {META}'],tmp)
                m=metadata(tmp)
                if safe(dest/META).exists() and read(dest/META)==read(tmp/META) and safe(dest/CAT).exists() and sha(dest/CAT)==m['sha256']:
                    continue
                size=m['bytes']
                if size>LIMIT+1048576:
                    raise ValueError('目录过大')
                part=safe(dest/(m['sha256']+'.part'))
                for old in dest.glob('*.part'):
                    if old!=part and re.fullmatch(r'[0-9a-f]{64}\.part',old.name):
                        safe(old).unlink()
                offset=part.stat().st_size if part.exists() else -1
                if offset!=size:
                    op='reget' if 0<offset<size else 'get'
                    run([f'{op} {peer}/{CAT} {part.name}'],dest,size)
                if part.stat().st_size!=size or sha(part)!=m['sha256']:
                    part.unlink()
                    raise ValueError('摘要不符')
                if RULES in files:
                    run([f'get {peer}/{RULES} {RULES}'],tmp,files[RULES])
                    (tmp/RULES).replace(safe(dest/RULES))
                else:
                    safe(dest/RULES).unlink(missing_ok=True)
                part.replace(safe(dest/CAT))
                (tmp/META).replace(safe(dest/META))
        except Exception:
            result['errors']+=1
    add(result,merge(ledger,cache))
    publish(ledger,cache)
    folder=cache/own
    pending=cache.parent/(cache.name+'.sent')
    if own in directories and pending.exists() and read(pending)==read(folder/META):
        return
    if own not in directories:
        run(['mkdir '+own])
    entries=listing(own)
    stale={name for name,(kind,_) in entries.items() if kind=='-' and
           re.fullmatch(r'(?:[0-9a-f]{32}|qingsave-[0-9a-f]{64})\.tmp',name)}
    commands=[]
    for n in (CAT,RULES,META):
        path=safe(folder/n)
        if not path.exists():
            if n==RULES and own in directories:
                commands.append(f'-rm {own}/{RULES}')
            continue
        digest=sha(path)
        size=path.stat().st_size
        name=f'qingsave-{digest}.tmp'
        tmp=own+'/'+name
        stale.discard(name)
        kind,offset=entries.get(name,('-',-1))
        if kind!='-':
            raise ValueError('临时文件类型异常')
        if 0<offset<=size:
            if offset<size:
                run([f'reput {n} {tmp}'],folder,size)
            # SFTP has no portable checksum command. Check the old prefix
            # before promoting a resumed or already full partial.
            with tempfile.TemporaryDirectory(dir=ledger.data_dir) as d:
                run([f'get {tmp} check'],d,size)
                if sha(Path(d)/'check')!=digest:
                    run([f'put {n} {tmp}'],folder,size)
        else:
            run([f'put {n} {tmp}'],folder,size)
        commands.append(f'rename {tmp} {own}/{n}')
    run(commands,folder)
    atomic(pending,read(folder/META))
    result['published']+=1
    if stale:
        run([f'-rm {own}/{name}' for name in sorted(stale)])


def add(result,counts):
    for k,n in counts.items():
        result[k]+=n


@contextmanager
def exclusive(ledger):
    # Kernel locks are released on exit/crash, even if the file remains.
    with safe(ledger.data_dir/'catalog-sync.lock').open('a+b') as f:
        f.seek(0)
        try:
            if os.name=='nt':
                import msvcrt
                msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
            else:
                import fcntl
                fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            yield False
        else:
            yield True


def roots(ledger):
    candidates=set(ledger.roots)
    if sys.platform=='darwin':
        try:
            candidates.update(Path('/Volumes').iterdir())
        except OSError:
            pass
    elif sys.platform=='win32':
        import ctypes
        candidates.update(Path(chr(i)+':/') for i in range(65,91)
                          if ctypes.windll.kernel32.GetDriveTypeW(chr(i)+':\\')==3)
    elif sys.platform.startswith('linux'):
        try:
            for line in Path('/proc/self/mountinfo').read_text().splitlines():
                mount=line.split()[4].replace(r'\040',' ')
                if mount.startswith(('/media/','/run/media/','/mnt/')) and ' /dev/' in line:
                    candidates.add(Path(mount))
        except OSError:
            pass
    for root in candidates:
        try:
            if ledger.mounted(str(root)) and safe(root/'.qingsave').is_dir():
                yield root
        except (OSError,ValueError):
            continue


def mark_volume(ledger,root):
    marker=safe(root/'.qingsave'/'volume-id',root)
    try:
        with marker.open('x') as out:
            out.write(uuid.uuid4().hex)
    except FileExistsError:
        pass
    vid=read(marker).decode()
    if not ID.fullmatch(vid):
        raise ValueError('卷标识错误')
    with closing(ledger.connect()) as c,c:
        candidates=c.execute("""SELECT DISTINCT l.path,l.size,l.mtime_ns FROM effective_locations l
            LEFT JOIN location_volumes v ON l.path=v.path
            WHERE l.availability='present' AND l.volume=? AND v.path IS NULL""",(str(root),))
        matches=[]
        for path,size,mtime in candidates:
            if remote(path) or not Path(path).is_relative_to(root) or '..' in Path(path).parts:
                continue
            try:
                current=safe(path,root).stat()
            except (OSError,ValueError):
                continue
            if (size,mtime)==(current.st_size,current.st_mtime_ns):
                matches.append((path,vid,Path(path).relative_to(root).as_posix()))
        if matches:
            c.executemany('INSERT OR IGNORE INTO location_volumes VALUES(?,?,?)',matches)


def index_imports(ledger):
    """Tail the local import journal, including imports made while the app was closed."""
    log=ledger.data_dir/'sd-imports.jsonl'
    if not log.is_file():
        return
    with log.open('rb') as f, closing(ledger.connect()) as c,c:
        old=receipt(c,'sync:imports')
        offset=old.get('offset',0)
        if offset<=log.stat().st_size:
            f.seek(offset)
        while line:=f.readline():
            if not line.endswith(b'\n'):
                f.seek(-len(line),1)
                break
            try:
                rec=json.loads(line)
                path=rec['dest']
                stamp=rec['verified_at']
                camera=Path(rec['relative']).name
            except (TypeError,KeyError,ValueError):
                continue
            fid=ledger.file(c,path,'original',rec.get('sha256'),rec.get('size'),camera)
            ledger.evidence(c,'camera_import',str(log),rec)
            c.execute("""UPDATE locations SET availability='present',size=?,mtime_ns=?,last_checked=?
                WHERE file_id=? AND path=? AND last_checked IS NULL""",(rec.get('size'),rec.get('mtime_ns'),stamp,fid,path))
            if not c.execute('SELECT 1 FROM timeline WHERE file_id=?',(fid,)).fetchone():
                ledger.save_timeline(fid,Path(path).name,connection=c)
        if f.tell()!=offset:
            c.execute("INSERT OR REPLACE INTO settings VALUES('sync:imports',?)",(json.dumps(dict(offset=f.tell())),))


def sync_all(ledger,exchange=None):
    counts=dict(merged=0,skipped=0,errors=0,published=0)
    with exclusive(ledger) as acquired:
        if not acquired:
            counts['skipped']=1
            return counts
        try:
            index_imports(ledger)
        except Exception:
            counts['errors']+=1
        opts=options(ledger) if exchange is None else dict(folders=[exchange])
        targets=[]
        for value in opts.get('folders',[]):
            try:
                targets.append(Path(value))
            except TypeError:
                counts['errors']+=1
        if opts.get('automatic'):
            for root in roots(ledger):
                try:
                    targets.append(safe(root/'.qingsave'/'exchange',root))
                    mark_volume(ledger,root)
                except Exception:
                    counts['errors']+=1
        ready=[]
        for target in targets:
            try:
                add(counts,merge(ledger,target))
                ready.append(target)
            except Exception:
                counts['errors']+=1
        for target in ready:
            try:
                counts['published']+=publish(ledger,target)
            except Exception:
                counts['errors']+=1
        if opts.get('sftp'):
            try:
                sftp_sync(ledger,opts['sftp'],counts)
            except Exception:
                counts['errors']+=1
        save(ledger.data_dir/'catalog-status.json',dict(counts,last_sync=now(),targets=len(targets)+bool(opts.get('sftp'))))
    return counts


REQUEST=threading.Event()
RUNNING=threading.Event()


def watch(get_ledger,busy):
    seen=None
    monitor=None
    changed=None
    deadline=0
    attached=set()
    while True:
        try:
            ledger=get_ledger()
            if monitor is None:
                monitor=ledger.connect()
            current=set(roots(ledger)) if options(ledger)['automatic'] else set()
            if current-attached:
                REQUEST.set()
            attached=current
            stamp=(monitor.execute('PRAGMA data_version').fetchone()[0],)+tuple(p.stat().st_mtime_ns if p.exists() else None for p in
                        (ledger.data_dir/'sd-imports.jsonl',ledger.data_dir/RULES))
            if stamp!=seen and changed is None:
                changed=time.monotonic()+60
            seen=stamp
            if (REQUEST.is_set() or time.monotonic()>=min(deadline,changed or deadline)) and not busy() and not ledger.job['running']:
                REQUEST.clear()
                RUNNING.set()
                deadline=time.monotonic()+900
                changed=None
                sync_all(ledger)
        except Exception:
            pass  # a disconnected drive must not terminate the monitor
        finally:
            RUNNING.clear()
        if REQUEST.is_set():
            time.sleep(5)
        else:
            REQUEST.wait(10)


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--data-dir',type=Path)
    parser.add_argument('--exchange',type=Path)
    parser.add_argument('--dry-run',action='store_true')
    args=parser.parse_args()
    if args.data_dir is None:
        import applog
        args.data_dir=applog.DATA_DIR
    if not args.dry_run:
        return sync_all(Ledger(args.data_dir),args.exchange)
    with tempfile.TemporaryDirectory() as d:
        path=args.data_dir/'upload-management.sqlite3'
        if path.exists():
            with closing(sqlite3.connect(path.absolute().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(Path(d)/path.name)) as dest:
                src.backup(dest)
        for n in ('catalog-device.json','preferences.json'):
            if (args.data_dir/n).exists():
                atomic(Path(d)/n,read(args.data_dir/n))
        ledger=Ledger(d)
        opts=options(ledger)
        targets=[args.exchange] if args.exchange else list(map(Path,opts['folders']))
        result=dict(merged=0,skipped=0,errors=0,published=0)
        if not args.exchange and opts['automatic']:
            for root in roots(ledger):
                try:
                    targets.append(safe(root/'.qingsave'/'exchange',root))
                except (OSError,ValueError):
                    result['errors']+=1
        for p in targets:
            add(result,merge(ledger,p))
        return result


if __name__=='__main__':
    try:
        report=main()
    except Exception:
        report={'errors':1}
    print(json.dumps(report))
    sys.exit(bool(report['errors']))
