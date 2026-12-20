import io
import os
import sqlite3
import zipfile

import pytest

from conftest import CSRF, db, post

ADMIN = {'X-Ingress-Path': '/api/hassio_ingress/abc', 'X-Remote-User-Id': '1',
         'X-Remote-User-Groups': 'system-admin,system-users'}
USER = {'X-Ingress-Path': '/api/hassio_ingress/abc', 'X-Remote-User-Id': '2',
        'X-Remote-User-Groups': 'system-users'}


def make_entry(client, **fields):
    data = {'username': 'Alice', 'entry_datetime': '2026-01-02T03:04', 'description': 'Something'}
    data.update(fields)
    return post(client, '/new', data)


def entry_ids(lb):
    return [r[0] for r in db(lb).execute('SELECT id FROM log_entries ORDER BY id')]


def entry_tags(lb, entry_id):
    return sorted(r[0] for r in db(lb).execute(
        'SELECT tag_name FROM log_entry_tags WHERE entry_id = ?', (entry_id,)))


def add_item(client, table, name):
    return post(client, f'/settings/add/{table}', {'name': name})


# ── Pages and CSRF ─────────────────────────────────────────────────────────────
@pytest.mark.parametrize('url', ['/', '/new', '/search', '/settings', '/manual'])
def test_pages_render(client, url):
    assert client.get(url).status_code == 200


