'''
End-to-end tests against a throwaway library. Run with calibre's Python:

    calibre-debug tests/run_tests.py

Builds a temp library with a few books (one with a TXT format so full-text
search has something to index), then exercises the tools directly and over
HTTP. Never touches a real library.
'''

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from calibre.ebooks.metadata.book.base import Metadata  # noqa: E402
from calibre.library import db as open_db  # noqa: E402

from calibre_mcp import job_tools, tools, write_tools  # noqa: E402
from calibre_mcp.server import CHANGE_TOOLS, MCPServer  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BRIDGE = os.path.join(ROOT, 'mcp', 'bridge.py')
TOOLS_JSON = os.path.join(ROOT, 'mcp', 'tools.json')

TEXT = (
    'It was the best of times, it was the worst of times. The knight moved '
    'his bishop across the board and considered the chess problem for an hour. '
) * 20

failures = []


def check(name, cond, detail=''):
    print(('ok    ' if cond else 'FAIL  ') + name + (f'  ({detail})' if detail and not cond else ''))
    if not cond:
        failures.append(name)


def build_library(path):
    db = open_db(path).new_api
    txt = os.path.join(path, '..', 'book.txt')
    with open(txt, 'w') as f:
        f.write(TEXT)
    books = [
        ('A Tale of Two Cities', ['Charles Dickens'], ['Fiction', 'Classics'], {'TXT': txt}),
        ('The Chess Players', ['Ann Example'], ['Chess'], {}),
        ('Untitled Notes', ['Ann Example'], ['Fiction'], {}),
    ]
    ids = []
    for title, authors, tags, fmts in books:
        mi = Metadata(title, authors)
        mi.tags = tags
        mi.comments = '<p>A <b>description</b>.</p>'
        ids.extend(db.add_books([(mi, fmts)])[0])
    return db, ids


def wait_for_fts(db, seconds=120):
    db.enable_fts(start_pool=True)
    deadline = time.time() + seconds
    while time.time() < deadline:
        left, total, _ = db.fts_indexing_progress()
        if total and not left:
            return True
        time.sleep(1)
    return False


def rpc(url, method, params=None, req_id=1, headers=None):
    body = {'jsonrpc': '2.0', 'method': method}
    if req_id is not None:
        body['id'] = req_id
    if params is not None:
        body['params'] = params
    req = urllib.request.Request(url, json.dumps(body).encode(), method='POST', headers={
        'Content-Type': 'application/json',
        'Accept': 'application/json, text/event-stream',
        **(headers or {}),
    })
    try:
        with urllib.request.urlopen(req) as r:
            raw = r.read()
            return r.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, None


def test_tools(db, ids):
    dickens, chess, notes = ids
    info = tools.library_info(db)
    check('library_info counts books', info['book_count'] == 3, info)

    r = tools.search_books(db, 'author:dickens')
    check('search_books by author', [b['id'] for b in r['books']] == [dickens], r)
    check('search_books empty query lists all', tools.search_books(db)['total'] == 3)
    marker = os.path.join(tempfile.gettempdir(), 'calibre-mcp-template-probe')
    if os.path.exists(marker):
        os.remove(marker)
    probe = ('template:"python:\ndef evaluate(book, context):\n'
             f'    open({marker!r}, \'w\').write(\'ran\')\n'
             '    return \'1\'#@#:t:1"')
    try:
        tools.search_books(db, probe)
    except tools.ToolError:
        pass
    check('template searches cannot run code', not os.path.exists(marker))
    check('search_books respects limit', len(tools.search_books(db, limit=1)['books']) == 1)
    first, second = (tools.search_books(db, limit=1, offset=o)['books'][0]['id'] for o in (0, 1))
    check('search_books offset gives the next page', first != second
          and second == tools.search_books(db, limit=2)['books'][1]['id'])
    check('search_books offset past the end is empty', tools.search_books(db, offset=10)['books'] == [])
    for bad in ({'offset': -1}, {'limit': 0}, {'limit': 201}):
        try:
            tools.search_books(db, **bad)
            check(f'search_books refuses {bad}', False)
        except tools.ToolError:
            check(f'search_books refuses {bad}', True)

    b = tools.get_book(db, dickens)
    check('get_book has formats', b['formats'] == ['TXT'], b)
    check('get_book strips HTML', b['description'] == 'A **description**.', b['description'])
    try:
        tools.get_book(db, 9999)
        check('get_book unknown id raises', False)
    except tools.ToolError:
        check('get_book unknown id raises', True)

    c = tools.list_categories(db, 'tags')
    check('list_categories counts', c['items'][0] == {'name': 'Fiction', 'books': 2}, c)
    try:
        tools.list_categories(db, 'formats')
        check('list_categories rejects bad field', False)
    except tools.ToolError:
        check('list_categories rejects bad field', True)

    try:
        tools.search_full_text(db, 'chess')
        check('full text errors clearly when FTS is off', False)
    except tools.ToolError as e:
        check('full text errors clearly when FTS is off', 'not enabled' in str(e))

    check('get_annotations empty', tools.get_annotations(db)['total'] == 0)


def test_full_text(db, ids):
    dickens = ids[0]
    check('FTS indexing finishes', wait_for_fts(db))
    r = tools.search_full_text(db, 'bishop')
    check('search_full_text finds the word', r['total'] == 1 and r['results'][0]['book_id'] == dickens, r)
    check('search_full_text highlights', '**bishop**' in (r['results'][0]['snippet'] or ''), r)
    p = tools.get_passage(db, dickens, 'chess problem', words=60)
    check('get_passage returns longer text', len(p['passage'].split()) > 30, p)
    try:
        tools.get_passage(db, dickens, 'zeppelin')
        check('get_passage miss raises', False)
    except tools.ToolError:
        check('get_passage miss raises', True)


