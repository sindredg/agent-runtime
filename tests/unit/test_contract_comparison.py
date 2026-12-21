"""The comparison the contract test makes between the fake provider and the Claude API.

The contract test itself needs a key and is run by hand. What it compares is
checked here on made-up responses. One of them repeats what the API did in
the run of 2026-11-14: it called the tool without writing text first, and
its `tool_use` block had a `caller` field that the fake does not return.
"""

import ast
import copy
import importlib.util
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from _pytest._io.saferepr import saferepr
from fastapi.testclient import TestClient

from fake_provider.app import create_app

CONTRACT = Path(__file__).resolve().parents[1] / "contract" / "test_messages_contract.py"


@pytest.fixture(scope="module")
def contract() -> ModuleType:
    spec = importlib.util.spec_from_file_location("contract_test", CONTRACT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def message(stop_reason: str, *content: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "m",
        "content": list(content),
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {"input_tokens": 10, "output_tokens": 5},
        **more,
    }


TEXT = {"type": "text", "text": "I will read the file."}
CALL = {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "hello.txt"}}

# The fake writes a sentence before its tool call.
FAKE = [message("tool_use", TEXT, CALL), message("end_turn", TEXT)]
# The API went straight to the call. Its messages, blocks and usage have
# fields the fake leaves out. Only their presence matters here, not their values.
REAL = [
    message(
        "tool_use",
        {**CALL, "caller": None},
        usage={"input_tokens": 10, "output_tokens": 5, "another_count": 0},
        another_field=None,
    ),
    message("end_turn", {**TEXT, "another_field": None}),
]


def test_a_fake_that_writes_text_where_the_model_did_not_is_no_difference(
    contract: ModuleType,
) -> None:
    """Whether a model writes before it calls a tool is its choice, not the API's shape."""
    assert contract.differences(FAKE, REAL) == []


def changed(turn: int, **fields: Any) -> list[dict[str, Any]]:
    fake = copy.deepcopy(FAKE)
    fake[turn].update(fields)
    return fake


@pytest.mark.parametrize(
    ("fake", "found"),
    [
        (changed(0, invented="x"), "invented"),
        (changed(1, usage={"input_tokens": 1, "output_tokens": 1, "made_up_tokens": 1}), "made_up"),
        (changed(0, stop_reason="end_turn"), "stop_reason"),
        (changed(1, role="user"), "role"),
        (changed(1, content=[{"type": "image", "source": "x"}]), "image"),
        (changed(0, content=[TEXT, {**CALL, "extra": 1}]), "extra"),
    ],
    ids=[
        "top-level-field",
        "usage-field",
        "stop-reason",
        "role",
        "block-type-the-api-never-sent",
        "block-field",
    ],
)
def test_what_the_fake_returns_and_the_api_does_not_is_reported(
    contract: ModuleType, fake: list[dict[str, Any]], found: str
) -> None:
    differences = contract.differences(fake, REAL)
    assert len(differences) == 1
    assert found in differences[0]


def test_a_field_on_one_of_two_fake_blocks_of_a_type_is_still_reported(
    contract: ModuleType,
) -> None:
    """The fake has a text block in each turn. A field on only one of them counts."""
    fake = changed(1, content=[{**TEXT, "extra": 1}])
    differences = contract.differences(fake, REAL)
    assert len(differences) == 1
    assert "extra" in differences[0]


def test_a_field_on_only_some_api_blocks_of_a_type_is_not_one_the_fake_may_rely_on(
    contract: ModuleType,
) -> None:
    real = copy.deepcopy(REAL)
    real[0]["content"].insert(0, {**TEXT, "sometimes": 1})
    fake = changed(1, content=[{**TEXT, "sometimes": 1}])
    differences = contract.differences(fake, real)
    assert len(differences) == 1
    assert "sometimes" in differences[0]


# The other direction: what the API returns and the fake does not.

THINKING = {"type": "thinking", "thinking": "", "signature": "sig"}


