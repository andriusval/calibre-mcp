# The server lists these tools only when the user allows changes, and each tool applies a change only with the token of its plan.

import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path

from calibre.srv.changes import BooksAdded, BooksDeleted, FormatsAdded, MetadataChanged
from calibre.utils.date import is_date_undefined

from .tools import ToolError, _book_summary, _require_book

MAX_BULK_BOOKS = 500
MAX_REMOVE_BOOKS = 50
MAX_ADD_FILES = 200
MAX_SCANNED_FILES = 20000
MAX_PLAN_ROWS = 50
MAX_COVER_BYTES = 20 * 1024 * 1024
COVER_TYPES = ('jpeg', 'png', 'gif', 'webp', 'bmp')
# Tests set this to a temp folder, so that they never write into the calibre settings of the user.
BACKUP_ROOT = None

CONFIRM = (
    'Nothing was changed. Show this plan to the user. If the user approves, '
    'call the same tool again with the same arguments and confirmation_token.'
)
EDITABLE = (
    'title', 'authors', 'tags', 'series', 'series_index', 'rating',
    'comments', 'publisher', 'pubdate', 'languages', 'identifiers',
)
LIST_FIELDS = ('authors', 'tags', 'languages')
LIST_MODES = ('replace', 'add', 'remove')


def _token(op, state):
    raw = json.dumps([op, state], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]


def _confirm(op, state, token, plan, apply):
    # The token includes the current values, so nobody can apply a plan that is out of date.
    expected = _token(op, state)
    if token is None:
        return {'applied': False, **plan, 'confirmation_token': expected, 'next_step': CONFIRM}
    if token != expected:
        raise ToolError(
            'The confirmation_token does not match this change. The request or the '
            'library changed after the plan. Call the tool without a token to get a new plan.')
    return {'applied': True, **apply()}


def backup_folder(db):
    from calibre.utils.config import config_dir
    root = BACKUP_ROOT or os.path.join(config_dir, 'plugins', 'calibre_mcp_backups')
    return os.path.join(root, db.library_id)


DEFAULT_POLICY = {'daily': True, 'daily_keep': 7, 'each_write': True, 'each_write_keep': 7}


class Context:
    # The server reads the settings at each call, so a change in the settings dialog works without a restart.
    def __init__(self, notify=None, policy=None, gui=None):
        self.notify = notify or (lambda event: None)
        self.policy = {**DEFAULT_POLICY, **(policy or {})}
        # The calibre main window gives the job queue for conversions; tests give a fake one.
        self.gui = gui

    def backup(self, db):
        return _backup(db, self.policy)


# The HTTP server runs each request in its own thread, and two backups at the same time must not delete the same file.
_BACKUP_LOCK = threading.Lock()


def _copy_db(db, path):
    # A second connection works when another calibre thread holds the calibre connection, and the read lock stops writes.
    with db.read_lock:
        src = sqlite3.connect(Path(db.backend.dbpath).as_uri() + '?mode=ro', uri=True)
        try:
            dst = sqlite3.connect(path)
            try:
                src.backup(dst)
            finally:
                dst.close()
        finally:
            src.close()


def _prune(folder, prefix, keep, protect=()):
    # The names contain the date and time, so a name sort is a time sort.
    old = sorted(f for f in os.listdir(folder) if f.startswith(prefix) and f.endswith('.db'))
    for name in old[:-keep] if keep > 0 else old:
        path = os.path.join(folder, name)
        if path in protect:
            continue
        # A copy that another program has open must not stop the change.
        with suppress(OSError):
            os.remove(path)


