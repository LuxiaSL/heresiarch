"""Game session: manages a single run's lifecycle with phase tracking.

Wraps the engine (GameLoop, CombatEngine, ShopEngine) and returns
summarized text views via the StateSummarizer. Validates that actions
are legal for the current game phase.
"""

from __future__ import annotations

import json
import re
import random
from enum import Enum
from pathlib import Path
from typing import Any, NamedTuple

from heresiarch.engine.data_loader import GameData, load_all
from heresiarch.engine.dungeon.director import DungeonError, apply_initiative
from heresiarch.engine.dungeon.models import (
    Direction,
    Initiative,
    StepOutcome,
    StepResult,
)
from heresiarch.engine.formulas import (
    calculate_buy_price,
    calculate_sell_price,
)
from heresiarch.engine.game_loop import GameLoop
from heresiarch.engine.models.battle_record import EncounterRecord, RoundRecord
from heresiarch.engine.models.combat_state import (
    CheatSurviveChoice,
    CombatAction,
    CombatEvent,
    CombatEventType,
    CombatState,
    PlayerTurnDecision,
)
from heresiarch.engine.models.enemies import EnemyInstance
from heresiarch.engine.models.loot import LootResult
from heresiarch.engine.models.run_state import CombatResult, RunState
from heresiarch.engine.recruitment import (
    RecruitCandidate,
)
from heresiarch.engine.shop import ShopInventory

from . import lookups as L
from . import summarizer as S


def _parse_direction(raw: str) -> Direction:
    """Accept N/NE/.. plus friendly aliases (up, down-left, ...)."""
    key = raw.strip().upper().replace("-", "").replace("_", "").replace(" ", "")
    aliases = {
        "UP": "N", "DOWN": "S", "LEFT": "W", "RIGHT": "E",
        "UPLEFT": "NW", "UPRIGHT": "NE", "DOWNLEFT": "SW", "DOWNRIGHT": "SE",
        "NORTH": "N", "SOUTH": "S", "EAST": "E", "WEST": "W",
        "NORTHEAST": "NE", "NORTHWEST": "NW", "SOUTHEAST": "SE", "SOUTHWEST": "SW",
    }
    key = aliases.get(key, key)
    try:
        return Direction(key)
    except ValueError as e:
        raise AgentError(
            f"Unknown direction {raw!r}. Use N, NE, E, SE, S, SW, W, NW."
        ) from e


def _opening_for(
    initiative: Initiative | None, step: StepResult | None,
) -> tuple[str, str]:
    """Describe how a dungeon fight began, for the battle screen."""
    from heresiarch.engine.formulas import (
        DUNGEON_AMBUSH_AP,
        DUNGEON_AMBUSH_STARTLE_ROUNDS,
        DUNGEON_FIRST_STRIKE_AP,
    )

    if initiative is None:
        return ("", "")
    joined = ""
    if step is not None and len(step.engaged_entity_ids) > 1:
        joined = f" {len(step.engaged_entity_ids) - 1} more pack(s) piled in!"
    if initiative == Initiative.PLAYER:
        bonus = f" +{DUNGEON_FIRST_STRIKE_AP} AP banked." if DUNGEON_FIRST_STRIKE_AP else ""
        return ("first_strike", f"You struck first!{bonus}{joined}")
    bits = []
    if DUNGEON_AMBUSH_AP:
        bits.append(
            f"everyone starts at {DUNGEON_AMBUSH_AP} AP — your first Survive "
            "only climbs back to 0"
        )
    if DUNGEON_AMBUSH_STARTLE_ROUNDS > 0:
        bits.append("Startled: every enemy acts first (Survive still braces in time)")
    detail = f" {'; '.join(bits)[0].upper()}{'; '.join(bits)[1:]}." if bits else ""
    return ("ambush", f"Ambushed!{detail}{joined}")


class Phase(str, Enum):
    SETUP = "SETUP"
    ZONE_SELECT = "ZONE_SELECT"
    IN_TOWN = "IN_TOWN"
    IN_ZONE = "IN_ZONE"
    COMBAT = "COMBAT"
    POST_COMBAT = "POST_COMBAT"
    RECRUITING = "RECRUITING"
    DEAD = "DEAD"
    VICTORY = "VICTORY"


class XpAward(NamedTuple):
    """Per-character XP/level delta from the last resolved victory."""

    xp_gained: int
    levels_gained: int


class AgentError(Exception):
    """Raised for invalid agent actions (wrong phase, bad input, etc.)."""


