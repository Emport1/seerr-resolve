import hashlib
import hmac
import json
import re
import secrets
import time
import urllib.parse as url
import xml.etree.ElementTree as xml
from http.server import BaseHTTPRequestHandler, HTTPServer

from core import origin, positive, require

NS = 'http://torznab.com/schemas/2015/feed'
xml.register_namespace('torznab', NS)
ATTR = '{' + NS + '}attr'
IDS = ('imdbid', 'tvdbid', 'tmdbid')
FIELDS = {'t', 'q', 'season', 'ep', 'year', 'cat', 'limit', 'offset', 'extended', *IDS}


def free(values):
    return len(values) == 1 and bool(re.fullmatch(r'0+(?:\.0+)?', values[0]))


def matches(ids, meta):
    return all(meta.get(field) and str(meta[field]).removeprefix('tt') == value.removeprefix('tt')
               for field, value in ids.items())


def verified_scope(db, api, query, now):
    from worker import confirm
    ids = {field: query[field] for field in IDS if field in query}
    if not ids or query.get('offset', '0') != '0' or query['t'] not in ('movie', 'tvsearch'):
        return None
    kind = 'movie' if query['t'] == 'movie' else 'tv'
    found = []
    for media, data, scope in db.execute("""SELECT titles.media,data,seasons FROM titles JOIN jobs USING(media)
                                      JOIN verified USING(media) WHERE titles.media LIKE ?
                                      AND titles.expires>? AND verified.expires>?""", (kind + ':%', now, now)):
        evidence = json.loads(scope)
        if not isinstance(evidence, dict):  # Older season-only cache is insufficient.
            continue
        if kind == 'tv' and [int(query.get('season', 0)), int(query.get('ep', 0))] not in evidence['episodes']:
            continue
        meta = json.loads(data)
        if matches(ids, meta):
            found.append((media, meta, evidence['requests']))
    if len(found) != 1:
        return None
    media, meta, requests = found[0]
    try:
        confirm(api, requests)
    except Exception:
        return None
    return media, meta


def ids_from(query):
    return {key: str(query[key]) for key in IDS if query.get(key)}


def variants(db, api, query, now):
    yield query, None, ids_from(query)
    verified = verified_scope(db, api, query, now)
    if not verified:
        return
    media, meta = verified
    seen = {query.get('q', '').casefold()}
    for name in meta['names']:
        if name.casefold() not in seen:
            seen.add(name.casefold())
            yield {**{key: value for key, value in query.items() if key not in IDS}, 'q': name}, media, ids_from(meta)
            if len(seen) >= 4:
                break


def categories(feed):
    return {str(positive(value)) for value in feed['categories']}


def caps(feed):
    root = xml.Element('caps')
    xml.SubElement(root, 'server', title='Filtered automatic feed', version='1.0')
    xml.SubElement(root, 'limits', max='100', default='100')
    searching = xml.SubElement(root, 'searching')
    for name, fields in [('search', 'q'), ('tv-search', 'q,tvdbid,season,ep'),
                         ('movie-search', 'q,imdbid,tmdbid,year')]:
        xml.SubElement(searching, name, available='yes', supportedParams=fields)
    group = xml.SubElement(root, 'categories')
    for number in sorted(categories(feed)):
        xml.SubElement(group, 'category', id=number, name='TV' if number.startswith('5') else 'Movies')
    return xml.tostring(root, encoding='utf-8')


def parse_args(text):
    pairs = url.parse_qsl(text, keep_blank_values=True, max_num_fields=20, strict_parsing=True)
    require(len(pairs) == len(dict(pairs)))
    return dict(pairs)


def check_torrent(data, hashes):
    # Parse bounded bencode, retaining the exact info slice for v1 identity checks.
    cursor = nodes = 0
    info = None

    def parse(depth):
        nonlocal cursor, nodes, info
        nodes += 1
        require(depth <= 32 and nodes <= 100000 and cursor < len(data))
        tag = data[cursor:cursor + 1]
        if tag in (b'd', b'l'):
            cursor += 1
            keys = set()
            while data[cursor:cursor + 1] != b'e':
                if tag == b'l':
                    parse(depth + 1)
                    continue
                key = parse(depth + 1)
                require(isinstance(key, bytes) and key not in keys)
                keys.add(key)
                start = cursor
                parse(depth + 1)
                if not depth and key == b'info':
                    require(data[start:start + 1] == b'd')
                    info = data[start:cursor]
            cursor += 1
            return
        if tag == b'i':
            end = data.index(b'e', cursor + 1, cursor + 24)
            require(re.fullmatch(rb'0|-?[1-9][0-9]*', data[cursor + 1:end]))
            cursor = end + 1
            return
        end = data.index(b':', cursor, cursor + 10)
        require(re.fullmatch(rb'0|[1-9][0-9]*', data[cursor:end]))
        cursor = end + 1 + int(data[cursor:end])
        require(cursor <= len(data))
        return data[end + 1:cursor]

    parse(0)
    require(cursor == len(data) and info)
    if hashes:
        require(hashes[0].lower() == hashlib.sha1(info, usedforsecurity=False).hexdigest())


