"""Typed, evidence-bound media facts and read-only SQL discovery views.

No codec/name/bitrate heuristic is promoted to verified compression. A probe is
an observation with its own path, timestamp and stat, never a live disk promise.
"""
import datetime as dt
from fractions import Fraction
import hashlib
import json
import math

SCHEMA='''
CREATE TABLE IF NOT EXISTS media_probes(
 id TEXT PRIMARY KEY,file_id TEXT NOT NULL REFERENCES files(id),evidence_id TEXT NOT NULL REFERENCES evidence(id),
 observed_at TEXT NOT NULL,source_kind TEXT NOT NULL,source_path TEXT,source_size INTEGER,source_mtime_ns INTEGER,
 probe_state TEXT NOT NULL,error TEXT,format_name TEXT,duration_seconds REAL,reported_format_bitrate_bps INTEGER,
 calculated_file_average_bitrate_bps REAL,primary_video_index INTEGER,primary_selection_basis TEXT,
 unknown_fields_json TEXT NOT NULL,raw_probe_json TEXT NOT NULL,measured_at TEXT,measured_at_basis TEXT NOT NULL,
 container_duration_seconds REAL,calculated_bitrate_duration_basis TEXT);
CREATE INDEX IF NOT EXISTS media_probe_file ON media_probes(file_id,observed_at);
CREATE TABLE IF NOT EXISTS media_streams(
 probe_id TEXT NOT NULL REFERENCES media_probes(id),stream_index INTEGER NOT NULL,codec_type TEXT,codec_name TEXT,
 codec_long_name TEXT,codec_tag TEXT,profile TEXT,level INTEGER,width INTEGER,height INTEGER,pixel_format TEXT,
 avg_frame_rate TEXT,avg_fps REAL,real_frame_rate TEXT,time_base TEXT,duration_seconds REAL,
 reported_bitrate_bps INTEGER,bitrate_basis TEXT NOT NULL,sample_rate_hz INTEGER,channels INTEGER,
 channel_layout TEXT,frame_count INTEGER,color_space TEXT,color_transfer TEXT,color_primaries TEXT,
 attached_picture INTEGER NOT NULL,disposition_json TEXT NOT NULL,side_data_json TEXT NOT NULL,
 PRIMARY KEY(probe_id,stream_index));
CREATE TABLE IF NOT EXISTS media_tags(
 probe_id TEXT NOT NULL REFERENCES media_probes(id),scope TEXT NOT NULL,stream_index INTEGER NOT NULL,
 name TEXT NOT NULL,value TEXT NOT NULL,PRIMARY KEY(probe_id,scope,stream_index,name));
CREATE INDEX IF NOT EXISTS media_tag_lookup ON media_tags(name,value);
CREATE INDEX IF NOT EXISTS evidence_kind ON evidence(kind);
CREATE INDEX IF NOT EXISTS links_output ON links(output_id);
CREATE INDEX IF NOT EXISTS cloud_items_file ON cloud_items(file_id);
CREATE TABLE IF NOT EXISTS metadata_archives(
 output_id TEXT NOT NULL REFERENCES files(id),evidence_id TEXT NOT NULL REFERENCES evidence(id),
 name TEXT NOT NULL,path TEXT NOT NULL,method TEXT,expected_sha256 TEXT,source_sha256 TEXT,
 declared_verified INTEGER NOT NULL,source_verified_at TEXT,observation_state TEXT NOT NULL,
 observed_at TEXT NOT NULL,error TEXT,PRIMARY KEY(output_id,evidence_id,path,observed_at));
CREATE TABLE IF NOT EXISTS location_volumes(path TEXT PRIMARY KEY,volume_id TEXT NOT NULL,relative_path TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS evidence_reference ON evidence(kind,reference);
CREATE INDEX IF NOT EXISTS removals_file ON local_removals(file_id,removed_at);
CREATE INDEX IF NOT EXISTS validation_file ON validation(file_id,checked_at);
CREATE TABLE IF NOT EXISTS catalog_dictionary(name TEXT PRIMARY KEY,description TEXT NOT NULL);
'''

