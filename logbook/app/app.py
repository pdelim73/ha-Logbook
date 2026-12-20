import functools
import glob
import html
import io
import json
import logging
import math
import os
import secrets
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile
from datetime import datetime

import requests as req
from flask import Flask, flash, g, redirect, render_template, request, send_file, session, url_for
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

# ── Paths and constants ────────────────────────────────────────────────────────
# The environment overrides exist for the test suite; the app itself always runs
# with the defaults inside the Home Assistant container.
DATA_DIR     = os.environ.get('LOGBOOK_DATA_DIR', '/data/logbook')
SHARE_DIR    = os.environ.get('LOGBOOK_SHARE_DIR', '/share')
OPTIONS_FILE = os.environ.get('LOGBOOK_OPTIONS_FILE', '/data/options.json')

DB_PATH    = os.path.join(DATA_DIR, 'logbook.db')
KEY_FILE   = os.path.join(DATA_DIR, '.secret_key')
BACKUP_DIR = os.path.join(SHARE_DIR, 'logbook')

SUPERVISOR_TOKEN = os.environ.get('SUPERVISOR_TOKEN', '')
HA_API           = 'http://supervisor/core/api'
HA_USERS_TTL     = 60            # seconds the person list is cached
ADMIN_GROUP      = 'system-admin'

ALLOWED_TABLES   = ['locations', 'areas', 'categories', 'severities', 'tags']
LOOKUP_FIELDS    = ['location', 'area', 'category', 'severity']
SEARCH_MODES     = ('basic', 'advanced')
PAGE_SIZE        = 50
AUTO_BACKUP_KEEP = 30
MAX_UPLOAD_BYTES  = 256 * 1024 * 1024   # size of an uploaded backup ZIP
MAX_RESTORE_BYTES = 1024 * 1024 * 1024  # uncompressed size of logbook.db inside it

# Endpoints bypassing browser CSRF checks (called programmatically by automations).
_CSRF_EXEMPT = {'backup_auto'}

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES


# ── Options ────────────────────────────────────────────────────────────────────
def load_options():
    """Read the app options written by the Supervisor (empty outside HA)."""
    try:
        with open(OPTIONS_FILE, encoding='utf-8') as fh:
            data = json.load(fh)
            return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


OPTIONS = load_options()
SETTINGS_ADMIN_ONLY = bool(OPTIONS.get('settings_admin_only', True))


# ── Secret key ─────────────────────────────────────────────────────────────────
# Auto-generated on first run and persisted so sessions survive restarts.
def _load_or_create_secret_key():
    os.makedirs(DATA_DIR, exist_ok=True)
    try:
        with open(KEY_FILE, encoding='utf-8') as fh:
            key = fh.read().strip()
        if key:
            return key
    except FileNotFoundError:
        pass
    key = secrets.token_hex(32)
    with open(KEY_FILE, 'w', encoding='utf-8') as fh:
        fh.write(key)
    return key


app.secret_key = _load_or_create_secret_key()


# ── Ingress path middleware ────────────────────────────────────────────────────
# Makes url_for() work correctly behind HA Ingress proxy
class ReverseProxied:
    def __init__(self, application):
        self.app = application

    def __call__(self, environ, start_response):
        script_name = environ.get('HTTP_X_INGRESS_PATH', '')
        if script_name:
            environ['SCRIPT_NAME'] = script_name
            path_info = environ.get('PATH_INFO', '')
            if path_info.startswith(script_name):
                environ['PATH_INFO'] = path_info[len(script_name):]
        return self.app(environ, start_response)


app.wsgi_app = ReverseProxied(app.wsgi_app)


# ── Request identity ───────────────────────────────────────────────────────────
def _header(name):
    """Return a request header as text. WSGI decodes header bytes as latin-1,
    while Home Assistant sends UTF-8, so non-ASCII names are re-decoded."""
    value = request.headers.get(name, '')
    try:
        return value.encode('latin-1').decode('utf-8')
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def current_user_name():
    """Name of the HA user behind an ingress request, as shown on person entities."""
    return _header('X-Remote-User-Display-Name') or _header('X-Remote-User-Name')


def via_ingress():
    """True when the request came through Home Assistant ingress."""
    return bool(request.headers.get('X-Ingress-Path'))


