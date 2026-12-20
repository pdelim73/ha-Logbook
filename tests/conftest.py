"""Test setup: run the app against temporary folders instead of /data and /share."""
import gc
import os
import sys
import tempfile

import pytest

_TMP = tempfile.mkdtemp(prefix='logbook-tests-')
os.environ['LOGBOOK_DATA_DIR'] = os.path.join(_TMP, 'data')
os.environ['LOGBOOK_SHARE_DIR'] = os.path.join(_TMP, 'share')
os.environ['LOGBOOK_OPTIONS_FILE'] = os.path.join(_TMP, 'options.json')
os.environ.pop('SUPERVISOR_TOKEN', None)

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'logbook', 'app'))

import app as logbook  # noqa: E402

CSRF = 'test-csrf-token'
_open_connections = []


@pytest.fixture
def lb(monkeypatch):
    """The app module with an empty database and default options."""
    _close_test_connections()
    for path in (logbook.DB_PATH, logbook.DB_PATH + '.pre_restore'):
        if os.path.exists(path):
            os.remove(path)
    logbook.init_db()
    monkeypatch.setattr(logbook, 'SETTINGS_ADMIN_ONLY', True)
    monkeypatch.setattr(logbook, 'SUPERVISOR_TOKEN', '')
    logbook._ha_users_cache.update(at=None, users=[])
    logbook.app.config['TESTING'] = True
    yield logbook
    _close_test_connections()


def _close_test_connections():
    # Windows cannot delete a database file that a connection still holds open.
    while _open_connections:
        _open_connections.pop().close()
    gc.collect()


@pytest.fixture
def client(lb):
    c = lb.app.test_client()
    with c.session_transaction() as sess:
        sess['_csrf_token'] = CSRF
    return c


def post(client, url, data=None, **kwargs):
    """POST a form with a valid CSRF token."""
    data = dict(data or {})
    data.setdefault('_csrf_token', CSRF)
    return client.post(url, data=data, **kwargs)


def db(lb):
    """A connection to the test database, closed when the test ends."""
    conn = lb.connect()
    _open_connections.append(conn)
    return conn
