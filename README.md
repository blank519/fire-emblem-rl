# Fire Emblem ML/RL

Two goals:
1. Generate Fire Emblem maps with procedural and ML techniques.
2. Train a reinforcement learning agent to play Fire Emblem 8 (*The Sacred Stones*).

## Layout
- `scripts/data_extraction/` — pull game data out of an FE8 (U) ROM.
- `scripts/map_generators/` — map generators + terrain visualization.
- `src/` — the live mGBA bridge and (WIP) RL environment.
- `outputs/`, `data/` — extracted JSON, terrain grids, and generated maps.

## Data extraction
`extract.py` reads data from an FE8 GBA ROM and writes it as JSON. It has three
subcommands — `tables` (item/class/character/terrain data), `all-chapters`
(every chapter's terrain grid + initial unit placements, parsed statically), and
`chapter` (snapshot the chapter currently loaded in mGBA via the bridge). Full
details, output schemas, and ROM addresses are in
[scripts/data_extraction/EXTRACTION_README.md](scripts/data_extraction/EXTRACTION_README.md).

`map_to_data.py` converts each extracted chapter's terrain grid
(`outputs/chapters/*.json`) into a NumPy array under `data/terrain_grids/`,
and augments the set with rotations/flips (~60 real maps → ~480).

`compare_maps.py` detects colored turn-1 unit highlights from screenshot maps;
the cleaned results in `data/maps/labels/` let `all-chapters` drop cutscene-only
units and fix displaced starting positions.

## Map generation
Generators consume the terrain grids from `map_to_data.py`.

`ngram_baseline_pcg.py` — a non-ML baseline. It counts 2D n-grams (an
`n`-radius square around each tile) across all grids, then fills a blank grid
tile-by-tile by sampling an n-gram that matches the window around it (unchosen
tiles act as wildcards; if nothing matches, a random tile in the window is
turned into a wildcard and it retries). Maps are generated for radius 1–3, from
both the original and augmented grid sets.

| Radius | Quality |
| ------ | ------- |
| 1 | Simple, large same-terrain chunks. Decent. |
| 2 | More structure, best results. |
| 3 | Overly scattered; slow, especially on augmented grids. |

Larger radii and the augmented set are much slower and messier.

`terrain_viz.py` maps FE8 terrain ids to names/colors and renders grids as
labeled images (used by the generators; also runnable directly on a `.npy`/
`.txt` grid).

Other ideas (not yet built): fully-connected CNN, GAN, diffusion,
RNN/Transformer. `autoencoder_map_generator.py` is a placeholder.

## FE agent
RL agent to play FE8, possibly trained on generated maps for generalization.
`src/env.py` is a placeholder; this part is TBD.

## Live test
Reads and interacts with a running game, used to feed observations to an agent.

- `scripts/fe8_state.lua` — mGBA script that serves the live battle state as
  JSON over TCP.
- `src/fe8_bridge.py` — stdlib-only Python client that reads that state and
  derives movement/attack action masks and combat stats. See the
  [extraction README](scripts/data_extraction/EXTRACTION_README.md) for the
  state schema and formulas.
