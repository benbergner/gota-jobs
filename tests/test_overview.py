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

    def test_match_towns(self):
        def p(n, lat, **more):
            return {'n': n, 'cc': 'CH' if n.startswith(('Zürich', 'Dübendorf', 'Kilchberg')) else 'DE', 'lat': lat, 'lon': 7.0, **more}

        def t(q, n, lat):
            return {'q': q, 'n': n, 'lat': lat, 'lon': 7.0}

        up = {'s': 'koeln', 'n': 'Köln'}
        ps = {'koeln': p('Köln', 50.94), 'koeln-ehrenfeld': p('Köln-Ehrenfeld', 50.95, p='Köln', up=up), 'koeln-nirgends': p('Köln-Nirgends', 50.94, p='Köln', up=up),
              'kreis-1': p('Zürich (Kreis 1)', 47.37), 'zuerich': p('Zürich', 47.38), 'city': p('Zürich (Kreis 1) / City', 47.37), 'aesch': p('Dübendorf / Aesch', 47.40),
              'tulln': p('Tulln', 48.33), 'werder': p('Werder (Havel)', 52.38), 'nord': p('Klötze Nord', 52.63, p='Klötze'), 'kloetze': p('Klötze', 52.62),
              'muelheim': p('Mülheim (Ruhr)', 51.43, pop=173050, p='Mülheim an der Ruhr'),
              'ottobrunn': p('Ottobrunn bei München', 48.06, p='Ottobrunn'), 'ellrich': p('Ellrich / Thüringen', 51.58), 'kilchberg': p('Kilchberg ZH', 47.32, pop=6511),
              'kern': p('Kilchberg / Kilchberg (Dorfkern)', 47.32, pop=2244), 'moerfelden': p('Mörfelden', 49.99), 'mw': p('Mörfelden-Walldorf', 49.99, pop=32753)}
        towns = [t('Q365', 'Köln', 50.94), t('Q1', 'Ehrenfeld', 50.951), t('Q72', 'Zürich', 47.37), t('Q2', 'Dübendorf', 47.40), t('Q3', 'Tulln an der Donau', 48.33),
                 t('Q4', 'Werder (Havel)', 52.38), t('Q5', 'Klötze', 52.62), t('Q6', 'Mülheim an der Ruhr', 51.43),
                 t('Q7', 'Ottobrunn', 48.06), t('Q8', 'Ellrich', 51.58), t('Q9', 'Kilchberg', 47.32), t('Q10', 'Mörfelden', 49.99)]
        # a district its own article or none, never its town's; each article one place's
        got, missed = overview.match_towns(sorted(ps), ps, towns)
        self.assertEqual(got, {'koeln': 'Q365', 'koeln-ehrenfeld': 'Q1', 'zuerich': 'Q72', 'tulln': 'Q3', 'werder': 'Q4', 'kloetze': 'Q5', 'muelheim': 'Q6',
                               'ottobrunn': 'Q7', 'ellrich': 'Q8', 'kilchberg': 'Q9', 'moerfelden': 'Q10'})
        self.assertEqual(missed['mw'], 'Q10')
        # GeoNames' link of Homburg's Einöd is Homburg's: not of its name
        self.assertFalse(overview.of_name('Einöd', {'de': 'Homburg'}))
        self.assertTrue(overview.of_name('Hallstatt', {'de': 'Hallstatt', 'fr': 'Hallstatt'}))

    def test_give_back(self):
        # OSM has the town's item on its village; the town's name is the article's
        def p(n, pop=0, lat=49.3):
            return {'n': n, 'cc': 'DE', 'lat': lat, 'lon': 7.3, 'pop': pop}

        ps = {'einoed': p('Einöd'), 'homburg': p('Homburg', 44607), 'homburg-fern': p('Homburg', 90000, 52), 'moerfelden': p('Mörfelden'), 'mw': p('Mörfelden-Walldorf', 32753)}
        item = {'einoed': 'Q1', 'moerfelden': 'Q2'}
        self.assertEqual(overview.give_back(item, ps, {'Q1': {'de': 'Homburg'}, 'Q2': {'de': 'Mörfelden'}}), ['homburg'])
        self.assertEqual(item, {'homburg': 'Q1', 'moerfelden': 'Q2'})

    def test_rainy_day(self):
        # what to do today (SEO.md 8.1): only what surely has a roof, near, with its hours
        def s(n, kind, lat=50.95, **tags):
            return {'id': n, 'name': n, 'kind': kind, 'score': 3, 'lat': lat, 'lon': 7.0, 'tags': tags}

        roof = [s('Stadtmuseum', 'museum', opening_hours='Tu-Su 10:00-18:00'), s('Claudius Therme', 'bath'), s('Hallenbad Nord', 'bath'), s('Freizeitbad Süd', 'bath', opening_hours='Mo-Su 10:00-22:00'), s('Sea Life', 'zoo'), s('Attahöhle', 'cave', opening_hours='10:00-16:00')]
        open_air = [s('LVR-Freilichtmuseum Lindlar', 'museum'), s('Freibad', 'bath'), s('Naturbad Therme', 'bath'), s('Korber Bädle', 'bath'), s('Erlebnisbad Dorfhain', 'bath'), s('Freizeitbad West', 'bath', opening_hours='May-Sep 10:00-20:00'), s('Freiland-Aquarium Stein', 'zoo'), s('Zoo Köln', 'zoo'), s('Villa Leopoldo Hotel & SPA', 'bath'), s('Geißenklösterle', 'cave'), s('Burg', 'castle')]
        self.assertEqual([x['name'] for x in roof + open_air if overview.under_roof(x)], [x['name'] for x in roof])
        places = {'koeln': {'n': 'Köln', 'lat': 50.94, 'lon': 7.0}}
        far = s('Fernes Museum', 'museum', lat=51.4)
        got = overview.day_trips(['koeln'], places, roof + [far], overview.TODAY_KM, 6, overview.RAIN_PER_KIND, True)['koeln']
        self.assertEqual({r['n'] for r in got}, {x['name'] for x in roof if x['name'] != 'Freizeitbad Süd'}, 'two baths at most')
        # a town's own first, however famous the city's next to it; no "Museum · Museum"
        own = [s('Mühlenmuseum', 'museum', lat=50.945), s('Museum', 'museum', lat=50.941)]
        city = [{**s(n, 'museum', lat=51.0), 'score': 9} for n in ('Museum A', 'Museum B')]
        got2 = overview.day_trips(['koeln'], places, own + city, overview.TODAY_KM, 6, overview.RAIN_PER_KIND, True)['koeln']
        self.assertEqual([(r['n'], r['i']) for r in got2], [(n, n) for n in ('Mühlenmuseum', 'Museum A', 'Museum B')])
        for h, closed in (('off', True), ('Mo-Su off', True), ('closed "Sanierung"', True), ('Mo off', False), ('Mo off; Tu-Su 10:00-18:00', False)):
            self.assertEqual(bool(overview.CLOSED.match(h)), closed, h)
        self.assertEqual(next(r for r in got if r['n'] == 'Stadtmuseum')['h'], 'Tu-Su 10:00-18:00')

    def test_part_name(self):
        for name, town, want in (('Köln-Ehrenfeld', 'Köln', 'Ehrenfeld'), ('Zürich (Kreis 11) / Oerlikon', 'Zürich', 'Oerlikon'), ('Zürich (Kreis 11)', 'Zürich', 'Kreis 11'),
                                 ('Sennhof (Winterthur)', 'Winterthur', 'Sennhof'), ('Seen (Kreis 3)', 'Winterthur', 'Seen (Kreis 3)'), ('Kölner Berg', 'Köln', 'Kölner Berg'), ('Frankfurt-Gallus', 'Frankfurt am Main', 'Gallus'), ('Eil', '', 'Eil')):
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
