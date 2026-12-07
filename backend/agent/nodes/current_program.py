from __future__ import annotations

from datetime import timedelta
from statistics import mean, median_low
from typing import TYPE_CHECKING

from sqlalchemy import select
from sqlalchemy.orm import contains_eager, selectinload

# Same import path new_program.py uses for the tunable values.
from agent_chatbot.program_rules import DELOAD_WEEK, DELOAD_WEIGHT_FACTOR
from agent.nodes.context import _today
from agent.state import WorkoutAgentState
from database.database import AsyncSessionLocal
from models.exercise_prescription import ExercisePrescription
from models.workout_plan import WorkoutPlan
from models.workout_plan_exercise import WorkoutPlanExercise
from models.workout_program import WorkoutProgram
from models.workout_set import WorkoutSet

if TYPE_CHECKING:
    from models.exercise import Exercise


# ============================================================
# Tunable values
# ============================================================

# How far back "recent" goes when looking up how the user performed, counted
# from the date of the upcoming workout. A weekly program repeats an exercise
# 7 days apart, so 14 leaves room for a late or skipped session.
LOOKBACK_DAYS = 14

# Weight increase after a good session, as a share of the weight lifted.
# The result is rounded to a loadable step and is never less than one step.
WEIGHT_INCREASE_PCT = {"beginner": 0.05, "intermediate": 0.025, "advanced": 0.025}
DEFAULT_WEIGHT_INCREASE_PCT = 0.025

# Weight decrease after a session the user struggled with.
WEIGHT_DECREASE_PCT = 0.05

# Average RPE may exceed the target maximum by this much and still count as
# "on target" when deciding to add weight.
RPE_INCREASE_TOLERANCE = 0.5

# Average RPE this far above the target maximum means the load was too heavy,
# even if the reps were made.
RPE_TOO_HARD_MARGIN = 1.5

# Exercises with no weight (body only): add this many reps per session, up to
# the prescription's rep maximum plus the headroom below.
UNLOADED_REP_STEP = 2
UNLOADED_REP_HEADROOM = 10

LB_PER_KG = 2.20462


# ============================================================
# Node: load the upcoming workout
# ============================================================

async def load_upcoming_workout(state: WorkoutAgentState) -> dict:
    """
    Load the exercises (with their prescriptions) for the workout the user
    does next, and store them in the state.

    The workout header (workout_id, week, day, date, status) is already in
    state["current_workout"] from load_user_context. What progression needs
    on top of that is the planned exercises, because those are the rows
    apply_progression will update, and the exercise details are needed for
    the compatibility check and for finding replacements.

    Returns a partial state update, following LangGraph's node contract.
    """
    current_workout = state.get("current_workout")
    if current_workout is None:
        # Active program but nothing left to do. Nothing to load.
        return {"current_workout_exercises": []}

    workout_id = current_workout["workout_id"]

    async with AsyncSessionLocal() as session:
        plan_exercises = (
            await session.scalars(
                select(WorkoutPlanExercise)
                .where(WorkoutPlanExercise.workout_id == workout_id)
                .options(selectinload(WorkoutPlanExercise.exercise))
                .order_by(WorkoutPlanExercise.exercise_order)
            )
        ).all()

        serialized = [_serialize_plan_exercise(item) for item in plan_exercises]

    return {"current_workout_exercises": serialized}


# ============================================================
# Node: load recent performance
# ============================================================

