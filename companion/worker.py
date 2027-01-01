import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from core import positive, require

DAY = 86400


def delay(attempt):
    return DAY * (1, 3, 7)[min(attempt, 2)]


def snapshot(api):
    groups = {}
    seen = set()
    total = None
    for page in range(100):
        batch = api('seerr', 'request', params={'take': 50, 'skip': page * 50,
                                                'filter': 'approved', 'sort': 'added'})
        rows = batch['results']
        count = batch['pageInfo']['results']
        require(type(count) is int and count >= 0 and (total is None or count == total))
        total = count
        for row in rows:
            request = positive(row['id'])
            require(request not in seen)
            seen.add(request)
            if row['status'] != 2 or row.get('is4k'):
                continue
            kind = row['type']
            require(kind in ('movie', 'tv'))
            key = f"{kind}:{positive(row['media']['tmdbId'])}"
            groups.setdefault(key, []).append(row)
        if len(seen) == total:
            return groups
        require(len(rows) == 50)
    raise ValueError


def scope(rows):
    return sorted({positive(item['seasonNumber']) for row in rows
                   for item in (row.get('seasons') or []) if item.get('status') == 2})


def metadata(db, api, key, now):
    cached = db.execute('SELECT data FROM titles WHERE media=? AND expires>?',
                        (key, now)).fetchone()
    if cached:
        return json.loads(cached[0])
    kind, number = key.split(':')
    tv = kind == 'tv'
    names = []
    ids = None
    for language in dict.fromkeys(['en', *api.config.get('languages', [])[:5]]):
        info = api('seerr', f'{kind}/{number}', params={'language': language})
        require(positive(info['id']) == int(number))
        external = info.get('externalIds') or {}
        current = (positive(external['tvdbId']) if tv else None, external.get('imdbId'))
        require(ids is None or ids == current)
        ids = current
        original = info.get('originalName' if tv else 'originalTitle')
        require(isinstance(original, str) and original.strip())
        names.extend([original, info.get('name' if tv else 'title')])
        alternatives = info.get('alternativeTitles', [])
        if isinstance(alternatives, dict):
            alternatives = alternatives.get('titles', alternatives.get('results', []))
        names.extend(item.get('title', item.get('name')) if isinstance(item, dict) else item
                     for item in alternatives[:12])
    data = {'tmdbid': int(number), 'tvdbid': ids[0], 'imdbid': ids[1],
            'names': list(dict.fromkeys(name.strip() for name in names
                                        if isinstance(name, str) and 0 < len(name.strip()) <= 180))}
    require(data['names'])
    db.execute('REPLACE INTO titles VALUES(?,?,?)', (key, now + DAY, json.dumps(data)))
    return data


class Hold(Exception):
    pass