def is_ha_admin():
    """True when the ingress user is a Home Assistant administrator.

    The direct port carries no identity at all and is documented as having no
    authentication, so it keeps full access. A Supervisor too old to send the
    groups header cannot tell admins apart, so it keeps full access as well."""
    if not via_ingress():
        return True
    groups = request.headers.get('X-Remote-User-Groups')
    if groups is None:
        return True
    return ADMIN_GROUP in [grp.strip() for grp in groups.split(',')]


def can_manage_settings():
    return not SETTINGS_ADMIN_ONLY or is_ha_admin()


def settings_access_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not can_manage_settings():
            return render_template(
                'error.html', title='Administrators only',
                message='Settings, tag review and backup and restore are limited to Home Assistant '
                        'administrators. Ask an administrator, or turn off the '
                        '"settings_admin_only" option of the app.'), 403
        return view(*args, **kwargs)
    return wrapped


app.jinja_env.globals['can_manage_settings'] = can_manage_settings


# ── CSRF protection ────────────────────────────────────────────────────────────
def _csrf_token():
    """Return (and lazily create) the per-session CSRF token."""
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']


app.jinja_env.globals['csrf_token'] = _csrf_token


@app.before_request
def _csrf_protect():
    if request.method == 'POST' and request.endpoint not in _CSRF_EXEMPT:
        token = session.get('_csrf_token')
        form_token = request.form.get('_csrf_token', '')
        if not token or not secrets.compare_digest(token, form_token):
            return render_template(
                'error.html', title='Form expired',
                message='The form was out of date, for example after the app restarted. '
                        'Go back, reload the page and try again.'), 403
    return None


# ── Template helpers ───────────────────────────────────────────────────────────
@app.template_filter('fmt_dt')
def fmt_dt(s):
    """Reformat 'YYYY-MM-DDTHH:MM' → 'DD-MM-YYYY HH:MM' for display."""
    if not s or len(s) < 16:
        return s or ''
    try:
        return datetime.strptime(s[:16], '%Y-%m-%dT%H:%M').strftime('%d-%m-%Y %H:%M')
    except ValueError:
        return s[:16]


@app.template_global()
def page_url(page):
    """URL of the current page with another page number, keeping all filters."""
    args = request.args.to_dict()
    args['page'] = page
    return url_for(request.endpoint, **(request.view_args or {}), **args)


# ── Database ───────────────────────────────────────────────────────────────────
def connect(path=DB_PATH):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return conn


def get_db():
    """One connection per request, closed automatically when the request ends."""
    if 'db' not in g:
        g.db = connect()
    return g.db


@app.teardown_appcontext
def close_db(_exc=None):
    conn = g.pop('db', None)
    if conn is not None:
        conn.close()


def init_db():
    """Create missing tables and indexes. Safe to run on any existing database."""
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = connect()
    try:
        for table in ('locations', 'areas', 'categories', 'severities', 'tags'):
            conn.execute(f'''CREATE TABLE IF NOT EXISTS {table}
                             (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE NOT NULL)''')
        # Pending tags submitted by users (awaiting admin review)
        conn.execute('''CREATE TABLE IF NOT EXISTS pending_tags
                        (id INTEGER PRIMARY KEY AUTOINCREMENT,
                         name TEXT UNIQUE NOT NULL,
                         submitted_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
        # log_entries must be created before log_entry_tags (FK reference)
        conn.execute('''CREATE TABLE IF NOT EXISTS log_entries
                        (id INTEGER PRIMARY KEY AUTOINCREMENT,
                         username TEXT NOT NULL,
                         entry_datetime TEXT NOT NULL,
                         location TEXT,
                         area TEXT,
                         category TEXT,
                         severity TEXT,
                         description TEXT,
                         recurrent INTEGER DEFAULT 0,
                         created_at TEXT DEFAULT CURRENT_TIMESTAMP)''')
        # Many-to-many: log entries ↔ tags
        conn.execute('''CREATE TABLE IF NOT EXISTS log_entry_tags
                        (entry_id INTEGER NOT NULL,
                         tag_name TEXT NOT NULL,
                         PRIMARY KEY (entry_id, tag_name),
                         FOREIGN KEY (entry_id) REFERENCES log_entries(id) ON DELETE CASCADE)''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_log_entries_datetime '
                     'ON log_entries (entry_datetime)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_log_entry_tags_tag '
                     'ON log_entry_tags (tag_name)')
        conn.commit()
    finally:
        conn.close()


