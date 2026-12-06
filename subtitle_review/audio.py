"""Timeline audio: what the viewer hears, rebuilt from cut/reordered segments, plus stills."""
from hooks import media
from . import draft as drafts

MIN_OVERLAP = 0.1


def _rate(seg):
    src = seg.get('source_timerange') or {}
    tgt = seg['target_timerange']
    return (src.get('duration') or tgt['duration']) / tgt['duration'] if tgt['duration'] else 1.0


def audible(data, folder):
    """Audible segments as dicts with source/timeline ranges in seconds."""
    mats = {m['id']: m for key in ('audios', 'videos') for m in data['materials'].get(key, [])}
    video_tracks = [t for t in data['tracks'] if t['type'] == 'video']
    main_video = video_tracks[0] if video_tracks else None
    muted_main = bool((data.get('config') or {}).get('video_mute'))
    rows = []
    for track in data['tracks']:
        if track['type'] not in ('audio', 'video') or track.get('attribute', 0) & 1:
            continue
        if track is main_video and muted_main:
            continue
        for seg in track['segments']:
            m = mats.get(seg['material_id'])
            if not m or m.get('type') == 'photo' or seg.get('volume', 1) <= 0:
                continue
            path = drafts.resolve(folder, m.get('path'))
            if not path.is_file():
                raise ValueError(f'오디오 원본을 찾지 못했습니다: {path.name}')
            src = seg.get('source_timerange') or {'start': 0, 'duration': seg['target_timerange']['duration']}
            tgt = seg['target_timerange']
            rows.append({'path': str(path), 'name': m.get('name') or m.get('material_name') or path.name,
                         'src_start': src['start'] / 1e6, 'src_duration': src['duration'] / 1e6,
                         'start': tgt['start'] / 1e6, 'end': (tgt['start'] + tgt['duration']) / 1e6,
                         'volume': float(seg.get('volume', 1)), 'rate': _rate(seg), 'kind': track['type']})
    if not rows:
        raise ValueError('들리는 오디오가 없는 프로젝트입니다.')
    return sorted(rows, key=lambda r: r['start'])


def overlaps(rows):
    """Places where two segments play at the same time (e.g. a stray duplicate audio track)."""
    found = []
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if b['start'] >= a['end']:
                break
            lo, hi = max(a['start'], b['start']), min(a['end'], b['end'])
            if hi - lo >= MIN_OVERLAP:
                found.append({'start': round(lo, 2), 'end': round(hi, 2),
                              'message': f'{lo:.2f}~{hi:.2f}초에 오디오 두 개가 동시에 재생됩니다. 자막으로는 고칠 수 없으니 CapCut에서 오디오를 정리해주세요.'})
    return found


def _tempo(rate):
    filters = []
    while rate > 2.0:
        filters.append('atempo=2.0')
        rate /= 2.0
    while rate < 0.5:
        filters.append('atempo=0.5')
        rate /= 0.5
    if abs(rate - 1) > 1e-3:
        filters.append(f'atempo={rate:.6f}')
    return filters


def mix_command(rows, duration, output):
    inputs, chains = [], []
    for i, r in enumerate(rows):
        inputs += ['-i', r['path']]
        parts = [f"atrim=start={r['src_start']:.6f}:duration={r['src_duration']:.6f}", 'asetpts=PTS-STARTPTS',
                 'aresample=16000', 'aformat=channel_layouts=mono', *_tempo(r['rate']),
                 f"volume={r['volume']:.6f}", f"adelay={round(r['start'] * 1000)}"]
        chains.append(f'[{i}:a]' + ','.join(parts) + f'[a{i}]')
    chains.append(''.join(f'[a{i}]' for i in range(len(rows))) +
                  f'amix=inputs={len(rows)}:normalize=0,atrim=0:{duration:.6f}[out]')
    return ['ffmpeg', '-v', 'error', '-y', *inputs, '-filter_complex', ';'.join(chains),
            '-map', '[out]', '-ac', '1', '-ar', '16000', str(output)]


def mixdown(rows, duration, output):
    media.run(mix_command(rows, duration, output), timeout=1800)
    return output


def clip(wav, start, end, output):
    media.run(['ffmpeg', '-v', 'error', '-y', '-ss', f'{start:.3f}', '-i', str(wav), '-t', f'{max(0.05, end - start):.3f}',
               '-ac', '1', str(output)], timeout=60)
    return output


def frame(data, folder, t, output):
    """Still of the main video track at timeline time ``t`` (seconds)."""
    mats = {m['id']: m for m in data['materials'].get('videos', [])}
    for track in data['tracks']:
        if track['type'] != 'video':
            continue
        for seg in track['segments']:
            tgt = seg['target_timerange']
            a, b = tgt['start'] / 1e6, (tgt['start'] + tgt['duration']) / 1e6
            m = mats.get(seg['material_id'])
            if not (a <= t < b) or not m or m.get('type') == 'photo':
                continue
            src = seg.get('source_timerange') or {'start': 0}
            at = src['start'] / 1e6 + (t - a) * _rate(seg)
            path = drafts.resolve(folder, m.get('path'))
            media.run(['ffmpeg', '-v', 'error', '-y', '-ss', f'{at:.3f}', '-i', str(path), '-frames:v', '1',
                       '-vf', 'scale=360:-2', str(output)], timeout=60)
            return output
        break
    raise FileNotFoundError('이 시점의 영상 장면을 찾지 못했습니다.')
