#!/usr/bin/env python3
"""Extraction tool for building a data-driven FE8 simulator.

Three subcommands across two data sources (ROM file vs live emulator):

  * ``tables`` -- parses static data tables straight out of a FE8 (U) ROM file
    (no emulator needed): ClassData (with each class's resolved terrain
    movement/def/avoid/res tables), ItemData, and CharacterData. Encoded byte
    ids are annotated with decomp names via ``fe8_names``.

  * ``all-chapters`` -- statically reconstructs every chapter's terrain grid
    (LZ77-decompressed map layer + tileset terrain lookup), initial unit
    placements (UnitDefinition arrays loaded by the opening event), and
    objective, writing one JSON per chapter. No emulator needed.

  * ``chapter`` -- snapshots the *currently loaded* chapter over the live
    ``fe8_state.lua`` bridge: terrain-type grid, dimensions, and initial unit
    placements for every faction. Run it once per chapter, at turn 1 before
    moving, to build a per-chapter corpus.

ROM addresses default to vanilla FE8 US ([BE8E]); override with --*-addr flags
for other regions or ROM hacks. See EXTRACTION_README.md for the workflow.
"""

from __future__ import annotations

import argparse
import glob
import json
import operator
import os
import re
from typing import Any, Callable, Dict, List, Optional

import fe8_names as names

ROM_BASE = 0x08000000
TERRAIN_COUNT = 0x41  # 65 terrain types

# (address, stride, count) for vanilla FE8 (U). ClassData and CharacterData use
# the FEGBA `table[id - 1]` convention (entry j holds data for id j+1; there is
# no stored entry for id 0), so their counts are one less than the id maxima
# and each entry's real id is read from its `number` field. ItemData is indexed
# directly (`table[id]`, entry 0 = ITEM_NONE). Counts match the exact table gaps.
DEFAULT_CHARACTERS = (0x08803D64, 0x34, 0x100)
DEFAULT_CLASSES = (0x08807164, 0x54, 0x7F)
DEFAULT_ITEMS = (0x08809B10, 0x24, 0xCE)

# `TerrainTable_HealAmount` (vanilla FE8 US): u8[0x41] indexed by terrain id,
# the fraction/amount of max HP a tile restores at turn start (0 = no healing).
# This is the one per-terrain effect not stored in the ClassData terrain tables.
DEFAULT_TERRAIN_HEAL = 0x0880C744

# Chapter data (vanilla FE8 US). `gChapterDataTable` is an array of
# `struct ROMChapterData` (stride 0x94); `gChapterDataAssetTable` is a flat
# array of asset pointers that the chapter's ChapterMap ids index into.
#
# Count is 0x3F, not 44: the story block (0x00-0x23), Tower of Valni (0x24-0x2B),
# Lagdou Ruins (0x2E-0x37), and the two "in-transit" Chapter 11s are all real
# maps. Both Chapter 11s (Eirika "Creeping Darkness" @0x3D, Ephraim "Phantom
# Ship" @0x3E) sit at the END of the table -- they have no world-map node and
# occur while traveling, so the ROM stores them out of sequence. Their ROM
# `internalName` strings are "E10x"/"I10x". Reading only 44 entries misses them.
DEFAULT_CHAPTERS = (0x088B0890, 0x94, 0x3F)
CHAPTER_ASSET_TABLE = 0x088B363C

# Canonical chapter identity per gChapterDataTable index, from the fireemblem8u
# `enum chapter_idx`. This is authoritative and fixes a subtle trap: the ROM's
# `internalName` strings are naively sequential ("E09,E10,E11,E12,...") and DO
# NOT skip Chapter 11, so from index 0x0C on every string is off by one vs the
# real chapter (the entry the ROM labels "E11" is actually Ch12; "E20"/"E20B"
# are actually Ch21/Ch21x, the two-part finale). The true Chapter 11s live at
# 0x3D/0x3E. Indices absent here (0x2C, 0x2D, 0x3A, gaps) are unused slots.
CANONICAL_CHAPTERS = {
    0x00: ("Prologue", "Prologue: The Fall of Renais"),
    0x01: ("Ch1", "Ch1: Escape!"),
    0x02: ("Ch2", "Ch2: The Protected"),
    0x03: ("Ch3", "Ch3: The Bandits of Borgo"),
    0x04: ("Ch4", "Ch4: Ancient Horrors"),
    0x05: ("Ch5x", "Ch5x: Unbroken Heart"),
    0x06: ("Ch5", "Ch5: The Empire's Reach"),
    0x07: ("Ch6", "Ch6: Victims of War"),
    0x08: ("Ch7", "Ch7: Waterside Renvall"),
    0x09: ("Ch8", "Ch8: It's a Trap!"),
    0x0A: ("E9", "Eirika Ch9: Distant Blade"),
    0x0B: ("E10", "Eirika Ch10: Revolt at Carcino"),
    0x0C: ("E12", "Eirika Ch12: Village of Silence"),
    0x0D: ("E13", "Eirika Ch13: Hamill Canyon"),
    0x0E: ("E14", "Eirika Ch14: Queen of White Dunes"),
    0x0F: ("E15", "Eirika Ch15: Scorched Sand"),
    0x10: ("E16", "Eirika Ch16: Ruled by Madness"),
    0x11: ("E17", "Eirika Ch17: River of Regrets"),
    0x12: ("E18", "Eirika Ch18: Two Faces of Evil"),
    0x13: ("E19", "Eirika Ch19: Last Hope"),
    0x14: ("E20", "Eirika Ch20: Darkling Woods"),
    0x15: ("E21", "Eirika Ch21: Sacred Stone (Finale pt1)"),
    0x16: ("E21x", "Eirika Ch21x: Sacred Stone (Finale pt2)"),
    0x17: ("I9", "Ephraim Ch9: Fort Rigwald"),
    0x18: ("I10", "Ephraim Ch10: Turning Traitor"),
    0x19: ("I12", "Ephraim Ch12: Landing at Taizel"),
    0x1A: ("I13", "Ephraim Ch13: Fluorspar's Oath"),
    0x1B: ("I14", "Ephraim Ch14: Father and Son"),
    0x1C: ("I15", "Ephraim Ch15: Scorched Sand"),
    0x1D: ("I16", "Ephraim Ch16: Ruled by Madness"),
    0x1E: ("I17", "Ephraim Ch17: River of Regrets"),
    0x1F: ("I18", "Ephraim Ch18: Two Faces of Evil"),
    0x20: ("I19", "Ephraim Ch19: Last Hope"),
    0x21: ("I20", "Ephraim Ch20: Darkling Woods"),
    0x22: ("I21", "Ephraim Ch21: Sacred Stone (Finale pt1)"),
    0x23: ("I21x", "Ephraim Ch21x: Sacred Stone (Finale pt2)"),
    0x24: ("T1", "Tower of Valni 1"),
    0x25: ("T2", "Tower of Valni 2"),
    0x26: ("T3", "Tower of Valni 3"),
    0x27: ("T4", "Tower of Valni 4"),
    0x28: ("T5", "Tower of Valni 5"),
    0x29: ("T6", "Tower of Valni 6"),
    0x2A: ("T7", "Tower of Valni 7"),
    0x2B: ("T8", "Tower of Valni 8"),
    0x2E: ("R1", "Lagdou Ruins 1"),
    0x2F: ("R2", "Lagdou Ruins 2"),
    0x30: ("R3", "Lagdou Ruins 3"),
    0x31: ("R4", "Lagdou Ruins 4"),
    0x32: ("R5", "Lagdou Ruins 5"),
    0x33: ("R6", "Lagdou Ruins 6"),
    0x34: ("R7", "Lagdou Ruins 7"),
    0x35: ("R8", "Lagdou Ruins 8"),
    0x36: ("R9", "Lagdou Ruins 9"),
    0x37: ("R10", "Lagdou Ruins 10"),
    0x38: ("CastleFrelia", "Castle Frelia"),
    0x39: ("MalkaenCoast", "Malkaen Coast"),
    0x3D: ("E11", "Eirika Ch11: Creeping Darkness"),
    0x3E: ("I11", "Ephraim Ch11: Phantom Ship"),
}

# Map each canonical chapter tag (the CANONICAL_CHAPTERS value[0]) to the id of
# its labeled-map image under data/maps/labels/<id>.json. Those label files --
# derived from the serenesforest highlight maps -- are the ground truth for
# which tiles actually hold a unit at turn 1, split by faction (player / enemy /
# ally). `all-chapters` uses them to drop cutscene-only actors and fix the tiles
# of units a cutscene displaced (see reconcile_units_with_labels). Chapters with
# no labeled map (Tower of Valni, Lagdou Ruins, Castle Frelia, Malkaen Coast,
# debug maps) are intentionally absent and simply skip reconciliation. Both
# routes of a shared late-game map (Ch17-21x) point at the same single label id.
CHAPTER_TO_MAP = {
    "Prologue": "0", "Ch1": "1", "Ch2": "2", "Ch3": "3", "Ch4": "4",
    "Ch5x": "5x", "Ch5": "5", "Ch6": "6", "Ch7": "7", "Ch8": "8",
    "E9": "9a", "E10": "10a", "E11": "11a", "E12": "12a", "E13": "13a",
    "E14": "14a", "E15": "15a", "E16": "16a", "E17": "17", "E18": "18",
    "E19": "19", "E20": "20", "E21": "21", "E21x": "21x",
    "I9": "9b", "I10": "10b", "I11": "11b", "I12": "12b", "I13": "13b",
    "I14": "14b", "I15": "15b", "I16": "16b", "I17": "17", "I18": "18",
    "I19": "19", "I20": "20", "I21": "21", "I21x": "21x",
}

# data/maps/labels lives at the repo root; resolve it relative to this file so
# the default works regardless of the caller's working directory.
_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LABELS_DIR = os.path.normpath(
    os.path.join(_SCRIPT_DIR, "..", "..", "data", "maps", "labels"))

# struct ROMChapterData offsets.
CH_INTERNAL_NAME = 0x00   # const char*
CH_TILE_CONFIG_ID = 0x07  # -> asset table (compressed tileset config)
CH_MAIN_LAYER_ID = 0x08   # -> asset table (compressed map tile layer)
CH_EVENT_DATA_ID = 0x74   # -> asset table (ChapterEventGroup*)
CH_TITLE_TEXT_ID = 0x70   # u16 text id
CH_OBJECTIVE_TEXT_ID = 0x88  # u16 text id (status screen, e.g. "Defeat O'Neill")
CH_GOAL_TEXT_ID = 0x8A    # u16 text id (goal window, e.g. "Defeat boss")
CH_GOAL_TYPE = 0x8C       # u8 GOAL_TYPE_* -> GOAL_TYPES
CH_PROTECT_CHAR_ID = 0x8E # u8 character id, 0 = none

# struct ChapterEventGroup: script pointers; beginningSceneEvents loads the
# chapter's initial units (player/enemy/ally) via LOU commands.
CEG_TURN_EVENTS = 0x00
CEG_LOCATION_EVENTS = 0x08
CEG_MISC_EVENTS = 0x0C
CEG_PLAYER_UNITS = 0x28
CEG_ENCOUNTER_ENEMIES = 0x3C
CEG_BEGINNING_SCENE = 0x48
CEG_ENDING_SCENE = 0x4C