def get_lookup_context():
    """Fetch all lookup-table data for template rendering."""
    conn = get_db()
    return {
        'locations':  conn.execute('SELECT * FROM locations  ORDER BY name').fetchall(),
        'areas':      conn.execute('SELECT * FROM areas      ORDER BY name').fetchall(),
        'categories': conn.execute('SELECT * FROM categories ORDER BY name').fetchall(),
        'severities': conn.execute('SELECT * FROM severities ORDER BY name').fetchall(),
        'tags':       conn.execute('SELECT * FROM tags       ORDER BY name').fetchall(),
    }


def get_tags_for_entry(conn, entry_id):
    """Return list of tag names attached to a log entry."""
    return [
        r['tag_name']
        for r in conn.execute(
            'SELECT tag_name FROM log_entry_tags WHERE entry_id = ? ORDER BY tag_name',
            (entry_id,)
        ).fetchall()
    ]


def get_tag_map(conn, entry_ids):
    """Return {entry_id: [tag names]} for the given entries."""
    tag_map = {}
    ids = list(entry_ids)
    # Stay well below SQLite's limit on bound parameters.
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        placeholders = ','.join('?' * len(chunk))
        for row in conn.execute(
            f'SELECT entry_id, tag_name FROM log_entry_tags'
            f' WHERE entry_id IN ({placeholders}) ORDER BY tag_name',
            chunk
        ):
            tag_map.setdefault(row['entry_id'], []).append(row['tag_name'])
    return tag_map


def find_name(conn, table, name):
    """Return the stored spelling of `name` in a lookup table, ignoring case."""
    if table not in ALLOWED_TABLES + ['pending_tags']:
        raise ValueError(table)
    row = conn.execute(f'SELECT name FROM {table} WHERE name = ? COLLATE NOCASE', (name,)).fetchone()
    return row['name'] if row else None


def merge_tag(conn, old_name, new_name):
    """Move every use of tag `old_name` to `new_name`."""
    if old_name == new_name:
        return
    conn.execute(
        'INSERT OR IGNORE INTO log_entry_tags (entry_id, tag_name) '
        'SELECT entry_id, ? FROM log_entry_tags WHERE tag_name = ?',
        (new_name, old_name)
    )
    conn.execute('DELETE FROM log_entry_tags WHERE tag_name = ?', (old_name,))


def resolve_new_tag(conn, raw):
    """Turn a free-text tag into the name to attach. An existing managed or
    pending tag is reused regardless of case; anything else becomes pending."""
    name = raw.strip().lower()
    if not name:
        return None
    existing = find_name(conn, 'tags', name) or find_name(conn, 'pending_tags', name)
    if existing:
        return existing
    conn.execute('INSERT OR IGNORE INTO pending_tags (name) VALUES (?)', (name,))
    return name


def save_tags_for_entry(conn, entry_id, selected_tags, new_tag_raw):
    """
    Persist tags for an entry.
    - selected_tags: tag names ticked in the form. Managed tags are listed there,
      and so is every tag the entry already carries (pending, or removed from the
      managed list), so unticking one removes it.
    - new_tag_raw:   free-text tag typed by the user (may be empty).
    """
    allowed = {r['name'] for r in conn.execute('SELECT name FROM tags')}
    allowed |= {r['name'] for r in conn.execute('SELECT name FROM pending_tags')}
    allowed |= set(get_tags_for_entry(conn, entry_id))

    tags = []
    for tag in selected_tags:
        tag = tag.strip()
        if tag and tag in allowed and tag not in tags:
            tags.append(tag)

    new_tag = resolve_new_tag(conn, new_tag_raw)
    if new_tag and new_tag not in tags:
        tags.append(new_tag)

    conn.execute('DELETE FROM log_entry_tags WHERE entry_id = ?', (entry_id,))
    conn.executemany(
        'INSERT OR IGNORE INTO log_entry_tags (entry_id, tag_name) VALUES (?, ?)',
        [(entry_id, tag) for tag in tags]
    )