def _backup(db, policy):
    folder = backup_folder(db)
    daily = os.path.join(folder, datetime.now().strftime('daily-%Y%m%d.db'))
    made = []
    with _BACKUP_LOCK:
        if policy['each_write'] or policy['daily']:
            os.makedirs(folder, exist_ok=True)
        if policy['each_write']:
            # UTC time does not go back at the end of summer time, so the names stay in time order.
            path = os.path.join(folder, datetime.now(timezone.utc).strftime('write-%Y%m%d-%H%M%S-%f.db'))
            _copy_db(db, path)
            made.append(path)
        if policy['daily'] and not os.path.exists(daily):
            if made:
                shutil.copyfile(made[0], daily)
            else:
                _copy_db(db, daily)
        if os.path.isdir(folder):
            # Prune both kinds at each change, so a lower number in the settings works at once.
            _prune(folder, 'write-', policy['each_write_keep'], made)
            _prune(folder, 'daily-', policy['daily_keep'], (daily,))
    # Also give the daily copy of an earlier change today, because it has a state from before this change too.
    if policy['daily'] and os.path.exists(daily):
        made.append(daily)
    return made


def _short(db, book_id):
    return {'id': book_id, 'title': db.field_for('title', book_id),
            'authors': list(db.field_for('authors', book_id))}


def _current(db, field, book_id):
    value = db.field_for(field, book_id)
    if field in LIST_FIELDS:
        return list(value)
    if field == 'identifiers':
        return dict(value)
    if field == 'rating':
        return value / 2 if value else None
    if field == 'pubdate':
        return None if value is None or is_date_undefined(value) else value.date().isoformat()
    if field == 'series_index':
        return value
    return value or None


def _text(field, value, required=False):
    if value is None and not required:
        return None
    if not isinstance(value, str):
        raise ToolError(f'{field} must be a string.')
    value = value.strip()
    if required and not value:
        raise ToolError(f'{field} cannot be empty.')
    return value or None


def _names(field, value):
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ToolError(f'{field} must be a list of strings.')
    out = []
    for v in (v.strip() for v in value):
        if v and v.lower() not in (o.lower() for o in out):
            out.append(v)
    return out


def _normalize(field, value):
    if field == 'title':
        return _text(field, value, required=True)
    if field == 'authors':
        authors = _names(field, value)
        if not authors:
            raise ToolError('authors cannot be empty.')
        return authors
    if field == 'tags':
        return _names(field, value)
    if field == 'languages':
        from calibre.utils.localization import canonicalize_lang
        codes = []
        for name in _names(field, value):
            code = canonicalize_lang(name)
            if not code:
                raise ToolError(f'Unknown language: {name!r}. Use an ISO 639 code such as "eng" or "lit".')
            if code not in codes:
                codes.append(code)
        return codes
    if field == 'series':
        value = _text(field, value)
        # calibre reads a name such as "Dune [3]" as the series "Dune" with index 3.
        if value and re.search(r'\[[\d.\s]*\]$', value):
            raise ToolError('Give the position in series_index, not in square brackets after the series name.')
        return value
    if field in ('publisher', 'comments'):
        return _text(field, value)
    if field == 'series_index':
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ToolError('series_index must be a number that is 0 or more.')
        return float(value)
    if field == 'rating':
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 5:
            raise ToolError('rating must be a number of stars from 0 to 5, or null.')
        return round(value * 2) / 2 or None
    if field == 'pubdate':
        if value is None:
            return None
        from calibre.utils.date import parse_only_date
        try:
            return parse_only_date(_text(field, value, required=True)).date().isoformat()
        except ToolError:
            raise
        except Exception:
            raise ToolError(f'pubdate must be a date such as "1999-05-01" or "1999", not {value!r}.')
    if field == 'identifiers':
        if not isinstance(value, dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in value.items()):
            raise ToolError('identifiers must be an object such as {"isbn": "9780000000000"}.')
        return {k.strip().lower(): v.strip() for k, v in value.items() if k.strip() and v.strip()}
    raise ToolError(f'{field} cannot be changed. Fields that can change: {", ".join(EDITABLE)}.')


