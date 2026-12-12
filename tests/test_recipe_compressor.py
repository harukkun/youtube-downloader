import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from recipe_compressor.store import Store, uid, valid_id


class TestStore(unittest.TestCase):
    def test_valid_id_and_atomic_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            ident = uid()
            self.assertEqual(valid_id(ident), ident)
            with self.assertRaises(ValueError):
                valid_id('../bad')
            with self.assertRaises(ValueError):
                valid_id('not-hex')
            with self.assertRaises(FileNotFoundError):
                store.read(uid())

            store.write(ident, {'id': ident, 'created': 1.0, 'busy': False, 'status': 'ready'})
            self.assertEqual(store.read(ident)['status'], 'ready')

            updated = store.update(ident, status='done', note='테스트')
            self.assertEqual(updated['status'], 'done')
            self.assertEqual(store.read(ident)['note'], '테스트')

    def test_restart_marks_busy_jobs_interrupted(self):
        with tempfile.TemporaryDirectory() as tmp:
            s1 = Store(tmp)
            ident = uid()
            s1.write(ident, {'id': ident, 'created': 1.0, 'busy': True, 'status': 'analyzing'})
            s2 = Store(tmp)
            state = s2.read(ident)
            self.assertFalse(state['busy'])
            self.assertEqual(state['status'], 'interrupted')

    def test_list_jobs_sorted_by_created_desc_and_limited(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            ids = [uid(), uid(), uid()]
            for idx, ident in enumerate(ids):
                store.write(ident, {'id': ident, 'created': float(idx + 1), 'busy': False, 'status': 'ready'})
            listed = store.list_jobs(limit=2)
            self.assertEqual([item['id'] for item in listed], [ids[2], ids[1]])

    def test_cleanup_preserves_capcut_referenced_source_and_expires_unused(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            old = time.time() - 8 * 86400
            kept_id, drop_id, busy_id = uid(), uid(), uid()
            for ident, capcut_ready, busy in (
                (kept_id, True, False),
                (drop_id, False, False),
                (busy_id, False, True),
            ):
                store.write(
                    ident,
                    {
                        'id': ident,
                        'created': old,
                        'updated': old,
                        'busy': busy,
                        'capcut_ready': capcut_ready,
                    },
                )
                job_dir = store.directory('jobs', ident)
                for sub in ('source', 'audio', 'preview', 'exports'):
                    (job_dir / sub).mkdir(exist_ok=True)
                    (job_dir / sub / 'dummy.bin').write_bytes(b'x')
                # Force old timestamp after write()
                state_path = job_dir / 'state.json'
                state = json.loads(state_path.read_text(encoding='utf-8'))
                state['updated'] = old
                state_path.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')

            store.cleanup()

            self.assertTrue((store.directory('jobs', kept_id) / 'source/dummy.bin').exists())
            self.assertTrue((store.directory('jobs', kept_id) / 'exports/dummy.bin').exists())
            self.assertFalse((store.directory('jobs', kept_id) / 'audio').exists())
            self.assertFalse((store.directory('jobs', kept_id) / 'preview').exists())
            self.assertFalse((store.directory('jobs', drop_id) / 'source').exists())
            self.assertFalse((store.directory('jobs', drop_id) / 'audio').exists())
            self.assertFalse((store.directory('jobs', drop_id) / 'preview').exists())
            self.assertTrue((store.directory('jobs', drop_id) / 'exports/dummy.bin').exists())
            self.assertTrue((store.directory('jobs', busy_id) / 'source/dummy.bin').exists())
            self.assertTrue((store.directory('jobs', busy_id) / 'audio/dummy.bin').exists())
            self.assertTrue((store.directory('jobs', busy_id) / 'preview/dummy.bin').exists())


class TestSubtitles(unittest.TestCase):
    def test_parse_json3_word_timestamps_and_gap_split(self):
        from recipe_compressor.subtitles import parse_json3

        payload = {
            'events': [
                {
                    'tStartMs': 1000,
                    'dDurationMs': 2000,
                    'segs': [
                        {'utf8': '양파를', 'tOffsetMs': 0},
                        {'utf8': ' 썰어주세요.', 'tOffsetMs': 400},
                    ],
                },
                {
                    'tStartMs': 3500,
                    'dDurationMs': 2000,
                    'segs': [
                        {'utf8': '팬에', 'tOffsetMs': 0},
                        {'utf8': ' 볶아요', 'tOffsetMs': 300},
                    ],
                },
            ]
        }
        segments = parse_json3(json.dumps(payload), duration_ms=10000)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]['id'], 1)
        self.assertEqual(segments[0]['start_ms'], 1000)
        self.assertEqual(segments[0]['end_ms'], 3000)
        self.assertEqual(segments[0]['text'], '양파를 썰어주세요.')
        self.assertEqual(segments[1]['id'], 2)
        self.assertEqual(segments[1]['start_ms'], 3500)
        self.assertEqual(segments[1]['end_ms'], 5500)
        self.assertEqual(segments[1]['text'], '팬에 볶아요')
        for a, b in zip(segments, segments[1:]):
            self.assertLess(a['start_ms'], a['end_ms'])
            self.assertLessEqual(a['end_ms'], b['start_ms'])
        for seg in segments:
            self.assertGreaterEqual(seg['position_ratio'], 0.0)
            self.assertLessEqual(seg['position_ratio'], 1.0)

    def test_parse_json3_gap_split_without_punctuation_and_noise_filter(self):
        from recipe_compressor.subtitles import parse_json3

        payload = {
            'events': [
                {'tStartMs': 0, 'dDurationMs': 800, 'segs': [{'utf8': '[음악]', 'tOffsetMs': 0}]},
                {
                    'tStartMs': 1000,
                    'dDurationMs': 1500,
                    'segs': [
                        {'utf8': '대파를', 'tOffsetMs': 0},
                        {'utf8': ' 넣어요', 'tOffsetMs': 300},
                    ],
                },
                {
                    'tStartMs': 3000,
                    'dDurationMs': 1500,
                    'segs': [
                        {'utf8': '간장', 'tOffsetMs': 0},
                        {'utf8': ' 한 스푼', 'tOffsetMs': 300},
                    ],
                },
            ]
        }
        segments = parse_json3(json.dumps(payload), duration_ms=6000)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]['text'], '대파를 넣어요')
        self.assertEqual(segments[0]['start_ms'], 1000)
        self.assertEqual(segments[0]['end_ms'], 2500)
        self.assertEqual(segments[1]['text'], '간장 한 스푼')
        self.assertEqual(segments[1]['start_ms'], 3000)
        self.assertEqual(segments[1]['end_ms'], 4500)

    def test_parse_fallback_vtt_clamps_rolling_overlap(self):
        from recipe_compressor.subtitles import parse_fallback_captions

        vtt = (
            'WEBVTT\n'
            'Kind: captions\n'
            'Language: ko\n\n'
            '00:00:05.200 --> 00:00:09.400 align:start position:0%\n'
            '양파를 <00:00:05.500><c>썰어</c> 주세요\n\n'
            '00:00:07.000 --> 00:00:11.700 align:start position:0%\n'
            '양파를 썰어 주세요\n'
            '팬에 기름을 두르고\n'
        )
        segments = parse_fallback_captions(vtt, fmt='vtt', duration_ms=15000)
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]['start_ms'], 5200)
        self.assertEqual(segments[0]['end_ms'], 7000)
        self.assertEqual(segments[0]['text'], '양파를 썰어 주세요')
        self.assertEqual(segments[1]['start_ms'], 7000)
        self.assertEqual(segments[1]['end_ms'], 11700)
        self.assertEqual(segments[1]['text'], '팬에 기름을 두르고')
        self.assertGreaterEqual(segments[0]['position_ratio'], 0.0)
        self.assertLessEqual(segments[1]['position_ratio'], 1.0)

    def test_fetch_remote_subtitle_prefers_json3_and_skips_tlang(self):
        from recipe_compressor.subtitles import fetch_remote_subtitle

        json3_bytes = json.dumps(
            {
                'events': [
                    {
                        'tStartMs': 500,
                        'dDurationMs': 1500,
                        'segs': [{'utf8': '맛있게', 'tOffsetMs': 0}, {'utf8': ' 볶아주세요.', 'tOffsetMs': 350}],
                    }
                ]
            }
        ).encode('utf-8')

        info = {
            'duration': 20,
            'http_headers': {'User-Agent': 'test-agent'},
            'subtitles': {},
            'automatic_captions': {
                'ko': [
                    {'ext': 'json3', 'url': 'https://example.com/sub?lang=en&tlang=ko&fmt=json3'},
                    {'ext': 'vtt', 'url': 'https://example.com/sub?lang=ko&fmt=vtt'},
                    {'ext': 'json3', 'url': 'https://example.com/sub?lang=ko&fmt=json3'},
                ]
            },
        }

        requested_urls = []

        class FakeResponse:
            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def read(self, _limit):
                return json3_bytes

        class FakeYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def urlopen(self, req):
                requested_urls.append(req.url)
                return FakeResponse()

        with patch('recipe_compressor.subtitles.yt_dlp.YoutubeDL', FakeYDL):
            result = fetch_remote_subtitle(info)

        self.assertIsNotNone(result)
        segments, source_label = result
        self.assertEqual(requested_urls, ['https://example.com/sub?lang=ko&fmt=json3'])
        self.assertIn('json3', source_label)
        self.assertEqual(len(segments), 1)
        self.assertEqual(segments[0]['text'], '맛있게 볶아주세요.')

    def test_fetch_reference_recipe_only_uses_explicit_pinned_and_survives_error(self):
        from recipe_compressor.subtitles import fetch_reference_recipe

        info = {'description': '양파 1개, 간장 2큰술'}

        class UnpinnedYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, _url, download=False):
                return {
                    'comments': [
                        {'text': '첫 번째 일반 댓글입니다.', 'is_pinned': False},
                        {'text': '두 번째 일반 댓글입니다.'},
                    ]
                }

        with patch('recipe_compressor.subtitles.yt_dlp.YoutubeDL', UnpinnedYDL):
            res = fetch_reference_recipe('https://www.youtube.com/watch?v=dQw4w9WgXcQ', info)

        self.assertEqual(res['description'], '양파 1개, 간장 2큰술')
        self.assertEqual(res['pinned_comment'], '')
        self.assertEqual(res['text'], '양파 1개, 간장 2큰술')

        class BrokenYDL:
            def __init__(self, _opts):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

            def extract_info(self, _url, download=False):
                raise RuntimeError('comment network failure')

        with patch('recipe_compressor.subtitles.yt_dlp.YoutubeDL', BrokenYDL):
            res_err = fetch_reference_recipe('https://www.youtube.com/watch?v=dQw4w9WgXcQ', info)

        self.assertEqual(res_err['description'], '양파 1개, 간장 2큰술')
        self.assertEqual(res_err['pinned_comment'], '')
        self.assertEqual(res_err['text'], '양파 1개, 간장 2큰술')
        self.assertTrue(res_err['warning'])

    def test_asr_fallback_formats_word_segments(self):
        from recipe_compressor.subtitles import asr_fallback

        mock_cues = [
            {
                'id': 1,
                'start_ms': 1000,
                'end_ms': 2500,
                'text': '양배추를 채 썰어요.',
                'original_text': '양배추를 채 썰어요.',
                'words': [
                    {'start': 1.0, 'end': 1.4, 'word': '양배추를'},
                    {'start': 1.5, 'end': 1.8, 'word': ' 채'},
                    {'start': 1.8, 'end': 2.5, 'word': ' 썰어요.'},
                ],
            },
            {
                'id': 2,
                'start_ms': 3200,
                'end_ms': 4600,
                'text': '팬에 볶아줍니다',
                'original_text': '팬에 볶아줍니다',
                'words': [
                    {'start': 3.2, 'end': 3.7, 'word': '팬에'},
                    {'start': 3.7, 'end': 4.6, 'word': ' 볶아줍니다'},
                ],
            },
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with patch('recipe_compressor.subtitles.asr.transcribe', return_value=(mock_cues, False)) as mocked:
                segments, source = asr_fallback(Path(tmp) / 'audio.m4a', 10.0, Path(tmp), lambda _m: None, lambda: False)
        mocked.assert_called_once()
        self.assertEqual(source, 'local_asr')
        self.assertEqual(len(segments), 2)
        self.assertEqual(segments[0]['text'], '양배추를 채 썰어요.')
        self.assertEqual(segments[1]['text'], '팬에 볶아줍니다')
        self.assertLessEqual(segments[0]['end_ms'], segments[1]['start_ms'])
        self.assertGreaterEqual(segments[0]['position_ratio'], 0.0)
        self.assertLessEqual(segments[1]['position_ratio'], 1.0)


def _create_synthetic_audio(path: Path) -> Path:
    import subprocess

    cmd = [
        'ffmpeg', '-v', 'error', '-y',
        '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono:d=1',
        '-f', 'lavfi', '-i', 'aevalsrc=0.1*sin(2*PI*440*t):s=16000:d=2',
        '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono:d=1',
        '-f', 'lavfi', '-i', 'aevalsrc=0.5*sin(2*PI*440*t):s=16000:d=1.5',
        '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono:d=0.5',
        '-filter_complex', '[0:a][1:a][2:a][3:a][4:a]concat=n=5:v=0:a=1[out]',
        '-map', '[out]',
        str(path),
    ]
    subprocess.run(cmd, check=True)
    return path


class TestAudio(unittest.TestCase):
    def test_detect_silences_and_annotate_energy(self):
        from recipe_compressor.audio import annotate_energy, detect_silences

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = _create_synthetic_audio(Path(tmp) / 'fixture.wav')
            silences = detect_silences(wav_path)
            self.assertTrue(
                any(s <= 3.1 and e >= 3.9 for s, e in silences),
                f'Expected 3-4s silence in {silences}',
            )

            segments = [
                {'id': 1, 'start_ms': 1000, 'end_ms': 3000, 'text': '양파를 썰어주세요', 'position_ratio': 0.3333},
                {'id': 2, 'start_ms': 4000, 'end_ms': 5500, 'text': '지금 바로 볶아요!', 'position_ratio': 0.7917},
            ]
            annotated = annotate_energy(wav_path, segments, silences)
            self.assertEqual(len(annotated), 2)
            self.assertEqual(annotated[0]['id'], 1)
            self.assertEqual(annotated[0]['text'], '양파를 썰어주세요')
            self.assertEqual(annotated[0]['energy'], 'normal')
            self.assertEqual(annotated[1]['energy'], 'peak')
            self.assertIsInstance(annotated[0]['rms_db'], float)
            self.assertGreater(annotated[1]['rms_db'], annotated[0]['rms_db'] + 10.0)
            self.assertAlmostEqual(annotated[0]['silence_before_s'], 1.0, delta=0.15)
            self.assertAlmostEqual(annotated[0]['silence_after_s'], 1.0, delta=0.15)
            self.assertAlmostEqual(annotated[1]['silence_before_s'], 1.0, delta=0.15)
            self.assertAlmostEqual(annotated[1]['silence_after_s'], 0.5, delta=0.15)

    def test_annotate_energy_high_tier_and_silent_segment_ignored_in_median(self):
        import subprocess
        from recipe_compressor.audio import annotate_energy, detect_silences

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = Path(tmp) / 'tiers.wav'
            cmd = [
                'ffmpeg', '-v', 'error', '-y',
                '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono:d=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.10*sin(2*PI*440*t):s=16000:d=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.10*sin(2*PI*440*t):s=16000:d=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.10*sin(2*PI*440*t):s=16000:d=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.15*sin(2*PI*440*t):s=16000:d=1',
                '-f', 'lavfi', '-i', 'aevalsrc=0.25*sin(2*PI*440*t):s=16000:d=1',
                '-filter_complex', '[0:a][1:a][2:a][3:a][4:a][5:a]concat=n=6:v=0:a=1[out]',
                '-map', '[out]',
                str(wav_path),
            ]
            subprocess.run(cmd, check=True)
            silences = detect_silences(wav_path)
            segments = [
                {'id': 1, 'start_ms': 0, 'end_ms': 1000, 'text': '(무음)', 'position_ratio': 0.08},
                {'id': 2, 'start_ms': 1000, 'end_ms': 2000, 'text': '보통1', 'position_ratio': 0.25},
                {'id': 3, 'start_ms': 2000, 'end_ms': 3000, 'text': '보통2', 'position_ratio': 0.42},
                {'id': 4, 'start_ms': 3000, 'end_ms': 4000, 'text': '보통3', 'position_ratio': 0.58},
                {'id': 5, 'start_ms': 4000, 'end_ms': 5000, 'text': '강조', 'position_ratio': 0.75},
                {'id': 6, 'start_ms': 5000, 'end_ms': 6000, 'text': '피크', 'position_ratio': 0.92},
            ]
            annotated = annotate_energy(wav_path, segments, silences)
            self.assertEqual([s['energy'] for s in annotated], ['normal', 'normal', 'normal', 'normal', 'high', 'peak'])
            self.assertEqual(annotated[1]['silence_after_s'], 0.0)
            self.assertEqual(annotated[2]['silence_before_s'], 0.0)

    def test_snap_range_trims_dead_silence_and_adds_padding(self):
        from recipe_compressor.audio import snap_range

        start, end = snap_range(0.0, 3.8, silences=[(0.0, 1.0), (3.0, 4.0)], duration_s=6.0)
        self.assertAlmostEqual(start, 0.88, delta=0.02)
        self.assertAlmostEqual(end, 3.12, delta=0.02)

        # Expands into adjacent silence when boundary aligns with silence edge
        s2, e2 = snap_range(1.0, 3.0, silences=[(0.0, 1.0), (3.0, 4.0)], duration_s=6.0)
        self.assertAlmostEqual(s2, 0.88, delta=0.02)
        self.assertAlmostEqual(e2, 3.12, delta=0.02)

        # Preserves mid-speech boundaries and guarantees end > start even inside full silence
        s3, e3 = snap_range(1.5, 2.5, silences=[(0.0, 1.0), (3.0, 4.0)], duration_s=6.0)
        self.assertEqual((s3, e3), (1.5, 2.5))

        s4, e4 = snap_range(0.2, 0.8, silences=[(0.0, 1.0)], duration_s=6.0)
        self.assertGreater(e4, s4)
        self.assertGreaterEqual(s4, 0.0)
        self.assertLessEqual(e4, 6.0)

    def test_download_light_audio_reuses_valid_and_downloads_when_missing(self):
        from recipe_compressor.audio import download_light_audio

        with tempfile.TemporaryDirectory() as tmp:
            audio_dir = Path(tmp) / 'audio'
            audio_dir.mkdir()
            existing = _create_synthetic_audio(audio_dir / 'audio.wav')

            with patch('recipe_compressor.audio.yt_dlp.YoutubeDL') as ydl_cls:
                reused = download_light_audio('https://www.youtube.com/watch?v=dQw4w9WgXcQ', audio_dir, lambda _p: None)
            self.assertEqual(reused, existing)
            ydl_cls.assert_not_called()

        with tempfile.TemporaryDirectory() as tmp:
            audio_dir = Path(tmp) / 'audio'
            progress_calls = []
            captured_opts = {}

            class FakeYDL:
                def __init__(self, opts):
                    captured_opts.update(opts)

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def extract_info(self, _url, download=True):
                    self.assert_download = download
                    for hook in captured_opts.get('progress_hooks', []):
                        hook({'_percent_str': ' 50.0% '})
                    _create_synthetic_audio(audio_dir / 'audio.m4a')
                    return {}

            with patch('recipe_compressor.audio.yt_dlp.YoutubeDL', FakeYDL):
                downloaded = download_light_audio(
                    'https://youtu.be/dQw4w9WgXcQ',
                    audio_dir,
                    progress_calls.append,
                )

            self.assertEqual(downloaded.name, 'audio.m4a')
            self.assertEqual(captured_opts['format'], 'bestaudio[ext=m4a]/bestaudio')
            self.assertEqual(progress_calls, ['50.0%'])


def _make_segments(count: int, step_ms: int = 4000, energies: dict[int, str] | None = None) -> list[dict]:
    total_ms = count * step_ms
    energies = energies or {}
    segments = []
    for idx in range(1, count + 1):
        start_ms = (idx - 1) * step_ms
        end_ms = idx * step_ms
        seg = {
            'id': idx,
            'start_ms': start_ms,
            'end_ms': end_ms,
            'text': f'조리 단계 {idx} 설명입니다.',
            'position_ratio': round(((start_ms + end_ms) / 2.0) / total_ms, 4),
            'rms_db': -18.0,
            'silence_before_s': 0.2,
            'silence_after_s': 0.2,
        }
        if idx in energies:
            seg['energy'] = energies[idx]
        elif idx != 1:
            seg['energy'] = 'normal'
        # Intentionally omit 'energy' on idx == 1 when not specified to verify default 'normal'
        segments.append(seg)
    return segments


class TestAnalysis(unittest.TestCase):
    def test_analyze_video_extracts_hooks_recipes_and_caches(self):
        from recipe_compressor.analysis import (
            HOOK_KINDS,
            RECIPE_KINDS,
            RECIPE_MAX_SECONDS,
            VERSION,
            analyze_video,
        )

        self.assertEqual(VERSION, 1)
        self.assertEqual(HOOK_KINDS, ('tasting_reaction', 'emotion_curiosity', 'promise_recommendation'))
        self.assertEqual(RECIPE_KINDS, ('ingredient', 'prep', 'cook', 'heat_time', 'tip', 'finish'))
        self.assertEqual(RECIPE_MAX_SECONDS, 180.0)

        segments = _make_segments(8, step_ms=3000, energies={2: 'peak', 5: 'high'})
        settings = {'backend': 'test', 'model': 'test-model'}
        llm_calls = []

        def fake_llm(system, prompt, schema, backend, model):
            llm_calls.append((system, prompt, schema, backend, model))
            return {
                'hooks': [
                    # Lower score, disjoint
                    {'start_id': 5, 'end_id': 6, 'kind': 'promise_recommendation', 'score': 78, 'reason': '강한 추천 멘트'},
                    # Higher score
                    {'start_id': 2, 'end_id': 3, 'kind': 'tasting_reaction', 'score': 95, 'reason': '시식 감탄'},
                    # Overlapping with (2, 3) and lower score -> should be deduplicated
                    {'start_id': 3, 'end_id': 4, 'kind': 'emotion_curiosity', 'score': 82, 'reason': '중복 구간'},
                ],
                'recipes': [
                    # Intentionally out of chronological order
                    {'start_id': 7, 'end_id': 8, 'kind': 'finish', 'priority': 'helpful'},
                    {'start_id': 1, 'end_id': 1, 'kind': 'ingredient', 'priority': 'essential'},
                    {'start_id': 4, 'end_id': 5, 'kind': 'cook', 'priority': 'essential'},
                ],
                '_usage': {'input_tokens': 120, 'output_tokens': 45},
            }

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / 'cache'
            notifications = []
            res1 = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=cache_dir,
                llm=fake_llm,
                notify=lambda msg, usage: notifications.append((msg, dict(usage))),
            )

            self.assertEqual(len(llm_calls), 1)
            system_prompt, user_prompt, _schema, backend, model = llm_calls[0]
            self.assertEqual(backend, 'test')
            self.assertEqual(model, 'test-model')
            self.assertIn('도구', system_prompt)
            self.assertIn('무시', system_prompt)
            payload = json.loads(user_prompt)
            first_seg = payload['segments'][0]
            for key in ('id', 'start_s', 'end_s', 'dur_s', 'pos', 'energy', 'text'):
                self.assertIn(key, first_seg)
            self.assertEqual(first_seg['energy'], 'normal')

            # Hooks sorted by score desc, overlapping duplicate removed, energy derived from segments
            self.assertEqual([(h['start_id'], h['end_id'], h['score'], h['energy']) for h in res1['hooks']], [
                (2, 3, 95, 'peak'),
                (5, 6, 78, 'high'),
            ])
            # Recipes sorted chronologically with recovered_from_reference=False
            self.assertEqual([(r['start_id'], r['end_id'], r['kind'], r['priority'], r['recovered_from_reference']) for r in res1['recipes']], [
                (1, 1, 'ingredient', 'essential', False),
                (4, 5, 'cook', 'essential', False),
                (7, 8, 'finish', 'helpful', False),
            ])
            self.assertEqual(res1['missing_items'], [])
            self.assertEqual(res1['usage']['calls'], 1)
            self.assertEqual(res1['usage']['cache_hits'], 0)
            self.assertEqual(res1['usage']['input_tokens'], 120)
            self.assertEqual(res1['usage']['output_tokens'], 45)
            self.assertTrue(res1['usage']['tokens_available'])
            self.assertTrue(notifications)

            # Second call hits disk cache with zero LLM calls
            res2 = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=cache_dir,
                llm=fake_llm,
                notify=lambda _msg, _usage: None,
            )
            self.assertEqual(len(llm_calls), 1)
            self.assertEqual(res2['hooks'], res1['hooks'])
            self.assertEqual(res2['recipes'], res1['recipes'])
            self.assertEqual(res2['usage']['calls'], 0)
            self.assertGreater(res2['usage']['cache_hits'], 0)

    def test_recipe_compression_enforces_180s_budget(self):
        from recipe_compressor.analysis import RECIPE_MAX_SECONDS, analyze_video

        # 60 segments totaling 260s: 40 segments of 4s (160s) + 20 segments of 5s (100s) = 260s
        segments = []
        cursor_ms = 0
        for idx in range(1, 61):
            dur_ms = 4000 if idx <= 40 else 5000
            segments.append({
                'id': idx,
                'start_ms': cursor_ms,
                'end_ms': cursor_ms + dur_ms,
                'text': f'레시피 단계 {idx}',
                'position_ratio': round((cursor_ms + dur_ms / 2.0) / 260000.0, 4),
                'energy': 'normal',
                'rms_db': -20.0,
                'silence_before_s': 0.1,
                'silence_after_s': 0.1,
            })
            cursor_ms += dur_ms
        self.assertEqual(cursor_ms, 260000)

        # Initial selection = 220s:
        # 30 essential segments of 4s (ids 1..30) = 120s
        # 20 helpful segments of 5s (ids 41..60) = 100s -> total 220s
        initial_recipes = [
            {'start_id': i, 'end_id': i, 'kind': 'cook' if i % 2 else 'ingredient', 'priority': 'essential'}
            for i in range(1, 31)
        ] + [
            {'start_id': i, 'end_id': i, 'kind': 'tip', 'priority': 'helpful'}
            for i in range(41, 61)
        ]
        seg_by_id = {s['id']: s for s in segments}

        def total_seconds(recipes):
            return sum((seg_by_id[r['end_id']]['end_ms'] - seg_by_id[r['start_id']]['start_ms']) / 1000.0 for r in recipes)

        self.assertAlmostEqual(total_seconds(initial_recipes), 220.0)

        settings = {'backend': 'test', 'model': 'test-model'}
        with tempfile.TemporaryDirectory() as tmp:
            res = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=Path(tmp) / 'cache',
                llm=lambda *_args: {'hooks': [], 'recipes': initial_recipes},
                notify=lambda _m, _u: None,
            )
            recipes = res['recipes']
            self.assertLessEqual(total_seconds(recipes), RECIPE_MAX_SECONDS)
            # Chronological order preserved
            starts = [r['start_id'] for r in recipes]
            self.assertEqual(starts, sorted(starts))
            # All 30 essential steps retained
            essential_ids = {r['start_id'] for r in recipes if r['priority'] == 'essential'}
            self.assertEqual(essential_ids, set(range(1, 31)))

        # Also verify Stage 2 (2nd-pass LLM) + Stage 3 (deterministic fallback) when essentials alone > 180s
        all_essential = [
            {'start_id': i, 'end_id': i, 'kind': 'cook', 'priority': 'essential'}
            for i in range(1, 56)  # 40*4 + 15*5 = 235s > 180s
        ]
        call_count = {'n': 0}

        def over_budget_llm(_system, _prompt, schema, _backend, _model):
            call_count['n'] += 1
            if 'hooks' in schema['properties']:
                return {'hooks': [], 'recipes': all_essential}
            # 2nd-pass LLM still returns 200s (ids 1..48 = 160 + 40 = 200s) -> deterministic fallback must trim to <= 180s
            return {'selected': [{'start_id': i, 'end_id': i} for i in range(1, 49)]}

        with tempfile.TemporaryDirectory() as tmp:
            res2 = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=Path(tmp) / 'cache',
                llm=over_budget_llm,
                notify=lambda _m, _u: None,
            )
            self.assertEqual(call_count['n'], 2)
            self.assertLessEqual(total_seconds(res2['recipes']), RECIPE_MAX_SECONDS)
            self.assertGreater(total_seconds(res2['recipes']), 0.0)
            self.assertEqual([r['start_id'] for r in res2['recipes']], sorted(r['start_id'] for r in res2['recipes']))

    def test_reference_coverage_recovers_missing_step_and_flags_unspoken_item(self):
        from recipe_compressor.analysis import RECIPE_MAX_SECONDS, analyze_video, check_reference_coverage

        segments = _make_segments(6, step_ms=4000)
        segments[2]['text'] = '간장 두 큰술을 넣어주세요.'
        recipes = [
            {'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential', 'recovered_from_reference': False},
            {'start_id': 5, 'end_id': 5, 'kind': 'finish', 'priority': 'helpful', 'recovered_from_reference': False},
        ]
        settings = {'backend': 'test', 'model': 'test-model'}

        def coverage_llm(_system, _prompt, _schema, _backend, _model):
            return {
                'recovered': [{'start_id': 3, 'end_id': 3, 'kind': 'ingredient'}],
                'missing_items': [{'item': '식초 3T', 'reason': '원본 자막에서 언급되지 않음'}],
                '_usage': {'input_tokens': 80, 'output_tokens': 30},
            }

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / 'cache'
            updated, missing, usage = check_reference_coverage(
                segments,
                recipes,
                reference_text='간장 2T, 식초 3T',
                settings=settings,
                cache_dir=cache_dir,
                llm=coverage_llm,
                notify=lambda _m, _u: None,
            )
            self.assertEqual([r['start_id'] for r in updated], [1, 3, 5])
            recovered_item = next(r for r in updated if r['start_id'] == 3)
            self.assertTrue(recovered_item['recovered_from_reference'])
            self.assertEqual(recovered_item['kind'], 'ingredient')
            self.assertEqual([m['item'] for m in missing], ['식초 3T'])
            self.assertEqual(usage['calls'], 1)

            # Empty reference text skips LLM completely
            called = {'flag': False}
            unchanged, empty_missing, zero_usage = check_reference_coverage(
                segments,
                recipes,
                reference_text='   ',
                settings=settings,
                cache_dir=cache_dir,
                llm=lambda *_a: called.__setitem__('flag', True),
                notify=lambda _m, _u: None,
            )
            self.assertFalse(called['flag'])
            self.assertEqual(unchanged, recipes)
            self.assertEqual(empty_missing, [])
            self.assertEqual(zero_usage['calls'], 0)

            # Invalid / invented cue IDs from coverage LLM must raise ValueError
            with self.assertRaises(ValueError):
                check_reference_coverage(
                    segments,
                    recipes,
                    reference_text='설탕 1T',
                    settings=settings,
                    cache_dir=cache_dir,
                    llm=lambda *_a: {'recovered': [{'start_id': 999, 'end_id': 999, 'kind': 'ingredient'}], 'missing_items': []},
                    notify=lambda _m, _u: None,
                )

            # Invalid / out-of-order cue IDs from extraction LLM must raise ValueError
            with self.assertRaises(ValueError):
                analyze_video(
                    segments,
                    settings,
                    reference_text='',
                    cache_dir=cache_dir,
                    llm=lambda *_a: {
                        'hooks': [{'start_id': 4, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 90, 'reason': '역순'}],
                        'recipes': [],
                    },
                    notify=lambda _m, _u: None,
                )

        # Recovered step respects 180s budget by dropping lowest-priority helpful step when full
        full_segments = _make_segments(46, step_ms=4000)  # 46 * 4s = 184s
        full_recipes = [
            {'start_id': i, 'end_id': i, 'kind': 'cook', 'priority': 'essential', 'recovered_from_reference': False}
            for i in range(1, 41)  # 160s essential
        ] + [
            {'start_id': i, 'end_id': i, 'kind': 'tip', 'priority': 'helpful', 'recovered_from_reference': False}
            for i in range(41, 46)  # 20s helpful -> total 180s
        ]
        seg_by_id = {s['id']: s for s in full_segments}
        with tempfile.TemporaryDirectory() as tmp:
            updated_full, _missing, _u = check_reference_coverage(
                full_segments,
                full_recipes,
                reference_text='마무리 참기름 1T',
                settings=settings,
                cache_dir=Path(tmp) / 'cache',
                llm=lambda *_a: {'recovered': [{'start_id': 46, 'end_id': 46, 'kind': 'finish'}], 'missing_items': []},
                notify=lambda _m, _u: None,
            )
            total_s = sum((seg_by_id[r['end_id']]['end_ms'] - seg_by_id[r['start_id']]['start_ms']) / 1000.0 for r in updated_full)
            self.assertLessEqual(total_s, RECIPE_MAX_SECONDS)
            self.assertTrue(any(r['start_id'] == 46 and r['recovered_from_reference'] for r in updated_full))

    def test_analyze_video_caps_hooks_at_10_retries_once_and_respects_cancel(self):
        from recipe_compressor.analysis import analyze_video

        segments = _make_segments(15, step_ms=3000)
        settings = {'backend': 'test', 'model': 'test-model'}
        attempts = {'n': 0}

        def flaky_llm(*_args):
            attempts['n'] += 1
            if attempts['n'] == 1:
                raise RuntimeError('temporary failure')
            return {
                'hooks': [
                    {'start_id': i, 'end_id': i, 'kind': 'tasting_reaction', 'score': 50 + i, 'reason': f'후킹 {i}'}
                    for i in range(1, 14)
                ],
                'recipes': [],
            }

        with tempfile.TemporaryDirectory() as tmp:
            res = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=Path(tmp) / 'cache',
                llm=flaky_llm,
                notify=lambda _m, _u: None,
            )
            self.assertEqual(attempts['n'], 2)
            self.assertEqual(len(res['hooks']), 10)
            self.assertEqual([h['score'] for h in res['hooks']], sorted((h['score'] for h in res['hooks']), reverse=True))

            with self.assertRaises(InterruptedError):
                analyze_video(
                    segments,
                    settings,
                    reference_text='',
                    cache_dir=Path(tmp) / 'cache',
                    llm=flaky_llm,
                    notify=lambda _m, _u: None,
                    cancelled=lambda: True,
                )

    def test_analyze_video_with_reference_caches_end_to_end_and_resolves_overlaps(self):
        from recipe_compressor.analysis import analyze_video

        segments = _make_segments(6, step_ms=3000)
        settings = {'backend': 'test', 'model': 'test-model'}
        calls = []

        def combined_llm(_system, _prompt, schema, _backend, _model):
            calls.append(tuple(sorted(schema['properties'].keys())))
            if 'hooks' in schema['properties']:
                return {
                    'hooks': [],
                    'recipes': [
                        {'start_id': 1, 'end_id': 5, 'kind': 'cook', 'priority': 'helpful'},
                        {'start_id': 1, 'end_id': 2, 'kind': 'prep', 'priority': 'essential'},
                        {'start_id': 2, 'end_id': 4, 'kind': 'ingredient', 'priority': 'essential'},
                    ],
                }
            return {
                'recovered': [{'start_id': 6, 'end_id': 6, 'kind': 'finish'}],
                'missing_items': [{'item': '후추 약간', 'reason': '영상 자막에 언급 없음'}],
            }

        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp) / 'cache'
            res1 = analyze_video(
                segments,
                settings,
                reference_text='참기름 1T, 후추 약간',
                cache_dir=cache_dir,
                llm=combined_llm,
                notify=lambda _m, _u: None,
            )
            self.assertEqual(len(calls), 2)
            # Strictly non-overlapping, chronological, essential preserved over helpful
            self.assertEqual(
                [(r['start_id'], r['end_id'], r['priority'], r['recovered_from_reference']) for r in res1['recipes']],
                [
                    (1, 2, 'essential', False),
                    (3, 4, 'essential', False),
                    (5, 5, 'helpful', False),
                    (6, 6, 'essential', True),
                ],
            )
            self.assertEqual(res1['missing_items'][0]['item'], '후추 약간')
            self.assertEqual(res1['usage']['calls'], 2)
            self.assertEqual(res1['usage']['cache_hits'], 0)

            res2 = analyze_video(
                segments,
                settings,
                reference_text='참기름 1T, 후추 약간',
                cache_dir=cache_dir,
                llm=combined_llm,
                notify=lambda _m, _u: None,
            )
            self.assertEqual(len(calls), 2)
            self.assertEqual(res2['recipes'], res1['recipes'])
            self.assertEqual(res2['missing_items'], res1['missing_items'])
            self.assertEqual(res2['usage']['calls'], 0)
            self.assertEqual(res2['usage']['cache_hits'], 2)


class TestExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess

        cls._temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temp.name)
        cls.source_video = cls.root / 'source_16x9.mp4'
        cmd = [
            'ffmpeg', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=10',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=44100:duration=10',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac',
            str(cls.source_video),
        ]
        subprocess.run(cmd, check=True)

    @classmethod
    def tearDownClass(cls):
        cls._temp.cleanup()

    def test_export_clips_and_capcut_with_2s_gap(self):
        import re
        import zipfile
        from auto_edit.capcut import pycapcut, read_draft
        from recipe_compressor.export import (
            HOOK_RECIPE_GAP_US,
            build_capcut_draft,
            export_clips,
        )

        self.assertEqual(HOOK_RECIPE_GAP_US, 2_000_000)

        hooks = [
            {'start': 0.0, 'end': 2.0, 'reason': '첫 입 감탄', 'text': '이거 진짜 맛있어요'},
            {'start': 3.0, 'end': 5.0, 'reason': '핵심 비법 예고', 'text': '양배추 식감이 살아나요'},
        ]
        recipes = [
            {'start': 6.0, 'end': 7.5, 'kind': 'prep', 'text': '양배추 얇게 채 썰기'},
            {'start': 8.0, 'end': 9.5, 'kind': 'cook', 'text': '강불에 빠르게 볶기'},
        ]
        notifications = []

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            out_dir = tmp_path / 'exports'
            exported = export_clips(
                self.source_video,
                hooks,
                recipes,
                out_dir,
                notify=notifications.append,
            )

            self.assertEqual(len(exported['clips']), 4)
            self.assertTrue(exported['manifest_path'].is_file())
            self.assertTrue(exported['zip_path'].is_file())
            self.assertTrue(notifications)

            expected_groups = ['hook', 'hook', 'recipe', 'recipe']
            for idx, (clip_info, expected_group) in enumerate(zip(exported['clips'], expected_groups), start=1):
                clip_path = Path(clip_info['path'])
                self.assertTrue(clip_path.is_file(), f'Missing exported clip: {clip_path}')
                self.assertEqual(clip_path.parent, out_dir / 'clips')
                self.assertRegex(
                    clip_path.name,
                    rf'^{idx:02d}_{expected_group}_\d{{4}}_.+\.mp4$',
                )

            manifest = json.loads(exported['manifest_path'].read_text(encoding='utf-8'))
            self.assertEqual(len(manifest['clips']), 4)

            with zipfile.ZipFile(exported['zip_path'], 'r') as zf:
                names = set(zf.namelist())
                self.assertIn('manifest.json', names)
                mp4_names = [n for n in names if n.endswith('.mp4')]
                self.assertEqual(len(mp4_names), 4)
                for clip_info in exported['clips']:
                    fname = Path(clip_info['path']).name
                    self.assertTrue(any(n.endswith(fname) for n in mp4_names))

            draft_root = tmp_path / 'capcut_work'
            draft_res = build_capcut_draft(
                self.source_video,
                exported['clips'],
                hooks,
                recipes,
                project_name='이연복 양배추덮밥',
                draft_root=draft_root,
            )

            self.assertEqual(draft_res['strategy'], 'source_ref')
            self.assertEqual(draft_res['project_name'], '이연복 양배추덮밥')
            self.assertEqual(draft_res['duration_us'], 9_000_000)

            draft_dir = Path(draft_res['draft_dir'])
            data = read_draft(draft_dir / 'draft_content.json')
            self.assertEqual(data['canvas_config']['width'], 1280)
            self.assertEqual(data['canvas_config']['height'], 720)
            self.assertEqual(data['duration'], 9_000_000)
            self.assertEqual(data['id'], draft_res['draft_id'])

            video_tracks = [t for t in data['tracks'] if t.get('type') == 'video']
            self.assertEqual(len(video_tracks), 1)
            segments = video_tracks[0]['segments']
            self.assertEqual(len(segments), 4)

            seg1_end = segments[1]['target_timerange']['start'] + segments[1]['target_timerange']['duration']
            seg2_start = segments[2]['target_timerange']['start']
            self.assertEqual(seg1_end, 4_000_000)
            self.assertEqual(seg2_start, 6_000_000)
            self.assertEqual(seg2_start - seg1_end, HOOK_RECIPE_GAP_US)

            meta = json.loads((draft_dir / 'draft_meta_info.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['draft_name'], '이연복 양배추덮밥')
            self.assertEqual(meta['draft_id'], draft_res['draft_id'])

            loaded = pycapcut().ScriptFile.load_template(str(draft_dir / 'draft_content.json'))
            self.assertEqual(loaded.duration, 9_000_000)

    def test_capcut_single_group_has_no_blank_gap_and_resubmit_mints_new_id(self):
        from auto_edit.capcut import read_draft
        from recipe_compressor.export import build_capcut_draft, sanitize_name

        self.assertEqual(sanitize_name('  /\\:*?"<>|  '), '레시피 압축')
        self.assertEqual(sanitize_name('이연복: 양배추/덮밥?'), '이연복 양배추덮밥')

        recipes_only = [
            {'start': 6.0, 'end': 7.5, 'kind': 'prep', 'text': '양배추 채 썰기'},
            {'start': 8.0, 'end': 9.5, 'kind': 'cook', 'text': '강불 볶기'},
        ]

        with tempfile.TemporaryDirectory() as tmp:
            draft_root = Path(tmp) / 'capcut_work'
            res1 = build_capcut_draft(
                self.source_video,
                [],
                hooks=[],
                recipes=recipes_only,
                project_name='레시피만 내보내기',
                draft_root=draft_root,
            )
            data1 = read_draft(Path(res1['draft_dir']) / 'draft_content.json')
            segs1 = data1['tracks'][0]['segments']
            self.assertEqual(len(segs1), 2)
            self.assertEqual(segs1[0]['target_timerange'], {'start': 0, 'duration': 1_500_000})
            self.assertEqual(segs1[1]['target_timerange'], {'start': 1_500_000, 'duration': 1_500_000})
            self.assertEqual(data1['duration'], 3_000_000)

            res2 = build_capcut_draft(
                self.source_video,
                [],
                hooks=[],
                recipes=recipes_only,
                project_name='레시피만 내보내기',
                draft_root=draft_root,
            )
            self.assertNotEqual(res2['draft_id'], res1['draft_id'])
            meta2 = json.loads((Path(res2['draft_dir']) / 'draft_meta_info.json').read_text(encoding='utf-8'))
            self.assertEqual(meta2['draft_id'], res2['draft_id'])

    def test_capcut_falls_back_to_cut_clips_when_source_ref_fails(self):
        from auto_edit.capcut import read_draft, save_result as real_save_result
        from recipe_compressor.export import build_capcut_draft, export_clips

        hooks = [{'start': 0.0, 'end': 2.0, 'reason': '오프닝', 'text': '시식 후기'}]
        recipes = [{'start': 6.0, 'end': 7.5, 'kind': 'cook', 'text': '볶기'}]

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            exported = export_clips(
                self.source_video,
                hooks,
                recipes,
                tmp_path / 'exports',
                notify=lambda _m: None,
            )

            attempts = {'n': 0}

            def flaky_save(directory, data, name):
                attempts['n'] += 1
                if attempts['n'] == 1:
                    raise RuntimeError('template validation failed for source_ref')
                return real_save_result(directory, data, name)

            with patch('recipe_compressor.export.save_result', side_effect=flaky_save):
                res = build_capcut_draft(
                    self.source_video,
                    exported['clips'],
                    hooks,
                    recipes,
                    project_name='폴백 테스트',
                    draft_root=tmp_path / 'capcut_work',
                )

            self.assertEqual(attempts['n'], 2)
            self.assertEqual(res['strategy'], 'cut_clips')
            data = read_draft(Path(res['draft_dir']) / 'draft_content.json')
            segs = data['tracks'][0]['segments']
            self.assertEqual(len(segs), 2)
            seg0_end = segs[0]['target_timerange']['start'] + segs[0]['target_timerange']['duration']
            self.assertEqual(segs[1]['target_timerange']['start'] - seg0_end, 2_000_000)
            material_paths = {Path(m['path']).name for m in data['materials']['videos']}
            expected_paths = {Path(c['path']).name for c in exported['clips']}
            self.assertEqual(material_paths, expected_paths)



