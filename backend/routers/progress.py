import uuid
from collections import defaultdict
from datetime import date, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from agent_chatbot.program_rules import SECONDS_PER_SET, SETUP_SECONDS_PER_EXERCISE
from database.database import get_db
from dependencies import CurrentUserId
from models.exercise import Exercise
from models.user_availability import UserAvailability
from models.workout_plan import WorkoutPlan
from models.workout_plan_exercise import WorkoutPlanExercise
from models.workout_program import WorkoutProgram
from models.workout_set import WorkoutSet

router = APIRouter(
    prefix="/progress",
    tags=["progress"],
)

DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
KG_TO_LB = 2.20462
# Today's workout isn't "missed" until the day is over.
PENDING_STATUSES = {"scheduled", "in_progress"}


class DayActivity(BaseModel):
    day: str
    date: date
    minutes: int
    scheduled: bool  # a workout was planned for this day
    completed: bool


class Achievement(BaseModel):
    id: str
    icon: str
    title: str
    description: str
    earned: bool


class ExerciseOption(BaseModel):
    exercise_id: str
    name: str


class ProgressSummary(BaseModel):
    workouts_completed: int
    current_streak: int  # scheduled workouts completed in a row
    total_minutes: int  # estimated
    weekly_goal: int
    weekly_completed: int
    weekly_activity: list[DayActivity]
    achievements: list[Achievement]
    exercises: list[ExerciseOption]


class ExerciseEntry(BaseModel):
    date: date
    weight: float  # in lb
    reps: int


# helper methods

def _to_lb(weight: float, unit: str) -> float:
    return round(weight * KG_TO_LB, 1) if unit == "kg" else round(weight, 1)


def _streaks(workouts: list[tuple[date, str]], today: date) -> tuple[int, int]:
    """Return (current, longest) runs of completed workouts.

    `workouts` is (scheduled_date, status) sorted by date. Skipped workouts and
    past workouts that were never done break a run. Today's and future
    workouts that are still pending are ignored.
    """
    current = longest = 0
    for scheduled_date, status in workouts:
        if scheduled_date > today:
            break
        if scheduled_date == today and status in PENDING_STATUSES:
            continue
        if status == "completed":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return current, longest


def _best_set_per_day(rows) -> dict[date, tuple[float, int]]:
    """rows: (scheduled_date, weight, weight_unit, reps).
    Heaviest set per day (in lb); ties go to the set with more reps."""
    best: dict[date, tuple[float, int]] = {}
    for day, weight, unit, reps in rows:
        candidate = (_to_lb(weight, unit), reps)
        if day not in best or candidate > best[day]:
            best[day] = candidate
    return best


def _completed_sets_query(user_uuid: uuid.UUID):
    """Weighted, completed sets from the user's completed workouts."""
    return (
        select(WorkoutPlan.scheduled_date, WorkoutSet.weight, WorkoutSet.weight_unit, WorkoutSet.reps)
        .select_from(WorkoutSet)
        .join(WorkoutPlanExercise, WorkoutPlanExercise.id == WorkoutSet.workout_plan_exercise_id)
        .join(WorkoutPlan, WorkoutPlan.workout_id == WorkoutPlanExercise.workout_id)
        .join(WorkoutProgram, WorkoutProgram.program_id == WorkoutPlan.program_id)
        .where(
            WorkoutProgram.user_id == user_uuid,
            WorkoutProgram.status != "draft",
            WorkoutPlan.status == "completed",
            WorkoutSet.completed.is_(True),
            WorkoutSet.weight.is_not(None),
        )
    )


# endpoints