# Pure SQL so standalone readers and read-only health checks use the same rule.
# Only compare volume-relative paths for negative evidence, never for identity.
EFFECTIVE_LOCATIONS='''
WITH observations AS (
 SELECT rowid AS loc,file_id,replace(path,char(92),'/') AS path,availability,last_checked FROM locations
 UNION ALL
 SELECT NULL,file_id,replace(path,char(92),'/'),'deleted',removed_at FROM local_removals
), unscoped AS (
 SELECT *,CASE WHEN path LIKE 'qingsave://%/%/%'
   THEN substr(platform_path,instr(platform_path,'/')+1) ELSE path END AS p
 FROM (SELECT *,substr(path,length('qingsave://')+32+2) AS platform_path FROM observations)
), keyed AS (
 SELECT *,CASE
   WHEN p GLOB '/Volumes/*/*' THEN substr(p,10+instr(substr(p,10),'/'))
   WHEN p GLOB '[a-zA-Z]:/*' THEN substr(p,4)
   ELSE p END AS relative
 FROM unscoped
), ranked AS (
 SELECT loc,availability,coalesce(julianday(last_checked),-1) AS stamp,
   max(CASE WHEN availability IN ('missing','deleted') THEN coalesce(julianday(last_checked),-1) END)
     OVER (PARTITION BY file_id,p LIKE 'windows-desktop://%',relative) AS absent
 FROM keyed
)
SELECT * FROM locations WHERE rowid IN (
 SELECT loc FROM ranked WHERE loc IS NOT NULL AND
 (availability!='present' OR absent IS NULL OR stamp>absent))
'''

