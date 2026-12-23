"""SWITZERLAND.md 7 and 10 in jobs/explore.py: the texts in the game's four languages there are, French and Italian
too where German or English is (both), the Swiss register's specialities (specialities-ch.tsv) read as eAmbrosia's rows, each where a place says,
and matched to a canton's card by its Wikidata label. Run by npm test (tests/run.mjs, `jobs`)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import explore  # noqa: E402


class Both(unittest.TestCase):
    def test_game_languages(self):
        self.assertEqual(explore.both({'de': 'Schloss', 'fr': 'Château', 'rm': 'Chastè'}), {'de': 'Schloss', 'fr': 'Château'})
        self.assertEqual(explore.both({'fr': 'Château de Chillon', 'it': 'Castello'}), {'fr': 'Château de Chillon', 'it': 'Castello'})
        self.assertEqual(explore.both({'it': 'Castelgrande'}), {'it': 'Castelgrande'})
        self.assertIsNone(explore.both({'rm': 'Chastè'}))


class SwissSpecialities(unittest.TestCase):
    def test_register_rows(self):
        rows = explore.swiss_specialities()
        self.assertGreaterEqual(len(rows), 40)
        self.assertTrue(all(r['gi'].startswith('CH-') and r['k'] in ('PDO', 'PGI') and r['t'] in ('food', 'spirit') for r in rows))
        self.assertTrue(all(r['on'] in ('town', 'state') and r['where'] and all(w[0] for w in r['where']) for r in rows))
        self.assertEqual(len({r['gi'] for r in rows}), len(rows), 'one row per register entry')

    def test_on_a_cantons_card(self):
        rows = [r for r in explore.swiss_specialities() if r['n'] == 'Bündnerfleisch']
        names = {'Q11925': {'l': {'de': 'Kanton Graubünden'}}, 'Q834': {'l': {'de': 'Kanton Wallis'}}}
        got = explore.place_specialities(rows, set(), {'Q11925', 'Q834'}, {}, names)
        self.assertEqual([s['n'] for s in got.get('Q11925', [])], ['Bündnerfleisch'])
        self.assertNotIn('Q834', got)


if __name__ == '__main__':
    unittest.main()
