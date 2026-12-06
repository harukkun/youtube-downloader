"""In-place CapCut draft access for the subtitle review.

CapCut keeps its live copy in ``Timelines/<timeline-id>/draft_content.json`` and overwrites the
root ``draft_content.json`` from it on save, so reads prefer the timeline copy and writes touch
both copies (plus their ``.bak``/``template-2.tmp`` siblings). Writes are refused while CapCut runs:
the ``.locked`` marker is not a reliable sign that a project is closed.
"""
import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
import unicodedata
import uuid
from pathlib import Path

from auto_edit import capcut

PLACEHOLDER = re.compile(r'##_draftpath_placeholder_[^#]*##')
SIBLINGS = ('draft_content.json.bak', 'template-2.tmp')
STROKE_FLAG = 8


class Conflict(Exception):
    """The draft cannot be written safely right now (CapCut running, draft changed)."""


def library_root(configured=''):
    return Path(configured).expanduser() if configured else capcut.library_root()


def projects(root):
    result = {}
    if not root.is_dir():
        return result
    for folder in root.iterdir():
        if not folder.is_dir() or folder.name.startswith(('.', '_')) or folder.is_symlink():
            continue
        if not (folder / 'draft_content.json').is_file():
            continue
        ident = hashlib.sha256(str(folder).encode()).hexdigest()[:32]
        result[ident] = {'id': ident, 'name': folder.name, 'path': folder,
                         'modified': copies(folder)[0].stat().st_mtime}
    return result


def find_project(root, ident):
    entry = projects(root).get(ident)
    if not entry:
        raise FileNotFoundError('선택한 캡컷 프로젝트를 찾지 못했습니다.')
    return entry


def copies(folder):
    """Draft files in read-priority order: the live timeline copy first, then the root copy."""
    found = []
    layout = folder / 'timeline_layout.json'
    ids = []
    try:
        for dock in json.loads(layout.read_text(encoding='utf-8')).get('dockItems', []):
            ids += [i for i in dock.get('timelineIds', []) if isinstance(i, str)]
    except (OSError, ValueError, AttributeError):
        pass
    if not ids:
        # Some projects have no timeline_layout.json; Timelines/project.json names the live timeline.
        try:
            meta = json.loads((folder / 'Timelines' / 'project.json').read_text(encoding='utf-8'))
            live = [t.get('id') for t in meta.get('timelines', []) if isinstance(t, dict) and not t.get('is_marked_delete')]
            ids = live if len(live) > 1 else [i for i in [meta.get('main_timeline_id')] if isinstance(i, str)]
        except (OSError, ValueError, AttributeError):
            pass
    if len(ids) > 1:
        raise ValueError('타임라인이 여러 개인 프로젝트는 아직 지원하지 않습니다.')
    for ident in ids:
        if re.fullmatch(r'[A-Za-z0-9-]{1,64}', ident):
            path = folder / 'Timelines' / ident / 'draft_content.json'
            if path.is_file():
                found.append(path)
    found.append(folder / 'draft_content.json')
    return found


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def digests(folder):
    return {str(p.relative_to(folder)): digest(p) for p in copies(folder)}


def load(folder):
    return capcut.read_draft(copies(folder)[0])


def resolve(folder, raw):
    return Path(PLACEHOLDER.sub(lambda _: str(folder), raw or '')).expanduser()


def capcut_running():
    if sys.platform != 'darwin':
        return False
    try:
        return subprocess.run(['pgrep', '-x', 'CapCut'], capture_output=True, timeout=5).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---- timeline helpers -------------------------------------------------------------------------

def texts(data):
    return {t['id']: t for t in data['materials'].get('texts', [])}


def text_of(material):
    try:
        return json.loads(material['content'])['text']
    except (KeyError, TypeError, ValueError):
        return ''


def segment_index(data):
    return {s['id']: (track, s) for track in data['tracks'] for s in track['segments']}


