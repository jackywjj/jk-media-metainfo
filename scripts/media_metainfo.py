#!/usr/bin/env python3
"""Local, allowlisted descriptive metadata editing. Never shell out through a shell."""
import argparse
import copy
import io
import datetime as dt
import hashlib
import json
import os
import pathlib
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

if __package__:
    from . import delivery
else:
    import delivery

BASE = pathlib.Path(__file__).resolve().parent
VERSION = '1.0.1'
MAX_FILES = 512
MIN_VERSIONS = {'python': (3, 10), 'Pillow': (10, 4), 'mutagen': (1, 47), 'exiftool': (13, 0),
                'ffprobe': (6, 0), 'ffmpeg': (6, 0), 'mkvextract': (80, 0), 'mkvpropedit': (80, 0)}
KINDS = {'photo', 'ai_generated', 'illustration', 'mixed', 'non_person', 'audio', 'unknown'}
SCOPES = {'real', 'fictional', 'mixed', 'none', 'unknown'}
IMAGE_EXT = {'.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp', '.gif', '.heic', '.heif', '.avif'}
VIDEO_EXT = {'.mp4', '.mov', '.mkv', '.webm', '.avi', '.wmv', '.m4v'}
AUDIO_EXT = {'.mp3'}
MP3_TAGS = {'title': 'TIT2', 'creator': 'TPE1', 'rights': 'TCOP',
            'description': 'COMM::eng'}
MP3_CUSTOM = 'TXXX:JK_METAINFO'
EMBED_IMAGE = {'.jpg', '.jpeg', '.png', '.tif', '.tiff', '.webp', '.gif'}
# (ExifTool tag, value type). Custom fields use only the fixed local config.
FIELDS = {
    'title': ('XMP-dc:Title', 'text'),
    'description': ('XMP-dc:Description', 'text'),
    'creator': ('XMP-dc:Creator', 'list'),
    'editor': ('XMP-photoshop:CaptionWriter', 'text'),
    'contributors': ('XMP-dc:Contributor', 'list'),
    'keywords': ('XMP-dc:Subject', 'list'),
    'source_url': ('XMP-dc:Source', 'url'),
    'original_image_url': ('XMP-jkmedia:OriginalImageURL', 'url'),
    'reference_urls': ('XMP-jkmedia:ReferenceURLs', 'urls'),
    'creator_url': ('XMP-iptcCore:CreatorWorkURL', 'url'),
    'license_url': ('XMP-xmpRights:WebStatement', 'url'),
    'usage_terms': ('XMP-xmpRights:UsageTerms', 'text'),
    'rights': ('XMP-dc:Rights', 'text'),
    'credit': ('XMP-photoshop:Credit', 'text'),
    'project': ('XMP-jkmedia:Project', 'text'),
    'series': ('XMP-jkmedia:Series', 'text'),
    'asset_id': ('XMP-jkmedia:AssetID', 'text'),
    'page': ('XMP-jkmedia:Page', 'text'),
    'version': ('XMP-jkmedia:Version', 'text'),
    'rating': ('XMP-xmp:Rating', 'rating'),
    'content_kind': ('XMP-jkmedia:ContentKind', 'kind'),
    'people_scope': ('XMP-jkmedia:PeopleScope', 'scope'),
    'ai_note': ('XMP-jkmedia:AINote', 'text'),
    'fictional_characters': ('XMP-jkmedia:FictionalCharacters', 'list'),
    'source_credits': ('XMP-jkmedia:SourceCredits', 'text'),
    'depicted_real_people': ('XMP-iptcExt:PersonInImage', 'list'),
    'photographer': ('XMP-jkmedia:Photographer', 'text'),
}
# Cleanup-only fields. Never create or assert a person's release with this skill.
REMOVE_ONLY = {
    'model_release_id': 'XMP-plus:ModelReleaseID',
    'model_release_status': 'XMP-plus:ModelReleaseStatus',
    'person_details': 'XMP-iptcExt:PersonInImageWDetails',
}
REAL_FIELDS = {'depicted_real_people', 'photographer'}


class Refused(Exception):
    pass


def dump(value, file=None):
    text = json.dumps(value, ensure_ascii=False, indent=2)
    if file:
        with pathlib.Path(file).open('x', encoding='utf-8') as handle:
            handle.write(text + '\n')
    else:
        print(text)


def sha(path):
    digest = hashlib.sha256()
    with pathlib.Path(path).open('rb') as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    return digest.hexdigest()


def run(argv, timeout=120):
    result = subprocess.run([str(v) for v in argv], shell=False, capture_output=True, timeout=timeout)
    if result.returncode:
        raise Refused('工具失败：' + str(argv[0]) + '\n' + result.stderr.decode('utf-8', 'replace')[:1500])
    return result.stdout


def executable(name, args, required=True):
    override = getattr(args, name.replace('-', '_'), None)
    found = str(pathlib.Path(override).expanduser().resolve()) if override else shutil.which(name)
    if not found or not pathlib.Path(found).is_file():
        if required:
            raise Refused('缺少工具：' + name + '；运行 doctor 查看安装来源。')
        return None
    return found


def exif_cmd(args):
    # Supplying our fixed config prevents loading ~/.ExifTool_config or cwd configs.
    return [executable('exiftool', args), '-config', str(BASE / 'exiftool-jk.config')]


def read_exif(path, args):
    if not executable('exiftool', args, False):
        return {}
    # Keep leading zeros in page and asset IDs across plans, readback and delivery reports.
    options = ['-j', '-G1', '-s', '-struct', '-api', 'StructFormat=JSONQ']
    data = json.loads(run(exif_cmd(args) + options + ['--', str(path)]))
    return data[0]


def media_type(path):
    if path.suffix.lower() in IMAGE_EXT:
        return 'image'
    if path.suffix.lower() in VIDEO_EXT:
        return 'video'
    if path.suffix.lower() in AUDIO_EXT:
        return 'audio'
    return 'other'


def expand_inputs(values):
    """Resolve the complete bounded batch before inspecting or writing media."""
    files = []
    seen = set()
    for value in values:
        path = pathlib.Path(value).expanduser().resolve(strict=True)
        candidates = path.iterdir() if path.is_dir() else [path]
        for candidate in candidates:
            if not candidate.is_file() or media_type(candidate) == 'other':
                if not path.is_dir():
                    raise Refused('输入必须为支持的图片、视频或MP3文件。')
                continue
            resolved = candidate.resolve()
            if resolved in seen:
                raise Refused('inputs 包含重复文件：' + str(resolved))
            seen.add(resolved)
            files.append(resolved)
            if len(files) > MAX_FILES:
                raise Refused('单批最多512个媒体文件；本批未开始处理，请拆分输入。')
    if not files:
        raise Refused('输入中没有支持的图片、视频或MP3文件。')
    return sorted(files, key=str)


