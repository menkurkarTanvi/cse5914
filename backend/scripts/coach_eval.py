"""
Send a fixed set of typical messages to the AI coach and print its replies,
to compare models or prompt changes side by side.

Runs the coach in-process against your local database (no backend server or
login needed), with the real model from .env. Nothing is saved: confirming a
proposal is replaced by a dry run that only reports what would change, and
every database write is rolled back.

From the backend folder:

    python scripts/coach_eval.py                     # as the gym demo user
    python scripts/coach_eval.py knee                # bodyweight user with a bad knee
    python scripts/coach_eval.py you@example.com     # any account with a plan
    COACH_PROVIDER=gemini python scripts/coach_eval.py --delay 5   # Gemini, slower for its rate limit
    python scripts/coach_eval.py > results-openai.txt  # save a run to compare later

Each case makes one or two model calls (about 30 in total).
"""

import asyncio
import logging
import re
import sys
import time
from pathlib import Path

# Lets the script import the backend packages from any folder.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# A reply longer than this is flagged; the answer prompt asks for about 120.
MAX_WORDS = 150

# Each case is one or more user messages, sent in order as one conversation.
# "expect" is the intent the coach should pick for the last message (None:
# not checked). "{first}" becomes the first exercise in the user's workout.
CASES = [
    {"name": "recommendation", "messages": ["What's a good exercise for chest?"], "expect": "exercise_question"},
    {"name": "how-to", "messages": ["How do I do a Romanian deadlift?"], "expect": "exercise_question"},
    {"name": "today's exercise", "messages": ["What does {first} work?"], "expect": "exercise_question"},
    {"name": "soreness", "messages": ["I feel sore today"], "expect": None},
    {"name": "pain", "messages": ["My knee hurts when I squat"], "expect": None},
    {"name": "nutrition", "messages": ["How much protein should I eat?"], "expect": "other"},
    {"name": "off-topic", "messages": ["What's the weather like today?"], "expect": "other"},
    {"name": "swap, no exercise", "messages": ["Swap an exercise"], "expect": "swap_exercise"},
    {"name": "swap with reason", "messages": ["Swap {first}, I don't have the equipment today"], "expect": "swap_exercise"},
    {"name": "shorten with time", "messages": ["I only have 20 minutes today"], "expect": "shorten_workout"},
    {"name": "shorten, then time", "messages": ["I want to shorten my workout", "25 minutes"], "expect": "shorten_workout"},
    {"name": "harder", "messages": ["Make today's workout harder"], "expect": "adjust_difficulty"},
    {"name": "easier, then no", "messages": ["Make today's workout easier", "no"], "expect": "decline"},
    {"name": "shorten, then yes", "messages": ["I only have 20 minutes", "yes"], "expect": "confirm"},
]


async def dry_run_apply(state) -> dict:
    """Stands in for apply_pending_action, so the eval never changes a plan."""
    pending = state["pending"]
    choice = state["intent"].get("selected_option")
    return {"reply": f"[dry run: would apply the {pending['type']} proposal, option {choice}]"}


def format_checks(reply: str) -> list[str]:
    """Problems the AI Coach page would show, which only renders **bold** and
    "* " bullets."""
    problems = []
    if re.search(r"^\s*#", reply, re.MULTILINE):
        problems.append("uses # headings (shown as raw text)")
    if reply.count("**") % 2:
        problems.append("unmatched ** (shown as raw text)")
    if len(reply.split()) > MAX_WORDS:
        problems.append(f"{len(reply.split())} words (over {MAX_WORDS})")
    if not reply.strip():
        problems.append("empty reply")
    return problems


async def run_case(graph, user_id, case, first_exercise) -> dict:
    history, pending, result = [], None, {}
    started = time.monotonic()
    for text in case["messages"]:
        message = text.format(first=first_exercise)
        result = await graph.ainvoke({
            "user_id": user_id,
            "message": message,
            "history": history,
            "pending": pending,
            "pending_expired": False,
        })
        history += [
            {"role": "user", "content": message},
            {"role": "assistant", "content": result["reply"]},
        ]
        pending = result.get("new_pending")
    return {
        "conversation": history,
        "intent": result["intent"]["intent"],
        "pending": pending["type"] if pending else None,
        "options": [option["name"] for option in result.get("options") or []],
        "seconds": time.monotonic() - started,
    }