def _same(field, a, b):
    # The order of tags has no meaning, but the first language is the main language of the book.
    if field == 'tags':
        return sorted(a or []) == sorted(b or [])
    return a == b


def _db_value(field, value):
    if field == 'rating':
        return int(value * 2) if value else None
    if field == 'pubdate':
        if value is None:
            return None
        from calibre.utils.date import parse_only_date
        return parse_only_date(value)
    if field == 'series':
        return value or ''
    return value


def _check_fields(fields):
    if not isinstance(fields, dict) or not fields:
        raise ToolError('fields must be an object with one or more fields, such as {"tags": ["Fiction"]}.')
    bad = [f for f in fields if f not in EDITABLE]
    if bad:
        raise ToolError(f'These fields cannot be changed: {", ".join(bad)}. Fields that can change: {", ".join(EDITABLE)}.')


def _write(db, changes):
    for field in EDITABLE:
        values = {bid: _db_value(field, c[field]['proposed']) for bid, c in changes.items() if field in c}
        if values:
            db.set_field(field, values)


def _diff(db, book_id, proposed):
    changes = {}
    for field, value in proposed.items():
        current = _current(db, field, book_id)
        if not _same(field, current, value):
            changes[field] = {'current': current, 'proposed': value}
    return changes


def update_metadata(db, ctx, book_id, fields, confirmation_token=None):
    _require_book(db, book_id)
    _check_fields(fields)
    proposed = {f: _normalize(f, v) for f, v in fields.items()}
    changes = _diff(db, book_id, proposed)
    if not changes:
        raise ToolError('Nothing to change: the book already has these values.')

    def apply():
        backups = ctx.backup(db)
        _write(db, {book_id: changes})
        ctx.notify(MetadataChanged([book_id]))
        return {'book': {'id': book_id, **{f: _current(db, f, book_id) for f in changes}}, 'backups': backups}

    plan = {'action': 'update_metadata', 'book': _short(db, book_id), 'changes': changes}
    return _confirm('update_metadata', [book_id, changes], confirmation_token, plan, apply)


def update_metadata_bulk(db, ctx, book_ids, fields, list_mode='replace', confirmation_token=None):
    if not isinstance(book_ids, list) or not book_ids:
        raise ToolError('book_ids must be a list with one or more book ids.')
    if len(book_ids) > MAX_BULK_BOOKS:
        raise ToolError(f'At most {MAX_BULK_BOOKS} books in one call.')
    if list_mode not in LIST_MODES:
        raise ToolError(f'list_mode must be one of: {", ".join(LIST_MODES)}.')
    book_ids = sorted(set(book_ids))
    missing = [b for b in book_ids if not isinstance(b, int) or not db.has_id(b)]
    if missing:
        raise ToolError(f'No books with these ids: {missing[:20]}.')
    _check_fields(fields)
    given = {f: _normalize(f, v) for f, v in fields.items()}
    if list_mode != 'replace' and not any(f in LIST_FIELDS for f in given):
        raise ToolError(f'list_mode {list_mode!r} works only with these fields: {", ".join(LIST_FIELDS)}.')
    if list_mode == 'remove' and 'authors' in given:
        raise ToolError('list_mode "remove" cannot change authors, because a book must keep one author or more.')

    changes = {}
    for bid in book_ids:
        proposed = {}
        for field, value in given.items():
            if field in LIST_FIELDS and list_mode != 'replace':
                current = _current(db, field, bid)
                lower = {v.lower() for v in value}
                if list_mode == 'add':
                    value = current + [v for v in value if v.lower() not in {c.lower() for c in current}]
                else:
                    value = [c for c in current if c.lower() not in lower]
            proposed[field] = value
        diff = _diff(db, bid, proposed)
        if diff:
            changes[bid] = diff
    if not changes:
        raise ToolError('Nothing to change: all books already have these values.')

    def apply():
        backups = ctx.backup(db)
        _write(db, changes)
        ctx.notify(MetadataChanged(changes))
        return {'books_changed': len(changes), 'backups': backups}

    rows = [{**_short(db, bid), 'changes': c} for bid, c in list(changes.items())[:MAX_PLAN_ROWS]]
    plan = {
        'action': 'update_metadata_bulk', 'list_mode': list_mode,
        'books_requested': len(book_ids), 'books_to_change': len(changes),
        'books_shown': len(rows), 'books': rows,
    }
    return _confirm('update_metadata_bulk', changes, confirmation_token, plan, apply)


