# Tools that take longer than one request: a metadata download from the internet, and a conversion in the calibre job queue.

import difflib
import hashlib
import re
import threading
import time
import uuid
from io import StringIO

from calibre.srv.changes import MetadataChanged

from .tools import ToolError, _require_book, _title_key
from .write_tools import PLAN_NOTE, TOKEN, _book_ids, _confirm, _current, _diff, _ids_schema, _normalize, _short, _write

DOWNLOAD_FIELDS = (
    'title', 'authors', 'publisher', 'pubdate', 'languages', 'tags',
    'series', 'series_index', 'rating', 'identifiers', 'comments',
)
# The bridge waits 60 seconds for an answer, so a call waits less and the client asks again.
MAX_WAIT = 40
MAX_DOWNLOADS = 20
DOWNLOAD_TTL = 3600
COVER_TIMEOUT = 25
MAX_CONVERT_BOOKS = 50
MAX_COMMENTS = 400
MAX_CANDIDATES = 10

_downloads = {}
_downloads_lock = threading.Lock()


def _identify(title, authors, identifiers, timeout):
    from calibre.ebooks.metadata.sources.base import create_log
    from calibre.ebooks.metadata.sources.identify import identify
    return identify(create_log(StringIO()), threading.Event(), title=title, authors=authors,
                    identifiers=identifiers, timeout=timeout)


def _download_cover(title, authors, identifiers):
    from calibre.ebooks.metadata.sources.base import create_log
    from calibre.ebooks.metadata.sources.covers import download_cover
    return download_cover(create_log(StringIO()), title=title, authors=authors, identifiers=identifiers,
                          timeout=COVER_TIMEOUT)


def _candidate_fields(mi):
    out = {}
    values = {
        'title': mi.title, 'authors': list(mi.authors or []), 'publisher': mi.publisher,
        'pubdate': mi.pubdate.isoformat()[:10] if mi.pubdate else None,
        'languages': list(mi.languages or []), 'tags': list(mi.tags or []),
        'series': mi.series, 'series_index': mi.series_index if mi.series else None,
        'rating': mi.rating or None, 'identifiers': dict(mi.identifiers or {}), 'comments': mi.comments,
    }
    for field, value in values.items():
        if value in (None, '', [], {}):
            continue
        # A source can give a value that calibre cannot store, such as an unknown language.
        try:
            out[field] = _normalize(field, value)
        except ToolError:
            continue
    # calibre uses "Unknown" for a missing title or author, and that must not replace a real value.
    unknown = _('Unknown')  # noqa: F821
    if out.get('title') == unknown:
        del out['title']
    if out.get('authors') == [unknown]:
        del out['authors']
    return out


def _name_words(name):
    words = {w for w in re.split(r'[\W_]+', name.lower()) if w}
    # Short words such as initials do not identify an author, but a name such as "Li Bo" has only short words.
    return {w for w in words if len(w) > 2} or words


def _isbn13(value):
    from calibre.ebooks.metadata import check_isbn
    isbn = check_isbn(value or '')
    if isbn and len(isbn) == 10:
        # A source often gives the ISBN-13 of a book that the library has with an ISBN-10.
        body = '978' + isbn[:9]
        isbn = body + str((10 - sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body)) % 10) % 10)
    return isbn


def _match(ref, fields):
    a, b = _title_key(ref['title']), _title_key(fields.get('title'))
    if a and a == b:
        title = 'same'
    elif a and b and (difflib.SequenceMatcher(None, a, b).ratio() >= 0.8
                      or b.startswith(a + ' ') or a.startswith(b + ' ')):
        # A subtitle is often only in the book or only in the source.
        title = 'similar'
    else:
        title = 'different'
    ref_authors = [w for w in (_name_words(x) for x in ref['authors']) if w]
    cand_authors = [w for w in (_name_words(x) for x in fields.get('authors', [])) if w]
    found = [any(r & c for c in cand_authors) for r in ref_authors]
    # An extra author is often an adapter or a publisher, so such a candidate is a different edition.
    extra = any(not any(r & c for r in ref_authors) for c in cand_authors)
    if not found:
        authors = 'unknown'
    elif all(found):
        authors = 'more' if extra else 'same'
    else:
        authors = 'some' if any(found) else 'different'
    ref_isbn, cand_isbn = _isbn13(ref['isbn']), _isbn13(fields.get('identifiers', {}).get('isbn'))
    isbn = 'none' if not ref_isbn or not cand_isbn else 'same' if ref_isbn == cand_isbn else 'different'
    score = ({'same': 50, 'similar': 35}.get(title, 0) + {'same': 30, 'more': 15, 'some': 15, 'unknown': 10}.get(authors, 0)
             + {'same': 20, 'none': 5}.get(isbn, 0))
    confidence = 'high' if score >= 80 else 'medium' if score >= 55 else 'low'
    return {'title': title, 'authors': authors, 'isbn': isbn}, score, confidence