# ── Search ─────────────────────────────────────────────────────────────────────
def build_search_query(args, mode):
    """Build a parameterised SQL query from request args for search and report."""
    sql    = 'SELECT * FROM log_entries WHERE 1=1'
    params = []

    query = args.get('q', '').strip()
    if query:
        if mode == 'advanced':
            sql += (' AND (description LIKE ? OR username LIKE ?'
                    ' OR location LIKE ? OR area LIKE ?'
                    ' OR category LIKE ? OR severity LIKE ?)')
            params.extend([f'%{query}%'] * 6)
        else:
            sql += ' AND description LIKE ?'
            params.append(f'%{query}%')

    if mode == 'advanced':
        for field in LOOKUP_FIELDS:
            val = args.get(field, '').strip()
            if val:
                sql += f' AND {field} = ?'
                params.append(val)

        recurrent_val = args.get('recurrent', '')
        if recurrent_val == '1':
            sql += ' AND recurrent = 1'
        elif recurrent_val == '0':
            sql += ' AND recurrent = 0'

        date_from = args.get('date_from', '').strip()
        date_to   = args.get('date_to', '').strip()
        if date_from:
            sql += ' AND entry_datetime >= ?'
            params.append(date_from)
        if date_to:
            sql += ' AND entry_datetime <= ?'
            params.append(date_to + 'T23:59')

        tag_filter = args.get('tag', '').strip()
        if tag_filter:
            sql += ' AND id IN (SELECT entry_id FROM log_entry_tags WHERE tag_name = ?)'
            params.append(tag_filter)

    sql += ' ORDER BY entry_datetime DESC, id DESC'
    return sql, params


def describe_filters(args, mode):
    """Human-readable list of the filters a search used, for the PDF report."""
    parts = []
    query = args.get('q', '').strip()
    if query:
        where = 'all text fields' if mode == 'advanced' else 'description'
        parts.append(f'"{query}" in {where}')
    if mode == 'advanced':
        for field in LOOKUP_FIELDS:
            val = args.get(field, '').strip()
            if val:
                parts.append(f'{field} = {val}')
        if args.get('recurrent') in ('0', '1'):
            parts.append('recurrent = ' + ('yes' if args.get('recurrent') == '1' else 'no'))
        date_from = args.get('date_from', '').strip()
        date_to = args.get('date_to', '').strip()
        if date_from or date_to:
            parts.append(f'dates {date_from or "…"} to {date_to or "…"}')
        if args.get('tag', '').strip():
            parts.append(f'tag = {args.get("tag").strip()}')
    return parts


def paginate(conn, sql, params, page):
    """Run `sql` for one page of PAGE_SIZE rows. Returns (rows, pager)."""
    total = conn.execute(f'SELECT COUNT(*) FROM ({sql})', params).fetchone()[0]
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = min(max(page or 1, 1), pages)
    rows = conn.execute(sql + ' LIMIT ? OFFSET ?',
                        params + [PAGE_SIZE, (page - 1) * PAGE_SIZE]).fetchall()

    window = []
    for n in range(1, pages + 1):
        if n in (1, pages) or abs(n - page) <= 2:
            window.append(n)
        elif window[-1] is not None:
            window.append(None)   # rendered as an ellipsis
    pager = {
        'page': page, 'pages': pages, 'total': total, 'window': window,
        'first': (page - 1) * PAGE_SIZE + 1 if total else 0,
        'last': min(page * PAGE_SIZE, total),
    }
    return rows, pager


# ── Home Assistant users ───────────────────────────────────────────────────────
_ha_users_cache = {'at': None, 'users': []}
_ha_users_lock = threading.Lock()


def _fetch_ha_users():
    headers = {'Authorization': f'Bearer {SUPERVISOR_TOKEN}'}
    r = req.get(f'{HA_API}/states', headers=headers, timeout=5)
    r.raise_for_status()
    return sorted(
        state.get('attributes', {}).get('friendly_name') or state['entity_id']
        for state in r.json()
        if state['entity_id'].startswith('person.')
    )


def get_ha_users():
    """Names of the HA 'person' entities, cached for HA_USERS_TTL seconds."""
    if not SUPERVISOR_TOKEN:
        return []
    with _ha_users_lock:
        at = _ha_users_cache['at']
        if at is not None and time.monotonic() - at < HA_USERS_TTL:
            return _ha_users_cache['users']
        try:
            users = _fetch_ha_users()
        except Exception as e:   # network, HTTP or JSON error: keep the last good list
            app.logger.warning('HA user fetch failed: %s', e)
            return _ha_users_cache['users']
        _ha_users_cache.update(at=time.monotonic(), users=users)
        return users


# ── Entry form ─────────────────────────────────────────────────────────────────
def entry_values_from_form(form):
    values = {
        'username':       form.get('username', '').strip(),
        'entry_datetime': form.get('entry_datetime', '').strip(),
        'description':    form.get('description', '').strip(),
        'recurrent':      1 if form.get('recurrent') else 0,
    }
    for field in LOOKUP_FIELDS:
        values[field] = form.get(field, '').strip()
    return values