def test_what_the_api_returns_and_the_fake_does_not_is_listed(contract: ModuleType) -> None:
    """REAL has three fields the fake leaves out: on a message, on usage, on a block."""
    assert contract.api_only(FAKE, REAL) == [
        "message field another_field",
        "text block field another_field",
        "tool_use block field caller",
        "usage field another_count",
    ]


def test_the_same_responses_list_nothing(contract: ModuleType) -> None:
    assert contract.api_only(REAL, REAL) == []


@pytest.mark.parametrize(
    ("real", "found"),
    [
        ([message("tool_use", THINKING, CALL), FAKE[1]], "block type thinking"),
        (
            [message("tool_use", CALL, {**CALL, "id": "toolu_2"}), FAKE[1]],
            "more than one tool_use block in a response",
        ),
        ([FAKE[0], message("refusal", TEXT)], "stop reason refusal"),
    ],
    ids=["block-type", "two-calls", "stop-reason"],
)
def test_each_kind_of_api_only_entry_is_named(
    contract: ModuleType, real: list[dict[str, Any]], found: str
) -> None:
    assert contract.api_only(FAKE, real) == [found]


def test_an_entry_that_is_not_declared_fails_the_contract_test(contract: ModuleType) -> None:
    """The check the keyed run makes, on a response with a block type nobody declared."""
    real = [message("tool_use", {"type": "made_up", "x": 1}, CALL), FAKE[1]]
    exchanges = (FAKE, real)
    with pytest.raises(AssertionError):
        contract.test_what_only_the_api_returns_is_declared(exchanges)


def test_every_declared_entry_has_its_line_on_the_contract_test_page(contract: ModuleType) -> None:
    page = (CONTRACT.parents[2] / "docs" / "testing" / "contract-test.md").read_text()
    section = page.split("### What the fake does not model", 1)[1].split("\n#", 1)[0]
    listed = {line.split("`")[1] for line in section.splitlines() if line.startswith("| `")}
    assert listed == set(contract.NOT_MODELLED)


# The system message case


