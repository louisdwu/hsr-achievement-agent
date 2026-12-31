"""Unit tests for the quest-goto teleport flow (v48 Amphoreus 悬锋城 fix).

Covers:
- floor-token parsing from OCR texts (basement vs. name-separator dash);
- floors_differ cross-floor comparison (target_floor: null honesty);
- stable_minimap_camera two-frame consistency (occlusion-jump guard);
- gold quest-diamond detection on the big map (synthetic + real frames when
  the main repo's calibration screenshots are available);
- read_right_panel 前往/停止追踪 buttons + cross-floor check (real frames).
"""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
TOOLS_DIR = SCRIPTS_DIR / "tools"
for p in (str(SCRIPTS_DIR), str(TOOLS_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import auto_story  # noqa: E402
import observe as obs_mod  # noqa: E402
import teleport as tp  # noqa: E402

# Real calibration screenshots live only in the main repo's cache (never committed).
_CACHE_CANDIDATES = [
    ROOT / "cache" / "android",
    ROOT.parent.parent / "hsr-achievement-agent" / "cache" / "android",
]
CACHE_DIR = next((c for c in _CACHE_CANDIDATES if (c / "and_map_open.jpg").exists()), None)


def _make_canvas():
    import numpy as np
    from PIL import Image

    return np.full((720, 1280, 3), 235, dtype=np.uint8), Image


def _hsv_bgr(h, s, v):
    """Convert an OpenCV HSV triple to a BGR colour tuple (for synthetic frames)."""
    import cv2
    import numpy as np

    return tuple(int(x) for x in cv2.cvtColor(np.uint8([[[h, s, v]]]), cv2.COLOR_HSV2BGR)[0][0])


class TestParseFloorFromTexts(unittest.TestCase):
    def test_plain_and_basement_floors(self):
        self.assertEqual(tp.parse_floor_from_texts(["1层"]), "1层")
        self.assertEqual(tp.parse_floor_from_texts(["3层"]), "3层")
        self.assertEqual(tp.parse_floor_from_texts(["-1层"]), "-1层")
        self.assertEqual(tp.parse_floor_from_texts(["-2层"]), "-2层")
        self.assertEqual(tp.parse_floor_from_texts(["B2层"]), "-2层")

    def test_name_separator_dash_is_not_basement(self):
        # Location titles concatenate name + floor with a dash: 纷争荒墟-1层 == 1层.
        self.assertEqual(tp.parse_floor_from_texts(["纷争荒墟-1层"]), "1层")
        self.assertEqual(tp.parse_floor_from_texts(["纷争荒墟-二层"]), "2层")

    def test_no_floor_token_returns_none(self):
        # Quest titles like「荒墟啊，可曾记旧日荣光」carry no floor -> target_floor: null.
        self.assertIsNone(tp.parse_floor_from_texts(["荒墟啊，可曾记旧日荣光", "前往左侧神殿"]))
        self.assertIsNone(tp.parse_floor_from_texts(["上层"]))
        self.assertIsNone(tp.parse_floor_from_texts(None))
        self.assertIsNone(tp.parse_floor_from_texts([""]))


class TestFloorsDiffer(unittest.TestCase):
    def test_different_floors(self):
        self.assertTrue(tp.floors_differ("-1层", "1层"))
        self.assertTrue(tp.floors_differ("1层", "2层"))

    def test_same_floor_and_missing_floor(self):
        self.assertFalse(tp.floors_differ("2层", "2层"))
        # Unreliable target (None) must NEVER count as a mismatch.
        self.assertFalse(tp.floors_differ("-1层", None))
        self.assertFalse(tp.floors_differ(None, "1层"))
        self.assertFalse(tp.floors_differ(None, None))


class TestStableMinimapCamera(unittest.TestCase):
    def test_two_agreeing_frames_are_accepted(self):
        seq = [(112.0, 9.0), (110.0, 9.0)]
        deg, snr = obs_mod.stable_minimap_camera(lambda: seq.pop(0))
        self.assertEqual((deg, snr), (110.0, 9.0))

    def test_wraparound_is_compared_circularly(self):
        seq = [(355.0, 8.0), (5.0, 8.0)]
        deg, _ = obs_mod.stable_minimap_camera(lambda: seq.pop(0))
        self.assertEqual(deg, 5.0)

    def test_single_frame_jump_is_rejected(self):
        # v47 symptom: 182 -> 31 -> 184 within one turn must yield "unreadable".
        seq = [(182.0, 9.0), (31.0, 9.0), (184.0, 9.0)]
        deg, snr = obs_mod.stable_minimap_camera(lambda: seq.pop(0))
        self.assertEqual((deg, snr), (-1.0, 0.0))

    def test_unreadable_first_frame_short_circuits(self):
        deg, snr = obs_mod.stable_minimap_camera(lambda: (-1.0, 0.0))
        self.assertEqual((deg, snr), (-1.0, 0.0))

    def test_auto_story_read_stable_camera_uses_helper(self):
        fake_b = mock.MagicMock()
        seq = [(182.0, 9.0), (31.0, 9.0), (184.0, 9.0)]

        with mock.patch.object(auto_story.obs_mod, "detect_minimap_camera", side_effect=lambda *a: seq.pop(0)):
            deg, snr = auto_story._read_stable_camera(fake_b)
        self.assertEqual((deg, snr), (-1.0, 0.0))


class TestFindGoldQuestDiamond(unittest.TestCase):
    def _synthetic_map(self):
        """1280x720 canvas: gold diamond near the player + a decoy inside the minimap."""
        import cv2
        import numpy as np

        canvas = np.full((720, 1280, 3), 235, dtype=np.uint8)
        # Player arrow (blue) at native (460, 280).
        cv2.circle(canvas, (460, 280), 9, (255, 120, 40), -1)
        # Gold quest diamond at native (520, 310): HSV ~ H25 S200 V220.
        cv2.circle(canvas, (520, 310), 8, (60, 200, 220), -1)
        # Decoy gold blob inside the minimap box (scaled ROI (14,21)-(174,181)).
        cv2.circle(canvas, (90, 100), 10, (60, 200, 220), -1)
        return canvas

    def test_diamond_found_and_minimap_decoy_ignored(self):
        import cv2

        canvas = self._synthetic_map()
        runner = tp.TeleportRunner(offline_bgr=canvas)
        im = runner.grab_pil()
        player = runner.detect_player_marker(cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB))
        self.assertIsNotNone(player)
        dia = runner.find_gold_quest_diamond(im, player_xy=player)
        self.assertTrue(dia["found"])
        # Must pick the diamond near the player, NOT the minimap decoy at (90,100).
        self.assertLess(abs(dia["x"] - 520), 12)
        self.assertLess(abs(dia["y"] - 310), 12)

    def test_no_diamond_reports_not_found(self):
        import numpy as np

        runner = tp.TeleportRunner(offline_bgr=np.full((720, 1280, 3), 235, dtype=np.uint8))
        dia = runner.find_gold_quest_diamond(runner.grab_pil(), player_xy=None)
        self.assertFalse(dia["found"])
        self.assertEqual(dia["reason"] if "reason" in dia else dia["x"], -1)


class TestPlayerMarkerSolidity(unittest.TestCase):
    """detect_player_marker must pick the solid arrow, not the hollow anchor ring.

    Regression for the f1.jpg mis-detection: the 界域锚点 icon shares the blue/cyan
    hue band but is a hollow ring with a near-white centre, so the old compactness
    score (`area - 2*(bw+bh)`) preferred it over the smaller solid player arrow.
    """

    def test_solid_arrow_beats_hollow_anchor(self):
        import cv2
        import numpy as np

        canvas = np.full((720, 1280, 3), 235, dtype=np.uint8)
        # Large hollow anchor ring (big, compact -> would win the OLD score).
        cv2.circle(canvas, (200, 500), 13, _hsv_bgr(100, 140, 220), 4)
        # Smaller solid player arrow (saturated solid fill).
        cv2.circle(canvas, (400, 300), 6, _hsv_bgr(95, 230, 240), -1)

        runner = tp.TeleportRunner(offline_bgr=canvas)
        player = runner.detect_player_marker(canvas)
        self.assertIsNotNone(player)
        self.assertLess(abs(player[0] - 400), 8)
        self.assertLess(abs(player[1] - 300), 8)


class TestGoldDiamondPanelExclusion(unittest.TestCase):
    """find_gold_quest_diamond must ignore gold blobs in the right submap-list panel."""

    def test_panel_chevron_never_beats_map_diamond(self):
        import cv2
        import numpy as np

        canvas = np.full((720, 1280, 3), 235, dtype=np.uint8)
        gold = _hsv_bgr(25, 200, 220)
        # True map diamond (far from player).
        cv2.circle(canvas, (200, 200), 8, gold, -1)
        # Gold row-indicator chevron inside the right panel (near the player).
        cv2.circle(canvas, (890, 400), 8, gold, -1)

        runner = tp.TeleportRunner(offline_bgr=canvas)
        dia = runner.find_gold_quest_diamond(runner.grab_pil(), player_xy=(800, 400))
        self.assertTrue(dia["found"])
        self.assertLess(abs(dia["x"] - 200), 10)
        self.assertLess(abs(dia["y"] - 200), 10)


class TestQuestGotoRetry(unittest.TestCase):
    """teleport_via_quest_goto retries the next gold candidate on a wrong panel."""

    def _runner(self):
        import numpy as np

        return tp.TeleportRunner(offline_bgr=np.full((720, 1280, 3), 235, dtype=np.uint8))

    def test_retries_next_candidate_after_wrong_panel(self):
        cands = [
            {"x": 890, "y": 450, "area": 130, "dist": 90.0},
            {"x": 500, "y": 300, "area": 150, "dist": 150.0},
        ]
        panels = iter([
            {"titles": ["纷争荒墟"], "goto_btn": None, "stop_btn": None, "teleport_btn": None},
            {
                "titles": ["荒墟啊，可曾记旧日荣光"],
                "goto_btn": {"cx": 1177, "cy": 646},
                "goto_score": 0.9,
                "stop_btn": {"cx": 1027, "cy": 647},
                "teleport_btn": None,
            },
        ])
        runner = self._runner()
        with mock.patch.object(runner, "ensure_map_open", return_value={"submap_guess": ""}), \
             mock.patch.object(runner, "detect_player_marker", return_value=(100.0, 100.0)), \
             mock.patch.object(runner, "_find_gold_quest_candidates", return_value=cands), \
             mock.patch.object(runner, "click") as click, \
             mock.patch.object(runner, "key") as key, \
             mock.patch.object(runner, "read_right_panel", side_effect=lambda im: next(panels)), \
             mock.patch.object(runner, "_find_confirm_dialog", return_value=None), \
             mock.patch.object(runner, "wait_for_overworld_landing", return_value={"landed": True}):
            res = runner.teleport_via_quest_goto(timeout_s=30.0)

        self.assertTrue(res["ok"])
        self.assertEqual(res["quest_xy"], [500, 300])
        # candidate 1 + candidate 2 + the 前往 button = 3 clicks.
        self.assertEqual(click.call_count, 3)
        key.assert_called_once_with("esc", hold_ms=80, post_ms=450)

    def test_all_candidates_wrong_returns_failure(self):
        cands = [{"x": 890, "y": 450, "area": 130, "dist": 90.0}] * 3
        runner = self._runner()
        with mock.patch.object(runner, "ensure_map_open", return_value={"submap_guess": ""}), \
             mock.patch.object(runner, "detect_player_marker", return_value=(100.0, 100.0)), \
             mock.patch.object(runner, "_find_gold_quest_candidates", return_value=cands), \
             mock.patch.object(runner, "click"), \
             mock.patch.object(runner, "key"), \
             mock.patch.object(
                 runner, "read_right_panel",
                 return_value={"titles": [], "goto_btn": None, "stop_btn": None, "teleport_btn": None},
             ):
            res = runner.teleport_via_quest_goto(timeout_s=30.0)

        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "PANEL_NOT_QUEST")


