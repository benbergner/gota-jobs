"""jobs/places.py's region pages (SEO.md 4): districts' kind words and names, the states' short names, which
regions are one town (no page). Run by npm test (tests/run.mjs, `jobs`)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import places  # noqa: E402


def adm(gid, name, code, cc, a1, a2='', a3='', pop=0):
    """a GeoNames row of an administrative division (the columns places.py reads)"""
    r = [''] * 19
    r[0], r[1], r[4], r[5], r[7], r[8], r[10], r[11], r[12], r[14], r[17] = gid, name, '52.0', '13.0', code, cc, a1, a2, a3, str(pop), 'Europe/Berlin'
    return r


def place(slug, n, pop, cc, a1, kd, f='PPL'):
    return {'slug': slug, 'n': n, 'en': None, 'pop': pop, 'f': f, 'cc': cc, 'ka1': f'{cc}.{a1}', 'kd': kd}


class DistrictNames(unittest.TestCase):
    def test_kind_words(self):
        cases = {
            ('DE', 'Landkreis Potsdam-Mittelmark'): ('landkreis', 'Landkreis', 'Potsdam-Mittelmark'),
            ('DE', 'Kreis Herford'): ('kreis', 'Kreis', 'Herford'),
            ('DE', 'Erzgebirgskreis'): ('', '', 'Erzgebirgskreis'),
            ('DE', 'Alb-Donau-Kreis'): ('', '', 'Alb-Donau-Kreis'),
            ('DE', 'Börde'): ('landkreis', 'Landkreis', 'Börde'),
            ('DE', 'Kreisfreie Stadt Bielefeld'): ('stadt', '', 'Bielefeld'),
            ('DE', 'Städteregion Aachen'): ('staedteregion', 'Städteregion', 'Aachen'),
            ('AT', 'Politischer Bezirk Zell am See'): ('bezirk', 'Bezirk', 'Zell am See'),
            ('AT', 'Graz Stadt'): ('stadt', '', 'Graz'),
            ('AT', 'Eisenstadt-Umgebung'): ('bezirk', 'Bezirk', 'Eisenstadt-Umgebung'),
            ('CH', 'Lausanne District'): ('bezirk', 'Bezirk', 'Lausanne'),
            ('CH', 'Wil Electoral District'): ('wahlkreis', 'Wahlkreis', 'Wil'),
        }
        for (cc, name), want in cases.items():
            self.assertEqual(places.district_name(cc, [name]), want, name)

    def test_german_name_first(self):
        # the German name with a kind word wins over GeoNames' English one
        self.assertEqual(places.district_name('CH', ['Wahlkreis Willisau', 'Willisau District']), ('wahlkreis', 'Wahlkreis', 'Willisau'))
        # a German name without one: the next that has one
        self.assertEqual(places.district_name('DE', ['Friesland', 'Landkreis Friesland']), ('landkreis', 'Landkreis', 'Friesland'))


class ShortNames(unittest.TestCase):
    def test_suffix_of_the_best(self):
        self.assertEqual(places.short_name('1', {'1': 'Kanton Zürich'}, {'1': 'Zürich'}), 'Zürich')
        # not a dialect's spelling that happens to be shorter
        self.assertEqual(places.short_name('2', {'2': 'Niederösterreich'}, {'2': 'Nideristaraich'}), 'Niederösterreich')
        self.assertIsNone(places.short_name('3', {}, {}))

    def test_fold(self):
        self.assertEqual(places.fold('Baden-Württemberg'), places.fold('Baden-Wurttemberg'))


class Regions(unittest.TestCase):
    def make(self):
        rows = {
            '10': adm('10', 'Brandenburg', 'ADM1', 'DE', '11', pop=2500000),
            '11': adm('11', 'Landkreis Havelland', 'ADM3', 'DE', '11', '00', '12063', pop=160000),
            '12': adm('12', 'Kreisfreie Stadt Potsdam', 'ADM3', 'DE', '11', '00', '12054', pop=180000),
            '13': adm('13', 'Kreis Ohnestadt', 'ADM3', 'DE', '11', '00', '12099', pop=50000),
        }
        ps = [
            place('potsdam', 'Potsdam', 180000, 'DE', '11', 'DE.11.12054'),
            place('falkensee', 'Falkensee', 44000, 'DE', '11', 'DE.11.12063'),
            place('nauen', 'Nauen', 18000, 'DE', '11', 'DE.11.12063'),
            place('ein-teil', 'Ein Teil', 900, 'DE', '11', 'DE.11.12063', f='PPLX'),
            place('ohnestadt-gross', 'Großdorf', 40000, 'DE', '11', 'DE.11.12099'),
        ]
        regions = places.make_regions(rows, {}, ps, {}, {}, {}, {}, {})
        for gid, rg in regions.items():
            rg['s'] = None if rg['city'] else rg['want']
        return regions, ps

    def test_slugs_and_cities(self):
        regions, _ = self.make()
        self.assertEqual(regions['10']['want'], 'bundesland-brandenburg')
        self.assertEqual(regions['11']['want'], 'landkreis-havelland')
        # a kreisfreie Stadt by its name; a district whose biggest town has most of its people by CITY_SHARE
        self.assertTrue(regions['12']['city'])
        self.assertTrue(regions['13']['city'])
        self.assertFalse(regions['11']['city'])

    def test_records_and_links(self):
        regions, ps = self.make()
        places.link_regions(regions, ps)
        by = {p['slug']: p for p in ps}
        self.assertEqual((by['nauen']['r1'], by['nauen']['r2'], by['nauen']['a3']), ('bundesland-brandenburg', 'landkreis-havelland', 'Landkreis Havelland'))
        # a town that is its district: no district page to link
        self.assertNotIn('r2', by['potsdam'])
        state = places.region_record(regions['10'], regions)
        self.assertEqual([k[0] for k in state['kids']], ['landkreis-havelland'])
        self.assertEqual([c[0] for c in state['cities']], ['potsdam', 'ohnestadt-gross'])
        district = places.region_record(regions['11'], regions)
        self.assertEqual(district['up'][0], 'bundesland-brandenburg')
        # (no parts of towns among its towns)
        self.assertEqual([t[0] for t in district['towns']], ['falkensee', 'nauen'])

    def test_country_without_states(self):
        # Liechtenstein (SWITZERLAND.md 8): its GeoNames ADM1 are municipalities; the country is its state page
        rows = {'20': adm('20', 'Principality of Liechtenstein', 'PCLI', 'LI', '00', pop=41000)}
        ps = [place('vaduz', 'Vaduz', 5200, 'LI', '11', places.region_key('LI', '11', '', '')), place('schaan', 'Schaan', 6000, 'LI', '07', None)]
        regions = places.make_regions(rows, {}, sorted(ps, key=lambda p: -p['pop']), {'20': 'Liechtenstein'}, {}, {}, {}, {})
        rg = regions['20']
        self.assertEqual((rg['k'], rg['want'], rg['n']), ('state', 'liechtenstein', 'Liechtenstein'))
        self.assertEqual([p['slug'] for p in rg['places']], ['schaan', 'vaduz'])
        rg['s'] = rg['want']
        places.link_regions(regions, ps)
        self.assertEqual([p.get('r1') for p in ps], ['liechtenstein', 'liechtenstein'])
        self.assertNotIn('r2', ps[0])

    def test_swiss_languages_and_exonyms(self):
        # SWITZERLAND.md 10: BFS' language areas (2 French, 3 Italian; German and Romansh stay German pages)
        csv = 'BfsCode,Name,SPRGEB2020\n6621,Genève,2\n5192,Lugano,3\n261,Zürich,1\n3762,Scuol,4\n'.encode()
        self.assertEqual(places.bfs_langs(csv), {'6621': 'fr', '5192': 'it'})
        self.assertEqual(places.clean_exonym('Monaco di Baviera'), 'Monaco di Baviera')
        self.assertEqual(places.clean_exonym('Francfort (Main)'), 'Francfort')
        self.assertEqual(places.clean_exonym('Distretto di Lugano'), '')
        self.assertEqual(places.clean_exonym('Bozen/Bolzano'), '')
        names = places.best_names_in([['1', '7', 'fr', 'Genève', '1', '', '', ''], ['2', '7', 'it', 'Ginevra', '', '', '', ''], ['3', '7', 'fr', 'Genf', '', '', '', '']], ('fr', 'it'))
        self.assertEqual((names['fr'][0]['7'], names['it'][0]['7']), ('Genève', 'Ginevra'))


class SitemapLangs(unittest.TestCase):
    def test_outside_the_game(self):
        every = 'de en fr it'
        for cc, more, want in (('NG', {}, 'en'), ('FR', {}, 'en fr'), ('IT', {}, 'en it'), ('IT', {'kg': True}, 'de en it'), ('DE', {}, every), ('CH', {'l': 'fr'}, every)):
            self.assertEqual(' '.join(places.sitemap_langs({'cc': cc, 'x': every, **more})), want, cc)
        # a village in its own language, one indexed in none
        self.assertEqual(places.sitemap_langs({'cc': 'FR', 'x': 'fr'}), ['fr'])
        self.assertEqual(places.sitemap_langs({'cc': 'NG', 'x': None}), [])


class SearchRows(unittest.TestCase):
    def test_names_by_language(self):
        p = {'n': 'Berlin', 'en': None, 'de': None, 'fr': None, 'it': 'Berlino', 'l': None, 'p': None, 'a1': 'Berlin', 'f': 'PPLC', 'cc': 'DE', 'pop': 3, 'slug': 'berlin'}
        q = {**p, 'n': 'Werder', 'it': None, 'slug': 'werder'}
        rows = places.search_rows([p, q])
        names = {'n': 'Berlin', 'it': 'Berlino'}
        self.assertEqual(rows['ber'], [['Berlin', 'berlin', 'Berlin', 'DE', 3, '', names], ['Berlino', 'berlin', 'Berlin', 'DE', 3, '', names]])
        self.assertEqual(rows['wer'], [['Werder', 'werder', 'Berlin', 'DE', 3]])


class TownParts(unittest.TestCase):
    def test_municipality(self):
        self.assertEqual(places.municipality('DE', '07', '05315', '05315000'), 'DE.07.05315000')
        # a town's Bezirk is ADM4 in Graz, ADM3 in Vienna (the town itself has neither)
        self.assertEqual(places.municipality('AT', '06', '60101', '5'), places.municipality('AT', '06', '60101', ''))
        self.assertEqual(places.municipality('AT', '09', '910', ''), places.municipality('AT', '09', '', ''))
        self.assertIsNone(places.municipality('CH', 'BE', '', ''))
        self.assertIsNone(places.municipality('FR', '11', '75', '751'))

    def test_link_parts(self):
        def p(slug, pop, km, f='PPL', **more):
            return {'slug': slug, 'n': slug.title(), 'pop': pop, 'f': f, 'cc': 'DE', 'km': km, **more}

        ps = [p('koeln', 1000000, 'k', fr='Cologne'), p('ehrenfeld', 0, 'k', 'PPLX'), p('eil', 8849, 'k'), p('werder', 26000, 'w'), p('glindow', 0, 'w'), p('nirgends', 0, None)]
        self.assertEqual(places.link_parts(ps), 2)
        by = {x['slug']: x.get('up') for x in ps}
        # a district GeoNames calls a town (Eil) too; none in a small town, none without a municipality
        self.assertEqual(by['ehrenfeld'], {'s': 'koeln', 'n': 'Koeln', 'fr': 'Cologne', 'cc': 'DE'})
        self.assertEqual(by['eil'], by['ehrenfeld'])
        self.assertEqual([s for s, u in by.items() if u], ['ehrenfeld', 'eil'])


if __name__ == '__main__':
    unittest.main()