def validate_entry(values):
    """Return a list of problems; normalises entry_datetime in place."""
    problems = []
    if not values['username']:
        problems.append('User is required.')
    if not values['description']:
        problems.append('Description is required.')
    dt = values['entry_datetime']
    if not dt:
        problems.append('Date and time are required.')
    else:
        try:
            values['entry_datetime'] = datetime.strptime(dt[:16], '%Y-%m-%dT%H:%M').strftime('%Y-%m-%dT%H:%M')
        except ValueError:
            problems.append('Date and time are not valid.')
    return problems


def render_entry_form(entry, entry_tags, entry_id=None, new_tag=''):
    conn = get_db()
    pending_names = [r['name'] for r in conn.execute('SELECT name FROM pending_tags')]
    return render_template('entry_form.html',
                           entry=entry,
                           entry_id=entry_id,
                           entry_tags=entry_tags,
                           pending_names=pending_names,
                           new_tag=new_tag,
                           ha_users=get_ha_users(),
                           **get_lookup_context())


def _entry_params(values):
    return (values['username'], values['entry_datetime'], values['location'], values['area'],
            values['category'], values['severity'], values['description'], values['recurrent'])


# ── Routes: Entries ────────────────────────────────────────────────────────────
@app.route('/')
def index():
    conn = get_db()
    sql, params = build_search_query({}, 'basic')
    entries, pager = paginate(conn, sql, params, request.args.get('page', 1, type=int))
    return render_template('index.html', entries=entries, pager=pager,
                           tag_map=get_tag_map(conn, [e['id'] for e in entries]))


@app.route('/new', methods=['GET', 'POST'])
def new_entry():
    if request.method == 'POST':
        values = entry_values_from_form(request.form)
        problems = validate_entry(values)
        if problems:
            for problem in problems:
                flash(problem, 'danger')
            return render_entry_form(values, request.form.getlist('tags'),
                                     new_tag=request.form.get('new_tag', ''))
        conn = get_db()
        cur = conn.execute(
            '''INSERT INTO log_entries
               (username, entry_datetime, location, area, category,
                severity, description, recurrent)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)''',
            _entry_params(values))
        save_tags_for_entry(conn, cur.lastrowid,
                            request.form.getlist('tags'),
                            request.form.get('new_tag', ''))
        conn.commit()
        flash('Entry saved successfully!', 'success')
        return redirect(url_for('index'))

    entry = {field: '' for field in LOOKUP_FIELDS}
    entry.update(username=current_user_name(),
                 entry_datetime=datetime.now().strftime('%Y-%m-%dT%H:%M'),
                 description='', recurrent=0)
    return render_entry_form(entry, [])


@app.route('/entry/<int:entry_id>/edit', methods=['GET', 'POST'])
def edit_entry(entry_id):
    conn = get_db()
    entry = conn.execute('SELECT * FROM log_entries WHERE id = ?', (entry_id,)).fetchone()
    if entry is None:
        flash('Entry not found.', 'danger')
        return redirect(url_for('index'))

    if request.method == 'POST':
        values = entry_values_from_form(request.form)
        problems = validate_entry(values)
        if problems:
            for problem in problems:
                flash(problem, 'danger')
            return render_entry_form(values, request.form.getlist('tags'), entry_id=entry_id,
                                     new_tag=request.form.get('new_tag', ''))
        conn.execute(
            '''UPDATE log_entries
               SET username=?, entry_datetime=?, location=?, area=?,
                   category=?, severity=?, description=?, recurrent=?
               WHERE id=?''',
            _entry_params(values) + (entry_id,))
        save_tags_for_entry(conn, entry_id,
                            request.form.getlist('tags'),
                            request.form.get('new_tag', ''))
        conn.commit()
        flash('Entry updated successfully!', 'success')
        return redirect(url_for('index'))

    return render_entry_form(dict(entry), get_tags_for_entry(conn, entry_id), entry_id=entry_id)


@app.route('/entry/<int:entry_id>/delete', methods=['POST'])
def delete_entry(entry_id):
    conn = get_db()
    deleted = conn.execute('DELETE FROM log_entries WHERE id = ?', (entry_id,)).rowcount
    conn.commit()
    if deleted:
        flash('Entry deleted.', 'info')
    else:
        flash('Entry not found.', 'warning')
    return redirect(url_for('index'))