@unittest.skipIf(CACHE_DIR is None, "real calibration screenshots not available")
class TestQuestGotoRealFrames(unittest.TestCase):
    """Offline validation against the real 720p frames captured on 悬锋城."""

    def test_map_open_floor_and_diamond(self):
        import cv2

        bgr = cv2.imread(str(CACHE_DIR / "and_map_open.jpg"))
        runner = tp.TeleportRunner(offline_bgr=bgr)
        im = runner.grab_pil()
        self.assertEqual(runner.detect_current_floor(im), "-1层")
        player = runner.detect_player_marker(bgr)
        self.assertIsNotNone(player)
        dia = runner.find_gold_quest_diamond(im, player_xy=player)
        self.assertTrue(dia["found"])
        self.assertLess(abs(dia["x"] - 559), 10)
        self.assertLess(abs(dia["y"] - 343), 12)
        # Quest title has no floor token -> target_floor must stay None.
        self.assertIsNone(tp.parse_floor_from_texts(["荒墟啊，可曾记旧日荣光"]))

    def test_right_panel_quest_buttons(self):
        import cv2

        bgr = cv2.imread(str(CACHE_DIR / "gold_clicked.jpg"))
        runner = tp.TeleportRunner(offline_bgr=bgr)
        panel = runner.read_right_panel(runner.grab_pil())
        goto = panel.get("goto_btn")
        self.assertIsNotNone(goto)
        self.assertLess(abs(goto["cx"] - 1177), 9)
        self.assertLess(abs(goto["cy"] - 646), 9)
        self.assertIsNotNone(panel.get("stop_btn"))
        # A quest panel must never offer the anchor-only 传送 button.
        self.assertIsNone(panel.get("teleport_btn"))

    def test_confirm_dialog_buttons(self):
        import cv2

        bgr = cv2.imread(str(CACHE_DIR / "qiwang.jpg"))
        runner = tp.TeleportRunner(offline_bgr=bgr)
        im = runner.grab_pil()
        items = runner.ocr_region(im, runner.box(*runner.CONFIRM_DIALOG_REF_BOX), scale=1.0)
        hit, hsc = runner.find_best_ocr(items, ["是否传送至附近"], threshold=0.70)
        self.assertIsNotNone(hit)
        self.assertGreater(hsc, 0.70)
        btn, _ = runner.find_best_ocr(items, ["确认", "传送"], threshold=0.72)
        self.assertIsNotNone(btn)
        self.assertEqual(btn["text"], "确认")
        self.assertLess(abs(btn["cx"] - 791), 9)
        self.assertLess(abs(btn["cy"] - 447), 9)

    def test_f1_player_arrow_not_anchor_icon(self):
        # f1.jpg regression: the 界域锚点 icon (~324,586) must NOT beat the arrow.
        import cv2

        bgr = cv2.imread(str(CACHE_DIR / "f1.jpg"))
        runner = tp.TeleportRunner(offline_bgr=bgr)
        player = runner.detect_player_marker(bgr)
        self.assertIsNotNone(player)
        self.assertLess(abs(player[0] - 475), 10)
        self.assertLess(abs(player[1] - 353), 15)

    def test_f1_diamond_not_panel_chevron(self):
        # f1.jpg regression: the right-panel chevron (~897,452) must NOT win over
        # the true map quest diamond (~780,140).
        import cv2

        bgr = cv2.imread(str(CACHE_DIR / "f1.jpg"))
        runner = tp.TeleportRunner(offline_bgr=bgr)
        im = runner.grab_pil()
        player = runner.detect_player_marker(bgr)
        dia = runner.find_gold_quest_diamond(im, player_xy=player)
        self.assertTrue(dia["found"])
        self.assertLess(abs(dia["x"] - 780), 10)
        self.assertLess(abs(dia["y"] - 140), 10)


