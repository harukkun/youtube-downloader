"""Subtitle review jobs: analyse a CapCut project into a review table, then apply approved rows."""
import hashlib
import shutil
import threading
import time
import unicodedata
from pathlib import Path

from cooking_audio import asr
from hooks.store import Store, uid
from . import align, analysis, audio, draft as drafts, rules

WORKER = threading.Semaphore(1)
SPLIT = ' / '


class Cancelled(Exception):
    pass


def _fmt(us):
    return round(us / 1e6, 3)


class Service:
    def __init__(self, root, llm, settings):
        self.store = Store(root)
        self.llm = llm
        self.settings = settings
        self.events = {}

    # ---- lifecycle -------------------------------------------------------------------------

    def projects(self):
        root = drafts.library_root(self.settings().get('projects_dir', ''))
        items = sorted(drafts.projects(root).values(), key=lambda p: p['modified'], reverse=True)
        return str(root), [{'id': p['id'], 'name': p['name'], 'modified': p['modified']} for p in items]

    def create(self, data):
        cfg = self.settings()
        entry = drafts.find_project(drafts.library_root(cfg.get('projects_dir', '')), str(data.get('project_id') or ''))
        ingredients = str(data.get('ingredients') or '').strip()
        if len(ingredients) > 5000:
            raise ValueError('재료 목록은 5,000자 이내로 입력해주세요.')
        ident = uid()
        state = {'id': ident, 'feature': 'subtitle-review', 'project': {'id': entry['id'], 'name': entry['name']},
                 'folder': str(entry['path']), 'ingredients': ingredients, 'settings': cfg, 'status': 'queued',
                 'busy': True, 'progress': 0, 'message': '분석 대기 중', 'warnings': [], 'items': [],
                 'created': time.time()}
        self.store.write('jobs', ident, state)
        event = threading.Event()
        self.events[ident] = event
        threading.Thread(target=self.work, args=(ident, event), daemon=True).start()
        return state

    def get(self, ident):
        state = self.store.read('jobs', ident)
        if state.get('feature') != 'subtitle-review':
            raise FileNotFoundError('자막 검수 작업을 찾지 못했습니다.')
        return state

    def cancel(self, ident):
        state = self.get(ident)
        event = self.events.get(ident)
        if state['busy'] and event:
            event.set()

    def work(self, ident, event):
        acquired = False
        try:
            while not acquired:
                if event.is_set():
                    raise Cancelled()
                acquired = WORKER.acquire(timeout=.2)
            self.analyse(ident, event)
        except (Cancelled, InterruptedError):
            self.store.update(ident, busy=False, status='cancelled', message='검수를 취소했습니다.')
        except Exception as e:
            self.store.update(ident, busy=False, status='failed', message=str(e)[:1000] or '검수에 실패했습니다.')
        finally:
            if acquired:
                WORKER.release()
            self.events.pop(ident, None)

    def public(self, state):
        hidden = ('folder', 'settings', 'digests', 'font', 'template')
        out = {k: v for k, v in state.items() if k not in hidden}
        out['items'] = [{k: v for k, v in item.items() if k not in ('words', 'template')} for item in state.get('items', [])]
        return out

    # ---- analysis --------------------------------------------------------------------------

    def analyse(self, ident, event):
        def step(progress, message, **extra):
            if event.is_set():
                raise Cancelled()
            self.store.update(ident, status='analyzing', progress=progress, message=message, **extra)

        state = self.get(ident)
        cfg, folder = state['settings'], Path(state['folder'])
        directory = self.store.directory('jobs', ident)
        step(3, '프로젝트 읽는 중')
        digests = drafts.digests(folder)
        data = drafts.load(folder)
        duration = data.get('duration', 0) / 1e6
        canvas = data.get('canvas_config') or {}
        canvas_w, canvas_h = float(canvas.get('width') or 1080), float(canvas.get('height') or 1920)
        existing = drafts.subtitle_segments(data)
        main = drafts.main_text_track(data) if existing else None
        subs = []
        for track, seg, mat in existing:
            a, b = drafts.span(seg)
            subs.append({'segment': seg['id'], 'main': track is main, 'start': a / 1e6, 'end': b / 1e6,
                         'text': drafts.text_of(mat), 'font_path': mat.get('font_path') or '',
                         'style': rules.style_of(mat, seg, canvas_h)})
        root = drafts.library_root(cfg.get('projects_dir', ''))
        template = None
        if not subs:
            # No subtitles yet: every recognised phrase becomes a new subtitle, styled from a borrowed one.
            template = drafts.subtitle_template(root, folder)
            if not template:
                raise ValueError('자막이 없는 프로젝트인데, 새 자막의 견본으로 쓸 자막을 다른 프로젝트에서도 찾지 못했습니다. '
                                 'CapCut에서 자동 자막을 먼저 만들어주세요.')
        hook_end = self.hook_end(data, cfg)
        title = (cfg.get('font_title') or '').strip()
        font = drafts.find_font(title, data, root) if title else None

        step(8, '타임라인 오디오 합치는 중')
        rows = audio.audible(data, folder)
        warnings = [w['message'] for w in audio.overlaps(rows)]
        if template:
            warnings.append(f"자막이 없어 음성 인식으로 새 자막을 만듭니다. 기본 모양은 ‘{template['project']}’ 프로젝트의 자막을 "
                            '본떠 검수 설정의 글꼴·크기·획으로 맞춥니다.')
        if title and not font:
            warnings.append(f'‘{title}’ 글꼴을 쓴 프로젝트를 찾지 못해 글꼴은 바꾸지 않습니다. '
                            'CapCut에서 아무 프로젝트에 이 글꼴을 한 번 적용한 뒤 다시 분석해주세요.')
        wav = directory / 'timeline.wav'
        audio.mixdown(rows, duration, wav)

        step(15, '음성 인식 준비 중 · 최초 실행은 모델 다운로드로 시간이 걸릴 수 있습니다.', warnings=warnings)
        cues, cached = asr.transcribe(wav, 0, duration, self.store.root / 'cache',
                                      lambda m: self.store.update(ident, message=m, progress=30),
                                      event.is_set, model=cfg.get('asr_model'))
        words = [w for c in cues for w in c['words'] if align.chars(w['word'])]
        step(70, '자막과 음성 맞추는 중', asr_cache_hit=cached)
        matched = align.match(subs, words)
        spans = align.propose_spans(subs, matched, words)
        if template:
            # Whisper cues are sentences: never join two of them into one new subtitle.
            gaps = [g for c in cues for g in align.uncovered([], [w for w in c['words'] if align.chars(w['word'])])]
        else:
            gaps = align.uncovered(subs, words)

        llm_rows, n = [], 0
        for s, idx in zip(subs, matched):
            n += 1
            # The LLM must see everything heard in the window, not just characters that matched,
            # or it drops correct words the recogniser misheard.
            window = align.words_in(words, s['start'] - 0.2, s['end'] + 0.2)
            ws = sorted({id(w): w for w in window + [words[j] for j in idx]}.values(), key=lambda w: w['start'])
            s.update(row=n, words=ws, heard=align.heard(ws))
            llm_rows.append({'id': n, 'kind': 'sub', 'start': s['start'], 'end': s['end'], 'text': s['text'], 'heard': s['heard']})
        for g in gaps:
            n += 1
            g['row'] = n
            llm_rows.append({'id': n, 'kind': 'gap', 'start': g['start'], 'end': g['end'], 'text': '', 'heard': g['text']})
        llm_rows.sort(key=lambda r: r['start'])

        step(75, '자막 교정 중')
        decisions, usage = analysis.proofread(llm_rows, state['ingredients'], cfg, self.store.root / 'cache', self.llm,
                                              lambda m: self.store.update(ident, message=m), event.is_set)
        step(92, '검수표 만드는 중', usage=usage)
        items = self.build(subs, spans, gaps, decisions, cfg, hook_end, canvas_w, words, font=font, canvas_h=canvas_h,
                           template=template)
        counts = {}
        for item in items:
            for c in item['categories']:
                counts[c] = counts.get(c, 0) + 1
        if template:
            message = f'새 자막 {len(items)}개를 만들었습니다 · 확인 후 적용하세요' if items else '자막으로 만들 말소리를 찾지 못했습니다.'
        else:
            message = f'검수표 완료 · 제안 {len(items)}건' if items else '고칠 자막이 없습니다.'
        self.store.update(ident, busy=False, status='ready', progress=100, digests=digests, items=items, font=font,
                          template=template, generated=bool(template), hook_end=hook_end, counts=counts,
                          subtitle_count=len(subs), message=message)

    def hook_end(self, data, cfg):
        pattern = cfg.get('watermark_name') or '워터마크'
        names = {m['id']: (m.get('material_name') or m.get('name') or '') for m in data['materials'].get('videos', [])}
        starts = [s['target_timerange']['start'] for t in data['tracks'] if t['type'] == 'video'
                  for s in t['segments'] if pattern in names.get(s['material_id'], '')]
        return min(starts) / 1e6 if starts else None

    @staticmethod
    def targets(cfg, font, canvas_w, canvas_h):
        """Target styles for the hook (before the watermark) and for the body subtitles."""
        common = {}
        if font:
            common['font'] = unicodedata.normalize('NFC', font['title'])
        if cfg.get('full_width', True):
            common['box'] = rules.box_width(canvas_w, canvas_h)
        width = round(float(cfg.get('body_stroke', 60)) * rules.STROKE_PER_UI, 4)
        hook = {**common, 'size': cfg['hook_size'], 'stroke': bool(cfg['hook_stroke']), 'y': cfg['hook_y']}
        if hook['stroke']:
            hook['stroke_width'] = width
        body = {}
        if cfg.get('body_style', True):
            body = {**common, 'size': cfg.get('body_size', 16), 'stroke': width > 0}
            if width > 0:
                body['stroke_width'] = width
        return hook, body

    def build(self, subs, spans, gaps, decisions, cfg, hook_end, canvas_w, words=(), font=None, canvas_h=1920, template=None):
        limit = canvas_w * cfg['max_line_ratio']
        fillers = rules.filler_words(cfg.get('fillers', rules.DEFAULT_FILLERS))
        hook_style, body_style = self.targets(cfg, font, canvas_w, canvas_h)
        entries = []
        for s, new_span in zip(subs, spans):
            d = decisions.get(s['row'], {'action': 'keep', 'text': s['text'], 'category': 'other', 'reason': '', 'needs_check': False})
            text = d['text'] if d['action'] == 'edit' else s['text']
            spoken = rules.strip_fillers(text, fillers)
            if (text != s['text'] or spoken != text) and spoken and words:
                # Time the corrected text, not words the correction removed (they may belong to a gap).
                probe = [{'text': spoken, 'start': s['start'], 'end': s['end']}]
                new_span = align.propose_spans(probe, align.match(probe, list(words)), list(words))[0]
            item = {'segment': s['segment'], 'current': {'text': s['text'], 'start': s['start'], 'end': s['end'], 'style': s['style']},
                    'heard': s['heard'], 'words': s['words'], 'categories': [], 'reasons': [], 'needs_check': d['needs_check'],
                    'delete': False, 'move': not s['main'], 'style': None}
            final = new_span or (s['start'], s['end'])
            if final[1] - final[0] < cfg['min_duration']:
                item['delete'] = True
                item['categories'].append('delete')
                item['reasons'].append(f"{s['end'] - s['start']:.2f}초로 깜빡이는 자막")
            elif d['action'] == 'delete':
                item['delete'] = True
                item['categories'].append('delete')
                item['reasons'].append(d['reason'] or '들리지 않는 자막')
            elif not spoken:
                item.update(delete=True, needs_check=True)
                item['categories'] += ['filler', 'delete']
                item['reasons'].append('추임새만 있는 자막')
            if text != s['text']:
                item['categories'].append(d['category'] if d['category'] in ('ingredient', 'spelling') else 'typo')
                item['reasons'].append(d['reason'])
            if spoken and spoken != text:
                item['categories'].append('filler')
                dropped = text.split()[:len(text.split()) - len(spoken.split())]
                item['reasons'].append(f"앞 추임새 ‘{' '.join(dropped)}’ 삭제")
            text, cats = rules.normalize(spoken or text, cfg['attach_units'])
            item['categories'] += cats
            start, end = new_span if new_span else (s['start'], s['end'])
            if item['move']:
                item['categories'].append('move')
                item['reasons'].append('보조 자막 트랙 → 메인 자막 트랙')
            hook = hook_end is not None and s['start'] < hook_end - 1e-6
            target = hook_style if hook else body_style
            if target and rules.needs_style(s['style'], target):
                item['style'] = target
                item['categories'].append('style')
                item['reasons'].append(f"{'후킹 구간' if hook else '본문'} 스타일 ({rules.describe(target)})")
            size = (target.get('size') if target else None) or s['style']['size'] or 16
            font_path = font['path'] if font and target.get('font') else s['font_path']
            item.update(text=text, start=start, end=end, size=size, font_path=font_path)
            entries.append(item)
        # Timing changes stay between the neighbours' current spans: a subtitle may grow into a
        # silent gap but never take over speech that another subtitle already shows.
        anchors = sorted((e for e in entries if not e['delete']), key=lambda e: e['current']['start'])
        for i, e in enumerate(anchors):
            lo = anchors[i - 1]['current']['end'] if i else 0.0
            hi = anchors[i + 1]['current']['start'] if i + 1 < len(anchors) else float('inf')
            cur = e['current']
            e['start'] = cur['start'] if e['start'] == cur['start'] else max(e['start'], min(lo, cur['start']))
            e['end'] = cur['end'] if e['end'] == cur['end'] else min(e['end'], max(hi, cur['end']))
            if abs(e['start'] - cur['start']) > 1e-3 or abs(e['end'] - cur['end']) > 1e-3:
                e['categories'].append('sync')
                e['reasons'].append(f"말소리에 맞춰 {e['start']:.2f}~{e['end']:.2f}초로 조정")
        for g in gaps:
            d = decisions.get(g['row'])
            if not d or d['action'] != 'add':
                continue
            text = rules.strip_fillers(d['text'], fillers)
            if not text:
                continue
            text, cats = rules.normalize(text, cfg['attach_units'])
            short = len(align.chars(text)) < 3       # one stray word heard in a gap is often a mishearing
            entries.append({'segment': None, 'current': None, 'heard': g['text'], 'words': g['words'],
                            'categories': ['add'] + cats, 'reasons': [d['reason'] or '자막이 없는 말소리'],
                            'needs_check': d['needs_check'] or short, 'delete': False, 'move': False, 'style': None,
                            'text': text, 'start': g['start'], 'end': g['end'] + align.END_PAD, 'size': None})
        entries.sort(key=lambda e: e['start'])
        # Keep proposed spans in order on the main track: later rows yield to earlier ones.
        kept = [e for e in entries if not e['delete']]
        for prev, nxt in zip(kept, kept[1:]):
            if nxt['start'] < prev['end']:
                if nxt['segment'] is None or 'sync' in nxt['categories']:
                    nxt['start'] = prev['end']
                else:
                    prev['end'] = nxt['start']
        for e in kept:
            if e['end'] - e['start'] >= 0.1:
                continue
            if e['segment'] is None:
                e['drop'] = True
            else:
                # Could not fit: keep the original timing and let the user decide.
                e['start'], e['end'] = e['current']['start'], e['current']['end']
                e['categories'] = [c for c in e['categories'] if c != 'sync']
                e['needs_check'] = True
                e['reasons'].append('앞뒤 자막과 시간이 겹쳐 원래 시간을 유지했습니다')
        entries = [e for e in entries if not e.get('drop')]
        kept = [e for e in kept if not e.get('drop')]
        for prev, nxt in zip(kept, kept[1:]):
            a, b = prev['text'].split(), nxt['text'].split()
            # A word pulled into one row from its neighbour ("소금은 이렇게" + "이렇게 한 …").
            if a and b and a[-1] == b[0] and not (prev['current'] and nxt['current']
                                                   and prev['current']['text'].split()[-1:] == nxt['current']['text'].split()[:1]):
                for e in (prev, nxt):
                    e['needs_check'] = True
                    e['reasons'].append(f"앞뒤 자막에 ‘{b[0]}’가 겹칩니다")
        items = []
        for e in kept + [e for e in entries if e['delete']]:
            if e['segment'] is None:
                # New subtitles copy the nearest existing one, keeping its style (hook or body).
                nearest = min((x for x in entries if x['segment'] and not x['delete']),
                              key=lambda x: abs(x['start'] - e['start']), default=None)
                if nearest is not None:
                    e['template'], e['size'], e['font_path'] = nearest['segment'], nearest['size'], nearest['font_path']
                elif template:
                    # Project without subtitles: copy the borrowed subtitle and give it the hook/body style.
                    hook = hook_end is not None and e['start'] < hook_end - 1e-6
                    target = hook_style if hook else body_style
                    mat = template['material']
                    e.update(template=None, external=True, style=target or None,
                             size=target.get('size') or mat.get('font_size') or 16,
                             font_path=font['path'] if font and target.get('font') else mat.get('font_path') or '')
                else:
                    continue
            if e['end'] - e['start'] < 0.2 and not e['delete']:
                e['needs_check'] = True
                e['reasons'].append('다른 자막과 겹쳐 길이가 매우 짧아졌습니다')
            face, size = e.get('font_path') or '', e['size'] or 16
            parts = [] if e['delete'] else rules.split_lines(
                e['text'], lambda t: rules.width(t, face, size, canvas_w), limit,
                lambda left, text=e['text'], ws=e['words']: align.pause_after(text, left, ws))
            if parts:
                e['categories'].append('split')
                e['reasons'].append('한 줄 폭을 넘어 나눔')
                e['text'] = SPLIT.join(parts)
            cur = e['current']
            changed = (e['delete'] or e['move'] or e['style'] or parts or cur is None or e['text'] != cur['text']
                       or abs(e['start'] - cur['start']) > 1e-3 or abs(e['end'] - cur['end']) > 1e-3)
            if not changed:
                continue
            if e['needs_check']:
                e['categories'].append('check')
            items.append({'id': f'r{len(items) + 1}', 'segment': e['segment'], 'template': e.get('template'),
                          'external': bool(e.get('external')),
                          'current': cur, 'text': e['text'], 'start': round(e['start'], 3), 'end': round(e['end'], 3),
                          'delete': e['delete'], 'move': e['move'], 'style': e['style'],
                          'categories': list(dict.fromkeys(e['categories'])), 'reason': ' · '.join(r for r in e['reasons'] if r),
                          'needs_check': e['needs_check'], 'heard': e['heard'], 'accepted': not e['needs_check'],
                          'words': e['words']})
        items.sort(key=lambda i: (i['current'] or {'start': i['start']})['start'])
        return items

    # ---- apply -----------------------------------------------------------------------------

    @staticmethod
    def resolve(state, style):
        """Swap the font title for the full CapCut font fields found at analysis."""
        if not style:
            return None
        style = dict(style)
        if style.get('font'):
            style['font'] = state.get('font')
            if not style['font']:
                style.pop('font')
        return style

    def ops(self, state, choices):
        by_id = {i['id']: i for i in state['items']}
        chosen = []
        for c in choices:
            item = by_id.get(c.get('id'))
            if not item:
                raise ValueError('검수표에 없는 항목입니다.')
            if c.get('accepted'):
                text = str(c.get('text', item['text'])).strip()
                if not item['delete'] and not text.replace('/', '').strip():
                    raise ValueError('빈 자막은 적용할 수 없습니다. 삭제하려면 항목을 그대로 두지 말고 수정안을 확인해주세요.')
                chosen.append((item, text))
        deletes, moves, styles, edits, adds = [], [], [], [], []
        for item, text in chosen:
            if item['delete']:
                deletes.append({'op': 'delete', 'segment': item['segment']})
                continue
            parts = [p.strip() for p in text.split('/') if p.strip()]
            start, end = round(item['start'] * 1e6), round(item['end'] * 1e6)
            times = align.split_times(parts, item['start'], item['end'], item['words']) if len(parts) > 1 else [(item['start'], item['end'])]
            spans = [{'text': p, 'start': round(a * 1e6), 'end': round(b * 1e6)} for p, (a, b) in zip(parts, times)]
            if item['segment'] is None:
                for sp in spans:
                    if item.get('external'):
                        adds.append({'op': 'add', 'segment': None, 'template': state.get('template'),
                                     'style': self.resolve(state, item['style']), **sp})
                    else:
                        adds.append({'op': 'add', 'segment': item['template'], **sp})
                continue
            if item['move']:
                moves.append({'op': 'move', 'segment': item['segment']})
            if item['style']:
                styles.append({'op': 'style', 'segment': item['segment'], 'style': self.resolve(state, item['style'])})
            if len(spans) > 1:
                edits.append({'op': 'split', 'segment': item['segment'], 'parts': spans})
            else:
                op = {'op': 'edit', 'segment': item['segment'], 'text': parts[0]}
                cur = item['current']
                if abs(item['start'] - cur['start']) > 1e-3 or abs(item['end'] - cur['end']) > 1e-3:
                    op.update(start=start, end=end)
                edits.append(op)
        # Styles go before splits so new pieces inherit them; adds last so templates still exist.
        return deletes + moves + styles + edits + adds

    def apply(self, ident, choices):
        state = self.get(ident)
        if state['busy'] or state['status'] not in ('ready',):
            raise ValueError('검수표가 준비된 작업만 적용할 수 있습니다.')
        ops = self.ops(state, choices)
        if not ops:
            raise ValueError('적용할 항목을 하나 이상 선택해주세요.')
        summary, backup = drafts.write(Path(state['folder']), ops, state['digests'])
        result = {'summary': summary, 'backup': str(backup), 'applied': len([c for c in choices if c.get('accepted')]),
                  'at': time.time()}
        self.store.update(ident, status='applied', result=result,
                          message='CapCut 프로젝트에 적용했습니다. CapCut에서 열어 확인해주세요.')
        return result

    def clip(self, ident, start, end):
        state = self.get(ident)
        wav = self.store.directory('jobs', ident) / 'timeline.wav'
        if not wav.is_file():
            raise FileNotFoundError('타임라인 오디오가 없습니다. 다시 분석해주세요.')
        key = hashlib.sha256(f'{start:.2f}-{end:.2f}'.encode()).hexdigest()[:16]
        out = self.store.directory('jobs', ident) / 'clips' / f'{key}.wav'
        if not out.is_file():
            out.parent.mkdir(exist_ok=True)
            audio.clip(wav, start, end, out)
        return out

    def frame(self, ident, t):
        state = self.get(ident)
        out = self.store.directory('jobs', ident) / 'frames' / f'{round(t * 10)}.jpg'
        if not out.is_file():
            out.parent.mkdir(exist_ok=True)
            folder = Path(state['folder'])
            audio.frame(drafts.load(folder), folder, t, out)
        return out

    def remove(self, ident):
        state = self.get(ident)
        if state['busy']:
            raise ValueError('진행 중인 작업은 삭제할 수 없습니다.')
        shutil.rmtree(self.store.directory('jobs', ident), ignore_errors=True)
