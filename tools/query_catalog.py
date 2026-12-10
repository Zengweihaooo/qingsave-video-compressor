"""Read-only catalogue lookup, independent of QingSave server or video files."""
import argparse,json,sqlite3
from pathlib import Path

def main():
 p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,required=True);p.add_argument('--search',default='');p.add_argument('--file-id');p.add_argument('--local',action='store_true');p.add_argument('--streams',action='store_true');p.add_argument('--tags',action='store_true');p.add_argument('--limit',type=int,default=25)
 a=p.parse_args();c=sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True);c.row_factory=sqlite3.Row;c.execute('PRAGMA query_only=ON')
 if a.streams or a.tags:
  if not a.file_id:p.error('--streams/--tags require --file-id')
  table='catalog_tags' if a.tags else 'catalog_streams';sql='SELECT * FROM '+table+' WHERE file_id=? LIMIT ?';args=[a.file_id,max(1,min(a.limit,1000))]
 else:
  where=[];args=[]
  if a.file_id:where.append('file_id=?');args.append(a.file_id)
  if a.search:where.append('(original_camera_filename LIKE ? OR all_local_paths_json LIKE ? OR camera_model LIKE ? OR filename_recorded_time LIKE ?)');args.extend(['%'+a.search+'%']*4)
  if a.local:where.append('observed_present_copy_count>0')
  sql='SELECT * FROM catalog_files'+(' WHERE '+' AND '.join(where) if where else '')+' ORDER BY filename_recorded_time DESC LIMIT ?';args.append(max(1,min(a.limit,1000)))
 rows=[dict(r) for r in c.execute(sql,args)];c.close();print(json.dumps({'database':str(a.db),'read_only':True,'rows':rows},ensure_ascii=False,indent=2))
if __name__=='__main__':main()
