"""Atomic, disk-backed job store with CapCut-safe media cleanup."""
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path


def uid() -> str:
    """Return a 32-character lowercase hexadecimal identifier."""
    return uuid.uuid4().hex


def valid_id(value: str) -> str:
    """Validate that value is a 32-character lowercase hex identifier."""
    if not isinstance(value, str) or not re.fullmatch(r'[a-f0-9]{32}', value):
        raise ValueError('잘못된 작업 식별자입니다.')
    return value


class Store:
    """Thread-safe JSON job store backed by atomic file replacement."""

    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.lock = threading.RLock()
        for name in ('jobs', 'cache'):
            (self.root / name).mkdir(parents=True, exist_ok=True)
        with self.lock:
            for path in (self.root / 'jobs').glob('*/state.json'):
                state = json.loads(path.read_text(encoding='utf-8'))
                if state.get('busy'):
                    state.update(
                        busy=False,
                        status='interrupted',
                        message='서버가 재시작되었습니다. 중단된 단계를 다시 시도해주세요.',
                    )
                    ident = state.get('id') or path.parent.name
                    self.write(ident, state)
        self.cleanup()

    def directory(self, kind: str, ident: str) -> Path:
        """Return the validated directory path for a store item."""
        if not isinstance(kind, str) or not re.fullmatch(r'[a-z][a-z0-9_]*', kind):
            raise ValueError('잘못된 저장소 종류입니다.')
        return self.root / kind / valid_id(ident)

    def read(self, ident: str) -> dict:
        """Read and return the job state dictionary for ident."""
        with self.lock:
            path = self.directory('jobs', ident) / 'state.json'
            if not path.exists():
                raise FileNotFoundError('작업을 찾을 수 없습니다.')
            return json.loads(path.read_text(encoding='utf-8'))

    def _write_state(self, ident: str, payload: dict) -> None:
        payload['updated'] = time.time()
        directory = self.directory('jobs', ident)
        directory.mkdir(parents=True, exist_ok=True)
        temp = directory / f'{uid()}.tmp'
        temp.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')
        os.replace(temp, directory / 'state.json')

    def write(self, ident: str, data: dict) -> None:
        """Atomically persist a job state dictionary and stamp updated."""
        with self.lock:
            self._write_state(ident, dict(data))

    def update(self, ident: str, **changes) -> dict:
        """Merge changes into an existing job state and persist atomically."""
        with self.lock:
            state = self.read(ident)
            state.update(changes)
            self._write_state(ident, state)
            return state

    def list_jobs(self, limit: int = 50) -> list[dict]:
        """Return job states sorted by created timestamp descending."""
        with self.lock:
            jobs = [
                json.loads(path.read_text(encoding='utf-8'))
                for path in (self.root / 'jobs').glob('*/state.json')
            ]
        jobs.sort(key=lambda item: item.get('created', 0), reverse=True)
        if limit is None:
            return jobs
        return jobs[:max(0, limit)]

    def cleanup(self, max_age_seconds: int = 7 * 86400) -> None:
        """Expire temporary media while preserving exports and CapCut sources."""
        cutoff = time.time() - max_age_seconds
        with self.lock:
            for path in (self.root / 'jobs').glob('*/state.json'):
                state = json.loads(path.read_text(encoding='utf-8'))
                if state.get('busy'):
                    continue
                last_used = state.get('last_media_use', state.get('updated', state.get('created', 0)))
                if last_used >= cutoff:
                    continue
                for name in ('audio', 'preview'):
                    shutil.rmtree(path.parent / name, ignore_errors=True)
                if not (state.get('capcut_ready') or state.get('capcut_source_pinned')):
                    shutil.rmtree(path.parent / 'source', ignore_errors=True)
