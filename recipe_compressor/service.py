"""Background job orchestration service for the recipe compressor workflow."""
import copy
import hashlib
import json
import math
import os
import shutil
import threading
import time
from pathlib import Path

from auto_edit import capcut
from hooks import media
from . import analysis, audio, export, subtitles
from .store import Store, uid, valid_id

_VIDEO_SUFFIXES = ('.mp4', '.mkv', '.webm', '.mov')
_MAX_TITLE_LEN = 100
_MAX_REFERENCE_LEN = 12000
_MAX_TEXT_LEN = 500
_MAX_REASON_LEN = 200
_TIMING_EPS = 1e-4
_EOF_CLAMP_TOL_S = 0.1


def _empty_usage() -> dict:
    return {
        'calls': 0,
        'cache_hits': 0,
        'input_chars': 0,
        'input_tokens': 0,
        'output_tokens': 0,
        'tokens_available': True,
    }


def _merge_usage(base: dict | None, delta: dict | None) -> dict:
    merged = _empty_usage()
    if isinstance(base, dict):
        merged['calls'] = int(base.get('calls', 0) or 0)
        merged['cache_hits'] = int(base.get('cache_hits', 0) or 0)
        merged['input_chars'] = int(base.get('input_chars', 0) or 0)
        merged['input_tokens'] = int(base.get('input_tokens', 0) or 0)
        merged['output_tokens'] = int(base.get('output_tokens', 0) or 0)
        merged['tokens_available'] = bool(base.get('tokens_available', True))
    if isinstance(delta, dict):
        merged['calls'] += int(delta.get('calls', 0) or 0)
        merged['cache_hits'] += int(delta.get('cache_hits', 0) or 0)
        merged['input_chars'] += int(delta.get('input_chars', 0) or 0)
        merged['input_tokens'] += int(delta.get('input_tokens', 0) or 0)
        merged['output_tokens'] += int(delta.get('output_tokens', 0) or 0)
        merged['tokens_available'] = merged['tokens_available'] and bool(delta.get('tokens_available', True))
    return merged


def _parse_seconds(value) -> float:
    if isinstance(value, bool):
        raise ValueError('시간은 초 단위 숫자여야 합니다.')
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('시간은 초 단위 숫자여야 합니다.') from exc
    if not math.isfinite(parsed):
        raise ValueError('유효한 시간 값을 입력해주세요.')
    return parsed


def _stable_candidate_id(group: str, start_id: int, end_id: int) -> str:
    raw = f'{group}:{int(start_id)}:{int(end_id)}'.encode('utf-8')
    return hashlib.sha256(raw).hexdigest()[:16]


def _check_cancelled(event: threading.Event, message: str = '작업을 취소했습니다.') -> None:
    if event.is_set():
        raise InterruptedError(message)


def _find_source_video(source_dir: Path) -> Path | None:
    if not source_dir.is_dir():
        return None
    for candidate in sorted(source_dir.glob('source.*')):
        if candidate.stem == 'source' and candidate.suffix.lower() in _VIDEO_SUFFIXES and candidate.is_file():
            return candidate
    return None


def _public_hook(item: dict) -> dict:
    return {
        'id': str(item['id']),
        'start': float(item['start']),
        'end': float(item['end']),
        'text': str(item.get('text') or ''),
        'kind': str(item.get('kind') or 'manual'),
        'score': int(item.get('score', 0) or 0),
        'reason': str(item.get('reason') or ''),
        'energy': str(item.get('energy') or 'normal'),
        'selected': bool(item.get('selected', False)),
        'manual': bool(item.get('manual', False)),
        'manual_timing': bool(item.get('manual_timing', False)),
    }


def _public_recipe(item: dict) -> dict:
    return {
        'id': str(item['id']),
        'start': float(item['start']),
        'end': float(item['end']),
        'text': str(item.get('text') or ''),
        'kind': str(item.get('kind') or 'manual'),
        'priority': str(item.get('priority') or 'essential'),
        'recovered_from_reference': bool(item.get('recovered_from_reference', False)),
        'selected': bool(item.get('selected', False)),
        'manual': bool(item.get('manual', False)),
        'manual_timing': bool(item.get('manual_timing', False)),
    }


def _materialize_hook(
    item: dict,
    segments: list[dict],
    id_to_index: dict[int, int],
    silences: list[tuple[float, float]],
    duration_s: float,
    selected: bool,
) -> dict:
    start_id = int(item['start_id'])
    end_id = int(item['end_id'])
    part = segments[id_to_index[start_id]:id_to_index[end_id] + 1]
    raw_start = min(int(seg['start_ms']) for seg in part) / 1000.0
    raw_end = max(int(seg['end_ms']) for seg in part) / 1000.0
    snapped_start, snapped_end = audio.snap_range(raw_start, raw_end, silences, duration_s)
    text = ' '.join(str(seg.get('text') or '').strip() for seg in part if str(seg.get('text') or '').strip())
    return {
        'id': _stable_candidate_id('hook', start_id, end_id),
        'start_id': start_id,
        'end_id': end_id,
        'start': round(float(snapped_start), 3),
        'end': round(float(snapped_end), 3),
        'text': text,
        'kind': str(item['kind']),
        'score': int(item['score']),
        'reason': str(item.get('reason') or ''),
        'energy': str(item.get('energy') or 'normal'),
        'selected': bool(selected),
        'manual': False,
        'manual_timing': False,
    }


