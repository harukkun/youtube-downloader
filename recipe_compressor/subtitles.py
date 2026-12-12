"""Precision subtitle acquisition, normalization, ASR fallback, and reference fetcher."""
import html
import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pysubs2
import yt_dlp
from yt_dlp.networking import Request

from cooking_audio import asr
from hooks.media import youtube_url

_MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
_MAX_SEGMENT_SPAN_MS = 6000
_MIN_PAUSE_SPLIT_MS = 400
_MIN_DURATION_FOR_START_GAP_MS = 1500
_FALLBACK_WORD_GAP_MS = 800
_DEFAULT_LAST_WORD_MS = 300
_DESCRIPTION_LIMIT = 12000
_PINNED_COMMENT_LIMIT = 8000

_NOISE_RE = re.compile(r'\[(?:음악|박수|웃음|Music|Applause)\]', re.IGNORECASE)
_TAG_RE = re.compile(r'<[^>]+>')
_SENTENCE_END_RE = re.compile(r'[.?!…]+["\')\]]*$')
_SRT_RANGE_RE = re.compile(r'\d+:\d{2}:\d{2}[,.]\d+\s*-->\s*\d+:\d{2}:\d{2}[,.]\d+')
_SRT_LINE_RE = re.compile(r'\s*\d+:\d{2}:\d{2}[,.]\d+\s*-->\s*\d+:\d{2}:\d{2}[,.]\d+\s*')


def _decode_raw(raw: bytes | str) -> str:
    if isinstance(raw, str):
        return raw
    for encoding in ('utf-8-sig', 'cp949'):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValueError('자막 인코딩을 읽을 수 없습니다. UTF-8 자막인지 확인해주세요.')


def _clean_piece(text: str) -> str:
    unescaped = html.unescape(_TAG_RE.sub('', text))
    return _NOISE_RE.sub('', unescaped)


def _attach_positions(segments: list[dict], duration_ms: int | None) -> list[dict]:
    if not segments:
        raise ValueError('분석 가능한 발언이 자막에 없습니다.')
    total_ms = duration_ms if (duration_ms and duration_ms > 0) else segments[-1]['end_ms']
    normalized = []
    for idx, seg in enumerate(segments, 1):
        start_ms = int(seg['start_ms'])
        end_ms = int(seg['end_ms'])
        if total_ms > 0:
            midpoint = (start_ms + end_ms) / 2.0
            ratio = max(0.0, min(1.0, round(midpoint / total_ms, 4)))
        else:
            ratio = 0.0
        normalized.append(
            {
                'id': idx,
                'start_ms': start_ms,
                'end_ms': end_ms,
                'text': seg['text'],
                'position_ratio': ratio,
            }
        )
    return normalized


def _join_tokens(tokens: list[dict], preserve_spacing: bool) -> str:
    if preserve_spacing:
        raw = ''.join(tok['raw_text'] for tok in tokens)
        return ' '.join(raw.split())
    parts = []
    for tok in tokens:
        piece = tok['text']
        if not piece:
            continue
        if parts and piece in ('.', ',', '?', '!', '…'):
            parts[-1] = parts[-1] + piece
        else:
            parts.append(piece)
    return ' '.join(parts)


