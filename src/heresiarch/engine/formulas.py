"""All game formulas. Pure functions, no side effects.

Every function takes explicit arguments — no hidden state.
Constants are module-level for easy tuning.
"""

from __future__ import annotations

import math
import random
from typing import TYPE_CHECKING

from heresiarch.engine.models.combat_state import StatusEffect
from heresiarch.engine.models.items import (
    ConversionEffect,
    Item,
    ItemScaling,
    ScalingType,
)
from heresiarch.engine.models.stats import GrowthVector, StatBlock, StatType

if TYPE_CHECKING:
    from heresiarch.engine.models.jobs import JobTemplate

# --- Tunable Constants ---

HP_COEFFICIENT: float = 1.5
DEF_REDUCTION_RATIO: float = 0.5
RES_REDUCTION_RATIO: float = 0.5
RES_THRESHOLD_RATIO: float = 0.7
SPEED_BONUS_RATIO: float = 2.0  # 2x faster than slowest opponent → +1 bonus action
SURVIVE_DAMAGE_REDUCTION: float = 0.5
MAX_ACTION_POINT_BANK: int = 3
CHEAT_DEBT_PER_ACTION: int = 1
CHEAT_DEBT_RECOVERY_PER_TURN: int = 1

# Combat modifier constants
FRENZY_FLOOR: float = 1.5  # multiplier at chain 1 (immediate payoff)
FRENZY_GROWTH: float = 1.5  # per-chain exponential growth (1.5^chain)
INSIGHT_MULTIPLIER_PER_STACK: float = 0.4
THORNS_SCALING_PER_TIER: float = 0.2
THORNS_TIER_LEVELS: int = 10
MARK_DAMAGE_BONUS: float = 1.25
VENGEANCE_DEFAULT_DURATION: int = 4
COMMUNION_MAX_BONUS: float = 1.0  # Sacrist: max magical damage bonus at Communion knee
COMMUNION_RAMP_KNEE: float = 0.5  # Sacrist: missing-HP fraction at which Communion reaches max


# --- HP ---


def calculate_max_hp(
    base_hp: int,
    hp_growth: int,
    level: int,
    effective_def: int,
    hp_coefficient: float = HP_COEFFICIENT,
) -> int:
    """HP = base_hp + (hp_growth * level) + (DEF * hp_coefficient)"""
    return base_hp + (hp_growth * level) + int(effective_def * hp_coefficient)


# --- Stats at Level ---


def calculate_stats_at_level(growth: GrowthVector, level: int) -> StatBlock:
    """Compute raw stats from job growth at a given level.

    Each stat = (growth_bonus + 1) * level  (the +1 is the universal base floor)
    """
    return StatBlock(
        STR=growth.effective_growth(StatType.STR) * level,
        MAG=growth.effective_growth(StatType.MAG) * level,
        DEF=growth.effective_growth(StatType.DEF) * level,
        RES=growth.effective_growth(StatType.RES) * level,
        SPD=growth.effective_growth(StatType.SPD) * level,
    )


# --- Physical Damage ---


def calculate_physical_damage(
    ability_base: int,
    ability_coefficient: float,
    attacker_str: int,
    target_def: int,
    item_scaling_bonus: float = 0.0,
    pierce_percent: float = 0.0,
    def_reduction_ratio: float = DEF_REDUCTION_RATIO,
) -> int:
    """Calculate physical damage after DEF reduction.

    raw = ability_base + (coefficient * STR) + item_scaling_bonus
    reduction = target_DEF * def_reduction_ratio * (1 - pierce_percent)
    damage = max(1, raw - reduction)
    """
    raw = ability_base + (ability_coefficient * attacker_str) + item_scaling_bonus
    effective_def = target_def * def_reduction_ratio * (1.0 - pierce_percent)
    return max(1, int(raw - effective_def))


# --- Magical Damage ---


def calculate_magical_damage(
    ability_base: int,
    ability_coefficient: float,
    attacker_mag: int,
    target_res: int = 0,
    item_scaling_bonus: float = 0.0,
    pierce_percent: float = 0.0,
    res_reduction_ratio: float = RES_REDUCTION_RATIO,
) -> int:
    """Calculate magical damage after RES reduction.

    raw = ability_base + (coefficient * MAG) + item_scaling_bonus
    reduction = target_RES * res_reduction_ratio * (1 - pierce_percent)
    damage = max(1, raw - reduction)
    """
    raw = ability_base + (ability_coefficient * attacker_mag) + item_scaling_bonus
    effective_res = target_res * res_reduction_ratio * (1.0 - pierce_percent)
    return max(1, int(raw - effective_res))