# Event script commands: u16 code = command << 8 | length in u16s << 4 | sub-command
# (fireemblem8u enums event_cmd_idx and event_sub_cmd_idx).
EV_END = 0x01             # sub 0 (ENDA) returns, sub 1 (ENDB) ends everything
EV_FLAG_SET = 0x02
EV_FLAG_CHECK = 0x03
EV_RANDOM = 0x04
EV_SET_SLOT = 0x05
EV_SLOT_OP = 0x06
EV_QUEUE_OP = 0x07
EV_LABEL_CODE = 0x0820
EV_GOTO = 0x09
EV_CALL = 0x0A
EV_BRANCH = 0x0C          # sub: BEQ, BNE, BGE, BGT, BLE, BLT
EV_CHECK_GAME = 0x19
EV_LOAD_CONFIG = 0x2B
EV_LOAD_UNITS = 0x2C
EV_CHECK_AT = 0x2E
EV_MOVE = 0x2F
EV_SPAWN = 0x32
EV_CHECK_UNIT = 0x33
EV_UNIT_STATE = 0x34
EV_CHECK_AREA = 0x36
EV_GIVE_ITEM = 0x37       # sub 0 gives the item in slot 3
EV_PREP_SCREEN = 0x3E

SLOT_OPS = (operator.add, operator.sub, operator.mul, operator.floordiv, operator.mod,
            operator.and_, operator.or_, operator.xor, operator.lshift, operator.rshift)
SVAL_COORD_SLOT = 0x0B    # slot B: packed (x, y)
EIRIKA_ID, EPHRAIM_ID = 0x01, 0x0F
CHAR_LEADER = 0x0000      # character argument: the route's lord
CHAR_AT_SLOT_B = 0xFFFE   # character argument: the unit standing at slot B
CHAR_IN_SLOT_2 = 0xFFFD   # character argument: the id held in slot 2

MOVE_TO, MOVE_ONTO, MOVE_STEP, MOVE_DEFINED = range(4)
MOVE_DIRECTIONS = ((-1, 0), (1, 0), (0, 1), (0, -1))

STATE_HIDE, STATE_REVEAL = 0x0, 0x1
STATE_FACTIONS = {0x2: "blue", 0x3: "green", 0x4: "red"}
STATE_SET_DEPLOYED = 0x8
STATE_CLEAR_BLUE, STATE_CLEAR_GREEN, STATE_CLEAR_RED = 0xA, 0xB, 0xC
STATE_REMOVE = (0xD, 0xE, 0xF)

INVENTORY_SIZE = 5
GENERIC_CHAR_BASE = 0x80  # charId >= this = reusable autofill minion (dups allowed)
UNITDEF_STRIDE = 0x14     # struct UnitDefinition size

# struct UnitDefinition fields past the packed position word (offset 0x04):
#   0x07 u8  redaCount   -- number of REDA move-script entries for this unit
#   0x08 u32 redas       -- pointer to that REDA array (0 if redaCount == 0)
UNITDEF_REDA_COUNT = 0x07
UNITDEF_REDA_PTR = 0x08

# struct REDA (include/muctrl.h): one movement waypoint, 8 bytes as laid out in
# ROM. Bytes 0-2 pack three 6-bit bitfields (x, y, flags); byte 3 is `a` (a
# move-dependency character id, e.g. 0x46 = Breguet: "wait for this unit before
# moving"); bytes 4-5 are `b` (u16, 0xFFFF = no dependency) and bytes 6-7 are
# `delayFrames`. x/y live in the low bits of the first u32, so masking that word
# is layout-safe. A unit's real turn-1 tile is the LAST waypoint's (x, y) -- see
# the position note on `_parse_unit_def`.
REDA_STRIDE = 0x08

# --- Objectives --------------------------------------------------------------
GOAL_TYPES = {0: "seize", 1: "rout", 2: "survive", 3: "defeat_boss"}

# Event-list entries (gEventListCmdInfoTable): u16 command, u16 flag set when it
# fires, u32 script, then command-specific arguments. Lengths are in u32 words.
EVENT_LIST_LENGTHS = (1, 3, 3, 4, 4, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 4, 4)
EVENT_CMD_FLAG = 0x01     # u32 flag to test
EVENT_CMD_TURN = 0x02     # u8 first turn, u8 last turn, u16 faction
EVENT_CMD_LOCATION = 0x05 # u8 x, u8 y, u16 tile command
TILE_COMMAND_SEIZE = 0x11
TURN_PHASES = (0x00, 0x80, 0x40)  # player, enemy, other

# Event flags (include/constants/event-flags.h).
EVFLAG_DEFEAT_BOSS = 0x02
EVFLAG_WIN = 0x03
EVFLAG_DEFEAT_ALL = 0x06
EVFLAG_GAMEOVER = 0x65

# gDefeatTalkList: struct DefeatTalkEnt { u16 pid; u8 route, chapter; u16 flag,
# msg; u32 event }, terminated by pid 0xFFFF. When a character dies the engine
# sets `flag`, which is how a boss kill or a lord's death ends the chapter.
DEFEAT_TALK_TABLE = 0x089ECD4C
DEFEAT_TALK_STRIDE = 0x0C
ANY_CHAPTER = 0xFF
EIRIKA_ONLY_CHAPTERS = {*range(0x00, 0x05), *range(0x06, 0x09), *range(0x0A, 0x0F), 0x3D}
EPHRAIM_ONLY_CHAPTERS = {0x05, *range(0x17, 0x1C), 0x3E}

# Huffman-compressed text: gMsgTable (u32 pointer per text id) and its tree.
# A tree node is u16 left, u16 right; a leaf has bit 31 set and 1-2 characters.
TEXT_TABLE = 0x0815D48C
TEXT_TREE = 0x0815A72C
TEXT_TREE_ROOT_PTR = 0x0815D488

FACTION_NAMES = {0: "blue", 1: "green", 2: "red", 3: "purple"}

# --- Enemy AI interpretation -------------------------------------------------
# A UnitDefinition's ai[4] bytes (offset 0x10) drive enemy behaviour. ai[0]
# indexes gAi1ScriptTable (the combat doctrine: how/whether the unit fights)
# and ai[1] indexes gAi2ScriptTable (the movement doctrine: whether and how it
# approaches targets). ai[2]/ai[3] are a config bitmask. Value meanings are
# from the FEU "Official FE8 AI Documentation" thread and the Event Assembler
# standard library (AI_Helpers.h); verified against the decomp gAi1/2 tables.
AI1_NAMES = {
    0x00: "act_in_range",       # move within range and act, 100%
    0x01: "act_in_range_80",    # as 0x00, 80% (else waits that turn)
    0x02: "act_in_range_50",    # as 0x00, 50%
    0x03: "act_in_place",       # act only without moving, 100%
    0x04: "act_in_place_80",
    0x05: "act_in_place_50",
    0x06: "no_action",          # never initiates combat
    0x07: "spare_natasha",      # act, but never attack Natasha
    0x08: "spare_char_fc",
    0x09: "spare_char_0",
    0x0A: "attack_only_if_deployed",
    0x0B: "act_in_range",       # duplicate of 0x00
    0x0C: "attack_if_close",    # act only if a foe is within Mov/2 + range
    0x0D: "move_with_leader",   # act once the unit's leader has a target
    0x0E: "heal_injured_allies",
    0x0F: "staff_then_act_in_place",
    0x10: "steal_then_escape",
    0x11: "pick_locks_steal",
    0x12: "spare_char_variant",
    0x13: "spare_char_variant",
    0x14: "demon_king_action",  # nightmare/summon, then act_in_range
}
AI2_NAMES = {
    0x00: "pursue",             # move toward foes; stop if blocked
    0x01: "pursue_except_char_0",
    0x02: "pursue_except_char_0",
    0x03: "no_move",            # hold position
    0x04: "loot_then_pursue",   # raid villages/chests, then pursue
    0x05: "loot_then_escape",
    0x06: "approach_if_reachable_in_two_turns",
    0x07: "approach_if_reachable_in_two_turns",
    0x08: "no_move",
    0x09: "random_move",
    0x0A: "move_to_eirika",
    0x0B: "move_to_ephraim",
    0x0C: "escape",             # flee to an escape point
    0x0D: "move_to_throne",
    0x0E: "attack_walls",
    0x0F: "pursue_close_as_possible",
    0x10: "move_to_area",
    0x11: "wait_then_loot",
    0x12: "wait_then_pursue",
}

# High-level behaviour slug for a (ai1, ai2) pair -- the single most useful
# label for an RL/PCG consumer. Keyed by the vanilla/EA-stdlib combos; anything
# else is synthesised by `_interpret_ai` from the movement doctrine (ai2).
AI_BEHAVIOR_PRESETS = {
    (0x00, 0x00): "active",          # pursue the nearest foe and attack
    (0x00, 0x03): "attack_in_range", # hold, but attack anything that enters range
    (0x03, 0x03): "guard_tile",      # never move; only strike adjacent/in-range foes
    (0x06, 0x03): "do_nothing",
    (0x00, 0x04): "raid_villages",
    (0x03, 0x04): "raid_villages",
    (0x00, 0x0C): "escape",
    (0x06, 0x0C): "escape",
}

# ai2 doctrines that mean "this unit stays put" (vs. moving toward the player).
AI2_STATIONARY = {0x03, 0x08}

ITYPE_NAMES = {
    0: "SWORD", 1: "LANCE", 2: "AXE", 3: "BOW", 4: "STAFF", 5: "ANIMA",
    6: "LIGHT", 7: "DARK", 8: "BALLISTA", 9: "ITEM", 10: "DRAGON",
    11: "MONSTER", 12: "DANCE",
}

# Effective damage (ComputeBattleUnitAttack, bmbattle.c). ItemData+0x10 points to a
# 0-terminated list of class ids. Might plus the weapon-triangle bonus is tripled
# against them, or doubled for the items the battle code hardcodes here:
# Excalibur, Sieglinde, Ivaldi, Vidofnir, Audhulma, Siegmund, Garm, Nidhogg.
EFFECTIVE_X2_ITEMS = {0x3E, 0x85, 0x87, 0x8E, 0x91, 0x92, 0x93, 0x94}
# ItemEffectiveness_Flier and _FlierAndMonsters: a target carrying an item with
# NEGATE_FLYING (Delphi Shield) ignores weapons that use either of these lists.
FLIER_EFFECTIVE_LISTS = {0x088ADF2A, 0x088ADEF1}

# ItemData.attributes bits (include/bmitem.h). The LOCK_n bits mark a weapon as
# restricted: only a unit whose class/character carries the matching CA_LOCK_n
# attribute may wield it (e.g. the Wo Dao is IA_LOCK_2, usable by myrmidon-line
# classes; monster weapons are IA_LOCK_3).
IA_FLAGS = [
    (1 << 0, "WEAPON"), (1 << 1, "MAGIC"), (1 << 2, "STAFF"),
    (1 << 3, "UNBREAKABLE"), (1 << 4, "UNSELLABLE"), (1 << 5, "BRAVE"),
    (1 << 6, "MAGICDAMAGE"), (1 << 7, "UNCOUNTERABLE"), (1 << 8, "REVERTTRIANGLE"),
    (1 << 9, "HAMMERNE"), (1 << 10, "LOCK_3"), (1 << 11, "LOCK_1"), (1 << 12, "LOCK_2"),
    (1 << 13, "LOCK_0"), (1 << 14, "NEGATE_FLYING"), (1 << 15, "NEGATE_CRIT"),
    (1 << 16, "UNUSABLE"), (1 << 17, "NEGATE_DEFENSE"), (1 << 18, "LOCK_4"),
    (1 << 19, "LOCK_5"), (1 << 20, "LOCK_6"), (1 << 21, "LOCK_7"),
]

