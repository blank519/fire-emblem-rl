import copy
import dataclasses
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from data import NON_LEVELS, GameData, ItemStack, Objective  # noqa: E402

PROLOGUE = "00_Prologue"
LEVEL = {
    "chapter": "Test Level",
    "map": {"w": 3, "h": 2, "terrain": [[1, 1, 12], [1, 1, 1]]},
    "objective": {"type": "rout", "protect_char_ids": [1]},
    "units": [
        {"faction": "blue", "char_id": 1, "class_id": 2, "x": 0, "y": 0, "level": 1,
         "items": [{"id": 9}]},
        {"faction": "red", "char_id": 128, "class_id": 63, "x": 2, "y": 1, "level": 5,
         "items": [{"id": 31, "uses": 7}],
         "stats": {"hp": 25, "pow": 7, "skl": 3, "spd": 5, "def": 3, "res": 0,
                   "lck": 0, "con": 11, "mov": 5}},
    ],
}


@unittest.skipUnless(
    (ROOT / "outputs/chapters" / f"{PROLOGUE}.json").exists(), "extracted data not present"
)
class GameDataTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = GameData()

    def test_item_lookup(self):
        axe = self.data.items[31]
        self.assertEqual((axe.name, axe.weapon_type), ("AXE_IRON", "axe"))
        self.assertEqual((axe.might, axe.hit, axe.weight), (8, 75, 10))

    def test_item_effectiveness(self):
        items = {i.name: i for i in self.data.items.values()}
        names = {c.id: c.name for c in self.data.classes.values()}

        def effect(name):
            item = items[name]
            return ({names[c] for c in item.effective_class_ids},
                    item.effective_multiplier, item.effective_negated_by)

        classes, multiplier, negated_by = effect("SWORD_RAPIER")
        self.assertLessEqual({"CAVALIER", "ARMOR_KNIGHT", "GREAT_KNIGHT"}, classes)
        self.assertNotIn("PEGASUS_KNIGHT", classes)
        self.assertEqual((multiplier, negated_by), (3, None))

        classes, multiplier, negated_by = effect("BOW_IRON")
        self.assertIn("PEGASUS_KNIGHT", classes)
        self.assertEqual((multiplier, negated_by), (3, "NEGATE_FLYING"))

        self.assertEqual(effect("SWORD_IRON"), (set(), 1, None))
        self.assertEqual(
            {i.name for i in items.values() if i.effective_multiplier == 2},
            {"ANIMA_EXCALIBUR", "SWORD_SIEGLINDE", "LIGHT_IVALDI", "LANCE_VIDOFNIR",
             "SWORD_AUDHULMA", "LANCE_SIEGMUND", "AXE_GARM", "BOW_NIDHOGG"},
        )

    def test_move_cost(self):
        self.assertEqual(self.data.move_cost(7, 12), 3)
        self.assertIsNone(self.data.move_cost(7, 18))
        self.assertEqual(self.data.move_cost(31, 18), 1)
        self.assertIsNone(self.data.move_cost(98, 1))

    def test_terrain_bonus_ignored_by_fliers(self):
        self.assertEqual(self.data.terrain_bonus(7, 12), (20, 1, 0))
        self.assertEqual(self.data.terrain_bonus(31, 12), (0, 0, 0))

    def test_all_chapters_load(self):
        self.assertIn(PROLOGUE, self.data.chapter_keys)
        for key in self.data.chapter_keys:
            with self.subTest(key):
                self.data.chapter(key)

    def test_non_levels_ignored(self):
        extracted = {p.stem for p in (ROOT / "outputs/chapters").glob("*.json")}
        self.assertLessEqual(NON_LEVELS, extracted)
        self.assertEqual(extracted - set(self.data.chapter_keys), NON_LEVELS)
        for key in NON_LEVELS:
            with self.subTest(key), self.assertRaisesRegex(KeyError, "Unknown chapter"):
                self.data.chapter(key)

    def test_prologue_party_matches_live_snapshot(self):
        live = json.loads((ROOT / "outputs/state.json").read_text())["units"]["blue"]
        party = [u for u in self.data.chapter(PROLOGUE).units if u.faction == "blue"]
        self.assertEqual(len(party), len(live))
        for unit, raw in zip(party, live):
            self.assertEqual(
                (unit.char_id, unit.class_id, unit.x, unit.y, unit.level, unit.cur_hp),
                tuple(raw[k] for k in ("char_id", "class_id", "x", "y", "level", "cur_hp")),
            )
            self.assertEqual(
                dataclasses.astuple(unit.stats),
                tuple(raw[k] for k in (
                    "max_hp", "str", "skl", "spd", "def", "res", "luk", "con", "move",
                )),
            )
            self.assertEqual(
                unit.items, tuple(ItemStack(i["id"], i["uses"]) for i in raw["items"])
            )
            self.assertEqual(unit.stats, self.data.base_stats(unit.char_id, unit.class_id))

    def test_prologue_objective(self):
        self.assertEqual(
            self.data.chapter(PROLOGUE).objective, Objective("defeat_boss", 104, (1,))
        )

    def test_extracted_prologue_party_matches_live_snapshot(self):
        live = json.loads((ROOT / "outputs/state.json").read_text())["units"]["blue"]
        with tempfile.TemporaryDirectory() as empty:
            units = GameData(scenario_dir=empty).chapter(PROLOGUE).units
        self.assertEqual(
            [(u.char_id, u.x, u.y, u.items) for u in units if u.faction == "blue"],
            [(r["char_id"], r["x"], r["y"],
              tuple(ItemStack(i["id"], i["uses"]) for i in r["items"])) for r in live],
        )

    def test_extracted_objectives(self):
        cases = {
            "01_Ch1": Objective("seize", None, (1,), seize_pos=(2, 2)),
            "02_Ch2": Objective("rout", None, (1,)),
            "24_I10": Objective(
                "survive", None, (15, 29), survive_turns=10,
                alternatives=(Objective("defeat_boss", 91),),
            ),
            "35_I21x": Objective(
                "defeat_boss", 190, (1, 15)
            ),
            "25_I12": Objective("defeat_boss", 92, (15,), unplaced_char_ids=(92,)),
        }
        for key, expected in cases.items():
            with self.subTest(key):
                self.assertEqual(self.data.chapter(key).objective, expected)

    def test_extracted_objectives_are_complete(self):
        detail = {"seize": "seize_pos", "survive": "survive_turns",
                  "defeat_boss": "target_char_id"}
        for key in self.data.chapter_keys:
            objective = self.data.chapter(key).objective
            for win in (objective, *objective.alternatives):
                with self.subTest(key, type=win.type):
                    if win.type != "rout":
                        self.assertIsNotNone(getattr(win, detail[win.type]))

    def test_without_scenario(self):
        with tempfile.TemporaryDirectory() as empty:
            chapter = GameData(scenario_dir=empty).chapter(PROLOGUE)
        self.assertEqual(chapter.objective, Objective("defeat_boss", 104, (1,)))
        seth = chapter.units[0]
        self.assertEqual((seth.stats_source, seth.cur_hp), ("base", 30))
        self.assertEqual(seth.items, (ItemStack(3, 30), ItemStack(23, 20), ItemStack(108, 3)))

    def test_invalid_scenario_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / f"{PROLOGUE}.json").write_text(
                json.dumps({"objective": {"type": "defeat_boss", "target_char_id": 999}})
            )
            with self.assertRaisesRegex(ValueError, "absent characters"):
                GameData(scenario_dir=tmp).chapter(PROLOGUE)

    def test_templates_are_cached_and_immutable(self):
        chapter = self.data.chapter(PROLOGUE)
        self.assertIs(chapter, self.data.chapter(PROLOGUE))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            chapter.units[0].cur_hp = 1
        with self.assertRaises(TypeError):
            self.data.items[1] = None

    def test_unknown_chapter(self):
        with self.assertRaisesRegex(KeyError, "Unknown chapter"):
            self.data.chapter("nope")

    def test_build_chapter_from_dict(self):
        original = copy.deepcopy(LEVEL)
        level = self.data.build_chapter(LEVEL)
        self.assertEqual(LEVEL, original)
        self.assertEqual((level.key, level.name), ("custom", "Test Level"))
        self.assertEqual((level.width, level.height), (3, 2))
        self.assertEqual(level.terrain, ((1, 1, 12), (1, 1, 1)))
        self.assertEqual(level.objective, Objective("rout", None, (1,)))
        eirika, fighter = level.units
        self.assertEqual((eirika.stats_source, eirika.cur_hp), ("base", 16))
        self.assertEqual(eirika.items, (ItemStack(9, 40),))
        self.assertEqual((fighter.stats_source, fighter.cur_hp), ("custom", 25))
        self.assertEqual(fighter.items, (ItemStack(31, 7),))
        self.assertIsNone(fighter.ai)
        self.assertNotIn("custom", self.data.chapter_keys)

    def test_custom_level_file(self):
        with tempfile.TemporaryDirectory() as levels, tempfile.TemporaryDirectory() as scenarios:
            (Path(levels) / "my_level.json").write_text(json.dumps(LEVEL))
            data = GameData(level_dir=levels, scenario_dir=scenarios)
            self.assertIn("my_level", data.chapter_keys)
            self.assertIn(PROLOGUE, data.chapter_keys)
            self.assertEqual(data.chapter("my_level"), data.build_chapter(LEVEL, "my_level"))

            (Path(scenarios) / "my_level.json").write_text(
                json.dumps({"objective": {"type": "defeat_boss", "target_char_id": 128}})
            )
            data = GameData(level_dir=levels, scenario_dir=scenarios)
            self.assertEqual(
                data.chapter("my_level").objective, Objective("defeat_boss", 128)
            )

    def test_duplicate_level_name_rejected(self):
        with tempfile.TemporaryDirectory() as levels:
            (Path(levels) / f"{PROLOGUE}.json").write_text(json.dumps(LEVEL))
            with self.assertRaisesRegex(ValueError, "Duplicate chapter"):
                GameData(level_dir=levels)

    def test_invalid_levels_rejected(self):
        cases = {
            "unknown character": lambda d: d["units"][0].update(char_id=999),
            "unknown class": lambda d: d["units"][1].update(class_id=999),
            "unknown item": lambda d: d["units"][1].update(items=[{"id": 999, "uses": 1}]),
            "unknown terrain": lambda d: d["map"]["terrain"][0].__setitem__(0, 999),
            "unknown faction": lambda d: d["units"][0].update(faction="pink"),
            "off the map": lambda d: d["units"][0].update(x=3),
            "map size": lambda d: d["map"].update(w=4),
            "seize tile": lambda d: d.update(objective={"type": "seize", "seize_pos": [3, 0]}),
            "invalid HP": lambda d: d["units"][0].update(cur_hp=99),
        }
        for message, corrupt in cases.items():
            with self.subTest(message):
                level = copy.deepcopy(LEVEL)
                corrupt(level)
                with self.assertRaisesRegex(ValueError, message):
                    self.data.build_chapter(level)


if __name__ == "__main__":
    unittest.main()
