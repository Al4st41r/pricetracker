# app.py

from flask import Flask, render_template, request, jsonify, redirect, url_for, flash
from flask_sqlalchemy import SQLAlchemy
from flask_login import LoginManager, UserMixin, login_user, login_required, logout_user, current_user
from werkzeug.security import generate_password_hash, check_password_hash
import requests
from bs4 import BeautifulSoup
import schedule
import time
import csv
import os
import re
import threading
import base64
import logging
import socket
import ipaddress
import smtplib
import ssl
import hashlib
import hmac
import secrets
import email.utils
from email.message import EmailMessage
from werkzeug.middleware.proxy_fix import ProxyFix
from urllib.parse import urljoin, urlparse
from datetime import datetime, timedelta
from parsers import parsers
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError
from dotenv import load_dotenv

load_dotenv()

APP_VERSION = "0.6.0"

app = Flask(__name__)

_secret_key = os.environ.get('SECRET_KEY')
if not _secret_key:
    raise RuntimeError("SECRET_KEY environment variable is not set. Add it to your .env file.")
app.config['SECRET_KEY'] = _secret_key
INSTANCE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
DEFAULT_DATABASE_PATH = os.path.join(INSTANCE_DIR, 'pricetracker.db')
# DATABASE_URL overrides the default SQLite file. The test suite sets it so
# tests never touch the live database: Flask-SQLAlchemy binds the engine when
# SQLAlchemy(app) runs, so changing the config afterwards has no effect.
_database_url = os.environ.get('DATABASE_URL')
if not _database_url:
    os.makedirs(INSTANCE_DIR, exist_ok=True)
    _database_url = f"sqlite:///{DEFAULT_DATABASE_PATH}"
app.config['SQLALCHEMY_DATABASE_URI'] = _database_url
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['JS_APP_ROOT'] = os.environ.get('JS_APP_ROOT', '/pricetracker')

# Session cookie hardening. Secure is on by default (the site is served over
# HTTPS); set COOKIE_SECURE=0 only for plain-HTTP local development.
_cookie_secure = os.environ.get('COOKIE_SECURE', '1') != '0'
app.config['SESSION_COOKIE_SECURE'] = _cookie_secure
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
app.config['REMEMBER_COOKIE_SECURE'] = _cookie_secure
app.config['REMEMBER_COOKIE_HTTPONLY'] = True
app.config['REMEMBER_COOKIE_SAMESITE'] = 'Lax'

logger = logging.getLogger('pricetracker')

USER_AGENT = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

db = SQLAlchemy(app)
login_manager = LoginManager(app)
login_manager.login_view = 'login'

# --- Database Models ---

class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(150), unique=True, nullable=False)
    email = db.Column(db.String(150), unique=True, nullable=False)
    password_hash = db.Column(db.String(128))
    email_notifications = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    # Personal API token for the bookmarklet and iOS Shortcut. Only a SHA-256
    # hash is stored; the plaintext is shown once, when it is generated.
    api_token_hash = db.Column(db.String(64), index=True)
    api_token_created_at = db.Column(db.DateTime)
    api_token_expires_at = db.Column(db.DateTime)
    items = db.relationship('TrackedItem', backref='owner', lazy=True)

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)

