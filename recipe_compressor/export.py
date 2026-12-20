"""MP4/ZIP clip exporter and 16:9 CapCut draft builder."""
import json
import os
from pathlib import Path
import re
import shutil
import unicodedata
import uuid
import zipfile

from auto_edit.capcut import pycapcut, read_draft, save_result
from hooks.media import encode, probe

HOOK_RECIPE_GAP_US = 2_000_000
_UNSAFE_CHARS_RE = re.compile(r'[\x00-\x1f<>:"/\\|?*]')
_SLUG_SEP_RE = re.compile(r'[\s.,;!?\'"()\[\]{}]+')
_EOF_ROUNDING_TOL_US = 50_000


def sanitize_name(raw: str, fallback: str = '레시피 압축') -> str:
    """Sanitize a user-provided project or file name for macOS/Windows paths."""
    normalized = unicodedata.normalize('NFC', str(raw or ''))
    cleaned = _UNSAFE_CHARS_RE.sub('', normalized)
    cleaned = ' '.join(cleaned.split()).strip(' .')[:80].strip(' .')
    return cleaned or fallback


def _clip_slug(clip: dict, max_len: int = 24) -> str:
    """Build a short filesystem-safe slug describing a clip."""
    raw = (
        clip.get('label')
        or clip.get('title')
        or clip.get('reason')
        or clip.get('text')
        or clip.get('kind')
        or 'clip'
    )
    normalized = unicodedata.normalize('NFC', str(raw))
    cleaned = _UNSAFE_CHARS_RE.sub('', normalized)
    slug = _SLUG_SEP_RE.sub('_', cleaned).strip('._-')[:max_len].strip('._-')
    return slug or 'clip'


def _format_mmss(seconds: float) -> str:
    """Format non-negative seconds as MMSS."""
    total = max(0, int(float(seconds)))
    return f'{total // 60:02d}{total % 60:02d}'


def _validate_clip_range(clip: dict) -> tuple[float, float]:
    """Validate and return (start, end) seconds for a clip dictionary."""
    try:
        start = float(clip['start'])
        end = float(clip['end'])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError('클립 시작/종료 시간이 올바르지 않습니다.') from exc
    if start < 0 or end <= start:
        raise ValueError('클립 구간이 올바르지 않습니다.')
    return start, end


def _emit_notify(notify, message: str) -> None:
    if callable(notify):
        notify(message)


def _check_cancelled(cancelled) -> None:
    if callable(cancelled) and cancelled():
        raise InterruptedError('내보내기를 취소했습니다.')


