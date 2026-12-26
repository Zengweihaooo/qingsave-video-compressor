"""Lossless ISO-BMFF metadata escrow, excluding only selected picture/audio samples.

Original boxes (including unknown UUIDs/sample tables) and every other source byte
are retained at their original offsets. Unsupported layouts fail closed. Archives
are companions, not claims that FFmpeg can remux arbitrary camera telemetry.
"""
import base64
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import struct
import uuid
import zipfile

SUFFIX='.source-metadata.zip'
METHOD='bmff-metadata-byte-ranges-v2'


def sha(path):
    h=hashlib.sha256()
    with Path(path).open('rb') as f:
        for block in iter(lambda:f.read(4*1024*1024),b''):h.update(block)
    return h.hexdigest()


def atoms(f,start,end):
    pos=start
    while pos<end:
        if end-pos<8:raise ValueError('尾部不是完整的BMFF标签，不能保证无遗漏')
        f.seek(pos);head=f.read(8);size,kind=struct.unpack('>I4s',head);header=8
        if size==1:
            raw=f.read(8)
            if len(raw)!=8:raise ValueError('扩展标签长度损坏')
            size=struct.unpack('>Q',raw)[0];header=16
        if size==0:size=end-pos
        if size<header or pos+size>end:raise ValueError('标签长度越界，原片保留')
        yield kind,pos+header,pos+size,pos
        pos+=size


def child(f,parent,kind):
    matches=[a for a in atoms(f,parent[1],parent[2]) if a[0]==kind]
    if len(matches)!=1:raise ValueError('缺少或重复必要样本表 '+repr(kind))
    return matches[0]


def payload(f,a):
    # Metadata tables are normally tiny; refuse corrupt allocations.
    if a[2]-a[1]>256*1024*1024:raise ValueError('样本表异常过大')
    f.seek(a[1]);return f.read(a[2]-a[1])


