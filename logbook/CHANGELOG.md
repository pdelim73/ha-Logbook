# Changelog

## 1.3.0

Security and bug fixes, Settings for administrators only, paging, a better PDF report and a production web server.

**Changes you may notice**

- Settings, pending-tag review and backup download and restore are now limited to Home Assistant administrators. Other users can still create, edit, search and export entries, and no longer see the Settings link. To give everyone access again, turn off the new **Settings for administrators only** option (`settings_admin_only`) on the app's **Configuration** tab. The optional direct port keeps full access, as before.
- The Entries page and search results show 50 entries per page. The PDF report still contains every matching entry.

**Security**

- Fix script injection through the delete confirmations in Settings. A location, area, category, severity or tag whose name contained a quote could run script in the browser of the person deleting it, or skip the confirmation. Confirmations no longer use inline JavaScript.
- Restore now checks that the uploaded file is an intact Logbook database before it replaces the current one, and limits the size of uploads.

**Fixes**

- Editing an entry no longer erases its location, area, category or severity when that value has since been deleted from the list. The old value is shown as "(no longer in list)" and kept.
- Tags that an entry carries but that are not in the managed list (pending review, or deleted from the list) are now shown as ticked boxes when editing. They are kept on save and can be removed by unticking them.
- Your name is pre-selected on new entries when your Home Assistant display name matches a person, using the `X-Remote-User-Display-Name` ingress header. Names with accents are decoded correctly.
- After a restore of an older backup, missing tables are created straight away instead of failing until the app restarts.
- Description is required when editing as well as when creating, and the user, date and description are checked on the server. A form with an error keeps what you typed.
- The search page no longer shows "0 result(s)" and a PDF button before you search, and the advanced filters keep their values after a search.
- A typed tag that matches an existing tag in another letter case reuses it instead of creating a duplicate. Lookup names are unique regardless of case.
- Rejecting a pending tag and replacing it with the same name no longer removes it from every entry.
- Backups use SQLite's online backup, so a copy taken while someone saves is consistent. Scheduled backups are named with seconds (`logbook_backup_YYYYMMDD_HHMMSS.zip`) and written under a temporary name first. `/backup/auto` answers `404` instead of an invalid `204` when there is no database yet.

**Improvements**

- The PDF report is landscape, wraps every column, includes tags, shows dates as on screen and lists the filters used.
- The app runs on the Waitress web server instead of Flask's development server, and stops cleanly when Home Assistant stops it.
- The list of Home Assistant persons is cached for a minute instead of being fetched on every form.
- Database indexes for date order and tag filters.
- An expired form shows an explanation instead of a bare "403 Forbidden".
- Automated tests (52) and a linter run on every push and pull request. A release is only created when they pass.

## 1.2.2

- Add the versioning policy (`docs/versioning.md`).
- Add a GitHub Actions workflow that checks the version and changelog on every push and pull request, and creates the tag and release automatically for a new version.
- No functional change to the app.

## 1.2.1

- Add the MIT license. No functional change.

## 1.2.0

Packaging for publication as a custom app repository, plus security and dependency updates.

- Repository layout: `repository.yaml` at the root, the app lives in `logbook/`.
- Dockerfile uses an explicit multi-arch base image (`ghcr.io/home-assistant/base-python`, Python 3.13, Alpine 3.23). `build.yaml` removed because it is deprecated.
- Supported architectures are now `aarch64` and `amd64`. The deprecated `armv7`, `armhf` and `i386` are not supported.
- `panel_admin: false`: the sidebar panel is visible to non-admin Home Assistant users.
- The direct port `8099` is no longer published by default. It can be enabled under the app's Network settings.
- Dependencies updated to versions without known vulnerabilities (Flask 3.1.3, Werkzeug 3.1.9, requests 2.34.2, reportlab 4.5.1).
- Documentation moved to `docs/` and corrected (the automated backup endpoint is POST-only).

## 1.1.0

- Session secret key is generated on first start and persisted instead of being hardcoded.
- CSRF protection on all state-changing forms.
- Server-side validation of the required user and date/time fields.
- `/backup/auto` accepts POST only (CSRF-exempt so automations can call it).
- Editing an entry no longer silently reassigns it to another user when the original author is not in the Home Assistant person list.
- Bootstrap loaded with Subresource Integrity hashes (5.3.8).
- Failures fetching Home Assistant users are logged.
- Database tables are created in dependency order.

## 1.0.0 - Initial Release

- Log entry creation with all fields
- Basic and advanced search
- PDF report export
- Database backup and restore
- Lookup table management (Locations, Areas, Categories, Severities)