def test_http(db, ids):
    server = MCPServer(lambda: db, 0, log=lambda *a: None)
    server.port = 0
    server.start()
    server.port = server.httpd.server_address[1]
    url = server.url
    try:
        status, r = rpc(url, 'initialize', {
            'protocolVersion': '2025-06-18', 'capabilities': {},
            'clientInfo': {'name': 'test', 'version': '0'}})
        check('initialize negotiates version', status == 200 and r['result']['protocolVersion'] == '2025-06-18', r)
        status, r = rpc(url, 'initialize', {'protocolVersion': '1999-01-01'})
        check('initialize falls back to latest', r['result']['protocolVersion'] == '2025-11-25', r)

        status, r = rpc(url, 'notifications/initialized', req_id=None)
        check('notification gets 202 with no body', status == 202 and r is None, status)

        status, r = rpc(url, 'tools/list', headers={'MCP-Protocol-Version': '2025-06-18'})
        names = [t['name'] for t in r['result']['tools']]
        check('tools/list returns 10 tools', len(names) == 10, names)
        check('every tool has a title', all(t.get('title') for t in r['result']['tools']))
        with open(TOOLS_JSON, encoding='utf-8') as f:
            exported = json.load(f)
        check('mcp/tools.json matches tools/list (refresh: calibre-debug tests/run_tests.py -- --export-tools)',
              exported == r['result']['tools'])

        test_bridge(server.port)

        status, r = rpc(url, 'tools/call', {'name': 'search_books', 'arguments': {'query': 'chess'}})
        payload = json.loads(r['result']['content'][0]['text'])
        check('tools/call search_books', payload['total'] == 1 and not r['result']['isError'], r)

        status, r = rpc(url, 'tools/call', {'name': 'get_book', 'arguments': {'book_id': 9999}})
        check('tool errors set isError', r['result']['isError'], r)
        status, r = rpc(url, 'tools/call', {'name': 'get_book', 'arguments': {'bogus': 1}})
        check('unknown arguments set isError', r['result']['isError'], r)
        status, r = rpc(url, 'tools/call', {'name': 'nope', 'arguments': {}})
        check('unknown tool is a JSON-RPC error', r['error']['code'] == -32602, r)
        status, r = rpc(url, 'resources/list')
        check('unknown method is -32601', r['error']['code'] == -32601, r)

        status, _ = rpc(url, 'ping', headers={'Origin': 'https://evil.example'})
        check('foreign Origin is rejected', status == 403, status)
        status, _ = rpc(url, 'ping', headers={'Host': 'attacker.example:8395'})
        check('foreign Host is rejected', status == 403, status)
        status, r = rpc(url, 'ping', headers={'Origin': 'http://localhost:3000'})
        check('localhost Origin is allowed', status == 200, status)
        status, _ = rpc(url, 'ping', headers={'MCP-Protocol-Version': '1999-01-01'})
        check('unsupported protocol header is 400', status == 400, status)

        status, _ = rpc(url, 'server/discover', {
            '_meta': {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}})
        check('modern-era probe gets a plain 400', status == 400, status)

        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', server.port)
        body = json.dumps({'jsonrpc': '2.0', 'id': 7, 'method': 'ping'}).encode()
        conn.putrequest('POST', '/mcp')
        conn.putheader('Content-Type', 'application/json')
        conn.putheader('Transfer-Encoding', 'chunked')
        conn.endheaders()
        conn.send(b'%x\r\n%s\r\n0\r\n\r\n' % (len(body), body))
        resp = conn.getresponse()
        check('chunked request body is read', resp.status == 200 and json.loads(resp.read())['id'] == 7, resp.status)
        conn.close()

        # Claude Code's probe: header-rejected request with a body, on a
        # keep-alive connection. The reply must be our JSON 400, not
        # http.server's HTML "Bad request syntax" from parsing the body.
        conn = http.client.HTTPConnection('127.0.0.1', server.port)
        body = json.dumps({'jsonrpc': '2.0', 'id': 'probe', 'method': 'server/discover', 'params': {
            '_meta': {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}}})
        conn.request('POST', '/mcp', body, {
            'Content-Type': 'application/json', 'MCP-Protocol-Version': '2026-07-28'})
        resp = conn.getresponse()
        raw = resp.read()
        check('header-rejected probe answers in JSON', resp.status == 400 and raw.startswith(b'{'), raw[:80])
        conn.close()

        status, r = rpc(url, 'tools/call', {'name': 'update_metadata', 'arguments': {
            'book_id': ids[1], 'fields': {'tags': ['Games']}}})
        check('write tools refuse when changes are off', r['result']['isError']
              and 'turned off' in r['result']['content'][0]['text'], r)

        status, _ = rpc(url.replace('/mcp', '/other'), 'ping')
        check('other paths 404', status == 404, status)
        try:
            urllib.request.urlopen(url)
            check('GET is 405', False)
        except urllib.error.HTTPError as e:
            check('GET is 405', e.code == 405, e.code)
    finally:
        server.stop()


def make_cover(path):
    from qt.core import QImage
    img = QImage(300, 450, QImage.Format.Format_RGB32)
    img.fill(0x336699)
    img.save(path, 'PNG')