def mp3_tags(path, for_write=False):
    try:
        from mutagen.mp3 import MP3
        from mutagen.id3 import ID3
    except ImportError as exc:
        raise Refused('MP3标签读取与嵌入需要mutagen>=1.47；也可显式选择sidecar。') from exc
    try:
        audio = MP3(path, ID3=lambda fileobj: ID3(fileobj, translate=False))
        tags = audio.tags if audio.tags is not None else ID3()
        if for_write:
            if audio.tags is not None and tags.version != (2, 4, 0):
                raise Refused('MP3嵌入仅支持ID3v2.4或无标签文件；旧版标签请使用sidecar。')
            with pathlib.Path(path).open('rb') as handle:
                header = handle.read(10)
                if header[:3] == b'ID3' and header[5] != 0:
                    raise Refused('MP3含特殊ID3头标志；为保留原结构，请使用sidecar。')
                handle.seek(max(0, pathlib.Path(path).stat().st_size - 128))
                if handle.read(3) == b'TAG':
                    raise Refused('已有ID3v1尾标签；为避免自动改写，请使用sidecar。')
        return audio, tags
    except Refused:
        raise
    except Exception as exc:
        raise Refused('无法解析MP3：' + str(exc)) from exc


def mp3_metadata(path):
    _, tags = mp3_tags(path)
    normal = {}
    if MP3_CUSTOM in tags:
        values = tags[MP3_CUSTOM].text
        stored = json.loads(str(values[0])) if len(values) == 1 else None
        if not isinstance(stored, dict) or set(stored) - (set(FIELDS) - set(MP3_TAGS)):
            raise Refused('MP3自定义元数据记录无效。')
        normal.update(stored)
    for field, tag in MP3_TAGS.items():
        if tag in tags:
            values = [str(v) for v in tags[tag].text]
            normal[field] = values if field == 'creator' else (values[0] if len(values) == 1 else values)
    return normal


def mp3_content(path, changes, removed):
    audio, tags = mp3_tags(path, for_write=True)
    offset = tags.size if audio.tags is not None else 0
    digest = hashlib.sha256()
    with pathlib.Path(path).open('rb') as handle:
        handle.seek(offset)
        for block in iter(lambda: handle.read(1024 * 1024), b''):
            digest.update(block)
    protected = copy.deepcopy(tags)
    touched = set(changes) | set(removed)
    for field in touched:
        if field in MP3_TAGS:
            protected.pop(MP3_TAGS[field], None)
    if touched - set(MP3_TAGS):
        # Untouched fields inside our shared JSON frame are compared separately.
        metadata = mp3_metadata(path)
        remaining = {k: v for k, v in metadata.items() if k not in touched and k not in MP3_TAGS}
        protected.pop(MP3_CUSTOM, None)
    else:
        remaining = {}
    buffer = io.BytesIO()
    protected.save(buffer, v1=0, v2_version=4, padding=lambda _: 0)
    return {'payload_sha256': digest.hexdigest(), 'other_tags': hashlib.sha256(buffer.getvalue()).hexdigest(),
            'custom_fields': remaining,
            'audio': {key: getattr(audio.info, key, None) for key in
                      ('sample_rate', 'channels', 'length', 'bitrate', 'version', 'layer')}}


def write_mp3(path, job):
    from mutagen.id3 import TIT2, TPE1, TCOP, COMM, TXXX
    _, tags = mp3_tags(path, for_write=True)
    stored = {k: v for k, v in mp3_metadata(path).items() if k not in MP3_TAGS}
    classes = {'title': TIT2, 'creator': TPE1, 'rights': TCOP}
    for field in job['remove']:
        if field in MP3_TAGS:
            tags.pop(MP3_TAGS[field], None)
        else:
            stored.pop(field, None)
    for field, value in job['set'].items():
        if field == 'description':
            tags.add(COMM(encoding=3, lang='eng', desc='', text=[value]))
        elif field in classes:
            tags.add(classes[field](encoding=3, text=value if isinstance(value, list) else [value]))
        else:
            stored[field] = value
    if (set(job['set']) | set(job['remove'])) - set(MP3_TAGS):
        tags.pop(MP3_CUSTOM, None)
        if stored:
            tags.add(TXXX(encoding=3, desc='JK_METAINFO', text=[json.dumps(stored, ensure_ascii=False)]))
    tags.save(path, v1=0, v2_version=4)


def video_info(path, args):
    return json.loads(run([executable('ffprobe', args), '-v', 'error', '-show_streams',
                           '-show_format', '-show_chapters', '-show_data_hash', 'sha256',
                           '-of', 'json', '-i', str(path)]))


def image_content(path):
    try:
        from PIL import Image
        from PIL.ImageSequence import Iterator
    except ImportError as exc:
        raise Refused('图片内容校验需要 Pillow；缺失时只能使用 sidecar 模式。') from exc
    frames = []
    try:
        with Image.open(path) as image:
            for frame in Iterator(image):
                frames.append({'size': frame.size, 'mode': frame.mode,
                               'pixels': hashlib.sha256(frame.tobytes()).hexdigest(),
                               'palette': frame.getpalette(),
                               'duration': frame.info.get('duration'),
                               'transparency': str(frame.info.get('transparency')),
                               'disposal': getattr(frame, 'disposal_method', None),
                               'icc': hashlib.sha256(frame.info.get('icc_profile', b'')).hexdigest(),
                               'dpi': frame.info.get('dpi'),
                               'orientation': frame.getexif().get(274)})
            return {'format': image.format, 'frames': frames, 'loop': image.info.get('loop')}
    except Exception as exc:
        raise Refused('无法完成图片内容校验：' + str(exc)) from exc


