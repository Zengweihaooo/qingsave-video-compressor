"""Timeline evidence and clock-boundary regression, using isolated data only."""
import sys
import tempfile
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from video_timeline import extract as timeline_extract
RULES={"camera_periods":[{"from":"2026-10-01","to":"2026-12-04","timezone":"Europe/Lisbon","basis":"test fixture"},{"from":"2026-12-05","timezone":"Africa/Cairo","basis":"confirmed fixture"}]}
def extract(name,probe=None):return timeline_extract(name,probe,rules=RULES)
from upload_manager import Ledger


class TimelineTests(unittest.TestCase):
    def test_filename_is_start_only(self):
        t=extract('CAM_20261127063533_0006_D.MP4')
        self.assertEqual(t['start_camera'],'2026-11-27 06:35:33')
        self.assertIsNone(t['end_camera']);self.assertIsNone(t['duration_seconds'])

    def test_video_duration_precedes_audio_padding(self):
        t=extract('20261127_235950_ORG_006.mp4',{'streams':[{'codec_type':'audio','duration':'999'},{'codec_type':'video','duration':'70.125'}],'format':{'duration':'999'}})
        self.assertEqual(t['end_camera'],'2026-11-28 00:01:00.125')
        self.assertEqual(t['duration_seconds'],70.125)

    def test_invalid_or_nonfinite_durations_stay_pending(self):
        for value in ['NaN','Infinity','-5','0',None]:
            self.assertIsNone(extract('20261127_000000.mp4',{'format':{'duration':value}})['end_camera'])
        self.assertIsNone(extract('20260230_250000.mp4',{'format':{'duration':'5'}})['start_camera'])

    def test_clock_switch_is_not_assumed(self):
        self.assertEqual(extract('20261204_120000.mp4')['timezone'],'Europe/Lisbon')
        self.assertEqual(extract('20261205_120000.mp4')['timezone'],'Africa/Cairo')
        self.assertIsNone(extract('20230805_120000.mp4')['timezone'])

    def test_dst_uses_elapsed_time(self):
        t=extract('20261025_015950.mp4',{'format':{'duration':'20'}})
        self.assertIsNone(t['end_camera'])
        self.assertEqual(t['end_candidates'],['2026-10-25 01:00:10.000','2026-10-25 02:00:10.000'])

    def test_device_metadata_wins_over_filename_and_local_clock_conversion(self):
        from video_timeline import extract as raw
        t=raw('CAM_20261205120000_0001_D.MP4',{'format':{'duration':'60','tags':{'encoder':'DJI OsmoAction3'}}},rules={**RULES,'local_periods':[{'from':'2026-12-05','timezone':'Africa/Cairo','place':'Egypt','confidence':'confirmed'}]})
        self.assertEqual(t['camera_model'],'DJI Osmo Action 3')
        self.assertEqual(t['local_start'],'2026-12-05 12:00:00+02:00')
        self.assertEqual(t['local_end'],'2026-12-05 12:01:00.000+02:00')
    def test_embedded_time_is_observation_not_assumed_camera_zone(self):
        from video_timeline import extract as raw
        t=raw('IMG_1234.MOV',{'format':{'duration':'5','tags':{'creation_time':'2026-11-09T10:00:00Z'}}},rules=RULES)
        self.assertEqual(t['end_camera'],'2026-11-09 10:00:05.000')
        self.assertIsNone(t['timezone'])
        self.assertEqual(t['start_source'],'embedded_creation_time_unverified')

    def test_measured_duration_survives_missing_file_and_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            l=Ledger(Path(tmp)/'data')
            with l.connect() as c:
                fid=l.file(c,'20261127_120000_ORG_001.mp4','original')
                other=l.file(c,'old-name.mp4','original')
            l.save_timeline(other,'20261127_120000_ORG_001.mp4',{'format':{'duration':'60'}},'saved probe')
            with l.connect() as c:l.merge_identity(c,other,fid)
            l.save_timeline(fid,'20261127_120000_ORG_001.mp4')
            t=next(r for r in l.rows() if r['id']==fid)['timeline']
            self.assertEqual(t['duration_seconds'],60)
            self.assertEqual(t['end_camera'],'2026-11-27 12:01:00.000')
            self.assertIn('录制开始_相机钟面',l.export())


if __name__=='__main__':unittest.main(verbosity=2)