VIEWS='''
DROP VIEW IF EXISTS distinct_locations;
DROP VIEW IF EXISTS effective_locations;
CREATE VIEW effective_locations AS '''+EFFECTIVE_LOCATIONS+''';

DROP VIEW IF EXISTS catalog_files;
DROP VIEW IF EXISTS catalog_streams;
DROP VIEW IF EXISTS catalog_tags;
DROP VIEW IF EXISTS catalog_relationships;
DROP VIEW IF EXISTS catalog_locations;
DROP VIEW IF EXISTS catalog_cloud;
DROP VIEW IF EXISTS catalog_metadata;
DROP VIEW IF EXISTS catalog_cloud_artifacts;
DROP VIEW IF EXISTS catalog_latest_probe;
DROP VIEW IF EXISTS catalog_compression;
CREATE VIEW catalog_latest_probe AS
 SELECT * FROM (SELECT p.*,row_number() OVER(PARTITION BY file_id ORDER BY
 CASE WHEN measured_at IS NOT NULL OR source_kind IN ('failed_ffprobe','retained_failed_probe') THEN 3
 WHEN EXISTS(SELECT 1 FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type='video' AND s.codec_name IS NOT NULL) THEN 2 ELSE 1 END DESC,
 coalesce(measured_at,observed_at) DESC,rowid DESC) AS observation_rank FROM media_probes p) WHERE observation_rank=1;
CREATE VIEW catalog_streams AS
 SELECT p.file_id,p.observed_at,p.source_path,p.source_kind,p.probe_state,p.evidence_id,s.*
 FROM catalog_latest_probe p JOIN media_streams s ON s.probe_id=p.id;
CREATE VIEW catalog_tags AS
 SELECT p.file_id,p.observed_at,p.source_path,p.evidence_id,t.scope,t.stream_index,t.name,t.value
 FROM catalog_latest_probe p JOIN media_tags t ON t.probe_id=p.id;
CREATE VIEW catalog_compression AS
 SELECT l.source_id,l.output_id,l.evidence_id,e.kind AS evidence_kind,e.reference,e.recorded_at,
 CASE WHEN e.kind='compression_record' AND json_extract(e.payload,'$.verified')=1 AND length(json_extract(e.payload,'$.source_sha256'))=64 AND length(json_extract(e.payload,'$.output_sha256'))=64 THEN 1 ELSE 0 END AS declared_verified,
 json_extract(e.payload,'$.status') AS queue_status,json_extract(e.payload,'$.engine') AS encoder_engine,
 json_extract(e.payload,'$.video_copy') AS video_copy,coalesce(json_extract(e.payload,'$.encoding_parameters.video_setting'),json_extract(e.payload,'$.video')) AS requested_video_setting,
 coalesce(json_extract(e.payload,'$.encoding_parameters.audio_setting'),json_extract(e.payload,'$.audio')) AS requested_audio_setting,json_extract(e.payload,'$.verification_mode') AS verification_mode,
 json_extract(e.payload,'$.encoding_parameters') AS encoding_parameters_json,
 json_extract(e.payload,'$.source_sha256') AS source_sha256,json_extract(e.payload,'$.output_sha256') AS output_sha256,
 json_extract(e.payload,'$.metadata_preservation.method') AS metadata_method,
 json_extract(e.payload,'$.metadata_preservation.name') AS metadata_archive_name,
 e.payload AS full_record_json
 FROM links l JOIN evidence e ON e.id=l.evidence_id;
CREATE VIEW catalog_locations AS
 SELECT l.*,CASE WHEN l.volume IS NOT NULL AND substr(l.path,1,length(l.volume))=l.volume THEN substr(l.path,length(l.volume)+2) ELSE NULL END AS path_relative_to_volume,
 CASE WHEN l.volume IS NOT NULL THEN replace(l.volume,'/Volumes/','') ELSE NULL END AS volume_label,
 'observation_at_last_checked_not_live_mount' AS availability_basis,
 (SELECT max(removed_at) FROM local_removals r WHERE r.file_id=l.file_id AND r.path=l.path) AS explicit_removed_at
 FROM effective_locations l;
CREATE VIEW distinct_locations AS
 SELECT l.* FROM catalog_locations l LEFT JOIN location_volumes v ON v.path=l.path
 WHERE v.path IS NULL OR l.path=(
   SELECT a.path FROM effective_locations a JOIN location_volumes b ON b.path=a.path
   WHERE a.file_id=l.file_id AND b.volume_id=v.volume_id AND b.relative_path=v.relative_path
   ORDER BY (a.availability='present') DESC,(a.path NOT LIKE 'qingsave:%') DESC,a.last_checked DESC,a.path LIMIT 1);
CREATE VIEW catalog_cloud AS
 SELECT i.file_id,i.name,i.bytes,g.path AS cloud_folder,g.state,g.checked_at,g.expected_count,g.expected_bytes,
 g.observed_count,g.observed_bytes,g.evidence_id,e.reference,
 CASE WHEN g.state='cloud_verified' AND g.expected_count=g.observed_count AND g.expected_bytes=g.observed_bytes THEN 'count_and_bytes_only' ELSE 'not_verified' END AS verification_scope,
 0 AS cloud_content_hash_verified
 FROM cloud_items i JOIN cloud_groups g ON g.id=i.group_id JOIN evidence e ON e.id=g.evidence_id;
CREATE VIEW catalog_cloud_artifacts AS
 SELECT g.id AS group_id,g.path AS cloud_folder,g.path||'/'||json_extract(a.value,'$.name') AS cloud_path,
 json_extract(a.value,'$.name') AS name,json_extract(a.value,'$.kind') AS declared_kind,
 json_extract(a.value,'$.size') AS bytes,json_extract(a.value,'$.sha256') AS expected_local_sha256,
 g.state,g.checked_at,g.evidence_id,e.reference,
 CASE WHEN g.state='cloud_verified' AND g.expected_count=g.observed_count AND g.expected_bytes=g.observed_bytes THEN 'count_and_bytes_only' ELSE 'not_verified' END AS verification_scope,
 0 AS cloud_content_hash_verified
 FROM cloud_groups g JOIN evidence e ON e.id=g.evidence_id JOIN json_each(e.payload,'$.items') a;
CREATE VIEW catalog_metadata AS
 SELECT current.*,
 (SELECT count(*) FROM catalog_cloud_artifacts a WHERE a.name=current.name AND a.expected_local_sha256=current.expected_sha256 AND a.verification_scope='count_and_bytes_only') AS verified_cloud_artifact_observations,
 (SELECT max(a.checked_at) FROM catalog_cloud_artifacts a WHERE a.name=current.name AND a.expected_local_sha256=current.expected_sha256 AND a.verification_scope='count_and_bytes_only') AS cloud_artifact_last_verified_at
 FROM (SELECT m.*,row_number() OVER(PARTITION BY output_id,path ORDER BY observed_at DESC,rowid DESC) AS observation_rank FROM metadata_archives m) current WHERE observation_rank=1;
CREATE VIEW catalog_relationships AS
 SELECT c.source_id,c.output_id,max(c.declared_verified) AS has_verified_compression_record,
 max(CASE WHEN c.evidence_kind='queue_history' AND c.queue_status='completed' THEN 1 ELSE 0 END) AS queue_reported_complete,
 max(CASE WHEN c.video_copy=1 THEN 1 ELSE 0 END) AS has_video_copy_record,
 (SELECT count(*) FROM catalog_cloud g WHERE g.file_id=c.output_id AND g.verification_scope='count_and_bytes_only') AS output_verified_cloud_observations,
 json_group_array(DISTINCT c.evidence_id) AS evidence_ids_json
 FROM catalog_compression c GROUP BY c.source_id,c.output_id;
CREATE VIEW catalog_files AS
 SELECT f.id AS file_id,f.role AS recorded_role,f.sha256,f.bytes AS recorded_file_bytes,f.camera_name AS original_camera_filename,f.recorded AS filename_recorded_time,f.first_seen,
 CASE
 WHEN f.role='partial' THEN 'partial_output'
 WHEN f.role='proxy' OR EXISTS(SELECT 1 FROM locations l WHERE l.file_id=f.id AND (lower(l.name) LIKE '%.lrf' OR lower(l.name) LIKE '%\\_lrf.mp4' ESCAPE '\\')) THEN 'proxy'
 WHEN f.role='diagnostic' THEN 'repair_diagnostic'
 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id AND c.declared_verified=1) THEN 'verified_compression_record'
 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id AND c.queue_status='completed') THEN 'queue_reported_completed'
 WHEN f.role='compressed' THEN 'compressed_name_or_history_only'
 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.source_id=f.id) OR f.sha256 IN (SELECT json_extract(payload,'$.sha256') FROM evidence WHERE kind='camera_import') THEN 'original_source_provenance'
 ELSE 'unknown' END AS compression_state,
 CASE WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id AND c.declared_verified=1) THEN 1
 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.source_id=f.id) OR f.sha256 IN (SELECT json_extract(payload,'$.sha256') FROM evidence WHERE kind='camera_import') THEN 0 ELSE NULL END AS is_qingsave_compressed,
 (SELECT max(c.video_copy) FROM catalog_compression c WHERE c.output_id=f.id AND c.declared_verified=1) AS video_copy,
 CASE WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id AND c.declared_verified=1 AND c.video_copy=0) THEN 1 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id AND c.declared_verified=1 AND c.video_copy=1) THEN 0 ELSE NULL END AS video_transcoded,
 (SELECT state FROM validation WHERE file_id=f.id ORDER BY checked_at DESC LIMIT 1) AS latest_content_validation_state,
 (SELECT max(checked_at) FROM validation WHERE file_id=f.id) AS content_validation_checked_at,
 (SELECT json_group_array(DISTINCT source_id) FROM links WHERE output_id=f.id) AS source_ids_json,
 (SELECT json_group_array(DISTINCT output_id) FROM links WHERE source_id=f.id) AS output_ids_json,
 (SELECT json_group_array(path) FROM locations WHERE file_id=f.id AND path NOT LIKE 'windows-desktop:%' AND path NOT LIKE 'qingsave:%') AS all_local_paths_json,
 (SELECT json_group_array(path) FROM effective_locations WHERE file_id=f.id AND path NOT LIKE 'windows-desktop:%' AND path NOT LIKE 'qingsave:%' AND availability='present') AS observed_present_paths_json,
 (SELECT max(last_checked) FROM locations WHERE file_id=f.id AND path NOT LIKE 'windows-desktop:%' AND path NOT LIKE 'qingsave:%') AS local_last_checked,
 (SELECT count(*) FROM effective_locations WHERE file_id=f.id AND path NOT LIKE 'windows-desktop:%' AND path NOT LIKE 'qingsave:%' AND availability='present') AS observed_present_copy_count,
 (SELECT count(*) FROM local_removals WHERE file_id=f.id) AS explicit_local_removal_events,
 (SELECT max(removed_at) FROM local_removals WHERE file_id=f.id) AS last_removed_at,
 (SELECT json_group_array(DISTINCT cloud_folder) FROM catalog_cloud WHERE file_id=f.id) AS cloud_paths_json,
 (SELECT count(*) FROM catalog_cloud WHERE file_id=f.id AND verification_scope='count_and_bytes_only') AS verified_cloud_observations_for_this_file,
 (SELECT max(checked_at) FROM catalog_cloud WHERE file_id=f.id AND verification_scope='count_and_bytes_only') AS cloud_last_verified_at,
 (SELECT count(DISTINCT output_id) FROM catalog_relationships WHERE source_id=f.id AND output_verified_cloud_observations>0) AS compressed_derivatives_with_verified_cloud_copy,
 0 AS cloud_content_hash_verified,
 json_extract(t.payload,'$.camera_model') AS camera_model,json_extract(t.payload,'$.camera_model_source') AS camera_model_basis,
 json_extract(t.payload,'$.start_camera') AS recording_start_camera,json_extract(t.payload,'$.end_camera') AS recording_end_camera,
 json_extract(t.payload,'$.start_source') AS recording_start_source,json_extract(t.payload,'$.end_source') AS recording_end_source,
 json_extract(t.payload,'$.clock_note') AS camera_clock_note,json_extract(t.payload,'$.start_precision') AS recording_start_precision,
 json_extract(t.payload,'$.embedded_creation_time') AS embedded_creation_time_observed,json_extract(t.payload,'$.status') AS timeline_status,
 json_extract(t.payload,'$.range_camera') AS recording_range_camera,
 json_extract(t.payload,'$.duration_seconds') AS recording_duration_seconds,json_extract(t.payload,'$.timezone') AS camera_timezone,
 json_extract(t.payload,'$.local_start') AS suggested_local_start,json_extract(t.payload,'$.local_end') AS suggested_local_end,
 json_extract(t.payload,'$.local_timezone') AS suggested_local_timezone,json_extract(t.payload,'$.local_confidence') AS local_time_confidence,
 json_extract(t.payload,'$.local_reference') AS local_time_reference,json_extract(t.payload,'$.missing_reason') AS timeline_missing_reason,
 t.evidence_id AS timeline_evidence_id,t.checked_at AS timeline_checked_at,
 p.id AS probe_id,p.probe_state,p.observed_at AS probe_observed_at,p.measured_at AS probe_measured_at,p.measured_at_basis AS probe_measured_at_basis,p.source_kind AS probe_source_kind,p.source_path AS probed_path,
 p.source_size AS probed_file_bytes,p.source_mtime_ns AS probed_mtime_ns,p.evidence_id AS probe_evidence_id,p.error AS probe_error,
 p.format_name,p.duration_seconds AS probed_duration_seconds,p.container_duration_seconds,p.calculated_bitrate_duration_basis,p.reported_format_bitrate_bps,p.calculated_file_average_bitrate_bps,
 p.primary_video_index,p.primary_selection_basis,p.unknown_fields_json,
 v.codec_name AS video_codec,v.profile AS video_profile,v.width,v.height,v.pixel_format,v.avg_frame_rate,v.avg_fps,
 v.reported_bitrate_bps AS video_reported_bitrate_bps,v.bitrate_basis AS video_bitrate_basis,
 (SELECT count(*) FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type='video') AS video_stream_count,
 (SELECT count(*) FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type='audio') AS audio_stream_count,
 (SELECT count(*) FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type NOT IN ('video','audio')) AS other_stream_count,
 (SELECT json_group_array(s.codec_name) FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type='audio') AS audio_codecs_json,
 (SELECT json_group_array(s.reported_bitrate_bps) FROM media_streams s WHERE s.probe_id=p.id AND s.codec_type='audio') AS audio_reported_bitrates_bps_json,
 CASE WHEN EXISTS(SELECT 1 FROM catalog_metadata m WHERE m.output_id=f.id AND m.method='bmff-metadata-byte-ranges-v2' AND m.observation_state='archive_verified') THEN 'v2_archive_verified'
 WHEN EXISTS(SELECT 1 FROM catalog_compression c WHERE c.output_id=f.id) THEN 'legacy_or_unverified' ELSE 'not_a_recorded_compression_output' END AS metadata_preservation_state,
 (SELECT json_group_array(m.path) FROM catalog_metadata m WHERE m.output_id=f.id) AS metadata_archive_paths_json,
 (SELECT max(m.observed_at) FROM catalog_metadata m WHERE m.output_id=f.id AND m.observation_state='archive_verified') AS metadata_archive_checked_at,
 (SELECT max(m.cloud_artifact_last_verified_at) FROM catalog_metadata m WHERE m.output_id=f.id) AS metadata_archive_cloud_last_verified_at
 FROM files f LEFT JOIN timeline t ON t.file_id=f.id LEFT JOIN catalog_latest_probe p ON p.file_id=f.id
 LEFT JOIN media_streams v ON v.probe_id=p.id AND v.stream_index=p.primary_video_index;
'''