def sample_ranges(f,trak):
    mdia=child(f,trak,b'mdia');hdlr=payload(f,child(f,mdia,b'hdlr'))
    if len(hdlr)<12:raise ValueError('轨道处理器损坏')
    handler=hdlr[8:12]
    stbl=child(f,child(f,mdia,b'minf'),b'stbl');tables=list(atoms(f,stbl[1],stbl[2]));by={a[0]:a for a in tables}
    if b'stsz' in by:
        p=payload(f,by[b'stsz']);fixed,count=struct.unpack_from('>II',p,4)
        if count>10000000:raise ValueError('样本数异常')
        sizes=[fixed]*count if fixed else list(struct.unpack_from('>'+str(count)+'I',p,12))
    elif b'stz2' in by:
        p=payload(f,by[b'stz2']);bits=p[7];count=struct.unpack_from('>I',p,8)[0]
        if count>10000000:raise ValueError('样本数异常')
        raw=p[12:]
        if bits==4:sizes=[(raw[i//2]>>(0 if i%2 else 4))&15 for i in range(count)]
        elif bits==8:sizes=list(raw[:count])
        elif bits==16:sizes=list(struct.unpack_from('>'+str(count)+'H',raw))
        else:raise ValueError('不支持的紧凑样本表')
    else:raise ValueError('缺少样本长度表')
    if not sizes:return handler,[]
    table=by.get(b'co64') or by.get(b'stco')
    if not table:raise ValueError('缺少块偏移表')
    p=payload(f,table);n=struct.unpack_from('>I',p,4)[0];fmt='Q' if table[0]==b'co64' else 'I'
    offsets=struct.unpack_from('>'+str(n)+fmt,p,8)
    p=payload(f,child(f,stbl,b'stsc'));n=struct.unpack_from('>I',p,4)[0]
    entries=[struct.unpack_from('>III',p,8+i*12) for i in range(n)]
    if not entries or entries[0][0]!=1 or any(a[0]>=b[0] for a,b in zip(entries,entries[1:])):raise ValueError('样本块映射无效')
    result=[];sample=0;entry=0
    for chunk,offset in enumerate(offsets,1):
        while entry+1<len(entries) and entries[entry+1][0]<=chunk:entry+=1
        number=entries[entry][1]
        if number==0 or sample+number>len(sizes):raise ValueError('样本数与块映射不符')
        size=sum(sizes[sample:sample+number]);sample+=number
        if size:result.append((offset,offset+size))
    if sample!=len(sizes):raise ValueError('存在未定位样本，原片保留')
    return handler,result


def picture_payload_ranges(f,trak,ranges):
    """Exclude coded slices only, retaining in-band SEI and other non-picture NALs.

    Treating entire video samples as pictures would silently discard camera tags
    stored inside the elementary stream. Unknown codecs fail closed.
    """
    stbl=child(f,child(f,child(f,trak,b'mdia'),b'minf'),b'stbl')
    stsd=child(f,stbl,b'stsd');entries=list(atoms(f,stsd[1]+8,stsd[2]))
    if len(entries)!=1:raise ValueError('多种图像样本格式，尚不能保证码流标签完整保留')
    entry=entries[0];codec=entry[0]
    if codec not in {b'avc1',b'avc3',b'hvc1',b'hev1'}:
        raise ValueError('暂不支持该图像码流的无遗漏标签保存，原片保留')
    configs=list(atoms(f,entry[1]+78,entry[2]));kind=b'avcC' if codec in {b'avc1',b'avc3'} else b'hvcC'
    selected=[a for a in configs if a[0]==kind]
    if len(selected)!=1:raise ValueError('无法确定图像码流标签边界，原片保留')
    config=payload(f,selected[0]);length=(config[4 if kind==b'avcC' else 21]&3)+1
    excluded=[]
    for lo,hi in ranges:
        cursor=lo
        while cursor<hi:
            f.seek(cursor);prefix=f.read(length)
            if len(prefix)!=length:raise ValueError('图像码流长度前缀缺失')
            size=int.from_bytes(prefix,'big')
            if not size or cursor+length+size>hi:raise ValueError('图像码流标签边界越界，原片保留')
            head=f.read(2 if kind==b'hvcC' else 1)
            if len(head)!=(2 if kind==b'hvcC' else 1):raise ValueError('图像码流标签头缺失')
            nal_type=(head[0]>>1)&63 if kind==b'hvcC' else head[0]&31
            picture=nal_type<=31 if kind==b'hvcC' else 1<=nal_type<=5
            if picture:excluded.append((cursor,cursor+length+size))
            cursor+=length+size
    return excluded


def preserved_ranges(source,selected_track_id=None,all_picture_tracks=False):
    size=source.stat().st_size
    with source.open('rb') as f:
        top=list(atoms(f,0,size))
        if not any(a[0]==b'ftyp' for a in top) or any(a[0] in {b'moof',b'mfra'} for a in top):
            raise ValueError('暂不支持该容器或分片样本结构的无遗漏元数据保存，原片保留')
        moov=child(f,(b'root',0,size,0),b'moov');mdats=[(a[1],a[2]) for a in top if a[0]==b'mdat'];excluded=[];primary=False
        tracks=[]
        for a in atoms(f,moov[1],moov[2]):
            if a[0]!=b'trak':continue
            track_ids=[t for t in atoms(f,a[1],a[2]) if t[0]==b'tkhd'];track_id=None
            if track_ids:
                tk=payload(f,track_ids[0]);track_id=struct.unpack_from('>I',tk,20 if tk[0]==1 else 12)[0]
            handler,ranges=sample_ranges(f,a)
            chosen=all_picture_tracks or (track_id==selected_track_id if selected_track_id is not None else not primary)
            picture=handler==b'vide' and chosen
            remove=handler==b'soun' or picture
            if picture:primary=True
            tracks.append({'handler':handler.decode('latin1'),'track_id':track_id,'payload':'compressed media excluded' if remove else 'retained byte-for-byte','chunks':len(ranges)})
            if remove:excluded.extend(picture_payload_ranges(f,a,ranges) if picture else ranges)
        if not primary:raise ValueError('未定位主画面轨，原片保留')
        excluded.sort();merged=[]
        for lo,hi in excluded:
            if not any(a<=lo<hi<=b for a,b in mdats):raise ValueError('媒体样本越过mdat边界')
            if merged and lo<merged[-1][1]:raise ValueError('样本重叠，无法保证标签无遗漏')
            if merged and lo==merged[-1][1]:merged[-1]=(merged[-1][0],hi)
            else:merged.append((lo,hi))
        ranges=[];cursor=0
        for lo,hi in merged:
            if cursor<lo:ranges.append((cursor,lo))
            cursor=hi
        if cursor<size:ranges.append((cursor,size))
    return ranges,tracks


def windows_volume_has_named_streams(source, kernel):
    import ctypes
    from ctypes import wintypes

    volume = ctypes.create_unicode_buffer(32768)
    kernel.GetVolumePathNameW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD]
    kernel.GetVolumePathNameW.restype = wintypes.BOOL
    if not kernel.GetVolumePathNameW(str(source.resolve()), volume, len(volume)):
        raise OSError(f'无法读取原片所在卷的路径（Windows 错误 {ctypes.get_last_error()}），原片保留')

    kernel.GetVolumeInformationW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ctypes.POINTER(wintypes.DWORD), wintypes.LPWSTR, wintypes.DWORD,
    ]
    kernel.GetVolumeInformationW.restype = wintypes.BOOL
    flags = wintypes.DWORD()
    if not kernel.GetVolumeInformationW(volume.value, None, 0, None, None, ctypes.byref(flags), None, 0):
        raise OSError(f'无法确认原片所在卷是否支持扩展标签（Windows 错误 {ctypes.get_last_error()}），原片保留')
    return bool(flags.value & 0x00040000)  # FILE_NAMED_STREAMS


def windows_alternate_streams(source, kernel):
    import ctypes
    from ctypes import wintypes

    # exFAT and FAT volumes have no named streams. AppleDouble, if present,
    # is archived separately by preserve().
    if not windows_volume_has_named_streams(source, kernel):
        return {}

    class Stream(ctypes.Structure):
        _fields_ = [('size', ctypes.c_longlong), ('name', wintypes.WCHAR * 296)]

    kernel.FindFirstStreamW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(Stream), wintypes.DWORD]
    kernel.FindFirstStreamW.restype = wintypes.HANDLE
    kernel.FindNextStreamW.argtypes = [wintypes.HANDLE, ctypes.POINTER(Stream)]
    kernel.FindNextStreamW.restype = wintypes.BOOL
    kernel.FindClose.argtypes = [wintypes.HANDLE]
    kernel.FindClose.restype = wintypes.BOOL
    item = Stream()
    handle = kernel.FindFirstStreamW(str(source.resolve()), 0, ctypes.byref(item), 0)
    if handle == ctypes.c_void_p(-1).value:
        error = ctypes.get_last_error()
        if error == 38:  # ERROR_HANDLE_EOF
            return {}
        raise OSError(f'无法枚举扩展标签（Windows 错误 {error}），原片保留')

    streams = {}
    try:
        while True:
            if item.name != '::$DATA':
                if item.size > 256 * 1024 * 1024:
                    raise ValueError('扩展标签流异常过大，原片保留')
                raw = Path(str(source) + item.name).read_bytes()
                if len(raw) != item.size:
                    raise OSError('扩展标签流在读取时发生变化，原片保留')
                streams[item.name] = base64.b64encode(raw).decode('ascii')
            if not kernel.FindNextStreamW(handle, ctypes.byref(item)):
                error = ctypes.get_last_error()
                if error != 38:
                    raise OSError(f'扩展标签枚举中断（Windows 错误 {error}），原片保留')
                return streams
    finally:
        kernel.FindClose(handle)


