import json
import os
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
        from recipe_compressor.audio import annotate_energy, detect_silences, probe_audio_duration

        with tempfile.TemporaryDirectory() as tmp:
            wav_path = _create_synthetic_audio(Path(tmp) / 'fixture.wav')
            self.assertAlmostEqual(probe_audio_duration(wav_path), 6.0, delta=0.1)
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
            self.assertTrue(captured_opts.get('no_color'))
            self.assertEqual(progress_calls, ['50.0%'])

    def test_download_retries_403_with_backoff_and_strips_ansi(self):
        from hooks.media import DOWNLOAD_RETRY_DELAYS, download, is_http_403_error, strip_ansi
        from recipe_compressor.audio import download_light_audio

        ansi_403 = '\x1b[0;31mERROR:\x1b[0m unable to download video data: HTTP Error 403: Forbidden'
        self.assertEqual(strip_ansi(ansi_403), 'ERROR: unable to download video data: HTTP Error 403: Forbidden')
        self.assertTrue(is_http_403_error(RuntimeError(ansi_403)))
        self.assertFalse(is_http_403_error(RuntimeError('HTTP Error 404: Not Found')))

        with tempfile.TemporaryDirectory() as tmp:
            audio_dir = Path(tmp) / 'audio'
            attempts = {'n': 0}
            progress_calls = []
            sleep_calls = []

            class FlakyAudioYDL:
                def __init__(self, opts):
                    self.opts = opts

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def extract_info(self, _url, download=True):
                    attempts['n'] += 1
                    if attempts['n'] < 3:
                        raise RuntimeError(ansi_403)
                    _create_synthetic_audio(audio_dir / 'audio.m4a')
                    return {}

            with (
                patch('recipe_compressor.audio.yt_dlp.YoutubeDL', FlakyAudioYDL),
                patch('recipe_compressor.audio.time.sleep', side_effect=sleep_calls.append),
            ):
                result = download_light_audio(
                    'https://www.youtube.com/watch?v=dQw4w9WgXcQ',
                    audio_dir,
                    progress_calls.append,
                )

            self.assertEqual(result.name, 'audio.m4a')
            self.assertEqual(attempts['n'], 3)
            self.assertEqual(sleep_calls, list(DOWNLOAD_RETRY_DELAYS))
            self.assertEqual(progress_calls, ['403 재시도 대기 (1/2)...', '403 재시도 대기 (2/2)...'])

        with tempfile.TemporaryDirectory() as tmp:
            source_dir = Path(tmp) / 'source'
            sleep_calls = []
            media_opts = {}

            class Always403YDL:
                def __init__(self, opts):
                    media_opts.update(opts)

                def __enter__(self):
                    return self

                def __exit__(self, exc_type, exc, tb):
                    return False

                def extract_info(self, _url, download=True):
                    raise RuntimeError(ansi_403)

            with (
                patch('hooks.media.yt_dlp.YoutubeDL', Always403YDL),
                patch('hooks.media.time.sleep', side_effect=sleep_calls.append),
            ):
                with self.assertRaises(ValueError) as ctx:
                    download('https://www.youtube.com/watch?v=dQw4w9WgXcQ', source_dir, lambda _p: None)

            self.assertTrue(media_opts.get('no_color'))
            self.assertEqual(sleep_calls, list(DOWNLOAD_RETRY_DELAYS))
            self.assertNotIn('\x1b[', str(ctx.exception))
            self.assertIn('HTTP Error 403: Forbidden', str(ctx.exception))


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

        self.assertEqual(VERSION, 2)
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

        # 2nd-pass LLM merging two adjacent candidates into one contiguous range succeeds,
        # while selecting a segment outside candidates still raises ValueError
        from recipe_compressor.analysis import _validate_budget

        id_to_idx = {s['id']: i for i, s in enumerate(segments)}
        cands = [
            {'start_id': 1, 'end_id': 2, 'kind': 'prep', 'priority': 'essential', 'recovered_from_reference': False},
            {'start_id': 3, 'end_id': 4, 'kind': 'cook', 'priority': 'essential', 'recovered_from_reference': False},
        ]
        merged_valid = _validate_budget({'selected': [{'start_id': 1, 'end_id': 4}]}, cands, id_to_idx)
        self.assertEqual([(r['start_id'], r['end_id'], r['kind']) for r in merged_valid], [(1, 2, 'prep'), (3, 4, 'cook')])
        with self.assertRaises(ValueError):
            _validate_budget({'selected': [{'start_id': 1, 'end_id': 5}]}, cands, id_to_idx)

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

            # Slightly-over-8s multi-segment hook is trimmed to <= 8s rather than discarded
            res_trim = analyze_video(
                segments,
                settings,
                reference_text='',
                cache_dir=Path(tmp) / 'cache_trim',
                llm=lambda *_a: {
                    'hooks': [
                        {'start_id': 1, 'end_id': 3, 'kind': 'tasting_reaction', 'score': 92, 'reason': '긴 시식 구간'},
                    ],
                    'recipes': [],
                },
                notify=lambda _m, _u: None,
            )
            self.assertEqual(len(res_trim['hooks']), 1)
            self.assertEqual((res_trim['hooks'][0]['start_id'], res_trim['hooks'][0]['end_id']), (1, 2))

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


def _create_fake_capcut_template(
    drafts_root: Path,
    name: str = '알쿡_템플릿_v5',
    duration_us: int = 75_033_333,
) -> Path:
    """Create an isolated 9:16 CapCut 9.x template project fixture mirroring 알쿡_템플릿_v5."""
    tpl_dir = drafts_root / name
    old_tid = 'FDD8BBFF-D4D0-417C-9E4B-6F70B5C46AE1'
    old_draft_id = '82D5F142-D2EC-42DC-BB62-318376985E05'
    tl_dir = tpl_dir / 'Timelines' / old_tid
    patch_dir = tl_dir / 'attachment' / 'patch'
    media_dir = tpl_dir / 'materials' / 'video'
    patch_dir.mkdir(parents=True, exist_ok=True)
    media_dir.mkdir(parents=True, exist_ok=True)
    (media_dir / 'top_v5.png').write_bytes(b'png-fixture')

    content = {
        'id': old_tid,
        'name': '',
        'duration': duration_us,
        'fps': 30.0,
        'canvas_config': {'ratio': '9:16', 'width': 1080, 'height': 1920, 'background': None},
        'tracks': [
            {
                'id': 'TRACK-MAIN-0001',
                'type': 'video',
                'segments': [],
                'flag': 0,
                'attribute': 0,
                'name': '',
                'is_default_name': True,
            },
            {
                'id': 'TRACK-OVERLAY-0002',
                'type': 'video',
                'segments': [
                    {
                        'id': 'SEG-OVERLAY-TOP',
                        'material_id': 'MAT-OVERLAY-TOP',
                        'target_timerange': {'start': 0, 'duration': min(11_466_666, duration_us)},
                        'source_timerange': {'start': 0, 'duration': min(11_466_666, duration_us)},
                        'render_index': 4,
                        'track_render_index': 1,
                    },
                ],
                'flag': 2,
                'attribute': 0,
                'name': '',
                'is_default_name': True,
            },
            {
                'id': 'TRACK-TEXT-0003',
                'type': 'text',
                'segments': [
                    {
                        'id': 'SEG-TEXT-SRC',
                        'material_id': 'MAT-TEXT-SRC',
                        'target_timerange': {'start': 0, 'duration': duration_us},
                        'source_timerange': None,
                        'render_index': 14000,
                        'track_render_index': 2,
                    },
                ],
                'flag': 0,
                'attribute': 0,
                'name': '',
                'is_default_name': True,
            },
        ],
        'materials': {
            'videos': [
                {
                    'id': 'MAT-OVERLAY-TOP',
                    'type': 'photo',
                    'path': '##_draftpath_placeholder_0E685133-18CE-45ED-8CB8-2904A212EC80_##/materials/video/top_v5.png',
                    'material_name': 'top_v5.png',
                    'duration': 10_800_000_000,
                    'width': 1080,
                    'height': 475,
                },
            ],
            'texts': [
                {
                    'id': 'MAT-TEXT-SRC',
                    'type': 'text',
                    'content': json.dumps({'text': '출처: 테스트'}),
                },
            ],
        },
        'keyframes': {},
    }
    raw_content = json.dumps(content, ensure_ascii=False)
    for rel in ('draft_content.json', 'draft_content.json.bak', 'template-2.tmp'):
        (tpl_dir / rel).write_text(raw_content, encoding='utf-8')
    for rel in (
        'draft_content.json',
        'draft_content.json.bak',
        'template-2.tmp',
        'draft_info.json',
        'draft_info.json.bak',
        'template.json',
        'template.json.bak',
    ):
        (tl_dir / rel).write_text(raw_content, encoding='utf-8')
    (patch_dir / 'mini_draft.json').write_text(
        json.dumps({'mini_draft_data': {'draft': {'id': old_tid}}}),
        encoding='utf-8',
    )
    project_json = json.dumps({
        'id': 'PROJ-OLD-ID',
        'main_timeline_id': old_tid,
        'timelines': [{'id': old_tid, 'is_marked_delete': False, 'name': '타임라인 01'}],
    })
    (tpl_dir / 'Timelines' / 'project.json').write_text(project_json, encoding='utf-8')
    (tpl_dir / 'Timelines' / 'project.json.bak').write_text(project_json, encoding='utf-8')
    (tpl_dir / 'timeline_layout.json').write_text(
        json.dumps({'dockItems': [{'dockIndex': 0, 'ratio': 1, 'timelineIds': [old_tid], 'timelineNames': ['타임라인 01']}]}),
        encoding='utf-8',
    )
    (tpl_dir / 'draft_biz_config.json').write_text(
        json.dumps({'timeline_settings': {old_tid: {'linkage_enabled': False}}}),
        encoding='utf-8',
    )
    (tpl_dir / 'draft_meta_info.json').write_text(
        json.dumps({
            'draft_id': old_draft_id,
            'draft_name': name,
            'draft_fold_path': str(tpl_dir),
            'draft_root_path': str(drafts_root),
            'tm_duration': duration_us,
            'cloud_draft_cover': True,
            'cloud_draft_sync': True,
            'cloud_package_completed_time': '2026-11-29T10:40:46Z',
            'draft_cloud_last_action_download': True,
            'draft_is_cloud_temp_draft': True,
            'tm_draft_cloud_completed': '1795948845000',
            'tm_draft_cloud_entry_id': 123456,
            'tm_draft_cloud_modified': 1795948831147900,
            'tm_draft_cloud_parent_entry_id': 1,
            'tm_draft_cloud_space_id': 987654,
            'tm_draft_cloud_user_id': 111222,
        }, ensure_ascii=False),
        encoding='utf-8',
    )
    (tpl_dir / '.locked').write_text('', encoding='utf-8')
    return tpl_dir


class TestExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess

        cls._temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temp.name)
        cls.source_video = cls.root / 'source_16x9.mp4'
        cls.drafts_root = cls.root / 'capcut_drafts'
        cls.template_dir = _create_fake_capcut_template(cls.drafts_root)
        cls.short_template_dir = _create_fake_capcut_template(
            cls.drafts_root,
            name='짧은_템플릿',
            duration_us=5_000_000,
        )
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
            self.assertFalse(exported['include_source'])
            self.assertIsNone(exported['source_path'])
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
                template_dir=self.template_dir,
            )

            self.assertEqual(draft_res['strategy'], 'source_ref')
            self.assertEqual(draft_res['project_name'], '이연복 양배추덮밥')
            self.assertEqual(draft_res['duration_us'], 75_033_333)

            draft_dir = Path(draft_res['draft_dir'])
            data = read_draft(draft_dir / 'draft_content.json')
            self.assertEqual(data['canvas_config']['ratio'], '9:16')
            self.assertEqual(data['canvas_config']['width'], 1080)
            self.assertEqual(data['canvas_config']['height'], 1920)
            self.assertEqual(data['duration'], 75_033_333)
            self.assertEqual(data['id'], draft_res['draft_id'])
            self.assertNotEqual(data['id'], 'FDD8BBFF-D4D0-417C-9E4B-6F70B5C46AE1')
            self.assertEqual(data['name'], '이연복 양배추덮밥')

            # Template overlay/text tracks remain intact and clips land on track[0]
            self.assertEqual(len(data['tracks']), 3)
            self.assertEqual(data['tracks'][1]['id'], 'TRACK-OVERLAY-0002')
            self.assertEqual(data['tracks'][1]['segments'][0]['target_timerange']['duration'], 11_466_666)
            self.assertEqual(data['tracks'][2]['id'], 'TRACK-TEXT-0003')
            self.assertEqual(data['tracks'][2]['segments'][0]['target_timerange']['duration'], 75_033_333)
            self.assertTrue((draft_dir / 'materials' / 'video' / 'top_v5.png').is_file())
            self.assertFalse((draft_dir / '.locked').exists())

            segments = data['tracks'][0]['segments']
            self.assertEqual(len(segments), 4)

            seg1_end = segments[1]['target_timerange']['start'] + segments[1]['target_timerange']['duration']
            seg2_start = segments[2]['target_timerange']['start']
            self.assertEqual(seg1_end, 4_000_000)
            self.assertEqual(seg2_start, 6_000_000)
            self.assertEqual(seg2_start - seg1_end, HOOK_RECIPE_GAP_US)

            # Cloned Timelines/<new_id>/, sibling files, and layout/config UUIDs are synced
            new_tid = data['id']
            new_tl_dir = draft_dir / 'Timelines' / new_tid
            self.assertTrue(new_tl_dir.is_dir())
            self.assertFalse((draft_dir / 'Timelines' / 'FDD8BBFF-D4D0-417C-9E4B-6F70B5C46AE1').exists())
            self.assertFalse((new_tl_dir / 'attachment' / 'patch' / 'mini_draft.json').exists())
            for rel in ('draft_content.json', 'draft_content.json.bak', 'template-2.tmp', 'draft_info.json', 'template.json'):
                tl_data = read_draft(new_tl_dir / rel)
                self.assertEqual(tl_data['id'], new_tid)
                self.assertEqual(len(tl_data['tracks'][0]['segments']), 4)
            for rel in ('draft_content.json.bak', 'template-2.tmp'):
                self.assertEqual(read_draft(draft_dir / rel)['id'], new_tid)
            self.assertIn(new_tid, (draft_dir / 'timeline_layout.json').read_text(encoding='utf-8'))
            self.assertIn(new_tid, (draft_dir / 'draft_biz_config.json').read_text(encoding='utf-8'))
            proj_meta = json.loads((draft_dir / 'Timelines' / 'project.json').read_text(encoding='utf-8'))
            self.assertEqual(proj_meta['main_timeline_id'], new_tid)
            self.assertNotEqual(proj_meta['id'], 'PROJ-OLD-ID')

            meta = json.loads((draft_dir / 'draft_meta_info.json').read_text(encoding='utf-8'))
            self.assertEqual(meta['draft_name'], '이연복 양배추덮밥')
            self.assertEqual(meta['draft_id'], draft_res['draft_id'])
            self.assertEqual(meta['tm_duration'], 75_033_333)
            self.assertFalse(meta['cloud_draft_sync'])
            self.assertEqual(meta['tm_draft_cloud_entry_id'], -1)
            self.assertEqual(meta['tm_draft_cloud_completed'], '')

            loaded = pycapcut().ScriptFile.load_template(str(draft_dir / 'draft_content.json'))
            self.assertEqual(loaded.duration, 75_033_333)

            # Video longer than template extends project duration without touching overlay timings
            long_res = build_capcut_draft(
                self.source_video,
                [],
                hooks,
                recipes,
                project_name='긴 영상 테스트',
                draft_root=tmp_path / 'capcut_long',
                template_dir=self.short_template_dir,
            )
            self.assertEqual(long_res['duration_us'], 9_000_000)
            long_data = read_draft(Path(long_res['draft_dir']) / 'draft_content.json')
            self.assertEqual(long_data['tracks'][2]['segments'][0]['target_timerange']['duration'], 5_000_000)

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
                template_dir=self.template_dir,
            )
            data1 = read_draft(Path(res1['draft_dir']) / 'draft_content.json')
            segs1 = data1['tracks'][0]['segments']
            self.assertEqual(len(segs1), 2)
            self.assertEqual(segs1[0]['target_timerange'], {'start': 0, 'duration': 1_500_000})
            self.assertEqual(segs1[1]['target_timerange'], {'start': 1_500_000, 'duration': 1_500_000})
            self.assertEqual(data1['duration'], 75_033_333)

            res2 = build_capcut_draft(
                self.source_video,
                [],
                hooks=[],
                recipes=recipes_only,
                project_name='레시피만 내보내기',
                draft_root=draft_root,
                template_dir=self.template_dir,
            )
            self.assertNotEqual(res2['draft_id'], res1['draft_id'])
            meta2 = json.loads((Path(res2['draft_dir']) / 'draft_meta_info.json').read_text(encoding='utf-8'))
            self.assertEqual(meta2['draft_id'], res2['draft_id'])

    def test_capcut_missing_template_raises_immediately(self):
        from recipe_compressor.export import build_capcut_draft

        hooks = [{'start': 0.0, 'end': 1.5, 'reason': '도입부', 'text': '맛있어요'}]
        with tempfile.TemporaryDirectory() as tmp:
            missing_dir = Path(tmp) / '없는_템플릿'
            with self.assertRaisesRegex(FileNotFoundError, '캡컷 템플릿 프로젝트'):
                build_capcut_draft(
                    self.source_video,
                    [{'group': 'hook', 'path': str(self.source_video)}],
                    hooks=hooks,
                    recipes=[],
                    project_name='실패 테스트',
                    draft_root=Path(tmp) / 'capcut_work',
                    template_dir=missing_dir,
                )

    def test_export_clips_include_source_toggle(self):
        import zipfile
        from recipe_compressor.export import export_clips

        hooks = [{'start': 0.0, 'end': 1.5, 'reason': '도입부', 'text': '맛있어요'}]
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / 'exports'
            with_source = export_clips(
                self.source_video,
                hooks,
                [],
                out_dir,
                notify=lambda _m: None,
                include_source=True,
                project_name='참치 무조림',
            )
            self.assertTrue(with_source['include_source'])
            self.assertEqual(with_source['source_filename'], '참치 무조림_원본.mp4')
            self.assertTrue(Path(with_source['source_path']).is_file())
            manifest = json.loads(with_source['manifest_path'].read_text(encoding='utf-8'))
            self.assertTrue(manifest['include_source'])
            self.assertEqual(manifest['source_export']['relative_path'], 'source/참치 무조림_원본.mp4')
            with zipfile.ZipFile(with_source['zip_path'], 'r') as zf:
                self.assertIn('source/참치 무조림_원본.mp4', zf.namelist())

            without_source = export_clips(
                self.source_video,
                hooks,
                [],
                out_dir,
                notify=lambda _m: None,
                include_source=False,
                project_name='참치 무조림',
            )
            self.assertFalse(without_source['include_source'])
            self.assertIsNone(without_source['source_path'])
            self.assertFalse((out_dir / 'source').exists())
            manifest2 = json.loads(without_source['manifest_path'].read_text(encoding='utf-8'))
            self.assertFalse(manifest2['include_source'])
            self.assertNotIn('source_export', manifest2)
            with zipfile.ZipFile(without_source['zip_path'], 'r') as zf:
                self.assertFalse(any(name.startswith('source/') for name in zf.namelist()))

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
                    template_dir=self.template_dir,
                )

            self.assertEqual(attempts['n'], 2)
            self.assertEqual(res['strategy'], 'cut_clips')
            data = read_draft(Path(res['draft_dir']) / 'draft_content.json')
            segs = data['tracks'][0]['segments']
            self.assertEqual(len(segs), 2)
            seg0_end = segs[0]['target_timerange']['start'] + segs[0]['target_timerange']['duration']
            self.assertEqual(segs[1]['target_timerange']['start'] - seg0_end, 2_000_000)
            material_paths = {Path(m['path']).name for m in data['materials']['videos']}
            expected_paths = {Path(c['path']).name for c in exported['clips']} | {'top_v5.png'}
            self.assertEqual(material_paths, expected_paths)


