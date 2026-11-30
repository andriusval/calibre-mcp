'''
The MCP tools. Each implementation takes a calibre ``Cache`` (``db.new_api``)
and plain arguments, and returns something JSON-serializable. Nothing here
touches the GUI, and nothing here writes to the library.
'''

import base64
import json
import re

from calibre.utils.date import is_date_undefined

FTS_DISABLED = (
    'Full-text search is not enabled for this library. Turn it on in '
    'calibre under Preferences > Searching > Full text search, then wait '
    'for indexing to finish.'
)
MAX_SNIPPET_WORDS = 200


class ToolError(Exception):
    '''A problem the caller can fix; reported to the client as isError.'''


# An image cannot go into the JSON text of a result, so such a tool returns its MCP content items in this list.
class ToolContent(list):
    pass


def _date(value):
    if value is None or is_date_undefined(value):
        return None
    return value.isoformat()


def _book_summary(db, book_id):
    series = db.field_for('series', book_id)
    rating = db.field_for('rating', book_id)
    pubdate = db.field_for('pubdate', book_id)
    return {
        'id': book_id,
        'title': db.field_for('title', book_id),
        'authors': list(db.field_for('authors', book_id)),
        'series': series or None,
        'series_index': db.field_for('series_index', book_id) if series else None,
        'tags': list(db.field_for('tags', book_id)),
        'published': pubdate.year if pubdate and not is_date_undefined(pubdate) else None,
        'formats': list(db.formats(book_id)),
        'rating': rating / 2 if rating else None,
    }


def _require_book(db, book_id):
    if not isinstance(book_id, int) or not db.has_id(book_id):
        raise ToolError(f'No book with id {book_id!r} in this library.')


def _require_fts(db):
    if not db.is_fts_enabled():
        raise ToolError(FTS_DISABLED)


def library_info(db):
    left, total, _ = db.fts_indexing_progress()
    fts = db.is_fts_enabled()
    return {
        'book_count': len(db.all_book_ids()),
        'full_text_search': {
            'enabled': fts,
            'formats_indexed': total - left if fts else 0,
            'formats_total': total if fts else 0,
        },
        'annotation_count': len(db.all_annotations(ignore_removed=True)),
    }


def search_books(db, query='', limit=25, offset=0):
    # The server does not apply the schema, so a client can send any number.
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
        raise ToolError('limit must be a whole number from 1 to 200.')
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ToolError('offset must be a whole number that is 0 or more.')
    # allow_templates=False: calibre's template: search can run Python
    # ("python:" templates), which would let any caller execute code.
    try:
        ids = db.search(query, allow_templates=False) if query else db.all_book_ids()
    except Exception as e:
        raise ToolError(f'Bad search {query!r}: {e}')
    ids = sorted(ids, key=lambda i: db.field_for('sort', i) or '')
    return {
        'total': len(ids),
        'offset': offset,
        'books': [_book_summary(db, i) for i in ids[offset:offset + limit]],
    }


def library_stats(db, sample=20):
    if isinstance(sample, bool) or not isinstance(sample, int) or not 0 <= sample <= 200:
        raise ToolError('sample must be a whole number from 0 to 200.')
    ids = sorted(db.all_book_ids())
    get = {f: db.all_field_for(f, ids) for f in (
        'formats', 'languages', 'identifiers', 'cover', 'comments', 'publisher', 'pubdate', 'tags', 'rating')}
    formats, languages, identifiers = {}, {}, {}
    for i in ids:
        for fmt in get['formats'][i] or ():
            formats[fmt] = formats.get(fmt, 0) + 1
        for lang in get['languages'][i] or ():
            languages[lang] = languages.get(lang, 0) + 1
        for kind in get['identifiers'][i] or {}:
            identifiers[kind] = identifiers.get(kind, 0) + 1
    tests = {
        'formats': lambda i: not get['formats'][i],
        'cover': lambda i: not get['cover'][i],
        'isbn': lambda i: 'isbn' not in (get['identifiers'][i] or {}),
        # calibre can keep an empty description as HTML, such as <div><p></p></div>.
        'description': lambda i: not re.sub(r'<[^>]*>|&nbsp;|\s', '', get['comments'][i] or ''),
        'publisher': lambda i: not get['publisher'][i],
        'published_date': lambda i: get['pubdate'][i] is None or is_date_undefined(get['pubdate'][i]),
        'languages': lambda i: not get['languages'][i],
        'tags': lambda i: not get['tags'][i],
        'rating': lambda i: not get['rating'][i],
    }
    missing = {}
    for name, test in tests.items():
        found = [i for i in ids if test(i)]
        missing[name] = {'books': len(found), 'book_ids': found[:sample]}

    def most(counts):
        return dict(sorted(counts.items(), key=lambda x: (-x[1], x[0])))

    return {
        'book_count': len(ids),
        'formats': most(formats),
        'languages': most(languages),
        'identifier_types': most(identifiers),
        'missing': missing,
    }


