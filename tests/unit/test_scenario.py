"""Scenario files: what parses, what is refused, and the packaged ones."""

import json
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from fake_provider.app import default_scenarios
from fake_provider.scenario import load_scenarios, parse_scenario

TEXT = {"type": "text", "text": "hi"}
TOOL = {"type": "tool_use", "name": "read_file", "input": {"path": "a.txt"}}


def scenario(*turns: dict[str, Any], **extra: Any) -> str:
    return json.dumps({"turns": list(turns), **extra})


def test_parses_text_and_tool_use_turns() -> None:
    parsed = parse_scenario(scenario({"content": [TEXT, TOOL]}, {"content": [TEXT]}))
    assert len(parsed.turns) == 2
    assert parsed.turns[0].resolved_stop_reason == "tool_use"
    assert parsed.turns[1].resolved_stop_reason == "end_turn"


def test_explicit_stop_reason_is_kept() -> None:
    parsed = parse_scenario(scenario({"content": [TEXT], "stop_reason": "max_tokens"}))
    assert parsed.turns[0].resolved_stop_reason == "max_tokens"


@pytest.mark.parametrize(
    "text",
    [
        "not json",
        "[]",
        "{}",
        scenario(),
        scenario({"content": []}),
        scenario({"content": [{"type": "text", "text": ""}]}),
        scenario({"content": [{"type": "image", "source": "x"}]}),
        scenario({"content": [{"type": "tool_use", "name": "", "input": {}}]}),
        scenario({"content": [{"type": "tool_use", "name": "t", "input": "not an object"}]}),
        scenario({"content": [{"type": "tool_use", "name": "t"}]}),
        scenario({"content": [TEXT], "stop_reason": "tool_use"}),
        scenario({"content": [TOOL], "stop_reason": "end_turn"}),
        scenario({"content": [TEXT], "stop_reason": "pause_turn"}),
        # `stop_details` belongs to a refusal, and has two known fields.
        scenario({"content": [TEXT], "stop_details": {"category": "cyber"}}),
        scenario({"content": [TEXT], "stop_reason": "end_turn", "stop_details": {}}),
        scenario({"content": [TEXT], "stop_reason": "refusal", "stop_details": {"why": "x"}}),
        scenario({"content": [TEXT], "stop_reason": "refusal", "stop_details": {"category": 7}}),
        scenario({"content": [TEXT], "thinking_tokens": -1}),
        scenario({"content": [TEXT], "thinking_tokens": True}),
        scenario({"content": [TEXT], "thinking_tokens": "5"}),
        scenario({"content": [TEXT], "delay": 5}),
        scenario({"content": [{**TEXT, "txet": "typo"}]}),
        scenario({"content": [TEXT]}, turn=1),
        # Python's parser reads these. They are not JSON.
        scenario({"content": [TOOL]}).replace('"a.txt"', "NaN"),
        scenario({"content": [TOOL]}).replace('"a.txt"', "[Infinity]"),
        scenario({"content": [TOOL]}).replace('"a.txt"', '{"n": 1e999}'),
    ],
)
def test_refuses(text: str) -> None:
    with pytest.raises(ValueError):
        parse_scenario(text)


def test_load_scenarios_keys_by_file_name(tmp_path: Path) -> None:
    (tmp_path / "one.json").write_text(scenario({"content": [TEXT]}))
    (tmp_path / "two-b.json").write_text(scenario({"content": [TOOL]}))
    (tmp_path / "notes.txt").write_text("ignored")
    assert sorted(load_scenarios(tmp_path)) == ["one", "two-b"]


@pytest.mark.parametrize("name", ["Upper.json", "with space.json", "-dash.json", "a_b.json"])
def test_load_scenarios_refuses_a_bad_name(tmp_path: Path, name: str) -> None:
    (tmp_path / name).write_text(scenario({"content": [TEXT]}))
    with pytest.raises(ValueError, match="scenario name"):
        load_scenarios(tmp_path)


def test_load_scenarios_names_the_broken_file(tmp_path: Path) -> None:
    (tmp_path / "broken.json").write_text(scenario())
    with pytest.raises(ValueError, match=r"broken\.json"):
        load_scenarios(tmp_path)


def test_packaged_scenarios_load_and_include_hello() -> None:
    with resources.as_file(resources.files("fake_provider") / "scenarios") as directory:
        loaded = load_scenarios(directory)
    assert "hello" in loaded
    assert [turn.resolved_stop_reason for turn in loaded["hello"].turns] == ["tool_use", "end_turn"]


# A refusal and a thinking count


def test_a_turn_can_be_a_refusal_with_or_without_details() -> None:
    parsed = parse_scenario(
        scenario(
            {
                "content": [TEXT],
                "stop_reason": "refusal",
                "stop_details": {"category": "cyber", "explanation": "why"},
            },
            {"content": [TEXT], "stop_reason": "refusal"},
        )
    )
    first, second = parsed.turns
    assert first.resolved_stop_reason == second.resolved_stop_reason == "refusal"
    assert first.stop_details is not None
    assert (first.stop_details.category, first.stop_details.explanation) == ("cyber", "why")
    assert second.stop_details is None


def test_a_turn_can_report_thinking_tokens() -> None:
    parsed = parse_scenario(scenario({"content": [TEXT], "thinking_tokens": 12}))
    assert parsed.turns[0].thinking_tokens == 12


# Delay


def test_a_turn_has_no_delay_unless_it_says_so() -> None:
    scenario = parse_scenario('{"turns": [{"content": [{"type": "text", "text": "hi"}]}]}')
    assert scenario.turns[0].delay_seconds == 0