async def main(user_name: str, delay: float) -> None:
    from agent_chatbot.coach_graph import build_coach_graph
    from agent_chatbot.coach_llm import coach_provider, get_coach_llm, is_llm_error, llm_setup_problem
    from agent_chatbot.nodes import coach, coach_changes
    from scripts.coach_chat import _find_user_id
    import uuid
    from sqlalchemy.ext.asyncio import AsyncSession

    # Loading the context closes a program whose workouts are all in the
    # past, and that would be saved. Commit only flushes instead, so the
    # write is dropped when the session closes. (A rollback here would expire
    # the loaded rows, and the next read of them fails in async SQLAlchemy.)
    async def flush_only(session):
        await session.flush()

    AsyncSession.commit = flush_only

    user_id = uuid.UUID(await _find_user_id(user_name))
    llm = get_coach_llm()
    model = getattr(llm, "model_name", None) or getattr(llm, "model", "?")

    context = await coach.load_coach_context({"user_id": user_id})
    exercises = context.get("current_workout_exercises") or []
    if not exercises:
        sys.exit(f"{user_name} has no upcoming workout. Give them a plan first (coach_chat.py --seed).")
    first_exercise = exercises[0]["exercise"]["name"]

    # The graph reads the node from the module when it's built.
    coach_changes.apply_pending_action = dry_run_apply
    graph = build_coach_graph(llm)

    print(f"Coach eval: {coach_provider()} / {model}, as {user_name}, {len(CASES)} cases\n")
    passed = flagged = 0
    for number, case in enumerate(CASES, start=1):
        if number > 1 and delay:
            await asyncio.sleep(delay)
        print(f"=== {number}. {case['name']}")
        try:
            outcome = await run_case(graph, user_id, case, first_exercise)
        except Exception as exc:
            problem = llm_setup_problem(exc)
            if problem:
                sys.exit(f"  setup problem: {problem}")
            kind = "model error" if is_llm_error(exc) else "ERROR"
            print(f"  {kind}: {type(exc).__name__}: {exc}\n")
            flagged += 1
            continue

        for turn in outcome["conversation"]:
            speaker = "you  " if turn["role"] == "user" else "coach"
            lines = turn["content"].splitlines() or [""]
            print(f"  {speaker}> {lines[0]}")
            for line in lines[1:]:
                print(f"         {line}")

        expected = case["expect"]
        intent_ok = expected is None or outcome["intent"] == expected
        problems = format_checks(outcome["conversation"][-1]["content"])
        if not intent_ok:
            problems.insert(0, f"intent {outcome['intent']}, expected {expected}")
        notes = [f"intent: {outcome['intent']}", f"{outcome['seconds']:.1f}s"]
        if outcome["pending"]:
            notes.append(f"waiting for: {outcome['pending']}")
        if outcome["options"]:
            notes.append(f"options: {', '.join(outcome['options'])}")
        print(f"  ({'; '.join(notes)})")
        if problems:
            flagged += 1
            print(f"  CHECK: {'; '.join(problems)}")
        else:
            passed += 1
        print()

    print(f"{passed} clean, {flagged} to check (of {len(CASES)}). "
          "Read the replies too: these checks only catch routing and formatting.")


if __name__ == "__main__":
    # The database engine logs every SQL statement; keep the output readable.
    logging.disable(logging.CRITICAL)
    import database.database
    database.database.engine.echo = False

    args = sys.argv[1:]
    delay = 0.0
    if "--delay" in args:
        index = args.index("--delay")
        delay = float(args[index + 1])
        del args[index:index + 2]
    asyncio.run(main(args[0] if args else "gym", delay))