# Goal: for each upcoming exercise, find the last time the user did it and
# return what was planned next to what actually happened.
async def load_recent_performance(state: WorkoutAgentState) -> dict:
    """
    For each exercise in the upcoming workout, load the last time the user
    completed it (within LOOKBACK_DAYS of the upcoming workout): what was
    planned and what they actually did, set by set.

    Example of one entry:
        Exercise: Bench Press
        Planned:  3 x 8-10 @ RPE 8
        Actual:   Set 1: 135 x 10 @ RPE 7
                  Set 2: 135 x 10 @ RPE 7
                  Set 3: 135 x 10 @ RPE 8

    Needs state["current_workout_exercises"] (from load_upcoming_workout).
    Exercises with no completed sets in the window are left out, so
    analyze_progression treats "no entry" as "no history, keep the plan as
    written".

    This replaces the broader recent_performance list that load_user_context
    sets, so the progression nodes only see what they need.
    """
    upcoming = state.get("current_workout_exercises") or []
    if not upcoming:
        return {"recent_performance": []}

    user_id = state["user_id"]
    exercise_ids = list(
        dict.fromkeys(item["exercise"]["exercise_id"] for item in upcoming)
    )

    # Count back from the upcoming workout's date, not from "now", so running
    # the agent a day late does not push last week's session out of the window.
    current_workout = state.get("current_workout") or {}
    reference_date = current_workout.get("scheduled_date") or _today()
    cutoff = reference_date - timedelta(days=LOOKBACK_DAYS)

    # Only count a past occurrence if at least one set was actually logged
    # as completed, so a workout where the exercise was skipped doesn't hide
    # an earlier real performance.
    has_completed_set = (
        select(WorkoutSet.set_id)
        .where(
            WorkoutSet.workout_plan_exercise_id == WorkoutPlanExercise.id,
            WorkoutSet.completed.is_(True),
        )
        .exists()
    )

    async with AsyncSessionLocal() as session:
        rows = (
            await session.scalars(
                select(WorkoutPlanExercise)
                .join(
                    WorkoutPlan,
                    WorkoutPlan.workout_id == WorkoutPlanExercise.workout_id,
                )
                .join(
                    WorkoutProgram,
                    WorkoutProgram.program_id == WorkoutPlan.program_id,
                )
                .where(
                    WorkoutProgram.user_id == user_id,
                    WorkoutPlan.status == "completed",
                    WorkoutPlan.scheduled_date >= cutoff,
                    WorkoutPlanExercise.exercise_id.in_(exercise_ids),
                    has_completed_set,
                )
                # PostgreSQL DISTINCT ON: one row per exercise, the most
                # recent one (the ORDER BY must start with the DISTINCT ON
                # column).
                .distinct(WorkoutPlanExercise.exercise_id)
                .order_by(
                    WorkoutPlanExercise.exercise_id,
                    WorkoutPlan.scheduled_date.desc(),
                )
                .options(
                    # Populate item.workout from the join above. A lazy load
                    # here would raise MissingGreenlet in async SQLAlchemy.
                    contains_eager(WorkoutPlanExercise.workout),
                    selectinload(WorkoutPlanExercise.sets),
                )
            )
        ).all()

        latest_by_exercise = {
            row.exercise_id: _serialize_performance(row) for row in rows
        }

    # Same order as the upcoming workout; exercises with no history are skipped.
    performance = [
        latest_by_exercise[exercise_id]
        for exercise_id in exercise_ids
        if exercise_id in latest_by_exercise
    ]
    return {"recent_performance": performance}


# ============================================================
# Node: analyze progression
# ============================================================