def _sources(mi):
    plugin = getattr(mi, 'identify_plugin', None)
    if plugin is not None:
        return [plugin.name]
    # calibre merges the results of several sources into a new result, so find the sources from their identifiers.
    from calibre.customize.ui import metadata_plugins
    names = set()
    for p in metadata_plugins(['identify']):
        keys = {f.partition(':')[2] for f in p.touched_fields if f.startswith('identifier:')} - {'isbn'}
        if keys & set(mi.identifiers or {}):
            names.add(p.name)
    return sorted(names)


def _prune_downloads():
    now = time.monotonic()
    for key, entry in list(_downloads.items()):
        if now - entry['started'] > DOWNLOAD_TTL:
            del _downloads[key]
    for key in sorted(_downloads, key=lambda k: _downloads[k]['started'])[:-MAX_DOWNLOADS]:
        del _downloads[key]


def _start_download(db, book_id, query):
    entry = {'id': uuid.uuid4().hex[:12], 'book_id': book_id, 'library_id': db.library_id, 'query': query, 'started': time.monotonic(),
             'done': threading.Event(), 'results': None, 'error': None, 'covers': {}}

    def run():
        try:
            entry['results'] = _identify(query['title'], query['authors'], query['identifiers'], query['timeout'])
        except Exception as e:
            entry['error'] = f'{type(e).__name__}: {e}'
        finally:
            entry['done'].set()

    with _downloads_lock:
        _prune_downloads()
        _downloads[entry['id']] = entry
    threading.Thread(target=run, name='calibre-mcp-download', daemon=True).start()
    return entry


def _get_download(db, download_id):
    with _downloads_lock:
        entry = _downloads.get(download_id)
    if entry is None:
        raise ToolError(f'No download with the id {download_id!r}. It is older than one hour, or the '
                        'calibre MCP server started again. Call download_metadata with the book_id.')
    # Book ids are numbers in each library, so a download for one library must not change a book in another.
    if entry['library_id'] != db.library_id:
        raise ToolError('This download is for a book in a different calibre library. Call download_metadata again.')
    return entry


def _ranked(entry):
    if 'ranked' not in entry:
        ref = entry['query']
        rows = []
        for order, mi in enumerate(entry['results'] or []):
            fields = _candidate_fields(mi)
            match, score, confidence = _match(ref, fields)
            rows.append({'mi': mi, 'fields': fields, 'match': match, 'score': score, 'confidence': confidence,
                         'sources': _sources(mi), 'order': order})
        # A candidate with the same score and more fields comes first, because it fills more gaps in the book.
        rows.sort(key=lambda r: (-r['score'], -len(r['fields']), r['order']))
        entry['ranked'] = rows
    return entry['ranked']


def _candidate_view(index, row):
    fields = dict(row['fields'])
    if len(fields.get('comments') or '') > MAX_COMMENTS:
        fields['comments'] = fields['comments'][:MAX_COMMENTS] + '…'
    return {'candidate': index, 'confidence': row['confidence'], 'score': row['score'], 'match': row['match'],
            'sources': row['sources'], 'fields': fields}