def _wait_for_job(svc, job_id: str, predicate, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = svc.get_job(job_id)
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f'Timed out waiting for job {job_id}: {last}')


class TestService(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess

        cls._temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temp.name)
        cls.source_video = cls.root / 'source_16x9.mp4'
        cls.light_audio = cls.root / 'light_audio.wav'
        cls.capcut_drafts = cls.root / 'capcut_drafts'
        _create_fake_capcut_template(cls.capcut_drafts)
        cls._drafts_env_patch = patch.dict(os.environ, {'CAPCUT_DRAFTS_DIR': str(cls.capcut_drafts)})
        cls._drafts_env_patch.start()

        # 12s synthetic 16:9 video with alternating silence + speech-like tone
        audio_filter = (
            'anullsrc=r=16000:cl=mono:d=1[a0];'
            'aevalsrc=0.12*sin(2*PI*440*t):s=16000:d=2[a1];'
            'anullsrc=r=16000:cl=mono:d=1[a2];'
            'aevalsrc=0.45*sin(2*PI*440*t):s=16000:d=2[a3];'
            'anullsrc=r=16000:cl=mono:d=1[a4];'
            'aevalsrc=0.15*sin(2*PI*440*t):s=16000:d=2[a5];'
            'anullsrc=r=16000:cl=mono:d=1[a6];'
            'aevalsrc=0.15*sin(2*PI*440*t):s=16000:d=2[a7];'
            '[a0][a1][a2][a3][a4][a5][a6][a7]concat=n=8:v=0:a=1[aout]'
        )
        subprocess.run(
            [
                'ffmpeg', '-v', 'error', '-y',
                '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=12',
                '-filter_complex', audio_filter,
                '-map', '0:v', '-map', '[aout]',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac',
                str(cls.source_video),
            ],
            check=True,
        )
        subprocess.run(
            [
                'ffmpeg', '-v', 'error', '-y',
                '-i', str(cls.source_video),
                '-vn', '-ac', '1', '-ar', '16000',
                str(cls.light_audio),
            ],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls._drafts_env_patch.stop()
        cls._temp.cleanup()

    def _sample_segments(self):
        return [
            {'id': 1, 'start_ms': 1000, 'end_ms': 3000, 'text': '무를 큼직하게 썰어주세요.', 'position_ratio': 0.1667},
            {'id': 2, 'start_ms': 4000, 'end_ms': 6000, 'text': '와 이 국물 맛이 진짜 미쳤어요!', 'position_ratio': 0.4167},
            {'id': 3, 'start_ms': 7000, 'end_ms': 9000, 'text': '참치캔과 간장 두 큰술을 넣고 끓입니다.', 'position_ratio': 0.6667},
            {'id': 4, 'start_ms': 10000, 'end_ms': 12000, 'text': '대파를 올려 마무리해주세요.', 'position_ratio': 0.9167},
        ]

    def test_full_job_lifecycle_analyze_curate_manual_add_and_export(self):
        import shutil
        from recipe_compressor.service import Service

        llm_calls = []

        def fake_llm(_system, _prompt, schema, _backend, _model):
            llm_calls.append(tuple(sorted(schema['properties'].keys())))
            if 'hooks' in schema['properties']:
                return {
                    'hooks': [
                        {'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 94, 'reason': '생생한 국물 감탄'},
                        {'start_id': 1, 'end_id': 1, 'kind': 'promise_recommendation', 'score': 75, 'reason': '간단한 무 손질'},
                    ],
                    'recipes': [
                        {'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'},
                        {'start_id': 3, 'end_id': 3, 'kind': 'cook', 'priority': 'essential'},
                    ],
                    '_usage': {'input_tokens': 100, 'output_tokens': 40},
                }
            # Coverage check: recovers seg 4 and flags unspoken item
            return {
                'recovered': [{'start_id': 4, 'end_id': 4, 'kind': 'finish'}],
                'missing_items': [{'item': '고춧가루 1T', 'reason': '자막에서 언급되지 않음'}],
                '_usage': {'input_tokens': 60, 'output_tokens': 25},
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, llm=fake_llm, settings_fn=lambda: {'backend': 'test', 'model': 'test-model'})
            with (
                patch('hooks.media.remote_info', return_value={'title': '참치 무조림 원본', 'duration': 12.0, 'description': ''}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=(self._sample_segments(), 'youtube_manual_json3')),
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': '고정 댓글 없음'}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
                patch('auto_edit.capcut.launch', return_value={'opened': False, 'project_name': '참치 무조림 · 12345678', 'message': '캡컷에 등록됨'}) as mock_launch,
            ):
                created = svc.create_job('https://youtu.be/dQw4w9WgXcQ', project_title='참치 무조림')
                job_id = created['id']
                self.assertEqual(created['project_title'], '참치 무조림')

                ready = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'ready' and j['video_ready'])
                self.assertEqual(ready['subtitle_source'], 'youtube_manual_json3')
                self.assertEqual(ready['video_title'], '참치 무조림 원본')
                self.assertEqual(ready['reference_warning'], '고정 댓글 없음')
                self.assertAlmostEqual(ready['duration'], 12.0, delta=0.2)
                # Public state must not leak internal filesystem paths
                self.assertNotIn(str(tmp), json.dumps(ready, ensure_ascii=False))
                self.assertEqual(len(svc.list_jobs()), 1)

                # Default selection: top 1 hook + all recipes
                self.assertEqual(len(ready['hooks']), 2)
                self.assertTrue(ready['hooks'][0]['selected'])
                self.assertFalse(ready['hooks'][1]['selected'])
                self.assertEqual(len(ready['recipes']), 2)
                self.assertTrue(all(r['selected'] for r in ready['recipes']))

                calls_after_analysis = len(llm_calls)
                self.assertEqual(calls_after_analysis, 1)

                # Add manual recipe clip chronologically (zero AI calls)
                after_add = svc.add_manual_clip(job_id, 'recipe', start=5.0, end=6.5, text='직접 넣은 비법 양념')
                self.assertEqual(len(llm_calls), calls_after_analysis)
                self.assertEqual(len(after_add['recipes']), 3)
                manual_clip = next(r for r in after_add['recipes'] if r['manual'])
                self.assertTrue(manual_clip['manual_timing'])
                self.assertTrue(manual_clip['selected'])
                self.assertEqual(manual_clip['start'], 5.0)
                self.assertEqual(manual_clip['end'], 6.5)
                # Chronologically inserted between seg 1 (~1-3s) and seg 3 (~7-9s)
                self.assertEqual([r['start'] for r in after_add['recipes']], sorted(r['start'] for r in after_add['recipes']))

                # Adjust hook start/end and first recipe timing via update_candidates (zero AI calls)
                edited_hooks = list(after_add['hooks'])
                edited_hooks[0] = {**edited_hooks[0], 'start': 4.1, 'end': 5.9}
                edited_recipes = list(after_add['recipes'])
                first_ai_recipe_id = edited_recipes[0]['id']
                edited_recipes[0] = {**edited_recipes[0], 'start': 1.1, 'end': 2.9}
                after_edit = svc.update_candidates(job_id, hooks=edited_hooks, recipes=edited_recipes)
                self.assertEqual(len(llm_calls), calls_after_analysis)
                self.assertTrue(after_edit['hooks'][0]['manual_timing'])
                self.assertEqual(after_edit['hooks'][0]['start'], 4.1)
                self.assertEqual(after_edit['hooks'][0]['end'], 5.9)
                edited_r0 = next(r for r in after_edit['recipes'] if r['id'] == first_ai_recipe_id)
                self.assertTrue(edited_r0['manual_timing'])
                self.assertEqual(edited_r0['start'], 1.1)
                self.assertEqual(edited_r0['end'], 2.9)

                # Reference recheck preserves manual clip + manual timing on both hook and recipe
                svc.update_reference_and_recheck(job_id, '무, 참치캔, 간장 2T, 대파, 고춧가루 1T')
                rechecked = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'ready')
                self.assertEqual(rechecked['reference_text'], '무, 참치캔, 간장 2T, 대파, 고춧가루 1T')
                self.assertEqual(len(rechecked['missing_items']), 1)
                self.assertEqual(rechecked['missing_items'][0]['item'], '고춧가루 1T')

                # Manual recipe clip preserved
                still_manual = next((r for r in rechecked['recipes'] if r['id'] == manual_clip['id']), None)
                self.assertIsNotNone(still_manual)
                self.assertTrue(still_manual['manual'])
                self.assertTrue(still_manual['manual_timing'])
                self.assertEqual(still_manual['start'], 5.0)
                self.assertEqual(still_manual['end'], 6.5)

                # Edited AI recipe timing preserved
                still_r0 = next(r for r in rechecked['recipes'] if r['id'] == first_ai_recipe_id)
                self.assertTrue(still_r0['manual_timing'])
                self.assertEqual(still_r0['start'], 1.1)
                self.assertEqual(still_r0['end'], 2.9)

                # Edited hook timing preserved
                self.assertTrue(rechecked['hooks'][0]['manual_timing'])
                self.assertEqual(rechecked['hooks'][0]['start'], 4.1)
                self.assertEqual(rechecked['hooks'][0]['end'], 5.9)

                # Recovered step added
                self.assertTrue(any(r['recovered_from_reference'] for r in rechecked['recipes']))

                # Export and verify ZIP, CapCut draft, clip paths, and open_capcut
                svc.start_export(job_id)
                exported = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'exported')
                self.assertTrue(exported['capcut_ready'])
                self.assertNotIn(str(tmp), json.dumps(exported, ensure_ascii=False))
                self.assertTrue(svc.source_video_path(job_id).is_file())
                self.assertTrue(svc.zip_file_path(job_id).is_file())
                self.assertTrue(svc.draft_json_path(job_id).is_file())
                self.assertGreaterEqual(exported['export']['clip_count'], 4)

                first_clip_name = exported['export']['clips'][0]['filename']
                self.assertTrue(svc.clip_file_path(job_id, first_clip_name).is_file())
                with self.assertRaises(ValueError):
                    svc.clip_file_path(job_id, '../manifest.json')
                with self.assertRaises(ValueError):
                    svc.clip_file_path(job_id, 'clips/' + first_clip_name)

                launch_res = svc.open_capcut(job_id)
                mock_launch.assert_called_once()
                self.assertEqual(launch_res['project_name'], '참치 무조림 · 12345678')

    def test_invalid_url_and_empty_selection_rejected(self):
        import shutil
        from recipe_compressor.service import Service

        def fake_llm(*_args):
            return {
                'hooks': [{'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 90, 'reason': '감탄'}],
                'recipes': [{'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'}],
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, llm=fake_llm, settings_fn=lambda: {'backend': 'test', 'model': 'test-model'})
            with self.assertRaises(ValueError):
                svc.create_job('https://example.com/not-youtube')
            with self.assertRaises(ValueError):
                svc.create_job('')

            with (
                patch('hooks.media.remote_info', return_value={'title': '테스트', 'duration': 12.0}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=(self._sample_segments(), 'youtube_manual_json3')),
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
            ):
                created = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                job_id = created['id']
                ready = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'ready')

                # Deselect all clips
                deselected_hooks = [{**h, 'selected': False} for h in ready['hooks']]
                deselected_recipes = [{**r, 'selected': False} for r in ready['recipes']]
                svc.update_candidates(job_id, hooks=deselected_hooks, recipes=deselected_recipes)

                with self.assertRaises(ValueError):
                    svc.start_export(job_id)

                # Invalid manual clip ranges/group rejected
                with self.assertRaises(ValueError):
                    svc.add_manual_clip(job_id, 'invalid_group', 1.0, 2.0)
                with self.assertRaises(ValueError):
                    svc.add_manual_clip(job_id, 'recipe', 5.0, 4.0)
                with self.assertRaises(ValueError):
                    svc.add_manual_clip(job_id, 'recipe', 0.0, 999.0)

                # Reject edits while busy=True
                svc.store.update(job_id, busy=True)
                with self.assertRaises(ValueError):
                    svc.update_candidates(job_id, project_title='바꾸기')
                with self.assertRaises(ValueError):
                    svc.add_manual_clip(job_id, 'hook', 1.0, 2.0)

    def test_missing_subtitles_falls_back_to_asr_and_surfaces_clear_error_when_unavailable(self):
        import shutil
        from recipe_compressor.service import Service

        def fake_llm(*_args):
            return {
                'hooks': [{'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 88, 'reason': '감탄'}],
                'recipes': [{'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'}],
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, llm=fake_llm, settings_fn=lambda: {'backend': 'test', 'model': 'test-model'})
            # Case 1: ASR fallback succeeds
            with (
                patch('hooks.media.remote_info', return_value={'title': '자막 없는 요리', 'duration': 12.0}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=None),
                patch('recipe_compressor.subtitles.asr_fallback', return_value=(self._sample_segments(), 'local_asr')) as mock_asr,
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
            ):
                created = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                ready = _wait_for_job(svc, created['id'], lambda j: not j['busy'])
                mock_asr.assert_called_once()
                self.assertEqual(ready['status'], 'ready')
                self.assertEqual(ready['subtitle_source'], 'local_asr')

            # Case 2: ASR unavailable -> clear actionable Korean error stored in job['error']
            with (
                patch('hooks.media.remote_info', return_value={'title': '자막 없는 요리 2', 'duration': 12.0}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=None),
                patch(
                    'recipe_compressor.subtitles.asr_fallback',
                    side_effect=ValueError('로컬 음성 인식 환경이 없습니다. scripts/setup-cooking-asr.sh를 실행하거나 COOKING_ASR_PYTHON을 설정해주세요.'),
                ),
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
            ):
                created2 = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                failed = _wait_for_job(svc, created2['id'], lambda j: not j['busy'])
                self.assertEqual(failed['status'], 'error')
                self.assertFalse(failed['busy'])
                self.assertIn('음성 인식', failed['error'])
                self.assertIn('setup-cooking-asr.sh', failed['error'])

    def test_cancel_active_job_and_open_capcut_requires_export(self):
        import shutil
        import threading
        from recipe_compressor.service import Service

        started_info = threading.Event()
        release_info = threading.Event()

        def slow_info(_url):
            started_info.set()
            release_info.wait(timeout=5.0)
            return {'title': '취소 테스트', 'duration': 12.0}

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, llm=lambda *_a: {'hooks': [], 'recipes': []}, settings_fn=lambda: {'backend': 'test', 'model': 'm'})
            with (
                patch('hooks.media.remote_info', side_effect=slow_info),
                patch('hooks.media.download', side_effect=fake_download),
            ):
                created = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                job_id = created['id']
                self.assertTrue(started_info.wait(timeout=5.0))

                with self.assertRaises(ValueError):
                    svc.open_capcut(job_id)

                svc.cancel(job_id)
                release_info.set()
                cancelled = _wait_for_job(svc, job_id, lambda j: not j['busy'])
                self.assertEqual(cancelled['status'], 'cancelled')

                with self.assertRaises(ValueError):
                    svc.open_capcut(job_id)

    def test_eof_tolerance_intermediate_stream_and_duration_race_regressions(self):
        import shutil
        from recipe_compressor.service import Service, _find_source_video

        def fake_llm(*_args):
            return {
                'hooks': [{'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 92, 'reason': '감탄'}],
                'recipes': [
                    {'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'},
                    {'start_id': 4, 'end_id': 4, 'kind': 'finish', 'priority': 'essential'},
                ],
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            # Simulate leftover yt-dlp intermediate streams alongside final source.mp4
            (Path(directory) / 'source.f137.mp4').write_bytes(b'partial-video')
            (Path(directory) / 'source.f248.webm').write_bytes(b'partial-webm')
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            # Regression 2: _find_source_video ignores yt-dlp intermediate stream files
            only_intermediate = Path(tmp) / 'intermediate_only'
            only_intermediate.mkdir()
            (only_intermediate / 'source.f137.mp4').write_bytes(b'video-only')
            (only_intermediate / 'source.f248.webm').write_bytes(b'video-only')
            self.assertIsNone(_find_source_video(only_intermediate))

            svc = Service(tmp, llm=fake_llm, settings_fn=lambda: {'backend': 'test', 'model': 'test-model'})
            probed_shorter = {'duration': 11.96, 'width': 1280, 'height': 720, 'video_codec': 'h264', 'audio_codec': 'aac', 'subtitles': []}
            with (
                patch('hooks.media.remote_info', return_value={'title': '길이 오차 테스트', 'duration': 12.0}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=(self._sample_segments(), 'youtube_manual_json3')),
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
                patch('hooks.media.probe', return_value=probed_shorter),
            ):
                created = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ')
                job_id = created['id']
                ready = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'ready' and j['video_ready'])

                # Regression 3a: probed duration (11.96s) is preserved and not overwritten by info_duration (12.0s)
                self.assertAlmostEqual(ready['duration'], 11.96, places=2)
                self.assertEqual(svc.source_video_path(job_id).name, 'source.mp4')

                # Regression 2b: source_video_path refuses to serve while video_ready is False
                svc.store.update(job_id, video_ready=False)
                with self.assertRaises(FileNotFoundError):
                    svc.source_video_path(job_id)
                svc.store.update(job_id, video_ready=True)

                # Regression 1a: simulate clip touching metadata EOF (12.0s > probed 11.96s); toggling checkbox must succeed
                raw_state = svc.store.read(job_id)
                raw_state['recipes'][-1]['end'] = 12.0
                svc.store.write(job_id, raw_state)

                full_recipes = svc.get_job(job_id)['recipes']
                full_recipes[0]['selected'] = False
                after_toggle = svc.update_candidates(job_id, recipes=full_recipes)
                self.assertFalse(after_toggle['recipes'][0]['selected'])
                self.assertFalse(after_toggle['recipes'][-1]['manual_timing'])

                # Regression 1b: editing end within _EOF_CLAMP_TOL_S (12.0s vs 11.96s) clamps cleanly to duration
                edited_recipes = svc.get_job(job_id)['recipes']
                edited_recipes[-1] = {**edited_recipes[-1], 'start': 10.1, 'end': 12.0}
                after_clamp = svc.update_candidates(job_id, recipes=edited_recipes)
                self.assertTrue(after_clamp['recipes'][-1]['manual_timing'])
                self.assertEqual(after_clamp['recipes'][-1]['end'], 11.96)

                # Regression 1c: sub-millisecond ranges that round to zero length are rejected
                with self.assertRaises(ValueError):
                    svc.add_manual_clip(job_id, 'recipe', 1.0001, 1.0002, text='너무 짧음')
                with self.assertRaises(ValueError):
                    svc.update_candidates(job_id, hooks=[{**after_clamp['hooks'][0], 'start': 1.0001, 'end': 1.0002}])

                # Regression 3b: cancel() on an already-completed job does not overwrite its completion message
                ready_msg = svc.get_job(job_id)['message']
                after_cancel = svc.cancel(job_id)
                self.assertEqual(after_cancel['status'], 'ready')
                self.assertEqual(after_cancel['message'], ready_msg)

    def test_failed_and_cancelled_reexport_clears_stale_export_and_preserves_pinned_source(self):
        import shutil
        import threading
        from recipe_compressor.service import Service

        def fake_llm(*_args):
            return {
                'hooks': [{'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 92, 'reason': '감탄'}],
                'recipes': [{'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'}],
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        with tempfile.TemporaryDirectory() as tmp:
            svc = Service(tmp, llm=fake_llm, settings_fn=lambda: {'backend': 'test', 'model': 'test-model'})
            with (
                patch('hooks.media.remote_info', return_value={'title': '재내보내기 테스트', 'duration': 12.0}),
                patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=(self._sample_segments(), 'youtube_manual_json3')),
                patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
                patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
                patch('hooks.media.download', side_effect=fake_download),
            ):
                created = svc.create_job('https://www.youtube.com/watch?v=dQw4w9WgXcQ', project_title='재내보내기')
                job_id = created['id']
                _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'ready' and j['video_ready'])

                # First export succeeds and pins source/ for prior CapCut references
                svc.start_export(job_id)
                exported = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'exported')
                self.assertTrue(exported['capcut_ready'])
                self.assertIsNotNone(exported['export'])
                self.assertTrue(svc.store.read(job_id)['capcut_source_pinned'])

                # Re-export fails mid-way -> capcut_ready=False, export=None, open_capcut blocked
                with patch('recipe_compressor.export.build_capcut_draft', side_effect=RuntimeError('드래프트 쓰기 실패')):
                    started = svc.start_export(job_id)
                    self.assertFalse(started['capcut_ready'])
                    self.assertIsNone(started['export'])
                    failed = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'error')
                self.assertFalse(failed['capcut_ready'])
                self.assertIsNone(failed['export'])
                with self.assertRaises(ValueError):
                    svc.open_capcut(job_id)

                # Re-export succeeds again, then a cancelled re-export clears stale export metadata
                svc.start_export(job_id)
                re_exported = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'exported')
                self.assertTrue(re_exported['capcut_ready'])
                self.assertIsNotNone(re_exported['export'])

                in_export = threading.Event()
                release_export = threading.Event()

                def slow_export_clips(*_args, **_kwargs):
                    in_export.set()
                    release_export.wait(timeout=5.0)
                    raise InterruptedError('내보내기를 취소했습니다.')

                with patch('recipe_compressor.export.export_clips', side_effect=slow_export_clips):
                    svc.start_export(job_id)
                    self.assertTrue(in_export.wait(timeout=5.0))
                    svc.cancel(job_id)
                    release_export.set()
                    cancelled = _wait_for_job(svc, job_id, lambda j: not j['busy'] and j['status'] == 'cancelled')
                self.assertFalse(cancelled['capcut_ready'])
                self.assertIsNone(cancelled['export'])
                with self.assertRaises(ValueError):
                    svc.open_capcut(job_id)

                # Even with capcut_ready=False after failure/cancel, Store.cleanup() preserves source/
                # because capcut_source_pinned remains True from the earlier successful export.
                raw_state = svc.store.read(job_id)
                self.assertTrue(raw_state['capcut_source_pinned'])
                old = time.time() - 8 * 86400
                raw_state['updated'] = old
                raw_state['last_media_use'] = old
                state_path = svc.store.directory('jobs', job_id) / 'state.json'
                state_path.write_text(json.dumps(raw_state, ensure_ascii=False), encoding='utf-8')

                svc.store.cleanup()
                self.assertTrue((svc.store.directory('jobs', job_id) / 'source' / 'source.mp4').is_file())
                self.assertFalse((svc.store.directory('jobs', job_id) / 'audio').exists())

    def test_light_audio_403_falls_back_to_source_video_and_avoids_concurrent_downloads(self):
        import shutil
        from recipe_compressor.service import Service

        with tempfile.TemporaryDirectory() as tmp:
            events = []

            def fake_llm(system, prompt, schema, backend, model):
                return {
                    'hooks': [{'start_id': 1, 'end_id': 1, 'kind': 'tasting_reaction', 'score': 90, 'reason': '감탄'}],
                    'recipes': [{'start_id': 2, 'end_id': 2, 'kind': 'cook', 'priority': 'essential'}],
                    '_usage': {'input_tokens': 10, 'output_tokens': 5},
                }

            svc = Service(tmp, fake_llm, lambda: {'backend': 'codex', 'model': 'gpt-5.6-luna'})
            sample_segs = [
                {'id': 1, 'start_ms': 1000, 'end_ms': 3000, 'text': '와 진짜 맛있어요!', 'position_ratio': 0.2},
                {'id': 2, 'start_ms': 4000, 'end_ms': 6000, 'text': '팬에 넣고 볶아주세요.', 'position_ratio': 0.6},
            ]

            def fake_download_source(_url, directory, _progress):
                events.append('source_start')
                directory.mkdir(parents=True, exist_ok=True)
                target = directory / 'source.mp4'
                shutil.copy2(self.source_video, target)
                events.append('source_end')
                return target

            def fail_light_audio(_url, _directory, _progress):
                events.append('audio_403')
                raise RuntimeError('ERROR: unable to download video data: HTTP Error 403: Forbidden')

            with patch('recipe_compressor.service.media.remote_info', return_value={'title': '403 테스트', 'duration': 10}), \
                 patch('recipe_compressor.service.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}), \
                 patch('recipe_compressor.service.subtitles.fetch_remote_subtitle', return_value=(sample_segs, 'youtube_auto_json3')), \
                 patch('recipe_compressor.service.audio.download_light_audio', side_effect=fail_light_audio), \
                 patch('recipe_compressor.service.media.download', side_effect=fake_download_source):
                created = svc.create_job('https://www.youtube.com/watch?v=BnC_gXXmqFk', '닭고기덮밥')
                ready = _wait_for_job(svc, created['id'], lambda j: not j['busy'] and j['status'] in ('ready', 'error'))

            self.assertEqual(ready['status'], 'ready', ready.get('error'))
            self.assertTrue(ready['video_ready'])
            self.assertEqual(len(ready['hooks']), 1)
            self.assertEqual(len(ready['recipes']), 1)
            # Audio download must be attempted before source download starts (no concurrent yt-dlp downloads)
            self.assertEqual(events[:2], ['audio_403', 'source_start'])


class TestRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess

        cls._temp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._temp.name)
        cls.source_video = cls.root / 'source_16x9.mp4'
        cls.light_audio = cls.root / 'light_audio.wav'
        cls.capcut_drafts = cls.root / 'capcut_drafts'
        _create_fake_capcut_template(cls.capcut_drafts)
        cls._drafts_env_patch = patch.dict(os.environ, {'CAPCUT_DRAFTS_DIR': str(cls.capcut_drafts)})
        cls._drafts_env_patch.start()

        audio_filter = (
            'anullsrc=r=16000:cl=mono:d=1[a0];'
            'aevalsrc=0.12*sin(2*PI*440*t):s=16000:d=2[a1];'
            'anullsrc=r=16000:cl=mono:d=1[a2];'
            'aevalsrc=0.45*sin(2*PI*440*t):s=16000:d=2[a3];'
            'anullsrc=r=16000:cl=mono:d=1[a4];'
            'aevalsrc=0.15*sin(2*PI*440*t):s=16000:d=2[a5];'
            'anullsrc=r=16000:cl=mono:d=1[a6];'
            'aevalsrc=0.15*sin(2*PI*440*t):s=16000:d=2[a7];'
            '[a0][a1][a2][a3][a4][a5][a6][a7]concat=n=8:v=0:a=1[aout]'
        )
        subprocess.run(
            [
                'ffmpeg', '-v', 'error', '-y',
                '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=30:duration=12',
                '-filter_complex', audio_filter,
                '-map', '0:v', '-map', '[aout]',
                '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
                '-c:a', 'aac',
                str(cls.source_video),
            ],
            check=True,
        )
        subprocess.run(
            [
                'ffmpeg', '-v', 'error', '-y',
                '-i', str(cls.source_video),
                '-vn', '-ac', '1', '-ar', '16000',
                str(cls.light_audio),
            ],
            check=True,
        )

    @classmethod
    def tearDownClass(cls):
        cls._drafts_env_patch.stop()
        cls._temp.cleanup()

    def setUp(self):
        import app as app_module

        self.app_module = app_module
        self.app = app_module.app
        self.temp = tempfile.TemporaryDirectory()
        self._had_data_dir = 'RECIPE_COMPRESSOR_DATA_DIR' in self.app.config
        self._prev_data_dir = self.app.config.get('RECIPE_COMPRESSOR_DATA_DIR')
        self._had_testing = 'TESTING' in self.app.config
        self._prev_testing = self.app.config.get('TESTING')
        self.app.config.update(TESTING=True, RECIPE_COMPRESSOR_DATA_DIR=self.temp.name)
        self.client = self.app.test_client()

    def tearDown(self):
        if self._had_data_dir:
            self.app.config['RECIPE_COMPRESSOR_DATA_DIR'] = self._prev_data_dir
        else:
            self.app.config.pop('RECIPE_COMPRESSOR_DATA_DIR', None)
        if self._had_testing:
            self.app.config['TESTING'] = self._prev_testing
        else:
            self.app.config.pop('TESTING', None)
        self.temp.cleanup()

    def _poll_job(self, job_id: str, predicate, timeout: float = 15.0) -> dict:
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}')
            self.assertEqual(res.status_code, 200)
            last = res.get_json()
            if predicate(last):
                return last
            time.sleep(0.05)
        raise AssertionError(f'Timed out polling {job_id}: {last}')

    def test_page_and_global_nav_links(self):
        page_res = self.client.get('/recipe-compressor')
        self.assertEqual(page_res.status_code, 200)
        self.assertIn('레시피 압축', page_res.get_data(as_text=True))

        for path in ('/', '/edit-helper', '/auto-edit', '/helper', '/upload-process', '/shorts', '/references'):
            res = self.client.get(path)
            self.assertEqual(res.status_code, 200, f'Expected 200 for {path}')
            html = res.get_data(as_text=True)
            self.assertIn('href="/recipe-compressor"', html, f'Missing nav link in {path}')

    def test_cross_origin_post_rejected(self):
        res = self.client.post(
            '/api/recipe-compressor/jobs',
            json={'url': 'https://youtu.be/dQw4w9WgXcQ'},
            headers={'Origin': 'https://evil.example'},
        )
        self.assertEqual(res.status_code, 403)

        sec_res = self.client.post(
            '/api/recipe-compressor/jobs',
            json={'url': 'https://youtu.be/dQw4w9WgXcQ'},
            headers={'Sec-Fetch-Site': 'cross-site'},
        )
        self.assertEqual(sec_res.status_code, 403)

    def test_api_create_curate_export_and_download(self):
        import shutil
        import zipfile
        import io

        segments = [
            {'id': 1, 'start_ms': 1000, 'end_ms': 3000, 'text': '무를 큼직하게 썰어주세요.', 'position_ratio': 0.1667},
            {'id': 2, 'start_ms': 4000, 'end_ms': 6000, 'text': '와 이 국물 맛이 진짜 미쳤어요!', 'position_ratio': 0.4167},
            {'id': 3, 'start_ms': 7000, 'end_ms': 9000, 'text': '참치캔과 간장 두 큰술을 넣고 끓입니다.', 'position_ratio': 0.6667},
            {'id': 4, 'start_ms': 10000, 'end_ms': 12000, 'text': '대파를 올려 마무리해주세요.', 'position_ratio': 0.9167},
        ]

        def fake_llm(_system, _prompt, schema, _backend, _model):
            if 'hooks' in schema['properties']:
                return {
                    'hooks': [
                        {'start_id': 2, 'end_id': 2, 'kind': 'tasting_reaction', 'score': 94, 'reason': '생생한 국물 감탄'},
                    ],
                    'recipes': [
                        {'start_id': 1, 'end_id': 1, 'kind': 'prep', 'priority': 'essential'},
                        {'start_id': 3, 'end_id': 3, 'kind': 'cook', 'priority': 'essential'},
                    ],
                    '_usage': {'input_tokens': 80, 'output_tokens': 30},
                }
            return {
                'recovered': [{'start_id': 4, 'end_id': 4, 'kind': 'finish'}],
                'missing_items': [{'item': '고춧가루 1T', 'reason': '자막에서 언급되지 않음'}],
                '_usage': {'input_tokens': 40, 'output_tokens': 20},
            }

        def fake_download(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'source.mp4'
            shutil.copy2(self.source_video, dst)
            return dst

        def fake_light_audio(_url, directory, _progress):
            Path(directory).mkdir(parents=True, exist_ok=True)
            dst = Path(directory) / 'audio.wav'
            shutil.copy2(self.light_audio, dst)
            return dst

        self.assertEqual(self.client.get('/api/recipe-compressor/jobs').get_json(), {'jobs': []})
        self.assertEqual(self.client.get('/api/recipe-compressor/jobs/not-a-valid-id').status_code, 400)
        self.assertEqual(self.client.get(f'/api/recipe-compressor/jobs/{"0" * 32}').status_code, 404)

        with (
            patch('app.llm_structured', side_effect=fake_llm),
            patch('hooks.media.remote_info', return_value={'title': '참치 무조림 원본', 'duration': 12.0, 'description': ''}),
            patch('recipe_compressor.subtitles.fetch_remote_subtitle', return_value=(segments, 'youtube_manual_json3')),
            patch('recipe_compressor.subtitles.fetch_reference_recipe', return_value={'description': '', 'pinned_comment': '', 'text': '', 'warning': ''}),
            patch('recipe_compressor.audio.download_light_audio', side_effect=fake_light_audio),
            patch('hooks.media.download', side_effect=fake_download),
            patch('auto_edit.capcut.launch', return_value={'opened': False, 'project_name': '참치 무조림 · 12345678', 'message': '캡컷에 등록됨'}) as mock_launch,
        ):
            create_res = self.client.post(
                '/api/recipe-compressor/jobs',
                json={'url': 'https://youtu.be/dQw4w9WgXcQ', 'project_title': '참치 무조림'},
            )
            self.assertEqual(create_res.status_code, 202)
            created = create_res.get_json()
            job_id = created['id']
            self.assertEqual(created['project_title'], '참치 무조림')

            ready = self._poll_job(job_id, lambda j: not j['busy'] and j['status'] == 'ready' and j['video_ready'])
            self.assertEqual(len(ready['hooks']), 1)
            self.assertEqual(len(ready['recipes']), 2)

            list_res = self.client.get('/api/recipe-compressor/jobs')
            self.assertEqual(list_res.status_code, 200)
            self.assertEqual(len(list_res.get_json()['jobs']), 1)

            video_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/video')
            self.assertEqual(video_res.status_code, 200)
            video_res.close()

            manual_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/manual-clip',
                json={'group': 'recipe', 'start': 5.0, 'end': 6.5, 'text': '직접 추가 구간'},
            )
            self.assertEqual(manual_res.status_code, 200)
            manual_state = manual_res.get_json()
            self.assertEqual(len(manual_state['recipes']), 3)

            cand_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/candidates',
                json={'project_title': '참치 무조림 수정'},
            )
            self.assertEqual(cand_res.status_code, 200)
            self.assertEqual(cand_res.get_json()['project_title'], '참치 무조림 수정')

            ref_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/reference',
                json={'reference_text': '무, 참치캔, 대파, 고춧가루 1T'},
            )
            self.assertEqual(ref_res.status_code, 202)
            rechecked = self._poll_job(job_id, lambda j: not j['busy'] and j['status'] == 'ready')
            self.assertEqual(len(rechecked['missing_items']), 1)

            export_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/export',
                json={},
            )
            self.assertEqual(export_res.status_code, 202)
            exported = self._poll_job(job_id, lambda j: not j['busy'] and j['status'] == 'exported')
            self.assertTrue(exported['capcut_ready'])
            self.assertFalse(exported['export']['include_source'])
            self.assertFalse(exported['export']['source_ready'])

            no_src_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/source')
            self.assertEqual(no_src_res.status_code, 404)

            bad_opt_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/export',
                json={'include_source': 'yes'},
            )
            self.assertEqual(bad_opt_res.status_code, 400)

            zip_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/zip')
            self.assertEqual(zip_res.status_code, 200)
            zip_bytes = zip_res.data
            zip_res.close()
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                self.assertIn('manifest.json', zf.namelist())
                self.assertFalse(any(name.startswith('source/') for name in zf.namelist()))

            export_with_src_res = self.client.post(
                f'/api/recipe-compressor/jobs/{job_id}/export',
                json={'include_source': True},
            )
            self.assertEqual(export_with_src_res.status_code, 202)
            exported_with_src = self._poll_job(job_id, lambda j: not j['busy'] and j['status'] == 'exported')
            self.assertTrue(exported_with_src['export']['include_source'])
            self.assertTrue(exported_with_src['export']['source_ready'])
            self.assertTrue(exported_with_src['export']['source_filename'].endswith('_원본.mp4'))

            src_dl_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/source')
            self.assertEqual(src_dl_res.status_code, 200)
            self.assertGreater(len(src_dl_res.data), 0)
            src_dl_res.close()

            zip_with_src_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/zip')
            self.assertEqual(zip_with_src_res.status_code, 200)
            zip_with_src_bytes = zip_with_src_res.data
            zip_with_src_res.close()
            with zipfile.ZipFile(io.BytesIO(zip_with_src_bytes)) as zf:
                self.assertTrue(any(name.startswith('source/') and name.endswith('_원본.mp4') for name in zf.namelist()))

            # Download path settings & direct save to configured folder
            with tempfile.TemporaryDirectory() as dl_tmp:
                bad_dir_res = self.client.post(
                    '/api/recipe-compressor/settings',
                    json={'download_dir': 'relative/path'},
                )
                self.assertEqual(bad_dir_res.status_code, 400)

                set_dir_res = self.client.post(
                    '/api/recipe-compressor/settings',
                    json={'download_dir': dl_tmp},
                )
                self.assertEqual(set_dir_res.status_code, 200)
                self.assertEqual(set_dir_res.get_json()['download_dir'], dl_tmp)

                get_dir_res = self.client.get('/api/recipe-compressor/settings')
                self.assertEqual(get_dir_res.status_code, 200)
                self.assertEqual(get_dir_res.get_json()['download_dir'], dl_tmp)

                save_zip_res = self.client.post(
                    f'/api/recipe-compressor/jobs/{job_id}/save',
                    json={'kind': 'zip'},
                )
                self.assertEqual(save_zip_res.status_code, 200)
                saved_zip = Path(save_zip_res.get_json()['saved_path'])
                self.assertTrue(saved_zip.is_file())
                self.assertEqual(saved_zip.parent, Path(dl_tmp))

                save_src_res = self.client.post(
                    f'/api/recipe-compressor/jobs/{job_id}/save',
                    json={'kind': 'source'},
                )
                self.assertEqual(save_src_res.status_code, 200)
                saved_src = Path(save_src_res.get_json()['saved_path'])
                self.assertTrue(saved_src.is_file())
                self.assertTrue(saved_src.name.endswith('_원본.mp4'))

                save_draft_res = self.client.post(
                    f'/api/recipe-compressor/jobs/{job_id}/save',
                    json={'kind': 'draft'},
                )
                self.assertEqual(save_draft_res.status_code, 200)
                self.assertTrue(Path(save_draft_res.get_json()['saved_path']).is_file())

                first_clip_name = exported_with_src['export']['clips'][0]['filename']
                save_clip_res = self.client.post(
                    f'/api/recipe-compressor/jobs/{job_id}/save',
                    json={'kind': 'clip', 'filename': first_clip_name},
                )
                self.assertEqual(save_clip_res.status_code, 200)
                self.assertTrue(Path(save_clip_res.get_json()['saved_path']).is_file())

                bad_kind_res = self.client.post(
                    f'/api/recipe-compressor/jobs/{job_id}/save',
                    json={'kind': 'invalid'},
                )
                self.assertEqual(bad_kind_res.status_code, 400)

                clear_dir_res = self.client.post(
                    '/api/recipe-compressor/settings',
                    json={'download_dir': ''},
                )
                self.assertEqual(clear_dir_res.status_code, 200)
                self.assertEqual(clear_dir_res.get_json()['download_dir'], '')

            draft_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/draft')
            self.assertEqual(draft_res.status_code, 200)
            draft_json = json.loads(draft_res.data.decode('utf-8'))
            draft_res.close()
            self.assertIn('id', draft_json)

            clip_name = exported['export']['clips'][0]['filename']
            clip_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/clips/{clip_name}')
            self.assertEqual(clip_res.status_code, 200)
            clip_res.close()

            bad_clip_res = self.client.get(f'/api/recipe-compressor/jobs/{job_id}/clips/..%2Fmanifest.json')
            self.assertIn(bad_clip_res.status_code, (400, 404))

            capcut_res = self.client.post(f'/api/recipe-compressor/jobs/{job_id}/open-capcut')
            self.assertEqual(capcut_res.status_code, 200)
            capcut_body = capcut_res.get_json()
            self.assertTrue(capcut_body['ok'])
            self.assertEqual(capcut_body['project_name'], '참치 무조림 · 12345678')
            mock_launch.assert_called_once()

            cancel_res = self.client.post(f'/api/recipe-compressor/jobs/{job_id}/cancel')
            self.assertEqual(cancel_res.status_code, 200)
            self.assertEqual(cancel_res.get_json(), {'ok': True})

    def test_edit_helper_regression_untouched(self):
        res = self.client.get('/edit-helper')
        self.assertEqual(res.status_code, 200)
        html = res.get_data(as_text=True)
        self.assertIn('후킹 클립', html)
        self.assertIn('조리 대사 추출', html)