def test_read_tools(path):
    db, ids = build_library(path)
    dickens, chess = ids[0], ids[1]
    try:
        db.set_field('comments', {ids[2]: '<div><p> </p></div>'})
        s = tools.library_stats(db, sample=1)
        check('library_stats counts formats', s['book_count'] == 3 and s['formats'] == {'TXT': 1}, s)
        check('library_stats finds gaps', s['missing']['formats']['books'] == 2
              and s['missing']['cover']['books'] == 3 and s['missing']['tags']['books'] == 0
              and len(s['missing']['isbn']['book_ids']) == 1, s['missing'])
        check('library_stats counts an empty HTML description as missing',
              s['missing']['description']['book_ids'] == [ids[2]], s['missing']['description'])
        check('find_duplicates finds no groups', tools.find_duplicates(db)['total_groups'] == 0)
        dup = db.add_books([(Metadata('The Tale of Two Cities!', ['charles dickens']), {})])[0][0]
        groups = tools.find_duplicates(db)
        check('find_duplicates ignores case, punctuation and a leading article', groups['total_groups'] == 1
              and [b['id'] for b in groups['groups'][0]] == [dickens, dup], groups)

        check('get_cover without a cover', tools.get_cover(db, chess) == {'book_id': chess, 'has_cover': False})
        png = os.path.join(path, '..', 'cover.png')
        make_cover(png)
        with open(png, 'rb') as f:
            db.set_cover({chess: f.read()})
        cover = tools.get_cover(db, chess, max_size=200)
        check('get_cover returns a scaled image', isinstance(cover, tools.ToolContent)
              and cover[0]['type'] == 'image' and json.loads(cover[1]['text'])['height'] == 200, cover[1:])
        try:
            tools.get_cover(db, chess, max_size=0)
            check('get_cover checks max_size', False)
        except tools.ToolError:
            check('get_cover checks max_size', True)

        server = MCPServer(lambda: db, 0, log=lambda *a: None)
        server.start()
        server.port = server.httpd.server_address[1]
        try:
            status, r = rpc(server.url, 'tools/call', {'name': 'get_cover', 'arguments': {'book_id': chess}})
            content = r['result']['content']
            check('get_cover over HTTP sends image content', content[0]['type'] == 'image'
                  and content[0]['mimeType'] == 'image/jpeg' and not r['result']['isError'], content[1:])
        finally:
            server.stop()
    finally:
        db.close()


def test_http_writes(db, ids):
    events = []
    server = MCPServer(lambda: db, 0, log=lambda *a: None, allow_writes=lambda: True,
                       notify=lambda path, event: events.append((path, event)))
    server.start()
    server.port = server.httpd.server_address[1]
    url = server.url
    try:
        status, r = rpc(url, 'tools/list')
        names = {t['name'] for t in r['result']['tools']}
        check('tools/list adds the write tools when changes are on',
              len(names) == len(tools.TOOLS) + len(CHANGE_TOOLS)
              and 'update_metadata' in names, sorted(names))
        writes = [t for t in r['result']['tools'] if t['name'] in {w['name'] for w in write_tools.WRITE_TOOLS}]
        check('write tools are not marked read-only', all(
            t['annotations']['readOnlyHint'] is False for t in writes))
        status, r = rpc(url, 'initialize', {'protocolVersion': '2025-06-18'})
        check('instructions tell the client to show plans', 'plan' in r['result']['instructions'], r)

        args = {'book_id': ids[1], 'fields': {'tags': ['Chess', 'Games']}}
        status, r = rpc(url, 'tools/call', {'name': 'update_metadata', 'arguments': args})
        plan = json.loads(r['result']['content'][0]['text'])
        check('HTTP plan changes nothing', not plan['applied'] and 'Games' not in db.field_for('tags', ids[1]), plan)
        status, r = rpc(url, 'tools/call', {'name': 'update_metadata', 'arguments': {
            **args, 'confirmation_token': plan['confirmation_token']}})
        done = json.loads(r['result']['content'][0]['text'])
        check('HTTP confirm applies the change', done['applied'] and 'Games' in db.field_for('tags', ids[1]), done)
        check('the GUI gets a change event for the library', len(events) == 1
              and events[0][0] == db.backend.library_path and ids[1] in events[0][1].book_ids, events)
    finally:
        server.stop()


