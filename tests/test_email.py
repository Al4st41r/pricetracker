"""Unit tests for the SMTP-backed send_email() and the price-alert integration."""

import smtplib

import pytest

import app as app_module
from app import TrackedItem, User, db

# Reuse the `user` fixture and `_make_item` helper from the alerts tests.
from tests.test_security_and_alerts import _make_item, user  # noqa: F401

SMTP_VARS = (
    'SMTP_HOST', 'SMTP_PORT', 'SMTP_SECURITY', 'SMTP_USERNAME',
    'SMTP_PASSWORD', 'SMTP_SENDER', 'SMTP_TIMEOUT',
)


@pytest.fixture(autouse=True)
def clean_smtp_env(monkeypatch):
    """Start every test with no SMTP configuration from the environment or .env."""
    for name in SMTP_VARS:
        monkeypatch.delenv(name, raising=False)


class FakeServer:
    """Records the calls made on an smtplib connection."""

    def __init__(self, kind, args, kwargs, log, fail_on=None):
        self.kind = kind
        self.args = args
        self.kwargs = kwargs
        self.calls = []
        self.messages = []
        self.fail_on = fail_on
        log.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.calls.append('quit')
        return False

    def starttls(self, **kwargs):
        self.calls.append('starttls')

    def login(self, username, password):
        self.calls.append(('login', username, password))

    def send_message(self, msg):
        if self.fail_on == 'send_message':
            raise smtplib.SMTPException('rejected')
        self.calls.append('send_message')
        self.messages.append(msg)


class _ConnectionLog(list):
    """List of FakeServer connections that also carries shared failure state."""
    state = None


@pytest.fixture()
def fake_smtp(monkeypatch):
    """Replace smtplib.SMTP / SMTP_SSL as seen by the app module; return the connection log."""
    log = _ConnectionLog()
    state = {'fail_on': None}

    def make(kind):
        def factory(*args, **kwargs):
            if state['fail_on'] == 'connect':
                raise OSError('connection refused')
            return FakeServer(kind, args, kwargs, log, state['fail_on'])
        return factory

    monkeypatch.setattr(app_module.smtplib, 'SMTP', make('SMTP'))
    monkeypatch.setattr(app_module.smtplib, 'SMTP_SSL', make('SMTP_SSL'))
    log.state = state
    return log


@pytest.fixture()
def smtp(fake_smtp):
    """Convenience wrapper allowing `smtp.fail_on = ...`."""
    class Handle:
        connections = fake_smtp

        @property
        def fail_on(self):
            return fake_smtp.state['fail_on']

        @fail_on.setter
        def fail_on(self, value):
            fake_smtp.state['fail_on'] = value
    return Handle()


def test_no_host_returns_false_without_connecting(smtp):
    assert app_module.send_email('a@example.com', 'Subject', 'Body') is False
    assert smtp.connections == []


