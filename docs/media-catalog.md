# Independent media catalogue queries

The SQLite file is private user data and is never part of the Git repository. The
catalogue works without the QingSave service, original videos, or this chat.
Use SQLite with JSON1/window functions (included in the supported Python runtime).
Open a read-only connection and inspect `catalog_dictionary` for field semantics.

```sh
python tools/query_catalog.py --db upload-management.sqlite3 --local --limit 10
python tools/query_catalog.py --db upload-management.sqlite3 --search CAM_
python tools/query_catalog.py --db upload-management.sqlite3 --file-id FILE_ID --streams
```

## Data contract

- `catalog_files`: one row per content/path identity, not per recording or physical
  copy. Paths, camera, compression evidence, stream summary, times, cloud
  observations, cleanup and metadata-package status are independently queryable.
- `catalog_locations`: all current/historical paths, relative volume paths,
  availability and `last_checked`. Stored observations are not live mount checks.
- `catalog_streams`: every video/audio/data/timecode stream; the primary video is
  selected by resolution, non-attached picture status, default flag and bitrate.
  OSV secondary fisheye pictures are retained as separate streams.
- `catalog_tags`: every tag returned in the saved FFprobe result. Source metadata
  binary completeness is established by the companion archive, not tag count.
- `catalog_compression`, `catalog_relationships`: source/output evidence, settings,
  stream-copy versus video reencoding and output cloud proof.
- `catalog_cloud`: immutable video observations; `catalog_cloud_artifacts` includes
  JSON and metadata ZIP members. Both expose the evidence and exact folder count
  and byte scope. `expected_local_sha256` is never a measured cloud hash.
- `catalog_metadata`: archive name/path/SHA/method, declared source check,
  archive-only readback observation, time and associated cloud-member proof.

`is_qingsave_compressed=1` means a QingSave derivative with a verified compression
record; `video_transcoded=0` explicitly identifies stream-copy. A filename, HEVC
codec or low bitrate alone is insufficient. Name-only and queue-reported states
remain distinct. `NULL` means unknown. Original camera encodes are themselves
compressed formats; this field specifically means QingSave processing.

All bitrates are **bits/second**. Stream-reported video bitrate, stream-reported
individual audio bitrates, container-reported average and calculated file average
are separate fields. The latter is `8*file_bytes/format.duration`, including audio,
data and overhead. If only main-video duration exists, its labelled fallback is
an estimate. Missing video bitrate is never filled with the container average.
Requested rate control/CRF/CQ is saved separately in compression parameters.

`probe_observed_at` records catalogue/evidence observation time. `probe_measured_at`
is the original known FFprobe capture time; unknown legacy capture times remain
NULL. Old evidence/cache imports do not masquerade as fresh disk reads. Rounded
legacy library-cache bitrate has ambiguous stream/container meaning and is kept
only as an explicitly named raw tag; it is never promoted to video bitrate.

Camera clock and suggested local travel time stay separate with their evidence
and confidence. Inferred geography is not confirmed GPS. Embedded creation time
is an observation and is not silently treated as calibrated recording time.
Deleted originals retain evidence; a cloud copy of a compressed derivative is
not a byte-identical cloud copy of its source.

## Standalone SQL examples

Find all locally observed files and their independent media facts:

```sql
SELECT file_id, original_camera_filename, camera_model, compression_state,
       is_qingsave_compressed, video_transcoded, video_codec, width, height,
       avg_fps, video_reported_bitrate_bps, reported_format_bitrate_bps,
       calculated_file_average_bitrate_bps, calculated_bitrate_duration_basis,
       audio_codecs_json, audio_reported_bitrates_bps_json,
       local_last_checked, probe_measured_at, probe_measured_at_basis
FROM catalog_files WHERE observed_present_copy_count > 0;
```

Find a filename/path, then use its exact file ID for all follow-up lookups:

```sql
SELECT * FROM catalog_files
WHERE original_camera_filename LIKE '%CAM_%'
   OR all_local_paths_json LIKE '%SEARCH_TEXT%';
SELECT * FROM catalog_streams WHERE file_id = 'FILE_ID';
SELECT * FROM catalog_tags WHERE file_id = 'FILE_ID';
SELECT * FROM catalog_locations WHERE file_id = 'FILE_ID';
SELECT * FROM catalog_compression
WHERE source_id = 'FILE_ID' OR output_id = 'FILE_ID';
```