# ── Routes: Search ─────────────────────────────────────────────────────────────
@app.route('/search')
def search():
    mode = request.args.get('mode', 'basic')
    if mode not in SEARCH_MODES:
        mode = 'basic'
    results, pager, tag_map = None, None, {}

    # A search has been run once the form was submitted (it always sends `mode`).
    if 'mode' in request.args:
        conn = get_db()
        sql, params = build_search_query(request.args, mode)
        results, pager = paginate(conn, sql, params, request.args.get('page', 1, type=int))
        tag_map = get_tag_map(conn, [e['id'] for e in results])

    report_args = [(k, v) for k, v in request.args.items(multi=True) if k != 'page']
    return render_template('search.html',
                           results=results,
                           pager=pager,
                           mode=mode,
                           query=request.args.get('q', '').strip(),
                           args=request.args if mode == 'advanced' else {},
                           report_args=report_args,
                           tag_map=tag_map,
                           **get_lookup_context())


# ── Routes: Manual ─────────────────────────────────────────────────────────────
@app.route('/manual')
def manual():
    return render_template('manual.html')


# ── Routes: Settings ───────────────────────────────────────────────────────────
@app.route('/settings')
@settings_access_required
def settings():
    conn = get_db()
    pending = conn.execute('SELECT * FROM pending_tags ORDER BY submitted_at DESC').fetchall()
    return render_template('settings.html', pending_tags=pending, **get_lookup_context())