def _rename(db, ctx, field, label, old, new, confirmation_token):
    old = _text('old_name', old, required=True)
    new = _text('new_name', new, required=True)
    if new == old:
        raise ToolError('The new name is the same as the old name.')
    names = db.get_id_map(field)
    item_id = next((i for i, n in names.items() if n == old), None)
    if item_id is None:
        near = sorted(n for n in names.values() if n.lower() == old.lower())
        hint = f' Names that differ only in case: {near}.' if near else ''
        raise ToolError(f'No {label} named {old!r}. The name must match exactly.{hint}')
    book_ids = sorted(db.books_for_field(field, item_id))
    merge = any(n.lower() == new.lower() and i != item_id for i, n in names.items())

    def apply():
        backups = ctx.backup(db)
        # change_index=False keeps the position of each book in its series.
        affected = db.rename_items(field, {item_id: new}, change_index=False)[0]
        ctx.notify(MetadataChanged(affected))
        return {'books_changed': len(affected), 'backups': backups}

    plan = {
        'action': f'rename_{label}', 'old_name': old, 'new_name': new,
        'books_to_change': len(book_ids), 'merges_with_existing': merge,
        'books': [_short(db, b) for b in book_ids[:MAX_PLAN_ROWS]],
    }
    return _confirm(f'rename_{label}', [old, new, book_ids], confirmation_token, plan, apply)


def rename_author(db, ctx, old_name, new_name, confirmation_token=None):
    return _rename(db, ctx, 'authors', 'author', old_name, new_name, confirmation_token)


def rename_tag(db, ctx, old_name, new_name, confirmation_token=None):
    return _rename(db, ctx, 'tags', 'tag', old_name, new_name, confirmation_token)


def rename_series(db, ctx, old_name, new_name, confirmation_token=None):
    return _rename(db, ctx, 'series', 'series', old_name, new_name, confirmation_token)


def _book_ids(db, book_ids, maximum):
    if not isinstance(book_ids, list) or not book_ids:
        raise ToolError('book_ids must be a list with one or more book ids.')
    if len(book_ids) > maximum:
        raise ToolError(f'At most {maximum} books in one call.')
    for b in book_ids:
        _require_book(db, b)
    return sorted(set(book_ids))


def remove_books(db, ctx, book_ids, confirmation_token=None):
    book_ids = _book_ids(db, book_ids, MAX_REMOVE_BOOKS)
    rows = [{**_short(db, b), 'formats': list(db.formats(b))} for b in book_ids]

    def apply():
        backups = ctx.backup(db)
        db.remove_books(book_ids, permanent=False)
        ctx.notify(BooksDeleted(book_ids))
        return {'books_removed': len(book_ids), 'backups': backups}

    plan = {
        'action': 'remove_books', 'books': rows,
        'recovery': 'calibre moves the books to its trash. The user can restore them in calibre '
                    'with Remove books > Restore recently deleted.',
    }
    return _confirm('remove_books', rows, confirmation_token, plan, apply)