def test_writes(path):
    wt = write_tools
    db, ids = build_library(path)
    dickens, chess, notes = ids
    events = []
    notify = wt.Context(events.append, {'daily': True, 'daily_keep': 2, 'each_write': True, 'each_write_keep': 3})
    work = os.path.join(path, '..', 'files')
    os.mkdir(work)

    def fails(name, fn, *args, text='', **kw):
        try:
            fn(db, notify, *args, **kw)
            check(name, False, 'no error')
        except tools.ToolError as e:
            check(name, text in str(e), e)

    try:
        fields = {'tags': ['Classics', 'Novel'], 'rating': 4, 'pubdate': '1859-04-30', 'languages': ['eng']}
        plan = wt.update_metadata(db, notify, dickens, fields)
        check('update_metadata plan changes nothing', not plan['applied'] and not events
              and db.field_for('rating', dickens) is None, plan)
        check('update_metadata plan shows each change', set(plan['changes']) == set(fields), plan['changes'])
        fails('a wrong token is refused', wt.update_metadata, dickens, fields,
              confirmation_token='0' * 16, text='does not match')
        done = wt.update_metadata(db, notify, dickens, fields, confirmation_token=plan['confirmation_token'])
        check('update_metadata applies', done['applied'] and db.field_for('rating', dickens) == 8
              and set(db.field_for('tags', dickens)) == {'Classics', 'Novel'}
              and db.field_for('pubdate', dickens).year == 1859
              and db.field_for('languages', dickens) == ('eng',), done)
        names = [os.path.basename(p) for p in done['backups']]
        check('the first change of the day makes a copy for each strategy', len(names) == 2
              and names[0].startswith('write-') and names[1].startswith('daily-')
              and all(os.path.exists(p) for p in done['backups']), done)
        import sqlite3
        copy = sqlite3.connect(done['backups'][0])
        rating = copy.execute('SELECT count(*) FROM books_ratings_link WHERE book=?', (dickens,)).fetchone()[0]
        copy.close()
        check('the backup has the state before the change', rating == 0, rating)
        check('update_metadata sends one change event', len(events) == 1 and events[0].book_ids == {dickens}, events)
        fails('the same change again has nothing to do', wt.update_metadata, dickens, fields,
              confirmation_token=plan['confirmation_token'], text='Nothing to change')

        plan = wt.update_metadata(db, notify, chess, {'title': 'Chess Players'})
        db.set_field('title', {chess: 'Other Title'})
        fails('a plan that is out of date is refused', wt.update_metadata, chess, {'title': 'Chess Players'},
              confirmation_token=plan['confirmation_token'], text='does not match')
        fails('unknown fields are refused', wt.update_metadata, chess, {'formats': ['EPUB']}, text='cannot be changed')
        fails('unknown languages are refused', wt.update_metadata, chess, {'languages': ['Klingonish']},
              text='Unknown language')
        fails('empty authors are refused', wt.update_metadata, chess, {'authors': []}, text='cannot be empty')
        plan = wt.update_metadata(db, notify, chess, {'series': 'Old', 'series_index': 2})
        wt.update_metadata(db, notify, chess, {'series': 'Old', 'series_index': 2},
                           confirmation_token=plan['confirmation_token'])
        fails('a series index in brackets is refused', wt.update_metadata, chess, {'series': 'Dune [3]'},
              text='series_index')
        plan = wt.update_metadata(db, notify, dickens, {'languages': ['lit', 'eng']})
        check('the order of languages is a change', list(plan['changes']) == ['languages'], plan)
        check('series and series_index are set together', db.field_for('series', chess) == 'Old'
              and db.field_for('series_index', chess) == 2)

        plan = wt.update_metadata_bulk(db, notify, ids, {'tags': ['Shelf']}, list_mode='add')
        check('bulk plan counts the books', plan['books_to_change'] == 3, plan)
        wt.update_metadata_bulk(db, notify, ids, {'tags': ['Shelf']}, list_mode='add',
                                confirmation_token=plan['confirmation_token'])
        check('bulk add keeps the other tags', 'Shelf' in db.field_for('tags', notes)
              and 'Fiction' in db.field_for('tags', notes), db.field_for('tags', notes))
        plan = wt.update_metadata_bulk(db, notify, ids, {'tags': ['shelf']}, list_mode='remove')
        wt.update_metadata_bulk(db, notify, ids, {'tags': ['shelf']}, list_mode='remove',
                                confirmation_token=plan['confirmation_token'])
        check('bulk remove takes away only that tag', all('Shelf' not in db.field_for('tags', b) for b in ids)
              and 'Fiction' in db.field_for('tags', notes))
        fails('bulk refuses unknown ids', wt.update_metadata_bulk, [dickens, 9999], {'tags': ['x']}, text='9999')

        plan = wt.rename_tag(db, notify, 'Fiction', 'Novels')
        check('rename_tag plan', plan['books_to_change'] == 1 and not plan['merges_with_existing'], plan)
        wt.rename_tag(db, notify, 'Fiction', 'Novels', confirmation_token=plan['confirmation_token'])
        check('rename_tag applies', 'Novels' in db.field_for('tags', notes)
              and 'Fiction' not in db.field_for('tags', notes))
        fails('rename needs an exact name', wt.rename_tag, 'novels', 'X', text='differ only in case')
        plan = wt.rename_author(db, notify, 'Ann Example', 'Ann Sample')
        wt.rename_author(db, notify, 'Ann Example', 'Ann Sample', confirmation_token=plan['confirmation_token'])
        check('rename_author changes every book', db.field_for('authors', notes) == ('Ann Sample',)
              and plan['books_to_change'] == 2, plan)
        plan = wt.rename_series(db, notify, 'Old', 'New')
        wt.rename_series(db, notify, 'Old', 'New', confirmation_token=plan['confirmation_token'])
        check('rename_series keeps the series index', db.field_for('series', chess) == 'New'
              and db.field_for('series_index', chess) == 2)

        rtf = os.path.join(work, 'tale.rtf')
        with open(rtf, 'w') as f:
            f.write('{\\rtf1 A tale.}')
        mi = Metadata('The Tale of Two Cities', ['Charles Dickens'])
        dup = db.add_books([(mi, {'RTF': rtf})])[0][0]
        groups = tools.find_duplicates(db)
        check('find_duplicates groups the same book', groups['total_groups'] == 1
              and [b['id'] for b in groups['groups'][0]] == [dickens, dup], groups)
        plan = wt.merge_books(db, notify, dickens, [dup])
        check('merge plan lists the new formats', plan['merge'][0]['formats_to_add'] == ['RTF'], plan)
        done = wt.merge_books(db, notify, dickens, [dup], confirmation_token=plan['confirmation_token'])
        check('merge_books moves formats and removes the duplicate', set(db.formats(dickens)) == {'TXT', 'RTF'}
              and not db.has_id(dup) and done['books_removed'] == [dup], done)

        check('get_cover without a cover', tools.get_cover(db, chess) == {'book_id': chess, 'has_cover': False})
        png = os.path.join(work, 'cover.png')
        make_cover(png)
        plan = wt.set_cover(db, notify, chess, png)
        check('set_cover plan', not plan['replaces_existing_cover'] and plan['image']['type'] == 'png', plan)
        wt.set_cover(db, notify, chess, png, confirmation_token=plan['confirmation_token'])
        cover = tools.get_cover(db, chess, max_size=200)
        check('get_cover returns a scaled image', isinstance(cover, tools.ToolContent)
              and cover[0]['type'] == 'image' and json.loads(cover[1]['text'])['height'] == 200, cover[1:])
        fails('set_cover refuses a file that is not an image', wt.set_cover, chess, rtf, text='not an image')

        plan = wt.remove_books(db, notify, [notes])
        check('remove_books plan names the book', plan['books'][0]['title'] == 'Untitled Notes', plan)
        wt.remove_books(db, notify, [notes], confirmation_token=plan['confirmation_token'])
        check('remove_books removes the book', not db.has_id(notes))

        folder = os.path.join(work, 'new')
        os.mkdir(folder)
        for ext in ('txt', 'rtf'):
            with open(os.path.join(folder, f'Fresh Book - Jo Writer.{ext}'), 'w') as f:
                f.write('{\\rtf1 Fresh.}' if ext == 'rtf' else 'Fresh text.')
        with open(os.path.join(folder, 'notes.xyz'), 'w') as f:
            f.write('not a book')
        plan = wt.add_books(db, notify, [folder])
        check('add_books plan joins formats of one book', plan['books_to_add'] == 1
              and sorted(plan['books'][0]['files']) == ['RTF', 'TXT'], plan)
        done = wt.add_books(db, notify, [folder], confirmation_token=plan['confirmation_token'])
        new = done['added'][0]['id'] if done['added'] else None
        check('add_books adds the book with both formats', new and set(db.formats(new)) == {'TXT', 'RTF'}, done)
        plan = wt.add_books(db, notify, [folder])
        check('add_books flags a likely duplicate', plan['books'][0]['possible_duplicate_of'] == [new], plan)
        fails('add_books needs absolute paths', wt.add_books, ['relative/path'], text='absolute')
        same_title = os.path.join(work, 'same')
        os.mkdir(same_title)
        with open(os.path.join(same_title, 'Fresh Book - Other Author.txt'), 'w') as f:
            f.write('Other text.')
        plan = wt.add_books(db, notify, [same_title])
        done = wt.add_books(db, notify, [same_title], confirmation_token=plan['confirmation_token'])
        check('add_books adds a book with the same title by another author', len(done['added']) == 1
              and not done['skipped_duplicates'] and not plan['books'][0]['possible_duplicate_of'], done)
        old_limit = wt.MAX_SCANNED_FILES
        wt.MAX_SCANNED_FILES = 2
        fails('add_books stops in a folder with too many files', wt.add_books, [work], text='more than 2 files')
        wt.MAX_SCANNED_FILES = old_limit

        folder = wt.backup_folder(db)
        writes = sorted(f for f in os.listdir(folder) if f.startswith('write-'))
        dailies = [f for f in os.listdir(folder) if f.startswith('daily-')]
        check('only the last copies before a change stay', len(writes) == 3, writes)
        check('a later change of the same day makes no daily copy', len(dailies) == 1, dailies)
        check('the newest copy stays', os.path.basename(done['backups'][0]) == writes[-1], (done['backups'], writes))
        for day in ('20200101', '20200102', '20200103'):
            open(os.path.join(folder, f'daily-{day}.db'), 'w').close()
        wt._prune(folder, 'daily-', 2)
        dailies = sorted(f for f in os.listdir(folder) if f.startswith('daily-'))
        check('only the last daily copies stay', len(dailies) == 2 and dailies[0] == 'daily-20200103.db', dailies)
        plan = wt.update_metadata(db, wt.Context(), chess, {'publisher': 'Nobody'})
        done = wt.update_metadata(db, wt.Context(policy={'daily': False, 'each_write': False}), chess,
                                  {'publisher': 'Nobody'}, confirmation_token=plan['confirmation_token'])
        check('no copy when the user turns off both strategies', done['applied'] and done['backups'] == [], done)
        daily_only = wt.Context(policy={'daily': True, 'daily_keep': 2, 'each_write': False, 'each_write_keep': 1})
        plan = wt.update_metadata(db, daily_only, chess, {'publisher': 'Somebody'})
        done = wt.update_metadata(db, daily_only, chess, {'publisher': 'Somebody'},
                                  confirmation_token=plan['confirmation_token'])
        writes = [f for f in os.listdir(folder) if f.startswith('write-')]
        check('a later change names the daily copy of the day', [os.path.basename(p) for p in done['backups']]
              == [dailies[-1]], done)
        check('a lower number in the settings works at once', len(writes) == 1, writes)
        locked = os.path.join(folder, 'write-20000101-000000-000000.db')
        open(locked, 'w').close()
        os.chmod(folder, 0o500)
        try:
            plan = wt.update_metadata(db, daily_only, chess, {'publisher': 'Anybody'})
            done = wt.update_metadata(db, daily_only, chess, {'publisher': 'Anybody'},
                                      confirmation_token=plan['confirmation_token'])
            check('a copy that cannot be deleted does not stop the change', done['applied'], done)
        finally:
            os.chmod(folder, 0o700)
        fails('get_cover checks max_size', lambda db, notify, *a: tools.get_cover(db, *a), chess, 0, text='max_size')
    finally:
        db.close()


