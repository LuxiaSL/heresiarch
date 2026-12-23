"""Foresight: information-only reveal of enemy next-turn intents.

Covers the engine effect (reveals_enemy_intents → CombatState.foresight_revealed),
the reveal lifetime (one decision window), the pure intent predictor in
engine/ai.py (probabilities, conditions, cooldowns, taunt, windups, and
agreement with the real roll), RNG purity, and both display surfaces
(agent text + phone/web combat view).
"""

from __future__ import annotations

import random
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from heresiarch.agent import summarizer as S
from heresiarch.engine.ai import EnemyAI, predict_enemy_intent, revealed_intents
from heresiarch.engine.combat import CombatEngine
from heresiarch.engine.data_loader import GameData
from heresiarch.engine.models.combat_state import (
    CheatSurviveChoice,
    CombatAction,
    CombatEventType,
    CombatState,
    PlayerTurnDecision,
)
from heresiarch.engine.models.enemies import (
    ActionCondition,
    ActionTable,
    ActionWeight,
    EnemyTemplate,
    RepeatMode,
)
from heresiarch.engine.models.jobs import CharacterInstance

from tests.conftest import _make_character


def _engine(game_data: GameData, seed: int = 42) -> CombatEngine:
    return CombatEngine(
        ability_registry=game_data.abilities,
        item_registry=game_data.items,
        job_registry=game_data.jobs,
        rng=random.Random(seed),
    )


def _onmyoji(game_data: GameData) -> CharacterInstance:
    char = _make_character(game_data, "onmyoji", 7)
    return char.model_copy(update={"abilities": [*char.abilities, "bolt", "foresight"]})


def _start(engine: CombatEngine, game_data: GameData, n: int = 2) -> CombatState:
    template = game_data.enemies["bandit_slime"]
    enemies = [engine.create_enemy_instance(template, 3, f"bandit_slime_{i}") for i in range(n)]
    return engine.initialize_combat([_onmyoji(game_data)], enemies, party_gold=500)


def _decide(state: CombatState, ability_id: str) -> dict[str, PlayerTurnDecision]:
    decisions: dict[str, PlayerTurnDecision] = {}
    for p in state.living_players:
        targets = [] if ability_id == "foresight" else [state.living_enemies[0].id]
        decisions[p.id] = PlayerTurnDecision(
            combatant_id=p.id,
            cheat_survive=CheatSurviveChoice.NORMAL,
            primary_action=CombatAction(actor_id=p.id, ability_id=ability_id, target_ids=targets),
        )
    return decisions


def _total(options: list) -> float:
    return sum(o.probability for o in options)


# --- The effect + its lifetime -------------------------------------------


class TestForesightEffect:
    def test_data_carries_the_flag(self, game_data: GameData) -> None:
        foresight = game_data.abilities["foresight"]
        assert any(e.reveals_enemy_intents for e in foresight.effects)
        # Information only: no damage, heal, buff or AP on the effect
        for e in foresight.effects:
            assert e.base_damage == 0 and e.scaling_coefficient == 0
            assert not e.stat_buff and e.def_buff == 0 and e.heal_percent == 0
            assert e.ap_gain == 0 and e.ap_refund == 0

    def test_cast_reveals_every_living_enemy(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data)
        enemy_hp_before = {e.id: e.current_hp for e in state.enemy_combatants}

        state = engine.process_round(state, _decide(state, "foresight"), game_data.enemies)

        assert sorted(state.foresight_revealed) == sorted(
            e.id for e in state.enemy_combatants if e.is_alive
        )
        # No duplicates even if the action repeats (speed bonus fallback)
        assert len(state.foresight_revealed) == len(set(state.foresight_revealed))
        # Information only: the onmyoji dealt no damage this round
        player_id = state.player_combatants[0].id
        assert not [
            ev for ev in state.log
            if ev.event_type == CombatEventType.DAMAGE_DEALT and ev.actor_id == player_id
        ]
        assert {e.id: e.current_hp for e in state.enemy_combatants} == enemy_hp_before

    def test_cast_still_builds_insight(self, game_data: GameData) -> None:
        """Pre-existing behaviour preserved: a non-damage action grants Insight."""
        engine = _engine(game_data)
        state = _start(engine, game_data)
        state = engine.process_round(state, _decide(state, "foresight"), game_data.enemies)
        assert state.player_combatants[0].insight_stacks >= 1

    def test_reveal_lasts_one_decision_window(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=3)
        state = engine.process_round(state, _decide(state, "foresight"), game_data.enemies)
        assert state.foresight_revealed, "reveal should be readable before the next round"

        # The next round (no re-cast) consumes the window
        state = engine.process_round(state, _decide(state, "basic_attack"), game_data.enemies)
        assert state.foresight_revealed == []

        # Re-casting re-reveals
        if not state.is_finished:
            state = engine.process_round(state, _decide(state, "foresight"), game_data.enemies)
            assert state.foresight_revealed

    def test_enemy_cast_reveals_nothing(self, game_data: GameData) -> None:
        """Only a player revealing an enemy is meaningful."""
        engine = _engine(game_data)
        state = _start(engine, game_data)
        enemy = state.enemy_combatants[0]
        engine._resolve_action(
            state, enemy.id,
            CombatAction(actor_id=enemy.id, ability_id="foresight", target_ids=[]),
        )
        assert state.foresight_revealed == []

    def test_dead_enemies_drop_out_of_intents(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data)
        state = engine.process_round(state, _decide(state, "foresight"), game_data.enemies)
        victim = state.enemy_combatants[0]
        victim.is_alive = False
        victim.current_hp = 0
        intents = revealed_intents(state, game_data.enemies, game_data.abilities)
        assert victim.id not in intents
        assert all(e.id in intents for e in state.living_enemies)


