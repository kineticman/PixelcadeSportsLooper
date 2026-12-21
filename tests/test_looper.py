import json
import os
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from app import looper, web


def _game(*abbreviations):
    return {'competitions': [{'competitors': [
        {'team': {'abbreviation': abbr}} for abbr in abbreviations
    ]}]}


class FilterGamesTests(unittest.TestCase):
    def test_keeps_only_games_with_selected_teams(self):
        games = [_game('NYR', 'BOS'), _game('TOR', 'MTL'), _game('BOS', 'NJD')]

        filtered, active = looper._filter_games_by_teams(games, ['BOS', 'TOR'])

        self.assertEqual(filtered, [games[0], games[1], games[2]])
        self.assertEqual(active, ['BOS', 'TOR'])

    def test_no_match_returns_nothing(self):
        filtered, active = looper._filter_games_by_teams([_game('NYR', 'BOS')], ['LAK'])

        self.assertEqual((filtered, active), ([], []))

    def test_tolerates_missing_competitions(self):
        filtered, active = looper._filter_games_by_teams([{}, {'competitions': []}], ['BOS'])

        self.assertEqual((filtered, active), ([], []))


class DurationFallbackTests(unittest.TestCase):
    def test_minimum_display_seconds_is_clamped_and_tolerates_junk(self):
        mds = looper._minimum_display_seconds
        self.assertEqual(mds({'pixelcade': {'minimum_display_seconds': 500}}), 120)
        self.assertEqual(mds({'pixelcade': {'minimum_display_seconds': -3}}), 0)
        self.assertEqual(mds({'pixelcade': {'minimum_display_seconds': 'abc'}}), 12)
        self.assertEqual(mds({}), 12)


class GameCacheTests(unittest.TestCase):
    def setUp(self):
        looper.game_cache = {}
        looper.cache_expiry = datetime.min
        looper._game_cache_date = None
        self.cfg = {'sports': {'leagues': {'nhl': {'enabled': True}, 'nfl': {'enabled': False}}}}

    def test_cache_is_reused_within_the_same_day(self):
        with patch.object(looper, '_fetch_espn_games', return_value=['g']) as fetch:
            looper._update_game_cache(self.cfg, '20261201')
            looper._update_game_cache(self.cfg, '20261201')

        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(looper.game_cache, {'nhl': ['g']})

    def test_cache_refreshes_when_expired(self):
        with patch.object(looper, '_fetch_espn_games', return_value=['g']) as fetch:
            looper._update_game_cache(self.cfg, '20261201')
            looper.cache_expiry = datetime.now() - timedelta(seconds=1)
            looper._update_game_cache(self.cfg, '20261201')

        self.assertEqual(fetch.call_count, 2)

    def test_cache_refreshes_when_the_date_rolls_over(self):
        with patch.object(looper, '_fetch_espn_games', return_value=['g']) as fetch:
            looper._update_game_cache(self.cfg, '20261201')
            looper._update_game_cache(self.cfg, '20261202')

        self.assertEqual(fetch.call_count, 2)

    def test_failed_fetch_after_rollover_does_not_serve_yesterday(self):
        looper.game_cache = {'nhl': ['yesterday']}
        looper._game_cache_date = '20261201'
        looper.cache_expiry = datetime.now() + timedelta(minutes=10)

        with patch.object(looper.requests, 'get', side_effect=looper.requests.ConnectionError('down')):
            looper._update_game_cache(self.cfg, '20261202')

        self.assertEqual(looper.game_cache, {'nhl': []})


class ConfigValidationTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            'pixelcade': {'url': 'http://localhost:8080'},
            'order': {'sequence': ['clock', 'sports']},
            'clock': {'enabled': True},
        }

    def test_valid_config_passes(self):
        self.assertIsNone(web.validate_config(self.cfg))

    def test_rejects_bad_shapes(self):
        cases = [
            [],
            {},
            {**self.cfg, 'pixelcade': {'url': 'file:///etc/passwd'}},
            {**self.cfg, 'pixelcade': {'url': ''}},
            {**self.cfg, 'clock': 5},
            {**self.cfg, 'order': {'sequence': [1, 2]}},
            {**self.cfg, 'order': {'sequence': 'clock'}},
        ]
        for case in cases:
            with self.subTest(case=case):
                self.assertIsNotNone(web.validate_config(case))


class ConfigSaveTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, 'config.json')
        self.cfg = {'pixelcade': {'url': 'http://localhost:8080'}, 'clock': {'enabled': True}}
        with open(self.path, 'w') as f:
            json.dump(self.cfg, f)
        patcher = patch.object(web, 'CONFIG_PATH', self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        web.init(threading.Lock(), {}, threading.Lock())
        self.client = web.app.test_client()

    def test_valid_save_is_written_and_leaves_no_temp_files(self):
        new = {**self.cfg, 'clock': {'enabled': False}}

        result = self.client.post('/api/config', json=new)

        self.assertEqual(result.status_code, 200)
        with open(self.path) as f:
            self.assertEqual(json.load(f), new)
        self.assertEqual(os.listdir(self.dir.name), ['config.json'])

    def test_invalid_save_leaves_existing_config_untouched(self):
        result = self.client.post('/api/config', json={'pixelcade': {'url': 'nope'}})

        self.assertEqual(result.status_code, 400)
        with open(self.path) as f:
            self.assertEqual(json.load(f), self.cfg)

    def test_command_endpoints_ignore_client_supplied_host(self):
        with patch.object(web.http_requests, 'get') as get:
            get.return_value.ok = True
            get.return_value.status_code = 200
            get.return_value.text = 'ok'
            self.client.post('/api/pixelcade-command', json={'url': 'http://evil', 'path': '/x'})

        self.assertTrue(get.call_args[0][0].startswith('http://localhost:8080/'))


class OfflineHealthCheckTests(unittest.TestCase):
    def setUp(self):
        self.cfg = {'pixelcade': {'url': 'http://pixelcade:8080', 'health_check_interval': 30,
                                  'startup_grace_period': 0}}
        self.stop = threading.Event()
        looper.status['pixelcade_recovery_hold_until'] = 0
        patcher = patch.object(looper.requests, 'get',
                               side_effect=looper.requests.ConnectionError('down'))
        self.get = patcher.start()
        self.addCleanup(patcher.stop)
        sleeper = patch.object(looper, '_sleep', return_value=False)
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)
        nap = patch('tenacity.nap.time.sleep')
        nap.start()
        self.addCleanup(nap.stop)

    def test_known_offline_makes_one_attempt_then_waits_the_interval(self):
        looper.status['pixelcade_healthy'] = False

        looper.display_module('clock', self.cfg, '20261201', self.stop)

        self.assertEqual(self.get.call_count, 1)
        self.sleep.assert_called_once_with(30, self.stop)
        self.assertFalse(looper.status['pixelcade_healthy'])

    def test_recently_healthy_still_retries_before_giving_up(self):
        looper.status['pixelcade_healthy'] = True

        looper.display_module('clock', self.cfg, '20261201', self.stop)

        self.assertEqual(self.get.call_count, 3)
        self.assertFalse(looper.status['pixelcade_healthy'])

    def test_recovery_hold_paces_the_loop(self):
        looper.status['pixelcade_recovery_hold_until'] = __import__('time').time() + 90

        looper.display_module('clock', self.cfg, '20261201', self.stop)

        self.get.assert_not_called()
        self.assertEqual(self.sleep.call_args[0][0], 30)


if __name__ == '__main__':
    unittest.main()


class EspnScoreboardUrlTests(unittest.TestCase):
    def test_uses_default_scoreboard_to_match_pixelweb(self):
        with patch.object(looper.requests, 'get') as get:
            get.return_value.json.return_value = {'events': [{}]}
            games = looper._fetch_espn_games('nfl', '20261221')

        self.assertEqual(games, [{}])
        url = get.call_args.args[0]
        self.assertTrue(url.endswith('/football/nfl/scoreboard'))
        self.assertNotIn('dates', url)
        self.assertNotIn('dates', get.call_args.kwargs.get('params') or {})


class EspnCurrentGamesTests(unittest.TestCase):
    def _event(self, local_day_offset):
        day = datetime(2026, 12, 21, 12, 0).astimezone() + timedelta(days=local_day_offset)
        return {'date': day.isoformat()}

    def test_keeps_games_within_a_day_of_today(self):
        for offset in (-1, 0, 1):
            self.assertTrue(looper._event_is_near(self._event(offset), '20261221'))

    def test_drops_distant_off_season_slate(self):
        self.assertFalse(looper._event_is_near({'date': '2027-02-19T18:05Z'}, '20261221'))
        self.assertFalse(looper._event_is_near(self._event(-2), '20261221'))

    def test_keeps_events_it_cannot_date(self):
        self.assertTrue(looper._event_is_near({}, '20261221'))
        self.assertTrue(looper._event_is_near({'date': 'soon'}, '20261221'))

    def test_fetch_filters_default_scoreboard(self):
        events = [self._event(0), {'date': '2027-02-19T18:05Z'}]
        with patch.object(looper.requests, 'get') as get:
            get.return_value.json.return_value = {'events': events}
            games = looper._fetch_espn_games('mlb', '20261221')

        self.assertEqual(games, [events[0]])