PLACES = '''
CREATE VIEW IF NOT EXISTS catalog_places(file_id,place,label,path,state,observed_at,basis) AS
 WITH volumes AS (
   SELECT j.key AS volume,j.value AS info FROM settings s,json_each(s.value) j
   WHERE s.key='windows_inventory_volumes'
 ), observations AS (
   SELECT reference AS path,json_extract(payload,'$.observed_at') AS stamp,
          json_extract(payload,'$.basis') AS basis,json_extract(payload,'$.place') AS place,
          row_number() OVER (PARTITION BY reference,json_extract(payload,'$.observed_at')
                             ORDER BY recorded_at DESC,id) AS position
   FROM evidence WHERE kind='windows_inventory'
 )
 SELECT l.file_id,coalesce(o.place,json_extract(v.info,'$.place'),CASE WHEN l.path LIKE 'qingsave://%/windows/%' THEN 'windows_desktop'
     WHEN l.path LIKE '/Volumes/%' OR l.path LIKE 'qingsave://%/macos//Volumes/%' THEN 'mac_drive' ELSE 'unknown' END),
   coalesce(json_extract(v.info,'$.label'),l.volume_label,'unknown'),l.path,l.availability,l.last_checked,
   CASE WHEN l.availability='missing' THEN 'absent on scan'
        WHEN l.availability='deleted' THEN 'local cleanup'
        ELSE coalesce(o.basis,'filesystem observation') END
 FROM distinct_locations l LEFT JOIN volumes v ON v.volume=l.volume
 LEFT JOIN observations o ON o.path=l.path AND o.stamp=l.last_checked AND o.position=1
 WHERE l.availability IN ('present','missing','deleted')
 AND (o.place IS NOT 'sd_card' OR NOT EXISTS (
   SELECT 1 FROM evidence e JOIN files f ON f.id=l.file_id
   WHERE e.kind='camera_import' AND julianday(json_extract(e.payload,'$.verified_at'))>=julianday(l.last_checked)
   AND (json_extract(e.payload,'$.sha256')=f.sha256 OR
        (replace(json_extract(e.payload,'$.relative'),char(92),'/')=l.path_relative_to_volume
         AND json_extract(e.payload,'$.size')=l.size AND json_extract(e.payload,'$.mtime_ns')=l.mtime_ns))))
 UNION ALL
 SELECT file_id,CASE WHEN '/'||cloud_folder LIKE '%/隐藏空间/%' THEN 'baidu_private' ELSE 'unknown' END,
   'Baidu',rtrim(cloud_folder,'/')||'/'||name,
   CASE WHEN verification_scope='count_and_bytes_only' THEN 'verified' ELSE 'reported' END,checked_at,
   CASE WHEN verification_scope='count_and_bytes_only' THEN 'folder count and bytes' ELSE state END
 FROM catalog_cloud WHERE state IN ('queued','uploading','paused','client_completed','cloud_verified')
'''