class TestBenchmarkScoring(unittest.TestCase):
    """Pure offline unit tests for benchmark overlap, recall, failure buckets, and sampling."""

    def _orig_segments(self):
        return [
            {'id': 1, 'start_ms': 0, 'end_ms': 4000, 'text': '안녕하세요 오늘은 초간단 계란볶음밥을 만들어볼게요.'},
            {'id': 2, 'start_ms': 4000, 'end_ms': 8500, 'text': '대파 한 대를 송송 썰어서 파기름 준비를 합니다.'},
            {'id': 3, 'start_ms': 8500, 'end_ms': 13000, 'text': '팬에 식용유 세 큰술을 두르고 중불에서 파를 볶아주세요.'},
            {'id': 4, 'start_ms': 13000, 'end_ms': 18000, 'text': '간장 한 큰술을 팬 가장자리에 눌러 태우듯 부어줍니다.'},
            {'id': 5, 'start_ms': 18000, 'end_ms': 23000, 'text': '찬밥 한 공기와 계란 두 개를 넣고 센불에서 빠르게 볶아주세요.'},
            {'id': 6, 'start_ms': 23000, 'end_ms': 28000, 'text': '마지막에 후추 톡톡 뿌리고 참기름 반 큰술로 마무리합니다.'},
            {'id': 7, 'start_ms': 28000, 'end_ms': 33000, 'text': '와 한 입 먹자마자 불향이 미쳤네요 진짜 밥도둑이에요!'},
        ]

    def test_text_overlap_score_handles_korean_spacing_and_rejects_unrelated_polite_endings(self):
        from tests import recipe_compressor_benchmark as bench

        similar = bench.text_overlap_score(
            '양파를 얇게 채 썰어주세요',
            '양파 얇게 채썰고 대파도 썰어요',
        )
        self.assertGreaterEqual(similar, 0.35)

        noisy = bench.text_overlap_score(
            '[음악] 와 이거 진짜 밥도둑이네요!',
            '와 이거 진짜 밥도둑이에요',
        )
        self.assertGreaterEqual(noisy, 0.7)

        unrelated = bench.text_overlap_score(
            '양파를 얇게 채 썰어주세요',
            '간장 두 큰술을 넣어주세요',
        )
        self.assertLess(unrelated, 0.35)

        tiny_fragment = bench.text_overlap_score('네', '양파를 얇게 채 썰어 네모나게 둡니다')
        self.assertLess(tiny_fragment, 0.35)

    def test_evaluate_hook_hit_top3_top10_and_mapped_time(self):
        from tests import recipe_compressor_benchmark as bench

        orig = self._orig_segments()
        short_cues = [
            {'id': 1, 'start_ms': 0, 'end_ms': 4200, 'text': '와 한 입 먹자마자 불향이 미쳤네요 진짜 밥도둑!'},
            {'id': 2, 'start_ms': 7200, 'end_ms': 11500, 'text': '대파 한 대를 송송 썰어줍니다.'},
        ]

        # Hit at rank 1 -> both top3 and top10
        hooks_top1 = [
            {'start_id': 7, 'end_id': 7, 'score': 95, 'kind': 'tasting_reaction'},
            {'start_id': 1, 'end_id': 1, 'score': 80, 'kind': 'promise_recommendation'},
        ]
        res_top1 = bench.evaluate_hook_hit(short_cues, orig, hooks_top1)
        self.assertTrue(res_top1['hit_top10'])
        self.assertTrue(res_top1['hit_top3'])
        self.assertEqual(res_top1['best_rank'], 1)
        self.assertIsNone(res_top1['failure_category'])

        # Hit at rank 4 -> top10 True, top3 False
        hooks_rank4 = [
            {'start_id': 1, 'end_id': 1, 'score': 95, 'kind': 'promise_recommendation'},
            {'start_id': 2, 'end_id': 2, 'score': 90, 'kind': 'emotion_curiosity'},
            {'start_id': 3, 'end_id': 3, 'score': 85, 'kind': 'emotion_curiosity'},
            {'start_id': 7, 'end_id': 7, 'score': 80, 'kind': 'tasting_reaction'},
        ]
        res_rank4 = bench.evaluate_hook_hit(short_cues, orig, hooks_rank4)
        self.assertTrue(res_rank4['hit_top10'])
        self.assertFalse(res_rank4['hit_top3'])
        self.assertEqual(res_rank4['best_rank'], 4)

        # Low-lexical-overlap, time-overlapping candidate hits via mapped_original time-overlap fallback
        self.assertLess(
            bench.text_overlap_score(short_cues[0]['text'], '완성 플레이팅 시식 장면'),
            bench.OVERLAP_THRESHOLD,
        )
        hooks_time_fallback = [
            {
                'start_id': 99,
                'end_id': 99,
                'start': 28.5,
                'end': 32.5,
                'text': '완성 플레이팅 시식 장면',
                'score': 90,
                'kind': 'tasting_reaction',
            },
        ]
        res_time_hit = bench.evaluate_hook_hit(short_cues, orig, hooks_time_fallback)
        self.assertTrue(res_time_hit['hit_top10'])
        self.assertTrue(res_time_hit['hit_top3'])
        self.assertEqual(res_time_hit['best_rank'], 1)
        self.assertTrue(res_time_hit['mapped_original']['matched'])
        self.assertAlmostEqual(res_time_hit['mapped_original']['start_s'], 28.0)
        self.assertAlmostEqual(res_time_hit['mapped_original']['end_s'], 33.0)

        # Same low-lexical-overlap text at a non-overlapping time does not match
        hooks_time_miss = [
            {
                'start_id': 99,
                'end_id': 99,
                'start': 1.0,
                'end': 3.0,
                'text': '완성 플레이팅 시식 장면',
                'score': 90,
                'kind': 'tasting_reaction',
            },
        ]
        res_time_miss = bench.evaluate_hook_hit(short_cues, orig, hooks_time_miss)
        self.assertFalse(res_time_miss['hit_top10'])

        # 2-segment window search does not drift threshold when multiple windows beat single-seg best
        segs_2win = [
            {'id': 1, 'start_ms': 0, 'end_ms': 2000, 'text': '오늘 저녁은 불향 가득한 삼겹살 대파 마늘 양파 재료를 넉넉히 준비합니다'},
            {'id': 2, 'start_ms': 2000, 'end_ms': 4000, 'text': '여기에 김치볶음밥 간장 설탕 계란 양념을 듬뿍 넣어 잘 섞어줍니다'},
            {'id': 3, 'start_ms': 4000, 'end_ms': 6000, 'text': '팬에 불향 가득한 삼겹살 대파 마늘 양파 향을 충분히 강불로 내어줍니다'},
            {'id': 4, 'start_ms': 6000, 'end_ms': 8000, 'text': '이제 김치볶음밥 간장 설탕 계란 노른자 향을 더해 마무리합니다'},
        ]
        mapped_2win = bench.map_cue_to_original(
            '불향 가득한 삼겹살 김치볶음밥 대파 마늘 양파 간장 설탕 계란 노른자 참기름 완성 레시피',
            segs_2win,
        )
        self.assertEqual(mapped_2win['ids'], [3, 4])
        self.assertTrue(mapped_2win['matched'])

    def test_evaluate_hook_hit_failure_categories(self):
        from tests import recipe_compressor_benchmark as bench

        orig = self._orig_segments()

        # Visual-only / unspoken hook not present anywhere in original captions
        short_unspoken = [
            {'id': 1, 'start_ms': 0, 'end_ms': 3500, 'text': '편의점 신상 소스로 3분 만에 끝내는 야식'},
        ]
        res_unspoken = bench.evaluate_hook_hit(
            short_unspoken,
            orig,
            [{'start_id': 7, 'end_id': 7, 'score': 95, 'kind': 'tasting_reaction'}],
        )
        self.assertFalse(res_unspoken['hit_top10'])
        self.assertEqual(res_unspoken['failure_category'], 'visual_only_or_unspoken')

        # Over-compression: present in raw_hooks, dropped from final hooks
        short_spoken = [
            {'id': 1, 'start_ms': 0, 'end_ms': 4000, 'text': '와 한 입 먹자마자 불향이 미쳤네요 진짜 밥도둑이에요'},
        ]
        res_over = bench.evaluate_hook_hit(
            short_spoken,
            orig,
            predicted_hooks=[{'start_id': 1, 'end_id': 1, 'score': 80, 'kind': 'promise_recommendation'}],
            raw_hooks=[{'start_id': 7, 'end_id': 7, 'score': 70, 'kind': 'tasting_reaction'}],
        )
        self.assertFalse(res_over['hit_top10'])
        self.assertEqual(res_over['failure_category'], 'over_compression')

    def test_evaluate_recipe_recall_and_failure_breakdown(self):
        from tests import recipe_compressor_benchmark as bench

        orig = self._orig_segments()
        short_cues = [
            # 0-7s opening hook (excluded from recipe body)
            {'id': 1, 'start_ms': 0, 'end_ms': 4500, 'text': '와 불향이 미쳤네요 진짜 밥도둑!'},
            # Covered by final predicted recipes (seg 2, 3, 5)
            {'id': 2, 'start_ms': 7200, 'end_ms': 11000, 'text': '대파 한 대를 송송 썰어서 준비해요.'},
            {'id': 3, 'start_ms': 11000, 'end_ms': 15000, 'text': '식용유 세 큰술 두르고 중불에서 파를 볶아주세요.'},
            # Dropped by 180s compression (in raw_recipes seg 4, missing from final)
            {'id': 4, 'start_ms': 15000, 'end_ms': 19500, 'text': '간장 한 큰술을 팬 가장자리에 눌러 태우듯 부어줍니다.'},
            # Spoken in original (seg 6) but missed by extractor
            {'id': 5, 'start_ms': 19500, 'end_ms': 23500, 'text': '마지막에 후추 톡톡 뿌리고 참기름 반 큰술로 마무리합니다.'},
            # Unspoken in original (Short-only voiceover)
            {'id': 6, 'start_ms': 23500, 'end_ms': 27000, 'text': '도시락 반찬으로 싸가도 정말 깔끔합니다.'},
            # CTA outro near end (excluded from recipe body)
            {'id': 7, 'start_ms': 27000, 'end_ms': 30000, 'text': '구독과 좋아요 알림 설정 부탁드립니다.'},
        ]

        final_recipes = [
            {'start_id': 2, 'end_id': 3, 'kind': 'prep', 'priority': 'essential'},
            {'start_id': 5, 'end_id': 5, 'kind': 'cook', 'priority': 'essential'},
        ]
        raw_recipes = [
            {'start_id': 2, 'end_id': 4, 'kind': 'cook', 'priority': 'essential'},
            {'start_id': 5, 'end_id': 5, 'kind': 'cook', 'priority': 'essential'},
        ]

        res = bench.evaluate_recipe_recall(
            short_cues=short_cues,
            original_segments=orig,
            predicted_recipes=final_recipes,
            raw_recipes=raw_recipes,
        )
        # Body cues are id 2, 3, 4, 5, 6 (5 cues; id 1 is hook, id 7 is CTA outro)
        self.assertEqual(res['total_body_cues'], 5)
        self.assertEqual(res['covered_body_cues'], 2)
        self.assertAlmostEqual(res['recall'], 0.4, places=4)
        self.assertEqual(res['spoken_body_cues'], 4)
        self.assertAlmostEqual(res['spoken_recall'], 0.5, places=4)
        self.assertEqual(res['failures']['over_compression'], 1)
        self.assertEqual(res['failures']['llm_miss'], 1)
        self.assertEqual(res['failures']['visual_only_or_unspoken'], 1)
        self.assertEqual(res['failures']['subtitle_miss'], 0)

    def test_aggregate_and_select_diverse_pairs(self):
        from tests import recipe_compressor_benchmark as bench

        items = [
            {'status': 'uploaded', 'dish_title': 'A1', 'source': {'url': 'https://youtu.be/aaaaaaaaaaa', 'channel': 'ChA'}, 'platforms': {'youtube': {'url': 'https://youtube.com/shorts/11111111111'}}},
            {'status': 'uploaded', 'dish_title': 'A2', 'source': {'url': 'https://youtu.be/bbbbbbbbbbb', 'channel': 'ChA'}, 'platforms': {'youtube': {'url': 'https://youtube.com/shorts/22222222222'}}},
            {'status': 'uploaded', 'dish_title': 'B1', 'source': {'url': 'https://youtu.be/ccccccccccc', 'channel': 'ChB'}, 'platforms': {'youtube': {'url': 'https://youtube.com/shorts/33333333333'}}},
            {'status': 'ready', 'dish_title': 'Skip', 'source': {'url': 'https://youtu.be/ddddddddddd', 'channel': 'ChC'}, 'platforms': {'youtube': {'url': 'https://youtube.com/shorts/44444444444'}}},
            {'status': 'uploaded', 'dish_title': 'C1', 'source': {'url': 'https://youtu.be/eeeeeeeeeee', 'channel': 'ChC'}, 'platforms': {'youtube': {'url': 'https://youtube.com/shorts/55555555555'}}},
        ]
        ordered = bench.order_diverse_candidates(items)
        self.assertEqual(len(ordered), 4)
        # First 3 entries should come from 3 distinct channels before repeating ChA
        self.assertEqual(len({x['channel'] for x in ordered[:3]}), 3)

        summary = bench.aggregate_benchmark_results([
            {
                'hook': {'hit_top10': True, 'hit_top3': True, 'failure_category': None},
                'recipe': {
                    'recall': 0.9, 'spoken_recall': 0.95, 'total_body_cues': 10,
                    'covered_body_cues': 9, 'spoken_body_cues': 10, 'covered_spoken_cues': 9,
                    'failures': {'subtitle_miss': 0, 'over_compression': 1, 'visual_only_or_unspoken': 0, 'llm_miss': 0},
                },
                'recipe_duration_s': 140.0,
            },
            {
                'hook': {'hit_top10': False, 'hit_top3': False, 'failure_category': 'visual_only_or_unspoken'},
                'recipe': {
                    'recall': 0.7, 'spoken_recall': 0.85, 'total_body_cues': 10,
                    'covered_body_cues': 7, 'spoken_body_cues': 8, 'covered_spoken_cues': 7,
                    'failures': {'subtitle_miss': 1, 'over_compression': 0, 'visual_only_or_unspoken': 2, 'llm_miss': 0},
                },
                'recipe_duration_s': 160.0,
            },
        ])
        self.assertEqual(summary['sample_count'], 2)
        self.assertAlmostEqual(summary['hook_top10_rate'], 0.5)
        self.assertAlmostEqual(summary['hook_top3_rate'], 0.5)
        self.assertAlmostEqual(summary['recipe_recall_mean'], 0.8)
        self.assertAlmostEqual(summary['recipe_recall_micro'], 0.8)
        self.assertAlmostEqual(summary['avg_recipe_duration_s'], 150.0)
        self.assertFalse(summary['meets_hook_baseline'])
        self.assertTrue(summary['meets_recipe_baseline'])
        self.assertEqual(summary['recipe_failures']['over_compression'], 1)
        self.assertEqual(summary['recipe_failures']['visual_only_or_unspoken'], 2)
        self.assertEqual(summary['hook_failures']['visual_only_or_unspoken'], 1)






