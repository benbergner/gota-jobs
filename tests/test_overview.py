"""overview.py: the map data's indexes read as they're published (SWITZERLAND.md 10)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
import overview  # noqa: E402


class OverviewTest(unittest.TestCase):
    def test_composed_index(self):
        # the routes' index composed per country group (COUNTRIES.md: CH + LI before DE + AT): every build's
        # routes near a place, not a KeyError (the job's first run after the composed index stopped on it)
        self.assertEqual(overview.index_builds({'builds': [{'build': 'b2', 'countries': ['CH', 'LI']}, {'build': 'b1', 'countries': ['DE', 'AT']}]}), ['b2', 'b1'])
        self.assertEqual(overview.index_builds({'build': 'b1', 'format': 2}), ['b1'])

    def test_game_countries(self):
        # every country the game is built for (src/country.ts PLAYED), not DE and AT alone: Switzerland's overviews
        # had no kinds and no town card's facts
        self.assertEqual(set(overview.GAME_COUNTRIES), {'DE', 'AT', 'CH', 'LI'})


if __name__ == '__main__':
    unittest.main()