def main_text_track(data):
    tracks = [t for t in data['tracks'] if t['type'] == 'text']
    mats = texts(data)
    scored = [(sum(mats.get(s['material_id'], {}).get('type') == 'subtitle' for s in t['segments']), len(t['segments']), i, t)
              for i, t in enumerate(tracks)]
    scored = [x for x in scored if x[0]]
    if not scored:
        raise ValueError('자막(subtitle) 트랙이 없는 프로젝트입니다. CapCut에서 자동 자막을 먼저 만들어주세요.')
    return max(scored, key=lambda x: (x[0], x[1], -x[2]))[3]


def subtitle_segments(data):
    """Every subtitle-type text segment, with its track, ordered by start time."""
    mats = texts(data)
    rows = []
    for track in data['tracks']:
        if track['type'] != 'text':
            continue
        for s in track['segments']:
            m = mats.get(s['material_id'])
            if m and m.get('type') == 'subtitle':
                rows.append((track, s, m))
    return sorted(rows, key=lambda r: r[1]['target_timerange']['start'])


def span(segment):
    t = segment['target_timerange']
    return t['start'], t['start'] + t['duration']


def snap(us, fps):
    fps = fps if fps and fps > 0 else 30.0
    return int(round(us / 1e6 * fps) * 1e6 / fps)


def _restyle(blob, text, style=None):
    c = json.loads(blob)
    c['text'] = text
    for st in c.get('styles', []):
        st['range'] = [0, len(text)]
        if style:
            if 'size' in style:
                st['size'] = style['size']
            if style.get('stroke') is False:
                st.pop('strokes', None)
            elif style.get('stroke') and style.get('stroke_width'):
                st['strokes'] = [{'width': style['stroke_width'], 'mode': 0,
                                  'content': {'solid': {'color': [0, 0, 0]}, 'render_type': 'solid'}}]
            if isinstance(style.get('font'), dict):
                st['font'] = {'path': style['font']['path'], 'id': style['font']['resource_id']}
    return json.dumps(c, ensure_ascii=False, separators=(',', ':'))


def set_text(material, text):
    material['content'] = _restyle(material['content'], text)
    try:
        material['base_content'] = _restyle(material['base_content'], text)
    except (KeyError, TypeError, ValueError):
        pass


