"""Dashboard formula overrides must reach engine math at call time.

The dashboard patches module attributes on ``heresiarch.engine.formulas``.
A consumer that copied a constant at import time (``from formulas import X``)
would silently ignore the override, so these tests drive the real engine
paths (loot resolution, post-combat XP) under an override.
"""

from __future__ import annotations

import random

from heresiarch.dashboard.core.config_manager import apply_formula_config
from heresiarch.dashboard.core.config_model import FormulaConfig
from heresiarch.engine import formulas
from heresiarch.engine.data_loader import GameData
from heresiarch.engine.game_loop import GameLoop
from heresiarch.engine.loot import LootResolver
from heresiarch.engine.models.enemies import ActionTable, ActionWeight, EnemyInstance
from heresiarch.engine.models.run_state import CombatResult, RunState
from heresiarch.engine.models.stats import StatBlock


def _slime() -> EnemyInstance:
    return EnemyInstance(
        template_id="fodder_slime",
        name="fodder_slime",
        level=10,
        stats=StatBlock(STR=10, MAG=5, DEF=10, RES=5, SPD=10),
        max_hp=50,
        current_hp=0,
        abilities=["basic_attack"],
        equipment=[],
        action_table=ActionTable(
            base_weights=[ActionWeight(ability_id="basic_attack", weight=1.0)]
        ),
    )


def _overstay_run(loop: GameLoop, game_data: GameData, battles: int) -> RunState:
    run = loop.new_run("run_cfg", "Hero", "einherjar")
    run = loop.enter_zone(run, "zone_01")
    for _ in range(len(game_data.zones["zone_01"].encounters)):
        run = loop.advance_zone(run)
    run = loop.enter_zone(run, "zone_01")
    for _ in range(battles):
        run = loop.advance_zone(run)
    assert run.zone_state is not None
    assert run.zone_state.overstay_battles == battles
    return run


def _mc_xp_gain(game_data: GameData, battles: int) -> int:
    loop = GameLoop(game_data=game_data, rng=random.Random(42))
    run = _overstay_run(loop, game_data, battles)
    before = run.party.characters["mc_einherjar"].xp
    result = CombatResult(
        player_won=True,
        surviving_character_ids=["mc_einherjar"],
        surviving_character_hp={"mc_einherjar": 50},
        defeated_enemy_template_ids=["fodder_slime"],
        defeated_enemy_budget_multipliers=[8.0],
        rounds_taken=2,
        zone_level=1,
    )
    new_run, _ = loop.resolve_combat_result(run, result)
    return new_run.party.characters["mc_einherjar"].xp - before


def test_overstay_override_patches_formulas_and_restores() -> None:
    default = formulas.OVERSTAY_PENALTY_PER_BATTLE
    with apply_formula_config(FormulaConfig(OVERSTAY_PENALTY_PER_BATTLE=0.5)):
        assert formulas.OVERSTAY_PENALTY_PER_BATTLE == 0.5
        assert formulas.calculate_overstay_multiplier(1) == 0.5
    assert formulas.OVERSTAY_PENALTY_PER_BATTLE == default


def test_overstay_override_reaches_loot_resolver(game_data: GameData) -> None:
    def resolve() -> float:
        r = LootResolver(
            item_registry=game_data.items,
            drop_tables=game_data.drop_tables,
            rng=random.Random(42),
        )
        return r.resolve_encounter_drops(
            [_slime()], zone_level=10, overstay_battles=1
        ).overstay_xp_multiplier

    assert resolve() == 1.0 - formulas.OVERSTAY_PENALTY_PER_BATTLE
    with apply_formula_config(FormulaConfig(OVERSTAY_PENALTY_PER_BATTLE=0.5)):
        assert resolve() == 0.5
    with apply_formula_config(FormulaConfig(OVERSTAY_PENALTY_PER_BATTLE=1.0)):
        r = LootResolver(
            item_registry=game_data.items,
            drop_tables=game_data.drop_tables,
            rng=random.Random(42),
        )
        assert r.resolve_encounter_drops(
            [_slime()], zone_level=10, overstay_battles=1
        ).money == 0


def test_overstay_override_reaches_combat_xp(game_data: GameData) -> None:
    baseline = _mc_xp_gain(game_data, battles=1)
    assert baseline > 0
    # 100%/battle: one overstay battle zeroes XP, so the override must be live
    # inside GameLoop.resolve_combat_result, not a copied import-time value.
    with apply_formula_config(FormulaConfig(OVERSTAY_PENALTY_PER_BATTLE=1.0)):
        assert _mc_xp_gain(game_data, battles=1) == 0
    assert _mc_xp_gain(game_data, battles=1) == baseline
