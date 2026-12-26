import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('media', Path(__file__).parents[1] / 'scripts/media_metainfo.py')
media = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', [str(Path(__file__).parents[1] / 'scripts'), *sys.path]):
    spec.loader.exec_module(media)


class BatchTests(unittest.TestCase):
    def test_limit_and_filter(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'ignore.txt').touch()
            (root / 'nested').mkdir()
            (root / 'nested/hidden.jpg').touch()
            for i in range(512):
                (root / f'{i:03d}.JPG').touch()
            self.assertEqual(len(media.expand_inputs([root])), 512)
            (root / 'extra.MP4').touch()
            with self.assertRaises(media.Refused):
                media.expand_inputs([root])

    def test_duplicates_and_empty(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with self.assertRaises(media.Refused):
                media.expand_inputs([root])
            file = root / 'space 图片.png'
            file.touch()
            self.assertEqual(media.expand_inputs([file]), [file])
            with self.assertRaises(media.Refused):
                media.expand_inputs([root, file])

    def test_config_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / 'media').mkdir()
            file = root / 'media/one.mp4'
            file.touch()
            config = root / 'config.json'
            config.write_text(json.dumps({'version': 1, 'inputs': ['./media'],
                                         'storage': 'sidecar', 'set': {'title': 'test'},
                                         'per_file': [{'path': './media/one.mp4', 'review': {}}]}))
            jobs = media.load_config(config)
            self.assertEqual(jobs[0]['source'], file)
            self.assertEqual(jobs[0]['dest'], root / 'output/one.mp4.metadata.json')

    def test_inventory_reports_missing_and_duplicate_fields(self):
        def entry(path, metadata=None, raw=None):
            return {'path': path, 'media_type': 'image', 'input_sha256': '0' * 64,
                    'metadata': metadata or {}, 'raw_metadata': raw or {}}

        entries = [
            entry('one.png', {'creator': ['甲'], 'source_credits': '来源记录', 'page': '01', 'asset_id': 'A01'}),
            entry('two.png', {'page': '1', 'asset_id': ' A01 '}, {'PNG:Author': '乙', 'IPTC:Source': '绘本项目'}),
            entry('three.png', {'creator': [' ', ''], 'source_url': ' ', 'page': '', 'asset_id': 'a01'}),
            entry('four.png'),
            media.Refused('读取失败'),
        ]
        paths = [Path(row['path']) for row in entries[:-1]] + [Path('broken.png')]
        with patch.object(media, 'inspect', side_effect=entries):
            report = media.inventory(paths, None)

        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['missing_creator'], ['three.png', 'four.png'])
        self.assertEqual(report['missing_source'], ['three.png', 'four.png'])
        self.assertEqual(report['files_with_page'], 2)
        self.assertEqual(report['files_with_asset_id'], 3)
        self.assertEqual(report['duplicate_page'], [{'page': '1', 'files': ['one.png', 'two.png']}])
        self.assertEqual(report['duplicate_asset_id'], [{'asset_id': 'A01', 'files': ['one.png', 'two.png']}])
        self.assertEqual(report['unreadable'], [{'path': 'broken.png', 'error': '读取失败'}])

    def test_inventory_filename_pages_are_optional_and_embedded_page_takes_precedence(self):
        fixtures = {'07-封面.png': {'page': '4'}, '04.png': {}, '08_末页.png': {'page': ' '},
                    '09 正文.png': {}, 'PB-30.png': {}, '10preview.png': {}}
        paths = [Path(name) for name in fixtures]
        entries = [{'path': name, 'media_type': 'image', 'input_sha256': '0' * 64,
                    'metadata': metadata, 'raw_metadata': {}} for name, metadata in fixtures.items()]
        with patch.object(media, 'inspect', side_effect=entries):
            default_report = media.inventory(paths, None)
        with patch.object(media, 'inspect', side_effect=entries):
            report = media.inventory(paths, None, page_from_filename=True)

        self.assertFalse(default_report['page_from_filename'])
        self.assertEqual(default_report['files_with_page'], 1)
        self.assertEqual(default_report['duplicate_page'], [])
        self.assertTrue(report['page_from_filename'])
        self.assertEqual(report['files_with_page'], 4)
        self.assertEqual([(row['page'], row['page_source']) for row in report['files']],
                         [('4', 'embedded'), ('04', 'filename'), ('08', 'filename'), ('09', 'filename'),
                          (None, None), (None, None)])
        self.assertEqual(report['duplicate_page'], [{'page': '4', 'files': ['07-封面.png', '04.png']}])
        self.assertEqual(report['files_with_asset_id'], 0)


if __name__ == '__main__':
    unittest.main()
