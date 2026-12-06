import json
import os
import shutil
import tempfile
import threading
import unicodedata
import unittest
from pathlib import Path
from unittest.mock import patch

import app as appmod
from subtitle_review import align, audio, draft as drafts, rules
from subtitle_review.service import Service

US = 1_000_000


def _text(ident, text, size=16, stroke=True):
    style = {'fill': {'content': {'solid': {'color': [1, 1, 1]}, 'render_type': 'solid'}}, 'range': [0, len(text)], 'size': size,
             'font': {'path': '/nonexistent/font.ttf', 'id': '1'}}
    if stroke:
        style['strokes'] = [{'width': 0.12, 'mode': 0, 'content': {'solid': {'color': [0, 0, 0]}, 'render_type': 'solid'}}]
    content = json.dumps({'styles': [style], 'text': text}, ensure_ascii=False)
    return {'id': ident, 'type': 'subtitle', 'content': content, 'base_content': content, 'font_size': float(size),
            'font_path': '/nonexistent/font.ttf', 'check_flag': 15, 'recognize_text': text, 'fixed_width': 720.0,
            'words': {'start_time': [0], 'end_time': [100], 'text': [text]}}


def _seg(ident, material, start, end, y=0.5343, anim=None):
    return {'id': ident, 'material_id': material, 'target_timerange': {'start': int(start * US), 'duration': int((end - start) * US)},
            'source_timerange': None, 'extra_material_refs': [anim] if anim else [], 'render_index': 14001, 'track_render_index': 6,
            'clip': {'scale': {'x': 1.0, 'y': 1.0}, 'rotation': 0.0, 'transform': {'x': 0.0, 'y': y}, 'flip': {'vertical': False, 'horizontal': False}, 'alpha': 1.0},
            'volume': 1.0, 'visible': True}


def sample_draft():
    subs = [('s1', '고등어 자체는 지금', 0.0, 1.0), ('s2', '꼭 해 드세요', 1.0, 2.0), ('s3', '고춧가루 네 개', 4.0, 5.0),
            ('s4', '자', 5.0, 5.04), ('s5', '다진 생강 자 후추는 적당히', 6.0, 7.0)]
    texts, anims, segs = [], [], []
    for sid, text, a, b in subs:
        texts.append(_text('m' + sid, text))
        anims.append({'id': 'a' + sid, 'type': 'sticker_animation', 'animations': []})
        segs.append(_seg(sid, 'm' + sid, a, b, anim='a' + sid))
    texts.append(_text('ms6', '아 마술 여섯 스푼'))
    anims.append({'id': 'as6', 'type': 'sticker_animation', 'animations': []})
    return {
        'id': 'DRAFT', 'fps': 30.0, 'duration': 9 * US, 'canvas_config': {'width': 1080, 'height': 1920},
        'config': {'video_mute': True},
        'materials': {
            'texts': texts, 'material_animations': anims,
            'videos': [{'id': 'v1', 'type': 'video', 'path': '##_draftpath_placeholder_ABC_##/materials/video/a.mov', 'material_name': 'a.mov'},
                       {'id': 'wm', 'type': 'photo', 'path': '/x/wm.png', 'material_name': '워터마크 (알쿡 로고).png'}],
            'audios': [{'id': 'au', 'type': 'extract_music', 'path': '##_draftpath_placeholder_ABC_##/materials/audio/voice.mp3', 'name': 'voice.mp3'}],
        },
        'tracks': [
            {'id': 't0', 'type': 'video', 'attribute': 1, 'segments': [_seg('v', 'v1', 0, 9) | {'volume': 0.0}]},
            {'id': 't1', 'type': 'video', 'attribute': 0, 'segments': [_seg('w', 'wm', 2.0, 9)]},
            {'id': 't6', 'type': 'text', 'segments': segs},
            {'id': 't7', 'type': 'text', 'segments': [_seg('s6', 'ms6', 5.0, 5.9, anim='as6')]},
            {'id': 't8', 'type': 'audio', 'attribute': 0, 'segments': [
                _seg('au1', 'au', 0, 4) | {'source_timerange': {'start': 10 * US, 'duration': 4 * US}},
                _seg('au2', 'au', 4, 9) | {'source_timerange': {'start': 20 * US, 'duration': 5 * US}}]},
        ],
    }