# Phase -> which tools are allowed
_PHASE_TOOLS: dict[Phase, set[str]] = {
    Phase.SETUP: {
        "new_run", "lookup_job", "lookup_ability", "lookup_item",
        "lookup_enemy", "lookup_zone", "lookup_formula",
        "save_note", "read_notes", "save_run", "load_run", "list_saves", "save_run", "load_run", "list_saves",
    },
    Phase.ZONE_SELECT: {
        "new_run", "list_zones", "enter_zone", "enter_town",
        "party_status", "equip", "unequip", "dismiss",
        "swap_roster", "use_scroll", "use_consumable", "mc_swap_job",
        "get_battle_record", "get_run_summary",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.IN_TOWN: {
        "new_run", "leave_town", "rest_at_lodge",
        "shop_browse", "shop_buy", "shop_sell",
        "party_status", "equip", "unequip", "dismiss", "swap_roster",
        "use_scroll", "use_consumable", "mc_swap_job",
        "get_battle_record", "get_run_summary",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.IN_ZONE: {
        "new_run", "fight", "move", "travel", "explore", "wait_turn", "descend", "get_map", "escape", "party_status", "equip", "unequip", "dismiss", "swap_roster",
        "use_scroll", "use_consumable",
        "leave_zone", "get_zone_status", "get_battle_record",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.COMBAT: {
        "submit_decisions", "auto_battle_round", "get_combat_state", "escape",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.POST_COMBAT: {
        "pick_loot",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.RECRUITING: {
        "inspect_candidate", "recruit", "dismiss", "party_status",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.DEAD: {
        "get_battle_record", "get_run_summary", "new_run",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
    Phase.VICTORY: {
        "get_battle_record", "get_run_summary", "new_run",
        "lookup_job", "lookup_ability", "lookup_item", "lookup_enemy",
        "lookup_zone", "lookup_formula", "get_state",
        "save_note", "read_notes", "save_run", "load_run", "list_saves",
    },
}

# drop_item is available wherever the stash is manageable
for _phase in (Phase.ZONE_SELECT, Phase.IN_TOWN, Phase.IN_ZONE, Phase.POST_COMBAT):
    _PHASE_TOOLS[_phase].add("drop_item")


class GameSession:
    """Manages one run's lifecycle. All public methods return summary strings."""

    def __init__(
        self,
        game_data: GameData | None = None,
        data_path: Path | None = None,
        notes_path: Path | None = None,
        dungeon_mode: bool = False,
    ):
        if game_data is not None:
            self.game_data = game_data
        elif data_path is not None:
            self.game_data = load_all(data_path)
        else:
            self.game_data = load_all(Path("data"))

        # Notes persistence
        self._notes_path = notes_path or (data_path or Path("data")).parent / "agent_notes.json"
        self._notes: dict[str, str] = self._load_notes()

        # Dungeon mode: zones are explored as PMD-style floors and fights
        # start by touching packs. Off = the original linear fight() list
        # (MCP agent, sims, tests).
        self.dungeon_mode = dungeon_mode
        self._engaged_entity_ids: list[str] = []
        self._last_step: StepResult | None = None
        self._last_trail: list[tuple[int, int]] = []  # player path, last action
        self._combat_opening: tuple[str, str] = ("", "")

        self.phase = Phase.SETUP
        self.run: RunState | None = None
        self.game_loop: GameLoop | None = None
        self.seed: int | None = None

        # Combat state
        self._combat_state: CombatState | None = None
        self._current_enemies: list[EnemyInstance] = []
        self._enemy_combatant_templates: dict[str, str] = {}  # combatant_id -> template_id
        self._round_events: list[CombatEvent] = []
        # HP per combatant at the start of the last processed round —
        # lets clients animate HP bars down as they replay round events.
        self._round_start_hp: dict[str, int] = {}
        self._encounter_rounds: list[RoundRecord] = []
        self._encounter_decisions: dict[str, PlayerTurnDecision] = {}

        # Post-combat
        self._last_loot: LootResult | None = None
        self._last_combat_result: CombatResult | None = None
        # Per-character XP/level deltas from the last victory, keyed by
        # character id — structured data for frontends (loot screen).
        self._last_xp_awards: dict[str, XpAward] = {}

        # Recruitment
        self._current_candidate: RecruitCandidate | None = None

    # ------------------------------------------------------------------
    # Read-only state accessors — the structured-view layer (mobile
    # views.py, future frontends) reads these instead of private fields.
    # ------------------------------------------------------------------

    @property
    def combat_state(self) -> CombatState | None:
        """Live combat state, or None outside combat."""
        return self._combat_state

    @property
    def combat_opening(self) -> tuple[str, str]:
        """(kind, text) for how the current fight opened on the map."""
        return self._combat_opening

    @property
    def last_trail(self) -> list[tuple[int, int]]:
        """Player positions after each step of the last map action."""
        return list(self._last_trail)

    @property
    def last_step(self) -> StepResult | None:
        """Result of the last map turn (dungeon mode), for UI messages."""
        return self._last_step

    @property
    def last_loot(self) -> LootResult | None:
        """Loot from the last victory, until it is picked."""
        return self._last_loot

    @property
    def last_xp_awards(self) -> dict[str, XpAward]:
        """XP/level deltas per surviving character from the last victory."""
        return dict(self._last_xp_awards)

    # Tools that produce a walk trail; every other tool retires the last one
    # (else equip/unequip/... responses re-send it and clients replay it)
    _WALK_TOOLS = frozenset({"move", "travel", "explore", "wait_turn"})

    def _require_phase(self, tool_name: str) -> None:
        """Raise AgentError if the tool isn't valid for the current phase."""
        if tool_name not in self._WALK_TOOLS:
            self._last_trail = []
        allowed = _PHASE_TOOLS.get(self.phase, set())
        if tool_name not in allowed:
            available = sorted(allowed)
            raise AgentError(
                f"Cannot use '{tool_name}' during {self.phase.value} phase. "
                f"Available: {', '.join(available)}"
            )

    def _require_run(self) -> RunState:
        if self.run is None:
            raise AgentError("No active run. Use new_run first.")
        return self.run

    def _require_game_loop(self) -> GameLoop:
        if self.game_loop is None:
            raise AgentError("No active run. Use new_run first.")
        return self.game_loop

    def _autosave(self) -> None:
        """Auto-save after key state transitions. Best-effort, never raises."""
        if self.run is None:
            return
        try:
            self.save_run("autosave")
        except (AgentError, OSError):
            pass

    # ------------------------------------------------------------------
    # Run Management
    # ------------------------------------------------------------------

    def new_run(self, name: str, job_id: str, seed: int | None = None) -> str:
        """Start a new playthrough."""
        self._require_phase("new_run")

        if job_id not in self.game_data.jobs:
            available = ", ".join(sorted(self.game_data.jobs.keys()))
            raise AgentError(f"Unknown job: '{job_id}'. Available: {available}")

        self.seed = seed if seed is not None else random.randint(0, 2**31)
        rng = random.Random(self.seed)

        self.game_loop = GameLoop(game_data=self.game_data, rng=rng)
        run_id = f"agent_{self.seed}"
        self.run = self.game_loop.new_run(run_id, name, job_id)
        self._last_step = None
        self._last_trail = []  # nothing of the last run animates into this one

        self.phase = Phase.ZONE_SELECT

        # Reset combat state
        self._combat_state = None
        self._current_enemies = []
        self._round_events = []

        self._autosave()
        available_zones = self.game_loop.get_available_zones(self.run)
        return (
            f"Run started! Seed: {self.seed}\n\n"
            + S.summarize_zone_select(self.run, available_zones, self.game_data)
        )

    def get_state(self) -> str:
        """Get current state summary, adapted to current phase."""
        run = self._require_run()

        match self.phase:
            case Phase.ZONE_SELECT:
                gl = self._require_game_loop()
                zones = gl.get_available_zones(run)
                return S.summarize_zone_select(run, zones, self.game_data)
            case Phase.IN_TOWN:
                gl = self._require_game_loop()
                town = self.game_data.towns.get(run.current_town_id or "")
                if town:
                    shop_items = gl.resolve_town_shop(run)
                    lodge_cost = gl.get_lodge_cost(run)
                    lines = [
                        f"=== {town.name} ===",
                        f"Gold: {run.party.money}",
                        f"Lodge rest cost: {lodge_cost}g",
                        f"Shop items: {len(shop_items)} available",
                        "",
                        "Actions: shop_browse, shop_buy, shop_sell, rest_at_lodge, leave_town",
                    ]
                    return "\n".join(lines)
                return "In town."
            case Phase.IN_ZONE:
                return self._zone_view_text()
            case Phase.COMBAT:
                if self._combat_state:
                    return S.summarize_combat(
                        self._combat_state, run, self.game_data,
                        last_round_events=self._round_events,
                    )
                return "In combat but no combat state available."
            case Phase.POST_COMBAT:
                if self._last_loot and self._last_combat_result:
                    return S.summarize_post_combat(
                        run, self._last_loot, self._last_combat_result, self.game_data,
                    )
                return "Post-combat state."
            case Phase.RECRUITING:
                if self._current_candidate:
                    gl = self._require_game_loop()
                    level = gl.recruitment_engine.get_inspection_level(run.party.cha)
                    return S.summarize_recruitment(
                        self._current_candidate, level, run.party.cha,
                        run, self.game_data,
                    )
                return "Recruiting."
            case Phase.DEAD:
                return S.summarize_death(run, self.game_data)
            case Phase.VICTORY:
                return (
                    "REGION CLEARED — VICTORY!\n\n"
                    + S.summarize_run_report(run, self.game_data)
                )
            case _:
                return f"Phase: {self.phase.value}"

    # ------------------------------------------------------------------
    # Zone Navigation
    # ------------------------------------------------------------------

    def list_zones(self) -> str:
        """Show available zones."""
        self._require_phase("list_zones")
        run = self._require_run()
        gl = self._require_game_loop()
        zones = gl.get_available_zones(run)
        return S.summarize_zone_select(run, zones, self.game_data)

    def enter_zone(self, zone_id: str) -> str:
        """Enter a zone."""
        self._require_phase("enter_zone")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.enter_zone(run, zone_id)
            if self.dungeon_mode:
                self.run = gl.dungeon.ensure_floor(self.run)
        except ValueError as e:
            raise AgentError(str(e)) from e

        self.phase = Phase.IN_ZONE
        self._last_step = None
        self._last_trail = []  # the trail animates one step, once
        self._autosave()
        return self._zone_view_text()

    def leave_zone(self) -> str:
        """Exit current zone."""
        self._require_phase("leave_zone")
        run = self._require_run()
        gl = self._require_game_loop()

        if (
            self.dungeon_mode
            and run.zone_state is not None
            and run.zone_state.floor is not None
            and not gl.dungeon.can_retreat(run)
        ):
            raise AgentError(
                "You can only walk out from where you arrived on this floor "
                "(<), the stairs (>), or the exit — or use an escape item "
                "(escape <item_id>)."
            )

        self.run = gl.leave_zone(run)
        self.phase = Phase.ZONE_SELECT
        self._autosave()

        zones = gl.get_available_zones(self.run)
        return S.summarize_zone_select(self.run, zones, self.game_data)

    # ------------------------------------------------------------------
    # Town Navigation
    # ------------------------------------------------------------------

    def enter_town(self, town_id: str) -> str:
        """Enter a town for shopping, resting, etc."""
        self._require_phase("enter_town")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.enter_town(run, town_id)
        except ValueError as e:
            raise AgentError(str(e)) from e

        self.phase = Phase.IN_TOWN
        self._autosave()

        town = self.game_data.towns[town_id]
        shop_items = gl.resolve_town_shop(self.run)
        lodge_cost = gl.get_lodge_cost(self.run)
        lines = [
            f"=== {town.name} ===",
            f"Gold: {self.run.party.money}",
            "",
            f"Lodge rest cost: {lodge_cost}g (full party heal, resets zone progress)",
            f"Shop items: {len(shop_items)} available",
            "",
            "Actions: shop_browse, shop_buy, shop_sell, rest_at_lodge, leave_town",
        ]
        return "\n".join(lines)

    def leave_town(self) -> str:
        """Leave the current town back to zone select."""
        self._require_phase("leave_town")
        run = self._require_run()
        gl = self._require_game_loop()

        self.run = gl.leave_town(run)
        self.phase = Phase.ZONE_SELECT
        self._autosave()

        zones = gl.get_available_zones(self.run)
        return S.summarize_zone_select(self.run, zones, self.game_data)

    def rest_at_lodge(self) -> str:
        """Rest at the lodge: full party heal, costs gold, resets zone progress."""
        self._require_phase("rest_at_lodge")
        run = self._require_run()
        gl = self._require_game_loop()

        cost = gl.get_lodge_cost(run)
        try:
            self.run = gl.rest_at_lodge(run)
        except ValueError as e:
            raise AgentError(str(e)) from e

        self._autosave()

        lines = [
            f"Rested at the lodge. Paid {cost}g.",
            "All party members healed to full HP.",
            f"Gold remaining: {self.run.party.money}",
        ]
        if self.run.lodge_reset_zones:
            zones = ", ".join(self.run.lodge_reset_zones.keys())
            lines.append(f"Zone progress reset: {zones}")
        return "\n".join(lines)

    def get_zone_status(self) -> str:
        """Show current zone progress."""
        self._require_phase("get_zone_status")
        run = self._require_run()
        return S.summarize_zone_status(run, self.game_data)

    # ------------------------------------------------------------------
    # Combat
    # ------------------------------------------------------------------

    def fight(self) -> str:
        """Start the next encounter."""
        self._require_phase("fight")
        run = self._require_run()
        gl = self._require_game_loop()
        if self.dungeon_mode:
            raise AgentError(
                "This zone is a dungeon: walk into an enemy pack to fight "
                "(move <direction>)."
            )

        try:
            enemies = gl.get_next_encounter(run)
        except ValueError as e:
            raise AgentError(str(e)) from e

        self._engaged_entity_ids = []
        return self._start_combat(enemies)

    # ------------------------------------------------------------------
    # Dungeon map (dungeon_mode)
    # ------------------------------------------------------------------

    def _zone_view_text(self) -> str:
        run = self._require_run()
        if self.dungeon_mode and run.zone_state is not None and run.zone_state.floor:
            return S.summarize_floor(run, self.game_data, self._last_step)
        return S.summarize_zone_status(run, self.game_data)

    def get_map(self) -> str:
        """Show the current floor (dungeon mode)."""
        self._require_phase("get_map")
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        return self._zone_view_text()

    def move(self, direction: str) -> str:
        """Take one step (N/NE/E/SE/S/SW/W/NW). Walking into a pack fights it."""
        self._require_phase("move")
        return self._map_turn(_parse_direction(direction))

    def wait_turn(self) -> str:
        """Stand still for one turn; packs still move."""
        self._require_phase("wait_turn")
        return self._map_turn(None)

    def travel(self, x: int, y: int) -> str:
        """Walk toward a tile, stopping if anything interesting happens."""
        self._require_phase("travel")
        run = self._require_run()
        gl = self._require_game_loop()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        try:
            self.run, results, trail = gl.dungeon.travel(run, int(x), int(y))
        except DungeonError as e:
            raise AgentError(str(e)) from e
        return self._finish_walk(results, trail)

    def explore(self) -> str:
        """Auto-explore toward unexplored ground until something happens."""
        self._require_phase("explore")
        run = self._require_run()
        gl = self._require_game_loop()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        try:
            self.run, results, trail = gl.dungeon.explore(run)
        except DungeonError as e:
            raise AgentError(str(e)) from e
        return self._finish_walk(results, trail)

    # Named travel targets → map glyphs (tiles or entities)
    _TILE_TARGETS: dict[str, str] = {
        "stairs": ">", ">": ">", "down": ">",
        "entry": "<", "<": "<", "entrance": "<",
        "exit": "X", "way out": "X",
    }
    _ENTITY_TARGETS: dict[str, str] = {
        "item": "!", "items": "!", "!": "!",
        "gold": "$", "$": "$",
        "boss": "B",
    }

    def travel_to(self, target: str) -> str:
        """Travel by name: stairs/entry/exit, item/gold/boss, a pack letter,
        "explore", or coordinates "x,y". Picks the nearest by walking distance."""
        self._require_phase("travel")
        run = self._require_run()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        if run.zone_state is None or run.zone_state.floor is None:
            raise AgentError("Not on a dungeon floor.")
        floor = run.zone_state.floor
        t = (target or "").strip()
        # Map glyphs are case-sensitive: B is the boss, X the exit, and
        # lowercase letters are packs (pack b != boss, pack x != exit)
        if t == "B":
            t = "boss"
        elif t == "X":
            t = "exit"
        key = t if len(t) == 1 else t.lower()
        if key in ("explore", "unexplored", "?"):
            return self.explore()

        coords = re.fullmatch(r"\(?\s*(-?\d+)\s*[, ]\s*(-?\d+)\s*\)?", t)
        if coords:
            return self.travel(int(coords.group(1)), int(coords.group(2)))

        from heresiarch.engine.dungeon.rules import path_to

        candidates: list[tuple[int, int]] = []
        what = t
        if key in self._TILE_TARGETS:
            glyph = self._TILE_TARGETS[key]
            what = {">": "the stairs", "<": "the entry", "X": "the exit"}[glyph]
            candidates = [
                (x, y) for y in range(floor.height) for x in range(floor.width)
                if floor.tiles[y][x] == glyph and floor.is_explored(x, y)
            ]
        else:
            glyphs = S.floor_glyphs(floor)
            if key in self._ENTITY_TARGETS:
                g = self._ENTITY_TARGETS[key]
                what = {"!": "an item", "$": "gold", "B": "the boss"}[g]
                candidates = [(e.x, e.y) for gl_, e in glyphs if gl_ == g]
                if not candidates and g == "B":
                    # Bosses never leave their room: once you've seen where
                    # it stands, you can walk back to it out of sight
                    from heresiarch.engine.dungeon.models import EntityKind
                    candidates = [
                        (e.x, e.y) for e in floor.entities
                        if e.kind == EntityKind.BOSS and floor.is_explored(e.x, e.y)
                    ]
            elif len(key) == 1 and key.isalpha() and key.islower():
                what = f"pack {key}"
                candidates = [(e.x, e.y) for gl_, e in glyphs if gl_ == key]
            else:
                raise AgentError(
                    f"Unknown travel target {target!r}. Use stairs, entry, exit, "
                    "item, gold, boss, a pack letter (a-z), explore, or x,y."
                )
        if not candidates:
            hint = " Try `explore`." if what in ("the stairs", "the exit") else ""
            raise AgentError(f"You don't know where {what} is yet.{hint}")
        # Nearest by walking distance (packs don't block their own tile)
        best: tuple[int, int] | None = None
        best_len = 10**9
        for cx, cy in candidates:
            if (cx, cy) == (floor.player_x, floor.player_y):
                raise AgentError(f"You're already on {what}.")
            path = path_to(floor, cx, cy)
            if path is not None and len(path) < best_len:
                best, best_len = (cx, cy), len(path)
        if best is None:
            # Let travel produce its precise reason (blocked vs. unknown way)
            cx, cy = candidates[0]
            return self.travel(cx, cy)
        return self.travel(*best)

    def _finish_walk(
        self, results: list[StepResult], trail: list[tuple[int, int]],
    ) -> str:
        """Shared tail of travel/explore: animate trail, merge messages."""
        self._last_trail = trail
        if not results:
            return self._zone_view_text()
        final = results[-1]
        msgs = [m for r in results for m in r.messages]
        final = final.model_copy(update={"messages": msgs})
        return self._after_turn(final)

    def _map_turn(self, direction: Direction | None) -> str:
        run = self._require_run()
        gl = self._require_game_loop()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        try:
            self.run, result = gl.dungeon.step(run, direction)
        except DungeonError as e:
            raise AgentError(str(e)) from e
        floor = self.run.zone_state.floor if self.run.zone_state else None
        self._last_trail = (
            [(floor.player_x, floor.player_y)]
            if floor is not None and result.turn_spent else []
        )
        return self._after_turn(result)

    def _after_turn(self, result: StepResult) -> str:
        gl = self._require_game_loop()
        self._last_step = result

        if result.outcome == StepOutcome.CONTACT:
            try:
                self.run, enemies = gl.dungeon.build_engagement(
                    self.run, result.engaged_entity_ids,
                )
            except (DungeonError, ValueError) as e:
                raise AgentError(str(e)) from e
            self._engaged_entity_ids = list(result.engaged_entity_ids)
            text = self._start_combat(enemies, initiative=result.initiative)
            header = "\n".join(result.messages)
            if self._combat_opening[1]:
                header += f"\n{self._combat_opening[1]}"
            if len(result.engaged_entity_ids) > 1:
                header += f"\n{len(result.engaged_entity_ids) - 1} more pack(s) join the fight!"
            return header + "\n\n" + text
        return self._zone_view_text()

    def escape(self, item_id: str) -> str:
        """Use an escape item: out of the zone from anywhere — even mid-fight."""
        self._require_phase("escape")
        run = self._require_run()
        gl = self._require_game_loop()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode — just leave_zone.")
        try:
            if self.phase == Phase.COMBAT:
                if self._combat_state is None:
                    raise AgentError("No active combat.")
                run = gl.dungeon.escape_combat(run, self._combat_state, item_id)
                lead = "You tear the ofuda — the fight dissolves around you."
                self._combat_state = None
                self._engaged_entity_ids = []
                self._combat_opening = ("", "")
                self._round_events = []
            else:
                run = gl.dungeon.escape(run, item_id)
                lead = "You tear the ofuda and the floor falls away."
        except DungeonError as e:
            raise AgentError(str(e)) from e
        self.run = gl.leave_zone(run)
        self._last_step = None
        self._last_trail = []  # the trail animates one step, once
        self.phase = Phase.ZONE_SELECT
        self._autosave()
        zones = gl.get_available_zones(self.run)
        return lead + "\n\n" + S.summarize_zone_select(self.run, zones, self.game_data)

    def descend(self) -> str:
        """Take the stairs you're standing on down to the next floor."""
        self._require_phase("descend")
        run = self._require_run()
        gl = self._require_game_loop()
        if not self.dungeon_mode:
            raise AgentError("Not in dungeon mode.")
        try:
            self.run = gl.dungeon.descend(run)
        except DungeonError as e:
            raise AgentError(str(e)) from e
        self._last_step = None
        self._last_trail = []  # the trail animates one step, once
        self._autosave()
        return self._zone_view_text()

    def _start_combat(
        self,
        enemies: list[EnemyInstance],
        initiative: Initiative | None = None,
    ) -> str:
        run = self._require_run()
        gl = self._require_game_loop()
        self._current_enemies = enemies

        # Get active party characters for combat
        characters = [
            run.party.characters[cid]
            for cid in run.party.active
            if cid in run.party.characters
        ]

        self._combat_state = gl.combat_engine.initialize_combat(
            characters, enemies, party_gold=run.party.money
        )
        apply_initiative(self._combat_state, initiative)
        self._combat_opening = _opening_for(initiative, self._last_step)

        # Map combatant IDs to template IDs (enemies are created in same order)
        self._enemy_combatant_templates = {}
        for i, c in enumerate(self._combat_state.enemy_combatants):
            if i < len(enemies):
                self._enemy_combatant_templates[c.id] = enemies[i].template_id

        self._round_events = []
        self._encounter_rounds = []
        self._round_start_hp = {
            c.id: c.current_hp
            for c in (
                self._combat_state.player_combatants
                + self._combat_state.enemy_combatants
            )
        }
        self.phase = Phase.COMBAT

        return S.summarize_combat(
            self._combat_state, run, self.game_data,
        )

    def submit_decisions(self, decisions: dict[str, Any]) -> str:
        """Submit one round of combat decisions for all player characters."""
        self._require_phase("submit_decisions")
        run = self._require_run()
        gl = self._require_game_loop()
        combat = self._combat_state
        if combat is None:
            raise AgentError("No active combat.")

        # Translate agent decisions into PlayerTurnDecision objects
        try:
            player_decisions = self._parse_decisions(decisions, combat)
        except (ValueError, KeyError) as e:
            raise AgentError(f"Invalid decisions: {e}") from e

        return self._run_combat_round(player_decisions, run, gl, combat)

    def auto_battle_round(self) -> str:
        """Replay one round from the last recorded victory vs this enemy group.

        Mirrors the TUI's auto-battle: decisions are validated against the
        live combat (dead targets remapped, cooldowns respected, cheat AP
        capped). Raises if no matching record or the strategy is exhausted.
        """
        self._require_phase("auto_battle_round")
        run = self._require_run()
        gl = self._require_game_loop()
        combat = self._combat_state
        if combat is None:
            raise AgentError("No active combat.")

        from heresiarch.engine.replay import (
            build_replay_decisions,
            find_matching_record,
        )

        record = find_matching_record(
            run.battle_record.encounters,
            list(self._enemy_combatant_templates.values()),
        )
        if record is None:
            raise AgentError(
                "No recorded victory against this enemy group — "
                "auto-battle needs a past win to replay."
            )
        if combat.round_number >= len(record.rounds):
            raise AgentError(
                "Auto-battle strategy exhausted — decide this round manually."
            )

        round_record = record.rounds[combat.round_number]
        player_decisions = build_replay_decisions(
            round_record, combat, self.game_data.abilities,
            list(run.party.stash),
        )
        return self._run_combat_round(player_decisions, run, gl, combat)

    def _run_combat_round(
        self,
        player_decisions: dict[str, PlayerTurnDecision],
        run: RunState,
        gl: GameLoop,
        combat: CombatState,
    ) -> str:
        """Process one combat round: engine call, bookkeeping, resolution."""
        # Every template, not just the opening roster: enemies that appear
        # mid-fight (mitosis splits, summons) need their AI tables too, or
        # the engine silently skips their turns.
        enemy_templates = self.game_data.enemies

        # Snapshot pre-round events count to extract this round's events
        pre_event_count = len(combat.log)

        # Snapshot HP so clients can animate bars while replaying events
        self._round_start_hp = {
            c.id: c.current_hp
            for c in combat.player_combatants + combat.enemy_combatants
        }

        # Process the round
        new_combat = gl.combat_engine.process_round(
            combat, player_decisions, enemy_templates,
        )
        self._combat_state = new_combat

        # Remove consumed items from stash
        if new_combat.consumed_items:
            new_stash = list(run.party.stash)
            for item_id in new_combat.consumed_items:
                try:
                    new_stash.remove(item_id)
                except ValueError:
                    pass  # item already removed (shouldn't happen)
            new_party = run.party.model_copy(update={"stash": new_stash})
            run = run.model_copy(update={"party": new_party})
            self.run = run

        # Extract this round's events
        self._round_events = new_combat.log[pre_event_count:]

        # Record round for battle history
        player_hp = {
            c.id: c.current_hp
            for c in new_combat.player_combatants
        }
        enemy_hp = {
            c.id: c.current_hp
            for c in new_combat.enemy_combatants
        }
        round_record = RoundRecord(
            round_number=new_combat.round_number,
            player_decisions=player_decisions,
            events=self._round_events,
            player_hp=player_hp,
            enemy_hp=enemy_hp,
        )
        self._encounter_rounds.append(round_record)

        # Check if combat is over
        if new_combat.is_finished:
            return self._resolve_combat(new_combat, run, gl)

        # Combat continues
        return S.summarize_combat(
            new_combat, run, self.game_data,
            last_round_events=self._round_events,
        )

    def get_combat_state(self) -> str:
        """Re-fetch current combat state."""
        self._require_phase("get_combat_state")
        run = self._require_run()
        if self._combat_state is None:
            raise AgentError("No active combat.")
        return S.summarize_combat(
            self._combat_state, run, self.game_data,
            last_round_events=self._round_events,
        )

    def _resolve_combat(
        self, combat: CombatState, run: RunState, gl: GameLoop,
    ) -> str:
        """Handle combat end: build result, resolve XP/loot, update phase."""
        # Build CombatResult from final combat state
        combat_result = self._build_combat_result(combat, run)
        self._last_combat_result = combat_result

        self._last_xp_awards = {}

        if not combat_result.player_won:
            # Defeat — format events BEFORE clearing combat state
            final_events = self._format_round_events()
            self._record_encounter(combat, combat_result, run)
            self.run = gl.handle_death(self.run or run)
            self._combat_state = None
            self.phase = Phase.DEAD
            self._autosave()
            return (
                final_events
                + "\n\n"
                + S.summarize_death(self.run, self.game_data)
            )

        # Victory: format events BEFORE clearing combat state
        final_events = self._format_round_events()

        new_run, loot = gl.resolve_combat_result(run, combat_result)
        self._last_loot = loot

        # XP/level deltas for survivors: before-run vs after-run compare,
        # so frontends can show "+N XP" and "LEVEL UP" without re-deriving
        # the reward math.
        for cid in combat_result.surviving_character_ids:
            before = run.party.characters.get(cid)
            after = new_run.party.characters.get(cid)
            if before is not None and after is not None:
                self._last_xp_awards[cid] = XpAward(
                    xp_gained=max(0, after.xp - before.xp),
                    levels_gained=max(0, after.level - before.level),
                )

        # Advance zone (increment encounter or overstay counter). In dungeon
        # mode the fought packs leave the map instead.
        if self._engaged_entity_ids:
            new_run = gl.dungeon.resolve_engagement(new_run, self._engaged_entity_ids)
            self._engaged_entity_ids = []
        else:
            new_run = gl.advance_zone(new_run)
        self.run = new_run

        # Record encounter AFTER run state is updated
        self._record_encounter(combat, combat_result, self.run)

        self._combat_state = None
        self.phase = Phase.POST_COMBAT
        self._autosave()

        return (
            final_events
            + "\n\n"
            + S.summarize_post_combat(self.run, loot, combat_result, self.game_data)
        )

    def _build_combat_result(
        self, combat: CombatState, run: RunState,
    ) -> CombatResult:
        """Build CombatResult from final CombatState."""
        surviving_ids = [c.id for c in combat.player_combatants if c.is_alive]
        surviving_hp = {c.id: c.current_hp for c in combat.player_combatants if c.is_alive}

        defeated_templates: list[str] = []
        defeated_budgets: list[float] = []
        defeated_levels: list[int] = []
        defeated_xp_mults: list[float] = []
        defeated_gold_mults: list[float] = []
        for c in combat.enemy_combatants:
            if not c.is_alive:
                tmpl_id = self._enemy_combatant_templates.get(c.id, "")
                if tmpl_id:
                    defeated_templates.append(tmpl_id)
                    defeated_levels.append(c.level)
                    template = self.game_data.enemies.get(tmpl_id)
                    if template:
                        defeated_budgets.append(template.budget_multiplier)
                        defeated_xp_mults.append(template.xp_multiplier or 0.0)
                        defeated_gold_mults.append(template.gold_multiplier or 0.0)
                    else:
                        defeated_budgets.append(0.0)
                        defeated_xp_mults.append(0.0)
                        defeated_gold_mults.append(0.0)

        zone_level = 0
        if run.current_zone_id:
            zone = self.game_data.zones.get(run.current_zone_id)
            if zone:
                zone_level = zone.zone_level

        return CombatResult(
            player_won=combat.player_won or False,
            surviving_character_ids=surviving_ids,
            surviving_character_hp=surviving_hp,
            defeated_enemy_template_ids=defeated_templates,
            defeated_enemy_budget_multipliers=defeated_budgets,
            defeated_enemy_levels=defeated_levels,
            defeated_enemy_xp_multipliers=defeated_xp_mults,
            defeated_enemy_gold_multipliers=defeated_gold_mults,
            rounds_taken=combat.round_number,
            zone_level=zone_level,
            gold_stolen_by_enemies=combat.gold_stolen_by_enemies,
            gold_stolen_by_players=combat.gold_stolen_by_players,
        )

    def _record_encounter(
        self, combat: CombatState, result: CombatResult, run: RunState,
    ) -> None:
        """Record completed encounter in battle history."""
        zone_id = run.current_zone_id or ""
        encounter_idx = 0
        if run.zone_state:
            encounter_idx = run.zone_state.current_encounter_index

        # Compute damage totals from events
        total_dealt = 0
        total_taken = 0
        total_healing = 0
        deaths: list[str] = []
        player_ids = {c.id for c in combat.player_combatants}

        for event in combat.log:
            match event.event_type:
                case CombatEventType.DAMAGE_DEALT:
                    if event.actor_id in player_ids and not event.details.get("self_damage"):
                        total_dealt += event.value
                    elif event.target_id in player_ids:
                        total_taken += event.value
                case CombatEventType.HEALING:
                    if event.target_id in player_ids:
                        total_healing += event.value
                case CombatEventType.DEATH:
                    if event.target_id in player_ids:
                        deaths.append(event.target_id)
                case CombatEventType.DOT_TICK:
                    if event.target_id in player_ids:
                        total_taken += event.value
                    elif event.actor_id in player_ids:
                        total_dealt += event.value

        enemy_tmpl_ids = list(self._enemy_combatant_templates.values())
        record = EncounterRecord(
            zone_id=zone_id,
            encounter_index=encounter_idx,
            enemy_template_ids=enemy_tmpl_ids,
            rounds=self._encounter_rounds,
            result="victory" if result.player_won else "defeat",
            rounds_taken=result.rounds_taken,
            total_damage_dealt=total_dealt,
            total_damage_taken=total_taken,
            total_healing=total_healing,
            character_deaths=deaths,
        )

        # Add to run's battle record
        run_br = self.run or run
        new_encounters = list(run_br.battle_record.encounters) + [record]
        from heresiarch.engine.models.battle_record import BattleRecord
        new_br = BattleRecord(encounters=new_encounters)
        if self.run:
            self.run = self.run.model_copy(update={"battle_record": new_br})

    def _format_round_events(self) -> str:
        """Format the last round's events as text."""
        if not self._round_events or not self._combat_state:
            return ""
        lines: list[str] = []
        for event in self._round_events:
            rendered = S._render_combat_event(event, self._combat_state, self.game_data)
            if rendered:
                lines.append(rendered)
        return "\n".join(lines) if lines else ""

    def _parse_decisions(
        self,
        raw: dict[str, Any],
        combat: CombatState,
    ) -> dict[str, PlayerTurnDecision]:
        """Translate agent JSON decisions into PlayerTurnDecision objects.

        Supports "action": "use_item" with "item_id" and "target" fields.
        Using an item costs the character's primary action for the round.
        Item effects are resolved during turn order (not instant).
        """
        decisions: dict[str, PlayerTurnDecision] = {}

        # Validate all living players have decisions
        living_players = [c for c in combat.player_combatants if c.is_alive]
        living_ids = {c.id for c in living_players}

        for cid in raw:
            if cid not in living_ids:
                raise ValueError(
                    f"'{cid}' is not a living player combatant. "
                    f"Living: {', '.join(sorted(living_ids))}"
                )

        missing = living_ids - set(raw.keys())
        if missing:
            raise ValueError(
                f"Missing decisions for: {', '.join(sorted(missing))}. "
                f"All living characters need decisions."
            )

        # Track claimed items so the same item can't be used twice
        run = self._require_run()
        remaining_stash = list(run.party.stash)

        for cid, dec in raw.items():
            combatant = combat.get_combatant(cid)
            if combatant is None:
                raise ValueError(f"Unknown combatant: {cid}")

            mode_str = dec.get("mode", "normal").upper()
            try:
                mode = CheatSurviveChoice(mode_str)
            except ValueError:
                raise ValueError(
                    f"{cid}: invalid mode '{mode_str}'. Use 'normal', 'cheat', or 'survive'."
                )

            # --- Survive: no action, just bank AP + reduce damage ---
            if mode == CheatSurviveChoice.SURVIVE:
                decisions[cid] = PlayerTurnDecision(
                    combatant_id=cid,
                    cheat_survive=CheatSurviveChoice.SURVIVE,
                )
                continue

            # --- Primary action: ability or item use ---
            action_id = dec.get("action")
            target_id = dec.get("target")
            primary_action = None

            if action_id == "use_item":
                primary_action = self._validate_item_action(
                    cid, dec, combat, remaining_stash,
                )
            elif action_id == "wait":
                # Windup push as the primary action (TUI parity). While a
                # character is charging, the engine consumes their turn
                # with the charge tick; "wait" is the honest way to say
                # "let it happen" instead of submitting a discarded attack.
                primary_action = CombatAction(
                    actor_id=cid, is_windup_push=True,
                )
            elif action_id:
                # Ability use
                if action_id not in combatant.ability_ids:
                    raise ValueError(
                        f"{cid}: doesn't know ability '{action_id}'. "
                        f"Available: {', '.join(combatant.ability_ids)}"
                    )
                cd = combatant.cooldowns.get(action_id, 0)
                if cd > 0:
                    raise ValueError(
                        f"{cid}: {action_id} is on cooldown ({cd} rounds remaining)"
                    )
                targets = [target_id] if target_id else []
                primary_action = CombatAction(
                    actor_id=cid,
                    ability_id=action_id,
                    target_ids=targets,
                )

            # --- Cheat extra actions: each can be ability or item ---
            cheat_extras: list[CombatAction] = []
            ap_spend = dec.get("ap_spend", 0)
            if mode == CheatSurviveChoice.CHEAT:
                if ap_spend > combatant.action_points:
                    raise ValueError(
                        f"{cid}: wants to spend {ap_spend} AP but only has {combatant.action_points}"
                    )
                for extra in dec.get("cheat_extras", []):
                    extra_action = extra.get("ability", extra.get("action", ""))
                    if extra_action == "wait":
                        cheat_extras.append(CombatAction(
                            actor_id=cid, is_windup_push=True,
                        ))
                    elif extra_action == "use_item":
                        cheat_extras.append(self._validate_item_action(
                            cid, extra, combat, remaining_stash,
                        ))
                    else:
                        cheat_extras.append(CombatAction(
                            actor_id=cid,
                            ability_id=extra_action,
                            target_ids=[extra["target"]] if extra.get("target") else [],
                        ))

            # --- Speed bonus actions: agent-chosen, same format as cheat_extras ---
            bonus_acts: list[CombatAction] = []
            for ba in dec.get("bonus_actions", []):
                ba_action = ba.get("ability", ba.get("action", ""))
                if ba_action == "wait":
                    bonus_acts.append(CombatAction(
                        actor_id=cid, is_windup_push=True,
                    ))
                elif ba_action == "use_item":
                    bonus_acts.append(self._validate_item_action(
                        cid, ba, combat, remaining_stash,
                    ))
                else:
                    bonus_acts.append(CombatAction(
                        actor_id=cid,
                        ability_id=ba_action,
                        target_ids=[ba["target"]] if ba.get("target") else [],
                    ))

            decisions[cid] = PlayerTurnDecision(
                combatant_id=cid,
                cheat_survive=mode,
                cheat_actions=ap_spend,
                primary_action=primary_action,
                cheat_extra_actions=cheat_extras,
                bonus_actions=bonus_acts,
            )

        return decisions

    def _validate_item_action(
        self,
        cid: str,
        dec: dict[str, Any],
        combat: CombatState,
        remaining_stash: list[str],
    ) -> CombatAction:
        """Validate an item use and return a CombatAction for it.

        Claims the item from remaining_stash so the same copy can't be
        used twice in one round.  The actual effect is resolved during
        turn order by CombatEngine._resolve_item_action().
        """
        item_id = dec.get("item_id")
        target_id = dec.get("target", cid)

        if not item_id:
            raise ValueError(f"{cid}: use_item requires 'item_id'.")

        if item_id not in remaining_stash:
            raise ValueError(
                f"{cid}: '{item_id}' not in stash. "
                f"Stash: {', '.join(remaining_stash) or 'empty'}"
            )

        item = self.game_data.items.get(item_id)
        if item is None:
            run = self._require_run()
            item = run.party.items.get(item_id)
        if item is None or not item.is_consumable:
            raise ValueError(f"{cid}: '{item_id}' is not a consumable.")
        if item.escape_zone:
            raise ValueError(
                f"{cid}: '{item_id}' is an escape item — use the escape action, "
                "not a combat item use."
            )

        target = combat.get_combatant(target_id)
        if target is None or not target.is_player:
            raise ValueError(f"{cid}: '{target_id}' is not a player combatant.")
        if not target.is_alive:
            raise ValueError(f"{cid}: '{target_id}' is dead.")

        # Claim from remaining stash (prevents double-use of same copy)
        remaining_stash.remove(item_id)

        return CombatAction(
            actor_id=cid,
            ability_id="use_item",
            item_id=item_id,
            target_ids=[target_id],
        )

    # ------------------------------------------------------------------
    # Post-Combat
    # ------------------------------------------------------------------

    def pick_loot(self, item_ids: list[str]) -> str:
        """Select which dropped items to keep."""
        self._require_phase("pick_loot")
        run = self._require_run()
        gl = self._require_game_loop()
        loot = self._last_loot

        if loot is None:
            raise AgentError("No loot to pick from.")

        # Validate item IDs
        available = set(loot.item_ids)
        for iid in item_ids:
            if iid not in available:
                raise AgentError(
                    f"'{iid}' is not in the loot drops. "
                    f"Available: {', '.join(sorted(available))}"
                )

        try:
            self.run = gl.apply_loot(run, loot, item_ids)
        except ValueError as e:
            raise AgentError(str(e)) from e

        self._last_loot = None
        self._last_xp_awards = {}

        # Region victory: final zone fully cleared. The TUI detects this
        # inside its post-combat screen; the session must do it here or
        # agent/mobile runs can beat the final boss and never "win".
        zone = self.game_data.zones.get(self.run.current_zone_id or "")
        zs = self.run.zone_state
        if zone is not None and zone.is_final and zs is not None and zs.is_cleared:
            self.phase = Phase.VICTORY
            self._autosave()
            return (
                "REGION CLEARED — VICTORY!\n\n"
                + S.summarize_run_report(self.run, self.game_data)
            )

        # Check for recruitment
        if self._should_offer_recruitment():
            self._generate_recruitment()
            return S.summarize_recruitment(
                self._current_candidate,  # type: ignore[arg-type]
                gl.recruitment_engine.get_inspection_level(self.run.party.cha),
                self.run.party.cha,
                self.run,
                self.game_data,
            )

        self.phase = Phase.IN_ZONE
        self._last_step = self._chain_warning()
        self._last_trail = []  # the trail animates one step, once
        return self._zone_view_text()

    def _chain_warning(self) -> StepResult | None:
        """Back on the map after a fight with another pack beside you:
        say so — the pacing is the player's call (bump / heal / flee)."""
        run = self.run
        if (
            not self.dungeon_mode or run is None or run.zone_state is None
            or run.zone_state.floor is None
        ):
            return None
        from heresiarch.engine.dungeon.rules import adjacent_threats, pack_label

        threats = adjacent_threats(run.zone_state.floor)
        if not threats:
            return None
        names = ", ".join(pack_label(e) for e in threats)
        return StepResult(
            outcome=StepOutcome.WAITED,
            turn_spent=False,
            messages=[
                f"{names} is right beside you — strike first, heal, "
                "or flee. Wait and it ambushes."
            ],
        )

    def _should_offer_recruitment(self) -> bool:
        """Check if a recruitment event should trigger."""
        run = self._require_run()
        gl = self._require_game_loop()

        if run.zone_state is None or run.current_zone_id is None:
            return False

        # Only offer during normal zone progression, not after clearing
        if run.zone_state.is_cleared:
            return False

        # Already offered this zone visit
        if run.zone_state.recruitment_offered:
            return False

        zone = self.game_data.zones.get(run.current_zone_id)
        if zone is None or zone.recruitment_chance <= 0:
            return False

        # Roll recruitment chance
        if gl.rng.random() >= zone.recruitment_chance:
            return False

        return True

    def _generate_recruitment(self) -> None:
        """Generate a recruitment candidate and set phase."""
        run = self._require_run()
        gl = self._require_game_loop()

        zone = self.game_data.zones.get(run.current_zone_id or "")
        zone_level = zone.zone_level if zone else 1
        level_range = zone.enemy_level_range if zone else None
        shop_pool = gl.resolve_town_shop(run)

        exclude: list[str] = []
        if run.last_recruit_job_id:
            exclude.append(run.last_recruit_job_id)

        self._current_candidate = gl.recruitment_engine.generate_candidate(
            zone_level=zone_level,
            exclude_job_ids=exclude,
            shop_pool=shop_pool,
            level_range=level_range,
        )

        # Mark recruitment as offered in zone state
        if run.zone_state:
            new_zs = run.zone_state.model_copy(update={"recruitment_offered": True})
            self.run = run.model_copy(update={"zone_state": new_zs})

        self.phase = Phase.RECRUITING

    # ------------------------------------------------------------------
    # Recruitment
    # ------------------------------------------------------------------

    def inspect_candidate(self) -> str:
        """Get detailed info about the recruitment candidate."""
        self._require_phase("inspect_candidate")
        run = self._require_run()
        gl = self._require_game_loop()

        if self._current_candidate is None:
            raise AgentError("No recruitment candidate.")

        level = gl.recruitment_engine.get_inspection_level(run.party.cha)
        return S.summarize_recruitment(
            self._current_candidate, level, run.party.cha,
            run, self.game_data,
        )

    def recruit(self, accept: bool) -> str:
        """Accept or decline the recruitment candidate."""
        self._require_phase("recruit")
        run = self._require_run()
        gl = self._require_game_loop()

        if self._current_candidate is None:
            raise AgentError("No recruitment candidate.")

        if accept:
            try:
                new_party = gl.recruitment_engine.recruit(
                    run.party, self._current_candidate,
                )
                self.run = run.model_copy(update={
                    "party": new_party,
                    "last_recruit_job_id": self._current_candidate.character.job_id,
                })
                result = f"Recruited {self._current_candidate.character.name}!\n\n"
            except ValueError as e:
                raise AgentError(str(e)) from e
        else:
            result = f"Declined {self._current_candidate.character.name}.\n\n"

        self._current_candidate = None
        self.phase = Phase.IN_ZONE
        self._last_step = self._chain_warning()
        self._last_trail = []  # the trail animates one step, once
        return result + self._zone_view_text()

    # ------------------------------------------------------------------
    # Party Management
    # ------------------------------------------------------------------

    def party_status(self) -> str:
        """Full party detail view."""
        self._require_phase("party_status")
        run = self._require_run()
        return S.summarize_party(run, self.game_data)

    def equip(self, character_id: str, item_id: str, slot: str) -> str:
        """Equip an item from stash."""
        self._require_phase("equip")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.equip_item(run, character_id, item_id, slot)
        except ValueError as e:
            raise AgentError(str(e)) from e

        char = self.run.party.characters[character_id]
        return (
            f"Equipped {item_id} on {char.name} ({slot}).\n\n"
            f"Updated stats: {S._stat_line(char)}\n"
            f"HP: {char.current_hp}/{char.max_hp}"
        )

    def unequip(self, character_id: str, slot: str) -> str:
        """Unequip from a slot."""
        self._require_phase("unequip")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.unequip_item(run, character_id, slot)
        except ValueError as e:
            raise AgentError(str(e)) from e

        char = self.run.party.characters[character_id]
        return (
            f"Unequipped {slot} from {char.name}.\n\n"
            f"Updated stats: {S._stat_line(char)}\n"
            f"HP: {char.current_hp}/{char.max_hp}"
        )

    def swap_roster(
        self, active_id: str | None = None, reserve_id: str | None = None,
    ) -> str:
        """Swap active/reserve party members."""
        self._require_phase("swap_roster")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            if active_id and reserve_id:
                self.run = gl.swap_party_member(run, active_id, reserve_id)
            elif reserve_id:
                self.run = gl.promote_to_active(run, reserve_id)
            elif active_id:
                self.run = gl.bench_to_reserve(run, active_id)
            else:
                raise AgentError("Provide active_id, reserve_id, or both.")
        except ValueError as e:
            raise AgentError(str(e)) from e

        active_names = [
            self.run.party.characters[cid].name
            for cid in self.run.party.active
        ]
        reserve_names = [
            self.run.party.characters[cid].name
            for cid in self.run.party.reserve
        ]

        return (
            f"Roster updated.\n"
            f"Active: {', '.join(active_names)}\n"
            f"Reserve: {', '.join(reserve_names) or 'none'}"
        )

    def dismiss(self, character_id: str) -> str:
        """Dismiss a party member. They leave with their equipped gear.

        Returns a warning-style summary showing what will be lost.
        """
        self._require_phase("dismiss")
        run = self._require_run()
        gl = self._require_game_loop()

        if character_id not in run.party.characters:
            raise AgentError(f"Character {character_id!r} not in party")

        char = run.party.characters[character_id]
        job_name = S._job_name(char.job_id, self.game_data)

        # Build the list of gear that will be lost
        lost_items: list[str] = []
        for slot, item_id_val in char.equipment.items():
            if item_id_val:
                item = run.party.items.get(item_id_val)
                name = item.name if item else item_id_val
                lost_items.append(f"  {slot}: {name}")

        try:
            self.run = gl.dismiss_character(run, character_id)
        except ValueError as e:
            raise AgentError(str(e)) from e

        lines = [
            f"Dismissed {char.name} ({job_name} Lv{char.level}).",
        ]
        if lost_items:
            lines.append("Equipment lost:")
            lines.extend(lost_items)
        else:
            lines.append("(No equipped items lost.)")

        active_names = [
            self.run.party.characters[cid].name
            for cid in self.run.party.active
        ]
        reserve_names = [
            self.run.party.characters[cid].name
            for cid in self.run.party.reserve
        ]
        lines.append(f"\nRoster — Active: {', '.join(active_names)}")
        lines.append(f"Reserve: {', '.join(reserve_names) or 'none'}")
        return "\n".join(lines)

    def drop_item(self, item_id: str) -> str:
        """Discard an item from the stash. Frees a slot; the item is lost."""
        self._require_phase("drop_item")
        run = self._require_run()

        if item_id not in run.party.stash:
            raise AgentError(
                f"'{item_id}' is not in the stash. "
                f"Stash: {', '.join(run.party.stash) or 'empty'}"
            )

        new_stash = list(run.party.stash)
        new_stash.remove(item_id)
        new_party = run.party.model_copy(update={"stash": new_stash})
        self.run = run.model_copy(update={"party": new_party})

        item = self.game_data.items.get(item_id) or run.party.items.get(item_id)
        name = item.name if item else item_id
        return (
            f"Dropped {name}. "
            f"Stash: {len(new_stash)}/10"
        )

    def use_scroll(self, item_id: str, character_id: str) -> str:
        """Use a teach scroll."""
        self._require_phase("use_scroll")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.use_teach_scroll(run, item_id, character_id)
        except ValueError as e:
            raise AgentError(str(e)) from e

        char = self.run.party.characters[character_id]
        return self._item_turn(
            f"Used {item_id} on {char.name}.\n"
            f"Abilities: {', '.join(char.abilities)}"
        )

    def use_consumable(self, item_id: str, character_id: str) -> str:
        """Use a consumable."""
        self._require_phase("use_consumable")
        run = self._require_run()
        gl = self._require_game_loop()

        old_hp = run.party.characters[character_id].current_hp

        try:
            self.run = gl.use_consumable(run, item_id, character_id)
        except ValueError as e:
            raise AgentError(str(e)) from e

        char = self.run.party.characters[character_id]
        healed = char.current_hp - old_hp
        text = (
            f"Used {item_id} on {char.name}. Healed {healed} HP.\n"
            f"HP: {char.current_hp}/{char.max_hp}"
        )
        return self._item_turn(text)

    def _item_turn(self, text: str) -> str:
        """On a dungeon floor, using an item is a turn: packs act after it.

        (PMD rule; designer 2026-11-25.) An adjacent alerted pack can
        therefore ambush you mid-heal — heal-or-strike-first is a real
        trade in a fight chain. Menus off the floor stay free.
        """
        run = self.run
        if (
            not self.dungeon_mode
            or self.phase != Phase.IN_ZONE
            or run is None
            or run.zone_state is None
            or run.zone_state.floor is None
        ):
            return text
        view = self._map_turn(None)
        if self._last_step is not None:
            self._last_step.messages.insert(0, text.split("\n")[0])
        return text + "\n\n" + view

    def mc_swap_job(self, job_id: str) -> str:
        """Change MC's job."""
        self._require_phase("mc_swap_job")
        run = self._require_run()
        gl = self._require_game_loop()

        try:
            self.run = gl.mc_swap_job(run, job_id)
        except ValueError as e:
            raise AgentError(str(e)) from e

        mc = None
        for char in self.run.party.characters.values():
            if char.is_mc:
                mc = char
                break

        if mc:
            return (
                f"Job swapped to {S._job_name(job_id, self.game_data)}!\n"
                f"Stats: {S._stat_line(mc)}\n"
                f"Abilities: {', '.join(mc.abilities)}\n"
                f"HP: {mc.current_hp}/{mc.max_hp}"
            )
        return f"Job swapped to {job_id}."

    # ------------------------------------------------------------------
    # Shopping
    # ------------------------------------------------------------------

    def shop_browse(self) -> str:
        """View town shop."""
        self._require_phase("shop_browse")
        run = self._require_run()
        gl = self._require_game_loop()

        shop = ShopInventory(
            available_items=gl.resolve_town_shop(run),
            zone_level=1,
        )
        return S.summarize_shop(shop, run, self.game_data)

    def shop_buy(self, item_id: str) -> str:
        """Buy an item from the town shop."""
        self._require_phase("shop_buy")
        run = self._require_run()
        gl = self._require_game_loop()

        town_shop = gl.resolve_town_shop(run)
        if item_id not in town_shop:
            raise AgentError(
                f"'{item_id}' not in this shop. "
                f"Available: {', '.join(town_shop)}"
            )

        item = self.game_data.items.get(item_id)
        if not item:
            raise AgentError(f"Unknown item: {item_id}")

        price = calculate_buy_price(item.base_price, run.party.cha)

        try:
            new_party = gl.shop_engine.buy_item(run.party, item_id, price)
            self.run = run.model_copy(update={"party": new_party})
        except ValueError as e:
            raise AgentError(str(e)) from e

        return (
            f"Bought {item.name} for {price}g.\n"
            f"Gold: {self.run.party.money} | "
            f"Stash: {len(self.run.party.stash)}/10"
        )

    def shop_sell(self, item_id: str) -> str:
        """Sell an item from stash."""
        self._require_phase("shop_sell")
        run = self._require_run()
        gl = self._require_game_loop()

        # Check item isn't equipped
        for char in run.party.characters.values():
            for slot, eid in char.equipment.items():
                if eid == item_id:
                    raise AgentError(
                        f"'{item_id}' is equipped on {char.name} ({slot}). Unequip first."
                    )

        try:
            new_party = gl.shop_engine.sell_item(run.party, item_id)
            self.run = run.model_copy(update={"party": new_party})
        except ValueError as e:
            raise AgentError(str(e)) from e

        item = self.game_data.items.get(item_id)
        sell_price = calculate_sell_price(item.base_price) if item else 0

        return (
            f"Sold {item.name if item else item_id} for {sell_price}g.\n"
            f"Gold: {self.run.party.money} | "
            f"Stash: {len(self.run.party.stash)}/10"
        )

    # ------------------------------------------------------------------
    # Lookup (available in all phases)
    # ------------------------------------------------------------------

    def lookup_job(self, job_id: str) -> str:
        self._require_phase("lookup_job")
        return L.lookup_job_view(job_id, self.game_data)

    def lookup_ability(self, ability_id: str) -> str:
        self._require_phase("lookup_ability")
        return L.lookup_ability_view(ability_id, self.game_data)

    def lookup_item(self, item_id: str) -> str:
        self._require_phase("lookup_item")
        return L.lookup_item_view(item_id, self.game_data)

    def lookup_enemy(self, enemy_id: str) -> str:
        self._require_phase("lookup_enemy")
        return L.lookup_enemy_view(enemy_id, self.game_data)

    def lookup_zone(self, zone_id: str) -> str:
        self._require_phase("lookup_zone")
        return L.lookup_zone_view(zone_id, self.game_data)

    def lookup_formula(self, topic: str) -> str:
        self._require_phase("lookup_formula")
        return L.lookup_formula_view(topic)

    # ------------------------------------------------------------------
    # Analytics
    # ------------------------------------------------------------------

    def get_battle_record(self) -> str:
        self._require_phase("get_battle_record")
        run = self._require_run()
        return S.summarize_run_report(run, self.game_data)

    def get_run_summary(self) -> str:
        self._require_phase("get_run_summary")
        run = self._require_run()
        return S.summarize_run_report(run, self.game_data)

    # ------------------------------------------------------------------
    # Notes (persist across runs)
    # ------------------------------------------------------------------

    def _load_notes(self) -> dict[str, str]:
        """Load notes from disk."""
        try:
            if self._notes_path.exists():
                return json.loads(self._notes_path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
        return {}

    def _save_notes_to_disk(self) -> None:
        """Persist notes to disk."""
        try:
            self._notes_path.write_text(json.dumps(self._notes, indent=2))
        except OSError:
            pass  # Best-effort persistence

    def save_note(self, key: str, content: str) -> str:
        """Save a named note. Persists across runs."""
        self._require_phase("save_note")
        self._notes[key] = content
        self._save_notes_to_disk()
        return f"Saved note '{key}'."

    def read_notes(self) -> str:
        """Read all saved notes."""
        self._require_phase("read_notes")
        if not self._notes:
            return "No notes saved yet."
        lines = ["=== AGENT NOTES ===", ""]
        for key, content in self._notes.items():
            lines.append(f"[{key}]")
            lines.append(content)
            lines.append("")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Save / Load (persist runs across restarts)
    # ------------------------------------------------------------------

    def _get_saves_dir(self) -> Path:
        """Get the saves directory, creating it if needed."""
        saves_dir = self._notes_path.parent / "agent_saves"
        saves_dir.mkdir(exist_ok=True)
        return saves_dir

    def save_run(self, slot: str = "autosave") -> str:
        """Save current run state to disk. Survives server restarts."""
        run = self._require_run()
        saves_dir = self._get_saves_dir()

        save_data = {
            "phase": self.phase.value,
            "seed": self.seed,
            "run": run.model_dump(),
        }

        save_path = saves_dir / f"{slot}.json"
        try:
            save_path.write_text(json.dumps(save_data, indent=2, default=str))
        except OSError as e:
            raise AgentError(f"Failed to save: {e}") from e

        mc_name = ""
        for char in run.party.characters.values():
            if char.is_mc:
                mc_name = char.name
                break

        return (
            f"Saved to slot '{slot}'. "
            f"{mc_name} Lv{next((c.level for c in run.party.characters.values() if c.is_mc), '?')} | "
            f"Phase: {self.phase.value} | "
            f"Zones: {len(run.zones_completed)}/{len(self.game_data.zones)}"
        )

    def load_run(self, slot: str = "autosave") -> str:
        """Load a saved run from disk."""
        saves_dir = self._get_saves_dir()
        save_path = saves_dir / f"{slot}.json"

        if not save_path.exists():
            # List available saves
            available = [
                f.stem for f in saves_dir.glob("*.json")
            ]
            if available:
                return f"Save '{slot}' not found. Available: {', '.join(sorted(available))}"
            return f"Save '{slot}' not found. No saves exist."

        try:
            save_data = json.loads(save_path.read_text())
        except (json.JSONDecodeError, OSError) as e:
            raise AgentError(f"Failed to load save: {e}") from e

        # Reconstruct session state
        self.seed = save_data.get("seed")
        rng = random.Random(self.seed)
        self.game_loop = GameLoop(game_data=self.game_data, rng=rng)

        # Restore RunState from serialized data
        self.run = RunState.model_validate(save_data["run"])

        # Rehydrate derived fields (effective_stats, max_hp)
        self.run = self.game_loop.rehydrate_run(self.run)

        # Restore phase (default to zone_select if not in combat)
        phase_str = save_data.get("phase", "ZONE_SELECT")
        try:
            self.phase = Phase(phase_str)
        except ValueError:
            self.phase = Phase.ZONE_SELECT

        # Can't restore mid-combat state — drop to zone/select
        if self.phase == Phase.COMBAT:
            self.phase = Phase.IN_ZONE if self.run.current_zone_id else Phase.ZONE_SELECT
        if self.phase == Phase.POST_COMBAT:
            self.phase = Phase.IN_ZONE if self.run.current_zone_id else Phase.ZONE_SELECT
        if self.phase == Phase.RECRUITING:
            self.phase = Phase.IN_ZONE if self.run.current_zone_id else Phase.ZONE_SELECT

        # Clear combat state
        self._combat_state = None
        self._current_enemies = []
        self._round_events = []
        self._engaged_entity_ids = []  # the pack is still on the map
        self._last_step = None
        self._last_trail = []  # the trail animates one step, once
        if (
            self.dungeon_mode
            and self.phase == Phase.IN_ZONE
            and self.run.zone_state is not None
        ):
            try:
                self.run = self.game_loop.dungeon.ensure_floor(self.run)
            except ValueError:
                pass  # unknown zone in an old save — zone view will say so

        mc_name = ""
        mc_level = 0
        for char in self.run.party.characters.values():
            if char.is_mc:
                mc_name = char.name
                mc_level = char.level
                break

        return (
            f"Loaded '{slot}'. {mc_name} Lv{mc_level} | "
            f"Phase: {self.phase.value} | "
            f"Zones: {len(self.run.zones_completed)}/{len(self.game_data.zones)}\n\n"
            + self.get_state()
        )

    def list_saves(self) -> str:
        """List available save files."""
        saves_dir = self._get_saves_dir()
        saves = sorted(saves_dir.glob("*.json"))
        if not saves:
            return "No saves found."
        lines = ["=== SAVED RUNS ===", ""]
        for save_path in saves:
            try:
                data = json.loads(save_path.read_text())
                run_data = data.get("run", {})
                party = run_data.get("party", {})
                chars = party.get("characters", {})
                mc = next((c for c in chars.values() if c.get("is_mc")), {})
                name = mc.get("name", "?")
                level = mc.get("level", "?")
                zones = len(run_data.get("zones_completed", []))
                phase = data.get("phase", "?")
                lines.append(f"  {save_path.stem} -- {name} Lv{level} | {phase} | Zones: {zones}/7")
            except (json.JSONDecodeError, OSError):
                lines.append(f"  {save_path.stem} -- (corrupted)")
        return "\n".join(lines)
