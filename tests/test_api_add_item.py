"""Unit tests for personal API tokens and the token-authenticated /api/add_item endpoint."""

import itertools
import os
from datetime import datetime, timedelta

import pytest

import app as app_module
from app import PriceHistory, TrackedItem, User, db

_counter = itertools.count()
PUBLIC_URL = 'https://93.184.216.34/product'
RESULT = {'price': '£20.00', 'selector': '.price', 'page_title': 'Widget', 'screenshot': ''}


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def user(app):
    n = next(_counter)
    with app.app_context():
        u = User(username=f'apiuser{n}', email=f'apiuser{n}@example.com')
        u.set_password('pw-12345678')
        db.session.add(u)
        db.session.commit()
        return {'id': u.id, 'username': u.username, 'password': 'pw-12345678'}


@pytest.fixture()
def token(app, user):
    with app.app_context():
        u = db.session.get(User, user['id'])
        tok = app_module.issue_api_token(u)
        db.session.commit()
        return tok


@pytest.fixture()
def logged_in(client, user):
    client.post('/login', data={'username': user['username'], 'password': user['password']})
    return client


@pytest.fixture()
def discovery(monkeypatch):
    """Replace Playwright discovery with a recorder returning RESULT."""
    calls = []

    def fake(url, timeout_ms=None):
        calls.append(url)
        return dict(RESULT)

    monkeypatch.setattr(app_module, 'run_price_discovery', fake)
    return calls


def auth(tok):
    return {'Authorization': f'Bearer {tok}'}


def post(client, tok, payload):
    return client.post('/api/add_item', json=payload, headers=auth(tok))


# --- Token helpers ------------------------------------------------------------------

def test_issue_token_stores_only_hash_and_expiry(app, user, monkeypatch):
    monkeypatch.delenv('API_TOKEN_TTL_DAYS', raising=False)
    with app.app_context():
        u = db.session.get(User, user['id'])
        now = datetime(2026, 1, 1, 12, 0, 0)
        tok = app_module.issue_api_token(u, now=now)
        assert tok.startswith('pt_')
        assert u.api_token_hash != tok
        assert u.api_token_hash == app_module.hash_api_token(tok)
        assert len(u.api_token_hash) == 64
        assert u.api_token_created_at == now
        assert u.api_token_expires_at == now + timedelta(days=90)


def test_regenerating_invalidates_old_token(app, user):
    with app.app_context():
        u = db.session.get(User, user['id'])
        old = app_module.issue_api_token(u)
        db.session.commit()
        new = app_module.issue_api_token(u)
        db.session.commit()
        assert old != new
        assert app_module.user_from_api_token(old) is None
        assert app_module.user_from_api_token(new).id == u.id


def test_ttl_parsing():
    f = app_module.get_api_token_ttl_days
    assert f({}) == 90
    assert f({'API_TOKEN_TTL_DAYS': '30'}) == 30
    assert f({'API_TOKEN_TTL_DAYS': '0'}) == 0
    assert f({'API_TOKEN_TTL_DAYS': 'abc'}) == 90
    assert f({'API_TOKEN_TTL_DAYS': '99999'}) == 3650


def test_zero_ttl_means_no_expiry(app, user, monkeypatch):
    monkeypatch.setenv('API_TOKEN_TTL_DAYS', '0')
    with app.app_context():
        u = db.session.get(User, user['id'])
        app_module.issue_api_token(u)
        assert u.api_token_expires_at is None


def test_user_from_api_token(app, user, token):
    with app.app_context():
        assert app_module.user_from_api_token(token).id == user['id']
        assert app_module.user_from_api_token('pt_wrong') is None
        assert app_module.user_from_api_token('') is None
        assert app_module.user_from_api_token(None) is None
        assert app_module.user_from_api_token(token[3:]) is None
        later = datetime.utcnow() + timedelta(days=91)
        assert app_module.user_from_api_token(token, now=later) is None


@pytest.mark.parametrize('raw, expected', [
    ('£1,299.00', 1299.0),
    ('€4,99', 4.99),
    ('£4.99', 4.99),
    ('', None),
])
def test_parse_price_value(raw, expected):
    assert app_module.parse_price_value(raw) == expected


# --- /api/add_item ------------------------------------------------------------------

def test_missing_token_is_401(client, discovery):
    r = client.post('/api/add_item', json={'url': PUBLIC_URL})
    assert r.status_code == 401
    assert r.get_json()['success'] is False
    assert 'Bearer' in r.headers['WWW-Authenticate']
    assert discovery == []


def test_bad_token_is_401(client, discovery):
    assert post(client, 'pt_nonsense', {'url': PUBLIC_URL}).status_code == 401


def test_session_login_alone_is_401(logged_in, discovery):
    r = logged_in.post('/api/add_item', json={'url': PUBLIC_URL})
    assert r.status_code == 401