def get_book(db, book_id):
    _require_book(db, book_id)
    from calibre.utils.html2text import html2text

    book = _book_summary(db, book_id)
    comments = db.field_for('comments', book_id)
    book.update({
        'publisher': db.field_for('publisher', book_id) or None,
        'languages': list(db.field_for('languages', book_id)),
        'identifiers': dict(db.field_for('identifiers', book_id)),
        'added': _date(db.field_for('timestamp', book_id)),
        'description': html2text(comments).strip() if comments else None,
        'annotation_count': len(db.all_annotations(
            restrict_to_book_ids={book_id}, ignore_removed=True)),
    })
    custom = {}
    for key in db.field_metadata.custom_field_keys():
        value = db.field_for(key, book_id)
        if value in (None, '', (), []):
            continue
        name = db.field_metadata[key].get('name') or key
        custom[name] = list(value) if isinstance(value, (tuple, set, frozenset)) else (
            _date(value) if hasattr(value, 'isoformat') else value)
    if custom:
        book['custom_columns'] = custom
    return book


CATEGORY_FIELDS = ('tags', 'authors', 'series', 'publisher', 'languages')


def list_categories(db, field='tags', limit=100):
    if field not in CATEGORY_FIELDS:
        raise ToolError(f'field must be one of: {", ".join(CATEGORY_FIELDS)}')
    names = db.get_id_map(field)
    counts = db.get_usage_count_by_id(field)
    items = sorted(
        ({'name': names[i], 'books': n} for i, n in counts.items() if n and i in names),
        key=lambda x: (-x['books'], x['name']),
    )
    return {'field': field, 'total': len(items), 'items': items[:limit]}


def search_full_text(db, query, book_ids=None, limit=20, snippet_words=30):
    _require_fts(db)
    restrict = set(book_ids) if book_ids else None
    try:
        hits = db.fts_search(
            query,
            highlight_start='**', highlight_end='**',
            snippet_size=max(5, min(snippet_words, MAX_SNIPPET_WORDS)),
            restrict_to_book_ids=restrict,
        )
    except Exception as e:
        raise ToolError(f'Bad full-text query {query!r}: {e}')
    # calibre indexes each format separately, so the same book usually hits
    # once per format with near-identical snippets. Keep one result per book.
    by_book = {}
    for hit in hits:
        bid = hit['book_id']
        if bid in by_book:
            by_book[bid]['formats'].append(hit['format'])
            continue
        by_book[bid] = {
            'book_id': bid,
            'title': db.field_for('title', bid),
            'formats': [hit['format']],
            'snippet': hit.get('text'),
        }
    results = list(by_book.values())
    return {'total': len(results), 'results': results[:limit]}


def get_passage(db, book_id, query, words=120):
    _require_book(db, book_id)
    out = search_full_text(
        db, query, book_ids=[book_id], limit=1,
        snippet_words=max(20, min(words, MAX_SNIPPET_WORDS)))
    if not out['results']:
        raise ToolError(f'{query!r} does not appear in book {book_id}.')
    hit = out['results'][0]
    return {
        'book_id': book_id,
        'title': hit['title'],
        'authors': list(db.field_for('authors', book_id)),
        'formats': hit['formats'],
        'passage': hit['snippet'],
    }