def test_a_turn_can_ask_for_a_delay() -> None:
    scenario = parse_scenario(
        '{"turns": [{"delay_seconds": 0.5, "content": [{"type": "text", "text": "hi"}]}]}'
    )
    assert scenario.turns[0].delay_seconds == 0.5


@pytest.mark.parametrize("delay", ["330", "900"])
def test_a_delay_can_hold_a_stream_past_a_300_second_idle_timeout(delay: str) -> None:
    turn = '{"delay_seconds": ' + delay + ', "content": [{"type": "text", "text": "hi"}]}'
    assert parse_scenario('{"turns": [' + turn + "]}").turns[0].delay_seconds == int(delay)


@pytest.mark.parametrize("delay", ["-1", "901", '"soon"', "NaN", "Infinity", "null"])
def test_a_delay_that_is_not_a_sensible_number_of_seconds_is_refused(delay: str) -> None:
    turn = '{"delay_seconds": ' + delay + ', "content": [{"type": "text", "text": "hi"}]}'
    text = '{"turns": [' + turn + "]}"
    with pytest.raises(ValueError, match="delay_seconds"):
        parse_scenario(text)


def test_the_packaged_chaos_scenarios_load() -> None:
    """The slow and stalled variants answer like ci-triage. Only their timing differs."""
    from importlib import resources

    with resources.as_file(resources.files("fake_provider") / "scenarios") as directory:
        scenarios = load_scenarios(directory)

    def content(name: str) -> list[object]:
        return [turn.content for turn in scenarios[name].turns]

    assert content("ci-triage-slow") == content("ci-triage")
    assert content("ci-triage-stall") == content("ci-triage")
    assert [turn.delay_seconds for turn in scenarios["ci-triage"].turns] == [0, 0, 0]
    assert all(turn.delay_seconds > 0 for turn in scenarios["ci-triage-slow"].turns)
    assert scenarios["ci-triage-stall"].turns[0].delay_seconds >= 5
    assert scenarios["crash-loop"].turns[0].content[-1].name == "crash_worker"  # type: ignore[union-attr]


def test_the_two_calls_chaos_scenario_asks_for_both_calls_of_ci_triage_in_one_answer() -> None:
    """Its first answer holds ci-triage's two calls, so a worker can be stopped between them.

    `read_file` comes first: of the chaos workers' tools, only it gives the
    same result when a takeover runs it again.
    """
    with resources.as_file(resources.files("fake_provider") / "scenarios") as directory:
        scenarios = load_scenarios(directory)
    triage = scenarios["ci-triage"].turns
    first, last = scenarios["ci-triage-two-calls"].turns

    assert [block.type for block in first.content] == ["text", "tool_use", "tool_use"]
    assert first.content[1:] == [triage[0].content[-1], triage[1].content[-1]]
    assert last.content == triage[2].content
    assert [turn.delay_seconds for turn in (first, last)] == [0.5, 0.5]


def test_a_scenario_has_no_context_window_unless_it_sets_one() -> None:
    assert parse_scenario(scenario({"content": [TEXT]})).context_window is None
    assert parse_scenario(scenario({"content": [TEXT]}, context_window=1)).context_window == 1


@pytest.mark.parametrize("window", [0, -1, True, "5", 1.5])
def test_a_context_window_that_is_not_a_positive_whole_number_is_refused(window: Any) -> None:
    # The constraint's own error, not the one for a key the model does not know.
    expected = r"context_window\s+Input should be (greater than or equal to 1|a valid integer)"
    with pytest.raises(ValueError, match=expected):
        parse_scenario(scenario({"content": [TEXT]}, context_window=window))


# FAKE_SCENARIO_DIR


def test_a_scenario_directory_that_is_set_is_the_only_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "only.json").write_text(scenario({"content": [TEXT]}))
    monkeypatch.setenv("FAKE_SCENARIO_DIR", str(tmp_path))
    assert list(default_scenarios()) == ["only"]


@pytest.mark.parametrize("other_file", [False, True])
def test_a_scenario_directory_with_no_scenario_stops_the_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, other_file: bool
) -> None:
    """An empty directory, and one with a file that is not a scenario."""
    if other_file:
        (tmp_path / "notes.txt").write_text("not a scenario")
    monkeypatch.setenv("FAKE_SCENARIO_DIR", str(tmp_path))
    with pytest.raises(ValueError, match="holds no scenario file"):
        default_scenarios()


def test_a_scenario_directory_that_is_a_file_stops_the_fake(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "one.json"
    path.write_text(scenario({"content": [TEXT]}))
    monkeypatch.setenv("FAKE_SCENARIO_DIR", str(path))
    with pytest.raises(NotADirectoryError):
        default_scenarios()


def test_a_turn_reports_no_cache_tokens_unless_it_says_so() -> None:
    (turn,) = parse_scenario(scenario({"content": [TEXT]})).turns
    counts = (turn.cache_read_tokens, turn.cache_creation_tokens, turn.cache_tokens)
    assert counts == (0, 0, 0)


def test_a_turn_can_report_cache_tokens() -> None:
    text = scenario({"content": [TEXT], "cache_read_tokens": 300, "cache_creation_tokens": 200})
    (turn,) = parse_scenario(text).turns
    counts = (turn.cache_read_tokens, turn.cache_creation_tokens, turn.cache_tokens)
    assert counts == (300, 200, 500)


@pytest.mark.parametrize("field", ["cache_read_tokens", "cache_creation_tokens"])
@pytest.mark.parametrize("value", [-1, 1.5, "10", None, True])
def test_a_cache_count_that_is_not_a_whole_number_is_refused(field: str, value: Any) -> None:
    with pytest.raises(ValueError, match=field):
        parse_scenario(scenario({"content": [TEXT], field: value}))
