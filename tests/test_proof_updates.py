from pathlib import Path
import unittest

from scripts.proof_updates import attach_updates, load_updates


class ProofUpdatesTest(unittest.TestCase):
    def test_scoped_claims_and_independent_sources(self):
        rows = load_updates(Path(__file__).resolve().parents[1] / 'lists' / 'proof_updates.json')
        def targets(collection):
            return {str(n): {'status': 'open', 'llm_status': 'unresolved', 'attacks': []}
                    for r in rows if r['collection'] == collection for n in r['problems']}
        erdos, ranked = targets('erdos'), targets('open_problems')
        attach_updates(erdos, ranked, rows)
        self.assertEqual(len(ranked['2']['proof_updates']), 2)
        self.assertEqual(ranked['2']['status'], 'solved')
        self.assertEqual(ranked['2']['source_status'], 'open')
        self.assertEqual(ranked['2']['attacks'], [])
        for number in ('3', '4', '6', '46', '30006474', '30006705'):
            self.assertEqual(ranked[number]['status'], 'open')
        for number in ('3', '60', '336', '602', '712', '1033'):
            self.assertEqual(erdos[number]['status'], 'open')
        self.assertEqual(erdos['336']['proof_updates'][0]['outcome'], 'partial')
        self.assertEqual(erdos['602']['proof_updates'][0]['outcome'], 'proved')
        with self.assertRaisesRegex(ValueError, 'Missing target'):
            attach_updates({}, {}, rows)
