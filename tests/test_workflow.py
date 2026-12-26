import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / 'scripts' / 'media_metainfo.py'


@unittest.skipUnless(importlib.util.find_spec('PIL') and shutil.which('exiftool'), 'needs Pillow and ExifTool')
class WorkflowTests(unittest.TestCase):
    def setUp(self):
        from PIL import Image
        self.root = Path(tempfile.mkdtemp(prefix='jk-delivery-')).resolve()
        self.addCleanup(self.root.rmdir)
        self.source = self.new_path('00-封面.png')
        Image.new('RGB', (4, 4), 'blue').save(self.source)
        self.config = self.new_path('draft.json')
        self.plan = self.new_path('plan.json')
        self.out = self.root / 'output'

    def new_path(self, name):
        path = self.root / name
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, '-B', str(SCRIPT), *args], cwd=self.root,
                                text=True, capture_output=True, timeout=45)
        self.assertEqual(result.returncode, code, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def test_delivery_and_confirmed_copy(self):
        options = ['--page-from-filename', '--expected-pages', '0-0', '--require', 'creator,source,rights,asset_id']
        md = self.new_path('inventory.md')
        report = self.cli('inventory', self.source, *options, '--markdown', md, code=1)
        self.assertEqual(report['delivery_status'], 'FAIL')
        self.assertIn('FAIL', md.read_text())
        self.assertIsNone(self.cli('inventory', self.source)['delivery_status'])
        summary = self.cli('init-config', self.source, '--page-from-filename', '--output', self.config)
        self.assertEqual(summary['files'][0]['suggested_page'], '00')
        cfg = json.loads(self.config.read_text())
        entry = cfg['per_file'][0]
        self.assertEqual(entry['set'], {})
        self.assertEqual(entry['review']['evidence'], '')
        digest = hashlib.sha256(self.source.read_bytes()).hexdigest()
        self.assertEqual(entry['review']['input_sha256'], digest)
        self.cli('plan', self.config, code=2)
        entry['review'].update(kind='non_person', people_scope='none', evidence='合成色块')
        entry['set'].update(creator=['示例'], source_credits='测试', rights='素材示例', asset_id='0001', page='00')
        self.config.write_text(json.dumps(cfg))
        plan = self.cli('plan', self.config, '--report', self.plan)
        apply = ['apply', self.config, '--confirmed-plan', self.plan]
        original_config = self.config.read_text()
        for field, changed in [('output_dir', 'other'), ('storage', 'sidecar'), ('set', {'title': '额外写入'})]:
            with self.subTest(field=field):
                self.config.write_text(json.dumps({**cfg, field: changed}))
                self.assertIn('确认', self.cli(*apply, code=2)['error'])
                self.assertFalse(self.out.exists())
                self.assertFalse((self.root / 'other').exists())
        self.config.write_text(original_config)
        self.plan.write_text(json.dumps({**plan, 'plans': []}))
        self.cli(*apply, code=2)
        self.assertFalse(self.out.exists())
        self.plan.write_text(json.dumps(plan))
        self.addCleanup(self.out.rmdir)
        dest = self.new_path('output/' + self.source.name)
        result = self.cli(*apply)
        self.assertTrue(result['completed'])
        self.assertEqual(digest, hashlib.sha256(self.source.read_bytes()).hexdigest())
        report = self.cli('inventory', self.out, *options)
        self.assertEqual(report['delivery_status'], 'PASS')
        self.assertEqual(report['files'][0]['asset_id'], '0001')
        self.assertEqual(report['files'][0]['page_source'], 'embedded')
        cfg.update(inputs=[str(dest)], output_dir='other', remove=['rights'])
        entry['path'] = str(dest)
        entry['review']['input_sha256'] = result['results'][0]['output_sha256']
        entry['set'] = {}
        self.config.write_text(json.dumps(cfg))
        change = self.cli('plan', self.config)['plans'][0]['changes']['rights']
        self.assertEqual(change, {'operation': 'remove', 'before': '素材示例', 'after': None})

    def test_invalid_rules_and_output_conflicts_do_not_write(self):
        self.cli('inventory', self.source, '--require', 'unknown', code=2)
        self.cli('inventory', self.source, '--report', self.plan, '--markdown', self.plan, code=2)
        self.assertFalse(self.plan.exists())
        self.config.write_text('existing')
        self.cli('init-config', self.source, '--output', self.config, code=2)
        self.assertEqual(self.config.read_text(), 'existing')

    def test_partial_read_retains_successful_rows(self):
        broken = self.new_path('01.png')
        broken.write_bytes(b'bad')
        for cmd in ['inspect', 'precheck']:
            report = self.cli(cmd, self.root, code=2)
            self.assertEqual(report['status'], 'partial')
            self.assertTrue(report['files'][0]['metadata_precheck_complete'])
            self.assertTrue(report['files'][1]['read_issues'])
        report = self.cli('inventory', self.root, '--require', 'creator', code=2)
        self.assertEqual(report['delivery_status'], 'INCOMPLETE')
        self.assertEqual(report['missing_creator'], [str(self.source)])
        self.assertEqual(len(report['unreadable']), 1)


if __name__ == '__main__':
    unittest.main()
