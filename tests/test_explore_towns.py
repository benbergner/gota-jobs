"""jobs/explore.py's towns without an item (Austria tags `wikidata` on the municipality's boundary, not on its
place node): they take their boundary's, by its admin_centre or the one place of its name in its box; and
overview.py's name rule. Run by npm test (tests/run.mjs, `jobs`)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import explore  # noqa: E402
import overview  # noqa: E402


def town(i, name, lon, lat, place='town', q=None):
    return {'id': f'n{i}', 'q': q, 'name': name, 'place': place, 'lon': lon, 'lat': lat}


class LinkTowns(unittest.TestCase):
    def reader(self):
        return explore.Reader({}, {})

    def test_admin_centre(self):
        rd = self.reader()
        rd.unlinked = [town(1, 'Wörgl', 12.06, 47.49)]
        rd.centre_of = {1: ('Q253639', 'Wörgl')}
        self.assertEqual(rd.link_towns(), 1)
        self.assertEqual(rd.towns[0]['q'], 'Q253639')

    def test_centre_of_another_name_is_not_its(self):
        # (a municipality's centre named otherwise: Finkenstein am Faaker See's is Faak am See)
        rd = self.reader()
        rd.unlinked = [town(1, 'Faak am See', 13.9, 46.6, 'village')]
        rd.centre_of = {1: ('Q1', 'Finkenstein am Faaker See')}
        self.assertEqual(rd.link_towns(), 0)

    def test_name_in_the_box(self):
        rd = self.reader()
        rd.unlinked = [town(1, 'Imst', 10.74, 47.24), town(2, 'Imst', 11.5, 47.5)]
        rd.boundaries = [('Q254107', 'Imst', 10.6, 47.1, 10.9, 47.4)]
        self.assertEqual(rd.link_towns(), 1)
        self.assertEqual(rd.towns[0]['id'], 'n1')

    def test_two_of_the_name_in_the_box_neither(self):
        rd = self.reader()
        rd.unlinked = [town(1, 'Au', 10.7, 47.2, 'village'), town(2, 'Au', 10.8, 47.3, 'village')]
        rd.boundaries = [('Q9', 'Au', 10.6, 47.1, 10.9, 47.4)]
        self.assertEqual(rd.link_towns(), 0)

    def test_item_a_town_has_already(self):
        rd = self.reader()
        rd.towns = [town(1, 'Lienz', 12.77, 46.83, q='Q336250')]
        rd.unlinked = [town(2, 'Lienz', 12.78, 46.84, 'suburb')]
        rd.boundaries = [('Q336250', 'Lienz', 12.7, 46.8, 12.8, 46.9)]
        self.assertEqual(rd.link_towns(), 0)


class NamesAlike(unittest.TestCase):
    def test(self):
        self.assertTrue(explore.town_name_alike('Tulln', 'Tulln an der Donau'))
        self.assertTrue(overview.alike('tulln an der donau', 'tulln'))
        self.assertFalse(overview.alike('tull', 'tulln'))
        self.assertFalse(explore.town_name_alike('Faak am See', 'Finkenstein am Faaker See'))


if __name__ == '__main__':
    unittest.main()
