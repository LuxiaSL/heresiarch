"""Enemies that appear mid-fight (split, summon) must take turns.

CombatEngine.process_round skips any enemy whose template isn't in the
lookup it's handed. The session, run driver and macro solver used to build
that lookup from the enemies present at the START of the fight, so split
minis and summons never acted (Giga Slime's mitosis, split slimes, the
kodama elder's summons). This pins the session path a real player uses.
"""

from __future__ import annotations

from pathlib import Path

from heresiarch.agent.session import GameSession, Phase
from heresiarch.engine.data_loader import GameData


def _spawner_ids(game_data: GameData) -> list[str]:
    out = []
    for t in game_data.enemies.values():
        for aid in t.abilities:
            a = game_data.abilities.get(aid)
            if a and any(e.split_into_templates or e.summon_template_id for e in a.effects):
                out.append(t.id)
                break
    return out


def test_split_and_summoned_enemies_take_turns(game_data: GameData, tmp_path: Path) -> None:
    spawners = _spawner_ids(game_data)

    def splits(template_id: str) -> bool:
        return any(
            e.split_into_templates
            for aid in game_data.enemies[template_id].abilities
            if (a := game_data.abilities.get(aid))
            for e in a.effects
        )
    assert spawners, "expected at least one splitting/summoning enemy in data"
    acted_any = False
    for tid in spawners:
        s = GameSession(game_data=game_data, notes_path=tmp_path / "n.json")
        s._get_saves_dir = lambda: tmp_path  # type: ignore[method-assign]
        s.new_run("Hero", "onmyoji", seed=7)  # no Retaliate: its kills skip the split
        s.enter_zone("zone_01")
        engine = s.game_loop.combat_engine  # type: ignore[union-attr]
        enemy = engine.create_enemy_instance(game_data.enemies[tid], 6)
        s._start_combat([enemy])
        original = {e.id for e in s.combat_state.enemy_combatants}  # type: ignore[union-attr]
        spawned_seen: set[str] = set()
        for _ in range(30):
            if s.phase != Phase.COMBAT:
                break
            c = s.combat_state
            assert c is not None
            for p in c.living_players:  # flow test: keep the hero standing
                p.max_hp = p.current_hp = 10**6
            # Splitters split on a lethal hit: bring the original to 1 HP so
            # the next hit kills it. Summoners are left alone to summon.
            for e in c.living_enemies:
                if e.id in original and splits(tid):
                    e.current_hp = 1
            # Hit the ORIGINAL enemy so spawns survive long enough to act
            targets = [e for e in c.living_enemies if e.id in original] or c.living_enemies
            s.submit_decisions({
                p.id: {"mode": "normal", "action": "basic_attack", "target": targets[0].id}
                for p in c.living_players
            })
            c = s.combat_state or c
            spawned_seen |= {e.id for e in c.enemy_combatants if e.id not in original}
            spawned_acts = [
                ev for ev in c.log
                if ev.actor_id in spawned_seen and ev.event_type.name == "DAMAGE_DEALT"
            ]
            if spawned_acts:
                acted_any = True
                break
        assert spawned_seen, f"{tid}: nothing spawned in 30 rounds; setup too weak"
        assert acted_any, f"{tid}: spawned {sorted(spawned_seen)} never dealt damage"
        acted_any = False


def test_counter_kill_still_triggers_mitosis(game_data: GameData, tmp_path: Path) -> None:
    """Mitosis fires on ANY lethal damage: an einherjar's Retaliate kill on a
    split slime used to bypass the split (plain DEATH, no minis)."""
    s = GameSession(game_data=game_data, notes_path=tmp_path / "n.json")
    s._get_saves_dir = lambda: tmp_path  # type: ignore[method-assign]
    s.new_run("Hero", "einherjar", seed=7)
    s.enter_zone("zone_01")
    engine = s.game_loop.combat_engine  # type: ignore[union-attr]
    s._start_combat([engine.create_enemy_instance(game_data.enemies["split_slime"], 6)])
    c = s.combat_state
    assert c is not None
    for e in c.enemy_combatants:
        e.current_hp = 1  # its own attack draws a Retaliate that kills it
    for p in c.living_players:
        p.max_hp = p.current_hp = 10**6
    s.submit_decisions({p.id: {"mode": "survive"} for p in c.living_players})
    c = s.combat_state or c
    log = c.log
    assert any(ev.event_type.name == "RETALIATE_TRIGGERED" for ev in log)
    assert any(ev.event_type.name == "ENEMY_SPAWNED" for ev in log), "retaliate kill skipped the split"
    assert not any(
        ev.event_type.name == "DEATH" and ev.target_id == "split_slime_0" for ev in log
    )