def _segment_words(
    words: list[dict],
    duration_ms: int | None = None,
    preserve_spacing: bool = False,
) -> list[dict]:
    filtered = [
        w for w in words
        if w['text'].strip() and w['start_ms'] >= 0 and (not duration_ms or w['start_ms'] < duration_ms)
    ]
    if not filtered:
        raise ValueError('분석 가능한 발언이 자막에 없습니다.')

    segments = []
    bucket: list[dict] = []
    for idx, word in enumerate(filtered):
        bucket.append(word)
        seg_start = bucket[0]['start_ms']
        next_word = filtered[idx + 1] if idx + 1 < len(filtered) else None

        if word['end_ms'] is not None and word['end_ms'] > word['start_ms']:
            est_end = word['end_ms']
        elif next_word is not None and next_word['start_ms'] > word['start_ms']:
            est_end = next_word['start_ms']
        else:
            est_end = word['start_ms'] + _DEFAULT_LAST_WORD_MS

        if next_word is not None and next_word['start_ms'] <= seg_start:
            continue

        effective_end = min(est_end, next_word['start_ms']) if next_word is not None else est_end

        should_flush = next_word is None
        if not should_flush:
            if _SENTENCE_END_RE.search(word['text'].strip()):
                should_flush = True
            elif (
                effective_end - seg_start >= _MAX_SEGMENT_SPAN_MS
                or next_word['start_ms'] - seg_start >= _MAX_SEGMENT_SPAN_MS
            ):
                should_flush = True
            elif word['end_ms'] is not None and word['end_ms'] <= next_word['start_ms']:
                if next_word['start_ms'] - word['end_ms'] >= _MIN_PAUSE_SPLIT_MS:
                    should_flush = True
            else:
                start_gap = next_word['start_ms'] - word['start_ms']
                if start_gap >= _FALLBACK_WORD_GAP_MS or (
                    word['start_ms'] - seg_start >= _MIN_DURATION_FOR_START_GAP_MS
                    and start_gap >= _MIN_PAUSE_SPLIT_MS
                ):
                    should_flush = True

        if not should_flush:
            continue

        end_ms = effective_end
        if duration_ms and duration_ms > 0:
            end_ms = min(end_ms, duration_ms)
        text = _join_tokens(bucket, preserve_spacing=preserve_spacing)
        if text and end_ms > seg_start:
            segments.append({'start_ms': seg_start, 'end_ms': end_ms, 'text': text})
        bucket = []

    return _attach_positions(segments, duration_ms)


def parse_json3(raw: bytes | str, duration_ms: int | None = None) -> list[dict]:
    """Parse YouTube json3 word-level captions into non-overlapping 2-6s segments."""
    try:
        payload = json.loads(_decode_raw(raw))
    except json.JSONDecodeError as exc:
        raise ValueError('json3 자막 데이터를 읽을 수 없습니다.') from exc
    if not isinstance(payload, dict) or not isinstance(payload.get('events'), list):
        raise ValueError('올바른 json3 자막 형식이 아닙니다.')

    words = []
    for event in payload['events']:
        if not isinstance(event, dict):
            continue
        t_start = event.get('tStartMs')
        segs = event.get('segs')
        if t_start is None or not isinstance(segs, list):
            continue
        d_dur = event.get('dDurationMs')
        event_end_ms = int(round(t_start + d_dur)) if isinstance(d_dur, (int, float)) and d_dur > 0 else None

        event_words = []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            cleaned = ' '.join(_clean_piece(str(seg.get('utf8') or '')).split())
            if not cleaned:
                continue
            offset = seg.get('tOffsetMs') or 0
            word_start_ms = int(round(t_start + offset))
            event_words.append(
                {
                    'start_ms': word_start_ms,
                    'end_ms': None,
                    'text': cleaned,
                    'raw_text': cleaned,
                }
            )
        if event_words:
            if event_end_ms is not None and event_end_ms > event_words[-1]['start_ms']:
                event_words[-1]['end_ms'] = event_end_ms
            words.extend(event_words)

    words.sort(key=lambda item: item['start_ms'])
    return _segment_words(words, duration_ms=duration_ms, preserve_spacing=False)