# --- The pure predictor ---------------------------------------------------


class TestIntentPrediction:
    def test_base_weights_normalised(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=1)
        enemy = state.enemy_combatants[0]
        opts = predict_enemy_intent(enemy, game_data.enemies["bandit_slime"], state, game_data.abilities)
        probs = {o.ability_id: o.probability for o in opts}
        assert _total(opts) == pytest.approx(1.0)
        assert probs == pytest.approx({"pilfer": 0.8, "basic_attack": 0.2})

    def test_condition_override_respected(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=1)
        enemy = state.enemy_combatants[0]
        enemy.current_hp = max(1, int(enemy.max_hp * 0.2))  # below the 30% threshold
        opts = predict_enemy_intent(enemy, game_data.enemies["bandit_slime"], state, game_data.abilities)
        probs = {o.ability_id: o.probability for o in opts}
        assert _total(opts) == pytest.approx(1.0)
        assert probs == pytest.approx({"pilfer": 0.4, "basic_attack": 0.6})

    def test_cooldown_excludes_option(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=1)
        enemy = state.enemy_combatants[0]
        enemy.cooldowns["pilfer"] = 2
        opts = predict_enemy_intent(enemy, game_data.enemies["bandit_slime"], state, game_data.abilities)
        assert [(o.ability_id, o.probability) for o in opts] == [("basic_attack", 1.0)]

    def test_taunt_is_uniform_over_damage_abilities(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=1)
        enemy = state.enemy_combatants[0]
        enemy.taunted_by = [state.player_combatants[0].id]
        opts = predict_enemy_intent(enemy, game_data.enemies["bandit_slime"], state, game_data.abilities)
        assert _total(opts) == pytest.approx(1.0)
        assert {o.ability_id for o in opts} == {"pilfer", "basic_attack"}
        assert all(o.probability == pytest.approx(0.5) for o in opts)

    def test_charging_is_certain(self, game_data: GameData) -> None:
        engine = _engine(game_data)
        state = _start(engine, game_data, n=1)
        enemy = state.enemy_combatants[0]
        enemy.charging_ability_id = "charge_slam"
        enemy.charge_turns_remaining = 1
        opts = predict_enemy_intent(enemy, game_data.enemies["bandit_slime"], state, game_data.abilities)
        assert len(opts) == 1
        assert opts[0].ability_id == "charge_slam"
        assert opts[0].probability == 1.0 and opts[0].charging

    def test_matches_the_real_roll_with_history_modifiers(self, game_data: GameData) -> None:
        """Falsifier: predicted odds must match select_action's empirical
        frequencies, including repeat penalties, recency growth and a
        condition override, evaluated for the NEXT round's pre-roll."""
        base = game_data.enemies["bandit_slime"]
        template: EnemyTemplate = base.model_copy(update={"action_table": ActionTable(
            base_weights=[
                ActionWeight(ability_id="pilfer", weight=0.5, repeat_penalty=0.5,
                             repeat_mode=RepeatMode.TOTAL),
                ActionWeight(ability_id="basic_attack", weight=0.5, recency_bonus=0.5),
            ],
            conditions=[ActionCondition(
                condition_type="player_last_used_magical",
                weight_overrides=[
                    ActionWeight(ability_id="pilfer", weight=0.3, repeat_penalty=0.5,
                                 repeat_mode=RepeatMode.TOTAL),
                    ActionWeight(ability_id="basic_attack", weight=0.7, recency_bonus=0.5),
                ],
            )],
        )})
        templates = {**game_data.enemies, "bandit_slime": template}
        engine = _engine(game_data, seed=3)
        state = _start(engine, game_data, n=1)
        for ability in ("foresight", "foresight", "foresight"):
            if state.is_finished:
                break
            state = engine.process_round(state, _decide(state, ability), templates)
        assert not state.is_finished
        enemy = state.enemy_combatants[0]

        predicted = {
            o.ability_id: o.probability
            for o in predict_enemy_intent(enemy, template, state, game_data.abilities)
        }
        assert sum(predicted.values()) == pytest.approx(1.0)

        # The real roll happens after round_number += 1 (pre-roll)
        next_round = state.model_copy(update={"round_number": state.round_number + 1})
        n = 6000
        counts: Counter[str] = Counter(
            EnemyAI(rng=random.Random(i)).select_action(
                enemy, template, next_round, game_data.abilities,
            )[0]
            for i in range(n)
        )
        assert set(counts) <= set(predicted)
        for aid, p in predicted.items():
            assert counts[aid] / n == pytest.approx(p, abs=0.025), (aid, counts, predicted)


