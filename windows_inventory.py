"""Standalone, read-only Windows camera inventory. Only counts go to stdout."""
import argparse
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time

VIDEO = set('.mp4 .mov .osv .mkv .insv .360 .webm .avi .m4v .mts .m2ts .3gp .wmv .mpg .mpeg .ts .flv'.split())
SKIP = {'windows', 'program files', 'program files (x86)', 'programdata', 'appdata',
        'system volume information', '$recycle.bin', 'recycler', 'recovery', 'windowsapps',
        'perflogs', 'config.msi', '$windows.~bt', 'steamapps', 'node_modules', 'cache',
        'caches', 'temp', '.git', '.venv', '.qingsave', '.qingsave-osv-work', '.trashes'}
PLACES = {'mechanical_drive', 'windows_desktop', 'sd_card', 'unknown'}
CAMERA = re.compile(r'^(?:(?:DJI|CAM|OSV)_\d+|IMG_\d{4,}|(?:VID|PXL|MVIMG)_20\d{6}[_-]?\d{6}|20\d{6}_\d{6}$)', re.I)
QING = re.compile(r'^20\d{6}_\d{6}_(?:APPROX_)?(?:ORG|CMP)_\d+', re.I)
DATE_PREFIX = r'20\d{2}[-_.]?\d{2}[-_.]?\d{2}'
OBS_TAG = re.compile(r'^\[[^\]]+\]\s*[_-]?\s*' + DATE_PREFIX)
DJI_DATED = re.compile(
    r'^(?P<stamp>20\d{2}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_(?P<counter>\d{4})_'
    r'(?:(?:compressed|cmp)_)?(?:[（(][^()（）]+[）)]_?)?D_DJI(?:_(?:compressed|cmp))?$', re.I)
MIB = 1024**2
MIN_VIDEO_BYTES = 16 * 1024
# FILE_ATTRIBUTE_OFFLINE, RECALL_ON_OPEN and RECALL_ON_DATA_ACCESS.
CLOUD_ATTRIBUTES = 0x1000 | 0x40000 | 0x400000


def agent_work(rel):
    parts = rel.casefold().split('/')
    if len(parts) < 3 or parts[0] != 'users':
        return False
    if parts[2] == 'codexwork':
        return True
    start = 3 if parts[2].startswith('onedrive') else 2
    return parts[start:start+2] == ['documents', 'codex']


def utc():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def fixed_drives():
    import ctypes
    drives = (chr(65+n) + ':\\' for n in range(26))
    return [Path(d) for d in drives if ctypes.windll.kernel32.GetDriveTypeW(d) == 3]


def volume_info(root):
    import ctypes
    base = Path(root.anchor)
    if not re.fullmatch('[A-Za-z]:', root.drive) or ctypes.windll.kernel32.GetDriveTypeW(str(base)) not in (2,3):
        raise ValueError('local drives only')
    label, fs = ctypes.create_unicode_buffer(261), ctypes.create_unicode_buffer(261)
    serial = ctypes.c_uint32()
    ok = ctypes.windll.kernel32.GetVolumeInformationW(str(base), label, 261,
          ctypes.byref(serial), None, None, fs, 261)
    kind = 'unknown'
    if ok:
        script = """
        $ErrorActionPreference='Stop'
        $d=Get-Partition -DriveLetter $env:QS_LETTER | Get-Disk
        if ($d.UniqueId) {
          $p=@(Get-PhysicalDisk | Where-Object { $_.UniqueId -eq $d.UniqueId })
          if ($p.Count -eq 1) { $p[0].MediaType.ToString() }
        }"""
        try:
            result = subprocess.run(['powershell.exe','-NoProfile','-NonInteractive','-Command',script],
                env=dict(os.environ, QS_LETTER=root.drive[0]), capture_output=True, timeout=15)
            if result.returncode == 0 and result.stdout.strip() in (b'HDD', b'SSD'):
                kind = result.stdout.strip().decode()
        except (OSError, subprocess.TimeoutExpired):
            pass
    return base, dict(serial=f'{serial.value:08X}' if ok and serial.value else 'unknown',
                      label=label.value or 'unknown', filesystem=fs.value or 'unknown', disk_type=kind)


