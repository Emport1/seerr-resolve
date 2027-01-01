import json
import re
import time

from core import positive, require
from worker import confirm, inspect
from feed import Adapter


def recover(db, api):
    record = db.execute('SELECT data FROM restore WHERE slot=1').fetchone()
    if not record:
        return
    saved = json.loads(record[0])
    require(api.config['radarr']['url'] == saved['origin'])
    path = f"movie/{positive(saved['id'])}"
    live = api('radarr', path)
    require(live['id'] == saved['id'] and live['tmdbId'] == saved['tmdbId'])
    if positive(live['qualityProfileId']) == saved['temporary']:
        live['qualityProfileId'] = saved['original']
        api('radarr', path, method='PUT', body=live)
        require(api('radarr', path)['qualityProfileId'] == saved['original'])
    db.execute('DELETE FROM restore WHERE slot=1')


def eligible(api, movie, options):
    if movie['tmdbId'] not in options['movies'] or movie['qualityProfileId'] != options['original']:
        return False
    # Interactive release evidence must cover every automatic source, and no manual source.
    adapter = Adapter(None, api)
    allowed = set()
    for indexer in api('radarr', 'indexer'):
        auto = indexer.get('enableAutomaticSearch')
        if (type(auto) is not bool or indexer.get('enableRss') is not False
                or indexer.get('enableInteractiveSearch') is not auto):
            return False
        if not auto:
            continue
        fields = {field['name']: field.get('value') for field in indexer['fields']}
        if (indexer.get('implementation') != 'Torznab' or fields.get('apiPath') != '/api'
                or len(fields) != len(indexer['fields']) or fields.get('additionalParameters')):
            return False
        feeds = [number for number in adapter.config['feeds']
                 if fields.get('baseUrl') == f'{adapter.base}/{number}']
        if len(feeds) != 1:
            return False
        try:
            adapter.live(int(feeds[0]))
        except (ValueError, KeyError, TypeError):
            return False
        allowed.add(positive(indexer['id']))
    if not allowed:
        return False
    profiles = [api('radarr', f'qualityprofile/{positive(options[field])}')
                for field in ('original', 'temporary')]
    before, after = profiles
    if before['id'] != options['original'] or after['id'] != options['temporary']:
        return False
    ignored = {'name', 'id', 'items'}
    if {key: val for key, val in before.items() if key not in ignored} != {
            key: val for key, val in after.items() if key not in ignored}:
        return False
    extra = []
    for old, new in zip(before['items'], after['items'], strict=True):
        if old != new:
            if (old['allowed'] is not False or new != dict(old, allowed=True)
                    or not old.get('quality') or old['quality']['resolution'] != 2160):
                return False
            extra.append(old['quality'])
    if len(extra) != 1:
        return False
    target = extra[0]
    candidates = []
    for release in api('radarr', 'release', params={'movieId': movie['id']}):
        if release['indexerId'] not in allowed:
            return False
        if release['rejected'] is not True:
            return False
        if release['quality']['quality']['id'] == target['id']:
            reasons = release['rejections']
            if (release.get('movieId') != movie['id'] or release.get('tmdbId') != movie['tmdbId']
                    or len(reasons) != 1 or not re.fullmatch(
                        re.escape(target['name']) + r' is not wanted in (?:the )?quality profile', reasons[0], re.I)):
                return False
            candidates.append(release)
    return len(candidates) == 1


def search(db, api, key, rows, meta, service, item, command, attempts):
    options = api.config.get('fallback', {})
    if service != 'radarr' or options.get('enabled') is not True or attempts < 2:
        api(service, 'command', method='POST', body=command)
        return 'Scoped automatic search submitted'
    timeout = positive(options['timeout'])
    require(timeout <= 120)
    try:
        verified = eligible(api, item, options)
    except (ValueError, TypeError, KeyError, OSError):
        verified = False
    if not verified:
        _, current, scoped, _ = inspect(api, key, rows, meta)
        require(current['id'] == item['id'] and scoped == command)
        confirm(api, rows)
        api(service, 'command', method='POST', body=command)
        return 'Normal search submitted; 2160p change skipped'
    path = f"movie/{item['id']}"
    live = api(service, path)
    require(live == item)
    _, current, scoped, _ = inspect(api, key, rows, meta)
    require(current == live and scoped == command)
    confirm(api, rows)
    saved = {'origin': api.config[service]['url'], 'id': item['id'], 'tmdbId': item['tmdbId'],
             'temporary': positive(options['temporary']), 'original': positive(options['original'])}
    require(saved['temporary'] != saved['original'])
    db.execute('INSERT INTO restore VALUES(1,?)', (json.dumps(saved),))
    deadline = time.monotonic() + timeout
    try:
        api(service, path, method='PUT', body=dict(live, qualityProfileId=saved['temporary']))
        _, current, scoped, _ = inspect(api, key, rows, meta, swap=saved)
        require(scoped == command and current == dict(live, qualityProfileId=saved['temporary']))
        confirm(api, rows)
        require(time.monotonic() < deadline)
        task = api(service, 'command', method='POST', body=command)
        while time.monotonic() < deadline:
            if task['status'] in ('completed', 'failed', 'aborted', 'cancelled'):
                return '2160p search ended; profile checked'
            time.sleep(1)
            confirm(api, rows)
            task = api(service, f"command/{positive(task['id'])}")
        return '2160p search timed out; profile checked'
    finally:
        recover(db, api)