def test_post_without_csrf_token_is_refused(client):
    r = client.post('/new', data={'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                                  'description': 'x'})
    assert r.status_code == 403
    assert b'Form expired' in r.data


def test_ingress_prefix_in_links(client):
    r = client.get('/', headers={'X-Ingress-Path': '/api/hassio_ingress/xyz'})
    assert b'href="/api/hassio_ingress/xyz/new"' in r.data


# ── Entries ────────────────────────────────────────────────────────────────────
def test_create_edit_delete_entry(client, lb):
    assert make_entry(client).status_code == 302
    (eid,) = entry_ids(lb)
    r = post(client, f'/entry/{eid}/edit', {'username': 'Bob', 'entry_datetime': '2026-02-03T04:05',
                                            'description': 'Changed', 'recurrent': 'on'})
    assert r.status_code == 302
    row = db(lb).execute('SELECT * FROM log_entries WHERE id = ?', (eid,)).fetchone()
    assert (row['username'], row['description'], row['recurrent']) == ('Bob', 'Changed', 1)
    assert post(client, f'/entry/{eid}/delete').status_code == 302
    assert entry_ids(lb) == []


@pytest.mark.parametrize('missing', ['username', 'entry_datetime', 'description'])
def test_required_fields_are_checked_on_the_server(client, lb, missing):
    r = make_entry(client, **{missing: '  ', 'location': 'Kitchen'})
    assert r.status_code == 200
    assert entry_ids(lb) == []
    # The form is shown again with what was typed.
    assert b'Kitchen' in r.data


def test_description_required_when_editing(client, lb):
    make_entry(client)
    (eid,) = entry_ids(lb)
    post(client, f'/entry/{eid}/edit', {'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                                        'description': ''})
    assert db(lb).execute('SELECT description FROM log_entries').fetchone()[0] == 'Something'


def test_invalid_datetime_is_refused_and_seconds_are_dropped(client, lb):
    make_entry(client, entry_datetime='yesterday')
    assert entry_ids(lb) == []
    make_entry(client, entry_datetime='2026-01-02T03:04:59')
    assert db(lb).execute('SELECT entry_datetime FROM log_entries').fetchone()[0] == '2026-01-02T03:04'


def test_html_is_escaped(client):
    make_entry(client, description='<script>alert(1)</script>')
    r = client.get('/')
    assert b'<script>alert(1)</script>' not in r.data
    assert b'&lt;script&gt;' in r.data


def test_edit_keeps_lookup_values_deleted_from_the_list(client, lb):
    add_item(client, 'locations', 'Garage')
    make_entry(client, location='Garage')
    (eid,) = entry_ids(lb)
    loc_id = db(lb).execute("SELECT id FROM locations WHERE name = 'Garage'").fetchone()[0]
    post(client, f'/settings/delete/locations/{loc_id}')

    r = client.get(f'/entry/{eid}/edit')
    assert b'<option value="Garage" selected>Garage (no longer in list)</option>' in r.data


def test_edit_keeps_author_missing_from_person_list(client, lb, monkeypatch):
    monkeypatch.setattr(lb, 'SUPERVISOR_TOKEN', 'x')
    monkeypatch.setattr(lb, '_fetch_ha_users', lambda: ['Alice', 'Bob'])
    make_entry(client, username='Carol')
    (eid,) = entry_ids(lb)
    r = client.get(f'/entry/{eid}/edit')
    assert b'<option value="Carol" selected>Carol</option>' in r.data


# ── Current user ───────────────────────────────────────────────────────────────
def test_new_entry_preselects_display_name(client, lb, monkeypatch):
    monkeypatch.setattr(lb, 'SUPERVISOR_TOKEN', 'x')
    monkeypatch.setattr(lb, '_fetch_ha_users', lambda: ['Alice Smith', 'José Lima'])
    # Home Assistant sends UTF-8; WSGI hands it over decoded as latin-1.
    raw = 'José Lima'.encode('utf-8').decode('latin-1')
    r = client.get('/new', headers={'X-Remote-User-Name': 'jose', 'X-Remote-User-Display-Name': raw})
    page = r.data.decode('utf-8')
    assert '<option value="José Lima" selected>' in page
    assert 'value="jose"' not in page


def test_ha_users_are_cached(lb, monkeypatch):
    calls = []
    monkeypatch.setattr(lb, 'SUPERVISOR_TOKEN', 'x')
    monkeypatch.setattr(lb, '_fetch_ha_users', lambda: calls.append(1) or ['A'])
    assert lb.get_ha_users() == ['A']
    assert lb.get_ha_users() == ['A']
    assert len(calls) == 1


def test_ha_users_failure_keeps_last_list(lb, monkeypatch):
    monkeypatch.setattr(lb, 'SUPERVISOR_TOKEN', 'x')
    lb._ha_users_cache.update(at=-10_000.0, users=['Old'])

    def boom():
        raise OSError('down')
    monkeypatch.setattr(lb, '_fetch_ha_users', boom)
    assert lb.get_ha_users() == ['Old']


# ── Confirmation dialogs (script injection) ────────────────────────────────────
def test_names_with_quotes_cannot_inject_script(client):
    name = "x');alert(document.domain);//\"<b>"
    add_item(client, 'locations', name)
    add_item(client, 'tags', name)
    page = client.get('/settings').data.decode('utf-8')
    assert 'onsubmit' not in page and 'onclick' not in page
    assert 'data-confirm="Delete &quot;x&#39;);alert(document.domain);//&#34;&lt;b&gt;&quot;?"' in page


# ── Tags ───────────────────────────────────────────────────────────────────────
def test_new_tag_goes_to_pending_and_survives_edit(client, lb):
    make_entry(client, new_tag='Leak')
    (eid,) = entry_ids(lb)
    assert entry_tags(lb, eid) == ['leak']
    assert db(lb).execute('SELECT name FROM pending_tags').fetchall()[0][0] == 'leak'

    page = client.get(f'/entry/{eid}/edit').data.decode('utf-8')
    assert 'value="leak"' in page and '⏳' in page
    # The browser sends the ticked checkbox back.
    post(client, f'/entry/{eid}/edit', {'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                                        'description': 'x', 'tags': ['leak']})
    assert entry_tags(lb, eid) == ['leak']


def test_unticking_a_tag_removes_it(client, lb):
    add_item(client, 'tags', 'water')
    make_entry(client, tags=['water'], new_tag='odd')
    (eid,) = entry_ids(lb)
    post(client, f'/entry/{eid}/edit', {'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                                        'description': 'x', 'tags': ['water']})
    assert entry_tags(lb, eid) == ['water']


def test_deleted_managed_tag_is_kept_on_edit(client, lb):
    add_item(client, 'tags', 'water')
    make_entry(client, tags=['water'])
    (eid,) = entry_ids(lb)
    tag_id = db(lb).execute("SELECT id FROM tags WHERE name = 'water'").fetchone()[0]
    post(client, f'/settings/delete/tags/{tag_id}')

    page = client.get(f'/entry/{eid}/edit').data.decode('utf-8')
    assert 'water (not in list)' in page
    post(client, f'/entry/{eid}/edit', {'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                                        'description': 'x', 'tags': ['water']})
    assert entry_tags(lb, eid) == ['water']


def test_unknown_tags_from_a_forged_form_are_ignored(client, lb):
    make_entry(client, tags=['not-a-tag'])
    (eid,) = entry_ids(lb)
    assert entry_tags(lb, eid) == []


def test_new_tag_reuses_managed_tag_regardless_of_case(client, lb):
    add_item(client, 'tags', 'Water')
    make_entry(client, new_tag='WATER')
    (eid,) = entry_ids(lb)
    assert entry_tags(lb, eid) == ['Water']
    assert db(lb).execute('SELECT COUNT(*) FROM pending_tags').fetchone()[0] == 0


def test_duplicate_lookup_names_are_refused_regardless_of_case(client, lb):
    add_item(client, 'areas', 'Roof')
    add_item(client, 'areas', 'roof')
    assert db(lb).execute('SELECT COUNT(*) FROM areas').fetchone()[0] == 1


def test_approve_pending_tag(client, lb):
    make_entry(client, new_tag='leak')
    pid = db(lb).execute('SELECT id FROM pending_tags').fetchone()[0]
    post(client, f'/settings/pending-tags/approve/{pid}')
    assert db(lb).execute('SELECT name FROM tags').fetchall()[0][0] == 'leak'
    assert db(lb).execute('SELECT COUNT(*) FROM pending_tags').fetchone()[0] == 0


def test_reject_with_replacement(client, lb):
    add_item(client, 'tags', 'water')
    make_entry(client, new_tag='leak')
    make_entry(client, tags=['water'], new_tag='leak')
    a, b = entry_ids(lb)
    pid = db(lb).execute('SELECT id FROM pending_tags').fetchone()[0]
    post(client, f'/settings/pending-tags/reject/{pid}', {'replacement_tag': 'water'})
    assert entry_tags(lb, a) == ['water']
    assert entry_tags(lb, b) == ['water']


def test_reject_replacing_with_same_name_keeps_the_tag(client, lb):
    make_entry(client, new_tag='leak')
    (eid,) = entry_ids(lb)
    pid = db(lb).execute('SELECT id FROM pending_tags').fetchone()[0]
    post(client, f'/settings/pending-tags/reject/{pid}', {'new_replacement_tag': 'Leak'})
    assert entry_tags(lb, eid) == ['leak']
    assert db(lb).execute('SELECT name FROM tags').fetchall()[0][0] == 'leak'


def test_reject_without_replacement_removes_tag(client, lb):
    make_entry(client, new_tag='leak')
    (eid,) = entry_ids(lb)
    pid = db(lb).execute('SELECT id FROM pending_tags').fetchone()[0]
    post(client, f'/settings/pending-tags/reject/{pid}')
    assert entry_tags(lb, eid) == []


def test_reject_with_unknown_replacement_is_refused(client, lb):
    make_entry(client, new_tag='leak')
    (eid,) = entry_ids(lb)
    pid = db(lb).execute('SELECT id FROM pending_tags').fetchone()[0]
    post(client, f'/settings/pending-tags/reject/{pid}', {'replacement_tag': 'nope'})
    assert entry_tags(lb, eid) == ['leak']


# ── Settings access ────────────────────────────────────────────────────────────
@pytest.mark.parametrize('url', ['/settings', '/backup'])
def test_non_admin_cannot_open_settings(client, url):
    assert client.get(url, headers=USER).status_code == 403


def test_non_admin_cannot_change_settings(client, lb):
    r = post(client, '/settings/add/locations', {'name': 'X'}, headers=USER)
    assert r.status_code == 403
    assert db(lb).execute('SELECT COUNT(*) FROM locations').fetchone()[0] == 0


def test_non_admin_does_not_see_settings_link(client):
    assert b'>Settings</a>' not in client.get('/', headers=USER).data
    assert b'>Settings</a>' in client.get('/', headers=ADMIN).data


def test_admin_and_direct_port_can_open_settings(client):
    assert client.get('/settings', headers=ADMIN).status_code == 200
    assert client.get('/settings').status_code == 200


def test_option_off_opens_settings_to_everyone(client, lb, monkeypatch):
    monkeypatch.setattr(lb, 'SETTINGS_ADMIN_ONLY', False)
    assert client.get('/settings', headers=USER).status_code == 200


def test_non_admin_can_still_create_entries(client, lb):
    r = post(client, '/new', {'username': 'A', 'entry_datetime': '2026-01-01T00:00',
                              'description': 'x'}, headers=USER)
    assert r.status_code == 302
    assert len(entry_ids(lb)) == 1


# ── Search, paging and report ──────────────────────────────────────────────────
def test_search_page_shows_no_results_before_a_search(client):
    page = client.get('/search').data
    assert b'result(s)' not in page and b'Download PDF' not in page


def test_basic_and_advanced_search(client, lb):
    add_item(client, 'locations', 'Garage')
    make_entry(client, description='door stuck', location='Garage')
    make_entry(client, description='light out')
    assert b'1 result(s)' in client.get('/search?mode=basic&q=door').data
    r = client.get('/search?mode=advanced&q=&location=Garage&date_from=2026-01-01')
    assert b'1 result(s)' in r.data
    # The filters of the last search stay selected.
    assert b'<option value="Garage" selected>' in r.data
    assert b'value="2026-01-01"' in r.data


def test_pagination(client, lb):
    conn = db(lb)
    conn.executemany('INSERT INTO log_entries (username, entry_datetime, description) VALUES (?, ?, ?)',
                     [('A', f'2026-01-01T00:{i % 60:02d}', f'n{i}') for i in range(120)])
    conn.commit()
    first = client.get('/').data.decode('utf-8')
    assert 'Showing 1–50 of 120' in first
    last = client.get('/?page=3').data.decode('utf-8')
    assert 'Showing 101–120 of 120' in last
    assert 'Showing 101–120 of 120' in client.get('/?page=99').data.decode('utf-8')
    found = client.get('/search?mode=basic&q=n&page=2').data.decode('utf-8')
    assert 'Showing 51–100 of 120' in found
    assert 'q=n&amp;page=1' in found or 'page=1&amp;q=n' in found


def test_pdf_report(client, lb):
    make_entry(client, description='a very long description ' * 40, username='Someone with a long name')
    r = client.get('/report?mode=advanced&q=long')
    assert r.status_code == 200
    assert r.mimetype == 'application/pdf'
    assert r.data.startswith(b'%PDF')


def test_describe_filters(lb):
    args = {'q': 'door', 'location': 'Garage', 'recurrent': '1', 'date_from': '2026-01-01', 'tag': 't'}
    assert lb.describe_filters(args, 'advanced') == [
        '"door" in all text fields', 'location = Garage', 'recurrent = yes',
        'dates 2026-01-01 to …', 'tag = t']
    assert lb.describe_filters({}, 'basic') == []


# ── Backup and restore ─────────────────────────────────────────────────────────
def zip_bytes(member_name, content):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as z:
        z.writestr(member_name, content)
    buf.seek(0)
    return buf


def upload(client, buf, name='backup.zip'):
    return client.post('/restore', data={'_csrf_token': CSRF, 'backup_file': (buf, name)},
                       content_type='multipart/form-data')


def test_backup_download_is_a_valid_database(client, lb, tmp_path):
    make_entry(client)
    r = client.get('/backup')
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.data)) as z:
        (tmp_path / 'b.db').write_bytes(z.read('logbook.db'))
    conn = sqlite3.connect(tmp_path / 'b.db')
    assert conn.execute('SELECT COUNT(*) FROM log_entries').fetchone()[0] == 1
    conn.close()


def test_restore_round_trip(client, lb):
    make_entry(client, description='first')
    backup = client.get('/backup').data
    make_entry(client, description='second')
    r = upload(client, io.BytesIO(backup))
    assert r.status_code == 302
    assert [x[0] for x in db(lb).execute('SELECT description FROM log_entries')] == ['first']
    assert os.path.exists(lb.DB_PATH + '.pre_restore')


@pytest.mark.parametrize('member,content', [
    ('other.db', b'x'),
    ('logbook.db', b'this is not a database'),
])
def test_restore_refuses_bad_backups(client, lb, member, content):
    make_entry(client)
    upload(client, zip_bytes(member, content))
    assert len(entry_ids(lb)) == 1


def test_restore_refuses_non_zip(client, lb):
    make_entry(client)
    upload(client, io.BytesIO(b'not a zip'))
    assert len(entry_ids(lb)) == 1


def test_restore_refuses_database_without_entries_table(client, lb, tmp_path):
    other = tmp_path / 'other.db'
    conn = sqlite3.connect(other)
    conn.execute('CREATE TABLE t (x)')
    conn.commit()
    conn.close()
    make_entry(client)
    upload(client, zip_bytes('logbook.db', other.read_bytes()))
    assert len(entry_ids(lb)) == 1


def test_restore_of_old_schema_adds_missing_tables(client, lb, tmp_path):
    old = tmp_path / 'old.db'
    conn = sqlite3.connect(old)
    conn.execute('''CREATE TABLE log_entries (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL,
                    entry_datetime TEXT NOT NULL, location TEXT, area TEXT, category TEXT, severity TEXT,
                    description TEXT, recurrent INTEGER DEFAULT 0, created_at TEXT)''')
    conn.execute("INSERT INTO log_entries (username, entry_datetime, description) "
                 "VALUES ('A', '2020-01-01T00:00', 'old')")
    conn.commit()
    conn.close()
    upload(client, zip_bytes('logbook.db', old.read_bytes()))
    assert client.get('/').status_code == 200
    assert client.get('/settings').status_code == 200
    assert db(lb).execute('SELECT COUNT(*) FROM pending_tags').fetchone()[0] == 0


def test_backup_auto(client, lb, monkeypatch):
    assert client.get('/backup/auto').status_code == 405
    os.remove(lb.DB_PATH)
    assert client.post('/backup/auto').status_code == 404
    lb.init_db()

    monkeypatch.setattr(lb.os.path, 'ismount', lambda p: False)
    assert client.post('/backup/auto').status_code == 503

    monkeypatch.setattr(lb.os.path, 'ismount', lambda p: True)
    r = client.post('/backup/auto')   # no CSRF token needed
    assert r.status_code == 200
    files = os.listdir(lb.BACKUP_DIR)
    assert any(f.startswith('logbook_backup_') and f.endswith('.zip') for f in files)
    assert not any(f.endswith('.tmp') for f in files)


def test_backup_auto_keeps_newest(client, lb, monkeypatch):
    monkeypatch.setattr(lb.os.path, 'ismount', lambda p: True)
    os.makedirs(lb.BACKUP_DIR, exist_ok=True)
    for f in os.listdir(lb.BACKUP_DIR):
        os.remove(os.path.join(lb.BACKUP_DIR, f))
    for i in range(35):
        open(os.path.join(lb.BACKUP_DIR, f'logbook_backup_20200101_{i:04d}.zip'), 'w').close()
    client.post('/backup/auto')
    files = sorted(os.listdir(lb.BACKUP_DIR))
    assert len(files) == lb.AUTO_BACKUP_KEEP
    assert not files[-1].startswith('logbook_backup_2020')