def initialize(c):
    # executescript would implicitly commit a caller's import transaction.
    for statement in SCHEMA.split(';'):
        c.execute(statement)
    columns={r[1] for r in c.execute('PRAGMA table_info(media_probes)')}
    if 'container_duration_seconds' not in columns:
        c.execute('ALTER TABLE media_probes ADD COLUMN container_duration_seconds REAL')
        c.execute('ALTER TABLE media_probes ADD COLUMN calculated_bitrate_duration_basis TEXT')
        for r in c.execute('SELECT id,source_size,duration_seconds,raw_probe_json FROM media_probes').fetchall():
            cd=number(json.loads(r['raw_probe_json']).get('format',{}).get('duration'));den=cd or r['duration_seconds']
            c.execute('UPDATE media_probes SET container_duration_seconds=?,calculated_file_average_bitrate_bps=?,calculated_bitrate_duration_basis=? WHERE id=?',(cd,r['source_size']*8/den if r['source_size'] and den else None,'format_duration' if cd else ('primary_video_duration_fallback' if den else 'unknown'),r['id']))
    prior=c.execute("SELECT value FROM settings WHERE key='catalog_schema_version'").fetchone()
    if not prior or prior[0]!='7' or not c.execute("SELECT 1 FROM sqlite_master WHERE name='catalog_files' AND sql LIKE '%qingsave:%'").fetchone():
        c.execute('DROP VIEW IF EXISTS catalog_places')
        for statement in VIEWS.split(';'):
            c.execute(statement)
        c.execute("INSERT OR REPLACE INTO settings VALUES('catalog_schema_version','7')")
    c.execute(PLACES)
    descriptions={
        'catalog_places':'Dated local, Windows, camera card and cloud evidence. Offline is not missing.',
        'catalog_files':'One row per file identity, not one row per recording or physical copy. Nullable facts are unknown. Compression evidence never derives from codec/bitrate alone.',
        'catalog_streams':'All streams of latest probe, including OSV fisheye pictures, camera data and timecode. Bitrates are reported bits/second; NULL is unknown, not zero.',
        'catalog_tags':'Every tag returned by ffprobe, indexed by file, format/stream scope and name. Complete binary source preservation is a separate metadata archive claim.',
        'catalog_locations':'Current stored observations and path history; last_checked is mandatory context. This is not a real-time disk mount test. Relative paths permit cross-platform lookup.',
        'catalog_cloud':'Immutable per-file cloud observations. count_and_bytes_only verifies the folder snapshot membership/size, never the cloud content hash or perpetual availability.',
        'catalog_relationships':'Source/output links with evidence. A compressed derivative cloud backup is not a byte-identical cloud copy of its original.',
        'catalog_metadata':'Recorded companion archive identity and last archive-only verification. source_verified_at may be unknown for legacy records.',
        'catalog_cloud_artifacts':'All snapshot members, including source metadata ZIP and verification JSON. expected_local_sha256 is from the local manifest, not a cloud hash measurement. Correlated archive proof remains folder count/bytes only.',
        'bitrate_units':'All *_bps values are bits per second. reported_format_bitrate is a container average, not video bitrate. calculated_file_average_bitrate=8*bytes/format.duration includes audio/data/overhead; if format duration is unavailable, the explicitly labelled primary_video_duration_fallback is only an estimate. Never substitutes for unknown video bitrate.',
        'historical_unknowns':'Deleted/offline files retain observed historical facts. Missing codec/fps/bitrate remains NULL with unknown_fields_json; no values are copied from another file or camera.',
        'measurement_timestamps':'probe_observed_at is catalogue/evidence observation time. probe_measured_at is only the actual known ffprobe capture time; NULL plus measured_at_basis means no original capture timestamp. Retained probes never become fresh measurements.',
        'catalog_latest_probe':'Preferred latest informative observation: actual captured/failed probes first, then a video-codec-bearing retained observation, then empty/limited snapshots. Within a tier use measured_at if known, otherwise evidence observation time. Thus normalization of an empty historical snapshot never erases retained specifications. All observations remain in media_probes.',
        'compression_semantics':'is_qingsave_compressed means a validated-record QingSave derivative, including video stream-copy outputs; video_transcoded is separately tri-state. latest_content_validation_state/checked_at describe stored byte checks, not live validity. recorded_role and name-only classification are not compression proof.',
    }
    c.executemany('INSERT OR REPLACE INTO catalog_dictionary VALUES(?,?)',descriptions.items())


