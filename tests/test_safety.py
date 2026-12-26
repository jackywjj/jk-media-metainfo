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

    def check_embedding(self, job, **preserved):
        before = media.sha(job['source'])
        job['review']['input_sha256'] = before
        plan = media.plan_job(job, self.args)
        self.assertTrue(plan['ready'], plan['issues'])
        result = media.apply_job(job, plan, self.args)
        self.assertEqual(result['status'], 'embedded_verified')
        self.assertEqual(media.sha(job['source']), before)
        self.assertEqual(media.inspect(job['dest'], self.args)['metadata'], {**preserved, **job['set']})
        self.assertEqual(media.content_signature(job['source'], self.args),
                         media.content_signature(job['dest'], self.args))

    @unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
    def test_png_embedding(self):
        from PIL import Image
        job = self.job('.png')
        Image.new('RGBA', (16, 16), (45, 80, 140, 128)).save(job['source'])
        self.check_embedding(job)

    @unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
    def test_png_replaces_existing_lists(self):
        from PIL import Image
        job = self.job('.png')
        Image.new('RGB', (16, 16), 'blue').save(job['source'])
        original = {'creator': ['旧甲', '旧乙'], 'keywords': ['旧词', '旧图'], 'title': '保留标题'}
        media.write_exif(job['source'], {'set': original, 'remove': []}, self.args)
        self.assertEqual(media.inspect(job['source'], self.args)['metadata'], original)
        job['set'] = {'creator': ['新乙', '新甲'], 'keywords': ['天空', '蓝色']}
        self.check_embedding(job, title=original['title'])

    @unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
    def test_webp_first_xmp(self):
        from PIL import Image, features
        if not features.check('webp'):
            self.skipTest('needs Pillow WebP support')
        for lossless in (False, True):
            for mode, color in [('RGB', 'blue'), ('RGBA', (45, 80, 140, 128))]:
                with self.subTest(lossless=lossless, mode=mode):
                    job = self.job(f'.{mode}.{lossless}.webp')
                    Image.new(mode, (16, 16), color).save(job['source'], lossless=lossless)
                    self.check_embedding(job)

    @unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
    def test_webp_unexpected_flag_is_rejected(self):
        from PIL import Image, features
        if not features.check('webp'):
            self.skipTest('needs Pillow WebP support')
        job = self.job('.webp')
        Image.new('RGB', (16, 16), 'blue').save(job['source'])
        read_exif = media.read_exif

        def changed_flags(path, args):
            raw = read_exif(path, args)
            if path == job['dest']:
                raw['RIFF:WebP_Flags'] = 'XMP, Animation'
            return raw

        with patch.object(media, 'read_exif', side_effect=changed_flags):
            with self.assertRaisesRegex(media.Refused, 'RIFF:WebP_Flags'):
                self.check_embedding(job)

    @unittest.skipUnless(shutil.which('ffmpeg') and shutil.which('ffprobe') and shutil.which('exiftool'),
                         'needs ffmpeg, ffprobe and ExifTool')
    def test_mp4_embedding(self):
        job = self.job('.mp4')
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=32x32:r=10:d=0.3',
                        '-c:v', 'mpeg4', str(job['source'])], check=True, timeout=30)
        self.check_embedding(job)

    @unittest.skipUnless(all(shutil.which(tool) for tool in
                             ('ffmpeg', 'ffprobe', 'exiftool', 'mkvextract', 'mkvpropedit')),
                         'needs FFmpeg, ExifTool and MKVToolNix')
    def test_mkv_preserves_tracks_and_existing_tags(self):
        job = self.job('.mkv')
        self.addCleanup(job['dest'].with_suffix('.mkv.tags.xml').unlink, missing_ok=True)
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=32x32:r=10:d=0.5',
                        '-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=mono:d=0.5',
                        '-c:v', 'mpeg4', '-c:a', 'pcm_s16le', '-metadata', 'comment=keep-original',
                        '-metadata:s:a:0', 'language=zho', str(job['source'])], check=True, timeout=30)
        self.check_embedding(job)
        tracks = media.video_info(job['dest'], self.args)['streams']
        self.assertEqual([s['codec_type'] for s in tracks], ['video', 'audio'])
        self.assertEqual(tracks[1]['tags']['language'], 'zho')
        root, stored = media.mkv_metadata(job['dest'], self.args)
        self.assertEqual(stored, job['set'])
        self.assertIn('keep-original', [node.text for node in root.iter('String')])

        # Replacing an existing JK_METAINFO record must not leave an empty Tag.
        second = self.job('.second.mkv')
        second.update(source=job['dest'], set={'creator': ['丙']}, remove=['title'])
        self.addCleanup(second['dest'].with_suffix('.mkv.tags.xml').unlink, missing_ok=True)
        self.check_embedding(second)
        root, _ = media.mkv_metadata(second['dest'], self.args)
        self.assertEqual([node.text for node in root.iter('Name')].count('JK_METAINFO'), 1)


if __name__ == '__main__':
    unittest.main()