def test_the_system_message_case_sends_one_between_the_turns_and_one_at_the_end(
    contract: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The case's request has a system message between the turns, as text blocks, and one at
    the end, as a string. The fake, in process here, accepts it: the run with a key adds the API.
    """
    fake = TestClient(create_app(), base_url="http://localhost")
    sent: list[dict[str, Any]] = []

    def post(url: str, **more: Any) -> Any:
        sent.append(more["json"])
        return fake.post("/v1/messages", headers=more["headers"], json=more["json"])

    monkeypatch.setattr(contract, "httpx2", SimpleNamespace(post=post))
    contract.test_a_system_message_inside_messages_is_accepted("fake")
    roles = [message["role"] for message in sent[0]["messages"]]
    assert roles == ["user", "system", "assistant", "user", "system"]
    between, last = sent[0]["messages"][1], sent[0]["messages"][-1]
    assert [block["type"] for block in between["content"]] == ["text"]
    assert isinstance(last["content"], str)


# The key in a failure report


def test_no_function_of_the_contract_test_takes_the_key() -> None:
    """pytest prints the arguments of the call that failed. The run's log is public."""
    source = CONTRACT.read_text(encoding="utf-8")
    taking = re.findall(r"def \w+\([^)]*\b(?:api_)?key\b[^)]*\)", source)
    assert taking == []


def test_the_key_is_not_shown_where_pytest_prints_a_value(
    contract: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key-x9")
    monkeypatch.setenv("CONTRACT_MODEL", "some-model")
    _, key, _ = contract.target("claude")
    # It is still the key for a header.
    assert key == "not-a-real-key-x9"
    assert "x9" not in repr(key)
    assert "x9" not in saferepr(key)
    assert "x9" not in saferepr(("https://api.example", key, "some-model"))


# The API's answer in a failure report

# A pytest plugin for the contract test's own run: every call to a provider is
# replaced by a made-up answer that fails its asserts. Each string of an answer
# holds MARK, and its token counts are numbers found nowhere else.
MARK = "zq-made-up-answer"
ANSWERS = """
import os
from pathlib import Path
from types import SimpleNamespace

from runtime.provider.base import ModelResponse

MARK = "zq-made-up-answer"
SCENARIO = os.environ["MADE_UP_SCENARIO"]
TEXT = {"type": "text", "text": f"{MARK} text"}


def response(content, stop_reason="end_turn", input_tokens=24680, output_tokens=13579):
    return ModelResponse(
        id=f"{MARK}-id", model=f"{MARK}-model", content=content, stop_reason=stop_reason,
        input_tokens=input_tokens, output_tokens=output_tokens,
    )


def call(name="read_file", path="hello.txt"):
    return {"type": "tool_use", "id": f"{MARK}-call", "name": name, "input": {"path": path}}


def exchange(name):
    if SCENARIO == "names":
        # The fake calls another tool; the API reads another path.
        made_up = call(name=f"{MARK}-tool") if name == "fake" else call(path=f"{MARK}-path")
        first = response([TEXT, made_up], "tool_use")
    else:
        # The fake counts no input; the API counts more than the bound.
        tokens = 0 if name == "fake" else 987654321
        first = response([TEXT, call()], "tool_use", input_tokens=tokens)
    return first, response([TEXT])


def summary_exchange(name):
    if name == "fake":
        return response([TEXT, call()], "tool_use")
    return response([TEXT], f"{MARK}-stop")


def one_call_answer(name):
    return response([call(path=f"{MARK}-a"), call(path=f"{MARK}-b")], "tool_use")


def raw_exchange(name):
    stop = "end_turn" if name == "fake" else f"{MARK}-stop"
    usage = {"input_tokens": 24680, "output_tokens": 13579}
    return [{
        "type": "message", "role": "assistant", "stop_reason": stop, "stop_sequence": None,
        "content": [TEXT], "usage": usage,
    }]


def target(name):
    return f"http://{name}.invalid", "made-up-key", "made-up-model"


def post(url, **more):
    body = {"type": "error", "error": {"type": "not_found_error", "message": "x"}}
    if url.startswith("http://claude."):
        body = {"type": f"{MARK}-type", "error": {"type": f"{MARK}-error", "message": MARK}}
    return SimpleNamespace(status_code=404, json=lambda: body)


def no_provider(*args, **more):
    raise RuntimeError("no provider is called here")


def pytest_collection_finish(session):
    for module in {item.module for item in session.items}:
        module.exchange = exchange
        module.summary_exchange = summary_exchange
        module.one_call_answer = one_call_answer
        module.raw_exchange = raw_exchange
        module.target = target
        module.httpx2 = SimpleNamespace(post=post)
        module.AnthropicProvider = no_provider
        if SCENARIO == "transport":
            def failed_post(*args, **kwargs):
                raise RuntimeError("sample transport unavailable")

            module.raw_exchange = lambda name: module.raw_message(name, [TEXT])
            module.httpx2 = SimpleNamespace(post=failed_post)
        module.REPORTS = Path(os.environ["MADE_UP_REPORTS"])
"""
# Each failure every scenario must reach, by the message of its assert.
BOTH = [
    "the summary ends its turn, has text and calls no tool",
    "the answer calls one tool at most",
    "the fake returns what the API does not: [\"turn 0: stop_reason is 'end_turn' in the fake",
    "an entry of api-only.txt is not in NOT_MODELLED",
    "both answer with an error",
    "the provider accepts system messages inside messages",
]
REACHED = {
    "names": ["the first answer calls read_file once", "the call's input is the path hello.txt"],
    "counts": ["the first answer counts its input tokens", "the first request's input is within"],
}


def contract_report(
    tmp_path: Path, scenario: str, node: str = ""
) -> subprocess.CompletedProcess[str]:
    """Run the contract command's pytest options with a local plugin and invented answers."""
    workflow = CONTRACT.parents[2] / ".github/workflows/manual-runs.yml"
    (command,) = [
        shlex.split(line) for line in workflow.read_text().splitlines() if "tests/contract" in line
    ]
    assert command[:5] == ["CONTRACT_MODEL=$MODEL", "uv", "run", "--frozen", "pytest"]
    assert command[-1] == "tests/contract"
    assert command[5:-1] in (["-v"], ["-v", "--tb=short"])
    (tmp_path / "made_up_answers.py").write_text(ANSWERS)
    return subprocess.run(  # noqa: S603 - the local interpreter and a synthetic pytest plugin
        [
            sys.executable,
            "-I",
            "-c",
            "import sys, pytest; sys.path.insert(0, sys.argv.pop(1)); "
            "raise SystemExit(pytest.main(sys.argv[1:]))",
            str(tmp_path),
            *command[5:-1],
            "-p",
            "no:cacheprovider",
            "-p",
            "made_up_answers",
            str(CONTRACT) + node,
        ],
        cwd=CONTRACT.parents[2],
        env={
            "CI": "true",
            "HOME": str(tmp_path),
            "MADE_UP_SCENARIO": scenario,
            "MADE_UP_REPORTS": str(tmp_path / "reports"),
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def test_a_contract_transport_failure_omits_answer_arguments(tmp_path: Path) -> None:
    done = contract_report(tmp_path, "transport", "::test_what_only_the_api_returns_is_declared")
    report = done.stdout + done.stderr
    assert done.returncode == 1
    assert "1 error" in report and "RuntimeError: sample transport unavailable" in report
    assert re.search(r"test_messages_contract\.py:[0-9]+:", report)
    assert MARK not in report


@pytest.mark.parametrize("scenario", list(REACHED))
def test_a_failed_contract_assert_prints_no_text_of_the_answer(
    tmp_path: Path, scenario: str
) -> None:
    done = contract_report(tmp_path, scenario)
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "11 failed" in out
    for message in [*REACHED[scenario], *BOTH]:
        assert f"AssertionError: {message}" in out
    assert MARK not in out
    assert [number for number in ("24680", "13579", "987654321") if number in out] == []


def test_every_assert_of_the_contract_test_says_what_it_checks() -> None:
    """Without rewriting, an assert prints only its message."""
    tree = ast.parse(CONTRACT.read_text(encoding="utf-8"))
    assert "PYTEST_DONT_REWRITE" in (ast.get_docstring(tree) or "")
    asserts = [node for node in ast.walk(tree) if isinstance(node, ast.Assert)]
    assert len(asserts) > 15
    assert [node.lineno for node in asserts if not fixed_message(node.msg)] == []


# The names an assert's message may print: `found` holds what `differences`
# found, which names the fake's values only.
FAKE_ONLY = {"found"}


def fixed_message(msg: ast.expr | None) -> bool:
    """Whether a message is a string constant, or an f-string of names that hold no answer."""
    if isinstance(msg, ast.Constant):
        return isinstance(msg.value, str)
    if isinstance(msg, ast.JoinedStr):
        return all(
            isinstance(part, ast.Constant)
            or (
                isinstance(part, ast.FormattedValue)
                and isinstance(part.value, ast.Name)
                and part.value.id in FAKE_ONLY
            )
            for part in msg.values
        )
    return False


@pytest.mark.parametrize(
    ("message", "fixed"),
    [
        ('"the call has an id"', True),
        ('f"the fake returns what the API does not: {found}"', True),
        ('f"the call is {calls[0]}"', False),
        ('f"the answer is {first}"', False),
        ("str(first.content)", False),
        ('"the answer: " + first.stop_reason', False),
        ("None", False),
    ],
)
def test_a_message_that_can_hold_an_answer_is_refused(message: str, fixed: bool) -> None:
    node = ast.parse(f"assert ok, {message}").body[0]
    assert isinstance(node, ast.Assert)
    assert fixed_message(node.msg) is fixed