def write_project(root, name='프로젝트', data=None):
    folder = root / name
    data = data or sample_draft()
    (folder / 'Timelines' / 'DRAFT').mkdir(parents=True)
    (folder / 'materials' / 'audio').mkdir(parents=True)
    (folder / 'materials' / 'audio' / 'voice.mp3').write_bytes(b'fake')
    text = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    for path in (folder / 'draft_content.json', folder / 'draft_content.json.bak', folder / 'template-2.tmp',
                 folder / 'Timelines/DRAFT/draft_content.json', folder / 'Timelines/DRAFT/draft_content.json.bak'):
        path.write_text(text, encoding='utf-8')
    (folder / 'timeline_layout.json').write_text(json.dumps({'dockItems': [{'timelineIds': ['DRAFT']}]}))
    return folder


def texts_of(data):
    mats = drafts.texts(data)
    return [(round(s['target_timerange']['start'] / US, 2), drafts.text_of(mats[s['material_id']]))
            for t in data['tracks'] if t['type'] == 'text' for s in t['segments']]


class RulesTest(unittest.TestCase):
    def test_numbers_and_spacing(self):
        cases = {'고춧가루 네 개': '고춧가루 4개', '간장 다섯 개': '간장 5개', '식초 하나': '식초 1개', '밀가루 한 숟가락': '밀가루 1숟가락',
                 '소금 한 숟갈 넣고': '소금 1숟갈 넣고', '한두 숟가락 넣으세요': '1~2숟가락 넣으세요', '맛술 여섯 스푼': '맛술 6스푼',
                 '물을 1 리터예요': '물을 1리터예요', '꼭 해 드세요': '꼭 해드세요', '자 한 두 숟가락 드세요': '자 1~2숟가락 드세요',
                 '물을 1리터에요.': '물을 1리터에요', '살을 좀 단단하게 해 주면은': '살을 좀 단단하게 해주면은',
                 # unchanged: "한" meaning "about", idioms, interjections
                 '한 3분의 1만 넣으세요': '한 3분의 1만 넣으세요', '양념장 한 번도 없는구나': '양념장 한 번도 없는구나',
                 '자 봅시다': '자 봅시다', '이거 하나 더': '이거 하나 더'}
        for src, want in cases.items():
            self.assertEqual(rules.normalize(src)[0], want, src)
        self.assertEqual(rules.normalize('물을 1 리터예요', attach_units=False)[0], '물을 1 리터예요')

    def test_split_lines_balances_and_recurses(self):
        measure = lambda t: len(t) * 60
        self.assertEqual(rules.split_lines('짧은 자막', measure, 900), [])
        self.assertEqual(rules.split_lines('끓이면서 비린내가 같이 날아가요', measure, 900), ['끓이면서 비린내가', '같이 날아가요'])
        self.assertTrue(all(measure(p) <= 900 for p in rules.split_lines('하나 둘 셋 넷 다섯 여섯 일곱 여덟 아홉 열 열하나 열둘', measure, 400)))
        self.assertEqual(rules.split_lines('글자', lambda t: None, 10), [])

    def test_style_detection(self):
        data = sample_draft()
        mat, seg = data['materials']['texts'][0], data['tracks'][2]['segments'][0]
        cur = rules.style_of(mat, seg, 1920)
        self.assertEqual(cur, {'size': 16, 'stroke': True, 'stroke_width': 0.12, 'y': 1026, 'font': '', 'box': 720.0})
        self.assertTrue(rules.needs_style(cur, {'size': 11, 'stroke': False, 'y': 1095}))
        body = {'size': 16, 'stroke': True, 'stroke_width': 0.12, 'box': rules.box_width(1080, 1920)}
        self.assertFalse(rules.needs_style(cur, body))
        self.assertTrue(rules.needs_style(cur, {**body, 'font': '카페24 단정해'}))
        self.assertTrue(rules.needs_style({**cur, 'box': -1.0}, body))
        self.assertEqual(rules.box_width(1080, 1920), 720)

    def test_strip_leading_fillers(self):
        fillers = rules.filler_words(rules.DEFAULT_FILLERS)
        cases = {'자 자 불 1리터 넣으면 됩니다': '불 1리터 넣으면 됩니다', '네 이게 조금 진할 수 있으니까': '이게 조금 진할 수 있으니까',
                 '어 냄새 미쳤어': '냄새 미쳤어', '자, 이제 밑간을': '이제 밑간을', '네': '',
                 # unchanged: counted amounts, words that only start with a filler syllable, fillers mid-sentence
                 '네 개 넣어요': '네 개 넣어요', '어우 벌써 맛있다': '어우 벌써 맛있다', '자신 있게': '자신 있게',
                 '다진 생강 자 후추는': '다진 생강 자 후추는'}
        for src, want in cases.items():
            self.assertEqual(rules.strip_fillers(src, fillers), want, src)
        self.assertEqual(rules.strip_fillers('자 이제', ()), '자 이제')


