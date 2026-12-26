"""Read-only catalogue health report."""
import argparse
import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from catalog_sync import catalog_health

if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--db',required=True)
    parser.add_argument('--list',action='store_true')
    args=parser.parse_args()
    report=catalog_health(args.db,args.list)
    if not args.list:
        for device in report['devices']:
            device.pop('device_id')
    print('Originals for which no surviving copy is recorded, by month and recorded output status')
    print(json.dumps(report,ensure_ascii=False,indent=2))
