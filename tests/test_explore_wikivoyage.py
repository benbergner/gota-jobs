"""jobs/explore.py's Wikivoyage listings (EXPLORE.md E5.1): the German guide's vCards and its Markers in the prose (the
user 2026-12-06: Werder's churches were missing), from Werder's article as it was. Run by npm test (tests/run.mjs)."""
import bz2
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import explore  # noqa: E402

ARTICLE = """== Sehenswürdigkeiten ==
=== Kirchen ===
* Die evangelische  {{Marker | name = Heilig-Geist-Kirche | type = church | wikidata = Q16781958 | lat = 52.37720 | long = 12.94412 }} mit Friedhof wurde von 1856 bis 1858 im neugotischen Stil errichtet.

* Die katholische Kirche '''Sankt Maria Meeresstern''' wurde 1905/1906 im neuromanischen Stil erbaut.

* {{vCard|name=Dorfkirche Petzow |wikidata=|type=church |address=Fercher Str. 52 |lat=52.34556 |long=12.94215 |description=}}

== Anreise ==
Vom {{Marker | name = Bahnhof Werder | type = station | lat = 52.37 | long = 12.93 }} fahren Züge nach Potsdam und weiter.

== Küche ==
* {{vCard|name=Fischrestaurant Arielle|type=restaurant|lat=52.37790|long=12.94100|description=Fisch mit Blick auf die Havel, auf der Terrasse.}}
"""
TABLES = {'types': {'rows': {'church': {'group': 'see'}, 'station': {'group': 'go'}, 'restaurant': {'group': 'eat'}}, 'alias': {}},
          'subtypes': {'rows': {}, 'alias': {}}}


class Listings(unittest.TestCase):
    def test_werder(self):
        xml = ('<mediawiki><page><title>Werder an der Havel</title><ns>0</ns><revision><text>'
               + ARTICLE.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
               + '</text></revision></page></mediawiki>')
        with tempfile.NamedTemporaryFile(suffix='.xml.bz2', delete=False) as f:
            f.write(bz2.compress(xml.encode()))
        try:
            got = {r['n']: r for r in explore.wv_listings(f.name, 'de', TABLES)}
        finally:
            os.unlink(f.name)
        church = got['Heilig-Geist-Kirche']
        self.assertEqual((church['k'], church['q'], church['lat']), ('see', 'Q16781958', 52.3772))
        self.assertTrue(church['x'].startswith('Die evangelische Heilig-Geist-Kirche mit Friedhof wurde'), church['x'])
        self.assertIn('Dorfkirche Petzow', got, 'a thing to see the guide placed, without a text')
        self.assertEqual(got['Fischrestaurant Arielle']['k'], 'eat')
        self.assertNotIn('Bahnhof Werder', got, 'a Marker of how to get there: no tip')
        self.assertNotIn('Sankt Maria Meeresstern', got, 'prose with no marker: nowhere to put it')


if __name__ == '__main__':
    unittest.main()