def parse_fallback_captions(
    raw: bytes | str,
    fmt: str,
    duration_ms: int | None = None,
) -> list[dict]:
    """Parse VTT/SRT captions, strip rolling prefixes, and clamp overlaps."""
    fmt_norm = (fmt or '').strip().lower()
    if fmt_norm not in ('vtt', 'srt'):
        raise ValueError('지원하지 않는 자막 형식입니다. (vtt/srt만 지원)')
    text_raw = _decode_raw(raw)
    if fmt_norm == 'srt':
        if not _SRT_RANGE_RE.search(text_raw):
            raise ValueError('올바른 SRT 시간 구간이 없습니다.')
        if any('-->' in line and not _SRT_LINE_RE.fullmatch(line) for line in text_raw.splitlines()):
            raise ValueError('손상된 SRT 시간 구간이 있습니다.')

    try:
        events = pysubs2.SSAFile.from_string(text_raw, format_=fmt_norm)
    except Exception as exc:
        raise ValueError('자막 파일을 읽을 수 없습니다.') from exc

    cues: list[dict] = []
    for index, event in enumerate(events, 1):
        if event.start < 0:
            raise ValueError(f'자막 {index}의 시작 시간이 올바르지 않습니다.')
        if event.end <= event.start:
            if fmt_norm == 'vtt':
                continue
            raise ValueError(f'자막 {index}의 종료 시간이 올바르지 않습니다.')

        lines = [
            ' '.join(_clean_piece(line).split())
            for line in event.plaintext.splitlines()
        ]
        lines = [line for line in lines if line]
        if not lines:
            continue
        text = ' '.join(lines)

        if cues and event.start < cues[-1]['end_ms']:
            previous = cues[-1]['text']
            prev_last_line = cues[-1]['_last_line']
            if text == previous or text == prev_last_line:
                cues[-1]['end_ms'] = max(cues[-1]['end_ms'], event.end)
                continue
            if text.startswith(previous + ' '):
                text = text[len(previous):].strip()
            elif prev_last_line and text.startswith(prev_last_line + ' '):
                text = text[len(prev_last_line):].strip()
            if not text:
                cues[-1]['end_ms'] = max(cues[-1]['end_ms'], event.end)
                continue

        if cues:
            cues[-1]['end_ms'] = min(cues[-1]['end_ms'], event.start)
            if cues[-1]['end_ms'] <= cues[-1]['start_ms']:
                cues[-1]['text'] = f"{cues[-1]['text']} {text}".strip()
                cues[-1]['end_ms'] = max(cues[-1]['end_ms'], event.end)
                cues[-1]['_last_line'] = lines[-1]
                continue

        cues.append(
            {
                'start_ms': event.start,
                'end_ms': event.end,
                'text': text,
                '_last_line': lines[-1],
            }
        )

    if duration_ms and duration_ms > 0:
        bounded = []
        for cue in cues:
            if cue['start_ms'] >= duration_ms:
                continue
            end_ms = min(cue['end_ms'], duration_ms)
            if end_ms > cue['start_ms']:
                bounded.append({'start_ms': cue['start_ms'], 'end_ms': end_ms, 'text': cue['text']})
        cues = bounded
    else:
        cues = [{'start_ms': c['start_ms'], 'end_ms': c['end_ms'], 'text': c['text']} for c in cues]

    if any(a['start_ms'] > b['start_ms'] for a, b in zip(cues, cues[1:])):
        raise ValueError('자막 시간 순서가 올바르지 않습니다.')

    return _attach_positions(cues, duration_ms)


def _iter_candidate_tracks(info: dict):
    manual = info.get('subtitles') or {}
    auto = info.get('automatic_captions') or {}

    groups = (
        (manual, ('ko', 'ko-KR', 'ko-orig'), False, 'youtube_manual'),
        (auto, ('ko-orig', 'ko', 'ko-KR'), True, 'youtube_auto'),
    )
    for bucket, keys, skip_tlang, prefix in groups:
        if not isinstance(bucket, dict):
            continue
        for ext in ('json3', 'vtt', 'srt'):
            for key in keys:
                for track in bucket.get(key) or []:
                    if not isinstance(track, dict) or track.get('ext') != ext:
                        continue
                    url = track.get('url') or ''
                    if not url:
                        continue
                    if skip_tlang and parse_qs(urlsplit(url).query).get('tlang'):
                        continue
                    yield track, f'{prefix}_{ext}'


