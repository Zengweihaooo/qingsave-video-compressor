"""Read-only recording timeline with provenance, device identification and private rules."""
import datetime as dt
import math
import re
import shutil
import subprocess
import json
import io
import zipfile
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from windows_inventory import DJI_DATED
RULE_VERSION=5


@lru_cache(maxsize=32)
def zone_info(key,force_bundled=False):
    """Embedded Windows Python has no OS IANA database; ship data, not a network dependency."""
    if not force_bundled:
        try:return ZoneInfo(key)
        except ZoneInfoNotFoundError:pass
    try:
        with zipfile.ZipFile(Path(__file__).resolve().parent/'vendor/tzdata-zoneinfo.zip') as archive:
            raw=archive.read('tzdata/zoneinfo/'+key)
        return ZoneInfo.from_file(io.BytesIO(raw),key=key)
    except (OSError,KeyError,ValueError,zipfile.BadZipFile) as e:
        raise ZoneInfoNotFoundError('Timezone data unavailable: '+key) from e


def filename_start(name):
    dated = DJI_DATED.match(Path(name).stem)
    if dated:
        try:return dt.datetime.strptime(dated['stamp'], '%Y-%m-%d_%H-%M-%S')
        except ValueError:return None
    match=re.search(r'(20\d{6})_?(\d{6})',Path(name).name)
    if match:
        try:return dt.datetime.strptime(match[1]+match[2],'%Y%m%d%H%M%S')
        except ValueError:pass
    return None


def camera_model(name,probe=None,camera_name=''):
    tags=(probe or {}).get('format',{}).get('tags',{})
    for key,value in tags.items():
        text=str(value)
        if re.search(r'Osmo\s*Action\s*3',text,re.I):return 'DJI Osmo Action 3','源文件 '+key
        if re.search(r'Osmo\s*360',text,re.I):return 'DJI Osmo 360','源文件 '+key
    name=Path(camera_name or name).name.upper()
    if name.startswith(('CAM_','OSV_')) or name.endswith('.OSV'):return 'DJI Osmo 360','本人确认的 CAM / OSV 命名规则'
    if name.startswith('DJI_'):return 'DJI Osmo Action 3','本人确认的 DJI 命名规则'
    model=tags.get('com.apple.quicktime.model') or tags.get('model')
    if not model and DJI_DATED.match(Path(name).stem):return 'DJI','文件名 D_DJI；具体型号未知'
    return (str(model),'源文件 model 标签') if model else (None,'型号待识别；不从 ORG/CMP 猜型号')


