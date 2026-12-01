"""Static asset cache busting: content-hash query strings and long-lived caching."""

import os
import re
import shutil

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-testing-only')

import pytest  # noqa: E402

import app as app_module  # noqa: E402
from app import app as flask_app  # noqa: E402


@pytest.fixture
def temp_static(tmp_path, monkeypatch):
    static = tmp_path / 'static'
    shutil.copytree(flask_app.static_folder, static)
    monkeypatch.setattr(flask_app, 'static_folder', str(static))
    app_module._static_hash_cache.clear()
    yield static
    app_module._static_hash_cache.clear()


def _static_url(filename):
    with flask_app.test_request_context('/'):
        ctx = {}
        for proc in flask_app.template_context_processors[None]:
            ctx.update(proc())
        return ctx['static_url'](filename)


def test_url_contains_content_hash(temp_static):
    url = _static_url('css/app.css')
    assert re.search(r'[?&]v=[0-9a-f]{8}$', url)


def test_hash_changes_when_content_changes(temp_static):
    before = _static_url('js/main.js')
    with open(temp_static / 'js' / 'main.js', 'a') as fh:
        fh.write('\n// change\n')
    after = _static_url('js/main.js')
    assert before != after


def test_hash_stable_when_only_mtime_changes(temp_static):
    before = _static_url('css/app.css')
    path = temp_static / 'css' / 'app.css'
    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    assert _static_url('css/app.css') == before


def test_missing_file_falls_back_to_app_version(temp_static):
    url = _static_url('css/does-not-exist.css')
    assert url.endswith(f'v={app_module.APP_VERSION}')


def test_versioned_static_is_cached_long_term(temp_static):
    client = flask_app.test_client()
    resp = client.get(_static_url('css/app.css'))
    assert resp.status_code == 200
    assert 'max-age=31536000' in resp.headers['Cache-Control']
    assert 'immutable' in resp.headers['Cache-Control']
    resp.close()


def test_unversioned_static_not_cached_long_term(temp_static):
    client = flask_app.test_client()
    resp = client.get('/static/css/app.css')
    assert resp.status_code == 200
    assert 'max-age=31536000' not in resp.headers.get('Cache-Control', '')
    resp.close()