async def analyze_progression(state: WorkoutAgentState) -> dict:
    """
    Decide what changes for each exercise in the upcoming workout, based on
    how the user did the last time they performed it.

    Returns ``progression_updates``: one ProgressionUpdateState per upcoming
    exercise. An update whose fields are all None means "keep as planned".

    The rules are double progression:
    - Hit the top of the rep range on every planned set, at or near the target
      RPE: add weight.
    - Missed the bottom of the rep range on half or more of the sets, or the
      average RPE was far above target: lower the weight a little.
    - Otherwise keep the weight and keep working toward the top of the range.
    - Body-only exercises (no weight) add reps instead, then sets, using the
      exercise_prescriptions table for the limits.
    - Deload week: no increases; the load drops by DELOAD_WEIGHT_FACTOR.

    Every number is derived from the last performance, never from the
    current plan, so running this node twice gives the same result.

    A workout that is already in progress is left alone.
    """
    current_workout = state.get("current_workout")
    upcoming = state.get("current_workout_exercises") or []
    if current_workout is None or not upcoming:
        return {"progression_updates": []}
    if current_workout["status"] == "in_progress":
        return {"progression_updates": []}

    performance = {
        item["exercise_id"]: item for item in state.get("recent_performance") or []
    }
    profile = state.get("profile") or {}
    goal = profile.get("goal") or (state.get("active_program") or {}).get("goal")
    experience = profile.get("experience_level") or "intermediate"
    week_number = current_workout["week_number"]

    exercise_ids = [item["exercise"]["exercise_id"] for item in upcoming]
    prescriptions = await _load_prescriptions(exercise_ids, goal)

    updates: list[dict] = []
    for item in upcoming:
        exercise_id = item["exercise"]["exercise_id"]
        last = performance.get(exercise_id)
        if last is None:
            updates.append(
                _empty_update(
                    item, reason="No recent history; keeping the plan as written."
                )
            )
            continue
        updates.append(
            _decide(
                item=item,
                last=last,
                prescription=prescriptions.get(exercise_id),
                week_number=week_number,
                experience=experience,
            )
        )

    return {"progression_updates": updates}


async def _load_prescriptions(
    exercise_ids: list[str], goal: str | None
) -> dict[str, dict]:
    """Prescription rows for these exercises and this goal, keyed by exercise_id."""
    if not goal or not exercise_ids:
        return {}

    async with AsyncSessionLocal() as session:
        rows = (
            await session.scalars(
                select(ExercisePrescription).where(
                    ExercisePrescription.exercise_id.in_(exercise_ids),
                    ExercisePrescription.goal == goal,
                )
            )
        ).all()
        return {
            row.exercise_id: {
                "sets_min": row.sets_min,
                "sets_max": row.sets_max,
                "reps_min": row.reps_min,
                "reps_max": row.reps_max,
                "rest_seconds": row.rest_seconds,
                "target_rpe_min": row.target_rpe_min,
                "target_rpe_max": row.target_rpe_max,
            }
            for row in rows
        }


def _empty_update(item: dict, action: str = "maintain", reason: str = "") -> dict:
    return {
        "workout_plan_exercise_id": item["workout_plan_exercise_id"],
        "action": action,
        "new_weight": None,
        "new_reps_min": None,
        "new_reps_max": None,
        "new_sets_planned": None,
        "new_target_rpe_min": None,
        "new_target_rpe_max": None,
        "new_rest_seconds": None,
        "reason": reason,
    }


def _decide(
    item: dict,
    last: dict,
    prescription: dict | None,
    week_number: int,
    experience: str,
) -> dict:
    """Progression for one exercise, from its last completed performance."""
    update = _empty_update(item)

    reps = last["actual_reps"]
    if not reps:
        update["reason"] = "No completed sets logged; keeping the plan as written."
        return update

    weights = [w for w in last["actual_weights"] if w is not None]
    if weights:
        return _decide_loaded(item, last, weights, week_number, experience)

    if _is_body_only(item["exercise"]):
        return _decide_unloaded(item, last, prescription, week_number)

    update["reason"] = "No weight logged for a weighted exercise; keeping the plan."
    return update


# ------------------------------------------------------------
# Exercises done with weight
# ------------------------------------------------------------

