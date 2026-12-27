"""FFmpeg audio download, silence detection, per-segment RMS energy, and boundary snapping."""
from array import array
import json
import math
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

import yt_dlp

from hooks.media import DOWNLOAD_RETRY_DELAYS, is_http_403_error, run, strip_ansi, youtube_url

_SAMPLE_RATE = 8000
_SILENT_RMS_FLOOR_DB = -60.0
_MIN_RMS_FLOOR_DB = -100.0
_ADJACENT_SILENCE_TOL_S = 0.25
_TEMP_SUFFIXES = {'.part', '.ytdl', '.tmp'}

_SILENCE_START_RE = re.compile(r'silence_start:\s*([-+]?\d+(?:\.\d+)?)')
_SILENCE_END_RE = re.compile(r'silence_end:\s*([-+]?\d+(?:\.\d+)?)')
_DURATION_RE = re.compile(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)')


def probe_audio_duration(path: Path) -> float:
    """Validate that path contains an audio stream with positive finite duration."""
    data = json.loads(
        run(['ffprobe', '-v', 'error', '-show_format', '-show_streams', '-of', 'json', str(path)], 60)
    )
    streams = data.get('streams') or []
    if not any(stream.get('codec_type') == 'audio' for stream in streams):
        raise ValueError('오디오 트랙이 없는 파일입니다.')
    duration = float((data.get('format') or {}).get('duration', 0) or 0)
    if not 0 < duration < float('inf'):
        raise ValueError('오디오 길이를 확인할 수 없습니다.')
    return duration


