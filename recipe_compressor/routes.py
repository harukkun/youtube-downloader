"""HTTP routes and same-origin POST guard for the recipe compressor workflow."""
import mimetypes
import os
import subprocess
import threading
import time
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, render_template, request, send_file

from .service import Service
from .store import valid_id


def install(
    app,
    llm,
    settings_fn,
    *,
    default_download_dir_fn=None,
    choose_folder_fn=None,
    reveal_path_fn=None,
):
    """Register the recipe compressor blueprint on the Flask application."""
    bp = Blueprint('recipe_compressor', __name__)
    services: dict[str, Service] = {}
    last_cleanups: dict[str, float] = {}
    lock = threading.Lock()

    def service() -> Service:
        root = str(
            current_app.config.get('RECIPE_COMPRESSOR_DATA_DIR')
            or os.environ.get('RECIPE_COMPRESSOR_DATA_DIR')
            or Path.home() / '.youtube-downloader' / 'recipe-compressor'
        )
        now = time.time()
        should_cleanup = False
        with lock:
            if root not in services:
                services[root] = Service(
                    root,
                    llm,
                    settings_fn,
                    default_download_dir_fn=default_download_dir_fn,
                )
                last_cleanups[root] = now
            elif now - last_cleanups.get(root, 0.0) > 3600:
                last_cleanups[root] = now
                should_cleanup = True
            svc = services[root]
        if should_cleanup:
            svc.store.cleanup()
        return svc

    @bp.before_request
    def same_origin():
        if request.method == 'POST':
            origin = request.headers.get('Origin')
            if (
                (origin and urlsplit(origin).netloc != request.host)
                or request.headers.get('Sec-Fetch-Site') == 'cross-site'
            ):
                return jsonify(error='앱 페이지에서 다시 시도해주세요.'), 403

    def guarded(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except FileNotFoundError as exc:
                return jsonify(error=str(exc)), 404
            except (ValueError, TypeError, KeyError) as exc:
                return jsonify(error=str(exc)), 400
            except subprocess.TimeoutExpired:
                return jsonify(
                    error='캡컷 실행 응답이 늦습니다. 캡컷을 직접 실행한 뒤 다시 시도해주세요.'
                ), 504
            except OSError as exc:
                return jsonify(error='파일 접근 또는 프로그램 실행에 실패했습니다: ' + str(exc)), 400

        return wrapper

    def body(required: bool = True) -> dict:
        data = request.get_json(silent=True)
        if data is None and not required and not request.get_data(cache=True):
            return {}
        if not isinstance(data, dict):
            raise ValueError('올바른 요청 데이터가 필요합니다.')
        return data

    @bp.get('/recipe-compressor')
    def page():
        return render_template('recipe_compressor.html')

    @bp.get('/api/recipe-compressor/settings')
    @guarded
    def get_settings():
        svc = service()
        return jsonify(
            download_dir=svc.get_download_dir(),
            default_dir=str(svc.default_download_dir()),
        )

    @bp.post('/api/recipe-compressor/settings')
    @guarded
    def update_settings():
        data = body()
        raw_dir = data.get('download_dir', '')
        if raw_dir is None:
            raw_dir = ''
        if not isinstance(raw_dir, str):
            raise ValueError('다운로드 저장 경로 형식이 올바르지 않습니다.')
        saved = service().set_download_dir(raw_dir)
        return jsonify(ok=True, download_dir=saved)

    @bp.post('/api/recipe-compressor/choose-folder')
    @guarded
    def choose_folder():
        if not callable(choose_folder_fn):
            raise ValueError('폴더 선택 창을 사용할 수 없는 환경입니다. 경로를 직접 입력해 주세요.')
        svc = service()
        current_dir = svc.get_download_dir()
        initial = Path(current_dir) if current_dir and Path(current_dir).is_dir() else svc.default_download_dir()
        chosen = choose_folder_fn(initial)
        if chosen is None:
            return jsonify(cancelled=True)
        saved = svc.set_download_dir(str(chosen))
        return jsonify(ok=True, download_dir=saved)

    @bp.post('/api/recipe-compressor/open-folder')
    @guarded
    def open_folder():
        if not callable(reveal_path_fn):
            raise ValueError('폴더 열기를 사용할 수 없는 환경입니다.')
        data = body(required=False)
        svc = service()
        configured = svc.get_download_dir()
        base_dir = Path(configured) if configured else svc.default_download_dir()
        target = base_dir
        raw_path = data.get('path')
        if isinstance(raw_path, str) and raw_path.strip():
            candidate = Path(raw_path.strip()).expanduser()
            if candidate.is_absolute() and candidate.exists():
                try:
                    if candidate.resolve().is_relative_to(base_dir.resolve()):
                        target = candidate
                except OSError:
                    pass
        reveal_path_fn(target)
        return jsonify(ok=True, opened=str(target))

    @bp.get('/api/recipe-compressor/jobs')
    @guarded
    def list_jobs():
        return jsonify(jobs=service().list_jobs())

    @bp.post('/api/recipe-compressor/jobs')
    @guarded
    def create_job():
        data = body()
        state = service().create_job(data.get('url', ''), data.get('project_title', ''))
        return jsonify(state), 202

    @bp.get('/api/recipe-compressor/jobs/<ident>')
    @guarded
    def get_job(ident):
        return jsonify(service().get_job(valid_id(ident)))

    @bp.post('/api/recipe-compressor/jobs/<ident>/cancel')
    @guarded
    def cancel_job(ident):
        service().cancel(valid_id(ident))
        return jsonify(ok=True)

    @bp.post('/api/recipe-compressor/jobs/<ident>/candidates')
    @guarded
    def update_candidates(ident):
        data = body()
        state = service().update_candidates(
            valid_id(ident),
            hooks=data.get('hooks'),
            recipes=data.get('recipes'),
            project_title=data.get('project_title'),
        )
        return jsonify(state)

    @bp.post('/api/recipe-compressor/jobs/<ident>/manual-clip')
    @guarded
    def add_manual_clip(ident):
        data = body()
        state = service().add_manual_clip(
            valid_id(ident),
            data.get('group', ''),
            data.get('start'),
            data.get('end'),
            text=data.get('text', ''),
        )
        return jsonify(state)

    @bp.post('/api/recipe-compressor/jobs/<ident>/reference')
    @guarded
    def update_reference(ident):
        data = body()
        ref_text = data.get('reference_text', '')
        if ref_text is None:
            ref_text = ''
        if not isinstance(ref_text, str):
            raise ValueError('참고 레시피 텍스트 형식이 올바르지 않습니다.')
        state = service().update_reference_and_recheck(valid_id(ident), ref_text)
        return jsonify(state), 202

    @bp.post('/api/recipe-compressor/jobs/<ident>/export')
    @guarded
    def export_job(ident):
        data = body(required=False)
        include_source = data.get('include_source', False)
        if not isinstance(include_source, bool):
            raise ValueError('원본 영상 포함 옵션 값이 올바르지 않습니다.')
        state = service().start_export(
            valid_id(ident),
            project_title=data.get('project_title'),
            include_source=include_source,
        )
        return jsonify(state), 202

    @bp.post('/api/recipe-compressor/jobs/<ident>/open-capcut')
    @guarded
    def open_capcut(ident):
        result = service().open_capcut(valid_id(ident))
        return jsonify(ok=True, **result)

    @bp.get('/api/recipe-compressor/jobs/<ident>/video')
    @guarded
    def stream_video(ident):
        path = service().source_video_path(valid_id(ident))
        mimetype = mimetypes.guess_type(path.name)[0] or 'video/mp4'
        return send_file(path, mimetype=mimetype, conditional=True)

    @bp.get('/api/recipe-compressor/jobs/<ident>/clips/<filename>')
    @guarded
    def download_clip(ident, filename):
        path = service().clip_file_path(valid_id(ident), filename)
        return send_file(path, as_attachment=True, download_name=path.name)

    @bp.get('/api/recipe-compressor/jobs/<ident>/zip')
    @guarded
    def download_zip(ident):
        path = service().zip_file_path(valid_id(ident))
        return send_file(path, as_attachment=True, download_name='clips.zip')

    @bp.get('/api/recipe-compressor/jobs/<ident>/draft')
    @guarded
    def download_draft(ident):
        path = service().draft_json_path(valid_id(ident))
        return send_file(path, as_attachment=True, download_name='draft_content.json')

    @bp.get('/api/recipe-compressor/jobs/<ident>/source')
    @guarded
    def download_exported_source(ident):
        path = service().exported_source_path(valid_id(ident))
        return send_file(path, as_attachment=True, download_name=path.name)

    @bp.post('/api/recipe-compressor/jobs/<ident>/save')
    @guarded
    def save_export_item(ident):
        data = body()
        kind = data.get('kind', '')
        filename = data.get('filename')
        directory = data.get('directory')
        if not isinstance(kind, str) or not kind:
            raise ValueError('저장할 파일 종류를 지정해 주세요.')
        if filename is not None and not isinstance(filename, str):
            raise ValueError('잘못된 파일명입니다.')
        if directory is not None and not isinstance(directory, str):
            raise ValueError('다운로드 저장 경로 형식이 올바르지 않습니다.')
        result = service().save_export_file(
            valid_id(ident),
            kind,
            filename=filename,
            directory=directory,
        )
        return jsonify(ok=True, **result)

    app.register_blueprint(bp)