def merge_books(db, ctx, keep_id, merge_ids, confirmation_token=None):
    _require_book(db, keep_id)
    merge_ids = _book_ids(db, merge_ids, MAX_REMOVE_BOOKS)
    if keep_id in merge_ids:
        raise ToolError('merge_ids cannot contain keep_id.')
    have = set(db.formats(keep_id))
    cover = bool(db.field_for('cover', keep_id))
    rows = []
    for mid in merge_ids:
        fmts = list(db.formats(mid))
        add = [f for f in fmts if f not in have]
        have.update(add)
        copy_cover = not cover and bool(db.field_for('cover', mid))
        cover = cover or copy_cover
        rows.append({**_short(db, mid), 'formats_to_add': add,
                     'formats_already_present': [f for f in fmts if f not in add],
                     'copy_cover': copy_cover})

    def apply():
        backups = ctx.backup(db)
        added, removed, failed = [], [], []
        for row in rows:
            mid = row['id']
            try:
                for fmt in row['formats_to_add']:
                    path = db.format(mid, fmt, as_path=True)
                    try:
                        db.add_format(keep_id, fmt, path, replace=False)
                    finally:
                        os.remove(path)
                if row['copy_cover']:
                    db.set_cover({keep_id: db.cover(mid)})
            except Exception as e:
                failed.append({'id': mid, 'error': f'{type(e).__name__}: {e}'})
                continue
            # Remove a book only after the kept book has all of its formats.
            if set(row['formats_to_add']) - set(db.formats(keep_id)):
                failed.append({'id': mid, 'error': 'A format did not copy, so the book stays.'})
                continue
            added.extend(row['formats_to_add'])
            removed.append(mid)
        if removed:
            db.remove_books(removed, permanent=False)
            ctx.notify(BooksDeleted(removed))
        if added:
            ctx.notify(FormatsAdded({keep_id: added}))
        ctx.notify(MetadataChanged([keep_id]))
        return {'kept': {**_short(db, keep_id), 'formats': list(db.formats(keep_id))},
                'books_removed': removed, 'failed': failed, 'backups': backups}

    plan = {
        'action': 'merge_books', 'keep': {**_short(db, keep_id), 'formats': list(db.formats(keep_id))},
        'merge': rows,
        'note': 'Only formats and a missing cover move to the kept book. Its metadata stays as it is. '
                'The other books go to the calibre trash.',
    }
    return _confirm('merge_books', [keep_id, rows], confirmation_token, plan, apply)


def _read_file(path, limit):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise ToolError(f'Use an absolute path, not {path!r}.')
    if not os.path.isfile(path):
        raise ToolError(f'No file at {path}.')
    if os.path.getsize(path) > limit:
        raise ToolError(f'The file is larger than {limit // (1024 * 1024)} MB.')
    with open(path, 'rb') as f:
        return f.read()


def set_cover(db, ctx, book_id, image_path, confirmation_token=None):
    _require_book(db, book_id)
    data = _read_file(image_path, MAX_COVER_BYTES)
    from calibre.utils.imghdr import what
    kind = what(None, data)
    if kind not in COVER_TYPES:
        raise ToolError(f'{image_path} is not an image of a known type ({", ".join(COVER_TYPES)}).')
    has_cover = bool(db.field_for('cover', book_id))

    def apply():
        backups = ctx.backup(db)
        db.set_cover({book_id: data})
        ctx.notify(MetadataChanged([book_id]))
        return {'book': _short(db, book_id), 'backups': backups}

    plan = {'action': 'set_cover', 'book': _short(db, book_id), 'replaces_existing_cover': has_cover,
            'image': {'path': image_path, 'type': kind, 'bytes': len(data)}}
    state = [book_id, hashlib.sha256(data).hexdigest(), has_cover]
    return _confirm('set_cover', state, confirmation_token, plan, apply)