def _decide_loaded(
    item: dict,
    last: dict,
    weights: list[float],
    week_number: int,
    experience: str,
) -> dict:
    update = _empty_update(item)

    unit = item["weight_unit"]
    # The weight the user mostly worked with (the lighter of the two middle
    # values), so one heavy or light set does not skew the decision.
    base = _convert_weight(median_low(weights), last["weight_unit"], unit)
    step = _weight_step(unit, base)

    # Deload week: recover. Lighter load, no increases.
    if week_number == DELOAD_WEEK:
        target = _round_to_step(base * DELOAD_WEIGHT_FACTOR, step)
        update["new_weight"] = target
        update["action"] = "decrease_weight" if target < base else "maintain"
        update["reason"] = "Deload week: lighter load to recover."
        return update

    stats = _session_stats(last)

    if stats["struggled"] or stats["too_hard"]:
        drop = max(step, _round_to_step(base * WEIGHT_DECREASE_PCT, step))
        lowered = round(base - drop, 2)
        if lowered > 0:
            update["action"] = "decrease_weight"
            update["new_weight"] = lowered
            update["reason"] = (
                "Missed the rep range on most sets."
                if stats["struggled"]
                else "Average RPE was well above target."
            ) + f" Lowering {_fmt(base)} to {_fmt(lowered)} {unit}."
            return update

    elif stats["all_sets_done"] and stats["all_at_top"] and stats["rpe_ok"]:
        pct = WEIGHT_INCREASE_PCT.get(experience, DEFAULT_WEIGHT_INCREASE_PCT)
        add = max(step, _round_to_step(base * pct, step))
        raised = round(base + add, 2)
        update["action"] = "increase_weight"
        update["new_weight"] = raised
        update["reason"] = (
            f"Hit {last['reps_max']} reps on every set at target effort. "
            f"Raising {_fmt(base)} to {_fmt(raised)} {unit}."
        )
        return update

    # Keep the weight the user actually used, so the plan follows reality
    # (this also fills in the weight for a brand-new program).
    update["new_weight"] = round(base, 2)
    update["reason"] = f"Staying at {_fmt(base)} {unit} and building toward the top of the rep range."
    return update


# ------------------------------------------------------------
# Body-only exercises
# ------------------------------------------------------------

def _decide_unloaded(
    item: dict,
    last: dict,
    prescription: dict | None,
    week_number: int,
) -> dict:
    update = _empty_update(item)

    if week_number == DELOAD_WEEK:
        update["reason"] = "Deload week: no increases."
        return update

    stats = _session_stats(last)
    if not (stats["all_sets_done"] and stats["all_at_top"] and stats["rpe_ok"]):
        update["reason"] = "Keep working toward the top of the rep range."
        return update

    prescribed_max = prescription["reps_max"] if prescription else last["reps_max"]
    rep_cap = prescribed_max + UNLOADED_REP_HEADROOM

    if last["reps_max"] < rep_cap:
        bump = min(UNLOADED_REP_STEP, rep_cap - last["reps_max"])
        update["action"] = "increase_reps"
        update["new_reps_min"] = last["reps_min"] + bump
        update["new_reps_max"] = last["reps_max"] + bump
        update["reason"] = (
            f"Hit {last['reps_max']} reps on every set. "
            f"New range {update['new_reps_min']}-{update['new_reps_max']}."
        )
    elif prescription and last["planned_sets"] < prescription["sets_max"]:
        update["action"] = "increase_sets"
        update["new_sets_planned"] = last["planned_sets"] + 1
        update["reason"] = "Rep range is at its limit, so adding a set."
    else:
        update["reason"] = "Already at the rep and set limits for this goal."
    return update


# ------------------------------------------------------------
# Helpers
# ------------------------------------------------------------

def _session_stats(last: dict) -> dict:
    """How the last session went compared with what was planned."""
    reps = last["actual_reps"]
    sets_done = len(reps)
    below_range = sum(1 for r in reps if r < last["reps_min"])
    at_top = sum(1 for r in reps if r >= last["reps_max"])

    rpes = [r for r in last["actual_rpes"] if r is not None]
    average_rpe = mean(rpes) if rpes else None
    rpe_cap = last["target_rpe_max"]
    has_rpe = average_rpe is not None and rpe_cap is not None

    return {
        "all_sets_done": sets_done >= last["planned_sets"],
        "all_at_top": at_top == sets_done,
        "struggled": below_range * 2 >= sets_done,
        "too_hard": has_rpe and average_rpe > rpe_cap + RPE_TOO_HARD_MARGIN,
        "rpe_ok": (not has_rpe) or average_rpe <= rpe_cap + RPE_INCREASE_TOLERANCE,
    }