def download_metadata(db, ctx, book_id=None, download_id=None, title=None, authors=None, isbn=None,
                      timeout=30):
    if download_id is not None:
        if book_id is not None:
            raise ToolError('Give book_id for a new download, or download_id for one that runs. Not both.')
        entry = _get_download(db, download_id)
    else:
        if book_id is None:
            raise ToolError('Give book_id for a new download, or download_id for one that runs.')
        _require_book(db, book_id)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 10 <= timeout <= 120:
            raise ToolError('timeout must be a number of seconds from 10 to 120.')
        current_ids = dict(db.field_for('identifiers', book_id))
        given = title is not None or authors is not None or isbn is not None
        query = {
            'title': _normalize('title', title) if title is not None else db.field_for('title', book_id),
            'authors': (_normalize('authors', authors) if authors is not None
                        else list(db.field_for('authors', book_id))),
            # A wrong identifier in the book gives the wrong book, so a query with your own values ignores them.
            'identifiers': ({'isbn': _text_isbn(isbn)} if isbn else {}) if given else current_ids,
            'timeout': timeout,
        }
        query['isbn'] = query['identifiers'].get('isbn')
        entry = _start_download(db, book_id, query)
    entry['done'].wait(MAX_WAIT)
    if not entry['done'].is_set():
        return {'status': 'running', 'download_id': entry['id'],
                'seconds': round(time.monotonic() - entry['started']),
                'next_step': 'The sources did not answer yet. Call download_metadata again with only this download_id.'}
    if entry['error']:
        raise ToolError(f'The download failed: {entry["error"]}')
    rows = _ranked(entry)
    q = entry['query']
    out = {
        'status': 'finished', 'download_id': entry['id'],
        'book': {**_short(db, entry['book_id']), 'isbn': dict(db.field_for('identifiers', entry['book_id'])).get('isbn')},
        'query': {'title': q['title'], 'authors': q['authors'], 'identifiers': q['identifiers']},
        'candidates_found': len(rows),
        'candidates': [_candidate_view(i, r) for i, r in enumerate(rows[:MAX_CANDIDATES])],
    }
    if not rows:
        out['next_step'] = ('No source found this book. Try again with a corrected title, authors or isbn, '
                            'or leave the book as it is.')
    elif rows[0]['confidence'] != 'high':
        out['next_step'] = ('No candidate matches the book well. Do not apply one without the approval of the user. '
                            'Try again with a corrected title, authors or isbn.')
    else:
        out['next_step'] = ('Show the best candidate to the user. To apply it, call apply_downloaded_metadata '
                            'with download_id and candidate.')
    return out


def _text_isbn(isbn):
    if not isinstance(isbn, str):
        raise ToolError('isbn must be a string.')
    from calibre.ebooks.metadata import check_isbn
    value = check_isbn(isbn)
    if not value:
        raise ToolError(f'{isbn!r} is not a valid ISBN.')
    return value


def apply_downloaded_metadata(db, ctx, download_id, candidate, fields=None, cover=False, confirmation_token=None):
    entry = _get_download(db, download_id)
    if not entry['done'].is_set() or entry['error'] or entry['results'] is None:
        raise ToolError('This download has no results. Call download_metadata with the download_id first.')
    rows = _ranked(entry)
    if isinstance(candidate, bool) or not isinstance(candidate, int) or not 0 <= candidate < len(rows):
        raise ToolError(f'candidate must be a number from 0 to {len(rows) - 1}.')
    book_id = entry['book_id']
    _require_book(db, book_id)
    row = rows[candidate]
    have = row['fields']
    if fields is None:
        from calibre.ebooks.metadata.sources.prefs import msprefs
        # Use the fields that the user does not ignore in the calibre metadata download settings.
        ignored = set(msprefs['ignore_fields'])
        names = [f for f in DOWNLOAD_FIELDS if f in have and f not in ignored]
    else:
        if not isinstance(fields, list) or not all(isinstance(f, str) for f in fields):
            raise ToolError('fields must be a list of field names.')
        bad = [f for f in fields if f not in DOWNLOAD_FIELDS]
        if bad:
            raise ToolError(f'These fields cannot come from a download: {", ".join(bad)}. '
                            f'Fields: {", ".join(DOWNLOAD_FIELDS)}.')
        empty = [f for f in fields if f not in have]
        if empty:
            raise ToolError(f'Candidate {candidate} has no value for: {", ".join(empty)}.')
        names = list(dict.fromkeys(fields))
    proposed = {f: have[f] for f in names}
    if 'identifiers' in proposed:
        # The identifiers of the book win, because a candidate is often a different edition with a different ISBN.
        proposed['identifiers'] = {**proposed['identifiers'], **_current(db, 'identifiers', book_id)}
    if fields is None and 'series_index' in proposed and 'series' not in proposed:
        del proposed['series_index']
    if 'tags' in proposed:
        # Source tags are often broad, so add them to the tags of the user and keep these.
        current = _current(db, 'tags', book_id)
        proposed['tags'] = current + [t for t in proposed['tags'] if t.lower() not in {c.lower() for c in current}]
    if 'authors' in proposed and [_name_words(a) for a in proposed['authors']] == [
            _name_words(a) for a in _current(db, 'authors', book_id)]:
        # "Dickens, Charles" is the same author as "Charles Dickens", so keep the form that the user has.
        del proposed['authors']
    changes = _diff(db, book_id, proposed)

    data = cover_plan = None
    if cover:
        error = None
        if candidate not in entry['covers']:
            mi = row['mi']
            # Keep only a real answer, so that the next call tries again after a network error.
            try:
                entry['covers'][candidate] = _download_cover(mi.title, mi.authors, mi.identifiers)
            except Exception as e:
                error = f'{type(e).__name__}: {e}'
        found = entry['covers'].get(candidate)
        if found:
            plugin, width, height, fmt, data = found
            cover_plan = {'found': True, 'source': getattr(plugin, 'name', str(plugin)), 'width': width,
                          'height': height, 'bytes': len(data),
                          'replaces_existing_cover': bool(db.field_for('cover', book_id))}
        else:
            cover_plan = {'found': False, **({'error': error} if error else {})}
    if not changes and data is None:
        raise ToolError('Nothing to change: the book already has these values'
                        + (', and no source has a cover for it.' if cover else '.'))

    def apply():
        backups = ctx.backup(db)
        if changes:
            _write(db, {book_id: changes})
        if data is not None:
            db.set_cover({book_id: data})
        ctx.notify(MetadataChanged([book_id]))
        return {'book': {'id': book_id, **{f: _current(db, f, book_id) for f in changes}},
                'cover_changed': data is not None, 'backups': backups}

    plan = {'action': 'apply_downloaded_metadata', 'book': _short(db, book_id),
            'candidate': {'candidate': candidate, 'sources': row['sources'], 'confidence': row['confidence'],
                          'match': row['match']},
            'changes': changes}
    if cover_plan is not None:
        plan['cover'] = cover_plan
    state = [book_id, download_id, candidate, changes, hashlib.sha256(data).hexdigest() if data else None]
    return _confirm('apply_downloaded_metadata', state, confirmation_token, plan, apply)