def number(value,integer=False):
    try:
        n=float(value)
        return (int(n) if integer else n) if math.isfinite(n) and n>0 else None
    except (ValueError,TypeError,OverflowError):return None


def rate(value):
    try:
        n=float(Fraction(str(value)))
        return n if math.isfinite(n) and n>0 else None
    except (ValueError,ZeroDivisionError,TypeError):return None


def ingest(c,file_id,evidence_id,probe,observed_at,source_kind,source_path=None,size=None,mtime_ns=None,error=None,measured_at=None,measured_at_basis='unknown_original_capture_time'):
    probe=probe or {};fmt=probe.get('format') or {};streams=probe.get('streams') or []
    videos=[(i,s) for i,s in enumerate(streams) if s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic')]
    main=max(videos,key=lambda pair:(int(pair[1].get('width',0))*int(pair[1].get('height',0)),bool(pair[1].get('disposition',{}).get('default')),int(pair[1].get('bit_rate',0) or 0))) if videos else None
    primary=(main[1].get('index',main[0]) if main else None)
    duration=number((main[1].get('duration') if main else None)) or number(fmt.get('duration'))
    container_duration=number(fmt.get('duration'));denominator=container_duration or duration
    size=number(size,True) or number(fmt.get('size'),True)
    unknown={}
    for key,value in [('video_codec',main[1].get('codec_name') if main else None),('width',number(main[1].get('width')) if main else None),('height',number(main[1].get('height')) if main else None),('avg_fps',rate(main[1].get('avg_frame_rate')) if main else None),('video_bitrate',number(main[1].get('bit_rate')) if main else None),('duration',duration)]:
        if value is None:unknown[key]='not present in this file probe; not inferred from other files'
    unknown.update(probe.get('_catalog_unknown_reasons',{}))
    state='unreadable' if error else ('not_observed' if not probe else ('readable' if main and main[1].get('codec_name') and duration else 'partial'))
    identity=json.dumps([file_id,evidence_id,probe,source_kind,source_path,size,mtime_ns,error,measured_at],sort_keys=True,ensure_ascii=False)
    pid=hashlib.sha256(identity.encode()).hexdigest()
    values=(pid,file_id,evidence_id,observed_at,source_kind,source_path,size,mtime_ns,state,error,fmt.get('format_name'),duration,number(fmt.get('bit_rate'),True),(size*8/denominator if size and denominator else None),primary,'largest non-attached picture by resolution, then default disposition, then reported bitrate' if main else None,json.dumps(unknown),json.dumps(probe,ensure_ascii=False),measured_at,measured_at_basis,container_duration,'format_duration' if container_duration else ('primary_video_duration_fallback' if duration else 'unknown'))
    c.execute('INSERT OR IGNORE INTO media_probes VALUES('+','.join('?' for _ in values)+')',values)
    for pos,s in enumerate(streams):
        index=s.get('index',pos);bitrate=number(s.get('bit_rate'),True);basis='ffprobe_reported_stream' if bitrate else 'unknown_not_substituted'
        values=(pid,index,s.get('codec_type'),s.get('codec_name'),s.get('codec_long_name'),s.get('codec_tag_string'),s.get('profile'),s.get('level'),s.get('width'),s.get('height'),s.get('pix_fmt'),s.get('avg_frame_rate'),rate(s.get('avg_frame_rate')),s.get('r_frame_rate'),s.get('time_base'),number(s.get('duration')),bitrate,basis,number(s.get('sample_rate'),True),s.get('channels'),s.get('channel_layout'),number(s.get('nb_frames'),True),s.get('color_space'),s.get('color_transfer'),s.get('color_primaries'),int(bool(s.get('disposition',{}).get('attached_pic'))),json.dumps(s.get('disposition',{})),json.dumps(s.get('side_data_list',[]),ensure_ascii=False))
        c.execute('INSERT OR IGNORE INTO media_streams VALUES('+','.join('?' for _ in values)+')',values)
        for key,value in s.get('tags',{}).items():c.execute('INSERT OR IGNORE INTO media_tags VALUES(?,?,?,?,?)',(pid,'stream',index,key,str(value)))
    for key,value in fmt.get('tags',{}).items():c.execute('INSERT OR IGNORE INTO media_tags VALUES(?,?,?,?,?)',(pid,'format',-1,key,str(value)))
    return pid
