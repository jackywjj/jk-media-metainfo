"""Pure delivery checks and a human-readable view of an inventory report."""
import re
import unicodedata


def parse_rules(expected_pages, require):
    bounds = None
    if expected_pages is not None:
        match = re.fullmatch(r'([0-9]+)\s*-\s*([0-9]+)', expected_pages.strip())
        if not match:
            raise ValueError('--expected-pages 请使用非负整数范围，例如 0-11。')
        start, end = map(int, match.groups())
        if not 1 <= end - start + 1 <= 512:
            raise ValueError('--expected-pages 起始页不能大于结束页，含首尾最多 512 页。')
        bounds = (start, end)
    required = [] if require is None else list(dict.fromkeys(key.strip() for key in require.split(',')))
    if '' in required:
        raise ValueError('--require 需要用逗号分隔的非空字段名。')
    return bounds, required


def _page_key(value):
    return (value.lstrip('0') or '0') if re.fullmatch('[0-9]+', value) else value


_LABELS = {
    'unreadable': '读取不完整', 'missing_fields': '缺少必填字段', 'missing_page': '未读到页码',
    'missing_pages': '预期页码未覆盖', 'non_numeric_pages': '页码非数字', 'out_of_range': '页码越界',
    'duplicate_page': '重复页码', 'duplicate_asset_id': '重复素材编号',
    'duplicate_content': '文件字节完全相同', 'page_conflicts': '内嵌与文件名页码冲突',
}


def enhance(report, bounds, required):
    report['delivery_rules'] = {'expected_pages': list(bounds) if bounds else None, 'required': required}
    for key in ('missing_page', 'missing_asset_id', 'missing_rights', 'non_numeric_pages',
                'out_of_range', 'page_conflicts', 'missing_fields'):
        report[key] = []
    remaining = set(range(bounds[0], bounds[1] + 1)) if bounds else set()
    by_hash = {}
    for row in report['files']:
        path, page = row['path'], row['page']
        by_hash.setdefault(row['input_sha256'], []).append(path)
        if not row['asset_id']:
            report['missing_asset_id'].append(path)
        if not row['has_rights']:
            report['missing_rights'].append(path)
        if row['missing_fields']:
            report['missing_fields'].append({'path': path, 'fields': row['missing_fields']})
        if not page:
            report['missing_page'].append(path)
            continue
        key = _page_key(page)
        filename = row['filename_page']
        if row['page_source'] == 'embedded' and filename and key != _page_key(filename):
            report['page_conflicts'].append({'path': path, 'embedded_page': page, 'filename_page': filename})
        if not re.fullmatch('[0-9]+', key):
            report['non_numeric_pages'].append({'path': path, 'page': page})
        elif bounds:
            # Avoid converting arbitrarily long metadata strings to integers.
            if len(key) > len(str(bounds[1])) or not bounds[0] <= int(key) <= bounds[1]:
                report['out_of_range'].append({'path': path, 'page': page})
            else:
                remaining.discard(int(key))
    report['missing_pages'] = sorted(remaining)
    report['duplicate_content'] = [{'input_sha256': digest, 'files': paths}
                                   for digest, paths in by_hash.items() if len(paths) > 1]
    report['delivery_status'] = None
    report['delivery_reasons'] = []
    if bounds or required:
        checks = ['unreadable', 'missing_fields', 'duplicate_page', 'duplicate_asset_id',
                  'duplicate_content', 'page_conflicts']
        if bounds:
            checks.extend(['missing_page', 'missing_pages', 'non_numeric_pages', 'out_of_range'])
        reasons = [key for key in checks if report[key]]
        report['delivery_reasons'] = reasons
        report['delivery_status'] = 'INCOMPLETE' if report['unreadable'] else 'FAIL' if reasons else 'PASS'
    return report