def test_starttls_path(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_PORT', '587')
    monkeypatch.setenv('SMTP_USERNAME', 'bot@example.com')
    monkeypatch.setenv('SMTP_PASSWORD', 's3cret')

    assert app_module.send_email('to@example.com', 'Price Alert', 'It dropped!') is True

    assert len(smtp.connections) == 1
    server = smtp.connections[0]
    assert server.kind == 'SMTP'
    assert server.args[:2] == ('mail.example.com', 587)
    assert server.calls[:3] == ['starttls', ('login', 'bot@example.com', 's3cret'), 'send_message']
    msg = server.messages[0]
    assert msg['From'] == 'bot@example.com'  # sender defaults to the username
    assert msg['To'] == 'to@example.com'
    assert msg['Subject'] == 'Price Alert'
    assert msg.get_content().strip() == 'It dropped!'


def test_explicit_sender_overrides_username(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_USERNAME', 'bot@example.com')
    monkeypatch.setenv('SMTP_SENDER', 'alerts@example.com')
    assert app_module.send_email('to@example.com', 'S', 'B') is True
    assert smtp.connections[0].messages[0]['From'] == 'alerts@example.com'


def test_port_465_uses_ssl_without_starttls(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_PORT', '465')
    monkeypatch.setenv('SMTP_USERNAME', 'bot@example.com')
    monkeypatch.setenv('SMTP_PASSWORD', 'pw')

    assert app_module.send_email('to@example.com', 'S', 'B') is True

    server = smtp.connections[0]
    assert server.kind == 'SMTP_SSL'
    assert server.args[:2] == ('mail.example.com', 465)
    assert 'starttls' not in server.calls
    assert ('login', 'bot@example.com', 'pw') in server.calls
    assert 'send_message' in server.calls


def test_security_none_without_username_skips_starttls_and_login(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'localhost')
    monkeypatch.setenv('SMTP_PORT', '25')
    monkeypatch.setenv('SMTP_SECURITY', 'none')
    monkeypatch.setenv('SMTP_SENDER', 'alerts@example.com')

    assert app_module.send_email('to@example.com', 'S', 'B') is True

    server = smtp.connections[0]
    assert server.kind == 'SMTP'
    assert server.calls == ['send_message', 'quit']


def test_missing_sender_and_username_returns_false(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'localhost')
    monkeypatch.setenv('SMTP_SECURITY', 'none')
    assert app_module.send_email('to@example.com', 'S', 'B') is False
    assert smtp.connections == []


def test_send_message_smtp_exception_returns_false(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_SENDER', 'a@example.com')
    smtp.fail_on = 'send_message'
    assert app_module.send_email('to@example.com', 'S', 'B') is False
    assert len(smtp.connections) == 1


def test_connection_oserror_returns_false(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_SENDER', 'a@example.com')
    smtp.fail_on = 'connect'
    assert app_module.send_email('to@example.com', 'S', 'B') is False


def test_invalid_security_returns_false(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_SENDER', 'a@example.com')
    monkeypatch.setenv('SMTP_SECURITY', 'tls13')
    assert app_module.send_email('to@example.com', 'S', 'B') is False
    assert smtp.connections == []


def test_empty_recipient_returns_false(monkeypatch, smtp):
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_SENDER', 'a@example.com')
    assert app_module.send_email('', 'S', 'B') is False
    assert smtp.connections == []


# --- integration with update_item_price ------------------------------------------------

def _set_notifications(app, user_id, enabled):
    with app.app_context():
        db.session.get(User, user_id).email_notifications = enabled
        db.session.commit()


def _drop_price(app, item_id):
    with app.app_context():
        item = db.session.get(TrackedItem, item_id)
        app_module.update_item_price(item, '£9.50', 'css_selector')
        db.session.commit()


@pytest.mark.parametrize('enabled, expected_messages', [(True, 1), (False, 0)])
def test_price_drop_alert_respects_notification_flag(
        app, user, monkeypatch, smtp, enabled, expected_messages):  # noqa: F811
    monkeypatch.setenv('SMTP_HOST', 'mail.example.com')
    monkeypatch.setenv('SMTP_SENDER', 'alerts@example.com')
    _set_notifications(app, user['id'], enabled)
    try:
        item_id = _make_item(app, user['id'], name='Widget')
        _drop_price(app, item_id)
    finally:
        # Restore the model default in case the user row is reused.
        _set_notifications(app, user['id'], False)

    messages = [m for c in smtp.connections for m in c.messages]
    assert len(messages) == expected_messages
    if enabled:
        assert messages[0]['To'] == f"{user['username']}@example.com"
        assert 'Widget' in messages[0]['Subject']
        assert '9.50' in messages[0].get_content()


# --- optional real end-to-end test against a local SMTP server ------------------------

def test_real_smtp_round_trip(monkeypatch):
    pytest.importorskip('aiosmtpd')
    import socket
    from aiosmtpd.controller import Controller

    received = []

    class Handler:
        async def handle_DATA(self, server, session, envelope):
            received.append(envelope)
            return '250 OK'

    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]

    controller = Controller(Handler(), hostname='127.0.0.1', port=port)
    controller.start()
    try:
        monkeypatch.setenv('SMTP_HOST', '127.0.0.1')
        monkeypatch.setenv('SMTP_PORT', str(port))
        monkeypatch.setenv('SMTP_SECURITY', 'none')
        monkeypatch.setenv('SMTP_SENDER', 'alerts@example.com')
        assert app_module.send_email('to@example.com', 'Real subject', 'Real body') is True
    finally:
        controller.stop()

    assert len(received) == 1
    assert received[0].rcpt_tos == ['to@example.com']
    assert b'Subject: Real subject' in received[0].content