# --- Purity: peeking must not change the fight ----------------------------


def _fight(game_data: GameData, peek: bool) -> tuple[list[dict[str, Any]], tuple]:
    engine = _engine(game_data, seed=1234)
    state = _start(engine, game_data, n=3)
    plan = ["foresight", "bolt", "foresight", "bolt", "bolt", "foresight"] * 4
    for ability in plan:
        if state.is_finished:
            break
        if peek:
            before = engine.rng.getstate()
            for e in state.living_enemies:
                predict_enemy_intent(e, game_data.enemies["bandit_slime"], state, game_data.abilities)
            revealed_intents(state, game_data.enemies, game_data.abilities)
            assert engine.rng.getstate() == before, "prediction consumed the combat RNG"
        state = engine.process_round(state, _decide(state, ability), game_data.enemies)
    return [ev.model_dump() for ev in state.log], engine.rng.getstate()


def test_peeking_does_not_change_the_fight(game_data: GameData) -> None:
    log_plain, rng_plain = _fight(game_data, peek=False)
    log_peek, rng_peek = _fight(game_data, peek=True)
    assert log_plain == log_peek
    assert rng_plain == rng_peek


# --- Surfaces: agent text + phone/web view --------------------------------


def test_surfaces_show_intent_only_when_revealed(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient

    from heresiarch.mobile.app import create_app

    client = TestClient(create_app(notes_path=tmp_path / "notes.json", dungeon_mode=False))

    def act(tool: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
        res = client.post("/api/action", json={"tool": tool, "args": args or {}})
        assert res.status_code == 200, res.text
        payload = res.json()
        assert payload["error"] is None, payload["error"]
        return payload

    act("new_run", {"name": "Seer", "job_id": "onmyoji", "seed": 9})
    act("enter_zone", {"zone_id": "zone_01"})
    payload = act("fight")
    assert payload["phase"] == "COMBAT"
    assert all(not e["intent"] for e in payload["combat"]["enemies"])

    session = client.app.state.session
    mc = session.combat_state.player_combatants[0]
    mc.ability_ids.append("foresight")
    assert "Intent (Foresight)" not in session.get_combat_state()

    payload = act("submit_decisions", {"decisions": {mc.id: {"mode": "normal", "action": "foresight"}}})
    assert payload["phase"] == "COMBAT", "foresight deals no damage; the fight goes on"
    living = [e for e in payload["combat"]["enemies"] if e["is_alive"]]
    assert living
    for e in living:
        assert e["intent"], f"{e['id']} not revealed"
        assert sum(o["probability"] for o in e["intent"]) == pytest.approx(1.0)
        assert all(o["name"] for o in e["intent"])
    text = session.get_combat_state()
    assert text.count("Intent (Foresight):") == len(living)
    assert "%" in text

    # Next round without a re-cast: the window is gone on both surfaces
    target = living[0]["id"]
    payload = act("submit_decisions", {"decisions": {mc.id: {"mode": "normal", "action": "basic_attack", "target": target}}})
    if payload["phase"] == "COMBAT":
        assert all(not e["intent"] for e in payload["combat"]["enemies"])
        assert "Intent (Foresight)" not in session.get_combat_state()


def test_format_intent() -> None:
    from heresiarch.engine.models.enemies import IntentOption

    text = S.format_intent([
        IntentOption(ability_id="basic_attack", probability=0.6),
        IntentOption(ability_id="splash", probability=0.4),
    ])
    assert text == "basic_attack 60% · splash 40%"