# --- RES Threshold Gate ---


def check_res_gate(
    target_res: int,
    caster_mag: int,
    threshold_ratio: float = RES_THRESHOLD_RATIO,
) -> bool:
    """Check if secondary effects are RESISTED (blocked).

    Returns True if effects are resisted.
    Gate passes when target_RES >= caster_MAG * threshold_ratio.
    """
    return target_res >= caster_mag * threshold_ratio


# --- SPD Speed Bonus Actions ---


def calculate_speed_bonus(
    combatant_spd: int,
    slowest_opponent_spd: int,
    ratio: float = SPEED_BONUS_RATIO,
) -> int:
    """Bonus actions from outspeeding the slowest opponent.

    At 2x → +1, at 8x → +2, at 32x → +3 (odd-power exponential thresholds).
    Returns 0 if opponent SPD is 0 or ratio not met.
    """
    if slowest_opponent_spd <= 0:
        return 0
    speed_ratio = combatant_spd / slowest_opponent_spd
    if speed_ratio < ratio:
        return 0
    # Exponential thresholds: +1 at ratio, +2 at ratio^3, +3 at ratio^5
    # Each additional bonus costs ratio^2 more (odd powers only).
    bonus = 0
    threshold = ratio
    while speed_ratio >= threshold:
        bonus += 1
        threshold *= ratio ** 2
    return bonus


# --- Item Scaling ---


def evaluate_item_scaling(scaling: ItemScaling, stat_value: int) -> float:
    """Evaluate an item's scaling formula given the relevant stat value.

    LINEAR:       base + linear_coeff * STAT
    SUPERLINEAR:  base + linear_coeff * STAT + quadratic_coeff * STAT^2
    QUADRATIC:    base + quadratic_coeff * STAT^2
    DEGENERATE:   constant_offset + quadratic_coeff * STAT^2
    FLAT:         base (no scaling)
    """
    match scaling.scaling_type:
        case ScalingType.LINEAR:
            return scaling.base + scaling.linear_coeff * stat_value
        case ScalingType.SUPERLINEAR:
            return (
                scaling.base
                + scaling.linear_coeff * stat_value
                + scaling.quadratic_coeff * stat_value**2
            )
        case ScalingType.QUADRATIC:
            return scaling.base + scaling.quadratic_coeff * stat_value**2
        case ScalingType.DEGENERATE:
            return scaling.constant_offset + scaling.quadratic_coeff * stat_value**2
        case ScalingType.FLAT:
            return scaling.base
        case _:
            return 0.0


def evaluate_conversion(conversion: ConversionEffect, source_stat_value: int) -> int:
    """Evaluate a converter item's bonus to the target stat."""
    match conversion.scaling_type:
        case ScalingType.LINEAR:
            return int(conversion.linear_coeff * source_stat_value)
        case ScalingType.SUPERLINEAR:
            return int(
                conversion.linear_coeff * source_stat_value
                + conversion.quadratic_coeff * source_stat_value**2
            )
        case ScalingType.QUADRATIC:
            return int(conversion.quadratic_coeff * source_stat_value**2)
        case ScalingType.SIGMOID:
            return _sigmoid(
                source_stat_value,
                conversion.sigmoid_max,
                conversion.sigmoid_mid,
                conversion.sigmoid_rate,
            )
        case _:
            return 0


def _sigmoid(stat_value: int, max_output: float, midpoint: float, rate: float) -> int:
    """Bounded S-curve: output = max_output / (1 + exp(-rate * (stat - midpoint))).

    Grows roughly linearly around the midpoint, flattens toward 0 and max_output.
    """
    try:
        exponent = -rate * (stat_value - midpoint)
        # Clamp exponent to avoid overflow in exp()
        exponent = max(-500.0, min(500.0, exponent))
        return int(max_output / (1.0 + math.exp(exponent)))
    except OverflowError:
        return 0 if stat_value < midpoint else int(max_output)


# --- Survive Damage Reduction ---


def calculate_frenzy_multiplier(
    chain: int,
    floor: float = FRENZY_FLOOR,
    growth: float = FRENZY_GROWTH,
) -> float:
    """Frenzy chain multiplier: floor * growth^(chain-1) for chain >= 1, else 1.0.

    1.5^chain: 1.5x at chain 1, 2.25x at chain 2, 3.38x at chain 3.
    """
    if chain <= 0:
        return 1.0
    return floor * growth ** (chain - 1)


def calculate_insight_multiplier(
    stacks: int,
    per_stack: float = INSIGHT_MULTIPLIER_PER_STACK,
) -> float:
    """Insight damage/buff amplification: 1.0 + per_stack * stacks."""
    return 1.0 + per_stack * stacks