def extract(name,probe=None,evidence='filename',rules=None,camera_name=''):
    rules=rules or {};start=filename_start(name);start_source='filename' if start else None
    tags=(probe or {}).get('format',{}).get('tags',{})
    embedded=tags.get('com.apple.quicktime.creationdate') or tags.get('creation_time')
    if not embedded:
        embedded=next((x.get('tags',{}).get('creation_time') for x in (probe or {}).get('streams',[]) if x.get('tags',{}).get('creation_time')),None)
    # Metadata observations are preserved separately: a trailing Z in an incorrectly
    # set camera is not enough to assert that the recording clock really was UTC.
    if not start and embedded:
        try:
            normalized=re.sub(r'([+-]\d{2})(\d{2})$',r'\1:\2',embedded.replace('Z','+00:00'))
            start=dt.datetime.fromisoformat(normalized).replace(tzinfo=None)
            if start.year<2000:raise ValueError('unset camera date')
            start_source='embedded_creation_time_unverified'
        except (ValueError,TypeError):start=None
    zone=None;note='相机时区待确认';context={};model,model_source=camera_model(name,probe,camera_name)
    if start and start_source=='filename':
        date=start.date().isoformat()
        for period in rules.get('camera_periods',[]):
            if period['from']<=date and (not period.get('to') or date<=period['to']):zone=period['timezone'];note=period['basis']
        stamp=start.strftime('%Y%m%d_%H%M%S');context=rules.get('file_context',{}).get(stamp,{})
        if not context:
            for period in rules.get('local_periods',[]):
                if period['from']<=date and (not period.get('to') or date<=period['to']):context=period
    if start_source=='embedded_creation_time_unverified':note='内嵌创建时间观测；原时区语义待确认，不当作已校准拍摄时间'
    duration=None;duration_source=None
    streams=[s for s in (probe or {}).get('streams',[]) if s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic')]
    streams.sort(key=lambda s:int(s.get('width',0))*int(s.get('height',0)),reverse=True)
    candidates=[(s.get('duration'),'ffprobe:video_stream') for s in streams]+[((probe or {}).get('format',{}).get('duration'),'ffprobe:format')]
    for value,source in candidates:
        try:
            value=float(value)
            if math.isfinite(value) and value>0:duration,duration_source=value,source;break
        except (TypeError,ValueError):pass
    end=None;end_candidates=[]
    if start and duration is not None:
        if zone:
            try:
                tz=zone_info(zone)
                for fold in (0,1):
                    end_value=(start.replace(tzinfo=tz,fold=fold).astimezone(dt.timezone.utc)+dt.timedelta(seconds=duration)).astimezone(tz).replace(tzinfo=None).isoformat(sep=' ',timespec='milliseconds')
                    if end_value not in end_candidates:end_candidates.append(end_value)
                if len(end_candidates)==1:end=dt.datetime.fromisoformat(end_candidates[0])
                else:note+='；夏令时重复时段，结束时间有两个候选'
            except ZoneInfoNotFoundError:note+='；本机缺少时区数据库，结束待核对'
        else:end=start+dt.timedelta(seconds=duration)
    local_zone=context.get('timezone');local_start=None;local_end=None
    if start and zone and local_zone and len(end_candidates)<=1:
        try:
            a=start.replace(tzinfo=zone_info(zone)).astimezone(zone_info(local_zone))
            local_start=a.isoformat(sep=' ',timespec='seconds')
            if duration is not None:local_end=(a.astimezone(dt.timezone.utc)+dt.timedelta(seconds=duration)).astimezone(zone_info(local_zone)).isoformat(sep=' ',timespec='milliseconds')
        except ZoneInfoNotFoundError:pass
    reason=''
    if duration is None:reason='视频未提供有效时长；无法计算结束时间' if probe else '没有可读取的视频或历史时长记录'
    elif not start:reason='已有时长，但没有可靠的录制开始时间'
    elif not end:reason='时区边界未确定，保留结束时间候选'
    dated = DJI_DATED.match(Path(camera_name or name).stem)
    return {'camera_counter':dated['counter'] if dated else None,'start_camera':start.isoformat(sep=' ') if start else None,'duration_seconds':duration,'end_camera':end.isoformat(sep=' ',timespec='milliseconds') if end else None,'range_camera':start.isoformat(sep=' ')+' → '+end.isoformat(sep=' ',timespec='milliseconds') if start and end else None,'timezone':zone,'clock_note':note,'local_timezone':local_zone,'local_start':local_start,'local_end':local_end,'local_place':context.get('place'),'local_confidence':context.get('confidence'),'local_reference':context.get('reference'),'start_source':start_source,'duration_source':duration_source,'end_source':'calculated_start_plus_duration' if end else None,'end_candidates':end_candidates,'start_precision':'filename seconds; camera clock accuracy unmeasured' if start_source=='filename' else 'embedded metadata observation, not confirmed recording date','approximate_name':'APPROX' in str(name).upper(),'status':'duration_read' if start and duration is not None else ('duration_pending' if start else 'recording_time_pending'),'missing_reason':reason,'evidence':evidence,'camera_model':model,'camera_model_source':model_source,'embedded_creation_time':embedded,'rules_version':RULE_VERSION}


def probe(path):
    exe=shutil.which('ffprobe')
    if not exe:raise ValueError('尚未找到 ffprobe')
    process=subprocess.run([exe,'-v','error','-show_format','-show_streams','-of','json',str(path)],capture_output=True,timeout=60,text=True)
    if process.returncode:raise ValueError(process.stderr[-300:] or '视频时长读取失败')
    return json.loads(process.stdout)
