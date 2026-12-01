"""Tests for the configurable Playwright page-load timeout and check status."""

import pytest
import requests

import app as app_module
from app import (
    BrowserCheckTimeout,
    PlaywrightTimeoutError,
    TrackedItem,
    db,
    effective_timeout_ms,
    get_playwright_timeout_ms,
)
from tests.test_security_and_alerts import _make_item, client, logged_in, user  # noqa: F401


def test_default_timeout():
    assert get_playwright_timeout_ms({}) == 30000


def test_timeout_from_env():
    assert get_playwright_timeout_ms({'PLAYWRIGHT_TIMEOUT_MS': ' 60000 '}) == 60000


def test_timeout_clamped():
    assert get_playwright_timeout_ms({'PLAYWRIGHT_TIMEOUT_MS': '100'}) == 5000
    assert get_playwright_timeout_ms({'PLAYWRIGHT_TIMEOUT_MS': '9999999'}) == 300000


def test_invalid_timeout_falls_back():
    for bad in ('abc', '30s', '1.5'):
        assert get_playwright_timeout_ms({'PLAYWRIGHT_TIMEOUT_MS': bad}) == 30000


def test_per_item_override(monkeypatch):
    monkeypatch.setenv('PLAYWRIGHT_TIMEOUT_MS', '45000')
    assert effective_timeout_ms(TrackedItem(page_timeout_ms=None)) == 45000
    assert effective_timeout_ms(TrackedItem(page_timeout_ms=90000)) == 90000


class _FailingPage:
    text = ''
    def raise_for_status(self):
        raise requests.exceptions.HTTPError('403')


def _fail_http(monkeypatch):
    monkeypatch.setattr(app_module, 'safe_get', lambda url, **kw: _FailingPage())


def test_timeout_recorded_on_item(app, user, monkeypatch):
    _fail_http(monkeypatch)
    seen = {}

    def fake_browser(url, timeout_ms=None):
        seen['timeout_ms'] = timeout_ms
        raise BrowserCheckTimeout('Page load timed out after 90s')

    monkeypatch.setattr(app_module, 'browser_check_price', fake_browser)
    item_id = _make_item(app, user['id'])
    with app.app_context():
        item = db.session.get(TrackedItem, item_id)
        item.page_timeout_ms = 90000
        app_module.check_item(item)
        assert item.last_check_status == 'timeout'
        assert 'timed out' in item.last_check_error
        assert item.last_checked_at is not None
        assert item.current_price == '20.00'
    assert seen['timeout_ms'] == 90000


def test_browser_check_price_converts_playwright_timeout(monkeypatch):
    class Page:
        def route(self, *a, **kw):
            pass
        def goto(self, *a, **kw):
            raise PlaywrightTimeoutError('Timeout 5000ms exceeded')

    class Browser:
        def new_context(self, **kw):
            return self
        def new_page(self):
            return Page()

    class PW:
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        class chromium:
            @staticmethod
            def launch(**kw):
                return Browser()

    monkeypatch.setattr(app_module, 'sync_playwright', lambda: PW())
    monkeypatch.setattr(app_module, 'validate_public_url', lambda url: None)
    with pytest.raises(BrowserCheckTimeout, match='5s'):
        app_module.browser_check_price('https://93.184.216.34/x', 5000)


def test_failure_and_recovery_recorded(app, user, monkeypatch):
    _fail_http(monkeypatch)
    monkeypatch.setattr(app_module, 'browser_check_price', lambda url, timeout_ms=None: (None, None))
    item_id = _make_item(app, user['id'])
    with app.app_context():
        item = db.session.get(TrackedItem, item_id)
        app_module.check_item(item)
        assert item.last_check_status == 'failed'

    monkeypatch.setattr(app_module, 'send_email', lambda **kw: None)
    monkeypatch.setattr(app_module, 'browser_check_price', lambda url, timeout_ms=None: ('£15.00', '.price'))
    with app.app_context():
        item = db.session.get(TrackedItem, item_id)
        app_module.check_item(item)
        assert item.last_check_status == 'ok'
        assert item.last_check_error is None


def test_unexpected_error_marks_item_failed(app, user, monkeypatch):
    item_id = _make_item(app, user['id'])

    def boom(item):
        raise RuntimeError('boom')

    monkeypatch.setattr(app_module, 'check_item', boom)
    app_module.check_prices()
    with app.app_context():
        assert db.session.get(TrackedItem, item_id).last_check_status == 'failed'


def test_status_exposed_and_override_editable(app, logged_in, user):
    item_id = _make_item(app, user['id'])
    with app.app_context():
        item = db.session.get(TrackedItem, item_id)
        item.last_check_status = 'timeout'
        item.last_check_error = 'Page load timed out after 30s'
        db.session.commit()

    data = {i['id']: i for i in logged_in.get('/get_tracked_items').get_json()}[item_id]
    assert data['Last Check Status'] == 'timeout'
    assert data['Page Timeout Ms'] is None

    form = {'id': item_id, 'product_name': 'Widget', 'target_price': '10'}
    assert logged_in.post('/update_item', data={**form, 'page_timeout_seconds': '60'}).status_code == 200
    with app.app_context():
        assert db.session.get(TrackedItem, item_id).page_timeout_ms == 60000

    for bad in ('2', '301', 'abc'):
        assert logged_in.post('/update_item', data={**form, 'page_timeout_seconds': bad}).status_code == 400

    assert logged_in.post('/update_item', data={**form, 'page_timeout_seconds': ''}).status_code == 200
    with app.app_context():
        assert db.session.get(TrackedItem, item_id).page_timeout_ms is None