def video_content(path, args):
    info = video_info(path, args)
    streams = info.get('streams', [])
    for stream in streams:
        # Descriptive edits are container-level; all track tags remain protected.
        stream.pop('filename', None)
    fmt = info.get('format', {})
    protected = {k: fmt.get(k) for k in ('format_name', 'nb_streams', 'nb_programs', 'start_time', 'duration')}
    # Hash packet payloads AND per-packet timing, flags and order. Disk-backed to avoid
    # retaining an entire long video packet listing in RAM. Never decode/re-encode.
    cmd = [executable('ffprobe', args), '-v', 'error', '-show_packets', '-show_data_hash', 'sha256',
           '-show_entries', 'packet=stream_index,pts,dts,duration,flags,data_hash', '-of', 'compact', '-i', str(path)]
    with tempfile.TemporaryFile() as packets:
        proc = subprocess.run(cmd, shell=False, stdout=packets, stderr=subprocess.PIPE, timeout=900)
        if proc.returncode:
            raise Refused('音视频数据校验失败。')
        packets.seek(0)
        digest = hashlib.sha256()
        for block in iter(lambda: packets.read(1024 * 1024), b''):
            digest.update(block)
    # Source attachments are protected as well. Codec extradata hashes are included
    # in the stream records returned by ffprobe.
    return {'streams': streams, 'format': protected, 'chapters': info.get('chapters', []),
            'packets_sha256': digest.hexdigest()}


def content_signature(path, args, changes=None, removed=None):
    kind = media_type(path)
    if kind == 'image':
        return image_content(path)
    if kind == 'video':
        return video_content(path, args)
    if kind == 'audio':
        return mp3_content(path, changes or {}, removed or [])
    raise Refused('不支持此格式的媒体内容校验；请选择 sidecar。')


def mkv_metadata(path, args):
    raw = run([executable('mkvextract', args), str(path), 'tags'])
    raw = re.sub(rb'<!--.*?-->', b'', raw, flags=re.S)
    raw = raw.replace(b'<!DOCTYPE Tags SYSTEM "matroskatags.dtd">', b'')
    if b'<!DOCTYPE' in raw.upper() or b'<!ENTITY' in raw.upper():
        raise Refused('拒绝包含外部实体或DOCTYPE的标签XML。')
    root = ET.fromstring(raw) if raw.strip() else ET.Element('Tags')
    metadata = {}
    for tag in root.findall('Tag'):
        for simple in tag.findall('Simple'):
            if simple.findtext('Name') == 'JK_METAINFO':
                value = json.loads(simple.findtext('String') or '{}')
                if not isinstance(value, dict) or metadata:
                    raise Refused('MKV自定义记录重复或无效。')
                metadata = value
    return root, metadata