def calculate_communion_multiplier(
    current_hp: int,
    max_hp: int,
    max_bonus: float = COMMUNION_MAX_BONUS,
    knee: float = COMMUNION_RAMP_KNEE,
) -> float:
    """Communion: damage scales linearly with missing HP fraction up to a knee.

    At full HP: 1.0x. The ramp reaches max_bonus at `knee` missing-HP fraction
    (default: 50% missing HP = full bonus). Beyond the knee, clamped at max.
    This front-loads early-game Sacrist texture — each point of HP lost matters
    before 50%, nothing extra after.
    """
    if max_hp <= 0 or knee <= 0:
        return 1.0
    missing_fraction = max(0.0, min(1.0, 1.0 - current_hp / max_hp))
    ramp = min(missing_fraction / knee, 1.0)
    return 1.0 + ramp * max_bonus


def calculate_thorns_percent(
    base_percent: float,
    level: int,
    scaling_per_tier: float = THORNS_SCALING_PER_TIER,
    tier_levels: int = THORNS_TIER_LEVELS,
) -> float:
    """Thorns reflect percent, scaling with level tiers."""
    return base_percent + scaling_per_tier * (level // tier_levels)


def apply_survive_reduction(
    damage: int,
    is_surviving: bool,
    reduction: float = SURVIVE_DAMAGE_REDUCTION,
) -> int:
    """Survive halves incoming damage."""
    if is_surviving:
        return max(1, int(damage * (1.0 - reduction)))
    return damage




# --- Enemy Stat Budget ---


def calculate_enemy_stats(
    enemy_level: int,
    budget_multiplier: float,
    stat_distribution: dict[str, float],
) -> StatBlock:
    """Calculate enemy stats from enemy level and archetype template.

    Total budget = enemy_level * budget_multiplier.
    Distribute across stats by ratios.
    """
    total_budget = int(enemy_level * budget_multiplier)
    return StatBlock(
        STR=int(total_budget * stat_distribution.get("STR", 0.0)),
        MAG=int(total_budget * stat_distribution.get("MAG", 0.0)),
        DEF=int(total_budget * stat_distribution.get("DEF", 0.0)),
        RES=int(total_budget * stat_distribution.get("RES", 0.0)),
        SPD=int(total_budget * stat_distribution.get("SPD", 0.0)),
    )


def calculate_enemy_hp(
    enemy_level: int,
    budget_multiplier: float,
    base_hp: int,
    hp_per_budget: float,
) -> int:
    """Calculate enemy HP from enemy level and template."""
    total_budget = int(enemy_level * budget_multiplier)
    return base_hp + int(total_budget * hp_per_budget)


# --- Effective Stats (with equipment and buffs) ---


def calculate_effective_stats(
    base_stats: StatBlock,
    equipped_items: list[Item],
    active_buffs: list[StatusEffect],
) -> StatBlock:
    """Compute effective stats by layering (two-pass for converters):

    Pass 1 — build effective stats without converters:
      Layer 1: Base stats (from level-ups)
      Layer 2: + flat item bonuses → "augmented base" (feeds into Layer 3 scaling)
      Layer 3: + weapon/item scaling (reads augmented base, adds to effective)

    Converter evaluation — reads from Pass 1 effective (Layer 1+2+3):
      Converter output writes to augmented base (Layer 2) so that weapon
      scaling in Pass 2 amplifies the converted stat.

    Pass 2 — re-run weapon scaling with converter-enriched augmented base:
      Layer 3': + weapon/item scaling (reads augmented base + converter output)
      Layer 4:  + buff/debuff modifiers

    No circular dependencies: all converters read from the same Pass 1 snapshot.
    """
    data = base_stats.model_dump()

    # --- Layer 2: Flat bonuses (e.g., Endurance Plate: DEF +10) ---
    for item in equipped_items:
        for stat_name, bonus in item.flat_stat_bonus.items():
            if stat_name in data:
                data[stat_name] += bonus

    # Snapshot augmented base for Pass 1 weapon scaling
    augmented_data = {k: max(0, v) for k, v in data.items()}

    # --- Pass 1, Layer 3: Weapon scaling (reads augmented base) ---
    pass1_data = dict(augmented_data)
    for item in equipped_items:
        if item.scaling:
            stat_key = item.scaling.stat.value
            if stat_key in pass1_data:
                stat_value = augmented_data.get(stat_key, 0)
                scaling_bonus = int(evaluate_item_scaling(
                    item.scaling, stat_value,
                ))
                pass1_data[stat_key] += scaling_bonus

    # --- Converter evaluation: read Pass 1 effective, write to augmented base ---
    converters = [item for item in equipped_items if item.conversion]
    if converters:
        pass1_snapshot = StatBlock(**{k: max(0, v) for k, v in pass1_data.items()})
        for item in converters:
            conv = item.conversion
            assert conv is not None  # mypy narrow
            source_val = pass1_snapshot.get(StatType(conv.source_stat.value))
            bonus = evaluate_conversion(conv, source_val)
            target_key = conv.target_stat.value
            if target_key in augmented_data:
                augmented_data[target_key] += bonus

        # --- Pass 2, Layer 3': Re-run weapon scaling with enriched augmented base ---
        data = dict(augmented_data)
        for item in equipped_items:
            if item.scaling:
                stat_key = item.scaling.stat.value
                if stat_key in data:
                    stat_value = augmented_data.get(stat_key, 0)
                    scaling_bonus = int(evaluate_item_scaling(
                        item.scaling, stat_value,
                    ))
                    data[stat_key] += scaling_bonus
    else:
        # No converters — Pass 1 is final
        data = pass1_data

    # --- Layer 4: Buffs/debuffs (temporary combat modifiers) ---
    for buff in active_buffs:
        for stat_name, mod in buff.stat_modifiers.items():
            if stat_name in data:
                data[stat_name] += mod

    return StatBlock(**{k: max(0, v) for k, v in data.items()})


# --- XP / Leveling ---

XP_THRESHOLD_BASE: int = 10
XP_THRESHOLD_EXPONENT: float = 2.0
XP_OVERLEVEL_PENALTY_PER_LEVEL: float = 0.5
XP_MINIMUM_RATIO: float = 0.1
XP_MIN_PER_KILL: int = 8


def calculate_xp_reward(
    enemy_level: int,
    budget_multiplier: float,
    character_level: int,
    xp_cap_level: int = 0,
) -> int:
    """XP from one enemy kill.

    base_xp = max(XP_MIN_PER_KILL, enemy_level * budget_multiplier).
    If character_level > xp_cap_level (and cap > 0), apply diminishing returns:
    50% reduction per level over, floored at 10% of base.
    """
    base_xp = max(XP_MIN_PER_KILL, int(enemy_level * budget_multiplier))
    if xp_cap_level > 0 and character_level > xp_cap_level:
        levels_over = character_level - xp_cap_level
        ratio = max(
            XP_MINIMUM_RATIO,
            (1.0 - XP_OVERLEVEL_PENALTY_PER_LEVEL) ** levels_over,
        )
        return max(1, int(base_xp * ratio))
    return base_xp


def xp_for_level(level: int) -> int:
    """Cumulative XP needed to reach a given level.

    Level 1 = 0 XP (starting level).
    xp = level^2 * XP_THRESHOLD_BASE for level >= 2.
    """
    if level <= 1:
        return 0
    return int(level**XP_THRESHOLD_EXPONENT * XP_THRESHOLD_BASE)


def calculate_levels_gained(current_xp: int, current_level: int) -> int:
    """Given current total XP and level, return how many levels to gain."""
    levels = 0
    check_level = current_level + 1
    while check_level <= 99 and current_xp >= xp_for_level(check_level):
        levels += 1
        check_level += 1
    return levels


def calculate_stats_from_history(
    growth_history: list[tuple[str, int]],
    job_registry: dict[str, JobTemplate],
) -> StatBlock:
    """Compute stats from a sequence of job growth segments.

    Each segment = (job_id, levels_spent). Stats accumulate across segments
    using each job's growth vector for its levels.
    """
    totals: dict[str, int] = {"STR": 0, "MAG": 0, "DEF": 0, "RES": 0, "SPD": 0}
    for job_id, levels_spent in growth_history:
        job = job_registry[job_id]
        for stat in StatType:
            totals[stat.value] += job.growth.effective_growth(stat) * levels_spent
    return StatBlock(**totals)


# --- Shop Pricing ---

CHA_PRICE_MODIFIER_PER_POINT: float = 0.005
CHA_PRICE_MIN_RATIO: float = 0.5
CHA_PRICE_MAX_RATIO: float = 1.5
SELL_RATIO: float = 0.15


def calculate_buy_price(base_price: int, cha: int) -> int:
    """Buy price = base_price * clamp(1.0 - 0.005 * CHA, 0.5, 1.5)."""
    ratio = max(
        CHA_PRICE_MIN_RATIO,
        min(CHA_PRICE_MAX_RATIO, 1.0 - CHA_PRICE_MODIFIER_PER_POINT * cha),
    )
    return max(1, int(base_price * ratio))


def calculate_sell_price(base_price: int) -> int:
    """Sell price = base_price * SELL_RATIO."""
    return max(1, int(base_price * SELL_RATIO))


# --- Money Drops ---

MONEY_DROP_MIN_MULTIPLIER: int = 5
MONEY_DROP_MAX_MULTIPLIER: int = 15
GOLD_MIN_PER_KILL: int = 10


def calculate_money_drop(enemy_level: int, rng: random.Random) -> int:
    """money = max(GOLD_MIN_PER_KILL, enemy_level * rng.randint(5, 15))."""
    return max(GOLD_MIN_PER_KILL, enemy_level * rng.randint(MONEY_DROP_MIN_MULTIPLIER, MONEY_DROP_MAX_MULTIPLIER))


# --- Overstay Penalty ---

OVERSTAY_PENALTY_PER_BATTLE: float = 0.05  # flat reduction per battle past zone clear


def calculate_overstay_reduction(overstay_battles: int) -> float:
    """Flat reduction subtracted from non-guaranteed loot pool chances."""
    return OVERSTAY_PENALTY_PER_BATTLE * overstay_battles


def calculate_overstay_multiplier(overstay_battles: int) -> float:
    """Gold/XP multiplier after overstaying: 1.0 - 5%/battle, floored at 0."""
    return max(0.0, 1.0 - calculate_overstay_reduction(overstay_battles))


def calculate_overstay_penalty_percent(overstay_battles: int) -> int:
    """Overstay reward penalty for display: 0..100 (%)."""
    return round((1.0 - calculate_overstay_multiplier(overstay_battles)) * 100)


# --- Endless Zone Reward Tapering ---

ENDLESS_REWARD_FLOOR: float = 0.1  # min reward = 10% (zone-1 equivalent)


def calculate_endless_reward_multiplier(
    player_level: int,
    zone_max_level: int,
    floor_multiplier: float = ENDLESS_REWARD_FLOOR,
) -> float:
    """Taper rewards as player approaches cap in an endless zone.

    Full value when player_level is low relative to zone_max_level.
    Drops to floor_multiplier at and above zone_max_level.
    Smooth quadratic curve from 1.0 → floor_multiplier.
    """
    if zone_max_level <= 0:
        return 1.0
    if player_level >= zone_max_level:
        return floor_multiplier
    ratio = player_level / zone_max_level
    return max(floor_multiplier, 1.0 - (1.0 - floor_multiplier) * ratio ** 2)


# --- Recruitment Pity ---

RECRUITMENT_PITY_PER_CLEAR: float = 0.06  # +6% per encounter cleared without recruit


# --- Dungeon Layer (PMD-style floors over the zone templates) ---
# Gameplay tunables for the map layer. Layout geometry (map size, room
# sizes) lives in engine/dungeon/generator.py; these are the levers that
# change how the map *plays*.

DUNGEON_PACKS_PER_FLOOR: int = 3        # regular encounters distributed per floor
DUNGEON_OVERSTAY_PACKS_PER_FLOOR: int = 3  # packs on a regenerated overstay floor
DUNGEON_ENDLESS_PACKS_PER_FLOOR: int = 4   # packs on an endless-zone floor
DUNGEON_SIGHT_RADIUS: int = 3           # corridor sight (Chebyshev + line of sight); rooms are fully lit
DUNGEON_LOSE_TRACK_RADIUS: int = 7      # chasing packs give up beyond this distance
DUNGEON_WANDER_CHANCE: float = 0.5      # unalerted pack moves this turn with this chance
# 0 = sequential (designer 2026-11-25: merged mega-fights get unfair
# fast): an adjacent pack waits its turn and you choose the pacing —
# bump it (first strike), heal, escape, or let it ambush. 1 = alerted
# packs this close to a fight pile into one combined fight.
DUNGEON_MERGE_RADIUS: int = 0
DUNGEON_FIRST_STRIKE_AP: int = 1        # AP banked per party member on a first strike
DUNGEON_AMBUSH_AP: int = -1             # ambushed: every party member starts owing AP
DUNGEON_AMBUSH_STARTLE_ROUNDS: int = 0  # ambushed: party SPD 0 this many rounds (0 = off)
DUNGEON_ROAM_CHANCE: float = 0.04       # idle pack picks another room to wander to
# Floor finds are data now: zone YAML floor_loot / floor_guarantees.


def calculate_dungeon_floor_count(regular_encounters: int, override: int = 0) -> int:
    """Floors for a zone: explicit override, else ceil(regular / packs-per-floor)."""
    if override > 0:
        return override
    return max(1, math.ceil(regular_encounters / DUNGEON_PACKS_PER_FLOOR))