def bridge(port, *messages):
    '''Runs mcp/bridge.py under the system python3, as the Claude plugin does.'''
    lines = ''.join(json.dumps(m) + '\n' for m in messages)
    out = subprocess.run(
        ['python3', BRIDGE], input=lines, capture_output=True, text=True, timeout=60,
        env={**os.environ, 'CALIBRE_MCP_PORT': str(port)})
    return [json.loads(line) for line in out.stdout.splitlines()]


def test_bridge(port):
    init = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18', 'capabilities': {}}}
    probe = {'jsonrpc': '2.0', 'id': 0, 'method': 'server/discover',
             'params': {'_meta': {'io.modelcontextprotocol/protocolVersion': '2026-07-28'}}}
    note = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
    tools_list = {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}
    call = {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
            'params': {'name': 'search_books', 'arguments': {'query': 'chess'}}}

    r = bridge(port, probe, init, note, tools_list, call)
    check('bridge: one reply per request, none for notifications', [x['id'] for x in r] == [0, 1, 2, 3], r)
    check('bridge: rejects the 2026-07-28 probe so clients fall back', 'error' in r[0], r[0])
    check('bridge: initialize', r[1]['result']['protocolVersion'] == '2025-06-18', r[1])
    check('bridge: tools/list forwarded', len(r[2]['result']['tools']) == 10, r[2])
    payload = json.loads(r[3]['result']['content'][0]['text'])
    check('bridge: tools/call forwarded', payload['total'] == 1, payload)

    # Nothing listening: the server still starts and says what to do.
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        dead = s.getsockname()[1]
    r = bridge(dead, init, tools_list, call)
    check('bridge offline: initialize still works', 'result' in r[0], r)
    check('bridge offline: tools/list from tools.json', len(r[1]['result']['tools']) == 10, r[1])
    check('bridge offline: tools/call says to open calibre',
          r[2]['result']['isError'] and 'open calibre' in r[2]['result']['content'][0]['text'], r[2])


