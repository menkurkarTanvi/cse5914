"""AI coach: choosing swap options and reading the reason for a swap.

No API key needed, and no database except where a test says otherwise:
the LLM and the context loader are fakes from coach_fakes.py. The shared
conftest.py needs TEST_DATABASE_URL, so without it run:
    pytest backend/tests/test_coach_*.py --noconftest
"""

from agent_chatbot import coach_rules
from agent_chatbot.nodes import coach_swap
from coach_fakes import PROFILE, make_exercise, workout


CHEST = [
    make_exercise("db_bench", "Dumbbell Bench Press", ["Chest"], ["Dumbbell"]),
    make_exercise("incline", "Barbell Incline Bench Press", ["Chest"], ["Barbell"]),
    make_exercise("pushup", "Pushups", ["Chest"], ["Body Only"]),
    make_exercise("cable_fly", "Cable Crossover", ["Chest"], ["Cable"]),
    make_exercise("expert", "Planche Push-Up", ["Chest"], ["Body Only"], difficulty="expert"),
]

# ============================================================
# Ranking
# ============================================================

def test_rank_alternatives_respects_reason_equipment():
    original = workout()[0]["exercise"]
    options = coach_swap.rank_alternatives(original, CHEST, coach_swap.coach_starting_point(PROFILE), set(), "no barbell today")
    names = [option["name"] for option in options]
    assert "Barbell Incline Bench Press" not in names
    assert names[0] == "Dumbbell Bench Press"
    assert len(options) == coach_rules.SWAP_OPTION_COUNT


def test_rank_alternatives_skips_exercises_already_in_workout_and_too_hard():
    original = workout()[0]["exercise"]
    options = coach_swap.rank_alternatives(original, CHEST, coach_swap.coach_starting_point(PROFILE), {"db_bench"}, None)
    names = {option["name"] for option in options}
    assert "Dumbbell Bench Press" not in names
    assert "Planche Push-Up" not in names


def test_rank_alternatives_treats_pain_reason_as_limitation():
    legs = [
        make_exercise("goblet", "Goblet Squat", ["Quadriceps"], ["Dumbbell"]),
        make_exercise("leg_curl", "Lying Leg Curls", ["Hamstrings"], ["Machine"]),
    ]
    original = workout()[1]["exercise"]
    original = {**original, "primary_muscles": ["Quadriceps", "Hamstrings"]}
    options = coach_swap.rank_alternatives(original, legs, coach_swap.coach_starting_point(PROFILE), set(), "my knee hurts")
    assert [option["name"] for option in options] == ["Lying Leg Curls"]


def test_machine_taken_reason_still_offers_shoulder_exercises():
    shoulders = [
        make_exercise("db_press", "Dumbbell Shoulder Press", ["Shoulders"], ["Dumbbell"]),
        make_exercise("machine_press", "Machine Shoulder Press", ["Shoulders"], ["Machine"]),
    ]
    original = {**workout()[0]["exercise"], "exercise_id": "bb_press", "primary_muscles": ["Shoulders"]}
    options = coach_swap.rank_alternatives(
        original, shoulders, coach_swap.coach_starting_point(PROFILE), set(), "the shoulder press machine is taken",
    )
    assert [option["name"] for option in options] == ["Dumbbell Shoulder Press"]


# ============================================================
# Reasons
# ============================================================

def test_unavailable_equipment():
    assert coach_swap.unavailable_equipment("no barbell") == {"barbell"}
    assert coach_swap.unavailable_equipment("the cables are taken and I don't have dumbbells") == {"cable", "dumbbell"}
    assert coach_swap.unavailable_equipment("I love barbells") == set()
    assert coach_swap.unavailable_equipment(None) == set()


def test_vague_equipment_reason_rules_out_the_original_equipment():
    assert coach_swap.unavailable_equipment("I don't have the equipment today", ["Barbell"]) == {"barbell"}
    assert coach_swap.unavailable_equipment("the equipment is taken", ["Cable"]) == {"cable"}
    # Without the word "equipment" nothing extra is ruled out.
    assert coach_swap.unavailable_equipment("I don't like it", ["Barbell"]) == set()


def test_no_equipment_at_all_rules_out_everything_but_bodyweight():
    for reason in ("I have no equipment", "without any gear", "no gear"):
        ruled_out = coach_swap.unavailable_equipment(reason, ["Barbell"])
        assert {"barbell", "dumbbell", "cable", "bands"} <= ruled_out
        assert "body only" not in ruled_out


def test_no_equipment_keeps_what_the_user_still_has():
    for reason in ("no equipment, dumbbells are fine", "no equipment but I have dumbbells"):
        ruled_out = coach_swap.unavailable_equipment(reason, ["Barbell"])
        assert "dumbbell" not in ruled_out
        assert "barbell" in ruled_out
    # "Don't have" isn't a piece the user has.
    assert "dumbbell" in coach_swap.unavailable_equipment("no equipment, I don't have dumbbells either")


def test_other_ways_to_say_no_equipment():
    for reason in ("no gym equipment", "don't have any of the equipment", "none of the equipment is free"):
        assert {"barbell", "dumbbell"} <= coach_swap.unavailable_equipment(reason, ["Barbell"])


def test_vague_equipment_words_need_to_mean_missing_equipment():
    assert coach_swap.unavailable_equipment("want something without much setup", ["Barbell"]) == set()
    assert coach_swap.unavailable_equipment("I have no gear issues, just bored", ["Barbell"]) == set()
    # A named piece next to the word only rules out that piece.
    assert coach_swap.unavailable_equipment("no barbell equipment", ["Barbell", "Dumbbell"]) == {"barbell"}


def test_rank_alternatives_with_vague_equipment_reason():
    original = workout()[0]["exercise"]  # barbell bench press
    options = coach_swap.rank_alternatives(
        original, CHEST, coach_swap.coach_starting_point(PROFILE), set(), "I don't have the equipment today",
    )
    assert "Barbell Incline Bench Press" not in [option["name"] for option in options]


def test_unavailable_equipment_needs_the_negation_next_to_it():
    assert coach_swap.unavailable_equipment("no barbell, dumbbells are fine") == {"barbell"}
    assert coach_swap.unavailable_equipment("no machine, I'll use a cable") == {"machine"}
    assert coach_swap.unavailable_equipment("the shoulder press machine is taken") == {"machine"}
    assert coach_swap.unavailable_equipment("without a barbell") == {"barbell"}


def test_only_pain_reasons_become_limitations():
    assert coach_swap.is_pain_reason("my knee hurts")
    assert coach_swap.is_pain_reason("tweaked my shoulder")
    assert not coach_swap.is_pain_reason("the shoulder press machine is taken")
    assert not coach_swap.is_pain_reason("machine is broken, knee is fine")