def _safe(value):
    """Keep untrusted filenames, tags and tool errors inside a single text cell."""
    if value is None:
        return '—'
    text = str(value)
    text = ''.join(f'⟨U+{ord(ch):04X}⟩' if unicodedata.category(ch) in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp')
                   else ch for ch in text)
    return re.sub(r'[\\&<>|`*_~\[\]()!:#@]', lambda m: f'&#{ord(m[0])};', text)


def markdown(report):
    rules = report['delivery_rules']
    span = rules['expected_pages']
    expected = f'{span[0]}–{span[1]}' if span else '未指定'
    required = '、'.join(rules['required']) or '未指定'
    reasons = '、'.join(_LABELS[k] for k in report['delivery_reasons'])
    lines = [
        '# 素材盘点报告', '',
        '> 报告含本地路径、素材编号及可能的工具错误信息。对外分享前请检查并脱敏。', '',
        '## 摘要', '',
        f"- 输入 {report['count']} 个文件，成功读取 {len(report['files'])} 个，读取异常 {len(report['unreadable'])} 个。",
        f"- 读到页码 {report['files_with_page']} 个，读到素材编号 {report['files_with_asset_id']} 个。",
        f"- 预期页码 {expected}，必填字段 {_safe(required)}，文件名补页{'已开启' if report['page_from_filename'] else '未开启'}。",
        f"- 交付判定 **{report['delivery_status'] or '未启用'}**" + (f'。原因包括{reasons}。' if reasons else '。'),
        '', '## 问题清单', '',
        f"- 未读到作者 {len(report['missing_creator'])} 个，来源 {len(report['missing_source'])} 个，"
        f"版权 {len(report['missing_rights'])} 个，页码 {len(report['missing_page'])} 个，"
        f"素材编号 {len(report['missing_asset_id'])} 个。逐文件情况见明细。",
    ]
    if report['unreadable']:
        lines.append('- 统计只覆盖成功读取的文件。缺页及重复情况需在补读后复核。')
    if span:
        lines.append('- 未覆盖的预期页码为 ' + ('、'.join(map(str, report['missing_pages'])) or '无') + '。')
    for key, field in [('duplicate_page', 'page'), ('duplicate_asset_id', 'asset_id'),
                       ('duplicate_content', 'input_sha256')]:
        lines.append(f'- {_LABELS[key]}共 {len(report[key])} 组。')
        for item in report[key]:
            lines.append(f"  - {_safe(item[field])} — " + '、'.join(map(_safe, item['files'])))
    for key in ('non_numeric_pages', 'out_of_range'):
        for item in report[key]:
            lines.append(f"- {_LABELS[key]} {_safe(item['page'])} — {_safe(item['path'])}")
    for item in report['page_conflicts']:
        lines.append(f"- 页码冲突，内嵌 {_safe(item['embedded_page'])}，文件名 {_safe(item['filename_page'])}"
                     f" — {_safe(item['path'])}")
    for item in report['unreadable']:
        lines.append(f"- 读取异常 {_safe(item['path'])} — {_safe(item['error'])}")
    lines.extend(['', '## 逐文件明细', '', '| 文件 | 页码 | 页码来源 | 素材编号 | 未读到的常用字段 | 缺少的必填字段 |',
                  '| --- | --- | --- | --- | --- | --- |'])
    missing = {name: set(report['missing_' + key]) for name, key in
               [('作者', 'creator'), ('来源', 'source'), ('版权', 'rights'), ('页码', 'page'), ('素材编号', 'asset_id')]}
    for row in report['files']:
        path = row['path']
        absent = [name for name, paths in missing.items() if path in paths]
        source = {'embedded': '内嵌', 'filename': '文件名'}.get(row['page_source'])
        cells = [path, row['page'], source, row['asset_id'], '、'.join(absent) or '无',
                 ('、'.join(row['missing_fields']) or '无') if rules['required'] else '未指定']
        lines.append('| ' + ' | '.join(map(_safe, cells)) + ' |')
    return '\n'.join(lines) + '\n'