def export_tools():
    '''Writes mcp/tools.json, the bridge's tool list for when calibre is closed.'''
    server = MCPServer(lambda: None, 0, log=lambda *a: None)
    listing = server.handle({'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})['result']['tools']
    with open(TOOLS_JSON, 'w', encoding='utf-8') as f:
        json.dump(listing, f, indent=2, ensure_ascii=False)
        f.write('\n')
    print(f'wrote {TOOLS_JSON}')


def test_job_tools(path):
    jt = job_tools
    db, ids = build_library(path)
    dickens, chess, notes = ids
    db.set_field('identifiers', {dickens: {'goodreads': '1953'}})
    events = []

    def fails(name, fn, *args, text='', **kw):
        try:
            fn(*args, **kw)
            check(name, False, 'no error')
        except tools.ToolError as e:
            check(name, text in str(e), e)

    from calibre.utils.date import parse_only_date
    good = Metadata('A Tale of Two Cities', ['Dickens, Charles'])
    good.publisher = 'Penguin'
    good.pubdate = parse_only_date('2003-01-30')
    good.identifiers = {'isbn': '9780141439600', 'google': 'g1'}
    good.languages = ['eng']
    good.tags = ['Classics', 'History']
    good.comments = '<p>A novel of London and Paris.</p>'
    good.rating = 4
    wrong = Metadata('A Tale of Two Kitties', ['Someone Else'])
    wrong.identifiers = {'isbn': '9780000000002'}
    unknown = Metadata(_('Unknown'), ['Charles Dickens'])  # noqa: F821
    adapted = Metadata('A Tale of Two Cities', ['Charles Dickens', 'Globe Fearon'])
    calls = []

    def fake_identify(title, authors, identifiers, timeout):
        calls.append((title, authors, identifiers))
        return [adapted, wrong, good, unknown]

    jt._identify = fake_identify
    ctx = write_tools.Context(events.append)
    r = jt.download_metadata(db, ctx, book_id=dickens)
    check('download_metadata sends the metadata of the book',
          calls[-1] == ('A Tale of Two Cities', ['Charles Dickens'], {'goodreads': '1953'}), calls)
    best = r['candidates'][0]
    check('download_metadata puts the best match first', r['status'] == 'finished'
          and best['fields']['title'] == 'A Tale of Two Cities' and best['confidence'] == 'high'
          and best['match'] == {'title': 'same', 'authors': 'same', 'isbn': 'none'}, r)
    by_author = {c['fields']['authors'][-1]: c for c in r['candidates'][1:]}
    check('download_metadata puts an extra author below the same authors', by_author['Globe Fearon']['match']['authors'] == 'more'
          and by_author['Globe Fearon']['confidence'] == 'medium', r['candidates'])
    check('download_metadata marks a wrong book as low', by_author['Someone Else']['confidence'] == 'low', r['candidates'])
    check('download_metadata drops an Unknown title', 'title' not in by_author['Charles Dickens']['fields']
          and by_author['Charles Dickens']['match']['title'] == 'different', r['candidates'])
    check('download_metadata finds the sources from the identifiers', best['sources'] == ['Google'], best)
    check('download_metadata changes nothing', not events and db.field_for('publisher', dickens) is None)

    jt.download_metadata(db, ctx, book_id=dickens, title='Two Cities', isbn='978-0-14-143960-0')
    check('a query with own values ignores the identifiers of the book',
          calls[-1] == ('Two Cities', ['Charles Dickens'], {'isbn': '9780141439600'}), calls[-1])
    fails('download_metadata checks the isbn', jt.download_metadata, db, ctx, book_id=dickens, isbn='123', text='not a valid ISBN')
    fails('download_metadata needs one id', jt.download_metadata, db, ctx, text='book_id')
    fails('download_metadata refuses two ids', jt.download_metadata, db, ctx, book_id=dickens, download_id='x', text='Not both')
    fails('download_metadata checks the timeout', jt.download_metadata, db, ctx, book_id=dickens, timeout=5, text='timeout')
    fails('download_metadata needs a known download_id', jt.download_metadata, db, ctx, download_id='nope', text='No download')

    release = threading.Event()

    def slow_identify(title, authors, identifiers, timeout):
        release.wait(10)
        return [good]

    jt._identify, jt.MAX_WAIT = slow_identify, 0.2
    first = jt.download_metadata(db, ctx, book_id=dickens)
    release.set()
    jt.MAX_WAIT = 10
    second = jt.download_metadata(db, ctx, download_id=first.get('download_id'))
    check('a slow download returns its id, and the next call gets the results',
          first['status'] == 'running' and second['status'] == 'finished' and len(second['candidates']) == 1, (first, second))

    def broken_identify(title, authors, identifiers, timeout):
        raise RuntimeError('no network')

    jt._identify = broken_identify
    fails('a failed download is an error', jt.download_metadata, db, ctx, book_id=dickens, text='no network')

    jt._identify = fake_identify
    did = jt.download_metadata(db, ctx, book_id=dickens)['download_id']
    fails('apply checks the candidate', jt.apply_downloaded_metadata, db, ctx, did, 9, text='candidate must be')
    fails('apply checks the fields', jt.apply_downloaded_metadata, db, ctx, did, 0, fields=['cover'], text='cannot come')
    fails('apply refuses a field that the candidate does not have', jt.apply_downloaded_metadata, db, ctx, did, 0,
          fields=['series'], text='no value')
    only = jt.apply_downloaded_metadata(db, ctx, did, 0, fields=['publisher'])
    check('apply with fields changes only these fields', set(only['changes']) == {'publisher'}, only)
    plan = jt.apply_downloaded_metadata(db, ctx, did, 0)
    check('apply plan changes nothing', not plan['applied'] and not events and db.field_for('publisher', dickens) is None, plan)
    check('apply plan shows the changes', set(plan['changes']) == {
        'publisher', 'pubdate', 'identifiers', 'languages', 'tags', 'comments', 'rating'}, plan['changes'])
    check('apply keeps the identifiers of the book', plan['changes']['identifiers']['proposed'] == {
        'goodreads': '1953', 'isbn': '9780141439600', 'google': 'g1'}, plan['changes']['identifiers'])
    check('apply adds the tags of the source', plan['changes']['tags']['proposed'] == ['Fiction', 'Classics', 'History'],
          plan['changes']['tags'])
    done = jt.apply_downloaded_metadata(db, ctx, did, 0, confirmation_token=plan['confirmation_token'])
    check('apply sets the metadata', done['applied'] and db.field_for('publisher', dickens) == 'Penguin'
          and db.field_for('rating', dickens) == 8 and done['backups'] and len(events) == 1, done)
    fails('apply again has nothing to change', jt.apply_downloaded_metadata, db, ctx, did, 0, text='Nothing to change')

    check('an ISBN-10 matches the same ISBN-13', jt._match(
        {'title': 'X', 'authors': ['A B'], 'isbn': '0-14-143960-2'},
        {'title': 'X', 'authors': ['A B'], 'identifiers': {'isbn': '9780141439600'}})[0]['isbn'] == 'same')
    check('a name with only short words still matches', jt._match(
        {'title': 'X', 'authors': ['Li Bo'], 'isbn': None},
        {'title': 'X', 'authors': ['Wu Ye']})[0]['authors'] == 'different')
    saved_ids = dict(db.field_for('identifiers', dickens))
    db.set_field('identifiers', {dickens: {'isbn': '9780000000019', 'goodreads': '1953'}})
    ids_plan = jt.apply_downloaded_metadata(db, ctx, did, 0, fields=['identifiers'])
    check('apply keeps the ISBN of the book', ids_plan['changes']['identifiers']['proposed']['isbn'] == '9780000000019',
          ids_plan)
    db.set_field('identifiers', {dickens: saved_ids})
    db.set_field('series', {dickens: 'Novels'})
    db.set_field('series_index', {dickens: 1})
    good.series, good.series_index = 'Novels', 3
    sdid = jt.download_metadata(db, ctx, book_id=dickens)['download_id']
    s_plan = jt.apply_downloaded_metadata(db, ctx, sdid, 0, fields=['series_index'])
    check('apply sets series_index alone when the user asks', s_plan['changes'] == {
        'series_index': {'current': 1.0, 'proposed': 3.0}}, s_plan)
    other = os.path.join(path, '..', 'other-lib')
    os.mkdir(other)
    odb = build_library(other)[0]
    fails('a download cannot change a book in another library', jt.apply_downloaded_metadata, odb, ctx, did, 0,
          text='different calibre library')
    odb.close()

    def failing_cover(title, authors, identifiers):
        raise OSError('temporary DNS failure')

    jt._download_cover = failing_cover
    e_plan = jt.apply_downloaded_metadata(db, ctx, sdid, 0, fields=['series_index'], cover=True)
    check('a failed cover download says why', e_plan['cover'] == {'found': False, 'error': 'OSError: temporary DNS failure'},
          e_plan)
    jt._download_cover = lambda title, authors, identifiers: (None, 1, 1, 'png', b'x')
    r_plan = jt.apply_downloaded_metadata(db, ctx, sdid, 0, fields=['series_index'], cover=True)
    check('the next call tries the cover again', r_plan['cover']['found'], r_plan)
    cover_file = os.path.join(path, '..', 'downloaded.png')
    make_cover(cover_file)
    with open(cover_file, 'rb') as f:
        image = f.read()
    covers = []

    class Source:
        name = 'Test source'

    def fake_cover(title, authors, identifiers):
        covers.append(title)
        return (Source(), 300, 450, 'png', image)

    jt._download_cover = fake_cover
    plan = jt.apply_downloaded_metadata(db, ctx, did, 0, cover=True)
    check('apply plan shows the cover', plan['cover'] == {
        'found': True, 'source': 'Test source', 'width': 300, 'height': 450, 'bytes': len(image),
        'replaces_existing_cover': False} and not plan['changes'], plan)
    done = jt.apply_downloaded_metadata(db, ctx, did, 0, cover=True, confirmation_token=plan['confirmation_token'])
    check('apply sets the cover that the plan showed', done['cover_changed'] and db.field_for('cover', dickens)
          and len(covers) == 1, (done, covers))

    class FakeGui:
        def __init__(self, result='jobs', active=(), drop=()):
            self.calls, self.result, self.active, self.drop = [], result, active, drop

        def convert(self, book_ids, fmt):
            self.calls.append((book_ids, fmt))
            if self.result != 'jobs':
                return self.result
            return {'jobs': [{'job_id': 7, 'book_id': b, 'format': fmt, 'description': 'Convert'}
                             for b in book_ids if b not in self.drop],
                    'not_queued': [b for b in book_ids if b in self.drop]}

        def jobs(self, job_ids=None):
            return [{'job_id': 7, 'book_id': dickens, 'library_id': db.library_id, 'format': 'TXT', 'state': 'finished'},
                    {'job_id': 8, 'book_id': dickens, 'library_id': 'other', 'format': 'TXT', 'state': 'finished'},
                    *({'job_id': 9, 'book_id': b, 'format': 'EPUB', 'state': 'running'} for b in self.active)]

    fails('convert_books needs the calibre main window', jt.convert_books, db, ctx, [dickens], 'EPUB', text='main window')
    gui = FakeGui()
    ctx = write_tools.Context(events.append, gui=gui)
    fails('convert_books checks the format', jt.convert_books, db, ctx, [dickens], 'XYZ', text='cannot convert to XYZ')
    fails('convert_books needs a book with a format', jt.convert_books, db, ctx, [chess], 'EPUB', text='No book to convert')
    fails('convert_books skips a format that exists', jt.convert_books, db, ctx, [dickens], 'txt', text='already')
    plan = jt.convert_books(db, ctx, [dickens, chess, notes], '.epub')
    check('convert_books plan shows the books and the input format', not plan['applied'] and not gui.calls
          and plan['books'] == [{'id': dickens, 'title': 'A Tale of Two Cities', 'authors': ['Charles Dickens'],
                                 'input_format': 'TXT', 'replaces_existing': False}]
          and [s['id'] for s in plan['skipped']] == [chess, notes], plan)
    done = jt.convert_books(db, ctx, [dickens, chess, notes], '.epub', confirmation_token=plan['confirmation_token'])
    check('convert_books queues the jobs', done['applied'] and gui.calls == [([dickens], 'EPUB')]
          and done['jobs'][0]['job_id'] == 7 and 'not_queued' not in done, done)
    lost = write_tools.Context(events.append, gui=FakeGui(drop=[dickens]))
    plan = jt.convert_books(db, lost, [dickens], 'EPUB')
    done = jt.convert_books(db, lost, [dickens], 'EPUB', confirmation_token=plan['confirmation_token'])
    check('convert_books reports a book that calibre did not queue', done['not_queued'] == [dickens], done)
    busy = write_tools.Context(events.append, gui=FakeGui(active=[dickens]))
    fails('convert_books skips a conversion that runs already', jt.convert_books, db, busy, [dickens], 'EPUB',
          text='waits or runs already')
    again = jt.convert_books(db, ctx, [dickens], 'TXT', replace=True)
    check('convert_books with replace converts to a format that exists', again['books'][0]['replaces_existing'], again)
    status = jt.conversion_status(db, ctx)
    check('conversion_status shows the format in the library', status['jobs'][0]['format_in_library'], status)
    check('conversion_status does not look in another library', status['jobs'][1].get('other_library')
          and 'format_in_library' not in status['jobs'][1], status)
    for name, result in (('none', None), ('error', {'error': 'queue is busy'})):
        ctx = write_tools.Context(events.append, gui=FakeGui(result))
        plan = jt.convert_books(db, ctx, [dickens], 'EPUB')
        fails(f'convert_books reports a GUI {name}', jt.convert_books, db, ctx, [dickens], 'EPUB',
              confirmation_token=plan['confirmation_token'], text='calibre' if result is None else 'queue is busy')
    db.close()


def main():
    if '--export-tools' in sys.argv:
        return export_tools()
    root = tempfile.mkdtemp(prefix='calibre-mcp-test-')
    lib = os.path.join(root, 'library')
    os.mkdir(lib)
    db = None
    write_tools.BACKUP_ROOT = os.path.join(root, 'backups')
    try:
        db, ids = build_library(lib)
        test_tools(db, ids)
        test_http(db, ids)
        test_http_writes(db, ids)
        test_full_text(db, ids)
        rlib = os.path.join(root, 'r')
        os.mkdir(rlib)
        test_read_tools(rlib)
        wlib = os.path.join(root, 'w')
        os.mkdir(wlib)
        test_writes(wlib)
        jlib = os.path.join(root, 'j')
        os.mkdir(jlib)
        test_job_tools(jlib)
    finally:
        if db is not None:
            db.close()
        shutil.rmtree(root, ignore_errors=True)
    print(f'\n{len(failures)} failure(s)' if failures else '\nall passed')
    sys.exit(1 if failures else 0)


main()