def inspect(path, args, *, require_complete=False):
    path = pathlib.Path(path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise Refused('输入必须为本地普通文件。')
    kind = media_type(path)
    first_hash = sha(path)
    raw = read_exif(path, args)
    issues = []
    if not raw:
        issues.append('缺少工具：exiftool；元数据读取不完整。')
    else:
        read_issue = raw.get('ExifTool:Error') or raw.get('ExifTool:Warning')
        if read_issue:
            issues.append('ExifTool 读取不完整：' + str(read_issue))
        mime_type = raw.get('File:MIMEType', '')
        if not mime_type.startswith(kind + '/'):
            issues.append('实际文件类型与媒体类别不符：' + (mime_type or '未知'))
    normal = {field: raw[tag] for field, (tag, _) in FIELDS.items() if tag in raw}
    if path.suffix.lower() == '.mkv':
        if executable('mkvextract', args, False):
            _, stored = mkv_metadata(path, args)
            normal.update(stored)
        else:
            issues.append('缺少 mkvextract，无法读取 MKV 自定义字段。')
    if kind == 'audio':
        try:
            normal.update(mp3_metadata(path))
        except Refused as exc:
            issues.append(str(exc))
    if issues and require_complete:
        raise Refused('；'.join(issues))
    signals = []
    for key, value in raw.items():
        name = key.lower()
        text = str(value).lower()
        if ('digitalsourcetype' in name and any(s in text for s in ('trainedalgorithmic', 'compositewithtrained'))
                or name.endswith(':aigenerated') and text in ('true', 'yes', '1')):
            signals.append({'tag': key, 'value': value, 'strength': 'metadata_declaration'})
        elif 'prompt' in name or name.endswith(':ainote'):
            if value:
                signals.append({'tag': key, 'value': value, 'strength': 'review_hint'})
    if normal.get('content_kind') in ('ai_generated', 'mixed', 'illustration'):
        signals.append({'tag': 'content_kind', 'value': normal['content_kind'], 'strength': 'metadata_declaration'})
    signed = any('jumbf' in k.lower() or 'c2pa' in k.lower() for k in raw)
    if not signed and issues:
        signed = None
    if sha(path) != first_hash:
        raise Refused('读取期间文件发生变化，请重试只读预检。')
    return {'path': str(path), 'input_sha256': first_hash, 'bytes': path.stat().st_size,
            'media_type': kind, 'metadata_tool_available': bool(raw),
            'metadata_precheck_complete': not issues, 'read_issues': issues,
            'metadata': normal, 'raw_metadata': raw, 'ai_signals': signals,
            'signed_or_c2pa_detected': signed,
            'review_template': {'kind': 'audio' if kind == 'audio' else 'unknown',
                                'people_scope': 'none' if media_type(path) == 'audio' else 'unknown', 'basis': 'user',
                                'evidence': '', 'input_sha256': first_hash}}


def has_text(value):
    values = value if isinstance(value, list) else [value]
    return any(isinstance(item, str) and item.strip() for item in values)


def filename_page(path):
    match = re.fullmatch(r'([0-9]+)(?:[-_ ].+)?', path.stem)
    return match[1] if match else None


def inventory(files, args, *, page_from_filename=False, bounds=None, required=()):
    report = {'command': 'inventory', 'status': 'complete', 'count': len(files), 'files': [],
              'page_from_filename': page_from_filename,
              'missing_creator': [], 'missing_source': [], 'unreadable': []}
    pages = {}
    asset_ids = {}
    for path in files:
        try:
            entry = inspect(path, args, require_complete=True)
        except (Refused, OSError, ValueError, ET.ParseError, subprocess.TimeoutExpired) as exc:
            report['unreadable'].append({'path': str(path), 'error': str(exc)[:2000]})
            continue
        metadata, raw = entry['metadata'], entry['raw_metadata']
        creator_fields = [metadata.get('creator'), raw.get('IFD0:Artist'),
                          raw.get('IPTC:By-line'), raw.get('PNG:Author')]
        source_fields = [metadata.get(field) for field in ('source_url', 'original_image_url', 'source_credits')]
        source_fields.extend([raw.get('IPTC:Source'), raw.get('PNG:Source')])
        has_creator = any(map(has_text, creator_fields))
        has_source = any(map(has_text, source_fields))
        if not has_creator:
            report['missing_creator'].append(entry['path'])
        if not has_source:
            report['missing_source'].append(entry['path'])

        row = {key: entry[key] for key in ('path', 'media_type', 'input_sha256')}
        page = metadata.get('page')
        page = page.strip() if isinstance(page, str) else ''
        page_source = 'embedded' if page else None
        row['filename_page'] = filename_page(path) if page_from_filename else None
        if not page and row['filename_page']:
            page = row['filename_page']
            page_source = 'filename'
        if page:
            page_key = (page.lstrip('0') or '0') if re.fullmatch(r'[0-9]+', page) else page
            pages.setdefault(page_key, []).append(entry['path'])

        asset_id = metadata.get('asset_id')
        asset_id = asset_id.strip() if isinstance(asset_id, str) else ''
        if asset_id:
            asset_ids.setdefault(asset_id, []).append(entry['path'])
        row.update(page=page or None, page_source=page_source, asset_id=asset_id or None)
        rights_fields = [metadata.get('rights'), raw.get('IFD0:Copyright'),
                         raw.get('IPTC:CopyrightNotice'), raw.get('PNG:Copyright')]
        row['has_rights'] = any(map(has_text, rights_fields))
        present = {k for k in FIELDS if has_text(metadata.get(k))}
        if type(metadata.get('rating')) is int:
            present.add('rating')
        for key, available in (('creator', has_creator), ('source', has_source),
                               ('page', page), ('rights', row['has_rights'])):
            if available:
                present.add(key)
        row['missing_fields'] = [key for key in required if key not in present]
        report['files'].append(row)

    for field, groups in (('page', pages), ('asset_id', asset_ids)):
        report['files_with_' + field] = sum(len(paths) for paths in groups.values())
        report['duplicate_' + field] = [{field: key, 'files': paths} for key, paths in sorted(groups.items())
                                        if len(paths) > 1]
    if report['unreadable']:
        report['status'] = 'partial'
    delivery.enhance(report, bounds, list(required))
    return report


def init_config(files, args):
    output = pathlib.Path(args.output).resolve()
    draft = {'version': 1, 'inputs': [str(p) for p in files], 'output_dir': args.output_dir,
             'storage': args.storage, 'set': {}, 'remove': [], 'per_file': []}
    summary = []
    for path in files:
        info = inspect(path, args)
        draft['per_file'].append({'path': str(path), 'review': info['review_template'], 'set': {}})
        suggested = None
        if args.page_from_filename and not has_text(info['metadata'].get('page')):
            suggested = filename_page(path)
        summary.append({'path': str(path), 'current': info['metadata'], 'suggested_page': suggested,
                        'read_issues': info['read_issues'], 'review_required': True})
    dump(draft, output)
    return {'command': 'init-config', 'output': str(output), 'count': len(files), 'files': summary,
            'note': '草稿尚未审阅。填写每个文件的分类和依据，明确 set 或 remove 后重新 plan。'}


def check_value(field, value):
    if field not in FIELDS:
        raise Refused('不允许的字段：' + field)
    typ = FIELDS[field][1]
    if typ in ('list', 'urls'):
        if not isinstance(value, list) or not value or any(not isinstance(v, str) or not v.strip() for v in value):
            raise Refused(field + ' 必须是非空字符串数组；删除请使用 remove。')
        if len(value) > 100:
            raise Refused('数组最多100项。')
        for entry in value:
            check_value('source_url' if typ == 'urls' else 'description', entry)
    elif typ == 'rating':
        if type(value) is not int or value not in range(-1, 6):
            raise Refused('rating 必须是 -1 到5的整数。')
    else:
        if not isinstance(value, str) or not value.strip() or '\x00' in value or len(value) > 32768:
            raise Refused(field + ' 必须是非空字符串，最多32768字符，不能含NUL。')
        if typ == 'url':
            from urllib.parse import urlsplit
            parsed = urlsplit(value)
            if parsed.scheme not in ('https', 'http') or not parsed.netloc or parsed.username or parsed.password:
                raise Refused(field + ' 必须是不含凭据的HTTP(S)网址。')
        if typ == 'kind' and value not in KINDS or typ == 'scope' and value not in SCOPES:
            raise Refused('无效内容分类：' + value)


def load_config(filename):
    path = pathlib.Path(filename).expanduser().resolve(strict=True)
    cfg = json.loads(path.read_text(encoding='utf-8'))
    allowed = {'version', 'inputs', 'output_dir', 'storage', 'set', 'remove', 'review', 'per_file'}
    if not isinstance(cfg, dict) or set(cfg) - allowed or type(cfg.get('version')) is not int or cfg['version'] != 1:
        raise Refused('配置格式无效或包含未知顶层键。')
    if cfg.get('storage', 'embedded') not in ('embedded', 'sidecar'):
        raise Refused('storage 只能为 embedded 或 sidecar。')
    if not isinstance(cfg.get('inputs'), list) or not cfg['inputs']:
        raise Refused('inputs 必须是文件或目录路径列表，不展开通配符。')
    def relative(value):
        p = pathlib.Path(value).expanduser()
        return (path.parent / p).resolve() if not p.is_absolute() else p.resolve()
    inputs = expand_inputs(relative(v) for v in cfg['inputs'])
    if len(set(inputs)) != len(inputs):
        raise Refused('inputs 包含重复文件。')
    output = relative(cfg.get('output_dir', './output'))
    overrides = {}
    for entry in cfg.get('per_file', []):
        if not isinstance(entry, dict) or set(entry) - {'path', 'set', 'remove', 'review'}:
            raise Refused('无效 per_file 配置。')
        key = relative(entry['path'])
        if key not in inputs or key in overrides:
            raise Refused('per_file 必须唯一且出现在inputs中。')
        overrides[key] = entry
    jobs = []
    outputs = set()
    for src in inputs:
        entry = overrides.get(src, {})
        changes = dict(cfg.get('set', {}))
        changes.update(entry.get('set', {}))
        remove = list(dict.fromkeys(cfg.get('remove', []) + entry.get('remove', [])))
        if set(changes) & set(remove):
            raise Refused('同一字段不能同时set和remove。')
        for field, value in changes.items():
            check_value(field, value)
        if any(v not in FIELDS and v not in REMOVE_ONLY for v in remove):
            raise Refused('remove中存在受保护或未知字段。')
        if not changes and not remove:
            raise Refused('没有需要修改的字段。')
        review = entry.get('review', cfg.get('review', {}))
        if not isinstance(review, dict):
            raise Refused('review必须为对象。')
        dest = output / (src.name + '.metadata.json' if cfg.get('storage') == 'sidecar' else src.name)
        if dest == src or dest in outputs:
            raise Refused('输出路径与原件相同，或多个输入的输出同名。')
        outputs.add(dest)
        jobs.append({'source': src, 'dest': dest, 'set': changes, 'remove': remove,
                     'review': review, 'storage': cfg.get('storage', 'embedded')})
    return jobs


def plan_job(job, args):
    data = inspect(job['source'], args)
    review = job['review']
    issues = []
    if set(review) - {'kind', 'people_scope', 'basis', 'evidence', 'input_sha256'}:
        issues.append('review包含未知字段。')
    kind = review.get('kind', 'unknown')
    scope = review.get('people_scope', 'unknown')
    if kind not in KINDS or scope not in SCOPES:
        issues.append('review分类无效。')
    if kind == 'unknown' or scope == 'unknown' or not isinstance(review.get('evidence'), str) or not review.get('evidence', '').strip():
        issues.append('需要完成内容预检：分类、人物范围及证据说明。')
    if review.get('basis') not in ('user', 'visual', 'provenance'):
        issues.append('basis必须为user、visual或provenance。')
    if review.get('input_sha256') != data['input_sha256']:
        issues.append('预检缺少当前文件SHA256，或文件已变化；请重新预检。')
    if (kind in ('ai_generated', 'illustration') and scope == 'real') or (kind == 'mixed' and scope == 'real'):
        issues.append('AI、动漫和混合画面不能声明为纯真人实拍；用fictional/mixed/none。')
    if kind == 'non_person' and scope != 'none':
        issues.append('non_person必须配people_scope=none。')
    if data['media_type'] == 'audio':
        if kind != 'audio' or scope != 'none':
            issues.append('MP3使用kind=audio、people_scope=none，不能套用画面分类。')
        if set(job['set']) & REAL_FIELDS or set(job['remove']) & set(REMOVE_ONLY):
            issues.append('MP3不支持画面人物、摄影师或模特授权字段操作。')
    elif kind == 'audio':
        issues.append('audio分类仅用于MP3。')
    real_ok = kind == 'photo' and scope == 'real'
    if (not real_ok and 'depicted_real_people' in job['set'] or
            not (kind == 'photo' and scope in ('real', 'none')) and 'photographer' in job['set']):
        issues.append('AI/动漫/混合/非人物素材不能添加真人身份或本画面摄影师字段；来源作者用source_credits。')
    if kind == 'photo' and any(s['strength'] == 'metadata_declaration' for s in data['ai_signals']):
        issues.append('已有AI/插画来源声明与photo分类冲突，需先核对来源。')
    for field, expected in (('content_kind', kind), ('people_scope', scope)):
        if field in job['set'] and job['set'][field] != expected:
            issues.append(field + '与预检分类不一致。')
        existing = data['metadata'].get(field)
        if existing and existing != expected and field not in job['set'] and field not in job['remove']:
            issues.append('已有' + field + '与本次预检冲突，需明确修正。')
    if not real_ok:
        for field in REAL_FIELDS:
            if field == 'photographer' and kind == 'photo' and scope == 'none':
                continue
            if data['metadata'].get(field) and field not in job['remove']:
                issues.append('已有真人相关字段' + field + '需显式remove，不能静默保留。')
        for field, tag in REMOVE_ONLY.items():
            if data['raw_metadata'].get(tag) and field not in job['remove']:
                issues.append('已有真人细节或授权字段' + field + '需显式清理。')
    if data['signed_or_c2pa_detected'] and job['storage'] == 'embedded':
        issues.append('检测到来源凭证/签名，仅支持sidecar，避免破坏凭证。')
    suffix = job['source'].suffix.lower()
    backend = 'sidecar'
    if job['storage'] == 'embedded':
        issues.extend(data['read_issues'])
        if suffix in EMBED_IMAGE or suffix in ('.mp4', '.mov', '.m4v'):
            backend = 'exiftool'
            if not executable('exiftool', args, False):
                issues.append('缺少ExifTool写入与完整预检依赖。')
        elif suffix == '.mp3':
            backend = 'mutagen'
            if not executable('exiftool', args, False):
                issues.append('MP3完整预检需要ExifTool。')
            try:
                mp3_tags(job['source'], for_write=True)
            except Refused as exc:
                issues.append(str(exc))
        elif suffix == '.mkv':
            backend = 'mkvpropedit'
            if set(job['remove']) & set(REMOVE_ONLY):
                issues.append('MKV不支持清理该标准字段。')
            if os.path.lexists(job['dest'].with_name(job['dest'].name + '.tags.xml')):
                issues.append('MKV 标签输出 .tags.xml 已存在，请换目录。')
            for tool in ('mkvextract', 'mkvpropedit', 'exiftool'):
                if not executable(tool, args, False):
                    issues.append('缺少' + tool)
        else:
            issues.append('此格式尚未开放嵌入；请显式选择sidecar。')
        if data['media_type'] == 'image':
            try:
                image_content(job['source'])
            except Refused as exc:
                issues.append(str(exc))
        if data['media_type'] == 'video' and not executable('ffprobe', args, False):
            issues.append('视频写入需要ffprobe核验。')
    if os.path.lexists(job['dest']):
        issues.append('输出文件已存在；换目录，程序不覆盖。')
    before = data['metadata']
    changes = {key: {'before': before.get(key), 'after': value,
                     'operation': 'replace' if key in before else 'add'}
               for key, value in job['set'].items()}
    for key in job['remove']:
        current = data['raw_metadata'].get(REMOVE_ONLY[key]) if key in REMOVE_ONLY else before.get(key)
        changes[key] = {'before': current, 'after': None, 'operation': 'remove'}
    return {'source': str(job['source']), 'output': str(job['dest']), 'storage': job['storage'],
            'backend': backend, 'input_sha256': data['input_sha256'], 'review': review,
            'metadata_precheck_complete': data['metadata_precheck_complete'], 'read_issues': data['read_issues'],
            'signed_or_c2pa_detected': data['signed_or_c2pa_detected'],
            'ai_signals': data['ai_signals'], 'issues': issues, 'ready': not issues,
            'changes': changes,
            'remove': job['remove'], 'raw_before': data['raw_metadata']}


def tag_value_equal(field, expected, actual):
    if FIELDS[field][1] in ('list', 'urls'):
        actual = actual if isinstance(actual, list) else [actual]
        return sorted(actual) == sorted(expected)
    return str(expected) == str(actual)


def protect_metadata(before, after, changes, removed):
    allowed = {FIELDS[k][0].lower() for k in changes}
    allowed.update((FIELDS[k][0] if k in FIELDS else REMOVE_ONLY[k]).lower() for k in removed)
    if changes and before.get('File:MIMEType') == after.get('File:MIMEType') == 'image/webp':
        # First XMP chunk may require a VP8X header. All prior features must survive.
        def flags(raw):
            return {s.strip() for s in raw.get('RIFF:WebP_Flags', '').split(',') if s.strip()}
        old = flags(before)
        expected = old | {'XMP'}
        kind = before.get('File:FileType')
        if kind == 'WEBP (lossless)' and before.get('RIFF:AlphaIsUsed') == 'Yes':
            expected.add('Alpha')
        if 'XMP' not in old and flags(after) == expected:
            allowed.add('riff:webp_flags')
            if kind in ('WEBP', 'WEBP (lossless)') and after.get('File:FileType') == 'Extended ' + kind:
                allowed.add('file:filetype')

    def keep(key):
        lower = key.lower()
        return (':' in key and not lower.startswith(('system:', 'exiftool:', 'composite:'))
                and lower not in allowed and lower not in ('file:filesize', 'xmp-x:xmptoolkit'))
    b = {k: v for k, v in before.items() if keep(k)}
    a = {k: v for k, v in after.items() if keep(k)}
    return [k for k in sorted(set(b) | set(a)) if b.get(k) != a.get(k)]


def write_exif(path, job, args):
    cmd = exif_cmd(args) + ['-overwrite_original']
    for field in job['remove']:
        cmd.append('-' + (FIELDS[field][0] if field in FIELDS else REMOVE_ONLY[field]) + '=')
    for field, value in job['set'].items():
        tag, typ = FIELDS[field]
        if typ in ('list', 'urls'):
            # Repeated assignments replace the complete list. += retains old entries.
            cmd.extend('-' + tag + '=' + entry for entry in value)
        else:
            cmd.append('-' + tag + '=' + str(value))
    run(cmd + ['--', str(path)])


def write_mkv(path, job, args):
    root, existing = mkv_metadata(path, args)
    if any(k in REMOVE_ONLY for k in job['remove']):
        raise Refused('MKV不支持清理该标准字段。')
    for key in job['remove']:
        existing.pop(key, None)
    existing.update(job['set'])
    for tag in root.findall('Tag'):
        for simple in list(tag.findall('Simple')):
            if simple.findtext('Name') == 'JK_METAINFO':
                tag.remove(simple)
                # A Tag containing only our previous record would now be invalid.
                if tag.find('Simple') is None:
                    root.remove(tag)
    tag = ET.SubElement(root, 'Tag')
    ET.SubElement(tag, 'Targets')
    simple = ET.SubElement(tag, 'Simple')
    ET.SubElement(simple, 'Name').text = 'JK_METAINFO'
    ET.SubElement(simple, 'String').text = json.dumps(existing, ensure_ascii=False)
    # Explicitly named generated data file; no user-supplied executable config.
    xmlfile = path.with_name(path.name + '.tags.xml')
    with xmlfile.open('xb') as handle:
        ET.ElementTree(root).write(handle, encoding='utf-8', xml_declaration=True)
    # Preserve absent language tags instead of synthesizing TagLanguageIETF=und.
    run([executable('mkvpropedit', args), '--disable-language-ietf', str(path),
         '--tags', 'all:' + str(xmlfile)])


def apply_job(job, plan, args):
    src, dest = job['source'], job['dest']
    if sha(src) != plan['input_sha256']:
        raise Refused('源文件在预检后改变，停止。')
    dest.parent.mkdir(parents=True, exist_ok=True)
    if job['storage'] == 'sidecar':
        dump({'schema': 'jk-media-metainfo/1', 'embedded': False, 'source': str(src),
              'input_sha256': plan['input_sha256'], 'review': job['review'],
              'set': job['set'], 'remove': job['remove']}, dest)
        if sha(src) != plan['input_sha256']:
            raise Refused('保存旁车期间原件发生变化，旁车未通过核验。')
        return {'source': str(src), 'output': str(dest), 'status': 'sidecar_saved',
                'embedded': False, 'source_unchanged': True, 'input_sha256': plan['input_sha256']}
    before_content = content_signature(src, args, job['set'], job['remove'])
    with src.open('rb') as original, dest.open('xb') as copy:
        shutil.copyfileobj(original, copy)
    if plan['backend'] == 'exiftool':
        write_exif(dest, job, args)
    elif plan['backend'] == 'mutagen':
        write_mp3(dest, job)
    else:
        write_mkv(dest, job, args)
    after = inspect(dest, args, require_complete=True)
    for field, value in job['set'].items():
        if not tag_value_equal(field, value, after['metadata'].get(field)):
            raise Refused('字段读回不一致：' + field + '；输出副本未通过核验。')
    for field in job['remove']:
        tag = FIELDS[field][0] if field in FIELDS else REMOVE_ONLY[field]
        if field in after['metadata'] or tag in after['raw_metadata']:
            raise Refused('字段删除未通过读回核验：' + field)
    unexpected = protect_metadata(plan['raw_before'], after['raw_metadata'], job['set'], job['remove'])
    if plan['backend'] == 'exiftool' and src.suffix.lower() in ('.mp4', '.mov', '.m4v'):
        # Adding container metadata can move mdat. Packet payloads and timing must still match.
        unexpected = [key for key in unexpected if key != 'QuickTime:MediaDataOffset']
    if plan['backend'] == 'mkvpropedit':
        # MKV stores our fields in a single global JK_METAINFO tag. Other global
        # tag preservation is checked by comparing the original XML below.
        before_xml, _ = mkv_metadata(src, args)
        after_xml, _ = mkv_metadata(dest, args)
        def without_ours(root):
            result = []
            for tag in root.findall('Tag'):
                simples = [ET.tostring(s, encoding='unicode') for s in tag.findall('Simple') if s.findtext('Name') != 'JK_METAINFO']
                if simples:
                    result.append((ET.tostring(tag.find('Targets'), encoding='unicode') if tag.find('Targets') is not None else '', simples))
            return result
        if without_ours(before_xml) != without_ours(after_xml):
            raise Refused('MKV其他标签发生意外变化。')
        unexpected = [v for v in unexpected if v.startswith(('IFD', 'ExifIFD:', 'GPS:', 'XMP-'))]
    if plan['backend'] == 'mutagen':
        # ID3 serialization changes tag sizes; protected frames and the entire
        # non-ID3 byte range are verified by mp3_content instead.
        unexpected = []
    if unexpected:
        raise Refused('非目标元数据发生变化：' + ', '.join(unexpected[:20]))
    if before_content != content_signature(dest, args, job['set'], job['remove']):
        raise Refused('媒体内容或受保护属性发生变化；输出副本未通过核验。')
    if sha(src) != plan['input_sha256']:
        raise Refused('原文件发生意外变化。')
    return {'source': str(src), 'output': str(dest), 'status': 'embedded_verified',
            'embedded': True, 'readback_verified': True, 'content_unchanged': True,
            'source_unchanged': True, 'input_sha256': plan['input_sha256'],
            'output_sha256': sha(dest), 'changed_fields': list(job['set']), 'removed_fields': job['remove']}


def doctor(args):
    names = ['exiftool', 'ffprobe', 'ffmpeg', 'mkvextract', 'mkvpropedit']
    paths = {name: executable(name, args, False) for name in names}
    versions = {}
    for name, path in paths.items():
        if path:
            try:
                flag = '-ver' if name == 'exiftool' else '-version' if name in ('ffmpeg', 'ffprobe') else '--version'
                cmd = exif_cmd(args) if name == 'exiftool' else [path]
                versions[name] = run(cmd + [flag], timeout=15).decode('utf-8', 'replace').splitlines()[0]
            except (Refused, subprocess.TimeoutExpired, OSError):
                versions[name] = 'version_unavailable'
    versions['python'] = platform.python_version()
    try:
        import PIL
        versions['Pillow'] = PIL.__version__
    except ImportError:
        versions['Pillow'] = 'missing'
    try:
        import mutagen
        versions['mutagen'] = mutagen.version_string
    except ImportError:
        versions['mutagen'] = 'missing'
    checks = {}
    for name, minimum in MIN_VERSIONS.items():
        raw = versions.get(name, 'missing')
        match = re.search(r'(\d+)\.(\d+)', raw)
        checks[name] = {'minimum': '.'.join(map(str, minimum)), 'detected': raw,
                        'ok': bool(match and tuple(map(int, match.groups())) >= minimum)}
    base_ok = checks['python']['ok'] and checks['exiftool']['ok']
    capabilities = {'metadata_precheck': base_ok,
                    'image_embedded': base_ok and checks['Pillow']['ok'],
                    'video_embedded': base_ok and checks['ffprobe']['ok'],
                    'mkv_embedded': base_ok and all(checks[n]['ok'] for n in ('ffprobe', 'mkvextract', 'mkvpropedit')),
                    'mp3_embedded': base_ok and checks['mutagen']['ok'],
                    'sidecar': checks['python']['ok']}
    return {'checks': checks, 'capabilities': capabilities,
            'status': 'ready' if all(capabilities.values()) else 'partial',
            'skill_version': VERSION, 'os': platform.system(), 'architecture': platform.machine(),
            'python': platform.python_version(),
            'tools': paths, 'tool_versions': versions,
            'installation': {'Darwin': 'Homebrew: exiftool、ffmpeg；MKV按需安装mkvtoolnix。',
                             'Windows': 'ExifTool、MKVToolNix官方发行包；FFmpeg从官网列出的构建来源获取。',
                             'Linux': '发行版签名仓库中的ExifTool、ffmpeg、mkvtoolnix。'},
            'note': '不自动安装、不调用网络、不修改系统配置。'}


def interactive(args):
    src = pathlib.Path(args.file).expanduser().resolve(strict=True)
    data = inspect(src, args)
    dump({'current': data['metadata'], 'ai_signals': data['ai_signals'], 'review_template': data['review_template']})
    review = data['review_template']
    review['kind'] = input('内容类别 photo/ai_generated/illustration/mixed/non_person/audio/unknown：').strip()
    review['people_scope'] = input('人物范围 real/fictional/mixed/none/unknown：').strip()
    review['evidence'] = input('预检依据（画面、来源或用户说明）：').strip()
    print('可用字段：' + ', '.join(FIELDS))
    changes = json.loads(input('输入set JSON对象，例如 {"title":"示例","creator":["作者"]}：'))
    remove = json.loads(input('输入remove JSON数组；不删除填 []：'))
    cfg = {'version': 1, 'inputs': [str(src)], 'output_dir': str(pathlib.Path(args.output_dir).resolve()),
           'storage': args.storage, 'review': review, 'set': changes, 'remove': remove}
    dump(cfg, args.save_config)
    print('配置已保存。用 plan --report 保存清单，确认后用 apply --confirmed-plan 指定该清单。')


def plan_fingerprint(plans):
    payload = json.dumps({'version': VERSION, 'plans': plans}, sort_keys=True,
                         ensure_ascii=False, separators=(',', ':'))
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def check_confirmation(path, report):
    approved = json.loads(pathlib.Path(path).read_text(encoding='utf-8'))
    if (not isinstance(approved, dict) or approved.get('command') != 'plan'
            or approved.get('version') != VERSION or approved.get('ready') is not True
            or approved.get('plan_id') != report['plan_id']
            or plan_fingerprint(approved.get('plans')) != report['plan_id']):
        raise Refused('确认清单无效或计划发生变化，请重新 plan 并确认。')


def read_batch(files, args):
    results = []
    for path in files:
        try:
            result = inspect(path, args)
        except (Refused, OSError, ValueError, ET.ParseError, subprocess.TimeoutExpired) as exc:
            result = {'path': str(path), 'media_type': media_type(path),
                      'metadata_precheck_complete': False, 'read_issues': [str(exc)[:2000]]}
        result['visual_review_required'] = result['media_type'] != 'audio'
        if result['read_issues']:
            result['precheck_status'] = ('partial_missing_exiftool' if result.get('metadata_tool_available') is False
                                         else 'partial')
        else:
            result['precheck_status'] = ('needs_user_or_provenance_review' if result['media_type'] == 'audio'
                                         else 'needs_visual_or_user_review')
        result['restriction'] = '未完成预检前不可添加真人身份、摄影或模特授权声明。'
        result['note'] = 'AI标识缺失不等于实拍；本程序不提供AI生成鉴定。'
        results.append(result)
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for tool in ('exiftool', 'ffprobe', 'ffmpeg', 'mkvextract', 'mkvpropedit'):
        parser.add_argument('--' + tool, help='显式指定可信工具路径')
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('doctor')
    for command in ('inspect', 'precheck', 'inventory'):
        child = sub.add_parser(command)
        child.add_argument('file', nargs='+', help='文件或目录；目录仅扫描当前层，最多512个媒体文件')
        child.add_argument('--report')
        if command == 'inventory':
            child.add_argument('--page-from-filename', action='store_true', help='从文件名补页并检查与内嵌页码的冲突')
            child.add_argument('--expected-pages', help='预期页码闭区间，例如 0-11')
            child.add_argument('--require', help='逗号分隔的必填字段，例如 creator,source,rights')
            child.add_argument('--markdown', help='另存为新的 Markdown 报告')
    child = sub.add_parser('init-config', help='仅生成待审阅的批量配置草稿')
    child.add_argument('file', nargs='+')
    child.add_argument('--output', required=True, help='新的 JSON 配置路径')
    child.add_argument('--output-dir', default='./output', help='媒体输出位置，相对于草稿所在目录')
    child.add_argument('--storage', choices=['embedded', 'sidecar'], default='embedded')
    child.add_argument('--page-from-filename', action='store_true', help='仅在摘要中提供页码建议')
    for command in ('plan', 'apply'):
        child = sub.add_parser(command)
        child.add_argument('config')
        child.add_argument('--report')
        if command == 'apply':
            child.add_argument('--confirmed-plan', required=True, help='用户核对通过的 plan --report 文件')
    child = sub.add_parser('interactive')
    child.add_argument('file')
    child.add_argument('--save-config', required=True)
    child.add_argument('--output-dir', required=True)
    child.add_argument('--storage', choices=['embedded', 'sidecar'], default='embedded')
    args = parser.parse_args()
    try:
        paths = (getattr(args, 'report', None), getattr(args, 'markdown', None))
        outputs = [pathlib.Path(path).resolve() for path in paths if path]
        if (len(outputs) != len(set(outputs)) or any(os.path.lexists(p) for p in paths if p)
                or any(not p.parent.is_dir() for p in outputs)):
            raise Refused('报告不能重名或覆盖已有文件，所在目录必须存在。')
        if args.command == 'doctor':
            dump(doctor(args))
        elif args.command == 'init-config':
            dump(init_config(expand_inputs(args.file), args))
        elif args.command == 'inventory':
            bounds, required = delivery.parse_rules(args.expected_pages, args.require)
            unknown = set(required) - set(FIELDS) - {'source'}
            if unknown:
                raise Refused('未知必填字段：' + ', '.join(sorted(unknown)))
            report = inventory(expand_inputs(args.file), args, page_from_filename=args.page_from_filename,
                               bounds=bounds, required=required)
            if args.report:
                dump(report, args.report)
            if args.markdown:
                with pathlib.Path(args.markdown).open('x', encoding='utf-8') as handle:
                    handle.write(delivery.markdown(report))
            dump(report)
            if report['unreadable']:
                return 2
            if report['delivery_status'] == 'FAIL':
                return 1
        elif args.command in ('inspect', 'precheck'):
            results = read_batch(expand_inputs(args.file), args)
            partial = any(item['read_issues'] for item in results)
            result = results[0] if len(results) == 1 else {'count': len(results), 'files': results,
                                                          'status': 'partial' if partial else 'complete'}
            if args.report:
                dump(result, args.report)
            dump(result)
            if partial:
                return 2
        elif args.command == 'interactive':
            interactive(args)
        else:
            jobs = load_config(args.config)
            for job in jobs:
                dest = job['dest']
                if dest in outputs or (job['source'].suffix.lower() == '.mkv'
                                       and dest.with_name(dest.name + '.tags.xml') in outputs):
                    raise Refused('报告路径不能与计划输出重名。')
            runtime = doctor(args)
            plans = [plan_job(job, args) for job in jobs]
            for job, plan in zip(jobs, plans):
                needed = ['python']
                if job['storage'] == 'embedded':
                    kind = media_type(job['source'])
                    needed += ['exiftool', {'image': 'Pillow', 'video': 'ffprobe', 'audio': 'mutagen'}[kind]]
                    if job['source'].suffix.lower() == '.mkv':
                        needed += ['mkvextract', 'mkvpropedit']
                for name in needed:
                    if not runtime['checks'][name]['ok']:
                        plan['issues'].append(name + '缺失、版本未知或低于兼容基线；运行doctor。')
                plan['ready'] = not plan['issues']
            public = [{k: v for k, v in p.items() if k != 'raw_before'} for p in plans]
            report = {'version': VERSION, 'time': dt.datetime.now(dt.timezone.utc).isoformat(),
                      'command': args.command, 'ready': all(p['ready'] for p in plans), 'plans': public}
            report['plan_id'] = plan_fingerprint(public)
            if args.command == 'apply':
                if report['ready']:
                    check_confirmation(args.confirmed_plan, report)
                report['runtime'] = runtime
            if args.command == 'apply' and report['ready']:
                report['results'] = []
                for job, plan in zip(jobs, plans):
                    try:
                        report['results'].append(apply_job(job, plan, args))
                    except Exception as exc:
                        report['results'].append({'source': str(job['source']), 'output': str(job['dest']),
                                                  'status': 'failed_unverified', 'error': str(exc)[:2000]})
                        report['ready'] = False
                        break
                report['completed'] = report['ready']
            if args.report:
                dump(report, args.report)
            dump(report)
            if not report['ready']:
                return 2
    except (Refused, OSError, ValueError, TypeError, KeyError, ET.ParseError, subprocess.TimeoutExpired) as exc:
        dump({'status': 'refused', 'error': str(exc)[:2000], 'originals_intentionally_modified': False})
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
