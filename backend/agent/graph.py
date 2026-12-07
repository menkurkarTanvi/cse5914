# agent/graph.py
"""LangGraph wiring for the FitStack workout agent.

    START -> load_user_context -> route_after_context
        new_program  -> analyze_starting_point -> retrieve_candidate_exercises
                        -> generate_4_week_program -> validate_program
                        -> [errors?] yes: END   no: save_program -> END
        progression  -> load_upcoming_workout -> load_recent_performance
                        -> analyze_progression -> apply_progression -> END
        next_week    -> schedule_next_week (placeholder) -> END

Run from the project root:  python -m agent.graph <user_id>
"""

from __future__ import annotations

import uuid
from typing import Literal

from langgraph.graph import END, START, StateGraph

from agent.nodes.context import is_active_four_week_program, load_user_context
from agent.nodes.current_program import (
    analyze_progression,
    apply_progression,
    load_upcoming_workout,
    load_recent_performance,
)
from agent.nodes.new_program import (
    analyze_starting_point,
    generate_4_week_program,
    retrieve_candidate_exercises,
    save_program,
    validate_program,
)
from agent.state import WorkoutAgentState

# Node names. LangGraph rejects a node whose name matches a state key
# (e.g. a node called "profile_changed" or "recent_performance" would fail),
# so keep these as verbs / step names.
LOAD_CONTEXT = "load_user_context"

# New program path
ANALYZE_START = "analyze_starting_point"
RETRIEVE = "retrieve_candidate_exercises"
GENERATE = "generate_4_week_program"
VALIDATE = "validate_program"
SAVE = "save_program"

# Current program path
LOAD_PLAN = "load_upcoming_workout"
LOAD_PERFORMANCE = "load_recent_performance"
ANALYZE_PROGRESSION = "analyze_progression"
APPLY_PROGRESSION = "apply_progression"
SCHEDULE_NEXT_WEEK = "schedule_next_week"


# ------------------------------------------------------------
# Routing
# ------------------------------------------------------------

def route_after_context(
    state: WorkoutAgentState,
) -> Literal["new_program", "progression", "next_week"]:
    """Pick the path after the context is loaded.

    - no active program                    -> generate a new program
    - active program with an upcoming day  -> progress that workout
    - active program, nothing scheduled    -> the current week is done, so the
                                              next week has to be scheduled
    The last case only happens once load_user_context stops closing a program
    when its scheduled workouts run out (see the notes that came with this file).
    """
    if is_active_four_week_program(state) == "new_program":
        return "new_program"
    if state.get("current_workout") is None:
        return "next_week"
    return "progression"


def route_after_validation(state: WorkoutAgentState) -> Literal["save", "stop"]:
    """Only a program with no validation errors may be saved.

    Generation is rule-based and deterministic, so re-running it with the same
    inputs would give the same errors. Stop and surface them instead of looping.
    """
    return "stop" if state.get("validation_errors") else "save"


# ------------------------------------------------------------
# Placeholder for the part of the graph that is not written yet
# ------------------------------------------------------------

async def schedule_next_week(state: WorkoutAgentState) -> dict:
    """Replace with a node that creates the next week's WorkoutPlan rows.

    It should copy the exercises from the finished week, apply the week's
    sets / RPE (the same logic as _apply_week in new_program.py) and the
    progression, and save the new workouts to the active program.
    """
    raise NotImplementedError("schedule_next_week has not been built yet")


# ------------------------------------------------------------
# Graph
# ------------------------------------------------------------

def build_graph():
    builder = StateGraph(WorkoutAgentState)

    builder.add_node(LOAD_CONTEXT, load_user_context)

    # New program path
    builder.add_node(ANALYZE_START, analyze_starting_point)
    builder.add_node(RETRIEVE, retrieve_candidate_exercises)
    builder.add_node(GENERATE, generate_4_week_program)
    builder.add_node(VALIDATE, validate_program)
    builder.add_node(SAVE, save_program)

    # Current program path
    builder.add_node(LOAD_PLAN, load_upcoming_workout)
    builder.add_node(LOAD_PERFORMANCE, load_recent_performance)
    builder.add_node(ANALYZE_PROGRESSION, analyze_progression)
    builder.add_node(APPLY_PROGRESSION, apply_progression)
    builder.add_node(SCHEDULE_NEXT_WEEK, schedule_next_week)

    builder.add_edge(START, LOAD_CONTEXT)

    builder.add_conditional_edges(
        LOAD_CONTEXT,
        route_after_context,
        {
            "new_program": ANALYZE_START,
            "progression": LOAD_PLAN,
            "next_week": SCHEDULE_NEXT_WEEK,
        },
    )

    # New program path
    builder.add_edge(ANALYZE_START, RETRIEVE)
    builder.add_edge(RETRIEVE, GENERATE)
    builder.add_edge(GENERATE, VALIDATE)
    builder.add_conditional_edges(
        VALIDATE,
        route_after_validation,
        {"save": SAVE, "stop": END},
    )

    # Current program path
    builder.add_edge(LOAD_PLAN, LOAD_PERFORMANCE)
    builder.add_edge(LOAD_PERFORMANCE, ANALYZE_PROGRESSION)
    builder.add_edge(ANALYZE_PROGRESSION, APPLY_PROGRESSION)

    # TODO: after APPLY_PROGRESSION, add the profile-change branch:
    #   [profile_changed?] yes -> check_existing_exercises -> [any invalid?]
    #       yes -> retrieve_replacement -> swap_exercises
    # and send every route (SAVE, APPLY_PROGRESSION / swap_exercises,
    # SCHEDULE_NEXT_WEEK) through validate_upcoming_workout before END.
    builder.add_edge(SAVE, END)
    builder.add_edge(APPLY_PROGRESSION, END)
    builder.add_edge(SCHEDULE_NEXT_WEEK, END)

    return builder.compile()


# Module-level compiled graph (also what LangGraph Studio / langgraph.json expects).
graph = build_graph()


async def run_workout_agent(user_id: uuid.UUID | str) -> dict:
    """Run the agent for one user and return the final state.

    On success ``upcoming_workout`` is set for the new-program path. If
    validation failed, the program was not saved and ``validation_errors``
    lists why.
    """
    return await graph.ainvoke({"user_id": user_id})


if __name__ == "__main__":
    import asyncio
    import sys

    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m agent.graph <user_id>")

    final_state = asyncio.run(run_workout_agent(sys.argv[1]))

    if final_state.get("validation_errors"):
        print("Not saved. Validation errors:")
        for error in final_state["validation_errors"]:
            print(f"  - {error}")
    else:
        print("Upcoming workout:", final_state.get("upcoming_workout"))