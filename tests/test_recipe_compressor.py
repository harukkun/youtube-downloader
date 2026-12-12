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
