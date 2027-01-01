import json
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as xml
from pathlib import Path
from urllib.parse import urlsplit

from core import database
from worker import cycle, delay, publish, snapshot
from feed import Adapter, free
from restore import recover, eligible


class Contracts(unittest.TestCase):
    def test_retry(self):
        self.assertEqual([delay(n) // 86400 for n in range(5)], [1, 3, 7, 7, 7])

    def test_promotion(self):
        self.assertTrue(free(['0.00']))
        for values in ([], [''], ['0', '1'], ['nan'], ['1e-999'], ['0.5']):
            self.assertFalse(free(values))


class Synthetic:
    def __init__(self):
        self.config = json.loads(Path(__file__).with_name('config.example.json').read_text())
        self.rows = [{'id': 3, 'type': 'tv', 'status': 2, 'is4k': False,
                      'serverId': None, 'profileId': None, 'rootFolder': None,
                      'media': {'tmdbId': 123, 'tvdbId': 77, 'serviceId': 0, 'externalServiceId': 8},
                      'seasons': [{'seasonNumber': 1, 'status': 2}]}]
        self.settings = dict(id=0, hostname='127.0.0.1', port=8989, useSsl=False, is4k=False,
                             isDefault=True, activeDirectory='/tv', activeProfileId=4, preventSearch=False)
        self.fresh = {}
        self.series = {'id': 8, 'qualityProfileId': 4, 'path': '/tv/Space', 'tvdbId': 77, 'runtime': 42, 'monitored': True,
                       'seasons': [{'seasonNumber': 1, 'monitored': True}]}
        self.episodes: list[dict] = [dict(id=index, episodeNumber=index, airDateUtc='1969-12-01T00:00:00Z', seriesId=8, runtime=42, hasFile=index == 2,
                              seasonNumber=2 if index == 3 else 1, monitored=index != 4)
                         for index in range(1, 5)]
        self.movie: dict = dict(id=7, tmdbId=123, path="/movies/Space", monitored=True, runtime=95, isAvailable=True, qualityProfileId=4, hasFile=False)
        self.posts = []
        self.profiles = []
        self.queries = []
        self.queue = []
        self.factor = '0'
        self.fields = [{'name': 'freeleech', 'value': True}]
        self.enabled = True
        self.cancel = False
        self.metadata = 0
        self.link = 'http://127.0.0.1:9696/17/download?link=abcdefghijklmnop'
        self.indexers = [{'id': 5, 'enableAutomaticSearch': True, 'enableInteractiveSearch': True,
                          'enableRss': False, 'implementation': 'Torznab',
                          'fields': [{'name': 'baseUrl', 'value': 'http://127.0.0.1:8787/17'},
                                     {'name': 'apiPath', 'value': '/api'}]}]
        self.reasons = ['WEB-2160p is not wanted in quality profile']

    def __call__(self, service, path, params=None, method='GET', body=None):
        if path == 'request':
            start = params['skip']
            return {'results': self.rows[start:start+50], 'pageInfo': {'results': len(self.rows)}}
        if path.startswith('request/'):
            return dict(self.rows[0], status=3 if self.cancel else 2, **self.fresh)
        if path == 'settings/sonarr':
            return [self.settings]
        if path == 'settings/radarr':
            return [dict(self.settings, port=7878, activeDirectory='/movies')]
        if path in ('tv/123', 'movie/123'):
            self.metadata += 1
            return {'id': 123, 'originalName': '宇宙', 'originalTitle': '宇宙', 'name': 'Space',
                    'externalIds': {'tvdbId': 77}, 'alternativeTitles': [{'title': 'Kosmos'}]}
        if path == 'command' and method == 'POST':
            self.posts.append(body)
            return {'id': 1, 'status': 'completed'}
        if path == 'movie/7':
            if method == 'PUT':
                self.profiles.append(body['qualityProfileId'])
                self.movie = body.copy()
            return self.movie.copy()
        if path.startswith('qualityprofile/'):
            return {'id': int(path.split('/')[-1]), 'items': [{'quality': {'id': 13, 'name': 'WEB-2160p', 'resolution': 2160},
                               'allowed': path.endswith('/9')}]}
        return {'series': [self.series], 'movie': [self.movie.copy()], 'episode': self.episodes,
                'queue': {'totalRecords': len(self.queue), 'records': self.queue}, 'command': [],
                'indexer/17': {'id': 17, 'fields': self.fields, 'enable': self.enabled, 'protocol': 'torrent', 'appProfileId': 2},
                'appprofile/2': {'id': 2, 'enableAutomaticSearch': True},
                'indexer': self.indexers,
                'release': [{'quality': {'quality': {'id': 13}}, 'movieId': 7, 'tmdbId': 123,
                             'rejected': True, 'indexerId': 5, 'rejections': self.reasons}]}[path]

    def key(self, service):
        return 'synthetic'

    def raw(self, service, path, params):
        if path == '/17/download':
            return b'd4:infodee'
        assert path == '/17/api'
        self.queries.append(params)
        item = f'''<item><title>Space.S01E01.GROUP</title><guid>42</guid><size>900</size>
        <link>{self.link}</link><category>5040</category>
        <torznab:attr name="downloadvolumefactor" value="{self.factor}"/></item>'''
        if not params.get('q'):
            item = ''
        return ('<rss xmlns:torznab="http://torznab.com/schemas/2015/feed"><channel>' +
                item * 2 + '</channel></rss>').encode()


class Offline(unittest.TestCase):
    def setUp(self):
        self.db = database(':memory:')
        self.addCleanup(self.db.close)
        self.api = Synthetic()
        self.adapter = Adapter(self.db, self.api)
        self.query = '/17/api?apikey=synthetic&t=tvsearch&tvdbid=77&season=1&ep=1'

    def test_exact_route(self):
        row = self.api.rows[0]
        for target, key, value in [(row, 'serverId', 1), (row, 'profileId', 9), (row, 'rootFolder', '/other'),
                                   (row['media'], 'serviceId', False), (row['media'], 'externalServiceId', 9),
                                   (self.api.settings, 'port', 7777), (self.api.settings, 'isDefault', False),
                                   (self.api.settings, 'preventSearch', True), (self.api.series, 'qualityProfileId', 8),
                                   (self.api.series, 'path', '/tv2/Space'), (self.api.series, 'path', '/tv/../Space'),
                                   (self.api.fresh, 'serverId', 9), (self.api.fresh, 'profileId', 5),
                                   (self.api.fresh, 'media', dict(row['media'], externalServiceId=9))]:
            with self.subTest(key=key, value=value), patch.dict(target, {key: value}):
                self.db.execute('DELETE FROM jobs')
                cycle(self.db, self.api, True, 1)
                self.assertFalse(self.api.posts)
        row.update(serverId=0, profileId=6, rootFolder='/family')
        self.api.series.update(qualityProfileId=6, path='/family/Space')
        cycle(self.db, self.api, True, 90000)
        self.assertEqual(len(self.api.posts), 1)

    def test_air_dates(self):
        self.api.episodes += [dict(self.api.episodes[0], id=i, episodeNumber=i, airDateUtc=date)
                              for i, date in enumerate([None, '', 'invalid', '2099-01-01T00:00:00Z',
                                                        '1969-01-01', '1969-01-01T00:00:00'], 5)]
        cycle(self.db, self.api, True, 1)
        self.assertEqual(self.api.posts, [{'name': 'EpisodeSearch', 'episodeIds': [1]}])

    def test_movie_availability(self):
        self.api.rows[0].update(type='movie', seasons=[], media=dict(tmdbId=123, serviceId=0, externalServiceId=7))
        for i, value in enumerate([False, None, 'true', 1]):
            self.api.movie.update(isAvailable=value)
            cycle(self.db, self.api, True, i * 90000)
        self.assertFalse(self.api.posts)

    def test_live_freeleech_switch(self):
        data, _ = self.adapter.route(self.query + '&q=Space')
        path = urlsplit(xml.fromstring(data).findtext('channel/item/link')).path
        field = {'name': 'freeleech', 'value': True}
        for fields in [[], [field, field], [dict(field, value=False)], [dict(field, value='true')],
                       [dict(field, name='not_freeleech')]]:
            self.api.fields = fields
            with self.assertRaises(ValueError):
                self.adapter.route(path)
            with self.assertRaises(ValueError):
                self.adapter.live(17)
        self.assertEqual(len(self.api.queries), 1)

    def test_cross_alias_conflicting_promotion(self):
        cycle(self.db, self.api)
        original = self.api.raw
        def response(service, path, params):
            data = original(service, path, params)
            return data.replace(b'value="0"', b'value="1"') if params.get('q') == '宇宙' else data
        self.api.raw = response
        self.assertNotIn(b'<item>', self.adapter.route(self.query + '&q=Space')[0])
        self.assertIsNone(self.db.execute('SELECT * FROM tickets').fetchone())

    def test_air_date_changes_during_approval_recheck(self):
        original = self.api.__call__
        def dispatch(_, service, path, **kwargs):
            if path == 'request/3':
                self.api.episodes[0]['airDateUtc'] = '2099-01-01T00:00:00Z'
            return original(service, path, **kwargs)
        with patch.object(Synthetic, '__call__', dispatch):
            cycle(self.db, self.api, True, 1)
        self.assertFalse(self.api.posts)
        self.assertIsNone(self.db.execute('SELECT * FROM verified').fetchone())

    def test_pagination(self):
        self.api.rows = [dict(self.api.rows[0], id=index, status=2 if index > 50 else 1)
                         for index in range(1, 53)]
        self.assertEqual(len(snapshot(self.api)['tv:123']), 2)

    def test_read_only_retry_cancel(self):
        cycle(self.db, self.api, now=1)
        self.assertEqual(self.api.posts, [])
        for now in [1, 2, 3601, 86401, 86402]:
            cycle(self.db, self.api, True, now)
        self.assertEqual(self.api.posts, [{'name': 'EpisodeSearch', 'episodeIds': [1]}] * 2)
        self.assertEqual(self.api.metadata, 8)
        self.api.rows.clear()
        self.assertEqual(cycle(self.db, self.api, True, 90000), {})
        self.assertFalse(self.db.execute('SELECT * FROM jobs').fetchall())

    def test_queue_identity_runtime_and_late_cancel(self):
        self.api.queue = [{'seriesId': 8}]
        cycle(self.db, self.api, True, 1)
        self.api.queue.clear()
        self.api.series['runtime'] = 0
        self.assertIn('runtime', cycle(self.db, self.api, True, 2000)['tv:123'])
        self.api.series['runtime'] = 40
        self.api.series['tvdbId'] = 83
        cycle(self.db, self.api, True, 4000)
        self.api.series['tvdbId'] = 77
        self.api.cancel = True
        cycle(self.db, self.api, True, 6000)
        self.assertFalse(self.api.posts)

    def test_feed_alias_ticket_and_revocation(self):
        cycle(self.db, self.api)
        data, _ = self.adapter.route(self.query)
        items = xml.fromstring(data).findall('channel/item')
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].findtext('title'), 'Space.S01E01.GROUP')
        self.assertEqual(items[0].findtext('category'), '5040')
        self.assertNotIn(b'9696', data)
        self.assertEqual(self.api.queries[1]['q'], '宇宙')
        self.assertEqual(self.api.queries[1]['ep'], '1')
        path = urlsplit(items[0].findtext('link')).path
        self.assertEqual(self.adapter.route(path)[0], b'd4:infodee')
        self.api.factor = '1'
        with self.assertRaises(ValueError):
            self.adapter.route(path)
        self.api.factor = '0'
        self.api.enabled = False
        with self.assertRaises(ValueError):
            self.adapter.route(path)

    def test_auth_scope_and_unsafe_links(self):
        with self.assertRaises(PermissionError):
            self.adapter.route(self.query.replace('synthetic', 'wrong'))
        cycle(self.db, self.api)
        self.adapter.route(self.query.replace('77', '99'))
        self.assertEqual(len(self.api.queries), 1)
        self.api.link = 'http://example.invalid/17/download?link=abcdefghijklmnop'
        self.assertNotIn(b'<item>', self.adapter.route(self.query)[0])

    def test_recovery_preserves_edits(self):
        for profile in (9, 15):
            self.api.movie.update(qualityProfileId=profile, title='User edit')
            saved = dict(id=7, tmdbId=123, original=4, temporary=9, origin=self.api.config['radarr']['url'])
            self.db.execute('INSERT INTO restore VALUES(1,?)', (json.dumps(saved),))
            recover(self.db, self.api)
            self.assertEqual(self.api.movie['qualityProfileId'], 4 if profile == 9 else 15)
            self.assertEqual(self.api.movie['title'], 'User edit')

    def test_fallback(self):
        options = self.api.config['fallback']
        options.update(enabled=True, movies=[123])
        self.api.rows[0].update(type='movie', seasons=[], media=dict(tmdbId=123, serviceId=0, externalServiceId=7))
        for now in (1, 86401):
            cycle(self.db, self.api, True, now)
        self.assertEqual(len(self.api.posts), 2)
        self.assertEqual(self.api.profiles, [9, 4])
        self.assertEqual(self.api.movie['qualityProfileId'], 4)
        self.assertTrue(eligible(self.api, self.api.movie, options))
        self.api.reasons.append('Blocked')
        self.assertFalse(eligible(self.api, self.api.movie, options))

    def test_fallback_timeout_before_dispatch(self):
        self.api.config['fallback'].update(enabled=True, movies=[123])
        self.api.rows[0].update(type='movie', seasons=[], media=dict(tmdbId=123, serviceId=0, externalServiceId=7))
        cycle(self.db, self.api, True, 1)
        with patch('restore.time.monotonic', side_effect=[0, 35]):
            cycle(self.db, self.api, True, 86401)
        self.assertEqual(self.api.profiles, [9, 4])
        self.assertEqual(len(self.api.posts), 1)
        self.assertIsNone(self.db.execute('SELECT * FROM restore').fetchone())

    def test_restart_preserves_due(self):
        with tempfile.TemporaryDirectory() as temp:
            for now in (1, 7200, 86401):
                db = database(Path(temp) / 'jobs.db')
                try:
                    cycle(db, self.api, True, now)
                finally:
                    db.close()
        self.assertEqual(len(self.api.posts), 2)

    def test_manual_feed_never_queried(self):
        self.api.config['adapter']['feeds']['17']['automatic'] = False
        with self.assertRaises(ValueError):
            self.adapter.route(self.query)
        self.assertFalse(self.api.queries)

    def test_bounded_expansion_on_english_hit_not_unrequested_season(self):
        cycle(self.db, self.api)
        original = self.api.raw
        def response(service, path, params):
            data = original(service, path, params)
            if params.get('q') == 'Kosmos':
                return data.replace(b'Space.', b'Kosmos.').replace(b'>42<', b'>43<')
            return data
        self.api.raw = response
        data, _ = self.adapter.route(self.query + '&q=Space')
        self.assertEqual([x.text for x in xml.fromstring(data).findall('channel/item/title')],
                         ['Space.S01E01.GROUP', 'Kosmos.S01E01.GROUP'])
        self.assertEqual([q['q'] for q in self.api.queries], ['Space', '宇宙', 'Kosmos'])
        self.adapter.route(self.query.replace('season=1', 'season=2'))
        self.assertEqual(len(self.api.queries), 4)
        self.adapter.route(self.query + '&q=Space&limit=1')
        self.assertEqual(len(self.api.queries), 5)

    def test_expansion_exact_missing_episode_and_live_approval(self):
        cycle(self.db, self.api)
        for ep in (2, 4, 99):
            self.adapter.route(self.query.replace('ep=1', f'ep={ep}'))
        self.api.cancel = True
        self.adapter.route(self.query)
        self.assertEqual(len(self.api.queries), 4)

    def test_cancel_revokes_expanded_ticket(self):
        cycle(self.db, self.api)
        data, _ = self.adapter.route(self.query)
        path = urlsplit(xml.fromstring(data).findtext('channel/item/link')).path
        self.api.cancel = True
        with self.assertRaises(ValueError):
            self.adapter.route(path)

    def test_ambiguous_scope_never_dispatches(self):
        del self.api.rows[0]['seasons'][0]['status']
        cycle(self.db, self.api, True, 1)
        self.api.rows[0]['seasons'][0]['status'] = 2
        self.api.queue = [{'seriesId': '8'}]
        cycle(self.db, self.api, True, 2000)
        self.api.queue.clear()
        self.api.episodes[0]['episodeFile'] = {'id': 1}
        cycle(self.db, self.api, True, 4000)
        self.assertFalse(self.api.posts)

    def test_large_scope_rotates(self):
        self.api.episodes = [dict(self.api.episodes[0], id=i, episodeNumber=i) for i in range(1, 105)]
        for now in (1, 86401):
            cycle(self.db, self.api, True, now)
        self.assertEqual(self.api.posts[-1]['episodeIds'], [101, 102, 103, 104])

    def test_fallback_requires_known_filtered_path_and_rss_off(self):
        options = self.api.config['fallback']
        options.update(enabled=True, movies=[123])
        idx = self.api.indexers[0]
        del idx['enableRss']
        self.assertFalse(eligible(self.api, self.api.movie, options))
        idx['enableRss'] = False
        idx['fields'][0]['value'] = 'http://example.invalid/17'
        self.assertFalse(eligible(self.api, self.api.movie, options))
        idx['fields'][0]['value'] = 'http://127.0.0.1:8787/17'
        self.api.enabled = False
        self.assertFalse(eligible(self.api, self.api.movie, options))

    def test_no_infohash_bypass_and_reject_malformed_torrent(self):
        original = self.api.raw
        def response(service, path, params):
            if path.endswith('/download'):
                return b'd4:info-not-a-torrente'
            return original(service, path, params).replace(
                b'</item>', b'<torznab:attr name="infohash" value="' + b'A' * 40 + b'"/></item>')
        self.api.raw = response
        data, _ = self.adapter.route(self.query + '&q=Space')
        self.assertNotIn(b'infohash', data)
        path = urlsplit(xml.fromstring(data).findtext('channel/item/link')).path
        with self.assertRaises(ValueError):
            self.adapter.route(path)

    def test_reject_unsafe_adapter_origin(self):
        self.api.config['adapter']['url'] = 'https://example.invalid'
        with self.assertRaises(ValueError):
            Adapter(self.db, self.api)

    def test_alias_rejects_conflicting_external_id(self):
        cycle(self.db, self.api)
        original = self.api.raw
        def response(*args):
            return original(*args).replace(b'</item>', b'<torznab:attr name="tmdbid" value="999"/></item>')
        self.api.raw = response
        self.assertNotIn(b'<item>', self.adapter.route(self.query)[0])

    def test_invalid_input_does_not_block_feed(self):
        with self.assertRaises(ValueError):
            self.adapter.route(self.query + '&ep2=1')
        self.assertIn(b'<caps>', self.adapter.route('/17/api?apikey=synthetic&t=caps')[0])

    def test_stale_metadata_rechecked_early(self):
        self.api.series['tvdbId'] = 99
        cycle(self.db, self.api, True, 1)
        cycle(self.db, self.api, True, 302)
        self.assertEqual(self.api.metadata, 8)

    def test_newly_approved_season_does_not_wait_a_week(self):
        cycle(self.db, self.api, True, 1)
        self.api.rows[0]['seasons'] = [{'seasonNumber': 2, 'status': 2}]
        self.api.series['seasons'].append({'seasonNumber': 2, 'monitored': True})
        cycle(self.db, self.api, True, 2)
        self.assertEqual(self.api.posts[-1]['episodeIds'], [3])

    def test_non_scope_edits_do_not_reset_retry(self):
        cycle(self.db, self.api, True, 1)
        self.api.rows[0]['seasons'][0]['updatedAt'] = 'later'
        cycle(self.db, self.api, True, 2)
        self.assertEqual(len(self.api.posts), 1)

    def test_ambiguous_command_outcome_is_not_replayed(self):
        original = self.api.__call__
        def dispatch(_, *args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get('method') == 'POST':
                raise TimeoutError
            return result
        with patch.object(Synthetic, '__call__', dispatch):
            cycle(self.db, self.api, True, 1)
        cycle(self.db, self.api, True, 1000)
        self.assertEqual(len(self.api.posts), 1)

    def test_ambiguous_profile_write_recovers(self):
        self.api.config['fallback'].update(enabled=True, movies=[123])
        self.api.rows[0].update(type='movie', seasons=[], media=dict(tmdbId=123, serviceId=0, externalServiceId=7))
        cycle(self.db, self.api, True, 1)
        original = self.api.__call__
        def dispatch(_, *args, **kwargs):
            result = original(*args, **kwargs)
            if kwargs.get('method') == 'PUT' and len(self.api.profiles) == 1:
                raise TimeoutError
            return result
        with patch.object(Synthetic, '__call__', dispatch):
            cycle(self.db, self.api, True, 86401)
        self.assertEqual(self.api.profiles, [9, 4])
        self.assertEqual(len(self.api.posts), 1)
        self.assertIsNone(self.db.execute('SELECT * FROM restore').fetchone())

    def test_varying_promotion_for_same_guid_blocks_retrieval(self):
        data, _ = self.adapter.route(self.query + '&q=Space')
        path = urlsplit(xml.fromstring(data).findtext('channel/item/link')).path
        original = self.api.raw
        def response(*args):
            return original(*args).replace(b'value="0"', b'value="1"', 1)
        self.api.raw = response
        with self.assertRaises(ValueError):
            self.adapter.route(path)

    def test_status(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'status.json'
            publish(path, cycle(self.db, self.api))
            self.assertEqual(list(json.loads(path.read_text())), ['tv:123'])
