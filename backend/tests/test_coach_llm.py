"""AI coach: choosing the model provider from .env settings.

No API calls and no database: these only build the client objects. Run
without TEST_DATABASE_URL with:
    pytest backend/tests/test_coach_llm.py --noconftest
"""

from types import SimpleNamespace

import httpx
import openai
import pytest
from langchain_core.exceptions import ModelRefusalError
from langchain_google_genai import ChatGoogleGenerativeAI
from langchain_openai import ChatOpenAI

from agent_chatbot.coach_llm import (
    CoachUnavailableError, coach_provider, get_coach_llm, is_llm_error, is_unusable_output, llm_setup_problem,
)


@pytest.fixture
def env(monkeypatch):
    for name in (
        "COACH_PROVIDER", "OPENAI_COACH_MODEL", "GEMINI_COACH_MODEL", "OPENAI_API_KEY", "GOOGLE_API_KEY",
        "OPENAI_BASE_URL", "OPENAI_ORG_ID",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_openai_is_preferred_when_both_keys_are_set(env):
    env.setenv("OPENAI_API_KEY", "sk-test")
    env.setenv("GOOGLE_API_KEY", "google-test")
    assert coach_provider() == "openai"
    llm = get_coach_llm()
    assert isinstance(llm, ChatOpenAI)
    assert llm.model_name == "gpt-4o-mini"


def test_gemini_is_used_without_an_openai_key(env):
    env.setenv("GOOGLE_API_KEY", "google-test")
    assert coach_provider() == "gemini"
    assert isinstance(get_coach_llm(), ChatGoogleGenerativeAI)


def test_coach_provider_forces_gemini(env):
    env.setenv("OPENAI_API_KEY", "sk-test")
    env.setenv("GOOGLE_API_KEY", "google-test")
    env.setenv("COACH_PROVIDER", "gemini")
    assert isinstance(get_coach_llm(), ChatGoogleGenerativeAI)


def test_model_settings_override_the_default(env):
    env.setenv("OPENAI_API_KEY", "sk-test")
    env.setenv("OPENAI_COACH_MODEL", "gpt-test")
    assert get_coach_llm().model_name == "gpt-test"


def test_gemini_model_is_not_sent_to_openai(env):
    env.setenv("OPENAI_API_KEY", "sk-test")
    env.setenv("GEMINI_COACH_MODEL", "gemini-test")
    assert get_coach_llm().model_name == "gpt-4o-mini"


def test_blank_openai_key_falls_back_to_gemini(env):
    env.setenv("OPENAI_API_KEY", "  ")
    env.setenv("GOOGLE_API_KEY", "google-test")
    assert coach_provider() == "gemini"


def test_no_key_is_reported_clearly(env):
    with pytest.raises(CoachUnavailableError, match="OPENAI_API_KEY or GOOGLE_API_KEY"):
        get_coach_llm()


def test_forced_provider_without_its_key(env):
    env.setenv("GOOGLE_API_KEY", "google-test")
    env.setenv("COACH_PROVIDER", "openai")
    with pytest.raises(CoachUnavailableError, match="OPENAI_API_KEY is not set"):
        get_coach_llm()


def test_key_with_lookalike_letters_is_reported(env):
    # "К" is Cyrillic; it would otherwise crash every request.
    env.setenv("OPENAI_API_KEY", "sk-proj-abcКdef")
    with pytest.raises(CoachUnavailableError, match="non-ASCII"):
        get_coach_llm()


def test_unknown_provider(env):
    env.setenv("COACH_PROVIDER", "claude")
    with pytest.raises(CoachUnavailableError, match="must be 'openai' or 'gemini'"):
        get_coach_llm()


def openai_status_error(error_class, status):
    request = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
    return error_class("error", response=httpx.Response(status, request=request), body=None)


def test_temporary_openai_failures_count_as_llm_errors():
    assert is_llm_error(openai.APITimeoutError(request=None))
    assert is_llm_error(openai_status_error(openai.RateLimitError, 429))
    assert is_llm_error(openai_status_error(openai.InternalServerError, 500))
    assert not is_llm_error(KeyError("bug in our code"))


def test_bad_openai_key_or_model_is_a_setup_problem_not_busy():
    bad_key = openai_status_error(openai.AuthenticationError, 401)
    bad_model = openai_status_error(openai.NotFoundError, 404)
    assert not is_llm_error(bad_key)
    assert not is_llm_error(bad_model)
    assert "OPENAI_API_KEY" in llm_setup_problem(bad_key)
    assert "OPENAI_COACH_MODEL" in llm_setup_problem(bad_model)
    assert llm_setup_problem(openai_status_error(openai.RateLimitError, 429)) is None


def test_bad_gemini_key_or_model_is_a_setup_problem_not_busy():
    from langchain_google_genai.chat_models import GoogleAuthenticationError, GoogleModelNotFoundError

    assert "GOOGLE_API_KEY" in llm_setup_problem(GoogleAuthenticationError("401"))
    assert "GEMINI_COACH_MODEL" in llm_setup_problem(GoogleModelNotFoundError("404"))


def test_refusals_and_cut_off_replies_are_unusable_output():
    assert is_unusable_output(ModelRefusalError("I can't help with that"))
    assert is_unusable_output(openai.LengthFinishReasonError(completion=SimpleNamespace(usage=None)))
    assert is_unusable_output(openai.ContentFilterFinishReasonError())
    assert not is_unusable_output(KeyError("bug in our code"))
