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
