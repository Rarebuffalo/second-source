"""Tests for Action inputs and run context (action/inputs.py)."""

import json

import pytest

from second_source.action.inputs import InputError, read_context, read_inputs


def test_defaults():
    inputs = read_inputs({"INPUT_GITHUB_TOKEN": "t"})
    assert (inputs.wait_minutes, inputs.only_agents, inputs.fail_on_contradiction) == (
        10,
        True,
        False,
    )
    assert inputs.sweep_days == 30


def test_explicit_values():
    env = {
        "INPUT_GITHUB_TOKEN": "t",
        "INPUT_WAIT_MINUTES": "0",
        "INPUT_ONLY_AGENTS": "false",
        "INPUT_FAIL_ON_CONTRADICTION": "TRUE",
        "INPUT_SWEEP_DAYS": "7",
    }
    inputs = read_inputs(env)
    assert (inputs.wait_minutes, inputs.only_agents, inputs.fail_on_contradiction) == (
        0,
        False,
        True,
    )
    assert inputs.sweep_days == 7


def test_empty_optional_inputs_use_defaults():
    inputs = read_inputs(
        {"INPUT_GITHUB_TOKEN": "t", "INPUT_WAIT_MINUTES": "", "INPUT_ONLY_AGENTS": ""}
    )
    assert inputs.wait_minutes == 10 and inputs.only_agents


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "github-token is empty"),
        ({"INPUT_GITHUB_TOKEN": "t", "INPUT_WAIT_MINUTES": "ten"}, "wait-minutes must be a number"),
        ({"INPUT_GITHUB_TOKEN": "t", "INPUT_WAIT_MINUTES": "99"}, "between 0 and 60"),
        (
            {"INPUT_GITHUB_TOKEN": "t", "INPUT_ONLY_AGENTS": "maybe"},
            "only-agents must be true or false",
        ),
    ],
)
def test_invalid_inputs_fail_clearly(env, message):
    with pytest.raises(InputError, match=message):
        read_inputs(env)


def test_token_is_not_in_the_repr():
    assert "secret-token" not in repr(read_inputs({"INPUT_GITHUB_TOKEN": "secret-token"}))


def test_context_reads_the_event_payload(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"action": "opened"}))
    context = read_context(
        {
            "GITHUB_REPOSITORY": "octo/app",
            "GITHUB_EVENT_NAME": "pull_request_target",
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        }
    )
    assert context.repository == "octo/app" and context.event == {"action": "opened"}
    assert context.summary_path == tmp_path / "summary.md"


def test_context_outside_actions_is_an_error():
    with pytest.raises(InputError, match="GITHUB_REPOSITORY is not set"):
        read_context({})


def test_unreadable_event_payload_is_an_error(tmp_path):
    env = {
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_EVENT_PATH": str(tmp_path / "missing.json"),
    }
    with pytest.raises(InputError, match="cannot read the event payload"):
        read_context(env)


def test_claim_types_can_be_switched_off():
    inputs = read_inputs(
        {"INPUT_GITHUB_TOKEN": "t", "INPUT_IGNORE_CLAIMS": " lint_ok, DOCS_UPDATED\n"}
    )
    assert inputs.ignore_claims == {"LINT_OK", "DOCS_UPDATED"}
    with pytest.raises(InputError, match="unknown claim types"):
        read_inputs({"INPUT_GITHUB_TOKEN": "t", "INPUT_IGNORE_CLAIMS": "LINT, MERGE_HOLDS"})


def test_ci_job_names_can_be_declared():
    inputs = read_inputs(
        {"INPUT_GITHUB_TOKEN": "t", "INPUT_TEST_JOBS": "ci, gate*\n", "INPUT_LINT_JOBS": ""}
    )
    assert inputs.job_names == {"TESTS_PASS": ("ci", "gate*")}


def test_declared_job_patterns_are_capped():
    with pytest.raises(InputError, match="more than 20 patterns"):
        read_inputs({"INPUT_GITHUB_TOKEN": "t", "INPUT_TEST_JOBS": ",".join("j" * 21)})
    with pytest.raises(InputError, match="longer than 100"):
        read_inputs({"INPUT_GITHUB_TOKEN": "t", "INPUT_BUILD_JOBS": "b" * 101})


def test_the_record_comment_needs_the_default_token():
    # Record comment review 1, M4: another token posts as another account and starts workflows.
    base = {"INPUT_GITHUB_TOKEN": "t"}
    assert read_inputs(base).comment is True
    assert read_inputs({**base, "SECOND_SOURCE_DEFAULT_TOKEN": "true"}).comment is True
    assert read_inputs({**base, "SECOND_SOURCE_DEFAULT_TOKEN": "false"}).comment is False
    assert read_inputs({**base, "INPUT_COMMENT": "false"}).comment is False