def classify(path, probe):
    if (path.suffix.lower() in ('.mkv', '.mp4') and path.stem.lower().endswith('_obs')) or OBS_TAG.match(path.stem):
        return 'obs'
    if CAMERA.match(path.stem) or QING.match(path.stem) or DJI_DATED.match(path.stem):
        return 'recording'
    for section in [probe.get('format', {}), *probe.get('streams', [])]:
        for key, value in section.get('tags', {}).items():
            if key.lower().split('.')[-1] in ('make','model','camera_make','camera_model') and str(value).strip():
                return 'recording'
    return 'other'


def fingerprint(path, size):
    # Same offsets and size prefix as library.sample_hash, without app dependencies.
    h = hashlib.sha256(str(size).encode())
    with path.open('rb') as f:
        for start in sorted({0, max(0, size//2-MIB//2), max(0, size-MIB)}):
            f.seek(start)
            h.update(f.read(MIB))
    return h.hexdigest()


def measure(path, exe):
    if not exe:
        return {}, 'ffprobe unavailable'
    try:
        p = subprocess.run([exe, '-v','error','-protocol_whitelist','file','-show_format','-show_streams','-of','json',str(path)],
                           capture_output=True, timeout=90)
        if not p.returncode:
            data = json.loads(p.stdout)
            data.get('format', {}).pop('filename', None)
            return data, None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        pass
    return {}, 'ffprobe failed'


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', encoding='utf8', dir=path.parent, delete=False) as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(f.name, path)


def inspect_video(path, base, serial, cache, full, exe, failures=None):
    st = path.stat()
    rel = path.relative_to(base).as_posix()
    if st.st_size < MIN_VIDEO_BYTES:
        return dict(serial=serial, path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                    classification='too_small', error=None)
    identity = [serial, rel, st.st_size, st.st_mtime_ns]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    slot = cache / key[:2] / (key+'.json')
    try:
        row = json.loads(slot.read_bytes()) if serial != 'unknown' else {}
    except (OSError, ValueError):
        row = {}
    attempt = key if serial != 'unknown' else (base, key)
    if failures is not None and attempt in failures:
        return failures[attempt]
    refresh = not row or (exe and not row.get('probe') and row.get('error') in ('ffprobe unavailable', 'ffprobe failed'))
    dirty = refresh or (full and not row.get('sha256'))
    if refresh:
        probe, error = measure(path, exe)
        row.update(serial=serial, path=rel, size=st.st_size, mtime_ns=st.st_mtime_ns,
                   probe=probe, error=error, measured_at=utc() if probe else None,
                   fingerprint=fingerprint(path, st.st_size))
    # Cached measurements survive changes to the naming rules.
    row['classification'] = classify(path, row['probe'])
    if full and not row.get('sha256'):
        h = hashlib.sha256()
        with path.open('rb') as f:
            for block in iter(lambda: f.read(8*MIB), b''):
                h.update(block)
        row['sha256'] = h.hexdigest()
    after = path.stat()
    if (after.st_size, after.st_mtime_ns) != tuple(identity[2:]):
        raise OSError('changed')
    if serial != 'unknown' and dirty:
        atomic(slot, row)
    if failures is not None and row['error']:
        failures[attempt] = row
    return row


def linked(path, info=None):
    info = info or path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info,'st_file_attributes',0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def scan(roots, cache, exclusions=(), places=None, full=False, seconds=None):
    deadline = time.monotonic() + seconds if seconds is not None else float('inf')
    exe = shutil.which('ffprobe') or shutil.which('ffprobe', path=str(Path(__file__).parent/'bin'))
    volumes = []
    failures = {}
    counts = dict(recording=0, too_small=0, cloud_only=0, obs=0, other=0, other_date=0, errors=0, partial=0)
    for root in roots:
        root = Path(root).absolute()
        base, v = volume_info(root)
        excluded = [p for p in exclusions if p == base or base in p.parents]
        override = (places or {}).get(root)
        if v['serial'] != 'unknown' and any(x['serial']==v['serial'] and x['complete'] for x in volumes):
            raise ValueError('overlapping or duplicate volumes')
        v.update(place=override or ('mechanical_drive' if v['disk_type']=='HDD' else 'windows_desktop'),
                 override=bool(override), observed_at=utc(), files=[],
                 complete=root==base and not excluded and v['serial']!='unknown')
        volumes.append(v)
        def cloud_only(path, info=None):
            v['files'].append(dict(serial=v['serial'], path=path.relative_to(base).as_posix(),
                                   classification='cloud_only', error=None, size=info.st_size if info else None,
                                   mtime_ns=info.st_mtime_ns if info else None))
            counts['cloud_only'] += 1
        def failure(exc):
            counts['errors'] += 1
            v['complete'] = False
        def skip(p):
            if agent_work(p.relative_to(base).as_posix()):
                return True
            if p.name.lower() in SKIP or any(p==x or x in p.parents for x in excluded):
                return True
            try:
                return linked(p)
            except OSError as exc:
                failure(exc)
                return True
        try:
            if base in excluded or linked(base) or any(skip(p) for p in (root, *root.parents) if base in p.parents):
                raise OSError('excluded root')
            for folder, dirs, names in os.walk(root, onerror=failure):
                if time.monotonic() >= deadline:
                    v['complete'] = False
                    break
                dirs[:] = sorted(d for d in dirs if not skip(Path(folder)/d))
                for name in sorted(names):
                    if time.monotonic() >= deadline:
                        v['complete'] = False
                        break
                    path = Path(folder)/name
                    if path.suffix.lower() not in VIDEO or re.search(r'(?:^|[_. -])LRF(?:-\d+)?$',path.stem,re.I):
                        continue
                    try:
                        if path in excluded:
                            continue
                        info = path.lstat()
                        if getattr(info, 'st_file_attributes', 0) & CLOUD_ATTRIBUTES:
                            cloud_only(path, info)
                            continue
                        if linked(path, info) or not stat.S_ISREG(info.st_mode):
                            continue
                        if path.suffix.lower() == '.ts':
                            with path.open('rb') as stream:
                                header = stream.read(197)
                            ts = len(header) > 188 and header[0] == header[188] == 0x47
                            m2ts = len(header) > 196 and header[4] == header[196] == 0x47
                            if not (ts or m2ts):
                                continue
                        row = inspect_video(path, base, v['serial'], cache, full, exe, failures)
                        v['files'].append(row)
                        counts[row['classification']] += 1
                        if row['classification'] == 'other' and re.match(DATE_PREFIX, path.stem):
                            counts['other_date'] += 1
                        counts['errors'] += int(bool(row['error']))
                    except OSError as exc:
                        # Provider unavailable or file offline, even if stat failed.
                        if getattr(exc, 'winerror', None) in (362, 4350):
                            cloud_only(path)
                        else:
                            failure(exc)
        except OSError as exc:
            failure(exc)
        counts['partial'] += int(not v['complete'])
    return dict(version=1, volumes=volumes, counts=counts)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', nargs='*', type=Path)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--exclude', action='append', type=Path, default=[])
    parser.add_argument('--place', action='append', default=[], metavar='[ROOT=]PLACE')
    parser.add_argument('--hash', action='store_true')
    parser.add_argument('--max-seconds', type=float)
    a = parser.parse_args()
    roots = [p.absolute() for p in a.roots] or fixed_drives()
    places = {}
    for spec in a.place:
        prefix, _, place = spec.rpartition('=')
        root = Path(prefix).absolute() if prefix else roots[0] if len(a.roots)==1 else None
        if root not in roots or place not in PLACES:
            parser.error('specify one explicit root or ROOT=PLACE')
        places[root] = place
    if a.output.suffix.lower() != '.json':
        parser.error('JSON output required')
    cache = Path(os.environ.get('LOCALAPPDATA') or os.environ['APPDATA'])/'QingSave'/'inventory-v1'
    # Never place the manifest on a card or alongside video files.
    parent = a.output.absolute().parent
    if any(place=='sd_card' and root.anchor==parent.anchor for root,place in places.items()):
        parser.error('choose output off the card')
    if parent.exists() and any(p.suffix.lower() in VIDEO for p in parent.iterdir()):
        parser.error('use a separate output directory')
    result = scan(roots, cache, [p.absolute() for p in a.exclude], places, a.hash, a.max_seconds)
    atomic(a.output, result)
    print(json.dumps(result['counts']))


if __name__ == '__main__':
    try:
        main()
    except Exception:
        raise SystemExit('errors=1') from None
