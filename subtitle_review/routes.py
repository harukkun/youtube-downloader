"""HTTP boundary for the subtitle review. Local-only: it rewrites CapCut projects on this Mac."""
import ipaddress
import math
import os
import threading
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, current_app, jsonify, request, send_file

from .draft import Conflict
from .service import Service

PROXY_HEADERS = ('X-Forwarded-For', 'X-Forwarded-Host', 'Forwarded', 'X-Real-IP')


def local_request():
    if os.environ.get('APP_PUBLIC_ORIGIN') or any(h in request.headers for h in PROXY_HEADERS):
        return False
    try:
        return ipaddress.ip_address((request.remote_addr or '').split('%')[0]).is_loopback
    except ValueError:
        return False


def install(app, host):
    bp = Blueprint('subtitle_review', __name__, url_prefix='/api/subtitle-review')
    services, lock = {}, threading.Lock()

    def service():
        root = str(current_app.config.get('SUBTITLE_REVIEW_DATA_DIR') or os.environ.get('SUBTITLE_REVIEW_DATA_DIR')
                   or Path.home() / '.youtube-downloader/subtitle-review')
        with lock:
            if root not in services:
                services[root] = Service(root, lambda *a: host['llm_structured'](*a), lambda: host['get_subtitle_review_settings']())
            return services[root]

    @bp.before_request
    def guard():
        if not local_request():
            return jsonify(error='자막 검수는 CapCut이 설치된 이 컴퓨터에서 직접 접속할 때만 사용할 수 있습니다.'), 403
        if request.method not in ('GET', 'HEAD', 'OPTIONS'):
            origin = request.headers.get('Origin')
            if (origin and urlsplit(origin).netloc != request.host) or request.headers.get('Sec-Fetch-Site') == 'cross-site':
                return jsonify(error='앱 페이지에서 다시 시도해주세요.'), 403

    def guarded(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Conflict as e:
                return jsonify(error=str(e), code='conflict'), 409
            except FileNotFoundError as e:
                return jsonify(error=str(e)), 404
            except (ValueError, TypeError, KeyError) as e:
                return jsonify(error=str(e)), 400
            except OSError as e:
                return jsonify(error='파일 접근에 실패했습니다: ' + str(e)), 400
        return wrapper

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('JSON 객체가 필요합니다.')
        return data

    def number(name):
        try:
            value = float(request.args.get(name, ''))
        except ValueError:
            raise ValueError('시간은 초 단위 숫자여야 합니다.')
        if not math.isfinite(value) or value < 0:
            raise ValueError('시간은 0 이상이어야 합니다.')
        return value

    @bp.get('/projects')
    @guarded
    def projects():
        root, items = service().projects()
        return jsonify(root=root, projects=items)

    @bp.get('/jobs')
    @guarded
    def history():
        s = service()
        states = []
        for path in (s.store.root / 'jobs').glob('*/state.json'):
            try:
                state = s.get(path.parent.name)
            except (FileNotFoundError, ValueError):
                continue
            states.append({k: state.get(k) for k in ('id', 'project', 'status', 'created', 'message')})
        return jsonify(jobs=sorted(states, key=lambda x: x['created'], reverse=True)[:30])

    @bp.post('/jobs')
    @guarded
    def create():
        s = service()
        return jsonify(s.public(s.create(body()))), 202

    @bp.get('/jobs/<ident>')
    @guarded
    def get(ident):
        s = service()
        return jsonify(s.public(s.get(ident)))

    @bp.post('/jobs/<ident>/cancel')
    @guarded
    def cancel(ident):
        service().cancel(ident)
        return jsonify(ok=True)

    @bp.post('/jobs/<ident>/apply')
    @guarded
    def apply(ident):
        items = body().get('items')
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise ValueError('적용할 항목 목록이 필요합니다.')
        s = service()
        result = s.apply(ident, items)
        return jsonify(result=result, job=s.public(s.get(ident)))

    @bp.get('/jobs/<ident>/clip')
    @guarded
    def clip(ident):
        start, end = number('start'), number('end')
        if not 0 < end - start <= 30:
            raise ValueError('재생 구간은 30초 이내여야 합니다.')
        return send_file(service().clip(ident, start, end), mimetype='audio/wav', max_age=3600)

    @bp.get('/jobs/<ident>/frame')
    @guarded
    def frame(ident):
        return send_file(service().frame(ident, number('t')), mimetype='image/jpeg', max_age=3600)

    @bp.delete('/jobs/<ident>')
    @guarded
    def delete(ident):
        service().remove(ident)
        return jsonify(ok=True)

    app.register_blueprint(bp)