# Character/Class attributes (CA_* bits, include/bmunit.h). Shared flag set:
# a unit's effective attributes are its class's OR'd with its character's.
CA_FLAGS = [
    (1 << 0, "MOUNTEDAID"), (1 << 1, "CANTO"), (1 << 2, "STEAL"), (1 << 3, "THIEF"),
    (1 << 4, "DANCE"), (1 << 5, "PLAY"), (1 << 6, "CRITBONUS"), (1 << 7, "BALLISTAE"),
    (1 << 8, "PROMOTED"), (1 << 9, "SUPPLY"), (1 << 10, "MOUNTED"), (1 << 11, "WYVERN"),
    (1 << 12, "PEGASUS"), (1 << 13, "LORD"), (1 << 14, "FEMALE"), (1 << 15, "BOSS"),
    (1 << 16, "LOCK_1"), (1 << 17, "LOCK_2"), (1 << 18, "LOCK_3"), (1 << 19, "MAXLEVEL10"),
    (1 << 20, "UNSELECTABLE"), (1 << 21, "TRIANGLEATTACK_PEGASI"),
    (1 << 22, "TRIANGLEATTACK_ARMORS"), (1 << 24, "NEGATE_LETHALITY"), (1 << 25, "ASSASSIN"),
    (1 << 26, "MAGICSEAL"), (1 << 27, "SUMMON"), (1 << 28, "LOCK_4"), (1 << 29, "LOCK_5"),
    (1 << 30, "LOCK_6"), (1 << 31, "LOCK_7"),
]

# baseRanks[8] are indexed by weapon type (ITYPE order).
WEAPON_TYPE_ORDER = ["sword", "lance", "axe", "bow", "staff", "anima", "light", "dark"]

# Weapon-exp point thresholds (WPN_EXP_*) map an accumulated wexp value to the
# usable weapon rank. baseRanks and ItemData.weaponRank both use this encoding
# (descending so the first match wins).
WEXP_THRESHOLDS = [(251, "S"), (181, "A"), (121, "B"), (71, "C"), (31, "D"), (1, "E")]

AFFINITY_NAMES = {
    1: "FIRE", 2: "THUNDER", 3: "WIND", 4: "ICE", 5: "DARK", 6: "LIGHT", 7: "ANIMA",
}

# Class combat skills. Most FE8 class abilities are data-driven via CA_* bits
# (mapped here to readable skill names); the rest (Great Shield, Pierce) are
# hardcoded by class id in the battle code with no ROM-table representation, so
# they are supplied from this curated map keyed by class name.
CA_SKILL_NAMES = [
    (1 << 6, "Critical +15"),   # CA_CRITBONUS (swordmaster, berserker)
    (1 << 25, "Silencer"),      # CA_ASSASSIN
    (1 << 27, "Summon"),        # CA_SUMMON
]
CLASS_SKILLS = {
    "GENERAL": ["Great Shield"], "GENERAL_F": ["Great Shield"],
    "WYVERN_KNIGHT": ["Pierce"], "WYVERN_KNIGHT_F": ["Pierce"],
}


def _class_skills(class_name: str, attributes: int) -> List[str]:
    skills = list(CLASS_SKILLS.get(class_name, []))
    for bit, name in CA_SKILL_NAMES:
        if attributes & bit and name not in skills:
            skills.append(name)
    return skills


# ---------------------------------------------------------------------------
# ROM reader
# ---------------------------------------------------------------------------
class Rom:
    def __init__(self, data: bytes) -> None:
        self.data = data

    def _off(self, addr: int) -> int:
        off = addr - ROM_BASE
        if off < 0 or off >= len(self.data):
            raise IndexError(f"address {addr:#010x} outside ROM (size {len(self.data)})")
        return off

    def u8(self, addr: int) -> int:
        return self.data[self._off(addr)]

    def s8(self, addr: int) -> int:
        v = self.u8(addr)
        return v - 0x100 if v >= 0x80 else v

    def u16(self, addr: int) -> int:
        o = self._off(addr)
        return self.data[o] | (self.data[o + 1] << 8)

    def u32(self, addr: int) -> int:
        o = self._off(addr)
        return int.from_bytes(self.data[o:o + 4], "little")

    def in_rom(self, addr: int) -> bool:
        return ROM_BASE <= addr < ROM_BASE + len(self.data)

    def s8_table(self, ptr_addr: int, n: int = TERRAIN_COUNT) -> Optional[List[int]]:
        """Follow a pointer stored at ptr_addr and read n signed bytes."""
        ptr = self.u32(ptr_addr)
        if not self.in_rom(ptr):
            return None
        return [self.s8(ptr + i) for i in range(n)]

    def lz77(self, addr: int) -> Optional[bytes]:
        """Decompress GBA BIOS LZ77 (LZ10) data at a ROM address.

        Header: byte 0 = 0x10, bytes 1-3 = decompressed size (LE). Then flag
        bytes (MSB first): a 1-bit means a (length, disp) back-reference pair.
        """
        if not self.in_rom(addr):
            return None
        o = self._off(addr)
        if self.data[o] != 0x10:
            return None
        size = self.u32(addr) >> 8
        out = bytearray()
        i = o + 4
        n = len(self.data)
        while len(out) < size and i < n:
            flags = self.data[i]
            i += 1
            for bit in range(8):
                if len(out) >= size:
                    break
                if flags & (0x80 >> bit):
                    if i + 1 >= n:
                        return bytes(out)
                    b0, b1 = self.data[i], self.data[i + 1]
                    i += 2
                    count = (b0 >> 4) + 3
                    disp = (((b0 & 0xF) << 8) | b1) + 1
                    if disp > len(out):
                        return bytes(out)
                    for _ in range(count):
                        out.append(out[-disp])
                else:
                    if i >= n:
                        break
                    out.append(self.data[i])
                    i += 1
        return bytes(out)


def _decode_flags(value: int) -> List[str]:
    return [name for bit, name in IA_FLAGS if value & bit]


def _decode_ca(value: int) -> List[str]:
    return [name for bit, name in CA_FLAGS if value & bit]


def _wexp_letter(wexp: int) -> str:
    for threshold, letter in WEXP_THRESHOLDS:
        if wexp >= threshold:
            return letter
    return "-"


def _base_ranks(rom: "Rom", addr: int) -> Dict[str, Dict[str, int]]:
    """Read baseRanks[8] as {weapon_type: {wexp, rank}} keyed by weapon type."""
    out: Dict[str, Dict[str, int]] = {}
    for i, wtype in enumerate(WEAPON_TYPE_ORDER):
        wexp = rom.u8(addr + i)
        if wexp:
            out[wtype] = {"wexp": wexp, "rank": _wexp_letter(wexp)}
    return out


def _decode_range(encoded: int) -> Dict[str, int]:
    # min = high nibble, max = low nibble; low nibble 0 => dynamic magic range.
    return {"range_min": (encoded >> 4) & 0xF, "range_max": encoded & 0xF}


# ---------------------------------------------------------------------------
# Table parsers
# ---------------------------------------------------------------------------
def parse_classes(rom: Rom, addr: int, stride: int, count: int) -> List[Dict[str, Any]]:
    out = []
    for i in range(count):
        b = addr + i * stride
        cid = rom.u8(b + 0x04)  # authoritative id (table uses the id-1 convention)
        attrs = rom.u32(b + 0x28)
        cname = names.class_name(cid)
        # NOTE: ClassData offset 0x05 is an FE7-legacy single-promotion pointer.
        # It is unreliable in FE8 (lists only one branch, and holds garbage for
        # promoted/non-promoting classes), so it is intentionally NOT emitted.
        # FE8's real branching promotions live in the separate `gPromoJidLut`
        # table (u8[class][2]); extract that if promotion actions are needed.
        out.append({
            "id": cid,
            "name": cname,
            "name_text_id": rom.u16(b + 0x00),
            "base_mov": rom.s8(b + 0x12),
            "base_con": rom.s8(b + 0x11),
            "bases": {
                "hp": rom.s8(b + 0x0B), "pow": rom.s8(b + 0x0C), "skl": rom.s8(b + 0x0D),
                "spd": rom.s8(b + 0x0E), "def": rom.s8(b + 0x0F), "res": rom.s8(b + 0x10),
            },
            "maxes": {
                "hp": rom.s8(b + 0x13), "pow": rom.s8(b + 0x14), "skl": rom.s8(b + 0x15),
                "spd": rom.s8(b + 0x16), "def": rom.s8(b + 0x17), "res": rom.s8(b + 0x18),
                "con": rom.s8(b + 0x19),
            },
            "growths": {
                "hp": rom.s8(b + 0x1B), "pow": rom.s8(b + 0x1C), "skl": rom.s8(b + 0x1D),
                "spd": rom.s8(b + 0x1E), "def": rom.s8(b + 0x1F), "res": rom.s8(b + 0x20),
                "lck": rom.s8(b + 0x21),
            },
            "attributes": attrs,
            "attribute_flags": _decode_ca(attrs),
            "skills": _class_skills(cname, attrs),
            # Usable weapon ranks for this class (baseRanks[8] at 0x2C).
            "weapon_ranks": _base_ranks(rom, b + 0x2C),
            # Resolved per-terrain-type tables (65 entries; -1 = impassable/none)
            "move_cost": rom.s8_table(b + 0x38),
            "terrain_avoid": rom.s8_table(b + 0x44),
            "terrain_defense": rom.s8_table(b + 0x48),
            "terrain_resistance": rom.s8_table(b + 0x4C),
        })
    return out


def _item_effectiveness(rom: Rom, item_id: int, list_ptr: int) -> Dict[str, Any]:
    ids: List[int] = []
    addr = list_ptr
    while rom.in_rom(addr) and rom.u8(addr):
        if rom.u8(addr) not in ids:
            ids.append(rom.u8(addr))
        addr += 1
    return {
        "effective_class_ids": ids,
        "effective_classes": [names.class_name(c) for c in ids],
        "effective_multiplier": (2 if item_id in EFFECTIVE_X2_ITEMS else 3) if ids else 1,
        "effective_negated_by": ("NEGATE_FLYING" if list_ptr in FLIER_EFFECTIVE_LISTS
                                 else None),
    }


def parse_items(rom: Rom, addr: int, stride: int, count: int) -> List[Dict[str, Any]]:
    out = []
    for i in range(count):
        b = addr + i * stride
        attrs = rom.u32(b + 0x08)
        wtype = rom.u8(b + 0x07)
        entry = {
            "id": i,
            "name": names.item_name(i),
            "name_text_id": rom.u16(b + 0x00),
            "desc_text_id": rom.u16(b + 0x02),
            "weapon_type": wtype,
            "weapon_type_name": ITYPE_NAMES.get(wtype, str(wtype)),
            "attributes": attrs,
            "attribute_flags": _decode_flags(attrs),
            "is_weapon": bool(attrs & (1 << 0)),
            "is_staff": bool(attrs & (1 << 2)),
            "is_magic": bool(attrs & (1 << 1)),
            "max_uses": rom.u8(b + 0x14),
            "might": rom.u8(b + 0x15),
            "hit": rom.u8(b + 0x16),
            "weight": rom.u8(b + 0x17),
            "crit": rom.u8(b + 0x18),
            "cost_per_use": rom.u16(b + 0x1A),
            # weapon-exp points required to wield (same encoding as baseRanks);
            # compare against a unit's accumulated wexp for that weapon type.
            "required_rank": rom.u8(b + 0x1C),
            "required_rank_letter": _wexp_letter(rom.u8(b + 0x1C)),
            "weapon_exp_gain": rom.u8(b + 0x20),
        }
        entry.update(_decode_range(rom.u8(b + 0x19)))
        entry.update(_item_effectiveness(rom, i, rom.u32(b + 0x10)))
        out.append(entry)
    return out