def _annotation(db, entry, titles):
    a = entry.get('annotation', {})
    bid = entry['book_id']
    if bid not in titles:
        titles[bid] = db.field_for('title', bid)
    return {
        'book_id': bid,
        'title': titles[bid],
        'type': a.get('type'),
        'highlighted_text': a.get('highlighted_text'),
        'note': a.get('notes') or None,
        'chapter': ' / '.join(a.get('toc_family_titles') or []) or None,
        'timestamp': a.get('timestamp'),
    }


def get_annotations(db, book_id=None, query=None, limit=50):
    if book_id is not None:
        _require_book(db, book_id)
    restrict = {book_id} if book_id is not None else None
    titles = {}
    if query:
        try:
            entries = db.search_annotations(
                query, restrict_to_book_ids=restrict, ignore_removed=True)
        except Exception as e:
            raise ToolError(f'Bad annotation query {query!r}: {e}')
    else:
        entries = db.all_annotations(
            restrict_to_book_ids=restrict, ignore_removed=True)
    return {
        'total': len(entries),
        'annotations': [_annotation(db, e, titles) for e in entries[:limit]],
    }


def _title_key(title):
    # Ignore case, punctuation and a leading English article, as most duplicates differ only there.
    words = re.sub(r'[\W_]+', ' ', (title or '').lower()).strip()
    return re.sub(r'^(the|a|an) ', '', words)


def _author_key(authors):
    return re.sub(r'[\W_]+', '', authors[0].lower()) if authors else ''


def find_duplicates(db, limit=50):
    ids = db.all_book_ids()
    titles = db.all_field_for('title', ids)
    authors = db.all_field_for('authors', ids)
    groups = {}
    for bid in ids:
        key = (_title_key(titles[bid]), _author_key(authors[bid]))
        if key[0]:
            groups.setdefault(key, []).append(bid)
    found = sorted((sorted(g) for g in groups.values() if len(g) > 1),
                   key=lambda g: (-len(g), titles[g[0]].lower()))
    return {
        'total_groups': len(found),
        'groups': [
            [{**_book_summary(db, b), 'added': _date(db.field_for('timestamp', b))} for b in g]
            for g in found[:limit]
        ],
    }


def get_cover(db, book_id, max_size=600):
    _require_book(db, book_id)
    if isinstance(max_size, bool) or not isinstance(max_size, int) or not 100 <= max_size <= 2000:
        raise ToolError('max_size must be a whole number from 100 to 2000.')
    data = db.cover(book_id)
    if not data:
        return {'book_id': book_id, 'has_cover': False}
    from calibre.utils.img import scale_image
    width, height, data = scale_image(data, width=max_size, height=max_size, compression_quality=85)
    info = {'book_id': book_id, 'title': db.field_for('title', book_id), 'has_cover': True,
            'width': width, 'height': height}
    return ToolContent([
        {'type': 'image', 'data': base64.b64encode(data).decode('ascii'), 'mimeType': 'image/jpeg'},
        {'type': 'text', 'text': json.dumps(info, ensure_ascii=False)},
    ])


def _limit(default, maximum):
    return {'type': 'integer', 'minimum': 1, 'maximum': maximum, 'default': default}