Unknown bitrate/codec and broken-file triage:

```sql
SELECT file_id, all_local_paths_json, probe_state, probe_error,
       unknown_fields_json, timeline_missing_reason
FROM catalog_files
WHERE observed_present_copy_count > 0
  AND (video_reported_bitrate_bps IS NULL OR video_codec IS NULL
       OR recording_end_camera IS NULL);
```

Check source cleanup against verified *derivative* backup:

```sql
SELECT s.file_id, s.original_camera_filename, s.last_removed_at,
       r.output_id, o.cloud_paths_json, o.cloud_last_verified_at
FROM catalog_files s JOIN catalog_relationships r ON r.source_id=s.file_id
JOIN catalog_files o ON o.file_id=r.output_id
WHERE s.explicit_local_removal_events>0
  AND r.output_verified_cloud_observations>0;
```

Verify that a metadata archive was included in a verified cloud snapshot:

```sql
SELECT output_id, path, method, expected_sha256, observation_state,
       source_verified_at, observed_at, verified_cloud_artifact_observations,
       cloud_artifact_last_verified_at
FROM catalog_metadata;
SELECT * FROM catalog_cloud_artifacts
WHERE name LIKE '%.source-metadata.zip';
```

A missing historical codec/rate/package remains unknown until actual retained
measurement evidence can be supplied. The database never fabricates facts merely
to make coverage percentages look complete. `PRAGMA quick_check` and
`PRAGMA foreign_key_check` are useful integrity checks before copying a snapshot.

## Windows inventory and places

Use Python 3.10+ in the program directory. These PowerShell examples use
illustrative drive letters. Keep manifests private and outside video folders.
The first command scans all fixed drives. Repeat it to reuse cached measurements.

```powershell
py -3 windows_inventory.py --output .\inventory\manifest.json --max-seconds 1800
py -3 windows_inventory.py H:\ --place mechanical_drive --hash --output .\inventory\hdd.json
py -3 windows_inventory.py D:\ H:\ --place H:\=mechanical_drive --exclude D:\Games --output .\inventory\selected.json
py -3 windows_inventory.py E:\ --place sd_card --output .\inventory\card.json
```

The scanner reads local media, caches by serial, relative path, bytes and mtime
under %LOCALAPPDATA%\QingSave\inventory-v1, and finishes the current file before
stopping. The time limit is soft, especially with full hashing. A rerun walks
the tree again. Omit the limit for a final full pass. No probe executable means
a recorded error. A sample hash never establishes identity. USB media type can
remain unknown. Only a detected HDD or an explicit override selects
mechanical_drive. Use sd_card only for an observed mounted camera card.

Transfer the JSON privately to the catalogue host. Use the same command with
--apply after reviewing counts. Omit --db for the normal app data directory.

```sh
python3 tools/import_windows_inventory.py manifest.json --db upload-management.sqlite3
python3 tools/import_windows_inventory.py manifest.json --db upload-management.sqlite3 --apply
```

Before changes, Ledger makes a checked SQLite backup under
`inventory-backups/<id>/.qingsave/upload-management/` beside the catalogue.
For recovery, stop the app and open that snapshot separately before restoring
with SQLite backup. Replayed and older volume observations are ignored. Only a
complete volume walk without custom exclusions or traversal errors can advance
missing state. Unknown serials and ambiguous matches are counted and skipped.
Matching uses role and SHA-256 first, then original camera name plus exact bytes
when either hash is absent. Matching stays within one role. A DJI counter
or timestamp alone never links a derivative to its source.

Each scan reclassifies cached measurements. Counts include `obs` separately
and `other_date` as a subset of `other`. Only recordings enter by default.
Add `--include-class obs` to preview or apply OBS entries, including from the
same latest manifest after a default import. A missing camera timezone leaves
the clock reading and duration intact without asserting a UTC instant.

Check sqlite_master for the view before querying older catalogues.
`catalog_places(file_id,place,label,path,state,observed_at,basis)` combines
mac_drive, windows_desktop, mechanical_drive, sd_card, baidu_private and unknown.
Present, missing and deleted are dated observations. Offline locations remain in
catalog_locations. Cloud snapshots can be reported or verified (count and bytes).
Card presence requires an explicit scan with no later matching copy receipt.
Windows URIs are observations only and excluded from local file operations.