@app.route('/settings/add/<table>', methods=['POST'])
@settings_access_required
def add_table_item(table):
    if table not in ALLOWED_TABLES:
        return 'Invalid', 400
    name = request.form.get('name', '').strip()
    if not name:
        return redirect(url_for('settings'))
    conn = get_db()
    existing = find_name(conn, table, name)
    if existing:
        flash(f'"{existing}" already exists.', 'warning')
        return redirect(url_for('settings'))
    conn.execute(f'INSERT INTO {table} (name) VALUES (?)', (name,))
    if table == 'tags':
        # A pending tag with the same name is approved by adding it.
        pending = find_name(conn, 'pending_tags', name)
        if pending:
            merge_tag(conn, pending, name)
            conn.execute('DELETE FROM pending_tags WHERE name = ?', (pending,))
    conn.commit()
    flash(f'Added "{name}".', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/delete/<table>/<int:item_id>', methods=['POST'])
@settings_access_required
def delete_table_item(table, item_id):
    if table not in ALLOWED_TABLES:
        return 'Invalid', 400
    conn = get_db()
    row = conn.execute(f'SELECT name FROM {table} WHERE id = ?', (item_id,)).fetchone()
    if row:
        conn.execute(f'DELETE FROM {table} WHERE id = ?', (item_id,))
        conn.commit()
        flash(f'Deleted "{row["name"]}".', 'info')
    else:
        flash('Item not found.', 'warning')
    return redirect(url_for('settings'))


@app.route('/settings/pending-tags/approve/<int:tag_id>', methods=['POST'])
@settings_access_required
def approve_pending_tag(tag_id):
    conn = get_db()
    row = conn.execute('SELECT name FROM pending_tags WHERE id = ?', (tag_id,)).fetchone()
    if not row:
        flash('Pending tag not found.', 'danger')
        return redirect(url_for('settings'))
    name = row['name']
    managed = find_name(conn, 'tags', name)
    if managed:
        merge_tag(conn, name, managed)   # same tag in another case: use the managed spelling
    else:
        conn.execute('INSERT INTO tags (name) VALUES (?)', (name,))
    conn.execute('DELETE FROM pending_tags WHERE id = ?', (tag_id,))
    conn.commit()
    flash(f'Tag "{managed or name}" approved.', 'success')
    return redirect(url_for('settings'))


@app.route('/settings/pending-tags/reject/<int:tag_id>', methods=['POST'])
@settings_access_required
def reject_pending_tag(tag_id):
    conn = get_db()
    row = conn.execute('SELECT name FROM pending_tags WHERE id = ?', (tag_id,)).fetchone()
    if not row:
        flash('Pending tag not found.', 'danger')
        return redirect(url_for('settings'))

    old_name = row['name']
    new_replacement = request.form.get('new_replacement_tag', '').strip().lower()
    existing_replacement = request.form.get('replacement_tag', '').strip()
    replacement = None

    if new_replacement:
        replacement = find_name(conn, 'tags', new_replacement)
        if not replacement:
            conn.execute('INSERT INTO tags (name) VALUES (?)', (new_replacement,))
            replacement = new_replacement
    elif existing_replacement:
        replacement = find_name(conn, 'tags', existing_replacement)
        if not replacement:
            flash(f'Replacement tag "{existing_replacement}" does not exist.', 'danger')
            return redirect(url_for('settings'))

    if replacement:
        merge_tag(conn, old_name, replacement)
    else:
        conn.execute('DELETE FROM log_entry_tags WHERE tag_name = ?', (old_name,))
    conn.execute('DELETE FROM pending_tags WHERE id = ?', (tag_id,))
    conn.commit()

    if replacement:
        flash(f'Tag "{old_name}" rejected and replaced with "{replacement}" in all entries.', 'warning')
    else:
        flash(f'Tag "{old_name}" rejected and removed from all entries.', 'warning')
    return redirect(url_for('settings'))


# ── Routes: PDF Report ─────────────────────────────────────────────────────────
@app.route('/report')
def generate_report():
    mode = request.args.get('mode', 'basic')
    if mode not in SEARCH_MODES:
        mode = 'basic'
    conn = get_db()
    sql, params = build_search_query(request.args, mode)
    entries = conn.execute(sql, params).fetchall()
    tag_map = get_tag_map(conn, [e['id'] for e in entries])

    buf = io.BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(A4),
                            leftMargin=1.5*cm, rightMargin=1.5*cm,
                            topMargin=1.5*cm, bottomMargin=1.5*cm,
                            title='Logbook Report')
    styles = getSampleStyleSheet()
    cell_style = styles['Normal'].clone('cell_style', fontSize=7, leading=9)
    head_style = cell_style.clone('head_style', fontName='Helvetica-Bold', textColor=colors.white)

    def cell(text):
        return Paragraph(html.escape((text or '').strip()).replace('\n', '<br/>'), cell_style)

    filters = describe_filters(request.args, mode)
    story = [
        Paragraph('Logbook Report', styles['Title']),
        Paragraph(f'Generated: {datetime.now().strftime("%d-%m-%Y %H:%M")}', styles['Normal']),
        Paragraph(html.escape('Filters: ' + ('; '.join(filters) if filters else 'none (all entries)')),
                  styles['Normal']),
        Paragraph(f'Results: {len(entries)}', styles['Normal']),
        Spacer(1, 0.4*cm),
    ]

    header = ['#', 'Date/Time', 'User', 'Location', 'Area', 'Category', 'Severity', 'Rec.',
              'Description', 'Tags']
    data = [[Paragraph(h, head_style) for h in header]] + [
        [
            cell(str(e['id'])),
            cell(fmt_dt(e['entry_datetime'])),
            cell(e['username']),
            cell(e['location']),
            cell(e['area']),
            cell(e['category']),
            cell(e['severity']),
            cell('Yes' if e['recurrent'] else 'No'),
            cell(e['description']),
            cell(', '.join(tag_map.get(e['id'], []))),
        ]
        for e in entries
    ]

    # Landscape A4 leaves 26.7 cm between the margins.
    widths = [1.0*cm, 2.5*cm, 2.6*cm, 2.4*cm, 2.2*cm, 2.4*cm, 2.0*cm, 1.1*cm, 7.5*cm, 3.0*cm]
    t = Table(data, colWidths=widths, repeatRows=1)
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1,  0), colors.HexColor('#0078d7')),
        ('GRID',       (0, 0), (-1, -1), 0.5, colors.HexColor('#cccccc')),
        ('VALIGN',     (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f4f6f8')]),
    ]))
    story.append(t)
    doc.build(story)
    buf.seek(0)

    fname = f'logbook_{datetime.now().strftime("%Y%m%d_%H%M")}.pdf'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/pdf')


# ── Routes: Backup & Restore ───────────────────────────────────────────────────
def snapshot_db(dest_path):
    """Write a consistent copy of the live database with SQLite's online backup."""
    src = connect()
    dst = sqlite3.connect(dest_path)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def write_backup_zip(target):
    """Write a ZIP containing a consistent `logbook.db` to a path or file object."""
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = os.path.join(tmp, 'logbook.db')
        snapshot_db(snapshot)
        with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as z:
            z.write(snapshot, 'logbook.db')