class TrackedItem(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    product_name = db.Column(db.String(200), nullable=False)
    url = db.Column(db.String(500), nullable=False)
    css_selector = db.Column(db.String(500), nullable=False)
    current_price = db.Column(db.String(50))
    target_price = db.Column(db.String(50))
    price_change_status = db.Column(db.String(10))
    currency = db.Column(db.String(10))
    user_id = db.Column(db.Integer, db.ForeignKey('user.id'), nullable=False)
    needs_browser_check = db.Column(db.Boolean, default=False)
    last_check_method = db.Column(db.String(50))
    last_browser_check = db.Column(db.DateTime)
    # Per-item Playwright page-load timeout override (ms); None = PLAYWRIGHT_TIMEOUT_MS
    page_timeout_ms = db.Column(db.Integer)
    # Outcome of the most recent scheduled check: 'ok' | 'timeout' | 'failed'
    last_check_status = db.Column(db.String(20))
    last_check_error = db.Column(db.String(200))
    last_checked_at = db.Column(db.DateTime)

class PriceHistory(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    item_id = db.Column(db.Integer, db.ForeignKey('tracked_item.id'), nullable=False)
    price = db.Column(db.Float, nullable=False)
    recorded_at = db.Column(db.DateTime, default=datetime.utcnow)
    item = db.relationship('TrackedItem', backref=db.backref('history', cascade="all, delete-orphan", lazy=True))

@login_manager.user_loader
def load_user(user_id):
    return User.query.get(int(user_id))




# --- Outbound URL safety (SSRF protection) ---

class UnsafeURLError(ValueError):
    """Raised when a URL is not a public http(s) URL."""

def _is_public_ip(addr):
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    # is_global is False for loopback, private, link-local, reserved and
    # unspecified addresses.
    return ip.is_global and not ip.is_multicast

def validate_public_url(url):
    """Return the URL if it is http(s) and resolves only to public addresses."""
    if not isinstance(url, str):
        raise UnsafeURLError('Invalid URL')
    parsed = urlparse(url.strip())
    if parsed.scheme not in ('http', 'https'):
        raise UnsafeURLError('URL must start with http:// or https://')
    host = parsed.hostname
    if not host:
        raise UnsafeURLError('URL has no host')
    try:
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        infos = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, ValueError):
        raise UnsafeURLError('Host could not be resolved')
    if not infos:
        raise UnsafeURLError('Host could not be resolved')
    for info in infos:
        if not _is_public_ip(info[4][0]):
            raise UnsafeURLError('URL points to a non-public address')
    return url

def safe_get(url, max_redirects=5, **kwargs):
    """requests.get that validates the URL and every redirect hop."""
    kwargs.pop('allow_redirects', None)
    current = url
    for _ in range(max_redirects + 1):
        validate_public_url(current)
        response = requests.get(current, allow_redirects=False, **kwargs)
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get('Location')
            if not location:
                return response
            current = urljoin(current, location)
            continue
        return response
    raise UnsafeURLError('Too many redirects')

def guard_browser_page(page):
    """Block every request Chromium makes to a non-public address (covers redirects)."""
    def handler(route):
        req_url = route.request.url
        if urlparse(req_url).scheme in ('data', 'blob', 'about'):
            return route.continue_()
        try:
            validate_public_url(req_url)
        except UnsafeURLError:
            return route.abort()
        return route.continue_()
    page.route('**/*', handler)

_static_hash_cache = {}

def static_file_hash(filename):
    """Return the first 8 hex characters of the MD5 of a static file's contents.

    Results are memoised against (mtime, size), so the file is only re-hashed
    when it changes on disk. Returns None if the file cannot be read.
    """
    path = os.path.join(app.static_folder, filename)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (st.st_mtime_ns, st.st_size)
    cached = _static_hash_cache.get(path)
    if cached and cached[0] == key:
        return cached[1]
    try:
        with open(path, 'rb') as fh:
            digest = hashlib.md5(fh.read(), usedforsecurity=False).hexdigest()[:8]
    except OSError:
        return None
    _static_hash_cache[path] = (key, digest)
    return digest

@app.context_processor
def static_helpers():
    def static_url(filename):
        """Static URL with a content-hash query string so edits bust browser caches."""
        version = static_file_hash(filename) or APP_VERSION
        return url_for('static', filename=filename, v=version)
    return {'static_url': static_url}

@app.after_request
def cache_versioned_static(response):
    """Versioned static URLs change whenever the content changes, so they can be cached for a year."""
    if request.endpoint == 'static' and request.args.get('v') and response.status_code == 200:
        response.cache_control.public = True
        response.cache_control.max_age = 31536000
        response.cache_control.immutable = True
        response.cache_control.no_cache = None
    return response

def _smtp_settings():
    """Read SMTP settings from the environment. Returns None if SMTP_HOST is unset."""
    host = os.environ.get('SMTP_HOST', '').strip()
    if not host:
        return None
    security = os.environ.get('SMTP_SECURITY', '').strip().lower()
    port = int(os.environ.get('SMTP_PORT') or (465 if security == 'ssl' else 587))
    if not security:
        security = 'ssl' if port == 465 else 'starttls'
    if security not in ('ssl', 'starttls', 'none'):
        raise ValueError(f"SMTP_SECURITY must be ssl, starttls or none, not {security!r}")
    username = os.environ.get('SMTP_USERNAME', '').strip()
    return {
        'host': host,
        'port': port,
        'security': security,
        'username': username,
        'password': os.environ.get('SMTP_PASSWORD', ''),
        'sender': os.environ.get('SMTP_SENDER', '').strip() or username,
        'timeout': float(os.environ.get('SMTP_TIMEOUT') or 20),
    }


def send_email(to, subject, body):
    """Send a plain-text email via SMTP. Returns True on success, False otherwise.

    Never raises: a mail failure must not abort the nightly price check.
    If SMTP_HOST is not configured, the message is logged and not sent.
    """
    if not to:
        logger.warning("send_email: no recipient address; skipping '%s'", subject)
        return False
    try:
        cfg = _smtp_settings()
    except ValueError as e:
        logger.error("send_email: invalid SMTP configuration: %s", e)
        return False
    if cfg is None:
        logger.warning("send_email: SMTP_HOST not set; email to %s not sent (subject: %s)", to, subject)
        return False
    if not cfg['sender']:
        logger.error("send_email: SMTP_SENDER (or SMTP_USERNAME) must be set")
        return False

    msg = EmailMessage()
    msg['From'] = cfg['sender']
    msg['To'] = to
    msg['Subject'] = subject
    msg['Date'] = email.utils.formatdate(localtime=True)
    msg['Message-ID'] = email.utils.make_msgid()
    msg.set_content(body)

    try:
        if cfg['security'] == 'ssl':
            server = smtplib.SMTP_SSL(cfg['host'], cfg['port'], timeout=cfg['timeout'],
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg['host'], cfg['port'], timeout=cfg['timeout'])
        with server:
            if cfg['security'] == 'starttls':
                server.starttls(context=ssl.create_default_context())
            if cfg['username']:
                server.login(cfg['username'], cfg['password'])
            server.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        logger.error("send_email: failed to send to %s via %s:%s: %s", to, cfg['host'], cfg['port'], e)
        return False
    logger.info("send_email: sent '%s' to %s", subject, to)
    return True


def detect_currency(price_str):
    if not isinstance(price_str, str):
        return 'GBP'
    if '€' in price_str:
        return 'EUR'
    if '$' in price_str:
        return 'USD'
    if '£' in price_str:
        return 'GBP'
    return 'GBP' # Default currency

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/about')
def about():
    return render_template('about.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        user = User.query.filter_by(username=request.form.get('username')).first()
        if user is None or not user.check_password(request.form.get('password')):
            flash('Invalid username or password', 'error')
            return redirect(url_for('login'))
        login_user(user, remember=True)
        flash('Logged in successfully!', 'success')
        return redirect(url_for('index'))
    return render_template('login.html')

# Simple in-memory registration rate limit (per client IP, per worker process).
REGISTER_LIMIT = int(os.environ.get('REGISTER_LIMIT', '5'))
REGISTER_WINDOW = 3600  # seconds
_register_attempts = {}

def _register_rate_limited(ip):
    now = time.time()
    recent = [t for t in _register_attempts.get(ip, []) if now - t < REGISTER_WINDOW]
    limited = len(recent) >= REGISTER_LIMIT
    if not limited:
        recent.append(now)
    _register_attempts[ip] = recent
    return limited

_ADDED_COLUMNS = {
    'user': {
        'created_at': 'DATETIME',
        'api_token_hash': 'VARCHAR(64)',
        'api_token_created_at': 'DATETIME',
        'api_token_expires_at': 'DATETIME',
    },
    'tracked_item': {
        'page_timeout_ms': 'INTEGER',
        'last_check_status': 'VARCHAR(20)',
        'last_check_error': 'VARCHAR(200)',
        'last_checked_at': 'DATETIME',
    },
}

def ensure_schema():
    """Add columns introduced after the first release (SQLite has no auto-migrate)."""
    changed = False
    for table, columns in _ADDED_COLUMNS.items():
        cols = [r[1] for r in db.session.execute(db.text(f"PRAGMA table_info({table})"))]
        if not cols:
            continue
        for name, col_type in columns.items():
            if name not in cols:
                db.session.execute(db.text(f"ALTER TABLE {table} ADD COLUMN {name} {col_type}"))
                changed = True
    if changed:
        db.session.commit()

@app.route('/register', methods=['GET', 'POST'])
def register():
    if current_user.is_authenticated:
        return redirect(url_for('index'))
    if request.method == 'POST':
        if _register_rate_limited(request.remote_addr):
            flash('Too many registration attempts. Please try again later.', 'error')
            return redirect(url_for('register'))
        if User.query.filter_by(username=request.form.get('username')).first():
            flash('Username already exists', 'error')
            return redirect(url_for('register'))
        if User.query.filter_by(email=request.form.get('email')).first():
            flash('Email address already in use', 'error')
            return redirect(url_for('register'))
        user = User(username=request.form.get('username'), email=request.form.get('email'))
        user.set_password(request.form.get('password'))
        db.session.add(user)
        db.session.commit()
        flash('Registration successful! Please log in.', 'success')
        return redirect(url_for('login'))
    return render_template('register.html')

@app.route('/logout')
def logout():
    logout_user()
    flash('You have been logged out.', 'success')
    return redirect(url_for('index'))

# --- Personal API tokens (bookmarklet / iOS Shortcut) ---

API_TOKEN_PREFIX = 'pt_'
DEFAULT_API_TOKEN_TTL_DAYS = 90


def get_api_token_ttl_days(environ=None):
    """Token lifetime in days from API_TOKEN_TTL_DAYS (default 90, 0 = no expiry)."""
    env = os.environ if environ is None else environ
    raw = (env.get('API_TOKEN_TTL_DAYS') or '').strip()
    if not raw:
        return DEFAULT_API_TOKEN_TTL_DAYS
    try:
        days = int(raw)
    except ValueError:
        logger.warning("Invalid API_TOKEN_TTL_DAYS %r; using %d", raw, DEFAULT_API_TOKEN_TTL_DAYS)
        return DEFAULT_API_TOKEN_TTL_DAYS
    return max(0, min(days, 3650))


def hash_api_token(token):
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def issue_api_token(user, now=None):
    """Create a new token for user, replacing any previous one. Returns the plaintext."""
    now = now or datetime.utcnow()
    token = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    ttl = get_api_token_ttl_days()
    user.api_token_hash = hash_api_token(token)
    user.api_token_created_at = now
    user.api_token_expires_at = now + timedelta(days=ttl) if ttl else None
    return token


def revoke_api_token(user):
    user.api_token_hash = None
    user.api_token_created_at = None
    user.api_token_expires_at = None


def user_from_api_token(token, now=None):
    """Return the User owning a valid, unexpired token, or None."""
    if not token or not token.startswith(API_TOKEN_PREFIX) or len(token) > 200:
        return None
    digest = hash_api_token(token)
    user = User.query.filter_by(api_token_hash=digest).first()
    if not user or not hmac.compare_digest(user.api_token_hash, digest):
        return None
    if user.api_token_expires_at and (now or datetime.utcnow()) >= user.api_token_expires_at:
        return None
    return user


def bearer_token_from_request():
    header = request.headers.get('Authorization', '')
    scheme, _, value = header.partition(' ')
    if scheme.lower() == 'bearer' and value.strip():
        return value.strip()
    return None


def _render_settings(new_token=None):
    return render_template(
        'settings.html',
        check_schedule=describe_check_schedule(get_check_schedule()),
        new_token=new_token,
        api_token_ttl_days=get_api_token_ttl_days(),
        api_add_item_url=url_for('api_add_item', _external=True),
        quick_add_url=url_for('quick_add', _external=True),
        now=datetime.utcnow(),
    )


@app.route('/settings')
@login_required
def settings():
    return _render_settings()


@app.route('/settings/api_token', methods=['POST'])
@login_required
def regenerate_api_token():
    """Generate (or replace) the user's API token and show it once."""
    token = issue_api_token(current_user)
    db.session.commit()
    response = app.make_response(_render_settings(new_token=token))
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.route('/settings/api_token/revoke', methods=['POST'])
@login_required
def revoke_api_token_route():
    revoke_api_token(current_user)
    db.session.commit()
    flash('API token revoked. Existing bookmarklets and shortcuts no longer work.', 'success')
    return redirect(url_for('settings'))


@app.route('/quick_add')
def quick_add():
    """Landing page opened by the bookmarklet; it calls /api/add_item with the token."""
    response = app.make_response(render_template('quick_add.html'))
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@app.route('/reset_password_request', methods=['POST'])
@login_required
def reset_password_request():
    # In a real application, you would generate a secure token
    # and send an email with a password reset link.
    flash('A password reset link has been sent to your email address.', 'success')
    send_email(
        to=current_user.email,
        subject='Password Reset Request',
        body='Please click the link to reset your password'
    )
    return redirect(url_for('settings'))

@app.route('/proxy')
@login_required
def proxy():
    url = request.args.get('url')
    if not url:
        return jsonify({'error': 'URL is required'}), 400

    try:
        validate_public_url(url)
    except UnsafeURLError:
        return jsonify({'error': 'Invalid URL. It must be a public http:// or https:// address.'}), 400

    try:
        headers = {'User-Agent': USER_AGENT}
        response = safe_get(url, headers=headers, timeout=10)
        response.encoding = 'utf-8'
        response.raise_for_status()  # Raise an exception for bad status codes

        soup = BeautifulSoup(response.text, 'html.parser')

        # Remove CSP meta tags
        for tag in soup.find_all('meta', attrs={'http-equiv': re.compile('Content-Security-Policy', re.IGNORECASE)}):
            tag.decompose()

        base_url = response.url

        # Rewrite relative URLs to absolute URLs
        for tag in soup.find_all(['link', 'script', 'img'], href=True):
            tag['href'] = urljoin(base_url, tag['href'])
        for tag in soup.find_all(['script', 'img'], src=True):
            tag['src'] = urljoin(base_url, tag['src'])

        return jsonify({'html': str(soup)})
    except requests.exceptions.HTTPError as e:
        status_code = e.response.status_code if e.response else 0
        if status_code == 403:
            return jsonify({'error': 'This website is blocking automated access (403 Forbidden). This site requires browser emulation to track prices.'}), 403
        elif status_code == 404:
            return jsonify({'error': 'Product page not found (404). Please check the URL is correct.'}), 404
        else:
            return jsonify({'error': f'HTTP {status_code} error accessing this website.'}), 500
    except UnsafeURLError:
        return jsonify({'error': 'Invalid URL. It must be a public http:// or https:// address.'}), 400
    except requests.exceptions.Timeout:
        return jsonify({'error': 'Request timed out. The website took too long to respond.'}), 500
    except requests.exceptions.RequestException as e:
        return jsonify({'error': f'Could not access website: {str(e)}'}), 500
    except Exception as e:
        return jsonify({'error': f'Unexpected error: {str(e)}'}), 500

DEFAULT_PLAYWRIGHT_TIMEOUT_MS = 30000
MIN_PLAYWRIGHT_TIMEOUT_MS = 5000
MAX_PLAYWRIGHT_TIMEOUT_MS = 300000


def get_playwright_timeout_ms(environ=None):
    """Global Playwright page-load timeout (ms) from PLAYWRIGHT_TIMEOUT_MS.

    Invalid values fall back to 30000; valid values are clamped to 5000-300000.
    """
    env = os.environ if environ is None else environ
    raw = (env.get('PLAYWRIGHT_TIMEOUT_MS') or '').strip()
    if not raw:
        return DEFAULT_PLAYWRIGHT_TIMEOUT_MS
    try:
        value = int(raw)
    except ValueError:
        logger.warning("Invalid PLAYWRIGHT_TIMEOUT_MS=%r; using %s", raw, DEFAULT_PLAYWRIGHT_TIMEOUT_MS)
        return DEFAULT_PLAYWRIGHT_TIMEOUT_MS
    return max(MIN_PLAYWRIGHT_TIMEOUT_MS, min(MAX_PLAYWRIGHT_TIMEOUT_MS, value))


def effective_timeout_ms(item=None):
    """Per-item override if set, otherwise the global default."""
    if item is not None and item.page_timeout_ms:
        return max(MIN_PLAYWRIGHT_TIMEOUT_MS, min(MAX_PLAYWRIGHT_TIMEOUT_MS, item.page_timeout_ms))
    return get_playwright_timeout_ms()


class BrowserCheckTimeout(Exception):
    """Playwright page load exceeded the configured timeout."""


PRICE_DETECTION_JS = '''() => {
    const currencySymbols = ['£', '$', '€'];
    const priceRegex = /([£$€]\\s*\\d+[.,]\\d{2})/;

    let potentialElements = [];

    // Look for itemprop="price"
    const itempropElements = Array.from(document.querySelectorAll('[itemprop="price"]'));
    potentialElements.push(...itempropElements);

    // Look for common price class names
    const priceClassElements = Array.from(document.querySelectorAll('[class*="price"], [class*="Price"]'));
    potentialElements.push(...priceClassElements);

    // Search for elements containing currency symbols (leaf nodes only)
    const allElements = Array.from(document.querySelectorAll('*'));
    for (const element of allElements) {
        if (element.children.length === 0) {
            const text = element.textContent.trim();
            if (currencySymbols.some(symbol => text.includes(symbol))) {
                potentialElements.push(element);
            }
        }
    }

    // Rank elements
    const rankedElements = potentialElements.map(el => {
        // Skip hidden elements
        if (el.offsetParent === null) return null;

        const text = el.textContent.trim();
        const match = text.match(priceRegex);

        if (match) {
            let score = 1 / (text.length + 1);

            // Boost score for semantic markup
            if (el.hasAttribute('itemprop') && el.getAttribute('itemprop') === 'price') {
                score += 10;
            }

            // Boost score for price-related classes
            const className = el.className.toLowerCase();
            if (className.includes('price')) {
                score += 5;
            }

            // Generate selector
            let selector = '';
            if (el.id) {
                selector = '#' + el.id;
            } else if (el.className) {
                selector = '.' + el.className.split(' ')[0];
            } else {
                // Fallback to tag name
                selector = el.tagName.toLowerCase();
            }

            return {
                price: match[1],
                score: score,
                selector: selector,
                text: text
            };
        }
        return null;
    }).filter(Boolean);

    // Sort by score
    rankedElements.sort((a, b) => b.score - a.score);

    return rankedElements[0] || null;
}'''


def run_price_discovery(url, timeout_ms=None):
    """Load url in headless Chromium and auto-detect its price.

    Returns {'price', 'selector', 'page_title', 'screenshot'}; price and
    selector are None when nothing was detected. Raises PlaywrightTimeoutError
    when the page does not load within timeout_ms. The caller must have
    validated url with validate_public_url().
    """
    timeout_ms = timeout_ms or get_playwright_timeout_ms()
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={'width': 1280, 'height': 720},
                user_agent=USER_AGENT
            )
            page = context.new_page()
            guard_browser_page(page)

            print(f"Navigating to {url}...")
            page.goto(url, wait_until='networkidle', timeout=timeout_ms)

            # Wait a bit for any dynamic content
            page.wait_for_timeout(2000)

            page_title = page.title()
            price_data = page.evaluate(PRICE_DETECTION_JS)
            screenshot_bytes = page.screenshot(full_page=False)
        finally:
            browser.close()

    return {
        'price': price_data['price'] if price_data else None,
        'selector': price_data['selector'] if price_data else None,
        'page_title': page_title,
        'screenshot': base64.b64encode(screenshot_bytes).decode('utf-8'),
    }


@app.route('/discover_price', methods=['POST'])
@login_required
def discover_price():
    """
    Use Playwright to discover price on a product page.
    Handles JavaScript-rendered content and bot protection.
    """
    data = request.get_json(silent=True) or {}
    url = data.get('url')

    if not url:
        return jsonify({'error': 'URL is required'}), 400

    try:
        validate_public_url(url)
    except UnsafeURLError:
        return jsonify({'error': 'Invalid URL. It must be a public http:// or https:// address.'}), 400

    timeout_ms = get_playwright_timeout_ms()
    try:
        result = run_price_discovery(url, timeout_ms)
    except PlaywrightTimeoutError:
        return jsonify({'error': f'Page took longer than {timeout_ms // 1000}s to load. Please try again.'}), 504
    except Exception as e:
        print(f"Error in discover_price: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Error loading page: {str(e)}'}), 500

    if result['price']:
        return jsonify({
            'success': True,
            'price': result['price'],
            'selector': result['selector'],
            'page_title': result['page_title'],
            'screenshot': result['screenshot']
        })
    return jsonify({
        'success': False,
        'error': 'Could not auto-detect price on this page. Please use the manual inspector.',
        'page_title': result['page_title'],
        'screenshot': result['screenshot']
    })


# --- Token-authenticated API (bookmarklet / iOS Shortcut) ---

API_CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Methods': 'POST, OPTIONS',
    'Access-Control-Allow-Headers': 'Authorization, Content-Type',
    'Access-Control-Max-Age': '600',
}

DEFAULT_TARGET_DISCOUNT = 0.10


def _api_response(payload, status=200):
    response = jsonify(payload)
    response.status_code = status
    response.headers.update(API_CORS_HEADERS)
    response.headers['Cache-Control'] = 'no-store'
    return response


def _api_error(message, status, **extra):
    return _api_response({'success': False, 'error': message, **extra}, status)


def parse_price_value(raw):
    """'£1,299.00' -> 1299.0, '€4,99' -> 4.99; None if no number."""
    text = re.sub(r'[^\d.,]', '', raw or '')
    if re.search(r',\d{2}$', text) and '.' not in text:
        text = text[:-3].replace(',', '') + '.' + text[-2:]
    else:
        text = text.replace(',', '')
    try:
        return float(text)
    except ValueError:
        return None


def _item_payload(item):
    return {
        'id': item.id,
        'name': item.product_name,
        'url': item.url,
        'current_price': item.current_price,
        'target_price': item.target_price,
        'currency': item.currency,
    }


@app.route('/api/add_item', methods=['POST', 'OPTIONS'])
def api_add_item():
    """Track a product page from the bookmarklet or iOS Shortcut.

    Auth: 'Authorization: Bearer <token>' (personal token from Settings).
    Body: JSON {"url": "...", "target_price": optional number}. Runs the
    Playwright discovery used by /discover_price and tracks the item with the
    detected selector. Without target_price the target is 10% below the
    detected price; it can be edited on the dashboard.
    """
    if request.method == 'OPTIONS':
        return _api_response({}, 204)

    user = user_from_api_token(bearer_token_from_request())
    if not user:
        response = _api_error('Invalid or expired API token. Generate a new one on the Settings page.', 401)
        response.headers['WWW-Authenticate'] = 'Bearer'
        return response

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = request.form.to_dict() if request.form else {}
    url = (data.get('url') or '').strip()
    if not url:
        return _api_error('URL is required.', 400)
    # The iOS Share Sheet sometimes passes "Title https://..." as text.
    match = re.search(r'https?://\S+', url)
    if match:
        url = match.group(0)
    if len(url) > 500:
        return _api_error('URL is too long.', 400)
    try:
        validate_public_url(url)
    except UnsafeURLError:
        return _api_error('Invalid URL. It must be a public http:// or https:// address.', 400)

    target_price = data.get('target_price')
    if target_price not in (None, ''):
        try:
            target_price = float(re.sub(r'[^\d.]', '', str(target_price)))
        except ValueError:
            return _api_error('Invalid target price format.', 400)
    else:
        target_price = None

    open_url = url_for('index', _external=True)
    existing = TrackedItem.query.filter_by(user_id=user.id, url=url).first()
    if existing:
        return _api_response({
            'success': True,
            'created': False,
            'message': f'Already tracking: {existing.product_name}',
            'item': _item_payload(existing),
            'item_url': url_for('item_detail', item_id=existing.id, _external=True),
        })

    timeout_ms = get_playwright_timeout_ms()
    try:
        result = run_price_discovery(url, timeout_ms)
    except PlaywrightTimeoutError:
        return _api_error(f'Page took longer than {timeout_ms // 1000}s to load. Try again, '
                          'or add it from the PriceTracker dashboard.', 504, open_url=open_url)
    except Exception as e:
        logger.exception("api_add_item discovery failed for %s", url)
        return _api_error(f'Error loading page: {e}', 502, open_url=open_url)

    if not result['price'] or not result['selector']:
        return _api_error('Could not detect a price on this page. Add it from the PriceTracker '
                          'dashboard and select the price manually.', 422,
                          open_url=open_url, page_title=result['page_title'])

    raw_price = result['price']
    currency = detect_currency(raw_price)
    price_value = parse_price_value(raw_price)
    current_price = "{:.2f}".format(price_value) if price_value is not None else raw_price
    if target_price is None:
        target_price = round(price_value * (1 - DEFAULT_TARGET_DISCOUNT), 2) if price_value else 0.0

    name = (result['page_title'] or '').strip()[:200] or urlparse(url).netloc
    item = TrackedItem(
        product_name=name,
        url=url,
        css_selector=result['selector'][:500],
        current_price=current_price,
        target_price="{:.2f}".format(target_price),
        price_change_status='new',
        currency=currency,
        user_id=user.id,
        needs_browser_check=False,
        last_check_method='browser',
        last_browser_check=datetime.now(),
    )
    db.session.add(item)
    db.session.commit()
    if price_value is not None:
        db.session.add(PriceHistory(item_id=item.id, price=price_value))
        db.session.commit()

    return _api_response({
        'success': True,
        'created': True,
        'message': f'Added: {name} ({currency}{current_price})',
        'item': _item_payload(item),
        'item_url': url_for('item_detail', item_id=item.id, _external=True),
    }, 201)

@app.route('/track_item', methods=['POST'])
@login_required
def track_item():
    print("Received request to track item.")
    url = request.form.get('url')
    css_selector = request.form.get('css_selector')
    target_price = request.form.get('target_price')
    product_name = request.form.get('product_name', 'N/A')
    print(f"Form data received: URL={url}, Selector={css_selector}, Target={target_price}, Product={product_name}")

    if not all([url, target_price]):
        return jsonify({'error': 'URL and target price are required'}), 400

    url = url.strip()
    try:
        validate_public_url(url)
    except UnsafeURLError:
        return jsonify({'error': 'Invalid URL. It must be a public http:// or https:// address.'}), 400

    try:
        formatted_target_price = "{:.2f}".format(float(target_price))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid target price format'}), 400

    current_price_str_raw = 'N/A'
    currency = 'GBP'
    current_price = 'N/A'
    last_check_method = 'unknown'
    needs_browser_check = False

    domain = urlparse(url).netloc
    if domain in parsers:
        try:
            response = safe_get(url, timeout=10)
            response.encoding = 'utf-8'
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            price_info = parsers[domain](soup)
            if price_info:
                current_price_str_raw = price_info['price']
                currency = price_info['currency']
                css_selector = price_info['selector']
                current_price = re.sub(r'[^\d.]', '', current_price_str_raw)
                last_check_method = 'parser'
            else:
                return jsonify({'error': 'Could not find the price for the given URL.'}), 400
        except UnsafeURLError:
            return jsonify({'error': 'Invalid URL. It must be a public http:// or https:// address.'}), 400
        except requests.exceptions.RequestException as e:
            return jsonify({'error': f'Error fetching URL: {e}'}), 500
    else:
        if not css_selector:
            return jsonify({'error': 'CSS selector is required for unsupported websites.'}), 400
        try:
            response = safe_get(url, timeout=10)
            response.encoding = 'utf-8'
            response.raise_for_status()
            soup = BeautifulSoup(response.text, 'html.parser')
            price_element = soup.select_one(css_selector)
            if price_element:
                current_price_str_raw = price_element.get_text(strip=True)
                currency = detect_currency(current_price_str_raw)
                current_price = re.sub(r'[^\d.]', '', current_price_str_raw)
                last_check_method = 'css_selector'
            else:
                print(f"CSS selector failed during initial tracking for {url}")
                # If CSS selector fails immediately, maybe it needs browser check
                needs_browser_check = True
        except requests.exceptions.RequestException as e:
            print(f"Error fetching current price for {url} during tracking: {e}")
            needs_browser_check = True
        except Exception as e:
            print(f"An unexpected error occurred while getting current price for {url}: {e}")
            needs_browser_check = True

    new_item = TrackedItem(
        product_name=product_name,
        url=url,
        css_selector=css_selector,
        current_price=current_price,
        target_price=formatted_target_price,
        price_change_status='new',
        currency=currency,
        user_id=current_user.id,
        needs_browser_check=needs_browser_check,
        last_check_method=last_check_method
    )
    db.session.add(new_item)
    db.session.commit()

    # Add initial price to history if available
    if current_price != 'N/A':
        try:
            cleaned_price = float(current_price)
            new_history = PriceHistory(item_id=new_item.id, price=cleaned_price)
            db.session.add(new_history)
            db.session.commit()
        except (ValueError, TypeError):
            pass

    return jsonify({'message': 'Item tracked successfully'}), 200

@app.route('/get_tracked_items')
@login_required
def get_tracked_items():
    print(f"Getting tracked items for user {current_user.id}")
    items = TrackedItem.query.filter_by(user_id=current_user.id).all()
    print(f"Found {len(items)} items for user {current_user.id}")
    return jsonify([{
        'id': item.id,
        'Product Name': item.product_name,
        'URL': item.url,
        'CSS Selector': item.css_selector,
        'Current Price': item.current_price,
        'Target Price': item.target_price,
        'Price Change Status': item.price_change_status,
        'Currency': item.currency,
        'Needs Browser Check': item.needs_browser_check,
        'Last Check Method': item.last_check_method,
        'Last Browser Check': item.last_browser_check.isoformat() if item.last_browser_check else None,
        'Last Check Status': item.last_check_status,
        'Last Check Error': item.last_check_error,
        'Last Checked At': item.last_checked_at.isoformat() if item.last_checked_at else None,
        'Page Timeout Ms': item.page_timeout_ms
    } for item in items])

@app.route('/item/<int:item_id>')
@login_required
def item_detail(item_id):
    item = TrackedItem.query.get_or_404(item_id)
    if item.user_id != current_user.id:
        flash('Access denied', 'error')
        return redirect(url_for('index'))
    
    # Get history for this item
    history = PriceHistory.query.filter_by(item_id=item.id).order_by(PriceHistory.recorded_at.asc()).all()
    
    # Format history for chart
    labels = [h.recorded_at.strftime('%Y-%m-%d %H:%M') for h in history]
    prices = [h.price for h in history]
    
    return render_template('item_detail.html', item=item, labels=labels, prices=prices)

@app.route('/delete_item', methods=['POST'])
@login_required
def delete_item():
    item_id = request.form.get('id')
    item = TrackedItem.query.get_or_404(item_id)
    if item.owner != current_user:
        return jsonify({'error': 'Forbidden'}), 403
    db.session.delete(item)
    db.session.commit()
    return jsonify({'message': 'Item deleted successfully'}), 200

@app.route('/update_item', methods=['POST'])
@login_required
def update_item():
    item_id = request.form.get('id')
    item = TrackedItem.query.get_or_404(item_id)
    if item.owner != current_user:
        return jsonify({'error': 'Forbidden'}), 403

    new_product_name = request.form.get('product_name')
    new_target_price = request.form.get('target_price')

    if not all([new_product_name, new_target_price]):
        return jsonify({'error': 'Missing data for update'}), 400

    try:
        formatted_target_price = "{:.2f}".format(float(new_target_price))
    except (ValueError, TypeError):
        return jsonify({'error': 'Invalid target price format for update'}), 400

    # Optional per-item page-load timeout override, in seconds. Empty clears it.
    if 'page_timeout_seconds' in request.form:
        raw_timeout = request.form.get('page_timeout_seconds', '').strip()
        if raw_timeout:
            min_s = MIN_PLAYWRIGHT_TIMEOUT_MS // 1000
            max_s = MAX_PLAYWRIGHT_TIMEOUT_MS // 1000
            try:
                timeout_s = int(raw_timeout)
            except ValueError:
                timeout_s = None
            if timeout_s is None or not min_s <= timeout_s <= max_s:
                return jsonify({'error': f'Page timeout must be a whole number of seconds between {min_s} and {max_s}'}), 400
            item.page_timeout_ms = timeout_s * 1000
        else:
            item.page_timeout_ms = None

    item.product_name = new_product_name
    item.target_price = formatted_target_price
    db.session.commit()

    return jsonify({'message': 'Item updated successfully'}), 200

def update_item_price(item, new_price_str, method):
    """
    Update item price data and handle alerts.
    """
    detected_currency = detect_currency(new_price_str)
    
    # Update currency if it changed
    if item.currency != detected_currency:
        item.currency = detected_currency

    try:
        cleaned_new_price = float(re.sub(r'[^\d.]', '', new_price_str))
        cleaned_target_price = float(re.sub(r'[^\d.]', '', item.target_price))
        cleaned_old_current_price = None
        if item.current_price and item.current_price != 'N/A':
            try:
                cleaned_old_current_price = float(re.sub(r'[^\d.]', '', item.current_price))
            except (ValueError, TypeError):
                cleaned_old_current_price = None

        if cleaned_old_current_price is not None:
            if cleaned_new_price > cleaned_old_current_price:
                item.price_change_status = 'up'
            elif cleaned_new_price < cleaned_old_current_price:
                item.price_change_status = 'down'
            else:
                item.price_change_status = 'same'
        else:
            item.price_change_status = 'new'

        item.current_price = "{:.2f}".format(cleaned_new_price)
        item.last_check_method = method

        # Record history
        new_history = PriceHistory(item_id=item.id, price=cleaned_new_price)
        db.session.add(new_history)

        if cleaned_new_price <= cleaned_target_price:
            if item.owner.email_notifications:
                send_email(
                    to=item.owner.email,
                    subject=f"Price Alert for {item.product_name}",
                    body=f"""The price of {item.product_name} has dropped to {item.currency}{item.current_price}!

Tracked URL: {item.url}"""
                )
            alert_message = f"""*** PRICE ALERT! ***
Product: {item.product_name}
URL: {item.url}
New Price: {item.currency}{item.current_price}
Target Price: {item.currency}{item.target_price}
"""
            print(alert_message)
        return True
    except (ValueError, TypeError) as e:
        print(f"Could not convert price to number for {item.product_name}: {e}")
        # Keep original string if conversion fails
        item.current_price = new_price_str
        item.last_check_method = method
        return True

def browser_check_price(url, timeout_ms=None):
    """
    Use Playwright to get price from a URL.
    Returns (price_str, selector) or (None, None).
    Raises BrowserCheckTimeout if the page load exceeds timeout_ms.
    """
    if timeout_ms is None:
        timeout_ms = get_playwright_timeout_ms()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(
                viewport={'width': 1280, 'height': 720},
                user_agent=USER_AGENT
            )
            page = context.new_page()
            guard_browser_page(page)
            validate_public_url(url)
            page.goto(url, wait_until='networkidle', timeout=timeout_ms)
            page.wait_for_timeout(2000)

            # Use the same auto-detection script as discover_price
            price_data = page.evaluate('''() => {
                const currencySymbols = ['£', '$', '€'];
                const priceRegex = /([£$€]\\s*\\d+[.,]\\d{2})/;
                let potentialElements = [];
                const itempropElements = Array.from(document.querySelectorAll('[itemprop="price"]'));
                potentialElements.push(...itempropElements);
                const priceClassElements = Array.from(document.querySelectorAll('[class*="price"], [class*="Price"]'));
                potentialElements.push(...priceClassElements);
                const allElements = Array.from(document.querySelectorAll('*'));
                for (const element of allElements) {
                    if (element.children.length === 0) {
                        const text = element.textContent.trim();
                        if (currencySymbols.some(symbol => text.includes(symbol))) {
                            potentialElements.push(element);
                        }
                    }
                }
                const rankedElements = potentialElements.map(el => {
                    if (el.offsetParent === null) return null;
                    const text = el.textContent.trim();
                    const match = text.match(priceRegex);
                    if (match) {
                        let score = 1 / (text.length + 1);
                        if (el.hasAttribute('itemprop') && el.getAttribute('itemprop') === 'price') score += 10;
                        const className = el.className.toLowerCase();
                        if (className.includes('price')) score += 5;
                        let selector = el.id ? '#' + el.id : (el.className ? '.' + el.className.split(' ')[0] : el.tagName.toLowerCase());
                        return { price: match[1], score: score, selector: selector };
                    }
                    return null;
                }).filter(Boolean);
                rankedElements.sort((a, b) => b.score - a.score);
                return rankedElements[0] || null;
            }''')
            browser.close()
            if price_data:
                return price_data['price'], price_data['selector']
    except PlaywrightTimeoutError as e:
        print(f"Browser check timed out for {url} after {timeout_ms}ms: {e}")
        raise BrowserCheckTimeout(f"Page load timed out after {timeout_ms // 1000}s") from e
    except Exception as e:
        print(f"Browser check failed for {url}: {e}")
    return None, None

def check_item(item):
    """Run the three-tier price check for one item and update it (no commit)."""
    print(f"Checking {item.product_name} at {item.url}")
    new_price_str = None
    method = None
    headers = {'User-Agent': USER_AGENT}

    # Tier 1: Site-specific Parser
    domain = urlparse(item.url).netloc
    if domain in parsers:
        try:
            response = safe_get(item.url, headers=headers, timeout=10)
            response.raise_for_status()
            response.encoding = 'utf-8'
            soup = BeautifulSoup(response.text, 'html.parser')
            price_info = parsers[domain](soup)
            if price_info:
                new_price_str = price_info['price']
                method = 'parser'
                print(f"Parser success for {item.product_name}")
        except Exception as e:
            print(f"Parser failed for {item.product_name}: {e}")

    # Tier 2: CSS Selector (BeautifulSoup)
    if not new_price_str and item.css_selector:
        try:
            response = safe_get(item.url, headers=headers, timeout=10)
            response.raise_for_status()
            response.encoding = 'utf-8'
            soup = BeautifulSoup(response.text, 'html.parser')
            price_element = soup.select_one(item.css_selector)
            if price_element:
                new_price_str = price_element.get_text(strip=True)
                method = 'css_selector'
                print(f"CSS selector success for {item.product_name}")
        except Exception as e:
            print(f"CSS selector failed for {item.product_name}: {e}")

    # Tier 3: Browser Recheck (Playwright)
    time_for_weekly_check = False
    if item.needs_browser_check:
        if not item.last_browser_check or (datetime.now() - item.last_browser_check) > timedelta(days=7):
            time_for_weekly_check = True

    timeout_error = None
    if not new_price_str or time_for_weekly_check:
        reason = "Failure" if not new_price_str else "Weekly check"
        print(f"Attempting browser check for {item.product_name} (Reason: {reason})")
        try:
            browser_price, new_selector = browser_check_price(item.url, effective_timeout_ms(item))
        except BrowserCheckTimeout as e:
            browser_price, new_selector = None, None
            timeout_error = str(e)
        if browser_price:
            # If we got here because of failure, mark as needs browser
            if not new_price_str:
                item.needs_browser_check = True

            new_price_str = browser_price
            method = 'browser'
            item.last_browser_check = datetime.now()
            # If we found a new selector, update it
            if new_selector and new_selector != item.css_selector:
                item.css_selector = new_selector
            print(f"Browser check success for {item.product_name}")
        else:
            print(f"Browser check failed for {item.product_name}")

    item.last_checked_at = datetime.now()
    if new_price_str:
        update_item_price(item, new_price_str, method)
        item.last_check_status = 'ok'
        item.last_check_error = None
    elif timeout_error:
        item.last_check_status = 'timeout'
        item.last_check_error = timeout_error[:200]
    else:
        item.last_check_status = 'failed'
        item.last_check_error = 'No price found by parser, CSS selector or browser check'

def check_prices():
    with app.app_context():
        print("Checking prices...")
        item_ids = [row[0] for row in db.session.query(TrackedItem.id).all()]
        for item_id in item_ids:
            try:
                item = db.session.get(TrackedItem, item_id)
                if item is None:
                    continue
                check_item(item)
                db.session.commit()
            except Exception as e:
                logger.exception("Price check failed for item %s", item_id)
                db.session.rollback()
                _record_check_failure(item_id, f"Check error: {e}")
        print("Price checking complete.")

def _record_check_failure(item_id, message):
    """Best-effort: mark an item as failed after an unexpected error."""
    try:
        item = db.session.get(TrackedItem, item_id)
        if item is not None:
            item.last_check_status = 'failed'
            item.last_check_error = message[:200]
            item.last_checked_at = datetime.now()
            db.session.commit()
    except Exception:
        logger.exception("Could not record check failure for item %s", item_id)
        db.session.rollback()

def safe_check_prices():
    """Scheduled wrapper: no failure may escape and end the scheduler thread."""
    try:
        check_prices()
    except Exception:
        logger.exception("Scheduled price check failed")


DEFAULT_CHECK_TIMES = ('00:00',)
MIN_CHECK_INTERVAL_HOURS = 0.25
_TIME_RE = re.compile(r'^([01]\d|2[0-3]):[0-5]\d$')


def get_check_schedule(environ=None):
    """Read the price check schedule from the environment.

    PRICE_CHECK_INTERVAL_HOURS (positive number, >= 0.25) takes precedence and
    runs checks every N hours. Otherwise PRICE_CHECK_TIMES is a comma-separated
    list of HH:MM times for daily checks. Invalid values fall back to midnight.
    Returns {'mode': 'interval', 'hours': float} or {'mode': 'daily', 'times': [...]}.
    """
    env = os.environ if environ is None else environ
    raw_interval = (env.get('PRICE_CHECK_INTERVAL_HOURS') or '').strip()
    if raw_interval:
        try:
            hours = float(raw_interval)
            if not hours >= MIN_CHECK_INTERVAL_HOURS or hours == float('inf'):
                raise ValueError
            return {'mode': 'interval', 'hours': hours}
        except ValueError:
            logger.warning("Invalid PRICE_CHECK_INTERVAL_HOURS=%r (minimum %s); "
                           "using default schedule", raw_interval, MIN_CHECK_INTERVAL_HOURS)
            return {'mode': 'daily', 'times': list(DEFAULT_CHECK_TIMES)}

    raw_times = (env.get('PRICE_CHECK_TIMES') or '').strip()
    if raw_times:
        times = [t.strip() for t in raw_times.split(',') if t.strip()]
        if times and all(_TIME_RE.match(t) for t in times):
            return {'mode': 'daily', 'times': sorted(set(times))}
        logger.warning("Invalid PRICE_CHECK_TIMES=%r (expected HH:MM[,HH:MM...]); "
                       "using default schedule", raw_times)
    return {'mode': 'daily', 'times': list(DEFAULT_CHECK_TIMES)}


def describe_check_schedule(sched):
    """Human-readable description of a schedule from get_check_schedule()."""
    if sched['mode'] == 'interval':
        hours = sched['hours']
        if hours < 1:
            return f"Every {round(hours * 60)} minutes"
        label = f"{hours:g} hour" + ("" if hours == 1 else "s")
        return f"Every {label}"
    return "Daily at " + ", ".join(sched['times'])


def configure_scheduler(scheduler=schedule, sched=None):
    """Register the price check job(s) on a `schedule` scheduler."""
    sched = sched or get_check_schedule()
    if sched['mode'] == 'interval':
        scheduler.every(round(sched['hours'] * 60)).minutes.do(safe_check_prices)
    else:
        for t in sched['times']:
            scheduler.every().day.at(t).do(safe_check_prices)
    logger.info("Price check schedule: %s", describe_check_schedule(sched))
    return sched


def run_scheduler():
    while True:
        try:
            schedule.run_pending()
        except Exception:
            logger.exception("Scheduler iteration failed")
        time.sleep(1) # check every 1 second

if __name__ == '__main__':
    with app.app_context():
        db.create_all()
        ensure_schema()
    # Schedule price checks (PRICE_CHECK_TIMES / PRICE_CHECK_INTERVAL_HOURS; default midnight daily)
    configure_scheduler()

    # Start the scheduler in a separate thread
    scheduler_thread = threading.Thread(target=run_scheduler)
    scheduler_thread.daemon = True # Daemonize thread so it exits when main program exits
    scheduler_thread.start()

    debug_mode = os.environ.get('FLASK_DEBUG', '0') == '1'
    app.run(debug=debug_mode, port=5012)