def _book_files(paths):
    from calibre.ebooks import BOOK_EXTENSIONS
    exts = {e.lower() for e in BOOK_EXTENSIONS}
    if isinstance(paths, str):
        paths = [paths]
    if not isinstance(paths, list) or not paths:
        raise ToolError('paths must be a list with one or more absolute paths.')
    files = []
    scanned = 0
    for p in paths:
        if not isinstance(p, str) or not os.path.isabs(p):
            raise ToolError(f'Use absolute paths, not {p!r}.')
        if os.path.isfile(p):
            files.append(p)
        elif os.path.isdir(p):
            for root, dirs, names in os.walk(p):
                dirs[:] = sorted(d for d in dirs if not d.startswith('.'))
                scanned += len(names)
                # Stop early, so that a plan for a large folder such as a disk root returns quickly.
                if scanned > MAX_SCANNED_FILES:
                    raise ToolError(f'{p} has more than {MAX_SCANNED_FILES} files. Give a smaller folder.')
                files.extend(os.path.join(root, n) for n in sorted(names) if not n.startswith('.'))
        else:
            raise ToolError(f'No file or folder at {p}.')
    files = [f for f in dict.fromkeys(files) if os.path.splitext(f)[1][1:].lower() in exts]
    if not files:
        raise ToolError('No e-book files found at these paths.')
    if len(files) > MAX_ADD_FILES:
        raise ToolError(f'Found {len(files)} e-book files. At most {MAX_ADD_FILES} in one call.')
    # Files with the same name in the same folder are formats of one book, as calibre does by default.
    books = {}
    for f in files:
        stem, ext = os.path.splitext(f)
        books.setdefault(stem.lower(), {})[ext[1:].upper()] = f
    return list(books.values())


def _read_metadata(fmts):
    from calibre.ebooks.metadata.meta import get_metadata, metadata_from_filename
    for fmt, path in fmts.items():
        try:
            with open(path, 'rb') as f:
                mi = get_metadata(f, fmt.lower())
            if mi.title:
                return mi
        except Exception:
            continue
    return metadata_from_filename(os.path.basename(next(iter(fmts.values()))))


def add_books(db, ctx, paths, confirmation_token=None):
    books = _book_files(paths)
    rows = []
    for fmts in books:
        mi = _read_metadata(fmts)
        rows.append({
            'title': mi.title, 'authors': list(mi.authors or []), 'files': fmts,
            'possible_duplicate_of': sorted(db.find_identical_books(mi))[:5],
            '_mi': mi,
        })
    view = [{k: v for k, v in r.items() if k != '_mi'} for r in rows]
    state = [[r['files'], [os.path.getsize(p) for p in r['files'].values()]] for r in view]

    def apply():
        backups = ctx.backup(db)
        added, duplicates, failed = [], [], []
        for row in rows:
            # calibre's own check compares only titles, so use the title and authors check of the plan.
            if db.find_identical_books(row['_mi']):
                duplicates.append({'title': row['title'], 'files': row['files']})
                continue
            try:
                ids = db.add_books([(row['_mi'], row['files'])])[0]
            except Exception as e:
                failed.append({'files': row['files'], 'error': f'{type(e).__name__}: {e}'})
                continue
            added.extend(ids)
        if added:
            ctx.notify(BooksAdded(added))
        return {'added': [_book_summary(db, b) for b in added], 'skipped_duplicates': duplicates,
                'failed': failed, 'backups': backups}

    plan = {
        'action': 'add_books', 'books_to_add': len(view), 'books': view[:MAX_PLAN_ROWS],
        'note': 'A book with possible_duplicate_of has the same title and authors as a book in the '
                'library. The tool does not add it.',
    }
    return _confirm('add_books', state, confirmation_token, plan, apply)


def _ids_schema(maximum):
    return {'type': 'array', 'items': {'type': 'integer'}, 'minItems': 1, 'maxItems': maximum}


TOKEN = {'type': 'string', 'description': 'From the plan. Send it only after the user approves the plan.'}
FIELDS = {
    'type': 'object',
    'description': (
        'Fields to set: title, authors (list), tags (list), series, series_index, '
        'rating (0-5 stars), comments (HTML or text), publisher, pubdate ("YYYY-MM-DD"), '
        'languages (list of ISO 639 codes), identifiers (object, replaces all). '
        'null clears a field.'
    ),
}
PLAN_NOTE = (
    ' Without confirmation_token it changes nothing and returns a plan. Show the plan to the '
    'user, and call again with the token only after the user approves. The plugin keeps copies '
    'of the database as the user set in its settings.'
)