class AlignTest(unittest.TestCase):
    words = [{'start': 0.05, 'end': 0.5, 'word': '고등어'}, {'start': 0.5, 'end': 0.9, 'word': ' 자체는'},
             {'start': 1.30, 'end': 1.6, 'word': ' 꼭'}, {'start': 1.6, 'end': 1.9, 'word': ' 해드세요'},
             {'start': 6.0, 'end': 6.6, 'word': ' 다진'}, {'start': 6.6, 'end': 6.95, 'word': ' 생강'},
             {'start': 7.1, 'end': 7.6, 'word': ' 후추는'}, {'start': 7.6, 'end': 8.2, 'word': ' 적당히'}]

    def subs(self):
        return [{'text': '고등어 자체는 지금', 'start': 0.0, 'end': 1.0}, {'text': '꼭 해 드세요', 'start': 1.0, 'end': 2.0},
                {'text': '다진 생강 자 후추는 적당히', 'start': 6.0, 'end': 7.0}]

    def test_uncovered_speech_and_sync(self):
        subs = self.subs()
        gaps = align.uncovered(subs, self.words)
        self.assertEqual([g['text'] for g in gaps], ['후추는 적당히'])
        matched = align.match(subs, self.words)
        spans = align.propose_spans(subs, matched, self.words)
        self.assertEqual(spans[1][0], 1.30)            # "꼭" starts 0.3 s late
        self.assertIsNone(spans[0])

    def test_split_times_follow_words(self):
        times = align.split_times(['다진 생강', '후추는 적당히'], 6.0, 8.3, self.words)
        self.assertEqual(times[0], (6.0, 7.1))
        self.assertEqual(times[1], (7.1, 8.3))


class AudioTest(unittest.TestCase):
    def test_mix_command_maps_cut_segments_and_flags_overlaps(self):
        with tempfile.TemporaryDirectory() as d:
            folder = write_project(Path(d))
            data = drafts.load(folder)
            rows = audio.audible(data, folder)
            self.assertEqual(len(rows), 2)                      # muted main video is skipped
            self.assertTrue(rows[0]['path'].startswith(str(folder)))
            cmd = ' '.join(audio.mix_command(rows, 9, Path(d) / 'out.wav'))
            self.assertIn('atrim=start=10.000000:duration=4.000000', cmd)
            self.assertIn('adelay=4000', cmd)
            self.assertEqual(audio.overlaps(rows), [])
            rows.append(dict(rows[1], start=4.5, end=5.5))
            self.assertEqual(len(audio.overlaps(sorted(rows, key=lambda r: r['start']))), 1)


class DraftTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = write_project(Path(self.tmp.name))

    def test_library_root_prefers_setting_then_env_then_external_drive(self):
        with patch.dict(os.environ, {}, clear=False), patch('auto_edit.capcut.sys.platform', 'darwin'):
            os.environ.pop('CAPCUT_DRAFTS_DIR', None)
            self.assertEqual(drafts.library_root(''), Path('/Volumes/WD_2TB/CapCut/User Data/Projects/com.lveditor.draft'))
            self.assertEqual(drafts.library_root(self.tmp.name), Path(self.tmp.name))
            os.environ['CAPCUT_DRAFTS_DIR'] = self.tmp.name
            self.assertEqual(drafts.library_root(''), Path(self.tmp.name).resolve())

    def test_copies_prefer_live_timeline(self):
        paths = drafts.copies(self.folder)
        self.assertEqual([p.relative_to(self.folder).as_posix() for p in paths], ['Timelines/DRAFT/draft_content.json', 'draft_content.json'])

    def test_copies_without_timeline_layout_use_project_json(self):
        (self.folder / 'timeline_layout.json').unlink()
        (self.folder / 'Timelines' / 'project.json').write_text(json.dumps(
            {'main_timeline_id': 'DRAFT', 'timelines': [{'id': 'DRAFT', 'is_marked_delete': False}, {'id': 'OLD', 'is_marked_delete': True}]}))
        paths = drafts.copies(self.folder)
        self.assertEqual([p.relative_to(self.folder).as_posix() for p in paths], ['Timelines/DRAFT/draft_content.json', 'draft_content.json'])

    def test_apply_operations(self):
        data = drafts.load(self.folder)
        summary = drafts.apply(data, [
            {'op': 'delete', 'segment': 's4'},
            {'op': 'move', 'segment': 's6'},
            {'op': 'style', 'segment': 's1', 'style': {'size': 11, 'stroke': False, 'y': 1095}},
            {'op': 'edit', 'segment': 's2', 'text': '꼭 해드세요', 'start': int(1.3 * US), 'end': 2 * US},
            {'op': 'split', 'segment': 's5', 'parts': [{'text': '다진 생강', 'start': 6 * US, 'end': int(6.5 * US)},
                                                         {'text': '후추는 적당히', 'start': int(6.5 * US), 'end': 7 * US}]},
            {'op': 'add', 'segment': 's3', 'text': '간장 5개', 'start': int(5.9 * US), 'end': 6 * US}])
        self.assertEqual(summary['split'], 1)
        self.assertEqual([t['type'] for t in data['tracks']].count('text'), 1)        # emptied track removed
        got = texts_of(data)
        self.assertIn((1.3, '꼭 해드세요'), got)
        self.assertIn((5.0, '아 마술 여섯 스푼'), got)
        self.assertIn((6.5, '후추는 적당히'), got)
        self.assertNotIn('자', [t for _, t in got])
        mats = drafts.texts(data)
        s1 = next(s for s in data['tracks'][2]['segments'] if s['id'] == 's1')
        m1 = mats[s1['material_id']]
        style = json.loads(m1['content'])['styles'][0]
        self.assertEqual((style['size'], 'strokes' in style, m1['check_flag'], round(s1['clip']['transform']['y'] * 1920)), (11, False, 7, 1095))
        edited = json.loads(mats['ms2']['content'])
        self.assertEqual(edited['styles'][0]['range'], [0, len('꼭 해드세요')])
        self.assertEqual(json.loads(mats['ms2']['base_content'])['text'], '꼭 해드세요')
        self.assertNotIn('ms4', mats)
        new = [s for s in data['tracks'][2]['segments'] if s['id'] not in {'s1', 's2', 's3', 's5', 's6'}]
        self.assertEqual(len(new), 2)
        self.assertTrue(all(s['extra_material_refs'][0] not in ('as3', 'as5') for s in new))   # own animation copies

    def test_apply_rejects_overlap_and_unknown_segment(self):
        data = drafts.load(self.folder)
        with self.assertRaisesRegex(ValueError, '겹칩니다'):
            drafts.apply(data, [{'op': 'move', 'segment': 's6'}])                     # s4 still at 5.0
        with self.assertRaises(drafts.Conflict):
            drafts.apply(drafts.load(self.folder), [{'op': 'delete', 'segment': 'nope'}])

    def test_write_updates_every_copy_with_backup(self):
        expected = drafts.digests(self.folder)
        with patch.object(drafts, 'capcut_running', return_value=False):
            summary, backup = drafts.write(self.folder, [{'op': 'edit', 'segment': 's3', 'text': '고춧가루 4개'}], expected)
        self.assertEqual(summary['edit'], 1)
        for rel in ('draft_content.json', 'draft_content.json.bak', 'template-2.tmp', 'Timelines/DRAFT/draft_content.json',
                    'Timelines/DRAFT/draft_content.json.bak'):
            self.assertIn('고춧가루 4개', (self.folder / rel).read_text(encoding='utf-8'), rel)
        self.assertIn('고춧가루 네 개', (backup / 'root' / 'draft_content.json').read_text(encoding='utf-8'))
        self.assertIn('고춧가루 네 개', (backup / 'timeline' / 'draft_content.json').read_text(encoding='utf-8'))
        self.assertFalse((self.folder / 'Timelines/DRAFT/template-2.tmp').exists())     # siblings only when present

    def test_write_refuses_running_capcut_and_changed_draft(self):
        expected = drafts.digests(self.folder)
        ops = [{'op': 'edit', 'segment': 's3', 'text': 'x'}]
        with patch.object(drafts, 'capcut_running', return_value=True), self.assertRaisesRegex(drafts.Conflict, 'CapCut'):
            drafts.write(self.folder, ops, expected)
        (self.folder / 'Timelines/DRAFT/draft_content.json').write_text(json.dumps(sample_draft()), encoding='utf-8')
        with patch.object(drafts, 'capcut_running', return_value=False), self.assertRaisesRegex(drafts.Conflict, '바뀌었습니다'):
            drafts.write(self.folder, ops, expected)
        self.assertIn('고춧가루 네 개', (self.folder / 'draft_content.json').read_text(encoding='utf-8'))


