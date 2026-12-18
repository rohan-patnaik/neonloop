import unittest
from unittest.mock import Mock
from agy_at_home import acp, bridge, config


class NeonLoopTests(unittest.TestCase):
    def picker(self, *levels):
        br = Mock()
        br.ref.return_value = "@e1"
        snapshots = iter(s for level in levels for s in (
            'button "Open mode picker, currently Neon" [ref=e1]',
            f'menuitemradio "Selected {level} Balanced depth" [ref=e2]'))
        br.run.side_effect = lambda op, *args, **kw: next(snapshots) if op == "snapshot" else ""
        return br

    def test_cli_and_acp_offer_the_same_levels(self):
        ids = {m["modelId"] for m in acp.MODELS}
        self.assertEqual(set(bridge._NEON_EFFORTS), set(config.NEON_EFFORTS))
        for model in ("neon-low", "neon-medium", "neon-high"):
            self.assertIn(model, ids)
            self.assertIn(model, config.VALID_MODELS)

    def test_changes_and_confirms_level(self):
        for level in ("Medium", "High"):
            br = self.picker("Low", level)
            self.assertEqual(bridge._select_neon_effort(br, level), "Neon " + level)

    def test_already_low(self):
        self.assertEqual(bridge._select_neon_effort(self.picker("Low"), "Low"), "Neon Low")

    def test_rejects_silent_fallback(self):
        with self.assertRaises(bridge.PlanError):
            bridge._select_neon_effort(self.picker("Low", "Low"), "High")

    def test_model_with_effort_suffix(self):
        self.assertTrue(bridge._mode_matches("Neon High", "Deeper analysis"))
        self.assertFalse(bridge._mode_matches("Carbon High", "Deeper analysis"))