def _need_gui(ctx):
    if ctx.gui is None:
        raise ToolError('Conversion works only in the calibre main window.')
    return ctx.gui


def _gui_result(result):
    # FunctionDispatcher gives None when the function in the GUI thread fails.
    if result is None:
        raise ToolError('calibre could not do this. See the calibre debug log.')
    if isinstance(result, dict) and 'error' in result:
        raise ToolError(result['error'])
    return result


def convert_books(db, ctx, book_ids, output_format, replace=False, confirmation_token=None):
    gui = _need_gui(ctx)
    from calibre.customize.ui import available_output_formats
    from calibre.ebooks.conversion.config import NoSupportedInputFormats, get_input_format_for_book
    if not isinstance(output_format, str) or not output_format.strip():
        raise ToolError('output_format must be a format such as "EPUB".')
    fmt = output_format.strip().lstrip('.').upper()
    formats = sorted(f.upper() for f in available_output_formats() if f.lower() != 'oeb')
    if fmt not in formats:
        raise ToolError(f'calibre cannot convert to {fmt}. Formats: {", ".join(formats)}.')
    if not isinstance(replace, bool):
        raise ToolError('replace must be true or false.')
    # A retry after a client timeout must not start the same conversion a second time.
    active = {j['book_id'] for j in _gui_result(gui.jobs(None))
              if j['state'] in ('waiting', 'running') and j['format'] == fmt
              and j.get('library_id') in (None, db.library_id)}
    rows, skipped = [], []
    for bid in _book_ids(db, book_ids, MAX_CONVERT_BOOKS):
        if bid in active:
            skipped.append({**_short(db, bid), 'reason': f'A conversion to {fmt} waits or runs already.'})
            continue
        have = list(db.formats(bid))
        try:
            source = get_input_format_for_book(db, bid, None)[0].upper()
        except NoSupportedInputFormats:
            skipped.append({**_short(db, bid), 'formats': have, 'reason': 'No format that calibre can convert from.'})
            continue
        if fmt in have and not replace:
            skipped.append({**_short(db, bid), 'formats': have,
                            'reason': f'The book has {fmt} already. Set replace to true to make it again.'})
            continue
        rows.append({**_short(db, bid), 'input_format': source, 'replaces_existing': fmt in have})
    if not rows:
        raise ToolError(f'No book to convert: {skipped}')

    def apply():
        backups = ctx.backup(db)
        queued = _gui_result(gui.convert([r['id'] for r in rows], fmt))
        out = {'jobs': queued['jobs'], 'backups': backups,
               'next_step': 'calibre converts in its job queue. Call conversion_status to see when the jobs finish.'}
        if queued.get('not_queued'):
            out['not_queued'] = queued['not_queued']
        return out

    plan = {
        'action': 'convert_books', 'output_format': fmt, 'books': rows, 'skipped': skipped,
        'note': 'calibre uses the conversion settings saved for each book, or else its default settings. '
                'A new format replaces the format of the same type. The database copies do not contain book files.',
    }
    return _confirm('convert_books', [fmt, rows], confirmation_token, plan, apply)