@router.get("", response_model=ProgressSummary)
async def get_progress(
    user_id: CurrentUserId,
    today: date | None = Query(None, description="The user's local date, YYYY-MM-DD"),
    db: AsyncSession = Depends(get_db),
):
    user_uuid = uuid.UUID(user_id)
    today = today or date.today()
    week_start = today - timedelta(days=today.weekday())  # Monday
    week_end = week_start + timedelta(days=6)

    # Every workout in the user's non-draft programs, up to the end of this week
    workouts = (
        await db.execute(
            select(WorkoutPlan.workout_id, WorkoutPlan.scheduled_date, WorkoutPlan.status)
            .join(WorkoutProgram, WorkoutProgram.program_id == WorkoutPlan.program_id)
            .where(
                WorkoutProgram.user_id == user_uuid,
                WorkoutProgram.status != "draft",
                WorkoutPlan.scheduled_date <= week_end,
            )
            .order_by(WorkoutPlan.scheduled_date)
        )
    ).all()

    # Estimated seconds per completed workout, from its logged sets
    set_counts = (
        await db.execute(
            select(
                WorkoutPlanExercise.workout_id,
                WorkoutPlanExercise.rest_seconds,
                func.count(WorkoutSet.set_id),
            )
            .join(WorkoutSet, WorkoutSet.workout_plan_exercise_id == WorkoutPlanExercise.id)
            .join(WorkoutPlan, WorkoutPlan.workout_id == WorkoutPlanExercise.workout_id)
            .join(WorkoutProgram, WorkoutProgram.program_id == WorkoutPlan.program_id)
            .where(
                WorkoutProgram.user_id == user_uuid,
                WorkoutProgram.status != "draft",
                WorkoutPlan.status == "completed",
                WorkoutSet.completed.is_(True),
            )
            .group_by(WorkoutPlanExercise.id, WorkoutPlanExercise.workout_id, WorkoutPlanExercise.rest_seconds)
        )
    ).all()

    seconds_by_workout: dict[uuid.UUID, int] = defaultdict(int)
    for workout_id, rest_seconds, n_sets in set_counts:
        seconds_by_workout[workout_id] += SETUP_SECONDS_PER_EXERCISE + n_sets * (
            SECONDS_PER_SET + rest_seconds
        )

    completed = [w for w in workouts if w.status == "completed"]
    total_seconds = sum(seconds_by_workout[w.workout_id] for w in completed)

    # This week, Monday to Sunday
    seconds_by_day: dict[date, int] = defaultdict(int)
    scheduled_days: set[date] = set()
    completed_days: set[date] = set()
    weekly_goal = weekly_completed = 0
    for w in workouts:
        if not week_start <= w.scheduled_date <= week_end:
            continue
        weekly_goal += 1
        scheduled_days.add(w.scheduled_date)
        if w.status == "completed":
            weekly_completed += 1
            completed_days.add(w.scheduled_date)
            seconds_by_day[w.scheduled_date] += seconds_by_workout[w.workout_id]

    weekly_activity = []
    for i, name in enumerate(DAY_NAMES):
        day = week_start + timedelta(days=i)
        weekly_activity.append(
            DayActivity(
                day=name,
                date=day,
                minutes=round(seconds_by_day[day] / 60),
                scheduled=day in scheduled_days,
                completed=day in completed_days,
            )
        )

    # No program this week: fall back to the days the user said they can train
    if weekly_goal == 0:
        weekly_goal = await db.scalar(
            select(func.count())
            .select_from(UserAvailability)
            .where(
                UserAvailability.user_id == user_uuid,
                UserAvailability.is_available.is_(True),
            )
        ) or 0

    current_streak, longest_streak = _streaks(
        [(w.scheduled_date, w.status) for w in workouts], today
    )

    # Exercises with weighted sets logged, most recently trained first
    exercise_rows = (
        await db.execute(
            select(Exercise.exercise_id, Exercise.name)
            .join(WorkoutPlanExercise, WorkoutPlanExercise.exercise_id == Exercise.exercise_id)
            .join(WorkoutSet, WorkoutSet.workout_plan_exercise_id == WorkoutPlanExercise.id)
            .join(WorkoutPlan, WorkoutPlan.workout_id == WorkoutPlanExercise.workout_id)
            .join(WorkoutProgram, WorkoutProgram.program_id == WorkoutPlan.program_id)
            .where(
                WorkoutProgram.user_id == user_uuid,
                WorkoutProgram.status != "draft",
                WorkoutPlan.status == "completed",
                WorkoutSet.completed.is_(True),
                WorkoutSet.weight.is_not(None),
            )
            .group_by(Exercise.exercise_id, Exercise.name)
            .order_by(func.max(WorkoutPlan.scheduled_date).desc(), Exercise.name)
        )
    ).all()

    got_stronger = await _has_weight_increase(db, user_uuid)

    achievements = [
        Achievement(
            id="first-10",
            icon="10",
            title="First 10 Workouts",
            description="Complete 10 workouts",
            earned=len(completed) >= 10,
        ),
        Achievement(
            id="streak-7",
            icon="7",
            title="Consistency Champion",
            description="Complete 7 scheduled workouts in a row",
            earned=longest_streak >= 7,
        ),
        Achievement(
            id="stronger",
            icon="+",
            title="Getting Stronger",
            description="Lift more than your first session on any exercise",
            earned=got_stronger,
        ),
    ]

    return ProgressSummary(
        workouts_completed=len(completed),
        current_streak=current_streak,
        total_minutes=round(total_seconds / 60),
        weekly_goal=weekly_goal,
        weekly_completed=weekly_completed,
        weekly_activity=weekly_activity,
        achievements=achievements,
        exercises=[
            ExerciseOption(exercise_id=eid, name=name) for eid, name in exercise_rows
        ],
    )


@router.get(
    "/exercises/{exercise_id}/history",
    response_model=list[ExerciseEntry],
)
async def get_exercise_history(
    exercise_id: str,
    user_id: CurrentUserId,
    limit: int = Query(12, ge=1, le=100, description="Most recent N workout days"),
    db: AsyncSession = Depends(get_db),
):
    user_uuid = uuid.UUID(user_id)

    if await db.get(Exercise, exercise_id) is None:
        raise HTTPException(status_code=404, detail="Exercise not found")

    rows = (
        await db.execute(
            _completed_sets_query(user_uuid).where(
                WorkoutPlanExercise.exercise_id == exercise_id
            )
        )
    ).all()

    best = _best_set_per_day(rows)
    days = sorted(best)[-limit:]
    return [
        ExerciseEntry(date=day, weight=best[day][0], reps=best[day][1])
        for day in days
    ]


async def _has_weight_increase(db: AsyncSession, user_uuid: uuid.UUID) -> bool:
    """True if, for any exercise, the best set on the latest day beats the
    best set on the first day."""
    rows = (
        await db.execute(
            _completed_sets_query(user_uuid).add_columns(WorkoutPlanExercise.exercise_id)
        )
    ).all()

    rows_by_exercise = defaultdict(list)
    for day, weight, unit, reps, exercise_id in rows:
        rows_by_exercise[exercise_id].append((day, weight, unit, reps))

    for exercise_rows in rows_by_exercise.values():
        best = _best_set_per_day(exercise_rows)
        days = sorted(best)
        if len(days) > 1 and best[days[-1]][0] > best[days[0]][0]:
            return True
    return False