def parse_characters(rom: Rom, addr: int, stride: int, count: int) -> List[Dict[str, Any]]:
    out = []
    for i in range(count):
        b = addr + i * stride
        chid = rom.u8(b + 0x04)  # authoritative id (table uses the id-1 convention)
        default_class = rom.u8(b + 0x05)
        affinity = rom.u8(b + 0x09)
        out.append({
            "id": chid,
            "name": names.character_name(chid),
            "name_text_id": rom.u16(b + 0x00),
            "default_class": default_class,
            "default_class_name": names.class_name(default_class),
            "affinity": affinity,
            "affinity_name": AFFINITY_NAMES.get(affinity),
            "base_level": rom.s8(b + 0x0B),
            "bases": {
                "hp": rom.s8(b + 0x0C), "pow": rom.s8(b + 0x0D), "skl": rom.s8(b + 0x0E),
                "spd": rom.s8(b + 0x0F), "def": rom.s8(b + 0x10), "res": rom.s8(b + 0x11),
                "lck": rom.s8(b + 0x12), "con": rom.s8(b + 0x13),
            },
            "growths": {
                "hp": rom.u8(b + 0x1C), "pow": rom.u8(b + 0x1D), "skl": rom.u8(b + 0x1E),
                "spd": rom.u8(b + 0x1F), "def": rom.u8(b + 0x20), "res": rom.u8(b + 0x21),
                "lck": rom.u8(b + 0x22),
            },
            "attributes": rom.u32(b + 0x28),
            "attribute_flags": _decode_ca(rom.u32(b + 0x28)),
            # Personal weapon-rank bonuses (baseRanks[8] at 0x14), added on top
            # of the unit's class ranks to determine usable weapons.
            "weapon_ranks": _base_ranks(rom, b + 0x14),
        })
    return out


# ---------------------------------------------------------------------------
# Subcommand: tables
# ---------------------------------------------------------------------------
def _write_json(path: str, obj: Any) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)
    print(f"wrote {path}")


def build_terrain_table(class_entries: List[Dict[str, Any]], rom: Rom,
                        heal_addr: int) -> Dict[str, Any]:
    """Consolidate all per-terrain behaviour into one terrain-indexed table.

    The ClassData terrain tables (avoid/defense/resistance/move_cost) are stored
    redundantly on every class; this transposes them into one entry per terrain
    id plus:
      * `avoid`/`defense` -- the GROUND-unit bonus. 17 flier classes (listed in
        `flier_class_ids`) use an all-zero avoid/defense table, i.e. fliers get
        no terrain avoid/defense; apply that as a rule for those classes.
      * `resistance` -- identical for every class, so a single value is exact.
      * `healing` -- from `TerrainTable_HealAmount` (not in ClassData at all).
      * move cost -- classes collapse to a handful of movement profiles, emitted
        once in `movement_groups` (keyed by a representative class) with a
        `class_movement_group` map; cost[terrain_id] == -1 means impassable.
    """
    import collections

    def dominant(key: str) -> List[int]:
        c = collections.Counter(tuple(e[key]) for e in class_entries if e.get(key))
        return list(c.most_common(1)[0][0])

    avoid, defense, resist = dominant("terrain_avoid"), dominant("terrain_defense"), \
        dominant("terrain_resistance")
    heal = [rom.u8(heal_addr + i) for i in range(TERRAIN_COUNT)]
    flier_ids = sorted(e["id"] for e in class_entries
                       if e.get("terrain_avoid") and set(e["terrain_avoid"]) == {0})

    # Group classes by identical move-cost profile; name each group after its
    # lowest-id member (a stable, unique, human-readable key).
    by_profile: Dict[tuple, List[Dict[str, Any]]] = collections.OrderedDict()
    for e in class_entries:
        if e.get("move_cost"):
            by_profile.setdefault(tuple(e["move_cost"]), []).append(e)
    movement_groups: Dict[str, Any] = {}
    class_movement_group: Dict[str, str] = {}
    for profile, members in by_profile.items():
        members = sorted(members, key=lambda m: m["id"])
        key = names.class_name(members[0]["id"]).lower()
        movement_groups[key] = {
            "cost": list(profile),
            "class_ids": [m["id"] for m in members],
            "classes": [m["name"] for m in members],
        }
        for m in members:
            class_movement_group[str(m["id"])] = key

    entries = []
    for tid in range(TERRAIN_COUNT):
        entries.append({
            "id": tid,
            "name": names.terrain_name(tid),
            "avoid": avoid[tid],
            "defense": defense[tid],
            "resistance": resist[tid],
            "healing": heal[tid],
            "impassable_all": all(g["cost"][tid] == -1 for g in movement_groups.values()),
        })

    return {
        "source": None,  # set by the caller (cmd_tables)
        "terrain_count": TERRAIN_COUNT,
        "heal_table_address": f"{heal_addr:#010x}",
        "notes": (
            "avoid/defense are the ground-unit bonus; the classes in "
            "flier_class_ids ignore terrain avoid/defense (treat as 0). "
            "resistance and healing are class-invariant. For move cost, look up "
            "class_movement_group[class_id] then movement_groups[group].cost[terrain_id] "
            "(-1 = impassable to that group)."),
        "flier_class_ids": flier_ids,
        "movement_groups": movement_groups,
        "class_movement_group": class_movement_group,
        "entries": entries,
    }


def cmd_tables(args: argparse.Namespace) -> None:
    with open(args.rom, "rb") as f:
        rom = Rom(f.read())

    jobs: List[tuple] = [
        ("classes", parse_classes, args.classes_addr),
        ("items", parse_items, args.items_addr),
        ("characters", parse_characters, args.characters_addr),
    ]
    parsed: Dict[str, List[Dict[str, Any]]] = {}
    for name, parser, (addr, stride, count) in jobs:
        entries = parser(rom, addr, stride, count)
        parsed[name] = entries
        _write_json(os.path.join(args.out, f"{name}.json"), {
            "source": os.path.basename(args.rom),
            "address": f"{addr:#010x}",
            "stride": stride,
            "count": count,
            "entries": entries,
        })

    # Consolidated per-terrain table (names + avoid/def/res + heal + move groups).
    terrain = build_terrain_table(parsed["classes"], rom, args.terrain_heal_addr)
    terrain["source"] = os.path.basename(args.rom)
    _write_json(os.path.join(args.out, "terrain.json"), terrain)


# ---------------------------------------------------------------------------
# Subcommand: chapter (live bridge)
# ---------------------------------------------------------------------------
def _annotate_unit(u: Dict[str, Any]) -> Dict[str, Any]:
    items = [
        {"id": it["id"], "name": names.item_name(it["id"]), "uses": it.get("uses")}
        for it in u.get("items", [])
    ]
    return {
        "faction": u.get("faction"),
        "char_id": u["char_id"],
        "char": names.character_name(u["char_id"]),
        "class_id": u["class_id"],
        "class": names.class_name(u["class_id"]),
        "x": u["x"], "y": u["y"],
        "level": u["level"], "cur_hp": u["cur_hp"], "max_hp": u["max_hp"],
        "items": items,
    }


def cmd_chapter(args: argparse.Namespace) -> None:
    from fe8_bridge import FE8Bridge

    with FE8Bridge(host=args.host, port=args.port) as bridge:
        state = bridge.read_state()

    m = state.get("map")
    if not m:
        dbg = state.get("map_debug", {})
        raise SystemExit(
            "No chapter map is loaded (map is null). Be in a chapter at turn 1.\n"
            f"map_debug: {dbg}"
        )

    units = []
    for faction, group in state.get("units", {}).items():
        for u in group:
            if u.get("dead") or not u.get("deployed", True):
                continue
            u.setdefault("faction", faction)
            units.append(_annotate_unit(u))

    chapter = {
        "name": args.name,
        "objective": args.objective,  # not in the live snapshot; user-supplied
        "source_frame": state.get("frame"),
        "map": {"w": m["w"], "h": m["h"], "terrain": m["terrain"]},
        "units": units,
    }
    _write_json(os.path.join(args.out, f"{args.name}.json"), chapter)
    print(f"  {m['w']}x{m['h']} map, {len(units)} unit placement(s)")


# ---------------------------------------------------------------------------
# Subcommand: all-chapters (static ROM parse of terrain + unit placement)
# ---------------------------------------------------------------------------
def _asset_ptr(rom: Rom, table: int, index: int) -> int:
    return rom.u32(table + index * 4)


def decode_terrain(rom: Rom, ch_base: int, asset_table: int) -> Optional[Dict[str, Any]]:
    """Rebuild a chapter's terrain grid the way the game does at load time.

    The main layer decompresses to [w, h] followed by w*h u16 base-tile values;
    terrain[y][x] = tilesetTerrainLookup[baseTile >> 2], where the lookup is the
    u8[0x400] block at byte offset 0x2000 of the decompressed tileset config.
    """
    layer = rom.lz77(_asset_ptr(rom, asset_table, rom.u8(ch_base + CH_MAIN_LAYER_ID)))
    cfg = rom.lz77(_asset_ptr(rom, asset_table, rom.u8(ch_base + CH_TILE_CONFIG_ID)))
    if not layer or not cfg or len(layer) < 2:
        return None
    w, h = layer[0], layer[1]
    need = 2 + 2 * w * h
    if w == 0 or h == 0 or len(layer) < need or len(cfg) < 0x2400:
        return None
    lookup = cfg[0x2000:0x2400]
    grid = []
    for y in range(h):
        row = []
        for x in range(w):
            off = 2 + (y * w + x) * 2
            tile = layer[off] | (layer[off + 1] << 8)
            row.append(lookup[(tile >> 2) & 0x3FF])
        grid.append(row)
    return {"w": w, "h": h, "terrain": grid}


def _reda_final_position(rom: Rom, reda_count: int, reda_ptr: int) -> Optional[tuple]:
    """Resolve where a unit ends up after its REDA move script.

    This mirrors the game's own `GenUnitDefinitionFinalPosition` (muctrl.c): a
    UnitDefinition's packed (x, y) at offset 0x04 is only the *loading* tile --
    where the unit first blinks onto the map, frequently an off-screen edge or a
    cutscene staging square. If the unit has a REDA array (`redaCount != 0`) it
    then walks to the LAST waypoint. We read the final REDA entry's packed
    position word the same way (6-bit x, 6-bit y). Returns None without a REDA.
    """
    if reda_count <= 0 or not rom.in_rom(reda_ptr):
        return None
    word = rom.u32(reda_ptr + (reda_count - 1) * REDA_STRIDE)
    return word & 0x3F, (word >> 6) & 0x3F


