# FE8 data extraction & live bridge

Tools for pulling data out of **Fire Emblem: The Sacred Stones (U)**, either
statically from a `.gba` ROM or live from a running **mGBA** instance:

- `extract.py` — dumps ROM tables and reconstructs chapter maps/units as JSON.
- `fe8_state.lua` (in `scripts/`) + `../../src/fe8_bridge.py` — serve and read
  the live battle state.

ROM addresses default to vanilla FE8 US; override them with the `--*-addr` flags
for other regions or ROM hacks.

---

## `extract.py`

### `tables` — static ROM parse (no emulator)

```bash
python extract.py tables --rom data/fe8.gba --out outputs/tables
```

Writes `classes.json`, `items.json`, `characters.json`, and `terrain.json`.
Each file records the `address`/`stride`/`count` used plus an `entries` array,
and every encoded id is annotated with its decomp name (from `fe8_names.py`).

- **classes.json** — bases, maxes, growths, `attributes`/`attribute_flags`,
  `skills`, `weapon_ranks`, and each class's resolved per-terrain tables
  (`move_cost`, `terrain_defense`, `terrain_avoid`, `terrain_resistance`;
  65 entries, `-1` = impassable/none).
- **items.json** — weapon type, decoded `attribute_flags`, `might`, `hit`,
  `weight`, `crit`, `max_uses`, `range_min`/`range_max`, `is_weapon`/`is_staff`/
  `is_magic`, cost, and `required_rank` (+letter). Effective damage is in
  `effective_class_ids`/`effective_classes` and `effective_multiplier` (3, or 2
  for eight sacred/legendary weapons, 1 if none): multiply might plus the
  weapon-triangle bonus, before adding Str/Mag. `effective_negated_by` is the
  item flag (Delphi Shield) that cancels it when carried by the target.
- **characters.json** — default class, affinity, base level, bases, growths,
  `attributes`, `weapon_ranks`.
- **terrain.json** — one entry per terrain id (0x00–0x40) with `name`, `avoid`,
  `defense`, `resistance`, `healing`, and `impassable_all`. `avoid`/`defense`
  are the *ground* bonus; fliers (`flier_class_ids`) ignore them. Move cost is
  factored into `movement_groups` (the ~14 distinct profiles) with a
  `class_movement_group` map from class id to group.

Caveats:
- **Id alignment.** `gClassData`/`gCharacterData` use the FEGBA `table[id-1]`
  convention (no stored id 0), so each entry's real id comes from its `number`
  field, not the loop index. `gItemData` is indexed directly (entry 0 = NONE).
- **Promotion is omitted.** `ClassData` 0x05 is an FE7-legacy single-promotion
  pointer that is wrong/garbage for FE8; real branching promotions live in
  `gPromoJidLut` — extract that if you need promotion actions.
