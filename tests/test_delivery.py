import importlib.util
from pathlib import Path
import unittest

spec = importlib.util.spec_from_file_location('delivery', Path(__file__).parents[1] / 'scripts/delivery.py')
delivery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delivery)


def fixture(*pages):
    rows = [{'path': f'{i}.png', 'page': page, 'page_source': 'embedded' if page else None,
             'filename_page': None, 'asset_id': None, 'has_rights': False,
             'missing_fields': [], 'input_sha256': f'{i:064x}'} for i, page in enumerate(pages)]
    return {'status': 'complete', 'count': len(rows), 'files': rows, 'unreadable': [],
            'files_with_page': sum(bool(p) for p in pages), 'files_with_asset_id': 0,
            'page_from_filename': True, 'duplicate_page': [], 'duplicate_asset_id': [],
            'missing_creator': [], 'missing_source': []}


class DeliveryTests(unittest.TestCase):
    def test_parse_and_limit(self):
        parse = delivery.parse_rules
        self.assertEqual(parse(None, None), (None, []))
        self.assertEqual(parse('00-511', 'creator, source,creator'), ((0, 511), ['creator', 'source']))
        self.assertEqual(parse('0-0', None), ((0, 0), []))
        for invalid in ['-1-4', '', '1', '0-512', '8-5', 'a-2']:
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                parse(invalid, None)
        with self.assertRaises(ValueError):
            parse(None, 'source,')

    def test_zero_padding_and_optional_fields(self):
        report = fixture('00', '1')
        report['files'][0]['filename_page'] = '0'
        report['files'][1].update(page_source='filename', filename_page='1')
        delivery.enhance(report, (0, 1), [])
        self.assertEqual(report['delivery_status'], 'PASS')
        self.assertEqual(report['delivery_rules'], {'expected_pages': [0, 1], 'required': []})
        self.assertEqual(report['page_conflicts'], [])
        self.assertEqual(report['missing_asset_id'], ['0.png', '1.png'])
        self.assertEqual(report['missing_rights'], ['0.png', '1.png'])

    def test_missing_conflicting_non_numeric_and_outside_range(self):
        report = fixture('00', '02', None, '后记', '04', '9' * 5000)
        report['files'][1]['filename_page'] = '01'
        delivery.enhance(report, (0, 3), [])
        self.assertEqual(report['delivery_status'], 'FAIL')
        self.assertEqual(report['missing_pages'], [1, 3])
        self.assertEqual(report['missing_page'], ['2.png'])
        self.assertEqual(report['non_numeric_pages'], [{'path': '3.png', 'page': '后记'}])
        self.assertEqual([row['path'] for row in report['out_of_range']], ['4.png', '5.png'])
        self.assertEqual(report['page_conflicts'], [
            {'path': '1.png', 'embedded_page': '02', 'filename_page': '01'}])
        self.assertEqual(report['files'][1]['page'], '02')

    def test_duplicate_files_and_identifiers_fail_only_with_rules(self):
        report = fixture('00', '0')
        digest = report['files'][1]['input_sha256'] = report['files'][0]['input_sha256']
        report['duplicate_page'] = [{'page': '0', 'files': ['0.png', '1.png']}]
        report['duplicate_asset_id'] = [{'asset_id': 'A', 'files': ['0.png', '1.png']}]
        delivery.enhance(report, None, [])
        self.assertIsNone(report['delivery_status'])
        self.assertEqual(report['duplicate_content'], [{'input_sha256': digest, 'files': ['0.png', '1.png']}])
        delivery.enhance(report, None, ['creator'])
        self.assertEqual(report['delivery_status'], 'FAIL')
        self.assertCountEqual(report['delivery_reasons'], ['duplicate_page', 'duplicate_asset_id', 'duplicate_content'])
        self.assertIn('重复素材编号共 1 组', delivery.markdown(report))

    def test_required_and_incomplete_priority(self):
        report = fixture(None)
        delivery.enhance(report, None, ['creator'])
        self.assertEqual(report['delivery_status'], 'PASS')
        report['files'][0]['missing_fields'] = ['asset_id']
        delivery.enhance(report, None, ['asset_id'])
        self.assertEqual(report['delivery_status'], 'FAIL')
        self.assertEqual(report['missing_fields'], [{'path': '0.png', 'fields': ['asset_id']}])
        report.update(status='partial', count=2, unreadable=[{'path': 'broken.png', 'error': '损坏'}])
        delivery.enhance(report, None, ['asset_id'])
        self.assertEqual(report['delivery_status'], 'INCOMPLETE')
        self.assertEqual(report['missing_asset_id'], ['0.png'])
        self.assertIn('读取异常 broken.png', delivery.markdown(report))

    def test_markdown_contains_all_rows_and_neutralizes_untrusted_content(self):
        report = fixture('0', '1')
        report['files'][0].update(path='a|b.png\n# 标题', asset_id='<script>\u202e![x](url)')
        report.update(status='partial', count=3, unreadable=[{'path': 'bad', 'error': '\r\n![](url)'}])
        text = delivery.markdown(delivery.enhance(report, (0, 1), []))
        for token in ['脱敏', 'INCOMPLETE', '1.png', 'a&#124;b.png', '⟨U+202E⟩', '读取异常 bad']:
            self.assertIn(token, text)
        for token in ['<script>', '\n# 标题', '](', '\r', '\u202e']:
            self.assertNotIn(token, text)


if __name__ == '__main__':
    unittest.main()