def _is_body_only(exercise: dict) -> bool:
    equipment = {name.lower() for name in exercise.get("equipment_required") or []}
    return equipment <= {"body only"}


def _weight_step(unit: str, weight: float) -> float:
    """Smallest sensible jump for this unit and weight."""
    if unit == "kg":
        return 1.25 if weight < 12.5 else 2.5
    return 2.5 if weight < 25 else 5.0


def _round_to_step(value: float, step: float) -> float:
    return round(round(value / step) * step, 2)


def _convert_weight(value: float, from_unit: str, to_unit: str) -> float:
    if from_unit == to_unit:
        return value
    if from_unit == "lb" and to_unit == "kg":
        return value / LB_PER_KG
    if from_unit == "kg" and to_unit == "lb":
        return value * LB_PER_KG
    return value


def _fmt(value: float) -> str:
    return f"{value:g}"


# ============================================================
# Node: apply progression
# ============================================================

# ProgressionUpdateState field -> WorkoutPlanExercise column
_UPDATE_FIELDS = {
    "new_weight": "planned_weight",
    "new_reps_min": "reps_min",
    "new_reps_max": "reps_max",
    "new_sets_planned": "sets_planned",
    "new_target_rpe_min": "target_rpe_min",
    "new_target_rpe_max": "target_rpe_max",
    "new_rest_seconds": "rest_seconds",
}


async def apply_progression(state: WorkoutAgentState) -> dict:
    """
    Write state["progression_updates"] to the upcoming workout's
    WorkoutPlanExercise rows and refresh current_workout_exercises so the
    nodes after this one see the new values.

    All updates are checked before anything is written, then saved in one
    transaction: either every change lands or none does. Only the workout in
    state["current_workout"] is touched, and only while it is still
    "scheduled".
    """
    updates = state.get("progression_updates") or []
    current_workout = state.get("current_workout")
    upcoming = state.get("current_workout_exercises") or []
    if not updates or current_workout is None or not upcoming:
        return {}
    if current_workout["status"] == "in_progress":
        return {}

    by_id = {item["workout_plan_exercise_id"]: item for item in upcoming}

    # Work out the real changes: skip "keep as planned" and values that
    # already match the row.
    changes: dict = {}
    for update in updates:
        item = by_id.get(update["workout_plan_exercise_id"])
        if item is None:
            continue
        fields = {
            column: update[key]
            for key, column in _UPDATE_FIELDS.items()
            if update.get(key) is not None and _differs(update[key], item[column])
        }
        if fields:
            changes[item["workout_plan_exercise_id"]] = fields

    if not changes:
        return {}

    errors = _find_update_errors(by_id, changes)
    if errors:
        return {"validation_errors": list(state.get("validation_errors") or []) + errors}

    workout_id = current_workout["workout_id"]
    async with AsyncSessionLocal() as session:
        async with session.begin():
            workout = await session.get(WorkoutPlan, workout_id)
            if workout is None or workout.status != "scheduled":
                # Started, finished or removed since the state was loaded.
                return {}

            rows = (
                await session.scalars(
                    select(WorkoutPlanExercise).where(
                        WorkoutPlanExercise.workout_id == workout_id,
                        WorkoutPlanExercise.id.in_(list(changes)),
                    )
                )
            ).all()

            missing = set(changes) - {row.id for row in rows}
            if missing:
                # Raising inside begin() rolls the whole transaction back.
                raise LookupError(
                    f"Plan exercises not found in workout {workout_id}: {sorted(map(str, missing))}"
                )

            for row in rows:
                for column, value in changes[row.id].items():
                    setattr(row, column, value)

    refreshed = [
        {**item, **changes.get(item["workout_plan_exercise_id"], {})}
        for item in upcoming
    ]
    return {"current_workout_exercises": refreshed}


def _differs(new: object, old: object) -> bool:
    if isinstance(new, (int, float)) and isinstance(old, (int, float)):
        return abs(new - old) > 1e-9
    return new != old


