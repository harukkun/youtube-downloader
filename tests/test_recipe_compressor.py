import json
import tempfile
import time
import unittest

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