SETTINGS = {**appmod.subtitle_review_defaults(), 'backend': 'codex', 'model': 'gpt-5.6-luna'}
ASR_WORDS = [{'start': 0.05, 'end': 0.5, 'word': '고등어'}, {'start': 0.5, 'end': 0.9, 'word': ' 자체는'},
             {'start': 1.02, 'end': 1.4, 'word': ' 꼭'}, {'start': 1.4, 'end': 1.9, 'word': ' 해드세요'},
             {'start': 4.0, 'end': 4.4, 'word': ' 고춧가루'}, {'start': 4.4, 'end': 4.9, 'word': ' 4개'},
             {'start': 6.0, 'end': 6.4, 'word': ' 다진'}, {'start': 6.4, 'end': 6.9, 'word': ' 생강'},
             {'start': 7.05, 'end': 7.5, 'word': ' 후추는'}, {'start': 7.5, 'end': 8.0, 'word': ' 적당히'}]


def fake_llm(system, prompt, schema, backend, model):
    items = []
    for line in prompt.split('\n'):
        parts = line.split('\t')
        if len(parts) != 5 or not parts[0].isdigit():
            continue
        ident, kind, _, text, heard = int(parts[0]), parts[1], parts[2], parts[3], parts[4]
        if kind == 'gap':
            items.append({'id': ident, 'action': 'add', 'text': heard, 'category': 'other', 'reason': '자막 없는 말', 'needs_check': False})
        elif text == '다진 생강 자 후추는 적당히':
            items.append({'id': ident, 'action': 'edit', 'text': '다진 생강', 'category': 'typo', 'reason': '뒤 말은 다음 자막', 'needs_check': False})
        elif text == '아 마술 여섯 스푼':
            items.append({'id': ident, 'action': 'edit', 'text': '맛술 여섯 스푼', 'category': 'ingredient', 'reason': '맛술', 'needs_check': True})
        else:
            items.append({'id': ident, 'action': 'keep', 'text': text, 'category': 'other', 'reason': '', 'needs_check': False})
    return {'items': items}


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.folder = write_project(root / 'projects')
        self.settings = {**SETTINGS, 'projects_dir': str(root / 'projects')}
        self.svc = Service(root / 'data', fake_llm, lambda: self.settings)

    def analysed(self):
        project = next(iter(drafts.projects(Path(self.settings['projects_dir'])).values()))
        with patch('threading.Thread.start'):
            state = self.svc.create({'project_id': project['id'], 'ingredients': '고등어, 맛술'})
        cues = [{'id': 1, 'start_ms': 0, 'end_ms': 8000, 'text': '', 'words': ASR_WORDS}]
        with patch('subtitle_review.audio.mixdown') as mix, patch('cooking_audio.asr.transcribe', return_value=(cues, False)) as tr:
            self.svc.analyse(state['id'], threading.Event())
        self.assertEqual(tr.call_args.kwargs['model'], 'mlx-community/whisper-large-v3-turbo')
        mix.assert_called_once()
        return self.svc.get(state['id'])

    def test_review_table(self):
        state = self.analysed()
        self.assertEqual(state['status'], 'ready')
        self.assertEqual(state['hook_end'], 2.0)
        by_text = {(i['current'] or {}).get('text', '+' + i['text']): i for i in state['items']}
        self.assertEqual(by_text['고춧가루 네 개']['text'], '고춧가루 4개')
        self.assertIn('number', by_text['고춧가루 네 개']['categories'])
        self.assertTrue(by_text['자']['delete'])
        self.assertEqual(by_text['꼭 해 드세요']['text'], '꼭 해드세요')
        self.assertIn('style', by_text['꼭 해 드세요']['categories'])            # starts before the watermark
        self.assertIn('style', by_text['고등어 자체는 지금']['categories'])
        self.assertNotIn('style', by_text['고춧가루 네 개']['categories'])
        self.assertEqual(by_text['다진 생강 자 후추는 적당히']['text'], '다진 생강')
        self.assertIn('+후추는 적당히', by_text)
        moved = by_text['아 마술 여섯 스푼']
        self.assertEqual((moved['text'], moved['move'], moved['accepted']), ('맛술 6스푼', True, False))

    def test_apply_writes_project(self):
        state = self.analysed()
        choices = [{'id': i['id'], 'accepted': True, 'text': i['text']} for i in state['items']]
        with patch.object(drafts, 'capcut_running', return_value=False):
            result = self.svc.apply(state['id'], choices)
        self.assertTrue(Path(result['backup']).is_dir())
        data = drafts.load(self.folder)
        got = [t for _, t in texts_of(data)]
        self.assertEqual(got, ['고등어 자체는 지금', '꼭 해드세요', '고춧가루 4개', '맛술 6스푼', '다진 생강', '후추는 적당히'])
        self.assertEqual(self.svc.get(state['id'])['status'], 'applied')
        with self.assertRaisesRegex(ValueError, '준비된'):
            self.svc.apply(state['id'], choices)

    def test_user_split_and_rejection(self):
        state = self.analysed()
        choices = []
        for i in state['items']:
            if (i['current'] or {}).get('text') == '고춧가루 네 개':
                choices.append({'id': i['id'], 'accepted': True, 'text': '고춧가루 / 4개'})
            else:
                choices.append({'id': i['id'], 'accepted': False})
        with patch.object(drafts, 'capcut_running', return_value=False):
            self.svc.apply(state['id'], choices)
        got = texts_of(drafts.load(self.folder))
        self.assertIn('고춧가루', [t for _, t in got])
        self.assertIn('4개', [t for _, t in got])
        self.assertIn('자', [t for _, t in got])                                    # rejected deletion kept