def _interpret_ai(ai1: int, ai2: int, config: List[int]) -> Dict[str, Any]:
    """Turn the raw ai[4] bytes into readable behaviour fields.

    `behavior` is a single high-level slug an RL/PCG consumer can switch on; it
    distinguishes the cases the game actually plays out -- a unit that holds its
    tile until a target wanders into range (`attack_in_range`/`guard_tile`) vs.
    one that charges the nearest foe (`active`) vs. looters, healers, thieves,
    fleers, and scripted movers. `moves_toward_player` is the key boolean: does
    the unit advance (ai2 is a pursue doctrine) or sit still?
    """
    ai1_name = AI1_NAMES.get(ai1, f"ai1_{ai1:#04x}")
    ai2_name = AI2_NAMES.get(ai2, f"ai2_{ai2:#04x}")

    behavior = AI_BEHAVIOR_PRESETS.get((ai1, ai2))
    if behavior is None:
        if ai1 in (0x0E, 0x0F):
            behavior = "heal"
        elif ai1 in (0x10, 0x11):
            behavior = "steal"
        elif ai2 in (0x04, 0x05, 0x11):
            behavior = "raid_villages"
        elif ai2 == 0x0C:
            behavior = "escape"
        elif ai2 == 0x09:
            behavior = "wander"
        elif ai2 in (0x0A, 0x0B, 0x0D, 0x10):
            behavior = "scripted_move"
        elif ai2 in AI2_STATIONARY:
            # Holds its tile. Whether it still swings at adjacent foes depends
            # on ai1 (act_in_place strikes in range; no_action never does).
            behavior = "do_nothing" if ai1 == 0x06 else "attack_in_range"
        else:
            behavior = "active"

    moves_toward_player = (
        behavior in ("active", "raid_villages", "scripted_move", "wander")
        or ai2 in (0x00, 0x01, 0x02, 0x06, 0x07, 0x0F, 0x12)
    )
    return {
        "a": ai1,
        "b": ai2,
        "config": list(config),
        "ai1_name": ai1_name,
        "ai2_name": ai2_name,
        "behavior": behavior,
        "moves_toward_player": moves_toward_player,
    }


def _default_class(rom: Rom, char_id: int) -> int:
    table, stride, _ = DEFAULT_CHARACTERS
    return rom.u8(table + (char_id - 1) * stride + 0x05)


def _parse_unit_def(rom: Rom, addr: int) -> Dict[str, Any]:
    b = rom._off(addr)
    d = rom.data
    char_id = d[b]
    class_id = d[b + 1] or _default_class(rom, char_id)
    packed = d[b + 3]
    pos = d[b + 4] | (d[b + 5] << 8)
    faction = (packed >> 1) & 0x3
    items = [it for it in (d[b + 0x0C + i] for i in range(4)) if it]

    # Loading tile straight from the UnitDefinition (offset 0x04).
    load_x, load_y = pos & 0x3F, (pos >> 6) & 0x3F
    # Real turn-1 tile: the last REDA waypoint if the unit has a move script,
    # else the loading tile (the game's GenUnitDefinitionFinalPosition path).
    reda_count = d[b + UNITDEF_REDA_COUNT]
    reda_ptr = rom.u32(addr + UNITDEF_REDA_PTR)
    final = _reda_final_position(rom, reda_count, reda_ptr)
    x, y = final if final is not None else (load_x, load_y)
    walked = final is not None and (x, y) != (load_x, load_y)

    ai = _interpret_ai(d[b + 0x10], d[b + 0x11], [d[b + 0x12], d[b + 0x13]])
    return {
        "faction": FACTION_NAMES[faction],
        "char_id": char_id,
        "char": names.character_name(char_id),
        "class_id": class_id,
        "class": names.class_name(class_id),
        # Turn-1 position. The opening event places a unit in up to three steps:
        # load (`load_*` tile) -> REDA intro-walk -> event MOVE. `x`/`y` is the
        # resolved tile after whichever steps apply. `load_x`/`load_y`/`walks_in`/
        # `pos_source` are working fields the MOVE interpreter and the label
        # reconciler consume (how/whence the tile was derived); they are stripped
        # by `_strip_internal_fields` before the chapter JSON is written, so they
        # never appear in the output.
        "x": x,
        "y": y,
        "load_x": load_x,
        "load_y": load_y,
        "pos_source": "reda" if walked else "load",
        "hidden": False,
        "walks_in": walked,
        "level": (packed >> 3) & 0x1F,
        "autolevel": bool(packed & 0x1),
        "item_drop": bool((pos >> 13) & 0x1),
        "items": [{"id": it, "name": names.item_name(it)} for it in items],
        # UnitDefinition.ai[4] (offset 0x10): the unit's starting AI setup.
        #   a/b     -> gAi1/gAi2 script-table indices (combat + movement
        #              doctrine); config = [low, high] of the ai_config mask.
        #   behavior-> readable slug; moves_toward_player -> advances vs. holds.
        "ai": ai,
    }


class EventInterpreter:
    """Run chapter event scripts the way the engine does, tracking only units.

    Follows calls and branches for a fresh Normal-mode save (no tutorial), so a
    cutscene's actors are gone once the script clears them. A blue unit that
    already exists keeps its items when loaded again. ASMC routines are native
    code and are skipped; random checks resolve to 0.
    """

    MAX_STEPS = 20000

    def __init__(self, rom: Rom, index: int, event_group: int,
                 valid_classes: set, map_w: int, map_h: int) -> None:
        self.rom = rom
        self.index = index
        self.event_group = event_group
        self.valid_classes = valid_classes
        self.map_w, self.map_h = map_w, map_h
        self.units: List[Dict[str, Any]] = []
        self.slots = [0] * 16
        self.queue: List[int] = []
        self.flags: set = set()
        self.state_bits: set = set()
        self.skip_reda = False
        self.load_count = 0
        self.steps = 0

    def run_opening(self) -> List[Dict[str, Any]]:
        """Beginning scene, then turn 1's scripted events in phase order.

        Later-phase arrivals count as turn-1 units, matching the labeled maps
        (e.g. Colm in Ch3, the throne guards in Eirika Ch14).
        """
        self.run(self.rom.u32(self.event_group + CEG_BEGINNING_SCENE))
        turn_events = list(_event_list(
            self.rom, self.rom.u32(self.event_group + CEG_TURN_EVENTS)))
        for phase in TURN_PHASES:
            for cmd, flag, script, arg in turn_events:
                if (cmd == EVENT_CMD_TURN and self.rom.u8(arg) == 1
                        and self.rom.u16(arg + 2) == phase and flag not in self.flags):
                    if flag:
                        self.flags.add(flag)
                    self.run(script)
        units = [u for u in self.units if not u["benched"]]
        for u in units:
            if not (0 <= u["x"] < self.map_w and 0 <= u["y"] < self.map_h):
                u["hidden"] = True
            if u["hidden"]:
                u["pos_source"] = "hidden"
            u["walks_in"] = (not u["hidden"]
                             and (u["x"], u["y"]) != (u["load_x"], u["load_y"]))
            del u["benched"], u["cutscene"]
        return units

    def run(self, script: int) -> None:
        rom = self.rom
        if not rom.in_rom(script):
            return
        start = pc = script
        stack: List[tuple] = []
        while True:
            self.steps += 1
            if self.steps > self.MAX_STEPS:
                raise RuntimeError(f"chapter {self.index:#04x}: event script did not end")
            code = rom.u16(pc)
            cmd, sub = code >> 8, code & 0xF
            next_pc = self._next_command(pc)
            if cmd == EV_END:
                if sub == 1 or not stack:
                    return
                start, next_pc = stack.pop()
            elif cmd == EV_CALL:
                target = rom.u32(pc + 4)
                if target >= 0x80000000:
                    target = self.slots[2]
                if rom.in_rom(target):
                    stack.append((start, next_pc))
                    start = next_pc = target
            elif cmd == EV_GOTO or (cmd == EV_BRANCH and self._branch_taken(pc, sub)):
                next_pc = self._find_label(start, rom.u16(pc + 2))
            else:
                self._execute(cmd, sub, pc)
            pc = next_pc

    def _next_command(self, pc: int) -> int:
        length = 2 * ((self.rom.u16(pc) & 0xFF) >> 4)
        if not length:
            raise ValueError(f"bad event command {self.rom.u16(pc):#06x} at {pc:#010x}")
        return pc + length

    def _branch_taken(self, pc: int, sub: int) -> bool:
        a, b = (self.slots[self.rom.u16(pc + o)] for o in (4, 6))
        a, b = ((v ^ 0x80000000) - 0x80000000 for v in (a, b))
        return (a == b, a != b, a >= b, a > b, a <= b, a < b)[sub]

    def _find_label(self, start: int, label: int) -> int:
        pc = start
        while self.rom.u32(pc) != (label << 16) | EV_LABEL_CODE:
            pc = self._next_command(pc)
        return pc

    def _slot_b_coord(self) -> tuple:
        value = self.slots[SVAL_COORD_SLOT]
        return value & 0xFFFF, value >> 16

    def _find(self, char_id: int) -> Optional[Dict[str, Any]]:
        """First unit with this character id, searching factions as the game does."""
        if char_id == CHAR_AT_SLOT_B:
            return self._unit_at(*self._slot_b_coord())
        if char_id == CHAR_IN_SLOT_2:
            char_id = self.slots[2] & 0xFFFF
        elif char_id == CHAR_LEADER:
            char_id = EPHRAIM_ID if self._chapter_mode() == 3 else EIRIKA_ID
        for faction in ("blue", "green", "red"):
            for u in self.units:
                if u["faction"] == faction and u["char_id"] == char_id:
                    return u
        return None

    def _on_map(self) -> List[Dict[str, Any]]:
        return [u for u in self.units if not u["hidden"] and not u["benched"]]

    def _unit_at(self, x: int, y: int) -> Optional[Dict[str, Any]]:
        return next((u for u in self._on_map() if (u["x"], u["y"]) == (x, y)), None)

    def _execute(self, cmd: int, sub: int, pc: int) -> None:
        rom, slots = self.rom, self.slots
        arg = rom.u16(pc + 2)
        if cmd in (EV_FLAG_SET, EV_FLAG_CHECK):
            value = slots[2] if arg >= 0x8000 else arg
            target = self.flags if sub & 7 else self.state_bits
            if cmd == EV_FLAG_CHECK:
                slots[0xC] = int(value in target)
            elif sub & 8:
                target.add(value)
            else:
                target.discard(value)
        elif cmd in (EV_RANDOM, EV_CHECK_AREA):
            slots[0xC] = 0
        elif cmd == EV_SET_SLOT:
            slots[arg] = rom.u32(pc + 4)
        elif cmd == EV_SLOT_OP:
            a, b = slots[(arg >> 4) & 0xF], slots[(arg >> 8) & 0xF]
            slots[arg & 0xF] = SLOT_OPS[sub](a, b) & 0xFFFFFFFF
        elif cmd == EV_QUEUE_OP:
            if sub == 2:
                slots[arg] = self.queue.pop(0)
                slots[0xD] -= 1
            else:
                self.queue[slots[0xD]:] = [slots[1 if sub else arg]]
                slots[0xD] += 1
        elif cmd == EV_CHECK_GAME:
            slots[0xC] = {
                0: self._chapter_mode(),
                1: self.index,
                3: 1,
                4: sum(u["faction"] == "red" for u in self.units),
                5: sum(u["faction"] == "green" for u in self.units),
            }.get(sub, 0)
        elif cmd == EV_LOAD_CONFIG:
            if sub == 0:
                self.load_count = arg
            elif sub == 2:
                self.skip_reda = True
        elif cmd == EV_LOAD_UNITS:
            addr = rom.u32(pc + 4)
            if sub == 3:
                addr = rom.u32(self.event_group + CEG_ENCOUNTER_ENEMIES)
            elif addr >= 0x80000000:
                addr = slots[2]
            self._load(addr, cutscene=sub == 1 or arg == 2)
        elif cmd == EV_CHECK_AT:
            u = self._unit_at(arg & 0xFF, arg >> 8) if sub == 0 else None
            slots[0xC] = u["char_id"] if u else 0
        elif cmd == EV_MOVE:
            self._move(sub & 7, rom.u16(pc + 4), rom.u16(pc + 6))
        elif cmd == EV_SPAWN:
            self._spawn(sub, arg, rom.u16(pc + 4))
        elif cmd == EV_CHECK_UNIT:
            self._check_unit(sub, arg)
        elif cmd == EV_UNIT_STATE:
            self._change_state(sub, arg)
        elif cmd == EV_GIVE_ITEM and sub == 0:
            u, item = self._find(arg), slots[3] & 0xFF
            if u is not None and len(u["items"]) < INVENTORY_SIZE:
                u["items"].append({"id": item, "name": names.item_name(item)})
        elif cmd == EV_PREP_SCREEN:
            self._load(rom.u32(self.event_group + CEG_PLAYER_UNITS), cutscene=False)

    def _chapter_mode(self) -> int:
        """1 = before the route split, 2 = Eirika's route, 3 = Ephraim's."""
        if self.index <= 0x09:
            return 1
        return 3 if 0x17 <= self.index <= 0x23 or self.index == 0x3E else 2

    def _load(self, addr: int, cutscene: bool) -> None:
        count, self.load_count = self.load_count or 64, 0
        skip_reda, self.skip_reda = self.skip_reda, False
        if not self.rom.in_rom(addr):
            return
        occupied = {(u["x"], u["y"]) for u in self._on_map()}
        for _ in range(count):
            if self.rom.u8(addr) == 0:
                break
            if self.rom.u8(addr + 1) not in self.valid_classes | {0}:
                raise ValueError(f"chapter {self.index:#04x}: bad unit at {addr:#010x}")
            u = _parse_unit_def(self.rom, addr)
            if skip_reda:
                u["x"], u["y"], u["pos_source"] = u["load_x"], u["load_y"], "load"
            has_reda = self.rom.u8(addr + UNITDEF_REDA_COUNT) and not skip_reda
            addr += UNITDEF_STRIDE
            # The game won't load a stationary enemy onto an occupied tile.
            if u["faction"] == "red" and not has_reda and (u["x"], u["y"]) in occupied:
                continue
            self._place(u, cutscene)

    def _place(self, u: Dict[str, Any], cutscene: bool) -> None:
        """Add a unit, or reposition the blue unit that already has its id.

        The game keeps the existing unit's inventory. We have no carried-over
        party, so one first loaded empty-handed takes the first items listed.
        """
        old = next((o for o in self.units if o["faction"] == "blue"
                    and o["char_id"] == u["char_id"]), None)
        if old is None:
            u.update(benched=False, cutscene=cutscene and u["faction"] == "blue")
            self.units.append(u)
            return
        for k in ("faction", "x", "y", "load_x", "load_y", "pos_source"):
            old[k] = u[k]
        if not old["items"]:
            old["items"], old["level"] = u["items"], u["level"]
        old["hidden"] = old["benched"] = False
        old["cutscene"] = old["cutscene"] and cutscene

    def _spawn(self, sub: int, char_id: int, pos: int) -> None:
        if char_id == CHAR_IN_SLOT_2:
            char_id = self.slots[2] & 0xFFFF
        x, y = self._slot_b_coord() if pos & 0x8080 else (pos & 0xFF, pos >> 8)
        table, stride, _ = DEFAULT_CHARACTERS
        char = table + (char_id - 1) * stride
        class_id = _default_class(self.rom, char_id)
        self._place({
            "faction": FACTION_NAMES[0 if sub == 0xF else sub],
            "char_id": char_id,
            "char": names.character_name(char_id),
            "class_id": class_id,
            "class": names.class_name(class_id),
            "x": x, "y": y, "load_x": x, "load_y": y,
            "pos_source": "load", "hidden": False, "walks_in": False,
            "level": self.rom.u8(char + 0x0B),
            "autolevel": False,
            "item_drop": True,
            "items": [],
            "ai": _interpret_ai(0, 0, [0, 0]),
        }, cutscene=sub == 0xF)

    def _move(self, kind: int, char_id: int, dest: int) -> None:
        u = self._find(char_id)
        if u is None:
            return
        if kind == MOVE_TO:
            u["x"], u["y"] = dest & 0xFF, dest >> 8
        elif kind == MOVE_ONTO:
            target = self._find(dest)
            if target is None:
                return
            u["x"], u["y"] = target["x"], target["y"]
        elif kind == MOVE_STEP:
            dx, dy = MOVE_DIRECTIONS[dest]
            u["x"], u["y"] = u["x"] + dx, u["y"] + dy
        elif kind == MOVE_DEFINED:
            # The queue holds two-word REDA entries; the last is the destination.
            entries = self.slots[0xD] // 2
            if not entries:
                return
            word = self.queue[(entries - 1) * 2]
            u["x"], u["y"] = word & 0x3F, (word >> 6) & 0x3F
        u["pos_source"] = "move"

    def _check_unit(self, sub: int, char_id: int) -> None:
        u = self._find(char_id)
        self.slots[0xC] = 0 if u is None else {
            0: 1, 2: 1, 3: 1,
            5: {"blue": 0, "green": 1, "red": 2}[u["faction"]],
            6: (u["x"] & 0xFFFF) | (u["y"] & 0xFFFF) << 16,
            7: u["class_id"],
        }.get(sub, 0)

    def _change_state(self, sub: int, char_id: int) -> None:
        if sub == STATE_CLEAR_BLUE:
            # Cutscene actors are deleted; party members only leave the map.
            self.units = [u for u in self.units if not u["cutscene"]]
            for u in self.units:
                u["benched"] = u["benched"] or u["faction"] == "blue"
            return
        if sub in (STATE_CLEAR_GREEN, STATE_CLEAR_RED):
            gone = "green" if sub == STATE_CLEAR_GREEN else "red"
            self.units = [u for u in self.units if u["faction"] != gone]
            return
        u = self._find(char_id)
        if u is None:
            return
        if sub in (STATE_HIDE, STATE_REVEAL):
            u["hidden"] = sub == STATE_HIDE
        elif sub in STATE_FACTIONS:
            u["faction"] = STATE_FACTIONS[sub]
        elif sub == STATE_SET_DEPLOYED:
            u["benched"] = self.slots[1] == 0
        elif sub in STATE_REMOVE:
            self.units = [o for o in self.units if o is not u]