def _merge_silences(silences: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Sort and merge overlapping or touching silence intervals."""
    valid = sorted((max(0.0, float(s)), max(0.0, float(e))) for s, e in silences if float(e) > float(s))
    if not valid:
        return []
    merged: list[tuple[float, float]] = [valid[0]]
    for start_s, end_s in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start_s <= prev_end + 1e-4:
            merged[-1] = (prev_start, max(prev_end, end_s))
        else:
            merged.append((start_s, end_s))
    return merged


def _find_valid_audio(directory: Path) -> Path | None:
    """Return the first valid downloaded audio.* file in directory, or None."""
    for candidate in sorted(directory.glob('audio.*')):
        if candidate.suffix.lower() in _TEMP_SUFFIXES or not candidate.is_file():
            continue
        try:
            probe_audio_duration(candidate)
            return candidate
        except ValueError:
            continue
    return None


def download_light_audio(url: str, directory: Path, progress) -> Path:
    """Download lightweight bestaudio track to audio.*, reusing any valid existing file."""
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)

    existing = _find_valid_audio(target_dir)
    if existing is not None:
        return existing

    canonical = youtube_url(url)
    notify_progress = progress if callable(progress) else (lambda _msg: None)
    opts = {
        'quiet': True,
        'no_warnings': True,
        'no_color': True,
        'noplaylist': True,
        'format': 'bestaudio[ext=m4a]/bestaudio',
        'outtmpl': str(target_dir / 'audio.%(ext)s'),
        'socket_timeout': 30,
        'retries': 2,
        'progress_hooks': [lambda d: notify_progress((d.get('_percent_str') or '').strip())],
    }
    total_retries = len(DOWNLOAD_RETRY_DELAYS)
    for attempt, delay in enumerate((*DOWNLOAD_RETRY_DELAYS, None), start=1):
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(canonical, download=True)
            break
        except Exception as exc:
            if is_http_403_error(exc) and delay is not None:
                notify_progress(f'403 재시도 대기 ({attempt}/{total_retries})...')
                time.sleep(delay)
                continue
            clean_msg = strip_ansi(exc).strip()
            if clean_msg and clean_msg != str(exc):
                raise ValueError(clean_msg) from exc
            raise

    downloaded = _find_valid_audio(target_dir)
    if downloaded is not None:
        return downloaded
    raise ValueError('다운로드한 오디오 파일을 찾지 못했습니다.')


def detect_silences(
    media_path: Path,
    noise_db: float = -35.0,
    min_duration: float = 0.5,
) -> list[tuple[float, float]]:
    """Run FFmpeg silencedetect and return merged (start_s, end_s) silence intervals."""
    source = Path(media_path)
    if not source.is_file():
        raise ValueError('오디오 파일을 찾을 수 없습니다.')

    args = [
        'ffmpeg',
        '-hide_banner',
        '-nostats',
        '-i',
        str(source),
        '-vn',
        '-af',
        f'silencedetect=noise={noise_db}dB:d={min_duration}',
        '-f',
        'null',
        '-',
    ]
    try:
        proc = subprocess.run(args, capture_output=True, timeout=600)
    except FileNotFoundError as exc:
        raise ValueError('FFmpeg와 ffprobe 설치를 확인해주세요.') from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError('영상 처리 시간이 초과되었습니다. 다시 시도해주세요.') from exc

    stderr_text = proc.stderr.decode(errors='replace')
    if proc.returncode:
        raise ValueError('오디오 무음 분석 실패: ' + stderr_text[-600:])

    silences: list[tuple[float, float]] = []
    pending_start: float | None = None
    for line in stderr_text.splitlines():
        start_match = _SILENCE_START_RE.search(line)
        if start_match:
            pending_start = max(0.0, float(start_match.group(1)))
            continue
        end_match = _SILENCE_END_RE.search(line)
        if end_match and pending_start is not None:
            end_s = max(0.0, float(end_match.group(1)))
            if end_s > pending_start:
                silences.append((pending_start, end_s))
            pending_start = None

    if pending_start is not None:
        dur_match = _DURATION_RE.search(stderr_text)
        if dur_match:
            hours, mins, secs = dur_match.groups()
            duration_s = int(hours) * 3600 + int(mins) * 60 + float(secs)
        else:
            duration_s = probe_audio_duration(source)
        if duration_s > pending_start:
            silences.append((pending_start, duration_s))

    return _merge_silences(silences)


def _adjacent_silence_durations(
    start_s: float,
    end_s: float,
    silences: list[tuple[float, float]],
) -> tuple[float, float]:
    """Compute silence durations immediately before start_s and after end_s."""
    before_s = 0.0
    after_s = 0.0
    for s_start, s_end in silences:
        if s_start < start_s and s_end >= start_s - _ADJACENT_SILENCE_TOL_S:
            before_s = max(before_s, min(s_end, start_s) - s_start)
        if s_end > end_s and s_start <= end_s + _ADJACENT_SILENCE_TOL_S:
            after_s = max(after_s, s_end - max(s_start, end_s))
    return round(before_s, 3), round(after_s, 3)


def annotate_energy(
    media_path: Path,
    segments: list[dict],
    silences: list[tuple[float, float]],
) -> list[dict]:
    """Annotate subtitle segments with per-segment RMS dB, energy tier, and adjacent silence."""
    if not segments:
        return []
    source = Path(media_path)
    if not source.is_file():
        raise ValueError('오디오 파일을 찾을 수 없습니다.')

    pcm = run(
        [
            'ffmpeg',
            '-v',
            'error',
            '-i',
            str(source),
            '-vn',
            '-f',
            's16le',
            '-ac',
            '1',
            '-ar',
            str(_SAMPLE_RATE),
            'pipe:1',
        ],
        timeout=600,
    )
    usable_len = len(pcm) - (len(pcm) % 2)
    samples = array('h')
    samples.frombytes(pcm[:usable_len])
    if sys.byteorder == 'big':
        samples.byteswap()

    sample_count = len(samples)
    rms_values: list[float] = []
    for seg in segments:
        start_idx = max(0, int(round((int(seg['start_ms']) / 1000.0) * _SAMPLE_RATE)))
        end_idx = min(sample_count, int(round((int(seg['end_ms']) / 1000.0) * _SAMPLE_RATE)))
        if end_idx > start_idx:
            chunk = samples[start_idx:end_idx]
            mean_sq = sum(sample * sample for sample in chunk) / len(chunk)
            rms_norm = math.sqrt(mean_sq) / 32768.0
            rms_db = round(20.0 * math.log10(max(rms_norm, 1e-5)), 2)
        else:
            rms_db = _MIN_RMS_FLOOR_DB
        rms_values.append(rms_db)

    active_rms = [val for val in rms_values if val > _SILENT_RMS_FLOOR_DB]
    baseline_db = statistics.median(active_rms if active_rms else rms_values)
    merged_silences = _merge_silences(silences)

    annotated: list[dict] = []
    for seg, rms_db in zip(segments, rms_values):
        delta = rms_db - baseline_db
        if delta >= 5.0:
            energy = 'peak'
        elif delta >= 2.5:
            energy = 'high'
        else:
            energy = 'normal'
        before_s, after_s = _adjacent_silence_durations(
            int(seg['start_ms']) / 1000.0,
            int(seg['end_ms']) / 1000.0,
            merged_silences,
        )
        annotated.append(
            {
                **seg,
                'energy': energy,
                'rms_db': rms_db,
                'silence_before_s': before_s,
                'silence_after_s': after_s,
            }
        )
    return annotated


def snap_range(
    start_s: float,
    end_s: float,
    silences: list[tuple[float, float]],
    duration_s: float,
    pad_s: float = 0.12,
) -> tuple[float, float]:
    """Trim leading/trailing dead silence inside [start_s, end_s] and pad into adjacent silence."""
    dur = float(duration_s)
    if dur <= 0:
        raise ValueError('영상 길이는 0보다 커야 합니다.')

    orig_start = max(0.0, min(float(start_s), dur))
    orig_end = max(0.0, min(float(end_s), dur))
    pad = max(0.0, float(pad_s))
    merged = _merge_silences(silences)

    new_start = orig_start
    for s_start, s_end in merged:
        if s_start <= orig_start < s_end:
            if s_end < orig_end:
                new_start = max(s_start, s_end - pad)
            break
        if 0.0 <= orig_start - s_end <= pad:
            new_start = max(s_start, orig_start - pad)
            break

    new_end = orig_end
    for s_start, s_end in merged:
        if s_start < orig_end <= s_end:
            if s_start > orig_start:
                new_end = min(s_end, s_start + pad)
            break
        if 0.0 <= s_start - orig_end <= pad:
            new_end = min(s_end, orig_end + pad)
            break

    new_start = max(0.0, min(new_start, dur))
    new_end = max(0.0, min(new_end, dur))

    if new_end <= new_start:
        if orig_end > orig_start:
            new_start, new_end = orig_start, orig_end
        elif orig_start < dur:
            new_start = orig_start
            new_end = min(dur, orig_start + 0.05)
        else:
            new_start = max(0.0, dur - 0.05)
            new_end = dur

    return round(new_start, 4), round(new_end, 4)