def conversion_status(db, ctx, job_ids=None):
    gui = _need_gui(ctx)
    if job_ids is not None and (not isinstance(job_ids, list) or not all(isinstance(j, int) for j in job_ids)):
        raise ToolError('job_ids must be a list of job ids from convert_books.')
    jobs = _gui_result(gui.jobs(job_ids))
    for job in jobs:
        # The result of a job goes to the library where it started, so do not look for it in another library.
        if job.get('library_id') not in (None, db.library_id):
            job['other_library'] = True
        elif job['state'] == 'finished' and db.has_id(job['book_id']):
            job['format_in_library'] = job['format'] in db.formats(job['book_id'])
    return {'jobs': jobs}


def _job_tool(name, title, description, fn, properties, required, read_only=False, destructive=False,
              open_world=False):
    if not read_only:
        description += PLAN_NOTE
        properties = {**properties, 'confirmation_token': TOKEN}
    return {
        'name': name, 'title': title, 'description': description, 'fn': fn, 'write': True,
        'inputSchema': {'type': 'object', 'properties': properties, 'required': required},
        'annotations': {'readOnlyHint': read_only, 'destructiveHint': destructive, 'idempotentHint': read_only,
                        'openWorldHint': open_world},
    }


JOB_TOOLS = [
    _job_tool(
        'download_metadata', 'Download metadata',
        'Look up a book in the metadata sources that the user enabled in calibre (such as Google and Amazon). '
        'It sends the title, authors and identifiers of the book to these sources and changes nothing. '
        f'It gives up to {MAX_CANDIDATES} candidates with the best match first: each has a confidence and a match of '
        'the title, the authors and the ISBN. Authors "more" means that the candidate has an extra author, often '
        'an adapter, so it is probably a different edition. Sources often find the wrong book, so check the match before you use a '
        'candidate. If the book has wrong metadata, give title, authors or isbn. Then the tool ignores the '
        'identifiers of the book. A download takes up to a minute or more. If the result has status "running", '
        'call the tool again with only download_id.',
        download_metadata,
        {'book_id': {'type': 'integer'},
         'download_id': {'type': 'string', 'description': 'From an earlier call, to get the results of a download that runs'},
         'title': {'type': 'string'},
         'authors': {'type': 'array', 'items': {'type': 'string'}},
         'isbn': {'type': 'string'},
         'timeout': {'type': 'integer', 'minimum': 10, 'maximum': 120, 'default': 30,
                     'description': 'Seconds that calibre waits for the sources'}},
        [], read_only=True, open_world=True),
    _job_tool(
        'apply_downloaded_metadata', 'Apply downloaded metadata',
        'Set the metadata of a candidate from download_metadata on the book. By default it uses all fields '
        'of the candidate, except the fields that the user ignores in the calibre download settings. '
        'fields selects the fields. The tool adds the identifiers that the book does not have, and adds the tags of '
        'the candidate to the tags of the book. cover true also downloads a cover for this candidate.',
        apply_downloaded_metadata,
        {'download_id': {'type': 'string'}, 'candidate': {'type': 'integer', 'minimum': 0},
         'fields': {'type': 'array', 'items': {'type': 'string', 'enum': list(DOWNLOAD_FIELDS)}},
         'cover': {'type': 'boolean', 'default': False}},
        ['download_id', 'candidate'], open_world=True),
    _job_tool(
        'convert_books', 'Convert books',
        f'Convert books (at most {MAX_CONVERT_BOOKS}) to another format in the calibre job queue, as the '
        'Convert books button does. calibre selects the input format. A book that has the output format already '
        'is skipped, unless replace is true.',
        convert_books,
        {'book_ids': _ids_schema(MAX_CONVERT_BOOKS),
         'output_format': {'type': 'string', 'description': 'Such as "EPUB", "AZW3", "PDF" or "TXT"'},
         'replace': {'type': 'boolean', 'default': False}},
        ['book_ids', 'output_format'], destructive=True),
    _job_tool(
        'conversion_status', 'Conversion status',
        'Show the state of the conversion jobs that convert_books started: waiting, running, finished, '
        'failed or stopped. Without job_ids it shows all of them.',
        conversion_status,
        {'job_ids': {'type': 'array', 'items': {'type': 'integer'}}},
        [], read_only=True),
]