def _rename_tool(label, fn):
    return {
        'name': f'rename_{label}',
        'title': f'Rename {label}',
        'description': (
            f'Rename a {label} in every book. The old name must match exactly. If the new name '
            f'already exists, calibre merges the two.' + PLAN_NOTE
        ),
        'fn': fn,
        'inputSchema': {
            'type': 'object',
            'properties': {'old_name': {'type': 'string'}, 'new_name': {'type': 'string'},
                           'confirmation_token': TOKEN},
            'required': ['old_name', 'new_name'],
        },
        'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': True,
                        'openWorldHint': False},
    }


def _tool(name, title, description, fn, properties, required, destructive=False):
    return {
        'name': name, 'title': title, 'description': description + PLAN_NOTE, 'fn': fn,
        'inputSchema': {'type': 'object', 'properties': {**properties, 'confirmation_token': TOKEN},
                        'required': required},
        'annotations': {'readOnlyHint': False, 'destructiveHint': destructive, 'idempotentHint': False,
                        'openWorldHint': False},
    }


WRITE_TOOLS = [
    _tool('update_metadata', 'Edit book metadata',
          'Change the metadata of one book.', update_metadata,
          {'book_id': {'type': 'integer'}, 'fields': FIELDS}, ['book_id', 'fields']),
    _tool('update_metadata_bulk', 'Edit metadata of many books',
          f'Set the same fields on many books (at most {MAX_BULK_BOOKS}). list_mode "add" or "remove" '
          'adds or removes the given authors, tags or languages and keeps the others. '
          '"replace" sets the full list.',
          update_metadata_bulk,
          {'book_ids': _ids_schema(MAX_BULK_BOOKS), 'fields': FIELDS,
           'list_mode': {'type': 'string', 'enum': list(LIST_MODES), 'default': 'replace'}},
          ['book_ids', 'fields']),
    _rename_tool('author', rename_author),
    _rename_tool('tag', rename_tag),
    _rename_tool('series', rename_series),
    _tool('merge_books', 'Merge duplicate books',
          'Move the formats (and a missing cover) of duplicate books to the book to keep, then '
          'move the duplicates to the calibre trash. The metadata of the kept book does not change. '
          'Use find_duplicates to find the groups.',
          merge_books,
          {'keep_id': {'type': 'integer'}, 'merge_ids': _ids_schema(MAX_REMOVE_BOOKS)},
          ['keep_id', 'merge_ids'], destructive=True),
    _tool('remove_books', 'Remove books',
          f'Move books (at most {MAX_REMOVE_BOOKS}) to the calibre trash. The user can restore them in calibre.',
          remove_books, {'book_ids': _ids_schema(MAX_REMOVE_BOOKS)}, ['book_ids'], destructive=True),
    _tool('set_cover', 'Set cover',
          'Set the cover of a book from a local image file (absolute path).',
          set_cover, {'book_id': {'type': 'integer'}, 'image_path': {'type': 'string'}},
          ['book_id', 'image_path'], destructive=True),
    _tool('add_books', 'Add books',
          f'Add e-book files to the library. Each path is a file or a folder (searched with its '
          f'subfolders); at most {MAX_ADD_FILES} files. Files with the same name in one folder become '
          'formats of one book. calibre reads the metadata from the files.',
          add_books,
          {'paths': {'type': 'array', 'items': {'type': 'string'}, 'minItems': 1,
                     'description': 'Absolute paths of files or folders'}},
          ['paths']),
]

for _t in WRITE_TOOLS:
    _t['write'] = True