def _materialize_recipe(
    item: dict,
    segments: list[dict],
    id_to_index: dict[int, int],
    silences: list[tuple[float, float]],
    duration_s: float,
    selected: bool = True,
) -> dict:
    start_id = int(item['start_id'])
    end_id = int(item['end_id'])
    part = segments[id_to_index[start_id]:id_to_index[end_id] + 1]
    raw_start = min(int(seg['start_ms']) for seg in part) / 1000.0
    raw_end = max(int(seg['end_ms']) for seg in part) / 1000.0
    snapped_start, snapped_end = audio.snap_range(raw_start, raw_end, silences, duration_s)
    text = ' '.join(str(seg.get('text') or '').strip() for seg in part if str(seg.get('text') or '').strip())
    return {
        'id': _stable_candidate_id('recipe', start_id, end_id),
        'start_id': start_id,
        'end_id': end_id,
        'start': round(float(snapped_start), 3),
        'end': round(float(snapped_end), 3),
        'text': text,
        'kind': str(item['kind']),
        'priority': str(item.get('priority') or 'essential'),
        'recovered_from_reference': bool(item.get('recovered_from_reference', False)),
        'selected': bool(selected),
        'manual': False,
        'manual_timing': False,
    }


class Service:
    """Orchestrates parallel download, 2-track analysis, curation, recheck, and export."""

    def __init__(
        self,
        root: str | Path,
        llm,
        settings_fn,
        *,
        default_download_dir_fn=None,
    ):
        self.store = Store(root)
        self.llm = llm
        self.settings_fn = settings_fn
        self._default_download_dir_fn = default_download_dir_fn or (lambda: Path.home() / 'Downloads')
        self._lock = threading.RLock()
        self._cancel_events: dict[str, threading.Event] = {}
        self._download_done: dict[str, threading.Event] = {}
        self._download_threads: dict[str, threading.Thread] = {}

    def _settings_path(self) -> Path:
        return self.store.root / 'settings.json'

    def _read_settings(self) -> dict:
        with self.store.lock:
            path = self._settings_path()
            if not path.is_file():
                return {}
            try:
                data = json.loads(path.read_text(encoding='utf-8'))
                return data if isinstance(data, dict) else {}
            except (OSError, ValueError):
                return {}

    def _write_settings(self, data: dict) -> None:
        with self.store.lock:
            self.store.root.mkdir(parents=True, exist_ok=True)
            temp = self.store.root / f'.settings_{uid()}.tmp'
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
            os.replace(temp, self._settings_path())

    def default_download_dir(self) -> Path:
        return Path(self._default_download_dir_fn()).expanduser()

    def get_download_dir(self) -> str:
        settings = self._read_settings()
        if 'download_dir' in settings:
            raw = str(settings.get('download_dir') or '').strip()
            if not raw:
                return ''
            p = Path(raw).expanduser()
            if p.is_absolute():
                return str(p)
        return str(self.default_download_dir())

    def validate_download_dir(self, raw: str) -> Path:
        cleaned = str(raw or '').strip()
        if not cleaned:
            raise ValueError('다운로드 저장 경로를 입력해 주세요.')
        p = Path(cleaned).expanduser()
        if not p.is_absolute():
            raise ValueError('절대 경로를 입력해 주세요. (예: /Users/이름/Movies)')
        if p.exists() and not p.is_dir():
            raise ValueError('해당 경로는 폴더가 아닙니다.')
        try:
            p.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ValueError(f'폴더를 만들 수 없습니다: {exc.strerror or exc}') from exc
        if not os.access(p, os.W_OK):
            raise ValueError('해당 폴더에 쓰기 권한이 없습니다.')
        return p

    def set_download_dir(self, raw: str) -> str:
        cleaned = str(raw or '').strip()
        settings = self._read_settings()
        if not cleaned:
            settings['download_dir'] = ''
            self._write_settings(settings)
            return ''
        validated = self.validate_download_dir(cleaned)
        settings['download_dir'] = str(validated)
        self._write_settings(settings)
        return str(validated)

    def _new_cancel_event(self, ident: str) -> threading.Event:
        with self._lock:
            event = threading.Event()
            self._cancel_events[ident] = event
            return event

    def _get_cancel_event(self, ident: str) -> threading.Event:
        with self._lock:
            event = self._cancel_events.get(ident)
            if event is None:
                event = threading.Event()
                self._cancel_events[ident] = event
            return event

    def _public(self, state: dict) -> dict:
        export_raw = state.get('export')
        export_pub = None
        if isinstance(export_raw, dict):
            export_pub = {
                'exported_at': export_raw.get('exported_at'),
                'project_name': str(export_raw.get('project_name') or ''),
                'strategy': str(export_raw.get('strategy') or ''),
                'draft_id': str(export_raw.get('draft_id') or ''),
                'duration_us': int(export_raw.get('duration_us', 0) or 0),
                'clip_count': int(export_raw.get('clip_count', 0) or 0),
                'include_source': bool(export_raw.get('include_source', False)),
                'source_ready': bool(export_raw.get('source_ready', False)),
                'source_filename': str(export_raw.get('source_filename') or ''),
                'zip_ready': bool(export_raw.get('zip_ready', False)),
                'draft_ready': bool(export_raw.get('draft_ready', False)),
                'clips': [
                    {k: v for k, v in clip.items() if k != 'path'}
                    for clip in (export_raw.get('clips') or [])
                    if isinstance(clip, dict)
                ],
            }

        return {
            'id': state['id'],
            'project_title': str(state.get('project_title') or ''),
            'video_title': str(state.get('video_title') or ''),
            'url': str(state.get('url') or ''),
            'status': str(state.get('status') or 'analyzing'),
            'busy': bool(state.get('busy', False)),
            'message': str(state.get('message') or ''),
            'error': str(state.get('error') or ''),
            'created': float(state.get('created', 0.0) or 0.0),
            'updated': float(state.get('updated', 0.0) or 0.0),
            'duration': float(state.get('duration', 0.0) or 0.0),
            'video_ready': bool(state.get('video_ready', False)),
            'video_error': str(state.get('video_error') or ''),
            'subtitle_source': state.get('subtitle_source'),
            'segment_count': len(state.get('segments') or []),
            'reference_text': str(state.get('reference_text') or ''),
            'reference_warning': str(state.get('reference_warning') or ''),
            'hooks': [_public_hook(h) for h in (state.get('hooks') or [])],
            'recipes': [_public_recipe(r) for r in (state.get('recipes') or [])],
            'missing_items': copy.deepcopy(state.get('missing_items') or []),
            'usage': copy.deepcopy(state.get('usage') or _empty_usage()),
            'capcut_ready': bool(state.get('capcut_ready', False)),
            'export': export_pub,
        }

    def _safe_update(self, ident: str, **changes) -> dict | None:
        try:
            return self.store.update(ident, **changes)
        except FileNotFoundError:
            return None

    def create_job(self, youtube_url_raw: str, project_title: str = '') -> dict:
        """Validate YouTube URL, persist initial job state, and start parallel workers."""
        raw = str(youtube_url_raw or '').strip()
        if not raw:
            raise ValueError('YouTube 단일 영상 URL을 입력해주세요.')
        url = media.youtube_url(raw)
        if not url:
            raise ValueError('YouTube 단일 영상 URL을 입력해주세요.')

        clean_title = str(project_title or '').strip()[:_MAX_TITLE_LEN]
        ident = uid()
        now = time.time()
        settings = dict(self.settings_fn() or {}) if callable(self.settings_fn) else {}

        state = {
            'id': ident,
            'url': url,
            'project_title': clean_title,
            'video_title': '',
            'status': 'analyzing',
            'busy': True,
            'message': '영상 정보 확인 중...',
            'error': '',
            'created': now,
            'updated': now,
            'last_media_use': now,
            'duration': 0.0,
            'video_ready': False,
            'video_error': '',
            'subtitle_source': None,
            'reference_text': '',
            'reference_warning': '',
            'segments': [],
            'silences': [],
            'hooks': [],
            'recipes': [],
            'missing_items': [],
            'usage': _empty_usage(),
            'settings': settings,
            'capcut_ready': False,
            'capcut_source_pinned': False,
            'export': None,
        }
        self.store.write(ident, state)
        cancel_event = self._new_cancel_event(ident)

        analysis_thread = threading.Thread(
            target=self._run_analysis,
            args=(ident, url, cancel_event),
            daemon=True,
        )
        analysis_thread.start()
        return self._public(self.store.read(ident))

    def _start_background_source_download(
        self,
        ident: str,
        url: str,
        cancel_event: threading.Event,
    ) -> None:
        with self._lock:
            existing_thread = self._download_threads.get(ident)
            if existing_thread is not None and existing_thread.is_alive():
                return
            done_event = threading.Event()
            self._download_done[ident] = done_event
            dl_thread = threading.Thread(
                target=self._download_source,
                args=(ident, url, cancel_event, done_event),
                daemon=True,
            )
            self._download_threads[ident] = dl_thread
        dl_thread.start()

    def get_job(self, ident: str) -> dict:
        """Return public state view for a single job without internal absolute paths."""
        return self._public(self.store.read(valid_id(ident)))

    def list_jobs(self) -> list[dict]:
        """Return public state views for recent jobs sorted by created descending."""
        return [self._public(state) for state in self.store.list_jobs()]

    def cancel(self, ident: str) -> dict:
        """Signal cancellation for an active background job."""
        ident = valid_id(ident)
        with self.store.lock:
            state = self.store.read(ident)
            self._get_cancel_event(ident).set()
            if state.get('busy'):
                state = self.store.update(ident, message='작업을 취소하는 중...')
            return self._public(state)

    def _download_source(
        self,
        ident: str,
        url: str,
        cancel_event: threading.Event,
        done_event: threading.Event,
    ) -> None:
        try:
            if cancel_event.is_set():
                return
            source_dir = self.store.directory('jobs', ident) / 'source'
            path = media.download(url, source_dir, lambda _p: None)
            if cancel_event.is_set():
                return
            info = media.probe(path)
            probed_duration = float(info.get('duration') or 0.0)
            with self.store.lock:
                try:
                    current = self.store.read(ident)
                except FileNotFoundError:
                    return
                updates = {
                    'video_ready': True,
                    'video_error': '',
                    'last_media_use': time.time(),
                }
                if probed_duration > 0:
                    updates['duration'] = probed_duration
                elif float(current.get('duration') or 0.0) <= 0:
                    updates['duration'] = 0.0
                self.store.update(ident, **updates)
        except Exception as exc:
            err = media.strip_ansi(str(exc)).strip()[:500] or '원본 영상 다운로드에 실패했습니다.'
            self._safe_update(ident, video_ready=False, video_error=err)
        finally:
            done_event.set()

    def _run_analysis(self, ident: str, url: str, cancel_event: threading.Event) -> None:
        try:
            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='영상 정보 확인 중...')
            info = media.remote_info(url) or {}
            video_title = str(info.get('title') or '').strip()
            info_duration = float(info.get('duration') or 0.0)

            with self.store.lock:
                current = self.store.read(ident)
                meta_updates = {'video_title': video_title}
                if not current.get('project_title') and video_title:
                    meta_updates['project_title'] = export.sanitize_name(video_title)
                if info_duration > 0 and float(current.get('duration') or 0.0) <= 0:
                    meta_updates['duration'] = info_duration
                self.store.update(ident, **meta_updates)

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='설명글·고정 댓글 참고 레시피 수집 중...')
            ref_info = subtitles.fetch_reference_recipe(url, info)
            reference_text = str(ref_info.get('text') or '')
            reference_warning = str(ref_info.get('warning') or '')
            self.store.update(
                ident,
                reference_text=reference_text,
                reference_warning=reference_warning,
            )

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='YouTube 한국어 자막 확인 중...')
            sub_result = subtitles.fetch_remote_subtitle(info)

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='분석용 오디오 트랙 다운로드 중...')
            audio_dir = self.store.directory('jobs', ident) / 'audio'
            try:
                audio_path = audio.download_light_audio(
                    url,
                    audio_dir,
                    lambda p: self._safe_update(ident, message=f'오디오 다운로드 중... {p}'.strip()) if p else None,
                )
                self.store.update(ident, last_media_use=time.time())
                # Start 1080p source download AFTER light audio finishes to avoid concurrent YouTube 403 throttling.
                self._start_background_source_download(ident, url, cancel_event)
            except InterruptedError:
                raise
            except Exception:
                # Fallback: download the full source video once and analyze its audio track directly.
                _check_cancelled(cancel_event, '분석을 취소했습니다.')
                self.store.update(ident, message='오디오 단독 다운로드 제한으로 원본 영상에서 오디오 추출 중...')
                audio_path = self._ensure_source_video(ident, cancel_event)

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            if sub_result is not None:
                segments, subtitle_source = sub_result
            else:
                self.store.update(ident, message='YouTube 자막이 없어 로컬 음성 인식(ASR)으로 자막 생성 중...')
                dur_hint = float(self.store.read(ident).get('duration') or info_duration or 0.0)
                try:
                    segments, subtitle_source = subtitles.asr_fallback(
                        audio_path,
                        dur_hint,
                        self.store.root / 'cache',
                        lambda msg: self._safe_update(ident, message=str(msg)),
                        cancel_event.is_set,
                    )
                except InterruptedError:
                    raise
                except Exception as exc:
                    detail = str(exc).strip() or '로컬 음성 인식 환경을 확인해주세요.'
                    if '자막' not in detail:
                        detail = f'YouTube 한국어 자막이 없어 로컬 음성 인식(ASR)을 시도했지만 사용할 수 없습니다. {detail}'
                    raise ValueError(detail) from exc

            self.store.update(ident, subtitle_source=subtitle_source)

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='오디오 무음 구간 및 에너지 분석 중...')
            silences = audio.detect_silences(audio_path)
            annotated_segments = audio.annotate_energy(audio_path, segments, silences)

            duration_s = float(self.store.read(ident).get('duration') or info_duration or 0.0)
            if duration_s <= 0:
                try:
                    duration_s = float(audio.probe_audio_duration(audio_path))
                except Exception:
                    duration_s = (
                        max(int(seg['end_ms']) for seg in annotated_segments) / 1000.0
                        if annotated_segments
                        else 0.0
                    )
            if duration_s > 0:
                with self.store.lock:
                    current = self.store.read(ident)
                    if not current.get('video_ready') and float(current.get('duration') or 0.0) <= 0:
                        self.store.update(ident, duration=duration_s)
                    elif float(current.get('duration') or 0.0) > 0:
                        duration_s = float(current['duration'])

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            self.store.update(ident, message='AI 2-트랙(후킹·레시피) 분석 중...')
            settings = self.store.read(ident).get('settings') or (
                dict(self.settings_fn() or {}) if callable(self.settings_fn) else {}
            )
            result = analysis.analyze_video(
                annotated_segments,
                settings,
                reference_text,
                self.store.root / 'cache',
                self.llm,
                lambda msg, usage: self._safe_update(ident, message=str(msg), usage=dict(usage)),
                cancelled=cancel_event.is_set,
            )

            _check_cancelled(cancel_event, '분석을 취소했습니다.')
            id_to_index = {int(seg['id']): i for i, seg in enumerate(annotated_segments)}
            raw_hooks = result.get('hooks') or []
            raw_recipes = result.get('recipes') or []
            snap_duration = duration_s if duration_s > 0 else (
                max(int(seg['end_ms']) for seg in annotated_segments) / 1000.0
                if annotated_segments
                else 1.0
            )

            # Default selection: top 1 hook (highest score) + all compressed recipe candidates (<=180s)
            hooks = [
                _materialize_hook(
                    item,
                    annotated_segments,
                    id_to_index,
                    silences,
                    snap_duration,
                    selected=(idx == 0),
                )
                for idx, item in enumerate(raw_hooks)
            ]
            recipes = [
                _materialize_recipe(
                    item,
                    annotated_segments,
                    id_to_index,
                    silences,
                    snap_duration,
                    selected=True,
                )
                for item in raw_recipes
            ]
            recipes.sort(key=lambda item: (item['start'], item['end']))

            with self.store.lock:
                current = self.store.read(ident)
                final_duration = (
                    float(current['duration'])
                    if current.get('video_ready') and float(current.get('duration') or 0.0) > 0
                    else snap_duration
                )
                self.store.update(
                    ident,
                    segments=annotated_segments,
                    silences=[[float(s), float(e)] for s, e in silences],
                    duration=final_duration,
                    hooks=hooks,
                    recipes=recipes,
                    missing_items=result.get('missing_items') or [],
                    usage=result.get('usage') or _empty_usage(),
                    status='ready',
                    busy=False,
                    error='',
                    message=f'분석 완료 · 후킹 후보 {len(hooks)}개, 레시피 구간 {len(recipes)}개',
                )
        except InterruptedError as exc:
            self._safe_update(
                ident,
                busy=False,
                status='cancelled',
                message=str(exc) or '분석을 취소했습니다.',
            )
        except Exception as exc:
            err = media.strip_ansi(str(exc)).strip()[:1000] or '영상 분석 중 오류가 발생했습니다.'
            self._safe_update(
                ident,
                busy=False,
                status='error',
                error=err,
                message=err,
            )

    def _merge_candidate_updates(
        self,
        existing_list: list[dict],
        incoming_list: list[dict],
        group: str,
        duration: float,
    ) -> list[dict]:
        if not isinstance(incoming_list, list):
            raise ValueError('클립 목록 형식이 올바르지 않습니다.')

        existing_by_id = {c['id']: c for c in existing_list}
        seen_ids: set[str] = set()
        updated_items: list[dict] = []

        for raw in incoming_list:
            if not isinstance(raw, dict):
                raise ValueError('클립 항목 형식이 올바르지 않습니다.')
            cid = raw.get('id')
            if not isinstance(cid, str) or cid not in existing_by_id:
                raise ValueError('존재하지 않는 클립입니다.')
            if cid in seen_ids:
                raise ValueError('중복된 클립 ID가 포함되어 있습니다.')
            seen_ids.add(cid)

            orig = existing_by_id[cid]
            if raw.get('deleted') and orig.get('manual'):
                continue

            item = copy.deepcopy(orig)
            if 'start' in raw or 'end' in raw:
                new_start = _parse_seconds(raw['start']) if 'start' in raw else float(orig['start'])
                new_end = _parse_seconds(raw['end']) if 'end' in raw else float(orig['end'])
                timing_changed = (
                    abs(new_start - float(orig['start'])) > _TIMING_EPS
                    or abs(new_end - float(orig['end'])) > _TIMING_EPS
                )
                if timing_changed:
                    if duration > 0 and duration < new_end <= duration + _EOF_CLAMP_TOL_S:
                        new_end = duration
                    if new_start < 0.0 or new_end <= new_start or (duration > 0 and new_end > duration):
                        raise ValueError('클립 시작/종료 시간이 영상 길이를 벗어납니다.')
                    start_rounded = round(new_start, 3)
                    end_rounded = round(new_end, 3)
                    if duration > 0 and end_rounded > duration:
                        end_rounded = duration
                    if end_rounded <= start_rounded:
                        raise ValueError('클립 시작과 종료 시간 간격이 너무 짧습니다.')
                    item['start'] = start_rounded
                    item['end'] = end_rounded
                    item['manual_timing'] = True
                elif raw.get('manual_timing') is True:
                    item['manual_timing'] = True

            if 'selected' in raw:
                item['selected'] = bool(raw['selected'])
            if 'text' in raw and isinstance(raw['text'], str):
                item['text'] = raw['text'].strip()[:_MAX_TEXT_LEN]
            if group == 'hook' and 'reason' in raw and isinstance(raw['reason'], str):
                item['reason'] = raw['reason'].strip()[:_MAX_REASON_LEN]

            updated_items.append(item)

        for orig in existing_list:
            if orig['id'] not in seen_ids:
                updated_items.append(copy.deepcopy(orig))

        return updated_items

    def update_candidates(
        self,
        ident: str,
        hooks: list[dict] | None = None,
        recipes: list[dict] | None = None,
        project_title: str | None = None,
    ) -> dict:
        """Update selection, order, and 0.1s start/end times with zero AI calls."""
        ident = valid_id(ident)
        with self.store.lock:
            state = self.store.read(ident)
            if state.get('busy'):
                raise ValueError('작업이 진행 중입니다. 완료 후 수정해주세요.')
            duration = float(state.get('duration') or 0.0)
            changes: dict = {}
            if project_title is not None:
                changes['project_title'] = str(project_title).strip()[:_MAX_TITLE_LEN]
            if hooks is not None:
                changes['hooks'] = self._merge_candidate_updates(
                    state.get('hooks') or [], hooks, 'hook', duration
                )
            if recipes is not None:
                changes['recipes'] = self._merge_candidate_updates(
                    state.get('recipes') or [], recipes, 'recipe', duration
                )
            if changes:
                state = self.store.update(ident, **changes)
            return self._public(state)

    def add_manual_clip(
        self,
        ident: str,
        group: str,
        start: float,
        end: float,
        text: str = '',
    ) -> dict:
        """Insert a user-defined hook or recipe clip with zero AI calls."""
        if group not in ('hook', 'recipe'):
            raise ValueError("클립 그룹은 'hook' 또는 'recipe'만 가능합니다.")
        start_s = _parse_seconds(start)
        end_s = _parse_seconds(end)

        ident = valid_id(ident)
        with self.store.lock:
            state = self.store.read(ident)
            if state.get('busy'):
                raise ValueError('작업이 진행 중입니다. 완료 후 클립을 추가해주세요.')
            duration = float(state.get('duration') or 0.0)
            if duration <= 0:
                raise ValueError('영상 길이를 확인할 수 없어 클립을 추가할 수 없습니다.')
            if not (0.0 <= start_s < end_s <= duration):
                raise ValueError(f'클립 구간은 0초 이상 {duration:.1f}초 이하이며 시작 < 종료여야 합니다.')

            label = str(text or '').strip()[:_MAX_TEXT_LEN]
            start_rounded = round(start_s, 3)
            end_rounded = min(round(end_s, 3), duration)
            if end_rounded <= start_rounded:
                raise ValueError('클립 시작과 종료 시간 간격이 너무 짧습니다.')

            if group == 'hook':
                clip = {
                    'id': uid(),
                    'start': start_rounded,
                    'end': end_rounded,
                    'text': label or f'직접 추가 후킹 ({start_rounded:.1f}s~{end_rounded:.1f}s)',
                    'kind': 'manual',
                    'score': 100,
                    'reason': '사용자가 직접 추가한 후킹 클립',
                    'energy': 'normal',
                    'selected': True,
                    'manual': True,
                    'manual_timing': True,
                }
                hooks = list(state.get('hooks') or []) + [clip]
                updated = self.store.update(ident, hooks=hooks)
            else:
                clip = {
                    'id': uid(),
                    'start': start_rounded,
                    'end': end_rounded,
                    'text': label or f'직접 추가 레시피 ({start_rounded:.1f}s~{end_rounded:.1f}s)',
                    'kind': 'manual',
                    'priority': 'essential',
                    'recovered_from_reference': False,
                    'selected': True,
                    'manual': True,
                    'manual_timing': True,
                }
                recipes = list(state.get('recipes') or [])
                insert_at = len(recipes)
                for idx, existing in enumerate(recipes):
                    if (float(existing['start']), float(existing['end'])) > (start_rounded, end_rounded):
                        insert_at = idx
                        break
                recipes.insert(insert_at, clip)
                updated = self.store.update(ident, recipes=recipes)

            return self._public(updated)

    def update_reference_and_recheck(self, ident: str, reference_text: str) -> dict:
        """Persist edited reference text and re-run coverage check preserving manual edits."""
        ident = valid_id(ident)
        ref_clean = str(reference_text or '').strip()[:_MAX_REFERENCE_LEN]
        with self.store.lock:
            state = self.store.read(ident)
            if state.get('busy'):
                raise ValueError('작업이 진행 중입니다. 완료 후 다시 시도해주세요.')
            if not state.get('segments'):
                raise ValueError('분석된 자막이 없어 참고 레시피를 대조할 수 없습니다.')
            state = self.store.update(
                ident,
                busy=True,
                status='rechecking',
                reference_text=ref_clean,
                error='',
                message='참고 레시피 누락 대조 중...',
            )
            cancel_event = self._new_cancel_event(ident)

        threading.Thread(
            target=self._run_reference_recheck,
            args=(ident, ref_clean, cancel_event),
            daemon=True,
        ).start()
        return self._public(state)

    def _run_reference_recheck(
        self,
        ident: str,
        reference_text: str,
        cancel_event: threading.Event,
    ) -> None:
        try:
            _check_cancelled(cancel_event, '참고 레시피 대조를 취소했습니다.')
            state = self.store.read(ident)
            segments = state.get('segments') or []
            silences = [(float(pair[0]), float(pair[1])) for pair in (state.get('silences') or [])]
            duration_s = float(state.get('duration') or 0.0)
            if duration_s <= 0 and segments:
                duration_s = max(int(seg['end_ms']) for seg in segments) / 1000.0
            id_to_index = {int(seg['id']): i for i, seg in enumerate(segments)}

            existing_recipes = list(state.get('recipes') or [])
            manual_recipes = [copy.deepcopy(r) for r in existing_recipes if r.get('manual')]
            ai_recipes = [copy.deepcopy(r) for r in existing_recipes if not r.get('manual')]

            selected_ai_for_check = [
                {
                    'start_id': int(r['start_id']),
                    'end_id': int(r['end_id']),
                    'kind': r['kind'],
                    'priority': r.get('priority', 'essential'),
                    'recovered_from_reference': bool(r.get('recovered_from_reference', False)),
                }
                for r in ai_recipes
                if r.get('selected')
                and 'start_id' in r
                and 'end_id' in r
                and int(r['start_id']) in id_to_index
                and int(r['end_id']) in id_to_index
            ]

            base_usage = copy.deepcopy(state.get('usage') or _empty_usage())
            settings = state.get('settings') or (
                dict(self.settings_fn() or {}) if callable(self.settings_fn) else {}
            )

            checked_recipes, missing_items, cov_usage = analysis.check_reference_coverage(
                segments=segments,
                recipes=selected_ai_for_check,
                reference_text=reference_text,
                settings=settings,
                cache_dir=self.store.root / 'cache',
                llm=self.llm,
                notify=lambda msg, u: self._safe_update(
                    ident, message=str(msg), usage=_merge_usage(base_usage, u)
                ),
                cancelled=cancel_event.is_set,
            )

            _check_cancelled(cancel_event, '참고 레시피 대조를 취소했습니다.')

            existing_by_span: dict[tuple[int, int], dict] = {}
            for r in ai_recipes:
                if 'start_id' in r and 'end_id' in r:
                    existing_by_span[(int(r['start_id']), int(r['end_id']))] = r

            merged: list[dict] = list(manual_recipes)
            placed_ids: set[str] = {r['id'] for r in manual_recipes}
            placed_by_span: dict[tuple[int, int], dict] = {}

            # Preserve all user-timed AI recipes verbatim so snapping never overwrites manual_timing=True.
            for r in ai_recipes:
                if r.get('manual_timing'):
                    merged.append(r)
                    placed_ids.add(r['id'])
                    if 'start_id' in r and 'end_id' in r:
                        placed_by_span[(int(r['start_id']), int(r['end_id']))] = r

            for item in checked_recipes:
                span = (int(item['start_id']), int(item['end_id']))
                if span in placed_by_span:
                    if item.get('recovered_from_reference'):
                        placed_by_span[span]['recovered_from_reference'] = True
                    continue
                if span in existing_by_span:
                    reused = copy.deepcopy(existing_by_span[span])
                    if item.get('recovered_from_reference'):
                        reused['recovered_from_reference'] = True
                        reused['selected'] = True
                    merged.append(reused)
                    placed_ids.add(reused['id'])
                    placed_by_span[span] = reused
                    continue
                materialized = _materialize_recipe(
                    item,
                    segments,
                    id_to_index,
                    silences,
                    duration_s if duration_s > 0 else 1.0,
                    selected=True,
                )
                merged.append(materialized)
                placed_ids.add(materialized['id'])
                placed_by_span[span] = materialized

            # Keep previously deselected AI recipes visible in the UI without changing their state.
            for r in ai_recipes:
                if r['id'] in placed_ids or r.get('selected'):
                    continue
                span = (int(r['start_id']), int(r['end_id'])) if ('start_id' in r and 'end_id' in r) else None
                if span is not None and span in placed_by_span:
                    continue
                merged.append(r)
                placed_ids.add(r['id'])

            merged.sort(key=lambda r: (float(r['start']), float(r['end'])))
            final_usage = _merge_usage(base_usage, cov_usage)

            self.store.update(
                ident,
                recipes=merged,
                missing_items=missing_items,
                usage=final_usage,
                status='ready',
                busy=False,
                error='',
                message=f'참고 레시피 대조 완료 · 누락 항목 {len(missing_items)}건',
            )
        except InterruptedError as exc:
            self._safe_update(
                ident,
                busy=False,
                status='cancelled',
                message=str(exc) or '참고 레시피 대조를 취소했습니다.',
            )
        except Exception as exc:
            err = media.strip_ansi(str(exc)).strip()[:1000] or '참고 레시피 대조 중 오류가 발생했습니다.'
            self._safe_update(
                ident,
                busy=False,
                status='error',
                error=err,
                message=err,
            )

    def _ensure_source_video(self, ident: str, cancel_event: threading.Event) -> Path:
        with self._lock:
            done_event = self._download_done.get(ident)
        if done_event is not None and not done_event.is_set():
            self.store.update(ident, message='1080p 원본 영상 다운로드 완료 대기 중...')
            while not done_event.wait(0.1):
                _check_cancelled(cancel_event, '내보내기를 취소했습니다.')

        _check_cancelled(cancel_event, '내보내기를 취소했습니다.')
        source_dir = self.store.directory('jobs', ident) / 'source'
        existing = _find_source_video(source_dir)
        if existing is not None:
            try:
                info = media.probe(existing)
                self.store.update(
                    ident,
                    video_ready=True,
                    video_error='',
                    duration=float(info['duration']),
                    last_media_use=time.time(),
                )
                return existing
            except ValueError:
                pass

        state = self.store.read(ident)
        self.store.update(ident, message='1080p 원본 영상 다운로드 중...')
        downloaded = media.download(
            state['url'],
            source_dir,
            lambda p: self._safe_update(ident, message=f'원본 영상 다운로드 중... {p}'.strip()) if p else None,
        )
        info = media.probe(downloaded)
        self.store.update(
            ident,
            video_ready=True,
            video_error='',
            duration=float(info['duration']),
            last_media_use=time.time(),
        )
        return downloaded

    def _clamp_clips_to_source(self, clips: list[dict], source_duration: float) -> list[dict]:
        adjusted = []
        for clip in clips:
            start = float(clip['start'])
            end = float(clip['end'])
            if source_duration < end <= source_duration + _EOF_CLAMP_TOL_S:
                end = source_duration
            if not (0.0 <= start < end <= source_duration):
                raise ValueError('선택한 클립 구간이 원본 영상 길이를 벗어납니다. 시간을 조정해주세요.')
            adjusted.append({**clip, 'start': start, 'end': end})
        return adjusted

    def start_export(
        self,
        ident: str,
        project_title: str | None = None,
        *,
        include_source: bool = False,
    ) -> dict:
        """Validate selection and launch background MP4/ZIP + CapCut export."""
        ident = valid_id(ident)
        include_source_flag = bool(include_source)
        with self.store.lock:
            state = self.store.read(ident)
            if state.get('busy'):
                raise ValueError('작업이 진행 중입니다. 완료 후 내보내기를 시도해주세요.')
            selected_hooks = [copy.deepcopy(c) for c in (state.get('hooks') or []) if c.get('selected')]
            selected_recipes = [copy.deepcopy(c) for c in (state.get('recipes') or []) if c.get('selected')]
            if not selected_hooks and not selected_recipes:
                raise ValueError('내보낼 클립을 1개 이상 선택해주세요.')

            if project_title is not None and str(project_title).strip():
                resolved_title = str(project_title).strip()[:_MAX_TITLE_LEN]
            else:
                resolved_title = (
                    str(state.get('project_title') or '').strip()
                    or str(state.get('video_title') or '').strip()
                    or '레시피 압축'
                )[:_MAX_TITLE_LEN]

            state = self.store.update(
                ident,
                busy=True,
                status='exporting',
                project_title=resolved_title,
                capcut_ready=False,
                export=None,
                error='',
                message='내보내기 준비 중...',
                last_media_use=time.time(),
            )
            cancel_event = self._new_cancel_event(ident)

        threading.Thread(
            target=self._run_export,
            args=(ident, selected_hooks, selected_recipes, resolved_title, include_source_flag, cancel_event),
            daemon=True,
        ).start()
        return self._public(state)

    def _run_export(
        self,
        ident: str,
        selected_hooks: list[dict],
        selected_recipes: list[dict],
        project_title: str,
        include_source: bool,
        cancel_event: threading.Event,
    ) -> None:
        try:
            source_path = self._ensure_source_video(ident, cancel_event)
            source_info = media.probe(source_path)
            source_duration = float(source_info['duration'])

            hooks_to_export = self._clamp_clips_to_source(selected_hooks, source_duration)
            recipes_to_export = self._clamp_clips_to_source(selected_recipes, source_duration)

            _check_cancelled(cancel_event, '내보내기를 취소했습니다.')
            out_dir = self.store.directory('jobs', ident) / 'exports'
            clean_name = export.sanitize_name(project_title)
            exported = export.export_clips(
                source_path,
                hooks_to_export,
                recipes_to_export,
                out_dir,
                notify=lambda msg: self._safe_update(ident, message=str(msg)),
                cancelled=cancel_event.is_set,
                include_source=include_source,
                project_name=clean_name,
            )

            _check_cancelled(cancel_event, '내보내기를 취소했습니다.')
            self.store.update(ident, message='캡컷(CapCut) 프로젝트 생성 중...')
            draft_root = self.store.directory('jobs', ident) / 'capcut'
            draft_res = export.build_capcut_draft(
                source_path,
                exported['clips'],
                hooks_to_export,
                recipes_to_export,
                project_name=clean_name,
                draft_root=draft_root,
            )

            safe_clips = [
                {k: v for k, v in clip.items() if k != 'path'}
                for clip in exported['clips']
            ]
            exported_source = exported.get('source_path')
            source_ready = bool(include_source and exported_source and Path(exported_source).is_file())
            export_info = {
                'exported_at': time.time(),
                'project_name': draft_res['project_name'],
                'strategy': draft_res['strategy'],
                'draft_id': draft_res['draft_id'],
                'duration_us': int(draft_res['duration_us']),
                'clip_count': len(safe_clips),
                'include_source': bool(include_source),
                'source_ready': source_ready,
                'source_filename': str(exported.get('source_filename') or '') if source_ready else '',
                'zip_ready': Path(exported['zip_path']).is_file(),
                'draft_ready': (Path(draft_res['draft_dir']) / 'draft_content.json').is_file(),
                'clips': safe_clips,
            }
            done_msg = (
                f'내보내기 완료 · 클립 {len(safe_clips)}개, 원본 영상 및 캡컷 프로젝트 준비됨'
                if source_ready
                else f'내보내기 완료 · 클립 {len(safe_clips)}개 및 캡컷 프로젝트 준비됨'
            )
            self.store.update(
                ident,
                status='exported',
                busy=False,
                capcut_ready=True,
                capcut_source_pinned=True,
                export=export_info,
                error='',
                last_media_use=time.time(),
                message=done_msg,
            )
        except InterruptedError as exc:
            self._safe_update(
                ident,
                busy=False,
                status='cancelled',
                message=str(exc) or '내보내기를 취소했습니다.',
            )
        except Exception as exc:
            err = media.strip_ansi(str(exc)).strip()[:1000] or '내보내기 중 오류가 발생했습니다.'
            self._safe_update(
                ident,
                busy=False,
                status='error',
                error=err,
                message=err,
            )

    def open_capcut(self, ident: str) -> dict:
        """Install and launch the generated CapCut draft for a completed export."""
        ident = valid_id(ident)
        state = self.store.read(ident)
        if state.get('busy'):
            raise ValueError('작업이 진행 중입니다. 내보내기가 완료된 뒤 캡컷을 열어주세요.')
        if not state.get('capcut_ready'):
            raise ValueError('먼저 내보내기를 완료해 캡컷 프로젝트를 생성해주세요.')
        draft_dir = self.store.directory('jobs', ident) / 'capcut' / 'draft'
        if not (draft_dir / 'draft_content.json').is_file():
            raise FileNotFoundError('캡컷 프로젝트 파일을 찾을 수 없습니다. 다시 내보내주세요.')
        self.store.update(ident, last_media_use=time.time())
        return capcut.launch(draft_dir)

    def source_video_path(self, ident: str) -> Path:
        """Return the local 1080p source video path once downloaded."""
        ident = valid_id(ident)
        state = self.store.read(ident)
        if not state.get('video_ready'):
            raise FileNotFoundError('원본 영상이 아직 준비되지 않았습니다.')
        path = _find_source_video(self.store.directory('jobs', ident) / 'source')
        if path is None or not path.is_file():
            raise FileNotFoundError('원본 영상이 아직 준비되지 않았습니다.')
        self.store.update(ident, last_media_use=time.time())
        return path

    def clip_file_path(self, ident: str, filename: str) -> Path:
        """Strictly validate clip filename and return its path under exports/clips/."""
        ident = valid_id(ident)
        self.store.read(ident)
        if (
            not isinstance(filename, str)
            or not filename
            or filename in ('.', '..')
            or Path(filename).name != filename
            or '/' in filename
            or '\\' in filename
        ):
            raise ValueError('잘못된 클립 파일명입니다.')
        clips_dir = (self.store.directory('jobs', ident) / 'exports' / 'clips').resolve()
        target = (clips_dir / filename).resolve()
        if target.parent != clips_dir:
            raise ValueError('잘못된 클립 파일명입니다.')
        if not target.is_file():
            raise FileNotFoundError('클립 파일을 찾을 수 없습니다.')
        return target

    def zip_file_path(self, ident: str) -> Path:
        """Return the exported clips.zip path."""
        ident = valid_id(ident)
        self.store.read(ident)
        path = self.store.directory('jobs', ident) / 'exports' / 'clips.zip'
        if not path.is_file():
            raise FileNotFoundError('ZIP 파일을 찾을 수 없습니다. 먼저 내보내기를 완료해주세요.')
        return path

    def draft_json_path(self, ident: str) -> Path:
        """Return the exported CapCut draft_content.json path."""
        ident = valid_id(ident)
        self.store.read(ident)
        path = self.store.directory('jobs', ident) / 'capcut' / 'draft' / 'draft_content.json'
        if not path.is_file():
            raise FileNotFoundError('캡컷 프로젝트 파일을 찾을 수 없습니다. 먼저 내보내기를 완료해주세요.')
        return path

    def exported_source_path(self, ident: str) -> Path:
        """Return the exported original source video path when include_source was enabled."""
        ident = valid_id(ident)
        state = self.store.read(ident)
        export_info = state.get('export') or {}
        filename = export_info.get('source_filename')
        if not export_info.get('include_source') or not isinstance(filename, str) or not filename:
            raise FileNotFoundError('원본 영상이 포함된 내보내기 결과가 없습니다.')
        if (
            filename in ('.', '..')
            or Path(filename).name != filename
            or '/' in filename
            or '\\' in filename
        ):
            raise ValueError('잘못된 원본 영상 파일명입니다.')
        source_dir = (self.store.directory('jobs', ident) / 'exports' / 'source').resolve()
        target = (source_dir / filename).resolve()
        if target.parent != source_dir:
            raise ValueError('잘못된 원본 영상 파일명입니다.')
        if not target.is_file():
            raise FileNotFoundError('추출된 원본 영상 파일을 찾을 수 없습니다. 다시 내보내주세요.')
        self.store.update(ident, last_media_use=time.time())
        return target

    def save_export_file(
        self,
        ident: str,
        kind: str,
        filename: str | None = None,
        directory: str | None = None,
    ) -> dict:
        """Copy an exported artifact (zip, source, draft, or clip) into the chosen download folder."""
        ident = valid_id(ident)
        state = self.store.read(ident)
        raw_dir = directory if directory is not None else self.get_download_dir()
        dest_dir = self.validate_download_dir(raw_dir)

        export_info = state.get('export') or {}
        project_prefix = export.sanitize_name(
            export_info.get('project_name') or state.get('project_title') or '',
            fallback='',
        )
        if kind == 'zip':
            src_path = self.zip_file_path(ident)
            target_name = f'{project_prefix}_clips.zip' if project_prefix else 'clips.zip'
        elif kind == 'source':
            src_path = self.exported_source_path(ident)
            target_name = src_path.name
        elif kind == 'draft':
            src_path = self.draft_json_path(ident)
            target_name = f'{project_prefix}_draft_content.json' if project_prefix else 'draft_content.json'
        elif kind == 'clip':
            src_path = self.clip_file_path(ident, filename or '')
            target_name = src_path.name
        else:
            raise ValueError('지원하지 않는 다운로드 항목입니다.')

        dest_path = dest_dir / target_name
        temp_path = dest_dir / f'.rc_save_{uid()}.tmp'
        try:
            shutil.copy2(src_path, temp_path)
            os.replace(temp_path, dest_path)
        except Exception:
            temp_path.unlink(missing_ok=True)
            raise
        self.store.update(ident, last_media_use=time.time())
        return {
            'saved_path': str(dest_path),
            'directory': str(dest_dir),
            'filename': dest_path.name,
        }