def test_valid_token_creates_item(app, client, user, token, discovery):
    r = post(client, token, {'url': PUBLIC_URL})
    assert r.status_code == 201
    body = r.get_json()
    assert body['success'] is True and body['created'] is True
    assert body['item_url']
    item = body['item']
    assert item['current_price'] == '20.00'
    assert item['target_price'] == '18.00'
    assert item['currency'] == 'GBP'
    assert item['name'] == 'Widget'
    assert r.headers['Access-Control-Allow-Origin'] == '*'
    with app.app_context():
        row = db.session.get(TrackedItem, item['id'])
        assert row.user_id == user['id']
        assert row.css_selector == '.price'
        assert PriceHistory.query.filter_by(item_id=row.id).count() == 1


def test_explicit_target_price(client, token, discovery):
    r = post(client, token, {'url': 'https://93.184.216.34/p-target', 'target_price': 15})
    assert r.status_code == 201
    assert r.get_json()['item']['target_price'] == '15.00'


def test_duplicate_url_not_rediscovered(client, token, discovery):
    url = 'https://93.184.216.34/p-dup'
    assert post(client, token, {'url': url}).status_code == 201
    r = post(client, token, {'url': url})
    assert r.status_code == 200
    assert r.get_json()['created'] is False
    assert discovery == [url]


def test_missing_url_is_400(client, token, discovery):
    assert post(client, token, {}).status_code == 400


def test_unsafe_url_is_400(client, token, discovery):
    assert post(client, token, {'url': 'http://127.0.0.1/'}).status_code == 400
    assert discovery == []


def test_url_extracted_from_text(client, token, discovery):
    r = post(client, token, {'url': 'Look at this https://93.184.216.34/p2'})
    assert r.status_code == 201
    assert r.get_json()['item']['url'] == 'https://93.184.216.34/p2'
    assert discovery == ['https://93.184.216.34/p2']


def test_no_price_detected_is_422(client, token, monkeypatch):
    monkeypatch.setattr(app_module, 'run_price_discovery',
                        lambda url, t=None: {'price': None, 'selector': None,
                                             'page_title': 'Nope', 'screenshot': ''})
    r = post(client, token, {'url': 'https://93.184.216.34/p-none'})
    assert r.status_code == 422
    assert r.get_json()['open_url']


def test_discovery_timeout_is_504(client, token, monkeypatch):
    def boom(url, t=None):
        raise app_module.PlaywrightTimeoutError('x')
    monkeypatch.setattr(app_module, 'run_price_discovery', boom)
    r = post(client, token, {'url': 'https://93.184.216.34/p-timeout'})
    assert r.status_code == 504
    assert r.get_json()['open_url']


def test_discovery_error_is_502(client, token, monkeypatch):
    def boom(url, t=None):
        raise RuntimeError('broken')
    monkeypatch.setattr(app_module, 'run_price_discovery', boom)
    r = post(client, token, {'url': 'https://93.184.216.34/p-error'})
    assert r.status_code == 502


def test_options_preflight(client):
    r = client.options('/api/add_item')
    assert r.status_code == 204
    assert r.headers['Access-Control-Allow-Origin'] == '*'
    assert 'Authorization' in r.headers['Access-Control-Allow-Headers']


# --- Settings routes ----------------------------------------------------------------

def test_generate_then_revoke_token(app, logged_in, user, discovery):
    r = logged_in.post('/settings/api_token')
    assert r.status_code == 200
    assert 'no-store' in r.headers['Cache-Control']
    with app.app_context():
        assert db.session.get(User, user['id']).api_token_hash

    with app.app_context():
        u = db.session.get(User, user['id'])
        tok = app_module.issue_api_token(u)
        db.session.commit()
    api = app.test_client()
    assert post(api, tok, {'url': 'https://93.184.216.34/p-rev'}).status_code == 201

    r = logged_in.post('/settings/api_token/revoke')
    assert r.status_code == 302
    assert post(api, tok, {'url': 'https://93.184.216.34/p-rev2'}).status_code == 401
    with app.app_context():
        assert db.session.get(User, user['id']).api_token_hash is None


def test_logged_out_token_generation_redirects(client):
    r = client.post('/settings/api_token')
    assert r.status_code == 302
    assert 'login' in r.headers['Location']


def test_quick_add_page_public(client, app):
    if not os.path.exists(os.path.join(app.root_path, 'templates', 'quick_add.html')):
        pytest.skip('templates/quick_add.html not created yet')
    r = client.get('/quick_add')
    assert r.status_code == 200


# --- /discover_price regression -----------------------------------------------------

def test_discover_price_shape(logged_in, monkeypatch):
    monkeypatch.setattr(app_module, 'run_price_discovery',
                        lambda url, t=None: dict(RESULT, screenshot='abc'))
    r = logged_in.post('/discover_price', json={'url': PUBLIC_URL})
    assert r.status_code == 200
    assert r.get_json() == {'success': True, 'price': '£20.00', 'selector': '.price',
                            'page_title': 'Widget', 'screenshot': 'abc', 'highlighted': False}


def test_discover_price_not_found(logged_in, monkeypatch):
    monkeypatch.setattr(app_module, 'run_price_discovery',
                        lambda url, t=None: {'price': None, 'selector': None,
                                             'page_title': 'Nope', 'screenshot': ''})
    body = logged_in.post('/discover_price', json={'url': PUBLIC_URL}).get_json()
    assert body['success'] is False
    assert body['page_title'] == 'Nope'
