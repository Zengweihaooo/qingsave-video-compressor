"""Portable-package manifest and timezone fallback without a Windows host."""
import datetime as dt
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import video_timeline as timeline
spec=importlib.util.spec_from_file_location('windows_builder',Path(__file__).with_name('build-windows.py'));builder=importlib.util.module_from_spec(spec);spec.loader.exec_module(builder)
class PackageTest(unittest.TestCase):
 def test_required_new_modules_pages_and_data_are_packaged(self):
  for name in ['catalog_sync.py','media_catalog.py','upload_manager.py','video_timeline.py','source_metadata.py','video_repair.py','上传管理.html']:self.assertIn(name,builder.APP_FILES)
  self.assertIn('docs',builder.APP_DIRS);self.assertIn('vendor',builder.APP_DIRS)
  self.assertTrue((builder.REPO/'vendor/tzdata-zoneinfo.zip').is_file())
 def test_offline_windows_fallback_computes_correct_zones(self):
  original=timeline.ZoneInfo
  class NativeUnavailable:
   def __new__(cls,*args,**kwargs):raise timeline.ZoneInfoNotFoundError('simulated missing Windows IANA data')
   from_file=original.from_file
  timeline.zone_info.cache_clear()
  try:
   with patch.object(timeline,'ZoneInfo',NativeUnavailable):
    for key,hours in [('Africa/Cairo',2),('Europe/Lisbon',0),('Europe/Athens',2),('Europe/Istanbul',3)]:
     zone=timeline.zone_info(key);self.assertEqual(dt.datetime(2026,12,5,tzinfo=zone).utcoffset(),dt.timedelta(hours=hours))
  finally:timeline.zone_info.cache_clear()
if __name__=='__main__':unittest.main(verbosity=2)
