"""Local Waitress harness for recipe compressor browser tests. No external network or AI."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as appmod
from auto_edit import capcut
from hooks import media
from recipe_compressor import audio as rc_audio
from recipe_compressor import subtitles as rc_subtitles
from waitress import serve


def make_synthetic_media(video_path: Path, audio_path: Path) -> None:
    """Create a deterministic 10s 16:9 MP4 and matching 16kHz mono WAV."""
    audio_filter = (
        'anullsrc=r=16000:cl=mono:d=0.8[a0];'
        'aevalsrc=0.14*sin(2*PI*440*t):s=16000:d=1.8[a1];'
        'anullsrc=r=16000:cl=mono:d=0.6[a2];'
        'aevalsrc=0.50*sin(2*PI*520*t):s=16000:d=2.0[a3];'
        'anullsrc=r=16000:cl=mono:d=0.6[a4];'
        'aevalsrc=0.16*sin(2*PI*390*t):s=16000:d=2.0[a5];'
        'anullsrc=r=16000:cl=mono:d=0.4[a6];'
        'aevalsrc=0.18*sin(2*PI*460*t):s=16000:d=1.8[a7];'
        '[a0][a1][a2][a3][a4][a5][a6][a7]concat=n=8:v=0:a=1[aout]'
    )
    subprocess.run(
        [
            'ffmpeg', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=size=640x360:rate=30:duration=10',
            '-filter_complex', audio_filter,
            '-map', '0:v', '-map', '[aout]',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac',
            str(video_path),
        ],
        check=True,
    )
    subprocess.run(
        [
            'ffmpeg', '-v', 'error', '-y',
            '-i', str(video_path),
            '-vn', '-ac', '1', '-ar', '16000',
            str(audio_path),
        ],
        check=True,
    )


root = Path(os.environ.get('RECIPE_COMPRESSOR_DATA_DIR') or tempfile.mkdtemp(prefix='rc-browser-'))
root.mkdir(parents=True, exist_ok=True)
appmod.app.config['RECIPE_COMPRESSOR_DATA_DIR'] = str(root)

fixture_video = root / 'fixture_10s.mp4'
fixture_audio = root / 'fixture_10s.wav'
if not fixture_video.exists() or not fixture_audio.exists():
    make_synthetic_media(fixture_video, fixture_audio)

SEGMENTS = [
    {'id': 1, 'start_ms': 800, 'end_ms': 2600, 'text': '무를 한입 크기로 큼직하게 썰어주세요.', 'position_ratio': 0.17},
    {'id': 2, 'start_ms': 3200, 'end_ms': 5200, 'text': '와 이 국물 맛이 진짜 미쳤어요 꼭 만들어보세요!', 'position_ratio': 0.42},
    {'id': 3, 'start_ms': 5800, 'end_ms': 7800, 'text': '참치캔 하나와 간장 두 큰술을 넣고 중불에 졸여요.', 'position_ratio': 0.68},
    {'id': 4, 'start_ms': 8200, 'end_ms': 9800, 'text': '마지막에 대파와 참기름을 둘러 완성합니다.', 'position_ratio': 0.90},
]

REFERENCE_INFO = {
    'description': '재료: 무 300g, 참치캔 1개, 간장 2T, 고춧가루 1T, 대파 약간',
    'pinned_comment': '고춧가루 1T 넣으면 훨씬 칼칼하고 맛있어요!',
    'text': '[영상 설명]\n재료: 무 300g, 참치캔 1개, 간장 2T, 고춧가루 1T, 대파 약간\n\n[고정 댓글]\n고춧가루 1T 넣으면 훨씬 칼칼하고 맛있어요!',
    'warning': '',
}


def fake_remote_info(_url):
    return {
        'title': '10분 완성 참치 무조림 원본',
        'duration': 10.0,
        'description': REFERENCE_INFO['description'],
    }


def fake_fetch_subtitle(_info):
    return ([dict(s) for s in SEGMENTS], 'youtube_manual_json3')


def fake_fetch_reference(_url, _info):
    return dict(REFERENCE_INFO)


def fake_download_light_audio(_url, directory, _progress):
    Path(directory).mkdir(parents=True, exist_ok=True)
    dst = Path(directory) / 'audio.wav'
    shutil.copy2(fixture_audio, dst)
    return dst


def fake_download_video(_url, directory, _progress):
    Path(directory).mkdir(parents=True, exist_ok=True)
    dst = Path(directory) / 'source.mp4'
    shutil.copy2(fixture_video, dst)
    return dst


def fake_llm(_system, _prompt, schema, _backend, _model):
    props = (schema or {}).get('properties') or {}
    if 'hooks' in props:
        return {
            'hooks': [
                {
                    'start_id': 2,
                    'end_id': 2,
                    'kind': 'tasting_reaction',
                    'score': 95,
                    'reason': '강렬한 맛 감탄과 높은 오디오 에너지',
                },
                {
                    'start_id': 4,
                    'end_id': 4,
                    'kind': 'promise_recommendation',
                    'score': 82,
                    'reason': '완성 비주얼과 마무리 예고',
                },
            ],
            'recipes': [
                {'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'},
                {'start_id': 3, 'end_id': 3, 'kind': 'cook', 'priority': 'essential'},
            ],
            '_usage': {'input_tokens': 120, 'output_tokens': 45},
        }
    return {
        'recovered': [{'start_id': 4, 'end_id': 4, 'kind': 'finish'}],
        'missing_items': [
            {'item': '고춧가루 1T', 'reason': '자막에서 분량이 직접 언급되지 않음'},
        ],
        '_usage': {'input_tokens': 60, 'output_tokens': 25},
    }


def fake_capcut_launch(draft_dir):
    meta_path = Path(draft_dir) / 'draft_meta_info.json'
    name = '레시피 압축'
    if meta_path.is_file():
        try:
            meta = json.loads(meta_path.read_text(encoding='utf-8'))
            name = str(meta.get('draft_name') or name)
        except Exception:
            pass
    return {
        'opened': False,
        'project_name': name,
        'message': f'캡컷에 프로젝트가 등록되었습니다: {name}',
    }


media.remote_info = fake_remote_info
media.download = fake_download_video
rc_subtitles.fetch_remote_subtitle = fake_fetch_subtitle
rc_subtitles.fetch_reference_recipe = fake_fetch_reference
rc_audio.download_light_audio = fake_download_light_audio
appmod.llm_structured = fake_llm
capcut.launch = fake_capcut_launch

print('Recipe compressor test server ready', str(root), flush=True)
serve(
    appmod.app,
    host='127.0.0.1',
    port=int(os.environ.get('RECIPE_COMPRESSOR_TEST_PORT', '8881')),
    threads=8,
    max_request_body_size=12 * 1024 * 1024,
)
