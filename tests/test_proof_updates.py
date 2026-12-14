from pathlib import Path
import unittest

from scripts.proof_updates import attach_updates, load_updates


class ContributionTest(unittest.TestCase):
    def test_scoped_claims_and_independent_sources(self):
        rows = load_updates(Path(__file__).resolve().parents[1] / 'lists' / 'proof_updates.json')
        def targets(collection):
            return {str(n): {'status': 'open', 'llm_status': 'unresolved', 'attacks': [{'title': 'Older attempt'}]}
                    for r in rows if r['collection'] == collection for n in r['problems']}
        erdos, ranked = targets('erdos'), targets('open_problems')
        attach_updates(erdos, ranked, rows)
        attach_updates(erdos, ranked, rows)
        homes = [*ranked.values(), *erdos.values()]
        self.assertEqual(sum(len(p['attacks']) - 1 for p in homes), 162)
        self.assertEqual(len({a['we_solve']['url'] for p in homes for a in p['attacks'][1:]}), 148)
        for p in homes:
            self.assertNotIn('proof_updates', p)
            self.assertEqual(p['attacks'][0], {'title': 'Older attempt'})
            for a in p['attacks'][1:]:
                self.assertTrue(a['raw'] and a['links'] and a['title'])
                self.assertIn('/contributions/', a['we_solve']['url'])
        self.assertEqual(len(ranked['2']['attacks']), 3)
        self.assertEqual(ranked['2']['status'], 'solved')
        self.assertEqual(ranked['2']['source_status'], 'open')
        for number in ('3', '4', '6', '46', '30006474', '30006705'):
            self.assertEqual(ranked[number]['status'], 'open')
        for number in ('3', '60', '602', '143'):
            self.assertTrue(erdos[number]['is_solved'])
            self.assertEqual(erdos[number]['source_status'], 'open')
            self.assertEqual(erdos[number]['llm_status'], 'solved')
            self.assertEqual(erdos[number]['completion'], 100)
        for number in ('336', '712', '1033', '319', '623'):
            self.assertEqual(erdos[number]['status'], 'open')
        with self.assertRaisesRegex(ValueError, 'Missing target'):
            attach_updates({}, {}, rows)