TOOLS = [
    {
        'name': 'library_info',
        'title': 'Library overview',
        'description': 'Book count, whether full-text search is enabled and how much is indexed, and the annotation count.',
        'fn': library_info,
        'inputSchema': {'type': 'object', 'properties': {}},
    },
    {
        'name': 'search_books',
        'title': 'Search books',
        'description': (
            'Search book metadata using calibre search syntax, e.g. "chess", '
            '"author:dickens", "tags:Fiction and pubdate:<1900", "series:true". '
            'An empty query lists every book. Results are sorted by title. Use offset '
            'to get the next page.'
        ),
        'fn': search_books,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string', 'description': 'calibre search expression'},
                'limit': _limit(25, 200),
                'offset': {'type': 'integer', 'minimum': 0, 'default': 0,
                           'description': 'Skip this many books, to get the next page'},
            },
        },
    },
    {
        'name': 'library_stats',
        'title': 'Library statistics',
        'description': (
            'Book counts by format, language and identifier type, and the books that have no '
            'formats, cover, ISBN, description, publisher, published date, languages, tags or '
            'rating. For each gap it gives the count and the first book ids (sample).'
        ),
        'fn': library_stats,
        'inputSchema': {
            'type': 'object',
            'properties': {'sample': {'type': 'integer', 'minimum': 0, 'maximum': 200, 'default': 20}},
        },
    },
    {
        'name': 'get_book',
        'title': 'Get book details',
        'description': 'Full metadata for one book: description, publisher, identifiers, languages, custom columns, annotation count.',
        'fn': get_book,
        'inputSchema': {
            'type': 'object',
            'properties': {'book_id': {'type': 'integer'}},
            'required': ['book_id'],
        },
    },
    {
        'name': 'list_categories',
        'title': 'List categories',
        'description': 'Tags, authors, series, publishers or languages in the library, with book counts, most-used first.',
        'fn': list_categories,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'field': {'type': 'string', 'enum': list(CATEGORY_FIELDS), 'default': 'tags'},
                'limit': _limit(100, 1000),
            },
        },
    },
    {
        'name': 'search_full_text',
        'title': 'Search inside books',
        'description': (
            'Search inside the text of the books (calibre full-text search; '
            'SQLite FTS5 syntax: words, "exact phrases", AND/OR/NOT, prefix*). '
            'Returns one highlighted snippet per matching book.'
        ),
        'fn': search_full_text,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'query': {'type': 'string'},
                'book_ids': {'type': 'array', 'items': {'type': 'integer'},
                             'description': 'Only search these books'},
                'limit': _limit(20, 100),
                'snippet_words': {'type': 'integer', 'minimum': 5,
                                  'maximum': MAX_SNIPPET_WORDS, 'default': 30},
            },
            'required': ['query'],
        },
    },
    {
        'name': 'get_passage',
        'title': 'Get passage',
        'description': 'A longer passage from one book around the first match for the query, for quoting or reading in context.',
        'fn': get_passage,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'integer'},
                'query': {'type': 'string'},
                'words': {'type': 'integer', 'minimum': 20,
                          'maximum': MAX_SNIPPET_WORDS, 'default': 120},
            },
            'required': ['book_id', 'query'],
        },
    },
    {
        'name': 'get_annotations',
        'title': 'Get highlights and notes',
        'description': 'Highlights and notes made in the calibre viewer, optionally for one book and/or matching a text query.',
        'fn': get_annotations,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'integer'},
                'query': {'type': 'string'},
                'limit': _limit(50, 500),
            },
        },
    },
    {
        'name': 'find_duplicates',
        'title': 'Find duplicate books',
        'description': (
            'Groups of books that have the same title and first author, if you ignore case, '
            'punctuation and a leading "The", "A" or "An". The largest groups come first.'
        ),
        'fn': find_duplicates,
        'inputSchema': {'type': 'object', 'properties': {'limit': _limit(50, 500)}},
    },
    {
        'name': 'get_cover',
        'title': 'Get cover',
        'description': 'The cover image of one book, scaled to fit in max_size pixels.',
        'fn': get_cover,
        'inputSchema': {
            'type': 'object',
            'properties': {
                'book_id': {'type': 'integer'},
                'max_size': {'type': 'integer', 'minimum': 100, 'maximum': 2000, 'default': 600},
            },
            'required': ['book_id'],
        },
    },
]

for _t in TOOLS:
    _t['annotations'] = {'readOnlyHint': True, 'openWorldHint': False}

TOOLS_BY_NAME = {t['name']: t for t in TOOLS}