- `attributes` (0x28) is a 32-bit `CA_*` bitfield; a unit's effective flags are
  class OR character. Most `skills` derive from these bits; a couple (General's
  Great Shield, Wyvern Knight's Pierce) are hardcoded by class id and supplied
  from a curated map.
- **Weapon locks** (`LOCK_0`..`LOCK_7`) are *permissions*: an item's `IA_LOCK_n`
  can only be wielded by a class/character with the matching `CA_LOCK_n`
  (e.g. `LOCK_3` = monster/dragon, `LOCK_4`/`LOCK_5` = Eirika/Ephraim personals).
- `weapon_ranks` combine class + character ranks; an item is usable when the
  unit's wexp ≥ its `required_rank` (`E/D/C/B/A/S` = `1/31/71/121/181/251`).

If you override a table address, verify the printed `address/stride/count`
yields sane names — overrunning the class table into `gItemData` produces
garbage entries.

### `all-chapters` — static ROM parse of every chapter (no emulator)

```bash
python extract.py all-chapters --rom data/fe8.gba --out outputs/chapters
```

Writes one `NN_<tag>.json` per chapter (60 real maps). Each has `index`,
`chapter` (authoritative identity), `internal_name`, `title_text_id`,
`objective`, `map`
(`w`, `h`, `[y][x]` terrain grid), a `position` reliability summary, and `units`
(faction, char/class + ids, `x`/`y`, `level`, `item_drop`, `items`, `ai`, …).

How it works:
- **Terrain** rebuilds the game's load path: `gChapterDataTable` →
  `gChapterDataAssetTable`, LZ77-decompress the main layer + tileset config,
  then `terrain[y][x] = tilesetTerrainLookup[baseTile >> 2]`.
- **Turn-1 units** come from running the chapter's opening events as the game
  does (`EventInterpreter`): calls, branches, unit loads, moves, removals, and
  given items such as Eirika's Rapier. Turn 1's scripted events for every phase
  are included. It assumes a new Normal-mode save, so Hard-only units are left
  out and party members have their default items. Results are then reconciled
  against labeled maps in `data/maps/labels/` (disable with
  `--no-label-reconcile`) to drop cutscene-only actors and fix displaced tiles.
- **Objectives** combine three sources: the goal type and text in
  `ROMChapterData` (`0x88`–`0x8E`), the events that end the chapter (seize tile,
  survive turns, `alternatives`), and `gDefeatTalkList` (boss and game-over
  characters). `type` is `seize` / `rout` / `survive` / `defeat_boss`.
  `survive_turns` counts full turns survived. `unplaced_char_ids` lists
  referenced characters not on the map at turn 1, such as a boss who arrives
  later: resolve these before simulating.
- `ai` decodes `UnitDefinition.ai[4]` into readable fields, including a
  high-level `behavior` slug (`active`, `attack_in_range`, `guard_tile`,
  `heal`, …) and `moves_toward_player`.

Caveats:
- **Trust `chapter`, not `internal_name`.** The ROM's `internalName` strings are
  off by one from the real chapter from index `0x0C` on. Both Chapter 11s
  (Eirika `0x3D`, Ephraim `0x3E`) sit at the end of the table (they have no
  world-map node), so extraction scans `0x3F` entries and skips gap slots.
- `position.confidence` is `high` / `medium` / `low`. **Hidden units** (parked
  off-map during the opening) are not statically recoverable — for exact tiles
  on a `low`-confidence map, use the live `chapter` snapshot. Native `ASMC`
  routines are skipped, random checks resolve to 0, and reinforcements after
  turn 1 aren't included. Terrain grids are always exact.

### `chapter` — live snapshot via the bridge

With the ROM running in mGBA (bridge loaded) and stopped at **turn 1 before
moving**:

```bash
python extract.py chapter --name ch01_border_mulan --objective Rout --out outputs/chapters
```

Writes `outputs/chapters/<name>.json` with `map` and per-faction `units`.
`--objective` is free text, since the live snapshot has no objective data; use
`all-chapters` for structured objectives.

---

## Live bridge

`fe8_state.lua` enumerates all four faction unit arrays and serves a JSON
snapshot on `127.0.0.1:8888`. GBA FE stores fully-computed current stats in a
fixed unit struct, so there's no stat formula to reconstruct.

**Setup:** open the ROM in mGBA → `Tools > Scripting… > File > Load script…` →
`scripts/fe8_state.lua` (log prints `listening on 127.0.0.1:8888`). Then:

```python
from fe8_bridge import FE8Bridge
with FE8Bridge() as bridge:
    state = bridge.read_state()   # send any line -> one JSON snapshot
```

The response is one newline-terminated JSON object:

```json
{
  "frame": 12345, "active_unit_id": 1,
  "map": { "w": 15, "h": 10,
           "terrain": [[1,1,5], ...],   // [y][x] terrain ids
           "unit":    [[0,0,1], ...] }, // [y][x] occupant index (0 = empty)
  "terrain_heal": [0,0, ...],           // heal amount per terrain id (65)
  "classes": [ {"class_id": 61, "move_cost": [...], "def": [...],
                "avo": [...], "res": [...]} ],   // dedup'd by class_id
  "units": { "blue": [ {"char_id": 1, "class_id": 61, "cur_hp": 24,
                        "x": 4, "y": 8, "move": 5, "str": 10, ...,
                        "items": [...], "weapon": {...}} ],
             "red": [...], "green": [...], "purple": [...] }
}
```

Notes: `move`/`con` are totals (class base + per-unit bonus, also exposed as
`*_bonus`); other stats are full current values. Items carry their `gItemData`
fields plus decoded `range_min`/`range_max` (`range_max == 0` = dynamic magic
range 1..Mag/2) and `is_weapon`. `map`/`classes`/`terrain_heal` are null off-map
(menus, world map). Sides for hostility/blocking: `{blue, green}` vs `{red, purple}`.

### `fe8_bridge.py` helpers

Turns raw state into the autoregressive action structure (destination → action
→ target+weapon):

- `reachable_tiles(state, unit)` — Dijkstra over class move costs (enemies
  block, allies may be passed but not stopped on) → `{(x,y): move_spent}`.
- `attackable_targets(state, unit, dest)` — `(target, weapon)` pairs hittable
  from a tile across all inventory weapons.
- `action_mask(state, unit)` — `{"move": {...}, "attacks": {dest: [...]}}`.
- `tile_defense_bonus` / `tile_avoid_bonus` / `tile_heal_amount`, plus
  `is_hostile`, `living_units`, `occupancy`, `build_class_tables`.
- `combat_stats(unit)` — standard FE8 formulas (Str/Mag share one stat):
  Atk = Str + Might; AS = Spd − max(0, Wt − Con); Hit = Hit + Skl×2 + Luk/2;
  Avo = AS×2 + Luk; Crit = Crit + Skl/2; CritAvo = Luk. Situational modifiers
  (triangle, supports, terrain) are omitted; returns `None` with no weapon.

---

## FE8 (U) reference

Unit arrays in EWRAM (`fireemblem8u` symbols), `struct Unit` stride `0x48`:

| Faction | Symbol             | Address      | Slots |
| ------- | ------------------ | ------------ | ----- |
| blue    | `gUnitArrayBlue`   | `0x0202BE4C` | 62    |
| red     | `gUnitArrayRed`    | `0x0202CFBC` | 50    |
| green   | `gUnitArrayGreen`  | `0x0202DDCC` | 20    |
| purple  | `gUnitArrayPurple` | `0x0202E36C` | 5     |

Key `Unit` offsets: `0x00` character ptr, `0x04` class ptr, `0x08` level,
`0x0B` index, `0x0C` state (u32; bit `0x04` dead, `0x08` not deployed),
`0x10/0x11` x/y, `0x12/0x13` max/cur HP, `0x14`–`0x1A` str/skl/spd/def/res/luk/con,
`0x1D` movement, `0x1E` inventory (5 × u16, low byte = item id, high = uses).

Tables: `gItemData` `0x08809B10` (stride `0x24`; `0x07` weapon type, `0x08`
attributes, `0x14` max uses, `0x15` might, `0x16` hit, `0x17` weight, `0x18`
crit, `0x1C` required rank, `0x20` wexp/use), `gCharacterData` `0x08803D64`,
`gClassData` `0x08807164` (`baseRanks[8]` at `0x14`/`0x2C` respectively).

Tips: change the `PORT` constant in `fe8_state.lua` if 8888 is taken; sanity-
check the item table (Iron Sword id `1` → might 5, hit 90, weight 5, crit 0).