class Adapter:
    def __init__(self, db, api):
        self.db = db
        self.api = api
        self.config = api.config['adapter']
        self.base = origin(self.config['url'])
        require(self.base == f"http://127.0.0.1:{positive(self.config['port'])}")
        self.failed = {}

    def live(self, number):
        feed = self.config['feeds'][str(positive(number))]
        require(feed['automatic'] is True and feed['filtered'] is True and categories(feed))
        indexer = self.api('prowlarr', f'indexer/{number}')
        require(indexer['id'] == number and indexer['enable'] is True
                and indexer['protocol'] == 'torrent' and indexer.get('enableAutomaticSearch', True) is True)
        switches = [field for field in indexer.get('fields', []) if field['name'].casefold() == 'freeleech']
        require(len(switches) == 1 and switches[0]['name'] == 'freeleech' and switches[0].get('value') is True)
        profile = self.api('prowlarr', f"appprofile/{positive(indexer['appProfileId'])}")
        require(profile['id'] == indexer['appProfileId'] and profile['enableAutomaticSearch'] is True)
        return feed

    def link(self, number, text):
        parsed = url.urlsplit(text)
        require(text.startswith(origin(self.api.config['prowlarr']['url']) + '/')
                and parsed.path == f'/{number}/download' and not parsed.fragment)
        params = parse_args(parsed.query)
        require(params.keys() <= {'apikey', 'link', 'file'} and
                re.fullmatch(r'[a-zA-Z0-9_=-]{12,8192}', params['link']))
        return {'link': params['link'], 'apikey': self.api.key('prowlarr')}

    def results(self, number, query, expected, blocked=None):
        feed = self.live(number)
        raw = self.api.raw('prowlarr', f'/{number}/api', dict(query, apikey=self.api.key('prowlarr')))
        require(b'<!DOCTYPE' not in raw.upper() and b'\x00' not in raw)
        channel = xml.fromstring(raw).find('channel')
        require(channel is not None and channel.find('error') is None)
        items = channel.findall('item')
        require(len(items) <= 100)
        if blocked is None:
            blocked = set()
        for item in items:
            factors = [node.get('value', '') for node in item.findall(ATTR)
                       if node.get('name', '').lower() == 'downloadvolumefactor']
            if not free(factors):
                blocked.add(item.findtext('guid'))
        for item in items:
            if item.findtext('guid') in blocked:
                continue
            attrs = {}
            for node in item.findall(ATTR):
                attrs.setdefault(node.get('name', '').lower(), []).append(node.get('value', ''))
            if not free(attrs.get('downloadvolumefactor', [])) or len(attrs.get('infohash', [])) > 1:
                continue
            cats = item.findall('category')
            codes = set(attrs.get('category', [])) | {node.text for node in cats if (node.text or '').isdigit()}
            wanted = set(query.get('cat', '').split(',')) - {''} or categories(feed)
            if not any(code in categories(feed) and (code in wanted or code[:1] + '000' in wanted)
                       for code in codes):
                continue
            if any(not matches({field: value}, expected) for field in IDS if field in expected
                   for value in attrs.get(field, [])):
                continue
            title = item.findtext('title')
            guid = item.findtext('guid')
            size = item.findtext('size')
            enclosure = item.find('enclosure')
            if enclosure is not None:
                size = size or enclosure.get('length')
            if not title or not guid or not size or not size.isdigit():
                continue
            try:
                target = self.link(number, item.findtext('link') or (enclosure.get('url') if enclosure is not None else ''))
            except (KeyError, ValueError, TypeError):
                continue
            identity = [number, guid, title, size, attrs.get('infohash', [])]
            digest = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
            yield digest, target, item, attrs, codes, size

    @staticmethod
    def validate(params):
        require(params.keys() <= FIELDS and params['t'] in ('movie', 'tvsearch', 'search'))
        for field, value in params.items():
            if field == 'q':
                require(len(value) <= 240)
            elif field == 'cat':
                require(re.fullmatch(r'\d{1,6}(,\d{1,6}){0,30}', value))
            elif field not in ('t',):
                require(re.fullmatch(r'(?:tt)?[0-9]{1,10}' if field == 'imdbid' else r'[0-9]{1,10}', value))
        require(0 < int(params.get('limit', 100)) <= 100)

    def search(self, number, params):
        now = time.time()
        root = xml.Element('rss', version='2.0')
        channel = xml.SubElement(root, 'channel')
        xml.SubElement(channel, 'title').text = 'Filtered automatic feed'
        self.db.execute('DELETE FROM tickets WHERE expires<=?', (now,))
        seen, blocked = set(), set()
        pending = []
        limit = int(params.get('limit', 100))
        for query, media, expected in variants(self.db, self.api, params, now):
            for digest, _, item, attrs, codes, size in self.results(number, query, expected, blocked):
                keys = {digest, ('guid', item.findtext('guid')), (item.findtext('title').casefold(), size),
                        *[value.lower() for value in attrs.get('infohash', []) if value]}
                if keys & seen:
                    continue
                seen.update(keys)
                pending.append((query, media, expected, digest, item, attrs, codes, size))
                if len(pending) >= limit:
                    break
            if len(pending) >= limit:
                break
        # A later variant may disqualify an earlier GUID. Issue tickets only after merging.
        for query, media, expected, digest, item, attrs, codes, size in pending:
            if item.findtext('guid') in blocked:
                continue
            token = secrets.token_urlsafe(32)
            data = json.dumps([number, query, expected, digest, media])
            self.db.execute('INSERT INTO tickets VALUES(?,?,?)', (token, now + 900, data))
            link = self.base + '/download/' + token
            result = xml.SubElement(channel, 'item')
            for tag in ('title', 'pubDate'):
                if item.findtext(tag):
                    xml.SubElement(result, tag).text = item.findtext(tag)
            xml.SubElement(result, 'guid', isPermaLink='false').text = digest
            xml.SubElement(result, 'link').text = link
            xml.SubElement(result, 'size').text = size
            xml.SubElement(result, 'enclosure', url=link, length=size, type='application/x-bittorrent')
            for code in sorted(codes):
                if code.isdigit():
                    xml.SubElement(result, 'category').text = code
                    xml.SubElement(result, ATTR, name='category', value=code)
            for name in (*IDS, 'seeders', 'peers', 'grabs', 'downloadvolumefactor', 'uploadvolumefactor'):
                for value in attrs.get(name, []):
                    if re.fullmatch('[a-zA-Z0-9.]{1,64}', value):
                        xml.SubElement(result, ATTR, name=name, value=value)
        return xml.tostring(root, encoding='utf-8')

    def download(self, token):
        record = self.db.execute('SELECT data FROM tickets WHERE token=? AND expires>?',
                                 (token, time.time())).fetchone()
        require(record)
        number, query, expected, digest, media = json.loads(record[0])
        if media:
            verified = verified_scope(self.db, self.api, {**query, **expected}, time.time())
            require(verified and verified[0] == media and query['q'] in verified[1]['names'])
        for identity, target, _, attrs, *_ in self.results(number, query, expected):
            if identity == digest:
                self.live(number)
                data = self.api.raw('prowlarr', f'/{number}/download', target)
                check_torrent(data, attrs.get('infohash'))
                return data
        raise ValueError

    def route(self, path):
        request = url.urlsplit(path)
        require(not request.scheme and not request.netloc and not request.fragment)
        if re.fullmatch('/download/[a-zA-Z0-9_-]{43}', request.path) and not request.query:
            return self.download(request.path.split('/')[-1]), 'application/x-bittorrent'
        match = re.fullmatch('/([1-9][0-9]{0,8})/api', request.path)
        require(match)
        params = parse_args(request.query)
        if not hmac.compare_digest(params.pop('apikey', ''), self.api.key('adapter')):
            raise PermissionError
        number = int(match[1])
        require(str(number) in self.config['feeds'] and self.failed.get(number, 0) <= time.time())
        if params.get('t') != 'caps':
            self.validate(params)
        try:
            data = caps(self.live(number)) if params['t'] == 'caps' else self.search(number, params)
        except Exception:
            self.failed[number] = time.time() + 30
            raise
        return data, 'application/xml; charset=utf-8'


def serve(adapter):
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, *args):
            pass

        def do_GET(self):
            try:
                data, content = adapter.route(self.path)
            except PermissionError:
                self.send_error(403)
                return
            except Exception:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', content)
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            self.wfile.write(data)

    with HTTPServer(('127.0.0.1', positive(adapter.config['port'])), Handler) as server:
        server.serve_forever()