def check_restored_db(path):
    """Return a problem description, or None when `path` is a usable logbook database."""
    try:
        conn = sqlite3.connect(path)
        try:
            result = conn.execute('PRAGMA integrity_check').fetchone()[0]
            if result != 'ok':
                return f'the database is damaged ({result})'
            has_entries = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'log_entries'").fetchone()
            if not has_entries:
                return 'it is not a Logbook database (no log_entries table)'
        finally:
            conn.close()
    except sqlite3.DatabaseError as e:
        return f'it is not a SQLite database ({e})'
    return None


@app.route('/backup')
@settings_access_required
def backup():
    if not os.path.exists(DB_PATH):
        flash('No database found.', 'warning')
        return redirect(url_for('settings'))
    buf = io.BytesIO()
    write_backup_zip(buf)
    buf.seek(0)
    fname = f'logbook_backup_{datetime.now().strftime("%Y%m%d_%H%M")}.zip'
    return send_file(buf, as_attachment=True, download_name=fname,
                     mimetype='application/zip')


@app.route('/backup/auto', methods=['POST'])
def backup_auto():
    """Create a timestamped ZIP backup under /share/logbook for automations."""
    if not os.path.exists(DB_PATH):
        return 'No database found', 404

    # Verify /share is the real HA share mount, not an empty container directory
    if not os.path.ismount(SHARE_DIR):
        return 'Share folder not mounted — rebuild or reinstall the add-on to apply map: share:rw', 503

    try:
        os.makedirs(BACKUP_DIR, exist_ok=True)
        dest_zip = os.path.join(BACKUP_DIR,
                                f'logbook_backup_{datetime.now().strftime("%Y%m%d_%H%M%S")}.zip')
        # Write under a temporary name so a failed run never leaves a partial ZIP.
        write_backup_zip(dest_zip + '.tmp')
        os.replace(dest_zip + '.tmp', dest_zip)

        # Keep only the most recent automated backups
        files = sorted(glob.glob(os.path.join(BACKUP_DIR, 'logbook_backup_*.zip')))
        for old_file in files[:-AUTO_BACKUP_KEEP]:
            try:
                os.remove(old_file)
            except OSError:
                pass

        return f'Backup saved to {dest_zip}', 200

    except Exception as e:
        app.logger.exception('Automated backup failed')
        return f'Backup failed: {e}', 500


@app.route('/restore', methods=['POST'])
@settings_access_required
def restore():
    f = request.files.get('backup_file')
    if not f or not f.filename.lower().endswith('.zip'):
        flash('Please upload a valid .zip backup file.', 'danger')
        return redirect(url_for('settings'))

    tmp_path = os.path.join(DATA_DIR, '.restore_upload.db')
    try:
        with zipfile.ZipFile(f, 'r') as z:
            try:
                info = z.getinfo('logbook.db')
            except KeyError:
                flash('Invalid backup: logbook.db not found inside zip.', 'danger')
                return redirect(url_for('settings'))
            if info.file_size > MAX_RESTORE_BYTES:
                flash('Invalid backup: logbook.db is larger than 1 GB.', 'danger')
                return redirect(url_for('settings'))
            with z.open(info) as src, open(tmp_path, 'wb') as dst:
                shutil.copyfileobj(src, dst)

        problem = check_restored_db(tmp_path)
        if problem:
            flash(f'Restore refused: {problem}. The current database was not changed.', 'danger')
            return redirect(url_for('settings'))

        if os.path.exists(DB_PATH):
            pre_restore = DB_PATH + '.pre_restore'
            if os.path.exists(pre_restore):
                os.remove(pre_restore)
            snapshot_db(pre_restore)
        close_db()
        os.replace(tmp_path, DB_PATH)
        init_db()   # adds tables and indexes that an older backup may lack
        flash('Database restored successfully!', 'success')
    except zipfile.BadZipFile:
        flash('Restore failed: the file is not a valid ZIP archive.', 'danger')
    except Exception as e:
        app.logger.exception('Restore failed')
        flash(f'Restore failed: {e}', 'danger')
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
    return redirect(url_for('settings'))


@app.errorhandler(413)
def upload_too_large(_e):
    flash('The uploaded file is too large.', 'danger')
    return redirect(url_for('settings'))


# ── Entry point ────────────────────────────────────────────────────────────────
def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    from waitress import serve
    init_db()
    serve(app, host='0.0.0.0', port=8099, threads=8)


if __name__ == '__main__':
    main()
