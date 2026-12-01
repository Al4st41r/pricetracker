# Root conftest.py - sets environment variables before any test module is imported.
import os
import tempfile

os.environ.setdefault('SECRET_KEY', 'test-secret-key-for-testing-only')
os.environ.setdefault('JS_APP_ROOT', '')

# Always use a throwaway database. app.py binds its engine at import time, so
# this must be set before app is imported; it is forced (not setdefault) so a
# DATABASE_URL in the shell or .env can never point the tests at real data.
_TEST_DB_DIR = tempfile.mkdtemp(prefix='pricetracker-test-')
os.environ['DATABASE_URL'] = f"sqlite:///{os.path.join(_TEST_DB_DIR, 'test.db')}"
