import json
import os
import re
import sqlite3
import urllib.parse as url
import urllib.request as http


def require(condition):
    if not condition:
        raise ValueError('Invalid or incomplete data')


def positive(value):
    require(type(value) is int and value > 0)
    return value


def database(path):
    db = sqlite3.connect(path, isolation_level=None)
    db.executescript('''
        CREATE TABLE IF NOT EXISTS jobs (
            media TEXT PRIMARY KEY, scope TEXT, attempts INTEGER, due REAL,
            check_at REAL, failures INTEGER, message TEXT);
        CREATE TABLE IF NOT EXISTS titles (media TEXT PRIMARY KEY, expires REAL, data TEXT);
        CREATE TABLE IF NOT EXISTS verified (media TEXT PRIMARY KEY, expires REAL, seasons TEXT);
        CREATE TABLE IF NOT EXISTS restore (slot INTEGER PRIMARY KEY, data TEXT);
        CREATE TABLE IF NOT EXISTS tickets (token TEXT PRIMARY KEY, expires REAL, data TEXT);
    ''')
    return db


def origin(value):
    require(re.fullmatch(r'https?://[a-zA-Z0-9.-]+(:[0-9]{1,5})?', value))
    return value


class Client:
    def __init__(self, config):
        self.config = config
        self.opener = http.build_opener(http.ProxyHandler({}), http.HTTPHandler(),
                                        NoRedirect())

    def key(self, service):
        value = os.environ[self.config[service]['key_env']]
        require(re.fullmatch(r'[!-~]{1,512}', value))
        return value

    def raw(self, service, path, params=None, method='GET', body=None):
        base = origin(self.config[service]['url'])
        target = base + path + ('?' + url.urlencode(params) if params else '')
        headers = {'X-Api-Key': self.key(service), 'Content-Type': 'application/json'}
        data = None if body is None else json.dumps(body).encode()
        request = http.Request(target, data, headers, method=method)
        with self.opener.open(request, timeout=6) as response:
            data = response.read(8_000_001)
            require(len(data) <= 8_000_000)
            return data

    def __call__(self, service, path, **kwargs):
        version = 'v1' if service in ('seerr', 'prowlarr') else 'v3'
        data = self.raw(service, f'/api/{version}/{path}', **kwargs)
        return json.loads(data)


class NoRedirect(http.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None
