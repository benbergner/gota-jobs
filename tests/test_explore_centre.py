"""jobs/explore.py's towns: a boundary's item tagged on a place of another name goes to the boundary's centre
(Püchau's node carries Machern's Q10752, Machern's node none). Run by npm test (tests/run.mjs, `jobs`)."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import explore  # noqa: E402


def town(i, name, q=None, place='village'):
    return {'id': f'n{i}', 'q': q, 'name': name, 'place': place, 'lon': 12.6, 'lat': 51.4}


class CentreTakesItsItem(unittest.TestCase):
    def test_machern(self):
        rd = explore.Reader({}, {})
        rd.towns = [town(27344017, 'Püchau', 'Q10752')]
        rd.unlinked = [town(240120660, 'Machern')]
        rd.centre_of = {240120660: ('Q10752', 'Machern')}
        rd.link_towns()
        by_name = {t['name']: t['q'] for t in rd.towns}
        self.assertEqual(by_name, {'Machern': 'Q10752'})

    def test_holder_of_the_name_keeps_it(self):
        # (the item on a place of the boundary's name: that one is the town, not the centre)
        rd = explore.Reader({}, {})
        rd.towns = [town(1, 'Tulln an der Donau', 'Q1')]
        rd.unlinked = [town(2, 'Tulln')]
        rd.centre_of = {2: ('Q1', 'Tulln an der Donau')}
        rd.link_towns()
        self.assertEqual([(t['id'], t['q']) for t in rd.towns], [('n1', 'Q1')])

    def test_held_elsewhere_takes_its_own_boundary(self):
        rd = explore.Reader({}, {})
        rd.towns = [town(1, 'Püchau', 'Q10752')]
        rd.unlinked = [town(2, 'Machern')]
        rd.centre_of = {2: ('Q10752', 'Machern'), 1: ('Q99', 'Püchau')}
        rd.link_towns()
        self.assertEqual(sorted((t['name'], t['q']) for t in rd.towns), [('Machern', 'Q10752'), ('Püchau', 'Q99')])


if __name__ == '__main__':
    unittest.main()