def export_clips(
    source_path: Path,
    hooks: list[dict],
    recipes: list[dict],
    out_dir: Path,
    notify,
    cancelled=lambda: False,
    *,
    include_source: bool = False,
    project_name: str = '',
) -> dict:
    """Encode selected hook and recipe clips to MP4s, manifest.json, and clips.zip."""
    source = Path(source_path)
    out = Path(out_dir)
    hook_list = list(hooks or [])
    recipe_list = list(recipes or [])
    items = [('hook', clip) for clip in hook_list] + [('recipe', clip) for clip in recipe_list]
    if not items:
        raise ValueError('내보낼 클립이 없습니다.')

    for _, clip in items:
        _validate_clip_range(clip)

    clips_dir = out / 'clips'
    shutil.rmtree(clips_dir, ignore_errors=True)
    clips_dir.mkdir(parents=True, exist_ok=True)

    source_dir = out / 'source'
    shutil.rmtree(source_dir, ignore_errors=True)
    exported_source_path: Path | None = None
    source_record: dict | None = None
    if include_source:
        source_dir.mkdir(parents=True, exist_ok=True)
        source_suffix = source.suffix.lower() or '.mp4'
        base_name = sanitize_name(project_name, fallback='youtube_source')
        source_filename = f'{base_name}_원본{source_suffix}'
        exported_source_path = source_dir / source_filename
        try:
            os.link(source, exported_source_path)
        except OSError:
            shutil.copy2(source, exported_source_path)
        source_record = {
            'filename': source_filename,
            'relative_path': f'source/{source_filename}',
        }

    exported_clips: list[dict] = []
    manifest_records: list[dict] = []
    total = len(items)

    for idx, (group, clip) in enumerate(items, start=1):
        _check_cancelled(cancelled)
        start, end = _validate_clip_range(clip)
        filename = f'{idx:02d}_{group}_{_format_mmss(start)}_{_clip_slug(clip)}.mp4'
        clip_path = clips_dir / filename
        _emit_notify(notify, f'클립 인코딩 중 ({idx}/{total}): {filename}')
        encode(source, clip_path, start=start, end=end)

        record = {
            'index': idx,
            'group': group,
            'filename': filename,
            'relative_path': f'clips/{filename}',
            'start': start,
            'end': end,
            'duration': round(end - start, 3),
            'id': clip.get('id'),
            'kind': clip.get('kind'),
            'text': clip.get('text', ''),
            'reason': clip.get('reason', ''),
            'score': clip.get('score'),
        }
        manifest_records.append(record)
        exported_clips.append({**record, 'path': clip_path})

    _check_cancelled(cancelled)
    manifest_path = out / 'manifest.json'
    manifest_payload = {
        'source': source.name,
        'include_source': bool(include_source),
        'clip_count': len(manifest_records),
        'clips': manifest_records,
    }
    if source_record is not None:
        manifest_payload['source_export'] = source_record
    manifest_tmp = out / f'.manifest_{uuid.uuid4().hex}.tmp'
    manifest_tmp.write_text(json.dumps(manifest_payload, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(manifest_tmp, manifest_path)

    zip_path = out / 'clips.zip'
    zip_tmp = out / f'.clips_{uuid.uuid4().hex}.zip.tmp'
    with zipfile.ZipFile(zip_tmp, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.write(manifest_path, 'manifest.json')
        for record in manifest_records:
            archive.write(clips_dir / record['filename'], record['relative_path'])
        if include_source and exported_source_path is not None and source_record is not None:
            _check_cancelled(cancelled)
            _emit_notify(notify, '원본 영상을 ZIP에 포함하는 중...')
            archive.write(
                exported_source_path,
                source_record['relative_path'],
                compress_type=zipfile.ZIP_STORED,
            )
    os.replace(zip_tmp, zip_path)

    _emit_notify(notify, f'클립 {total}개 내보내기 완료')
    return {
        'clips': exported_clips,
        'zip_path': zip_path,
        'manifest_path': manifest_path,
        'include_source': bool(include_source),
        'source_path': exported_source_path,
        'source_filename': source_record['filename'] if source_record else '',
    }


def _match_clip_files(clip_paths: list[dict], hooks: list[dict], recipes: list[dict]) -> tuple[list[Path], list[Path]]:
    """Pair exported clip metadata paths with hook and recipe lists."""
    items = list(clip_paths or [])
    if len(items) != len(hooks) + len(recipes):
        raise ValueError('내보낸 클립 수와 선택된 클립 수가 일치하지 않습니다.')

    if all(isinstance(item, dict) and item.get('group') in ('hook', 'recipe') for item in items):
        hook_files = [Path(item['path']) for item in items if item['group'] == 'hook']
        recipe_files = [Path(item['path']) for item in items if item['group'] == 'recipe']
        if len(hook_files) == len(hooks) and len(recipe_files) == len(recipes):
            return hook_files, recipe_files

    hook_files = [Path(item['path']) for item in items[:len(hooks)]]
    recipe_files = [Path(item['path']) for item in items[len(hooks):]]
    return hook_files, recipe_files


def _write_validated_draft(
    draft_root: Path,
    width: int,
    height: int,
    clean_name: str,
    hook_entries: list[tuple],
    recipe_entries: list[tuple],
) -> dict:
    """Create a fresh CapCut draft from prepared (material, dur_us, source_timerange) tuples."""
    cc = pycapcut()
    draft_dir = draft_root / 'draft'
    shutil.rmtree(draft_dir, ignore_errors=True)
    draft_root.mkdir(parents=True, exist_ok=True)

    script = cc.DraftFolder(str(draft_root)).create_draft('draft', width, height, allow_replace=True)
    script.add_track(cc.TrackType.video)

    cursor = 0
    for material, dur_us, source_timerange in hook_entries:
        seg = cc.VideoSegment(material, cc.Timerange(cursor, dur_us), source_timerange=source_timerange)
        script.add_segment(seg)
        cursor += dur_us

    if hook_entries and recipe_entries:
        cursor += HOOK_RECIPE_GAP_US

    for material, dur_us, source_timerange in recipe_entries:
        seg = cc.VideoSegment(material, cc.Timerange(cursor, dur_us), source_timerange=source_timerange)
        script.add_segment(seg)
        cursor += dur_us

    script.save()
    data = read_draft(draft_dir / 'draft_content.json')
    # Always mint a fresh draft UUID so install_result creates a distinct editable copy on re-submit.
    data['id'] = str(uuid.uuid4()).upper()
    saved_dir = save_result(draft_root, data, clean_name)
    return {
        'draft_dir': saved_dir,
        'draft_id': data['id'],
        'project_name': clean_name,
        'duration_us': int(data['duration']),
    }


def _build_source_ref_entries(cc, clips: list[dict], material) -> list[tuple]:
    entries = []
    for clip in clips:
        start, end = _validate_clip_range(clip)
        src_start_us = max(0, round(start * 1_000_000))
        dur_us = round((end - start) * 1_000_000)
        if dur_us <= 0:
            raise ValueError('클립 길이가 0 이하입니다.')
        if src_start_us < material.duration < src_start_us + dur_us <= material.duration + _EOF_ROUNDING_TOL_US:
            dur_us = material.duration - src_start_us
        entries.append((material, dur_us, cc.Timerange(src_start_us, dur_us)))
    return entries


def build_capcut_draft(
    source_path: Path,
    clip_paths: list[dict],
    hooks: list[dict],
    recipes: list[dict],
    project_name: str,
    draft_root: Path,
) -> dict:
    """Build a 16:9 CapCut draft with hooks first, optional 2s blank gap, then recipes."""
    source = Path(source_path)
    root = Path(draft_root)
    hook_list = list(hooks or [])
    recipe_list = list(recipes or [])
    if not hook_list and not recipe_list:
        raise ValueError('캡컷 프로젝트에 넣을 클립이 없습니다.')

    source_info = probe(source)
    width = int(source_info['width'])
    height = int(source_info['height'])
    clean_name = sanitize_name(project_name)
    cc = pycapcut()

    try:
        shared_material = cc.VideoMaterial(str(source))
        hook_entries = _build_source_ref_entries(cc, hook_list, shared_material)
        recipe_entries = _build_source_ref_entries(cc, recipe_list, shared_material)
        result = _write_validated_draft(root, width, height, clean_name, hook_entries, recipe_entries)
        result['strategy'] = 'source_ref'
        return result
    except Exception:
        if not clip_paths:
            raise
        hook_files, recipe_files = _match_clip_files(clip_paths, hook_list, recipe_list)
        hook_entries = []
        for path in hook_files:
            mat = cc.VideoMaterial(str(path))
            hook_entries.append((mat, mat.duration, None))
        recipe_entries = []
        for path in recipe_files:
            mat = cc.VideoMaterial(str(path))
            recipe_entries.append((mat, mat.duration, None))
        result = _write_validated_draft(root, width, height, clean_name, hook_entries, recipe_entries)
        result['strategy'] = 'cut_clips'
        return result