class DefaultStyleTest(unittest.TestCase):
    """CapCut auto subtitles arrive in the system font; the review gives the body the channel style."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        font_file = root / 'font.ttf'
        font_file.write_bytes(b'fake')
        data = sample_draft()
        for m in data['materials']['texts']:
            c = json.loads(m['content'])
            c['styles'][0].update(size=10.0, font={'id': '', 'path': '/Applications/CapCut.app/SystemFont/en.ttf'})
            c['styles'][0].pop('strokes', None)
            m.update(content=json.dumps(c, ensure_ascii=False), font_size=10.0, font_title='none', fonts=[],
                     font_resource_id='', border_width=0.08, check_flag=7, fixed_width=-1.0)
        data['materials']['texts'][2]['content'] = data['materials']['texts'][2]['content'].replace('고춧가루 네 개', '자 고춧가루 네 개')
        self.folder = write_project(root / 'projects', '자동 자막', data)
        ref = sample_draft()
        ref['materials']['texts'][0].update(font_title=unicodedata.normalize('NFD', '카페24 단정해'),  # as CapCut stores it
                                            font_path=str(font_file), font_resource_id='7528',
                                            font_source_platform=1, fonts=[{'id': 'OLD', 'resource_id': '7528', 'title': '카페24 단정해',
                                                                            'effect_id': '7528', 'source_platform': 1, 'path': ''}])
        write_project(root / 'projects', '다른 프로젝트', ref)
        self.font_file = font_file
        self.settings = {**SETTINGS, 'projects_dir': str(root / 'projects')}
        self.svc = Service(root / 'data', fake_llm, lambda: self.settings)

    def analysed(self):
        project = next(p for p in drafts.projects(Path(self.settings['projects_dir'])).values() if p['name'] == '자동 자막')
        with patch('threading.Thread.start'):
            state = self.svc.create({'project_id': project['id'], 'ingredients': ''})
        cues = [{'id': 1, 'start_ms': 0, 'end_ms': 8000, 'text': '', 'words': ASR_WORDS}]
        with patch('subtitle_review.audio.mixdown'), patch('cooking_audio.asr.transcribe', return_value=(cues, False)):
            self.svc.analyse(state['id'], threading.Event())
        return self.svc.get(state['id'])

    def test_body_style_font_and_filler(self):
        state = self.analysed()
        self.assertEqual(state['status'], 'ready')
        by_text = {(i['current'] or {}).get('text'): i for i in state['items'] if i['current']}
        body = by_text['자 고춧가루 네 개']
        self.assertEqual(body['text'], '고춧가루 4개')
        self.assertIn('filler', body['categories'])
        self.assertEqual(body['style'], {'font': '카페24 단정해', 'box': 720, 'size': 16, 'stroke': True, 'stroke_width': 0.12})
        self.assertEqual(by_text['꼭 해 드세요']['style']['size'], 11)                     # hook keeps its own size
        self.assertNotIn('font', self.svc.public(state))

        choices = [{'id': i['id'], 'accepted': True, 'text': i['text']} for i in state['items']]
        with patch.object(drafts, 'capcut_running', return_value=False):
            self.svc.apply(state['id'], choices)
        data = drafts.load(self.folder)
        mats = drafts.texts(data)
        seg = next(s for t in data['tracks'] if t['type'] == 'text' for s in t['segments']
                   if drafts.text_of(mats[s['material_id']]) == '고춧가루 4개')
        m = mats[seg['material_id']]
        st = json.loads(m['content'])['styles'][0]
        self.assertEqual((unicodedata.normalize('NFC', m['font_title']), m['font_path'], m['font_resource_id'], m['font_size'], m['fixed_width']),
                         ('카페24 단정해', str(self.font_file), '7528', 16.0, 720.0))
        self.assertNotEqual(m['fonts'][0]['id'], 'OLD')
        self.assertEqual((m['border_width'], m['check_flag'] & drafts.STROKE_FLAG), (0.12, drafts.STROKE_FLAG))
        self.assertEqual((st['size'], st['font']['path'], st['strokes'][0]['width']), (16, str(self.font_file), 0.12))

    def test_missing_font_warns_and_keeps_font(self):
        self.settings['font_title'] = '없는 글꼴'
        state = self.analysed()
        self.assertTrue(any('없는 글꼴' in w for w in state['warnings']))
        styles = [i['style'] for i in state['items'] if i['style']]
        self.assertTrue(styles and not any('font' in s for s in styles))


class GenerateTest(unittest.TestCase):
    """A project without subtitles gets new ones from speech, modelled on another project's subtitle."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        font_file = root / 'font.ttf'
        font_file.write_bytes(b'fake')
        bare = sample_draft()
        bare['tracks'] = [t for t in bare['tracks'] if t['type'] != 'text']
        bare['materials']['texts'] = []
        bare['materials']['material_animations'] = []
        self.folder = write_project(root / 'projects', '자막 없음', bare)
        ref = sample_draft()
        for m in ref['materials']['texts']:
            m.update(font_title=unicodedata.normalize('NFD', '카페24 단정해'), font_path=str(font_file), font_resource_id='7528',
                     font_source_platform=1, fonts=[{'id': 'OLD', 'resource_id': '7528', 'title': '카페24 단정해'}],
                     recognize_task_id='TASK', relevance_segment=['v'], group_id='G')
        self.ref = write_project(root / 'projects', '견본', ref)
        os.utime(self.folder / 'Timelines/DRAFT/draft_content.json', (1, 1))   # the reference is the newest project
        self.settings = {**SETTINGS, 'projects_dir': str(root / 'projects')}
        self.svc = Service(root / 'data', fake_llm, lambda: self.settings)

    def analysed(self):
        project = next(p for p in drafts.projects(Path(self.settings['projects_dir'])).values() if p['name'] == '자막 없음')
        with patch('threading.Thread.start'):
            state = self.svc.create({'project_id': project['id'], 'ingredients': ''})
        cues = [{'id': 1, 'start_ms': 0, 'end_ms': 1000, 'text': '', 'words': ASR_WORDS[:2]},     # two sentences with
                {'id': 2, 'start_ms': 1000, 'end_ms': 8000, 'text': '', 'words': ASR_WORDS[2:]}]  # only a short pause
        with patch('subtitle_review.audio.mixdown'), patch('cooking_audio.asr.transcribe', return_value=(cues, False)):
            self.svc.analyse(state['id'], threading.Event())
        return self.svc.get(state['id'])

    def test_generates_and_applies_new_subtitles(self):
        state = self.analysed()
        self.assertEqual(state['status'], 'ready', state['message'])
        self.assertTrue(state['generated'])
        self.assertTrue(state['items'] and all(i['external'] and 'add' in i['categories'] for i in state['items']))
        self.assertTrue(any('견본' in w for w in state['warnings']))
        public = self.svc.public(state)
        self.assertNotIn('template', public)

        choices = [{'id': i['id'], 'accepted': True, 'text': i['text']} for i in state['items']]
        with patch.object(drafts, 'capcut_running', return_value=False):
            result = self.svc.apply(state['id'], choices)
        self.assertGreater(result['summary']['add'], 0)
        data = drafts.load(self.folder)
        tracks = [t for t in data['tracks'] if t['type'] == 'text']
        self.assertEqual(len(tracks), 1)
        got = texts_of(data)
        self.assertEqual([t for _, t in got], ['고등어 자체는', '꼭 해드세요', '고춧가루 4개', '다진 생강 후추는 적당히'])
        mats = drafts.texts(data)
        anims = {a['id'] for a in data['materials']['material_animations']}
        for seg in tracks[0]['segments']:
            m = mats[seg['material_id']]
            self.assertEqual((m['type'], m['recognize_task_id'], m['relevance_segment']), ('subtitle', '', []))
            self.assertEqual(unicodedata.normalize('NFC', m['font_title']), '카페24 단정해')
            self.assertTrue(set(seg['extra_material_refs']) <= anims)
            hook = seg['target_timerange']['start'] < 2 * US
            self.assertEqual(m['font_size'], 11.0 if hook else 16.0)
            self.assertEqual(round(seg['clip']['transform']['y'] * 1920), 1095 if hook else 1026)
        self.assertEqual(len({s['material_id'] for s in tracks[0]['segments']}), len(tracks[0]['segments']))

    def test_no_template_anywhere(self):
        shutil.rmtree(self.ref)
        with self.assertRaisesRegex(ValueError, '견본'):
            self.analysed()


class RoutesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        write_project(root / 'projects')
        appmod.app.config['SUBTITLE_REVIEW_DATA_DIR'] = str(root / 'data')
        self.addCleanup(appmod.app.config.pop, 'SUBTITLE_REVIEW_DATA_DIR', None)
        self.client = appmod.app.test_client()
        patcher = patch.object(appmod, 'get_subtitle_review_settings', return_value={**SETTINGS, 'projects_dir': str(root / 'projects')})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_local_only(self):
        ok = self.client.get('/api/subtitle-review/projects', environ_base={'REMOTE_ADDR': '127.0.0.1'})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual([p['name'] for p in ok.get_json()['projects']], ['프로젝트'])
        self.assertNotIn('path', ok.get_json()['projects'][0])
        remote = self.client.get('/api/subtitle-review/projects', environ_base={'REMOTE_ADDR': '192.168.0.9'})
        self.assertEqual(remote.status_code, 403)
        proxied = self.client.get('/api/subtitle-review/projects', environ_base={'REMOTE_ADDR': '127.0.0.1'},
                                  headers={'X-Forwarded-For': '8.8.8.8'})
        self.assertEqual(proxied.status_code, 403)
        with patch.dict(os.environ, {'APP_PUBLIC_ORIGIN': 'https://1.2.3.4'}):
            self.assertEqual(self.client.get('/api/subtitle-review/projects').status_code, 403)

    def test_cross_site_post_and_bad_input(self):
        r = self.client.post('/api/subtitle-review/jobs', json={}, headers={'Origin': 'https://evil.example'})
        self.assertEqual(r.status_code, 403)
        r = self.client.post('/api/subtitle-review/jobs', json={'project_id': 'missing'})
        self.assertEqual(r.status_code, 404)
        r = self.client.get('/api/subtitle-review/jobs/not-an-id')
        self.assertEqual(r.status_code, 400)

    def test_helper_page_and_settings(self):
        page = self.client.get('/helper').get_data(as_text=True)
        self.assertIn('data-tool="subtitles"', page)
        self.assertIn('id="sr-panel"', page)
        self.assertIn("'subtitles'", page)
        with self.assertRaises(ValueError):
            appmod.normalize_subtitle_review_settings({'hook_size': 0})
        with self.assertRaises(ValueError):
            appmod.normalize_subtitle_review_settings({'asr_model': 'rm -rf /'})
        cfg = appmod.normalize_subtitle_review_settings({'hook_y': '1100', 'attach_units': False})
        self.assertEqual((cfg['hook_y'], cfg['attach_units'], cfg['hook_size']), (1100, False, 11))


if __name__ == '__main__':
    unittest.main()