def collect_chapter_units(rom: Rom, index: int, event_group: int, valid_classes: set,
                          map_w: int, map_h: int) -> List[Dict[str, Any]]:
    """Units on the map when the player first gets control, with their items."""
    if not rom.in_rom(event_group):
        return []
    return EventInterpreter(rom, index, event_group, valid_classes,
                            map_w, map_h).run_opening()


def _stacked_tile_count(units: List[Dict[str, Any]]) -> int:
    """Number of live (non-hidden) unit entries that share a tile with another.

    After the MOVE interpreter runs, a clean turn-1 deployment places one unit
    per tile, so residual stacking means those entries are reinforcement groups
    sharing a spawn tile or a cutscene move the interpreter could not resolve.
    Hidden units (all parked at (0,0)) are excluded so they do not inflate the
    count. A signal, not a clean classifier.
    """
    from collections import Counter
    counts = Counter((u["x"], u["y"]) for u in units if not u["hidden"])
    return sum(c for c in counts.values() if c > 1)


def _position_flags(units: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Per-chapter turn-1-position reliability summary.

    `confidence` is "low" if any unit was hidden off-map during the opening
    cutscene (its real tile is not statically recoverable), "medium" if units
    merely stack, else "high". `warnings` spells out why for a human reader.
    """
    hidden = sum(1 for u in units if u["hidden"])
    stacked = _stacked_tile_count(units)
    warnings: List[str] = []
    if hidden:
        warnings.append(
            f"{hidden} unit(s) hidden during the opening cutscene "
            f"(removed from view or moved off the map edge); their turn-1 tiles are not statically "
            f"recoverable -- use the live `chapter` bridge snapshot for this map")
    if stacked:
        warnings.append(
            f"{stacked} unit entr(ies) share a tile (reinforcement group or an "
            f"unresolved cutscene move)")
    confidence = "low" if hidden else ("medium" if stacked else "high")
    return {"confidence": confidence, "hidden_units": hidden,
            "stacked_units": stacked, "warnings": warnings}


# ---------------------------------------------------------------------------
# Objectives
# ---------------------------------------------------------------------------
def decode_text(rom: Rom, text_id: int) -> str:
    """Decompress a message to one line, dropping padding control codes."""
    addr = rom.u32(TEXT_TABLE + text_id * 4)
    root = rom.u32(rom.u32(TEXT_TREE_ROOT_PTR))
    node = root
    out = bytearray()
    while True:
        byte = rom.u8(addr)
        addr += 1
        for bit in range(8):
            child = (node >> 16) if (byte >> bit) & 1 else (node & 0xFFFF)
            node = rom.u32(TEXT_TREE + child * 4)
            if not node & 0x80000000:
                continue
            low, high = node & 0xFF, (node >> 8) & 0xFF
            if low == 0:
                text = out.decode("cp1252", "replace").replace("\x01", " ")
                return re.sub(r"[\x00-\x1f]", "", text)
            out.append(low)
            if high:
                out.append(high)
            node = root


def parse_defeat_flags(rom: Rom) -> List[Dict[str, int]]:
    entries = []
    addr = DEFEAT_TALK_TABLE
    while rom.u16(addr) != 0xFFFF:
        entries.append({"char_id": rom.u16(addr), "chapter": rom.u8(addr + 3),
                        "flag": rom.u16(addr + 4)})
        addr += DEFEAT_TALK_STRIDE
    return entries


def _event_list(rom: Rom, addr: int):
    """Yield (command, flag, script, argument address) for an event list."""
    while rom.in_rom(addr):
        cmd = rom.u16(addr)
        if cmd == 0 or cmd >= len(EVENT_LIST_LENGTHS):
            return
        yield cmd, rom.u16(addr + 2), rom.u32(addr + 4), addr + 8
        addr += EVENT_LIST_LENGTHS[cmd] * 4


def _win_conditions(rom: Rom, event_group: int, boss_id: Optional[int],
                    map_w: int, map_h: int) -> List[Dict[str, Any]]:
    """Every event that wins the chapter: it sets EVFLAG_WIN or runs the ending."""
    if not rom.in_rom(event_group):
        return []
    ending = rom.u32(event_group + CEG_ENDING_SCENE)
    wins: List[Dict[str, Any]] = []
    for offset in (CEG_TURN_EVENTS, CEG_LOCATION_EVENTS, CEG_MISC_EVENTS):
        for cmd, flag, script, arg in _event_list(rom, rom.u32(event_group + offset)):
            if flag != EVFLAG_WIN and script != ending:
                continue
            if cmd == EVENT_CMD_TURN:
                # Fires as turn N starts, i.e. after surviving N - 1 turns.
                wins.append({"type": "survive", "survive_turns": rom.u8(arg) - 1})
            elif cmd == EVENT_CMD_LOCATION and rom.u16(arg + 2) == TILE_COMMAND_SEIZE:
                x, y = rom.u8(arg), rom.u8(arg + 1)
                if x < map_w and y < map_h:  # Castle Frelia has an off-map leftover
                    wins.append({"type": "seize", "seize_pos": [x, y]})
            elif cmd == EVENT_CMD_FLAG and rom.u32(arg) == EVFLAG_DEFEAT_BOSS:
                wins.append({"type": "defeat_boss", "target_char_id": boss_id})
            elif cmd == EVENT_CMD_FLAG and rom.u32(arg) == EVFLAG_DEFEAT_ALL:
                wins.append({"type": "rout"})
    return wins


def extract_objective(rom: Rom, index: int, ch_base: int, event_group: int,
                      defeat_flags: List[Dict[str, int]], units: List[Dict[str, Any]],
                      map_w: int, map_h: int) -> Dict[str, Any]:
    """Win and loss conditions for a chapter.

    The chapter struct names the displayed goal; the events that end the chapter
    supply its details and any `alternatives` (e.g. survive *or* defeat boss).
    Characters whose death sets EVFLAG_GAMEOVER are protected; a lord who is not
    in the party for this chapter is left out. `unplaced_char_ids` lists referenced
    characters absent from the turn-1 `units`.
    """
    def with_flag(flag: int, chapter: int) -> List[int]:
        return [e["char_id"] for e in defeat_flags
                if e["flag"] == flag and e["chapter"] == chapter]

    goal = GOAL_TYPES[rom.u8(ch_base + CH_GOAL_TYPE)]
    boss_id = next(iter(with_flag(EVFLAG_DEFEAT_BOSS, index)), None)
    wins = _win_conditions(rom, event_group, boss_id, map_w, map_h)
    primary = next((w for w in wins if w["type"] == goal), {"type": goal})
    alternatives = [w for w in wins if w is not primary]

    absent_lord = (EPHRAIM_ID if index in EIRIKA_ONLY_CHAPTERS
                   else EIRIKA_ID if index in EPHRAIM_ONLY_CHAPTERS else None)
    protect = [c for c in with_flag(EVFLAG_GAMEOVER, ANY_CHAPTER) if c != absent_lord]
    protect += with_flag(EVFLAG_GAMEOVER, index)
    struct_protect = rom.u8(ch_base + CH_PROTECT_CHAR_ID)
    if struct_protect and struct_protect not in protect:
        protect.append(struct_protect)

    targets = [w.get("target_char_id") for w in (primary, *alternatives)]
    placed = {u["char_id"] for u in units}
    return {
        "type": goal,
        "target_char_id": primary.get("target_char_id"),
        "seize_pos": primary.get("seize_pos"),
        "survive_turns": primary.get("survive_turns"),
        "alternatives": alternatives,
        "protect_char_ids": protect,
        "unplaced_char_ids": [c for c in (*targets, *protect)
                              if c is not None and c not in placed],
        "text": decode_text(rom, rom.u16(ch_base + CH_OBJECTIVE_TEXT_ID)),
        "goal_text": decode_text(rom, rom.u16(ch_base + CH_GOAL_TEXT_ID)),
    }


# ---------------------------------------------------------------------------
# Cross-verification against the labeled highlight maps (data/maps/labels)
# ---------------------------------------------------------------------------
# The statically parsed opening-event placements are good but imperfect: a
# chapter's intro cutscene can park real units off-map (``hidden``) or walk in
# extra actors that are never turn-1 combatants. The labeled maps record exactly
# which tiles hold a unit at turn 1 (per faction), so we use them to (a) drop
# ROM units that don't correspond to any labeled tile (cutscene-only), and
# (b) move units whose cutscene-displaced tile is wrong onto the labeled tile
# of the matching character/class.

# ROM class names are fireemblem8u decomp constants (e.g. "ARMOR_KNIGHT",
# "CAVALIER_F", "ENTOUMBED"); the labels use the game's display names ("Knight",
# "Cavalier", "Entombed"). Canonicalising both to a lowercase alnum token with a
# few synonyms lets them compare equal.
_CLASS_SYNONYMS = {
    "armorknight": "knight", "entoumbed": "entombed", "mauthedog": "mauthedoog",
    "falconknight": "falcoknight", "bonewalkerbow": "bonewalker",
    "wightbow": "wight", "gorgonegg": "gorgon", "gorgonegg2": "gorgon",
}


def _canon(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _canon_class(s: str) -> str:
    c = (s or "").lower().strip()
    c = re.sub(r"(_f|_t1|_t2|_2|_bow|_used|_empty|_myrrh)$", "", c)  # gender/tier/variant
    c = re.sub(r"[^a-z0-9]", "", c).replace("allied", "")
    if c.startswith("civilian"):
        return "civilian"
    return _CLASS_SYNONYMS.get(c, c)


def _entry_from_label(e: Dict[str, Any]) -> Dict[str, Any]:
    """Normalise one label tile into {pos, text_canon, class_canon, is_reinf}."""
    text = e.get("label", "") or ""
    low = text.lower()
    if "boss" in low and " - " in text and "," in text:
        after = text.split(",", 1)[1].strip()          # "Fighter LV 4 ..."
        tok = after.split(" ", 1)[0] if after else ""   # class word; boss matched by name
    else:
        tok = text.split("(")[0].split(",")[0].strip()  # "Fighter (Drops ...)" -> "Fighter"
    return {
        "pos": (e["pos"][0], e["pos"][1]),
        "text_canon": _canon(text),
        "class_canon": _canon_class(tok),
        "is_reinf": "reinforcement" in low,
    }


def _label_faction_entries(label: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Group a label file's unit tiles by the ROM faction they belong to.

    blue  <- deployment + player_units      (player phase)
    green <- ally_units                      (ally/NPC phase)
    red   <- enemy_units                     (enemy phase; purple reuses this)
    The ``other`` role (items, shops, ballistae, terrain hazards, desert) holds
    no units and is ignored.
    """
    roles = label.get("roles", {})
    out: Dict[str, List[Dict[str, Any]]] = {"blue": [], "green": [], "red": []}
    for role in ("deployment", "player_units"):
        out["blue"] += [_entry_from_label(e) for e in roles.get(role, [])]
    out["green"] += [_entry_from_label(e) for e in roles.get("ally_units", [])]
    out["red"] += [_entry_from_label(e) for e in roles.get("enemy_units", [])]
    return out


def _manh(a, b) -> int:
    return abs(a[0] - b[0]) + abs(a[1] - b[1])


def _match_score(u: Dict[str, Any], entry: Dict[str, Any]) -> int:
    """How strongly ROM unit ``u`` matches a label ``entry``: 2 name, 1 class, 0 none."""
    if u["char_id"] < GENERIC_CHAR_BASE:            # a named character (lord/boss/recruit)
        cc = _canon(u["char"])
        if cc and entry["text_canon"] and cc in entry["text_canon"]:
            return 2
    if entry["class_canon"] and _canon_class(u["class"]) == entry["class_canon"]:
        return 1
    return 0


def reconcile_units_with_labels(units: List[Dict[str, Any]],
                                label: Dict[str, Any]) -> tuple:
    """Reconcile statically parsed units against a labeled map's turn-1 tiles.

    For each faction (blue/green/red; purple is treated as red):
      1. Exact: a unit already standing on a labeled tile of its faction is kept
         as-is (``label_match`` = "exact").
      2. Correct: a leftover unit is moved onto the best unused *non-reinforcement*
         labeled tile whose character (name) or class matches it; player units
         also fall back to the nearest free deployment tile (``label_match`` =
         "corrected", ``pos_source`` = "label"). This fixes cutscene-displaced
         and off-map ``hidden`` units.
      3. Drop: any remaining unmatched unit only appears in the opening cutscene
         and is removed (recorded in the report).

    Returns (kept_units_in_original_order, report).
    """
    entries = _label_faction_entries(label)
    target_fac = {"blue": "blue", "green": "green", "red": "red", "purple": "red"}

    by_fac: Dict[str, List[Dict[str, Any]]] = {}
    for u in units:
        by_fac.setdefault(target_fac.get(u["faction"], u["faction"]), []).append(u)

    keep_ids = set()
    corrections: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    n_exact = 0

    for fac, fac_units in by_fac.items():
        ents = entries.get(fac, [])
        all_pos = {e["pos"] for e in ents}
        used: set = set()
        deferred: List[Dict[str, Any]] = []
        for u in fac_units:
            p = (u["x"], u["y"])
            if p in all_pos and p not in used:
                used.add(p)
                u["label_match"] = "exact"
                keep_ids.add(id(u))
                n_exact += 1
            else:
                deferred.append(u)

        remaining = [e for e in ents if not e["is_reinf"] and e["pos"] not in used]
        for u in deferred:
            load = (u.get("load_x", u["x"]), u.get("load_y", u["y"]))
            scored = sorted(
                ((_match_score(u, e), -_manh(load, e["pos"]), i, e)
                 for i, e in enumerate(remaining)),
                reverse=True)
            chosen = None
            if scored and scored[0][0] > 0:
                chosen = scored[0][3]
            elif fac == "blue" and remaining:          # any free placement tile fits a player unit
                chosen = min(remaining, key=lambda e: _manh(load, e["pos"]))
            if chosen is not None:
                corrections.append({"faction": u["faction"], "char": u["char"],
                                    "class": u["class"], "from": [u["x"], u["y"]],
                                    "to": list(chosen["pos"])})
                u["x"], u["y"] = chosen["pos"]
                u["hidden"] = False
                u["pos_source"] = "label"
                u["label_match"] = "corrected"
                remaining.remove(chosen)
                keep_ids.add(id(u))
            else:
                u["label_match"] = "cutscene_only"
                removed.append({"faction": u["faction"], "char_id": u["char_id"],
                                "char": u["char"], "class": u["class"],
                                "x": u["x"], "y": u["y"], "hidden": u.get("hidden")})

    kept = [u for u in units if id(u) in keep_ids]
    report = {
        "exact": n_exact,
        "corrected": len(corrections),
        "removed": len(removed),
        "kept": len(kept),
        "corrections": corrections,
        "removed_units": removed,
    }
    return kept, report


# Working fields the opening-event / label pipeline needs internally but that
# are not part of the published schema; removed before each chapter is written.
_INTERNAL_UNIT_FIELDS = ("load_x", "load_y", "pos_source", "walks_in")
LUCK_MAX = 30  # FE8 has no per-class luck cap; the engine caps luck at 30.


def _strip_internal_fields(units: List[Dict[str, Any]]) -> None:
    for u in units:
        for k in _INTERNAL_UNIT_FIELDS:
            u.pop(k, None)


def _static_unit_stats(char: Dict[str, Any], cls: Dict[str, Any]) -> Dict[str, int]:
    """Deterministic turn-1 stats for a *non-autoleveled* unit.

    When a UnitDefinition's autolevel bit is clear, the engine never rolls any
    growths: the unit is placed with exactly its base stats, which are the
    class base plus the character base for each stat (luck comes from the
    character only; CON = class CON + character CON; MOV is class-only), then
    clamped to the class's stat caps. That makes the full stat line recoverable
    offline from the ROM tables -- no emulator or RNG needed. (Autoleveled units,
    i.e. nearly all generic enemies, depend on per-level growth rolls and are
    therefore NOT statically determinable; callers skip them.)
    """
    cb, lb, mx = char["bases"], cls["bases"], cls["maxes"]

    def cap(v: int, m: int) -> int:
        return min(v, m) if m else v

    return {
        "hp": cap(lb["hp"] + cb["hp"], mx["hp"]),
        "pow": cap(lb["pow"] + cb["pow"], mx["pow"]),
        "skl": cap(lb["skl"] + cb["skl"], mx["skl"]),
        "spd": cap(lb["spd"] + cb["spd"], mx["spd"]),
        "def": cap(lb["def"] + cb["def"], mx["def"]),
        "res": cap(lb["res"] + cb["res"], mx["res"]),
        "lck": min(cb["lck"], LUCK_MAX),
        "con": cap(cls["base_con"] + cb["con"], mx["con"]),
        "mov": cls["base_mov"],
    }


def _expected_unit_stats(char: Dict[str, Any], cls: Dict[str, Any],
                         level: int) -> Dict[str, int]:
    """Expected (mean) turn-1 stats for an *autoleveled* unit at `level`.

    Autoleveled units have no fixed stat line -- the engine rolls each stat's
    growth once per level gained. The exact result is RNG, but the expectation is
    deterministic: stat = base + growth_rate% * levels / 100, rounded and capped,
    where the base is class+character bases, the growth is class+character
    growths, and levels = level - 1 (growths applied once per level above 1). CON
    and MOV don't grow. This is the NORMAL-mode value; Hard mode adds extra
    autolevels (see cmd docstring) and is not modelled here.
    """
    cb, lb, mx = char["bases"], cls["bases"], cls["maxes"]
    cg, lg = char["growths"], cls["growths"]
    n = max(level - 1, 0)

    def est(base: int, growth: int, m: int) -> int:
        v = int(round(base + growth * n / 100.0))
        return min(v, m) if m else v

    return {
        "hp": est(lb["hp"] + cb["hp"], lg["hp"] + cg["hp"], mx["hp"]),
        "pow": est(lb["pow"] + cb["pow"], lg["pow"] + cg["pow"], mx["pow"]),
        "skl": est(lb["skl"] + cb["skl"], lg["skl"] + cg["skl"], mx["skl"]),
        "spd": est(lb["spd"] + cb["spd"], lg["spd"] + cg["spd"], mx["spd"]),
        "def": est(lb["def"] + cb["def"], lg["def"] + cg["def"], mx["def"]),
        "res": est(lb["res"] + cb["res"], lg["res"] + cg["res"], mx["res"]),
        "lck": est(cb["lck"], lg["lck"] + cg["lck"], LUCK_MAX),
        "con": min(cls["base_con"] + cb["con"], mx["con"]),
        "mov": cls["base_mov"],
    }


def _attach_unit_stats(units: List[Dict[str, Any]],
                       chars_by_id: Dict[int, Dict[str, Any]],
                       classes_by_id: Dict[int, Dict[str, Any]]) -> None:
    """Attach a stat line to every non-player unit (in place).

    Fixed (non-autolevel) units get exact `stats` (`stats_source` = "fixed");
    autoleveled units get mean `stats` from their growths (`stats_source` =
    "autolevel_expected") -- an estimate, since the real roll is RNG. `max_hp`/
    `cur_hp` mirror the stat line's HP either way. Player units are skipped (their
    stats depend on the player's run: join level, prior autolevels, boosters).
    """
    for u in units:
        if u.get("faction") == "blue":
            continue
        char = chars_by_id.get(u["char_id"])
        cls = classes_by_id.get(u["class_id"])
        if char is None or cls is None:
            continue
        if u.get("autolevel"):
            stats = _expected_unit_stats(char, cls, u.get("level", 1))
            u["stats_source"] = "autolevel_expected"
        else:
            stats = _static_unit_stats(char, cls)
            u["stats_source"] = "fixed"
        u["stats"] = stats
        u["max_hp"] = stats["hp"]
        u["cur_hp"] = stats["hp"]


def cmd_all_chapters(args: argparse.Namespace) -> None:
    with open(args.rom, "rb") as f:
        rom = Rom(f.read())
    addr, stride, count = args.chapters_addr
    asset_table = args.asset_table

    # Precompute the set of real class ids (for validating unit arrays).
    ca_addr, ca_stride, ca_count = DEFAULT_CLASSES
    valid_classes = {rom.u8(ca_addr + j * ca_stride + 0x04) for j in range(ca_count)}
    valid_classes.discard(0)

    # Base-stat tables, indexed by id, for offline stat reconstruction of
    # non-autoleveled enemy/ally units (see _attach_static_stats).
    classes_by_id = {c["id"]: c for c in parse_classes(rom, *DEFAULT_CLASSES)}
    chars_by_id = {c["id"]: c for c in parse_characters(rom, *DEFAULT_CHARACTERS)}
    defeat_flags = parse_defeat_flags(rom)

    # Regenerate cleanly: drop any stale chapter JSON from a previous run so the
    # relabeled/renamed files don't leave duplicates behind (the filename scheme
    # now uses canonical chapter tags, not the ROM's off-by-one internal names).
    if os.path.isdir(args.out):
        for stale in glob.glob(os.path.join(args.out, "*.json")):
            os.remove(stale)

    written = 0
    flagged: List[tuple] = []
    for i in range(count):
        b = addr + i * stride
        name_ptr = rom.u32(b + CH_INTERNAL_NAME)
        internal = ""
        if rom.in_rom(name_ptr):
            o = rom._off(name_ptr)
            end = rom.data.find(b"\x00", o)
            internal = rom.data[o:end].decode("latin1", "replace")

        # Skip unused table slots (gaps between the story/tower/ruins blocks):
        # they have no internalName and aren't in the canonical map.
        if not internal and i not in CANONICAL_CHAPTERS:
            continue

        terrain = decode_terrain(rom, b, asset_table)
        if terrain is None:
            continue  # non-map chapter slot (e.g. cutscene-only entries)

        canon_tag, canon_name = CANONICAL_CHAPTERS.get(i, (internal, internal))

        event_group = _asset_ptr(rom, asset_table, rom.u8(b + CH_EVENT_DATA_ID))
        units = collect_chapter_units(rom, i, event_group, valid_classes,
                                      terrain["w"], terrain["h"])

        # Cross-verify against the labeled highlight map (if one exists for this
        # chapter): drop cutscene-only actors and fix cutscene-displaced tiles so
        # `units` reflects the real turn-1 board. Done before `_position_flags`
        # so the confidence summary describes the cleaned placements.
        label_recon = None
        map_id = CHAPTER_TO_MAP.get(canon_tag)
        if not args.no_label_reconcile and map_id:
            label_path = os.path.join(args.labels_dir, f"{map_id}.json")
            if os.path.isfile(label_path):
                with open(label_path, encoding="utf-8") as lf:
                    label = json.load(lf)
                units, label_recon = reconcile_units_with_labels(units, label)
                label_recon["map_id"] = map_id

        flags = _position_flags(units)

        # Fill in stats for every non-player unit (exact for fixed units, mean
        # for autoleveled ones), then drop the internal position-provenance fields.
        _attach_unit_stats(units, chars_by_id, classes_by_id)
        _strip_internal_fields(units)

        chapter = {
            "index": i,
            # `chapter` is the authoritative identity (fireemblem8u enum);
            # `internal_name` is the ROM's raw label string, which is off by one
            # from the real chapter number for indices >= 0x0C (see CANONICAL_CHAPTERS).
            "chapter": canon_name,
            "internal_name": internal,
            "title_text_id": rom.u16(b + CH_TITLE_TEXT_ID),
            "objective": extract_objective(rom, i, b, event_group, defeat_flags,
                                           units, terrain["w"], terrain["h"]),
            "map": terrain,
            # Turn-1 units come from running the opening events (see
            # `EventInterpreter`) and are then
            # reconciled against the labeled map. `hidden` flags units a cutscene
            # parked off-map. `position` summarises reliability: confidence
            # "high" = every unit on a distinct resolved tile; "medium" = some
            # units stack; "low" = some units are still hidden (their real tiles
            # need the live `chapter` bridge snapshot). Terrain is exact regardless.
            "position": flags,
            # Summary of the cross-check against data/maps/labels/<map_id>.json:
            # how many units matched a labeled tile exactly, how many were moved
            # onto the matching labeled tile, and which cutscene-only units were
            # dropped. null when no labeled map exists for this chapter.
            "label_reconciliation": label_recon,
            "units": units,
        }
        label = canon_tag or internal or f"chapter_{i:02d}"
        _write_json(os.path.join(args.out, f"{i:02d}_{label}.json"), chapter)
        if flags["confidence"] != "high":
            flagged.append((i, label, canon_name, flags))
        tag = {"low": "  [LOW: %d hidden]" % flags["hidden_units"],
               "medium": "  [%d stacked]" % flags["stacked_units"],
               "high": ""}[flags["confidence"]]
        if label_recon:
            tag += "  [labels: %d ok, %d fixed, %d dropped]" % (
                label_recon["exact"], label_recon["corrected"], label_recon["removed"])
        print(f"  {i:#04x} {label:14} {canon_name}: "
              f"{terrain['w']}x{terrain['h']}, {len(units)} unit(s){tag}")
        written += 1
    print(f"wrote {written} chapter file(s) to {args.out}")
    if flagged:
        print(f"\n{len(flagged)} chapter(s) flagged for position reliability "
              f"(terrain is still exact):")
        for i, label, canon_name, flags in flagged:
            print(f"  {i:#04x} {label:14} [{flags['confidence'].upper()}] {canon_name}")
            for w in flags["warnings"]:
                print(f"         - {w}")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _addr_triple(s: str) -> tuple:
    parts = s.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError("expected addr:stride:count (e.g. 0x8807164:0x54:128)")
    return (int(parts[0], 0), int(parts[1], 0), int(parts[2], 0))


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("tables", help="parse static data tables from a ROM file")
    t.add_argument("--rom", required=True, help="path to the FE8 (U) .gba ROM")
    t.add_argument("--out", default="outputs/tables", help="output directory")
    t.add_argument("--classes-addr", type=_addr_triple, default=DEFAULT_CLASSES,
                   metavar="ADDR:STRIDE:COUNT")
    t.add_argument("--items-addr", type=_addr_triple, default=DEFAULT_ITEMS,
                   metavar="ADDR:STRIDE:COUNT")
    t.add_argument("--characters-addr", type=_addr_triple, default=DEFAULT_CHARACTERS,
                   metavar="ADDR:STRIDE:COUNT")
    t.add_argument("--terrain-heal-addr", type=lambda s: int(s, 0),
                   default=DEFAULT_TERRAIN_HEAL, metavar="ADDR",
                   help="TerrainTable_HealAmount address (u8[65] heal-per-terrain)")
    t.set_defaults(func=cmd_tables)

    c = sub.add_parser("chapter", help="snapshot the currently loaded chapter via the bridge")
    c.add_argument("--name", required=True, help="chapter label, used as the output filename")
    c.add_argument("--objective", default=None, help="objective text, e.g. 'Seize' (optional)")
    c.add_argument("--out", default="outputs/chapters", help="output directory")
    c.add_argument("--host", default="127.0.0.1")
    c.add_argument("--port", type=int, default=8888)
    c.set_defaults(func=cmd_chapter)

    a = sub.add_parser("all-chapters",
                       help="statically dump terrain + unit placement for every chapter from a ROM file")
    a.add_argument("--rom", required=True, help="path to the FE8 (U) .gba ROM")
    a.add_argument("--out", default="outputs/chapters", help="output directory")
    a.add_argument("--chapters-addr", type=_addr_triple, default=DEFAULT_CHAPTERS,
                   metavar="ADDR:STRIDE:COUNT")
    a.add_argument("--asset-table", type=lambda s: int(s, 0), default=CHAPTER_ASSET_TABLE,
                   metavar="ADDR", help="gChapterDataAssetTable address")
    a.add_argument("--labels-dir", default=DEFAULT_LABELS_DIR, metavar="DIR",
                   help="directory of labeled-map JSON files used to drop cutscene-only "
                        "units and fix displaced positions (default: data/maps/labels)")
    a.add_argument("--no-label-reconcile", action="store_true",
                   help="disable cross-verification against the labeled maps "
                        "(keep the raw opening-event placements)")
    a.set_defaults(func=cmd_all_chapters)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
