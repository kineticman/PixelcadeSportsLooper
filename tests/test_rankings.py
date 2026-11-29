import unittest
from unittest.mock import Mock, patch

from app import looper, web


def _ranking(name, teams):
    return {
        'name': name,
        'ranks': [
            {
                'current': index,
                'team': {'abbreviation': abbreviation},
            }
            for index, abbreviation in enumerate(teams, 1)
        ],
    }


class Top25RankingTests(unittest.TestCase):
    def test_football_prefers_playoff_rankings(self):
        payload = {
            'rankings': [
                _ranking('AP Top 25', ['AP1', 'AP2']),
                _ranking('Playoff Committee Rankings', ['CFP1', 'CFP2']),
            ],
        }

        name, teams = web._top25_from_rankings(
            payload,
            ('Playoff Committee Rankings', 'AP Top 25'),
        )

        self.assertEqual(name, 'Playoff Committee Rankings')
        self.assertEqual(teams, ['CFP1', 'CFP2'])

    def test_duplicate_abbreviations_are_removed(self):
        payload = {'rankings': [_ranking('AP Top 25', ['DUKE', 'DUKE', '', 'UNC'])]}

        _, teams = web._top25_from_rankings(payload, ('AP Top 25',))

        self.assertEqual(teams, ['DUKE', 'UNC'])

    @patch.object(web.http_requests, 'get')
    def test_endpoint_returns_comma_separated_teams(self, mock_get):
        response = Mock()
        response.json.return_value = {
            'rankings': [_ranking('AP Top 25', ['UGA', 'OSU', 'ND'])],
        }
        mock_get.return_value = response

        result = web.app.test_client().get(
            '/api/rankings/top25/college-football',
        )

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json(), {
            'ok': True,
            'league': 'college-football',
            'ranking': 'AP Top 25',
            'team_count': 3,
            'teams': 'UGA,OSU,ND',
        })

    def test_unsupported_league_is_rejected_without_network(self):
        result = web.app.test_client().get('/api/rankings/top25/nfl')

        self.assertEqual(result.status_code, 404)
        self.assertFalse(result.get_json()['ok'])


class DailyTop25FilterTests(unittest.TestCase):
    def setUp(self):
        looper._top25_daily_cache.clear()
        looper._top25_daily_cache_date.clear()

    @patch.object(looper.web_api, 'fetch_top25')
    def test_auto_mode_uses_rankings_and_refreshes_once_per_day(self, mock_fetch):
        mock_fetch.return_value = ('AP Top 25', ['DUKE', 'UNC'])
        league_cfg = {'teams': 'OLD', 'top25_auto': True}

        first = looper._league_filter_teams('mens-college-basketball', league_cfg, True)
        second = looper._league_filter_teams('mens-college-basketball', league_cfg, True)

        self.assertEqual(first, ['DUKE', 'UNC'])
        self.assertEqual(second, ['DUKE', 'UNC'])
        mock_fetch.assert_called_once_with('mens-college-basketball')

    @patch.object(looper.web_api, 'fetch_top25')
    def test_manual_mode_does_not_fetch_rankings(self, mock_fetch):
        league_cfg = {'teams': 'OSU,MICH', 'top25_auto': False}

        teams = looper._league_filter_teams('college-football', league_cfg, True)

        self.assertEqual(teams, ['OSU', 'MICH'])
        mock_fetch.assert_not_called()

    @patch.object(looper.web_api, 'fetch_top25', side_effect=RuntimeError('offline'))
    def test_auto_mode_falls_back_to_saved_manual_list(self, _mock_fetch):
        league_cfg = {'teams': 'OSU,MICH', 'top25_auto': True}

        teams = looper._league_filter_teams('college-football', league_cfg, True)

        self.assertEqual(teams, ['OSU', 'MICH'])


class ActiveFilterTeamTests(unittest.TestCase):
    def test_only_ranked_teams_playing_today_are_sent_to_pixelcade(self):
        games = [
            {
                'competitions': [{'competitors': [
                    {'team': {'abbreviation': 'MEM'}},
                    {'team': {'abbreviation': 'DAY'}},
                ]}],
            },
            {
                'competitions': [{'competitors': [
                    {'team': {'abbreviation': 'QUC'}},
                    {'team': {'abbreviation': 'HOU'}},
                ]}],
            },
        ]

        filtered, active = looper._filter_games_by_teams(
            games,
            ['HOU', 'UVA', 'MEM', 'TTU'],
        )

        self.assertEqual(filtered, games)
        self.assertEqual(active, ['MEM', 'HOU'])


if __name__ == '__main__':
    unittest.main()