def inspect(api, key, rows, meta, batch=0):
    tv = key.startswith('tv:')
    service, resource, field = ('sonarr', 'series', 'tvdbId') if tv else ('radarr', 'movie', 'tmdbId')
    for row in rows:
        media = row['media']
        require(media['tmdbId'] == meta['tmdbid'] and media.get('mediaType', row['type']) == row['type'])
        if tv and media.get('tvdbId'):
            require(media['tvdbId'] == meta['tvdbid'])
        if media.get('imdbId'):
            require(media['imdbId'] == meta['imdbid'])
    matches = [item for item in api(service, resource, params={field: meta[field.lower()]})
               if item.get(field) == meta[field.lower()]]
    require(len(matches) == 1)
    item = matches[0]
    ident = positive(item['id'])
    for name in ('tmdbId', 'imdbId', 'tvdbId'):
        if item.get(name) and meta.get(name.lower()):
            require(item[name] == meta[name.lower()])
    if item['monitored'] is not True:
        raise Hold('Not monitored')
    positive(item['runtime'])
    if tv:
        seasons = scope(rows)
        require(seasons)
        monitored = {season['seasonNumber'] for season in item['seasons'] if season['monitored'] is True}
        episodes = api(service, 'episode', params={'seriesId': ident})
        wanted = []
        for episode in episodes:
            require(episode['seriesId'] == ident)
            if (episode['seasonNumber'] in seasons and episode['seasonNumber'] in monitored
                    and episode['monitored'] is True and episode['hasFile'] is False
                    and not episode.get('episodeFileId') and not episode.get('episodeFile')):
                positive(episode['runtime'])
                wanted.append(positive(episode['id']))
        if not wanted:
            raise Hold('No missing monitored episodes in requested seasons')
        require(len({positive(ep['id']) for ep in episodes}) == len(episodes))
        start = 100 * (batch % ((len(wanted) + 99) // 100))
        command = {'name': 'EpisodeSearch', 'episodeIds': sorted(wanted)[start:start + 100]}
        numbers = [[ep['seasonNumber'], ep['episodeNumber']] for ep in episodes
                   if ep['id'] in command['episodeIds'] and type(ep.get('episodeNumber')) is int
                   and ep['episodeNumber'] > 0]
    else:
        if item['hasFile'] is not False or item.get('movieFileId') or item.get('movieFile'):
            raise Hold('Movie already present')
        command = {'name': 'MoviesSearch', 'movieIds': [ident]}
    queue_field = 'seriesId' if tv else 'movieId'
    total = None
    seen = set()
    for page in range(1, 51):
        queue = api(service, 'queue', params={'page': page, 'pageSize': 100,
                                             'includeUnknownSeriesItems' if tv else 'includeUnknownMovieItems': 'true'})
        count = queue['totalRecords']
        require(type(count) is int and count >= 0 and (total is None or total == count))
        total = count
        require(queue.get('page', page) == page)
        if count > 100:
            for record in queue['records']:
                record_id = positive(record['id'])
                require(record_id not in seen)
                seen.add(record_id)
        if any(type(record.get(queue_field)) is not int or record[queue_field] <= 0
               or record[queue_field] == ident for record in queue['records']):
            raise Hold('Download queued or queue identity uncertain')
        if page * 100 >= queue['totalRecords']:
            require(len(queue['records']) == queue['totalRecords'] - (page - 1) * 100)
            break
        require(len(queue['records']) == 100)
    else:
        raise ValueError
    if any(task['status'] in ('queued', 'started') and 'search' in task['name'].lower()
           for task in api(service, 'command')):
        raise Hold('Another search is active')
    return service, item, command, numbers if tv else []


def confirm(api, rows):
    for row in rows:
        fresh = api('seerr', f"request/{positive(row['id'])}")
        require(fresh['id'] == row['id'] and fresh['status'] == 2 and not fresh.get('is4k')
                and fresh['type'] == row['type'] and fresh['media']['tmdbId'] == row['media']['tmdbId']
                and scope([fresh]) == scope([row]))


def cycle(db, api, apply=False, now=None):
    from restore import recover, search
    now = time.time() if now is None else now
    if apply:
        recover(db, api)
    groups = snapshot(api)
    for (key,) in db.execute('SELECT media FROM jobs').fetchall():
        if key not in groups:
            db.execute('DELETE FROM jobs WHERE media=?', (key,))
    status = {}
    remaining = 30
    order = dict(db.execute('SELECT media,check_at FROM jobs'))
    for key in sorted(groups, key=lambda media: order.get(media, -1)):
        rows = groups[key]
        signature = json.dumps(sorted((row['id'], row.get('seasons')) for row in rows), sort_keys=True)
        old = db.execute('SELECT scope,attempts,due,check_at,failures,message FROM jobs WHERE media=?',
                         (key,)).fetchone()
        attempts, due, check, failures, message = old[1:] if old else (0, 0, 0, 0, '')
        if old and signature != old[0]:
            if key.startswith('tv:'):
                previous = [{'seasons': seasons} for _, seasons in json.loads(old[0])]
                try:
                    if set(scope(rows)).isdisjoint(scope(previous)) and scope(rows):
                        attempts, due, failures = 0, 0, 0
                except (ValueError, KeyError, TypeError, AttributeError):
                    pass  # Uncertain scope must not advance a retry.
            db.execute('DELETE FROM verified WHERE media=?', (key,))
        if old and signature == old[0] and check > now and not (apply and message.startswith('Read only')):
            status[key] = message
            continue
        if remaining <= 0:
            status[key] = 'Waiting for next check'
            continue
        remaining -= 1
        check = now + 1800
        db.execute('DELETE FROM verified WHERE media=?', (key,))
        try:
            meta = metadata(db, api, key, now)
            batch = attempts if due <= now else max(0, attempts - 1)
            service, item, command, numbers = inspect(api, key, rows, meta, batch)
            evidence = {'episodes': numbers, 'requests': [
                {'id': row['id'], 'type': row['type'], 'media': {'tmdbId': meta['tmdbid']},
                 'seasons': [{'seasonNumber': season, 'status': 2} for season in scope([row])]}
                for row in rows]}
            db.execute('REPLACE INTO verified VALUES(?,?,?)', (key, now + 3600, json.dumps(evidence)))
            if due > now:
                message = 'Next automatic search: ' + datetime.fromtimestamp(due, timezone.utc).strftime('%Y-%m-%d %H:%M UTC')
            elif not apply:
                message = 'Read only: eligible for scoped search'
            else:
                confirm(api, rows)
                due = now + delay(attempts)
                attempts += 1
                db.execute('REPLACE INTO jobs VALUES(?,?,?,?,?,?,?)',
                           (key, signature, attempts, due, check, 0, 'Search outcome uncertain'))
                message = search(db, api, key, rows, meta, service, item, command, attempts)
            failures = 0
        except Hold as reason:
            message = str(reason)
        except Exception:
            db.execute('DELETE FROM verified WHERE media=?', (key,))
            db.execute('DELETE FROM titles WHERE media=?', (key,))
            failures = min(failures + 1, 6)
            check = now + min(21600, 300 * 2 ** (failures - 1))
            message = 'Check metadata, runtime, service availability or changed request; will recheck'
        db.execute('REPLACE INTO jobs VALUES(?,?,?,?,?,?,?)',
                   (key, signature, attempts, due, check, failures, message))
        status[key] = message
        if apply and db.execute('SELECT 1 FROM restore').fetchone():
            raise ValueError('Restore pending')
    return status


def publish(path, status):
    with tempfile.NamedTemporaryFile('w', dir=Path(path).parent, delete=False) as output:
        json.dump(status, output, sort_keys=True)
        output.flush()
        os.fsync(output.fileno())
    os.replace(output.name, path)