def rebuild_words(material, duration_us):
    tokens = text_of(material).split(' ')
    total = sum(len(t) for t in tokens) or 1
    dur = max(0, duration_us // 1000)
    start, end, text, cur = [], [], [], 0
    for i, tok in enumerate(tokens):
        e = cur + dur * len(tok) // total
        start.append(cur), end.append(e), text.append(tok)
        cur = e
        if i < len(tokens) - 1:
            start.append(e), end.append(e), text.append(' ')
    material['words'] = {'start_time': start, 'end_time': end, 'text': text}


def set_span(segment, start, end, fps):
    a, b = snap(start, fps), snap(end, fps)
    if b <= a:
        raise ValueError('자막 길이가 0 이하가 되는 수정이 있습니다.')
    segment['target_timerange'] = {'start': a, 'duration': b - a}


def new_id():
    return str(uuid.uuid4()).upper()


def duplicate(data, segment):
    mats = texts(data)
    anims = {a['id']: a for a in data['materials'].get('material_animations', [])}
    clone = copy.deepcopy(segment)
    clone['id'] = new_id()
    material = copy.deepcopy(mats[segment['material_id']])
    material['id'] = new_id()
    data['materials']['texts'].append(material)
    clone['material_id'] = material['id']
    refs = []
    for ref in segment.get('extra_material_refs', []):
        if ref in anims:
            anim = copy.deepcopy(anims[ref])
            anim['id'] = new_id()
            data['materials']['material_animations'].append(anim)
            refs.append(anim['id'])
        else:
            refs.append(ref)
    clone['extra_material_refs'] = refs
    return clone, material


def subtitle_template(root, exclude=None):
    """A subtitle (track skeleton, segment, material, referenced materials) borrowed from another project.

    Used when a project has no subtitles yet: CapCut needs a complete text material to show one, so new
    subtitles start as copies of the newest project's last subtitle and are then restyled.
    """
    exclude = Path(exclude).resolve() if exclude else None
    for entry in sorted(projects(root).values(), key=lambda p: p['modified'], reverse=True):
        if exclude and Path(entry['path']).resolve() == exclude:
            continue
        try:
            data = load(entry['path'])
            track = main_text_track(data)
        except (OSError, ValueError, KeyError):
            continue
        mats = texts(data)
        segs = [s for s in track['segments'] if mats.get(s['material_id'], {}).get('type') == 'subtitle']
        if not segs:
            continue
        seg = max(segs, key=lambda s: s['target_timerange']['start'])
        refs = set(seg.get('extra_material_refs', []))
        extras = {group: [copy.deepcopy(m) for m in items if isinstance(m, dict) and m.get('id') in refs]
                  for group, items in data['materials'].items() if isinstance(items, list) and group != 'texts'}
        return {'project': entry['name'], 'track': {k: v for k, v in track.items() if k != 'segments'},
                'segment': copy.deepcopy(seg), 'material': copy.deepcopy(mats[seg['material_id']]),
                'extras': {g: items for g, items in extras.items() if items}}
    return None


def instantiate(data, template):
    """Insert a fresh copy of a borrowed subtitle; returns (segment, material)."""
    material = copy.deepcopy(template['material'])
    material.update(id=new_id(), type='subtitle', recognize_task_id='', relevance_segment=[], group_id='')
    data['materials'].setdefault('texts', []).append(material)
    segment = copy.deepcopy(template['segment'])
    segment.update(id=new_id(), material_id=material['id'])
    refs = []
    for group, items in template.get('extras', {}).items():
        for item in items:
            clone = copy.deepcopy(item)
            clone['id'] = new_id()
            data['materials'].setdefault(group, []).append(clone)
            refs.append(clone['id'])
    segment['extra_material_refs'] = refs
    return segment, material


def ensure_track(data, template):
    """The project's main subtitle track, created from the template's track when there is none."""
    try:
        return main_text_track(data)
    except ValueError:
        pass
    track = {**copy.deepcopy(template['track']), 'id': new_id(), 'segments': []}
    data['tracks'].append(track)
    return track


def remove(data, track, segment):
    track['segments'].remove(segment)
    refs = set(segment.get('extra_material_refs', []))
    data['materials']['texts'] = [t for t in data['materials']['texts'] if t['id'] != segment['material_id']]
    if 'material_animations' in data['materials']:
        data['materials']['material_animations'] = [a for a in data['materials']['material_animations'] if a['id'] not in refs]


def apply_style(material, segment, style, canvas_height):
    material['content'] = _restyle(material['content'], text_of(material), style)
    if 'size' in style:
        material['font_size'] = float(style['size'])
    if style.get('stroke') is False and isinstance(material.get('check_flag'), int):
        material['check_flag'] &= ~STROKE_FLAG
    if style.get('stroke') and style.get('stroke_width'):
        material.update(border_width=style['stroke_width'], border_color='#000000', border_alpha=1.0)
        if isinstance(material.get('check_flag'), int):
            material['check_flag'] |= STROKE_FLAG
    font = style.get('font')
    if isinstance(font, dict):
        material.update(font_path=font['path'], font_title=font['title'], font_resource_id=font['resource_id'],
                        font_source_platform=font.get('source_platform', 1), font_id='',
                        fonts=[{**font['entry'], 'id': new_id()}])
    if 'box' in style:
        material['fixed_width'] = float(style['box'])
    if 'y' in style:
        segment['clip']['transform']['y'] = style['y'] / canvas_height


def font_spec(material):
    """The fields CapCut needs to show ``material``'s font elsewhere, or None for the system font."""
    fonts = material.get('fonts') or []
    path, title = material.get('font_path') or '', material.get('font_title') or ''
    if not fonts or not material.get('font_resource_id') or not Path(path).is_file():
        return None
    entry = {k: v for k, v in fonts[0].items() if k != 'id'}
    return {'title': title, 'path': path, 'resource_id': material['font_resource_id'],
            'source_platform': material.get('font_source_platform', 1), 'entry': entry}


def find_font(title, data, root):
    """Look up an installed CapCut font by its title: this project first, then the others (newest first).

    CapCut on macOS stores titles decomposed (NFD), so names are compared in NFC.
    """
    title = unicodedata.normalize('NFC', title or '')

    def search(d):
        for m in d['materials'].get('texts', []):
            if unicodedata.normalize('NFC', m.get('font_title') or '') == title:
                spec = font_spec(m)
                if spec:
                    return spec
        return None

    found = search(data)
    if found or not title:
        return found
    for entry in sorted(projects(root).values(), key=lambda p: p['modified'], reverse=True):
        try:
            found = search(load(entry['path']))
        except (OSError, ValueError, KeyError):
            continue
        if found:
            return found
    return None


# ---- applying reviewed operations -------------------------------------------------------------

def apply(data, ops):
    """Apply reviewed operations to one draft copy in memory.

    Ops reference segment ids, so the same list applies to both copies. Times are microseconds.
    """
    fps = float(data.get('fps') or 30)
    canvas_height = float((data.get('canvas_config') or {}).get('height') or 1920)
    try:
        main = main_text_track(data)
    except ValueError:
        main = None                       # no subtitles yet: only borrowed-template adds can apply
    index = segment_index(data)
    mats = texts(data)
    summary = {'edit': 0, 'split': 0, 'delete': 0, 'add': 0, 'move': 0, 'style': 0, 'retime': 0}
    emptied = set()

    def lookup(sid):
        if sid not in index:
            raise Conflict('프로젝트 자막이 분석 이후 바뀌었습니다. 다시 분석해주세요.')
        return index[sid]

    for op in ops:
        kind = op['op']
        if kind == 'add' and op.get('segment') is None:
            if not op.get('template'):
                raise ValueError('새 자막에 쓸 견본이 없습니다. 다시 분석해주세요.')
            main = ensure_track(data, op['template'])
            clone, cm = instantiate(data, op['template'])
            if op.get('style'):
                apply_style(cm, clone, op['style'], canvas_height)
            set_text(cm, op['text'])
            cm['recognize_text'] = op['text']
            set_span(clone, op['start'], op['end'], fps)
            rebuild_words(cm, clone['target_timerange']['duration'])
            main['segments'].append(clone)
            summary['add'] += 1
            continue
        if main is None:
            raise ValueError('자막(subtitle) 트랙이 없는 프로젝트입니다.')
        track, seg = lookup(op['segment'])
        material = mats[seg['material_id']]
        if kind == 'delete':
            remove(data, track, seg)
            emptied.add(id(track))
            summary['delete'] += 1
            continue
        if kind == 'add':
            clone, cm = duplicate(data, seg)
            set_text(cm, op['text'])
            set_span(clone, op['start'], op['end'], fps)
            rebuild_words(cm, clone['target_timerange']['duration'])
            main['segments'].append(clone)
            summary['add'] += 1
            continue
        if kind == 'split':
            parts = op['parts']
            if len(parts) < 2:
                raise ValueError('분할에는 두 개 이상의 자막이 필요합니다.')
            for part in parts[1:]:
                clone, cm = duplicate(data, seg)
                set_text(cm, part['text'])
                set_span(clone, part['start'], part['end'], fps)
                rebuild_words(cm, clone['target_timerange']['duration'])
                track['segments'].append(clone)
            set_text(material, parts[0]['text'])
            set_span(seg, parts[0]['start'], parts[0]['end'], fps)
            rebuild_words(material, seg['target_timerange']['duration'])
            summary['split'] += 1
            continue
        if kind == 'edit':
            changed = False
            if 'text' in op and op['text'] != text_of(material):
                set_text(material, op['text'])
                summary['edit'] += 1
                changed = True
            if 'start' in op or 'end' in op:
                a, b = span(seg)
                set_span(seg, op.get('start', a), op.get('end', b), fps)
                summary['retime'] += 1
                changed = True
            if changed:
                rebuild_words(material, seg['target_timerange']['duration'])
            continue
        if kind == 'move':
            if track is not main:
                track['segments'].remove(seg)
                for key in ('track_render_index', 'render_index'):
                    if main['segments'] and key in main['segments'][0]:
                        seg[key] = main['segments'][0][key]
                main['segments'].append(seg)
                emptied.add(id(track))
                summary['move'] += 1
            continue
        if kind == 'style':
            apply_style(material, seg, op['style'], canvas_height)
            summary['style'] += 1
            continue
        raise ValueError(f'알 수 없는 수정 종류입니다: {kind}')

    data['tracks'] = [t for t in data['tracks'] if not (id(t) in emptied and t['type'] == 'text' and not t['segments'])]
    for track in data['tracks']:
        if track['type'] == 'text':
            track['segments'].sort(key=lambda s: s['target_timerange']['start'])
    check(data)
    return summary


def check(data):
    mats = texts(data)
    known = {m['id'] for group in data['materials'].values() if isinstance(group, list)
             for m in group if isinstance(m, dict) and 'id' in m}
    seen = set()
    for track in data['tracks']:
        last = None
        for s in track['segments']:
            if s['id'] in seen:
                raise ValueError('중복된 세그먼트가 생겼습니다.')
            seen.add(s['id'])
            if track['type'] != 'text':
                continue
            if s['material_id'] not in mats:
                raise ValueError('자막 소재 참조가 깨졌습니다.')
            if any(ref not in known for ref in s.get('extra_material_refs', [])):
                raise ValueError('자막 부가 소재 참조가 깨졌습니다.')
            a, b = span(s)
            if last is not None and a < last:
                raise ValueError(f'같은 트랙에서 자막이 겹칩니다: {a / 1e6:.2f}초 「{text_of(mats[s["material_id"]])}」')
            last = b


def serialize(data):
    return json.dumps(data, ensure_ascii=False, separators=(',', ':'))


def write(folder, ops, expected):
    """Back up, apply ``ops`` to every copy and write it. Returns (summary, backup folder)."""
    if capcut_running():
        raise Conflict('CapCut이 실행 중입니다. CapCut을 완전히 종료(⌘Q)한 뒤 다시 적용해주세요.')
    if digests(folder) != expected:
        raise Conflict('프로젝트가 분석 이후 바뀌었습니다. 다시 분석해주세요.')
    paths = copies(folder)
    results, summary = [], None
    for path in paths:
        data = capcut.read_draft(path)
        s = apply(data, ops)
        summary = summary or s
        results.append((path, serialize(data)))
    backup = folder / ('_backup_자막검수_' + time.strftime('%Y%m%d-%H%M%S'))
    for path in paths:
        target = backup / ('timeline' if path.parent != folder else 'root')
        target.mkdir(parents=True, exist_ok=True)
        for name in ('draft_content.json',) + SIBLINGS:
            if (path.parent / name).is_file():
                shutil.copy2(path.parent / name, target / name)
    for path, text in results:
        for name in ('draft_content.json',) + SIBLINGS:
            target = path.parent / name
            if name == 'draft_content.json' or target.is_file():
                temp = target.with_name(target.name + '.subtitle-review.tmp')
                temp.write_text(text, encoding='utf-8')
                temp.replace(target)
    loaded = [capcut.read_draft(p) for p in paths]
    for data in loaded:
        check(data)
    if len(loaded) > 1 and any(_text_view(d) != _text_view(loaded[0]) for d in loaded[1:]):
        raise ValueError('두 편집본의 자막이 서로 다르게 저장되었습니다. 백업 폴더에서 복원해주세요: ' + str(backup))
    return summary, backup


def _text_view(data):
    mats = texts(data)
    return [(span(s), mats[s['material_id']]['content'], s['clip']['transform']['y'])
            for track in data['tracks'] if track['type'] == 'text' for s in track['segments']]