def _find_update_errors(by_id: dict, changes: dict) -> list[str]:
    """Mirror the table's CHECK constraints so a bad update fails here, not in the database."""
    errors: list[str] = []
    for plan_exercise_id, fields in changes.items():
        merged = {**by_id[plan_exercise_id], **fields}
        name = merged["exercise"]["name"]

        if merged["sets_planned"] <= 0:
            errors.append(f"{name}: sets must be greater than 0")
        if merged["reps_min"] <= 0 or merged["reps_max"] < merged["reps_min"]:
            errors.append(f"{name}: invalid rep range {merged['reps_min']}-{merged['reps_max']}")
        if merged["rest_seconds"] < 0:
            errors.append(f"{name}: rest cannot be negative")
        if merged["planned_weight"] is not None and merged["planned_weight"] < 0:
            errors.append(f"{name}: weight cannot be negative")

        low, high = merged["target_rpe_min"], merged["target_rpe_max"]
        for value in (low, high):
            if value is not None and not 0 <= value <= 10:
                errors.append(f"{name}: RPE must be between 0 and 10")
        if low is not None and high is not None and low > high:
            errors.append(f"{name}: target RPE minimum is above the maximum")
    return errors


# ============================================================
# Serializers
# ============================================================

def _serialize_plan_exercise(item: WorkoutPlanExercise) -> dict:
    return {
        "workout_plan_exercise_id": item.id,
        "exercise_order": item.exercise_order,
        "sets_planned": item.sets_planned,
        "reps_min": item.reps_min,
        "reps_max": item.reps_max,
        "target_rpe_min": item.target_rpe_min,
        "target_rpe_max": item.target_rpe_max,
        "rest_seconds": item.rest_seconds,
        "planned_weight": item.planned_weight,
        "weight_unit": item.weight_unit,
        "progression_method": item.progression_method,
        "notes": item.notes,
        "exercise": _serialize_exercise(item.exercise),
    }


def _serialize_exercise(exercise: Exercise) -> dict:
    # Enrichment fields are passed through as-is: None means "not enriched
    # yet", which downstream nodes may want to distinguish from empty.
    return {
        "exercise_id": exercise.exercise_id,
        "name": exercise.name,
        "difficulty_level": exercise.difficulty_level,
        "primary_muscles": exercise.primary_muscles or [],
        "secondary_muscles": exercise.secondary_muscles or [],
        "equipment_required": exercise.equipment_required or [],
        "exercise_family": exercise.exercise_family,
        "movement_pattern": exercise.movement_pattern,
        "training_role": exercise.training_role,
        "unilateral": exercise.unilateral,
        "load_type": exercise.load_type,
        "progression_methods": exercise.progression_methods,
        "substitution_group": exercise.substitution_group,
        "goal_suitability": exercise.goal_suitability,
        "mobility_requirements": exercise.mobility_requirements,
        "balance_requirement": exercise.balance_requirement,
        "stability_requirement": exercise.stability_requirement,
        "fatigue_cost": exercise.fatigue_cost,
    }


def _serialize_performance(item: WorkoutPlanExercise) -> dict:
    completed_sets = sorted(
        (workout_set for workout_set in item.sets if workout_set.completed),
        key=lambda workout_set: workout_set.set_number,
    )
    return {
        "workout_id": item.workout_id,
        "scheduled_date": item.workout.scheduled_date,
        "workout_plan_exercise_id": item.id,
        "exercise_id": item.exercise_id,
        "planned_sets": item.sets_planned,
        "reps_min": item.reps_min,
        "reps_max": item.reps_max,
        "target_rpe_min": item.target_rpe_min,
        "target_rpe_max": item.target_rpe_max,
        "planned_weight": item.planned_weight,
        # Actual weights are assumed to be logged in the plan's unit.
        "weight_unit": item.weight_unit,
        "actual_reps": [workout_set.reps for workout_set in completed_sets],
        "actual_weights": [workout_set.weight for workout_set in completed_sets],
        "actual_rpes": [workout_set.rpe for workout_set in completed_sets],
    }