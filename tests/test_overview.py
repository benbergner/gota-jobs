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

    def test_part_name(self):
        for name, town, want in (('Köln-Ehrenfeld', 'Köln', 'Ehrenfeld'), ('Zürich (Kreis 11) / Oerlikon', 'Zürich', 'Oerlikon'), ('Zürich (Kreis 11)', 'Zürich', 'Kreis 11'),
                                 ('Sennhof (Winterthur)', 'Winterthur', 'Sennhof'), ('Seen (Kreis 3)', 'Winterthur', 'Seen (Kreis 3)'), ('Kölner Berg', 'Köln', 'Kölner Berg')):
            self.assertEqual(overview.part_name(name, town), want)

    def test_town_parts(self):
        up = {'s': 'koeln', 'n': 'Köln', 'cc': 'DE'}

        def p(n, lat, pop=0, **more):
            return {'n': n, 'cc': 'DE', 'lat': lat, 'lon': 7.0, 'pop': pop, 'f': 'PPL', 'x': 'de', **more}

        ps = {'koeln': p('Köln', 50.94, 1000000), 'huerth': p('Hürth', 50.80, 60000), 'weiler': p('Weiler', 50.81, 40), 'koeln-ehrenfeld': p('Köln-Ehrenfeld', 50.95, up=up), 'eil': p('Eil', 50.89, 8849, up=up),
              'ehrenfeld-2': p('Ehrenfeld', 50.951, up=up), 'deutz': p('Deutz', 50.93, 15000, up=up)}
        slugs = sorted(ps)
        parts, every = overview.town_parts(slugs, ps, {'koeln-ehrenfeld': 90, 'deutz': 40, 'eil': 5})
        # the liveliest first (Ehrenfeld has no population), GeoNames' second Ehrenfeld left out
        self.assertEqual([(r['s'], r['n']) for r in parts['koeln']], [('koeln-ehrenfeld', 'Ehrenfeld'), ('deutz', 'Deutz'), ('eil', 'Eil')])
        self.assertEqual(every, ['koeln-ehrenfeld', 'deutz', 'eil'])
        # a district's neighbours, the nearest first, not itself
        self.assertEqual([r['s'] for r in parts['eil']], ['deutz', 'koeln-ehrenfeld'])
        self.assertNotIn('huerth', parts)
        # a town's own districts aren't towns nearby (Eil was Köln's), nor a district's; no hamlets for one without a population
        near = overview.near_towns(slugs, ps)
        self.assertEqual([r['s'] for r in near['koeln']], ['huerth'])
        self.assertEqual([r['s'] for r in near['eil']], ['huerth'])
        self.assertEqual([r['s'] for r in near['koeln-ehrenfeld']], ['huerth'])
        # kinds pages of a district without a population
        lists = overview.kind_lists({'koeln-ehrenfeld': {'kinds': [['leisure/playground', 9], ['tourism/zoo', 1]]}}, ps)
        self.assertEqual(lists['de'], ['koeln-ehrenfeld\tde\tleisure/playground'])


if __name__ == '__main__':
    unittest.main()