def fetch_remote_subtitle(info: dict) -> tuple[list[dict], str] | None:
    """Download and parse the highest-priority Korean YouTube subtitle track."""
    if not isinstance(info, dict):
        return None
    duration = info.get('duration')
    duration_ms = int(round(float(duration) * 1000)) if isinstance(duration, (int, float)) and duration > 0 else None
    headers = info.get('http_headers') or {}

    for track, source_label in _iter_candidate_tracks(info):
        with yt_dlp.YoutubeDL({'socket_timeout': 25, 'quiet': True}) as ydl:
            with ydl.urlopen(Request(track['url'], headers=headers)) as response:
                raw = response.read(_MAX_SUBTITLE_BYTES + 1)
        if len(raw) > _MAX_SUBTITLE_BYTES:
            raise ValueError('자막 응답이 너무 큽니다. 다시 시도해주세요.')
        if not raw:
            continue
        try:
            if track['ext'] == 'json3':
                segments = parse_json3(raw, duration_ms=duration_ms)
            else:
                segments = parse_fallback_captions(raw, fmt=track['ext'], duration_ms=duration_ms)
        except ValueError:
            continue
        if segments:
            return segments, source_label
    return None


def asr_fallback(
    audio_path: Path,
    duration_s: float,
    cache_dir: Path,
    notify,
    cancelled,
) -> tuple[list[dict], str]:
    """Run local Whisper ASR and convert word timestamps into subtitle segments."""
    cache = Path(cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    audio = Path(audio_path)
    total_s = duration_s if duration_s and duration_s > 0 else asr.duration_of(audio)
    duration_ms = int(round(total_s * 1000)) if total_s > 0 else None

    cues, _cache_hit = asr.transcribe(audio, 0.0, total_s, cache, notify, cancelled)
    words = []
    for cue in cues:
        cue_words = cue.get('words') or []
        if cue_words:
            for idx, item in enumerate(cue_words):
                raw_word = str(item.get('word') or '')
                if idx == 0 and raw_word and not raw_word[0].isspace():
                    raw_word = ' ' + raw_word
                words.append(
                    {
                        'start_ms': int(round(float(item['start']) * 1000)),
                        'end_ms': int(round(float(item['end']) * 1000)),
                        'text': raw_word.strip(),
                        'raw_text': raw_word,
                    }
                )
        else:
            text = str(cue.get('text') or '').strip()
            if text:
                words.append(
                    {
                        'start_ms': int(cue['start_ms']),
                        'end_ms': int(cue['end_ms']),
                        'text': text,
                        'raw_text': ' ' + text,
                    }
                )

    segments = _segment_words(words, duration_ms=duration_ms, preserve_spacing=True)
    return segments, 'local_asr'


def fetch_reference_recipe(url: str, info: dict) -> dict:
    """Collect video description and explicitly pinned comment without raising on comment failure."""
    description = ((info or {}).get('description') or '')[:_DESCRIPTION_LIMIT]
    pinned_comment = ''
    warning = ''

    try:
        canonical = youtube_url(url)
        opts = {
            'quiet': True,
            'no_warnings': True,
            'skip_download': True,
            'getcomments': True,
            'socket_timeout': 20,
            'retries': 1,
            'extractor_retries': 1,
            'extractor_args': {'youtube': {'max_comments': ['20'], 'comment_sort': ['top']}},
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            details = ydl.extract_info(canonical, download=False)
        comments = (details or {}).get('comments') or []
        # Only an explicitly pinned comment qualifies; never substitute comment #0.
        pinned = next((c for c in comments if isinstance(c, dict) and c.get('is_pinned') is True), None)
        if pinned:
            pinned_comment = (pinned.get('text') or '')[:_PINNED_COMMENT_LIMIT]
        else:
            warning = '고정 댓글을 확인하지 못했습니다. 필요한 레시피는 직접 붙여넣어주세요.'
    except Exception:
        warning = '참고 댓글을 가져오지 못했습니다. 설명글만 사용하거나 직접 붙여넣어주세요.'

    combined = '\n\n'.join(part for part in (description, pinned_comment) if part)
    return {
        'description': description,
        'pinned_comment': pinned_comment,
        'text': combined,
        'warning': warning,
    }