def filesystem_metadata(source):
    st = source.stat()
    attrs = {}
    if hasattr(os, 'listxattr'):
        for name in os.listxattr(source):
            attrs[name] = base64.b64encode(os.getxattr(source, name)).decode('ascii')
    ads = {}
    if os.name == 'nt':
        import ctypes
        ads = windows_alternate_streams(source, ctypes.WinDLL('kernel32', use_last_error=True))
    return {'mode': st.st_mode, 'uid': getattr(st, 'st_uid', None), 'gid': getattr(st, 'st_gid', None),
            'mtime_ns': st.st_mtime_ns, 'atime_ns': st.st_atime_ns, 'birthtime': getattr(st, 'st_birthtime', None),
            'xattrs_base64': attrs, 'alternate_streams_base64': ads}


def preserve(source,output,source_sha256,probe=None,cancel=None):
    source,output=Path(source),Path(output);target=Path(str(output)+SUFFIX)
    if target.exists():
        receipt={'name':target.name,'sha256':sha(target),'source_sha256':source_sha256,'method':METHOD,'verified':True,'verified_at':dt.datetime.now(dt.timezone.utc).isoformat()}
        verify(target,receipt,source,cancel);return receipt
    before=source.stat();fs=filesystem_metadata(source);selected=None
    videos=[s for s in (probe or {}).get('streams',[]) if s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic')]
    if videos:
        main=max(videos,key=lambda s:(int(s.get('width',0))*int(s.get('height',0)),bool(s.get('disposition',{}).get('default')),int(s.get('bit_rate',0) or 0)))
        if main.get('id') is not None:selected=int(str(main['id']),0)
    all_pictures=source.suffix.lower()=='.osv'
    ranges,tracks=preserved_ranges(source,selected,all_pictures)
    partial=target.with_name('.'+uuid.uuid4().hex+'.metadata-part')
    manifest={'version':2,'method':METHOD,'source_name':source.name,'source_sha256':source_sha256,'source_size':before.st_size,'selected_track_id':selected,'all_picture_tracks':all_pictures,'filesystem':fs,'tracks':tracks,'ranges':[],'excluded':'only coded picture NALs (both fisheye pictures for OSV) and selected audio payload; in-band SEI/SPS/PPS and all other non-picture NALs retained','probe':probe}
    try:
        with zipfile.ZipFile(partial,'x',zipfile.ZIP_DEFLATED,compresslevel=6,allowZip64=True) as z,source.open('rb') as inp:
            with z.open('original-metadata.bin','w',force_zip64=True) as out:
                for lo,hi in ranges:
                    h=hashlib.sha256();inp.seek(lo);remaining=hi-lo
                    while remaining:
                        if cancel and cancel.is_set():raise RuntimeError('已取消，原片保留')
                        b=inp.read(min(4*1024*1024,remaining))
                        if not b:raise ValueError('原片读取提前结束')
                        out.write(b);h.update(b);remaining-=len(b)
                    manifest['ranges'].append({'offset':lo,'size':hi-lo,'sha256':h.hexdigest()})
            # AppleDouble can hold Finder tags/resource forks on exFAT.
            fork=source.with_name('._'+source.name)
            if fork.is_file() and not fork.is_symlink():
                raw=fork.read_bytes();z.writestr('original-appledouble.bin',raw);manifest['appledouble_sha256']=hashlib.sha256(raw).hexdigest()
            z.writestr('manifest.json',json.dumps(manifest,ensure_ascii=False,indent=2))
        after=source.stat()
        if (before.st_size,before.st_mtime_ns)!=(after.st_size,after.st_mtime_ns):raise ValueError('保存元数据时原片发生变化')
        receipt={'name':target.name,'sha256':sha(partial),'source_sha256':source_sha256,'method':METHOD,'preserved_bytes':sum(x['size'] for x in manifest['ranges']),'verified':True,'verified_at':dt.datetime.now(dt.timezone.utc).isoformat()}
        verify(partial,receipt,source,cancel)
        # Exclusive destination; never overwrite another metadata archive.
        with partial.open('rb') as inp,target.open('xb') as out:
            import shutil
            shutil.copyfileobj(inp,out,4*1024*1024);out.flush();os.fsync(out.fileno())
        verify(target,receipt,None,cancel)
        return receipt
    finally:partial.unlink(missing_ok=True)


def verify(archive,receipt,source=None,cancel=None):
    archive=Path(archive)
    if receipt.get('method')!=METHOD or sha(archive)!=receipt.get('sha256'):raise ValueError('元数据包哈希不匹配，原片保留')
    with zipfile.ZipFile(archive) as z:
        m=json.loads(z.read('manifest.json'))
        if m.get('method')!=METHOD or m.get('version',0)<2:raise ValueError('旧版元数据包没有完整码流标签验证，原片保留')
        if m['source_sha256']!=receipt['source_sha256']:raise ValueError('元数据包不属于此原片')
        if source:
            expected,_=preserved_ranges(Path(source),m.get('selected_track_id'),m.get('all_picture_tracks',False))
            if expected!=[(r['offset'],r['offset']+r['size']) for r in m['ranges']]:raise ValueError('元数据字节范围不完整')
            fs=filesystem_metadata(Path(source))
            if fs['xattrs_base64']!=m['filesystem']['xattrs_base64'] or fs['alternate_streams_base64']!=m['filesystem'].get('alternate_streams_base64',{}):raise ValueError('源文件扩展标签发生变化')
            fork=Path(source).with_name('._'+Path(source).name)
            if (sha(fork) if fork.is_file() else None)!=m.get('appledouble_sha256'):raise ValueError('源文件Finder元数据发生变化')
        with z.open('original-metadata.bin') as inp:
            src=Path(source).open('rb') if source else None
            try:
                for r in m['ranges']:
                    remaining=r['size'];h=hashlib.sha256()
                    if src:src.seek(r['offset'])
                    while remaining:
                        if cancel and cancel.is_set():raise RuntimeError('已取消，原片保留')
                        b=inp.read(min(4*1024*1024,remaining))
                        if not b:raise ValueError('元数据包字节缺失')
                        if src and b!=src.read(len(b)):raise ValueError('元数据与源文件字节不一致')
                        h.update(b);remaining-=len(b)
                    if h.hexdigest()!=r['sha256']:raise ValueError('元数据段哈希不匹配')
                if inp.read(1):raise ValueError('元数据包有未标识内容')
            finally:
                if src:src.close()
        if m.get('appledouble_sha256') and hashlib.sha256(z.read('original-appledouble.bin')).hexdigest()!=m['appledouble_sha256']:raise ValueError('Finder元数据不完整')
    return m