class TestCrossFloorCheck(unittest.TestCase):
    """D: _check_cross_floor compares player floor vs quest target floor."""

    def _fake_runner(self, floor="-1层", panel_titles=("1层",)):
        runner = mock.MagicMock()
        runner.ensure_map_open.return_value = {"ok": True}
        runner.grab_pil.return_value = mock.MagicMock()
        runner.grab_bgr.return_value = mock.MagicMock()
        runner.detect_current_floor.return_value = floor
        runner.detect_player_marker.return_value = (100, 100)
        runner.find_gold_quest_diamond.return_value = {"found": True, "x": 50, "y": 60, "area": 120}
        runner.read_right_panel.return_value = {"titles": list(panel_titles), "btn_texts": ["前往"]}
        return runner

    def _run_check(self, fake_tp):
        with mock.patch.dict(sys.modules, {"teleport": fake_tp}):
            return auto_story._check_cross_floor(mock.MagicMock(), 99)

    def test_mismatch_detected_and_map_left_open(self):
        fake_tp = mock.MagicMock()
        fake_tp.floors_differ = tp.floors_differ
        fake_tp.parse_floor_from_texts = tp.parse_floor_from_texts
        fake_tp.TeleportRunner.return_value.__enter__.return_value = self._fake_runner("-1层", ("1层",))
        out = self._run_check(fake_tp)
        self.assertTrue(out["mismatch"])
        self.assertEqual(out["floor"], "-1层")
        self.assertEqual(out["target_floor"], "1层")
        # Mismatch -> the caller teleports; the map must stay open for quest-goto.
        entered = fake_tp.TeleportRunner.return_value.__enter__.return_value
        entered.key.assert_not_called()

    def test_same_floor_closes_map(self):
        fake_tp = mock.MagicMock()
        fake_tp.floors_differ = tp.floors_differ
        fake_tp.parse_floor_from_texts = tp.parse_floor_from_texts
        fake_tp.TeleportRunner.return_value.__enter__.return_value = self._fake_runner("1层", ("1层",))
        out = self._run_check(fake_tp)
        self.assertFalse(out["mismatch"])
        entered = fake_tp.TeleportRunner.return_value.__enter__.return_value
        entered.key.assert_called_once()

    def test_unreliable_target_floor_is_not_a_mismatch(self):
        fake_tp = mock.MagicMock()
        fake_tp.floors_differ = tp.floors_differ
        fake_tp.parse_floor_from_texts = tp.parse_floor_from_texts
        fake_tp.TeleportRunner.return_value.__enter__.return_value = self._fake_runner("-1层", ("荒墟啊，可曾记旧日荣光",))
        out = self._run_check(fake_tp)
        self.assertIsNone(out["target_floor"])
        self.assertFalse(out["mismatch"])

    def test_never_raises_on_backend_error(self):
        fake_tp = mock.MagicMock()
        fake_tp.TeleportRunner.side_effect = RuntimeError("boom")
        out = self._run_check(fake_tp)
        self.assertFalse(out["mismatch"])
        self.assertIn("EXC", out["reason"])


if __name__ == "__main__":
    unittest.main()
