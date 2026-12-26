import argparse
import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / 'scripts'
spec = importlib.util.spec_from_file_location('media', scripts / 'media_metainfo.py')
media = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(scripts), *sys.path]):
    spec.loader.exec_module(media)


class WriteSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix='jk-media-test-')).resolve()
        self.addCleanup(self.root.rmdir)
        self.args = argparse.Namespace()

    def job(self, suffix, storage='embedded'):
        src = self.root / ('测试素材' + suffix)
        dest = self.root / ('副本' + suffix if storage == 'embedded' else src.name + '.metadata.json')
        self.addCleanup(src.unlink, missing_ok=True)
        self.addCleanup(dest.unlink, missing_ok=True)
        return {'source': src, 'dest': dest, 'storage': storage,
                'set': {'title': '测试标题', 'creator': ['甲', '乙']}, 'remove': [],
                'review': {'kind': 'non_person', 'people_scope': 'none', 'basis': 'user',
                           'evidence': '本地合成的纯色测试素材'}}

    def test_exiftool_warning_blocks_embedding(self):
        job = self.job('.mp4')
        job['source'].touch()
        job['review']['input_sha256'] = media.sha(job['source'])
        raw = {'File:MIMEType': 'video/mp4', 'ExifTool:Warning': 'Incomplete metadata'}
        with patch.object(media, 'read_exif', return_value=raw), patch.object(media, 'executable', return_value='tool'):
            plan = media.plan_job(job, self.args)
        self.assertFalse(plan['ready'])
        self.assertFalse(plan['metadata_precheck_complete'])
        self.assertFalse(job['dest'].exists())

    def test_mkv_xml_conflict_blocks_plan(self):
        job = self.job('.mkv')
        job['source'].touch()
        job['review']['input_sha256'] = media.sha(job['source'])
        xml = job['dest'].with_name(job['dest'].name + '.tags.xml')
        self.addCleanup(xml.unlink, missing_ok=True)
        raw = {'File:MIMEType': 'video/x-matroska'}
        with (patch.object(media, 'read_exif', return_value=raw),
              patch.object(media, 'executable', return_value='tool'),
              patch.object(media, 'mkv_metadata', return_value=(None, {}))):
            self.assertTrue(media.plan_job(job, self.args)['ready'])
            xml.touch()
            self.assertFalse(media.plan_job(job, self.args)['ready'])
        self.assertFalse(job['dest'].exists())

    def test_sidecar_rejects_source_change_during_save(self):
        job = self.job('.png', storage='sidecar')
        job['source'].touch()
        digest = media.sha(job['source'])
        job['review']['input_sha256'] = digest
        with patch.object(media, 'sha', side_effect=lambda path: '0' * 64 if job['dest'].exists() else digest):
            with self.assertRaises(media.Refused):
                media.apply_job(job, {'input_sha256': digest}, self.args)
        self.assertTrue(job['dest'].exists())

    def check_embedding(self, job):
        before = media.sha(job['source'])
        job['review']['input_sha256'] = before
        plan = media.plan_job(job, self.args)
        self.assertTrue(plan['ready'], plan['issues'])
        result = media.apply_job(job, plan, self.args)
        self.assertEqual(result['status'], 'embedded_verified')
        self.assertEqual(media.sha(job['source']), before)
        self.assertEqual(media.inspect(job['dest'], self.args)['metadata'], job['set'])
        self.assertEqual(media.content_signature(job['source'], self.args),
                         media.content_signature(job['dest'], self.args))

    @unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
    def test_png_embedding(self):
        from PIL import Image
        job = self.job('.png')
        Image.new('RGBA', (16, 16), (45, 80, 140, 128)).save(job['source'])
        self.check_embedding(job)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe') and shutil.which('exiftool'),
                         'needs ffmpeg, ffprobe and ExifTool')
    def test_mp4_embedding(self):
        job = self.job('.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=32x32:r=10:d=0.3',
                        '-c:v', 'mpeg4', str(job['source'])], check=True, timeout=30)
        self.check_embedding(job)


if __name__ == '__main__':
    unittest.main()
