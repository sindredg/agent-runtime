"""What a delivery run records: named fields only, no text a model wrote.

The run writes `record.json` in this shape, and `verdicts.py` judges the run
from it alone. So a judgment can be read, tested and repeated without the
stack. A section is missing when the run ended before it: that fails its line.
Paths of delivered files are recorded only when they are among the expected
ones. Everything else a model wrote is a count, a length or a hash.

`tests` and `skills.used` come from `watch.activity`, which rests on a session
file that the job itself can write.
"""

from typing import NotRequired, TypedDict


class Run(TypedDict):
    provider: str
    task: str  # its name in `settings.TASKS`
    commit: str  # the harness's own, 40 hex digits
    model: str
    image: str  # the coding agent's image id
    workers: int
    started_at: str  # ISO 8601, UTC


class Preflight(TypedDict):  # asked in each worker with its own settings, before the submission
    workers_match: bool  # image, kinds, provider, forge and denied networks
    forge_user: list[int]  # statuses: the bot's own user
    forge_base: list[bool]  # `main` is the run's base commit
    model: list[int]  # statuses: the model's own page at the provider
    # Statuses: the tokens of a small request in the coding agent's shape, with
    # its feature names. Free, and the provider generates nothing.
    count_tokens: list[int]
    # What an answer got wrong in any worker, also one with status 200: `login`,
    # `base commit`, `model` or `token count`. Never the value.
    wrong: list[str]


class Submission(TypedDict):
    posts: int  # POST /jobs requests sent
    status: int | None  # the answer's, None without one
    jobs: int  # jobs in the run's own new database
    job_id: str | None
    as_sent: bool  # kind, spec and both limits, read back, equal the bytes sent
    created_at: str | None  # both as the API answered them
    deadline: str | None
    job_file_sha256: str
    sample_sha256: str  # of the task's given file, `sample.tsv` or `spec.txt`


class Start(TypedDict):  # one `container_started` step
    seq: int
    epoch: int
    owner: str  # the hostname of the worker that held the lease while this start ran
    session: str
    resume: bool
    skills: dict[str, str]


class Call(TypedDict):  # one `model_request` step and its answer
    seq: int
    epoch: int
    number: int  # `request`
    input_bound: int
    max_tokens: int
    max_tokens_asked: int
    reserved: int
    tokens_used: int
    answered: bool  # something was stored for it: an answer, a refusal or a cut
    status: int | None  # None: not sent, no answer, or it ended before its status
    stop_reason: str | None
    error_type: str | None
    tokens: int  # as stored: 0 for a refusal, the full reservation for a cut answer
    cut: bool  # it broke off, so what the provider counted is not known
    withheld: bool  # a broken answer, which the coding agent never got
    usage: dict[str, int]  # the four counts and the iterations' total, as far as stored
    tools: list[str]  # the tools the answer calls, by name


class Kill(TypedDict):  # written before the kill is sent
    count: int  # 1 once the holder no longer ran, 0 until then
    epoch: int  # the killed claim: the first can come after some that sent no model request
    answered_seq: int  # the answer whose tools had run
    request_seq: int  # the later request that carries their results
    report_bytes: int  # the task's built file and the session file when the condition held
    session_bytes: int
    # Seconds from the worker's end, by Docker, to its lease's end, as last read before the
    # kill. Above 0 the worker still held the job. Missing if Docker did not say when it ended.
    lease_left: NotRequired[float]
    # From the first read after the kill. Missing without one, which fails the line.
    in_flight: NotRequired[bool]  # that request had no stored answer
    intents: NotRequired[int]  # `tool_intent` steps of the killed epoch
    limits_kept: NotRequired[bool]  # budget and deadline equal those of the submission


class Stop(TypedDict):  # claim 1 at the task's stop point, which works on no later claim
    intents: int  # `tool_intent` steps of the task's stop tool, in any claim
    results: int  # results to them that claim 1 stored
    exit_code: int | None  # its worker's, by Docker. 0 while it runs, None if it is not there


class Thinking(TypedDict):  # one takeover, on the fake provider, which logs each request
    before: int  # thinking blocks in the lost worker's last request
    kept: int  # how many of them the next worker's first request begins with, unchanged
    refused: int  # requests of both that were refused, for a thinking block or anything else


class Operation(TypedDict):  # one operation id: all its `tool_intent` steps and results
    seq: int  # of its first intent
    epoch: int
    name: str
    operation_id: str
    results: int
    ok: bool  # exactly one result is not an error


class End(TypedDict):
    status: str
    takeovers: int
    before_deadline: bool  # its last step was stored before the first deadline
    limits_kept: bool  # budget and deadline equal those of the submission
    tokens_used: int
    token_budget: int
    exit_code: int | None
    is_error: bool | None
    oom_killed: bool | None
    seconds: float  # from the submission to its last step
    containers_left: int  # GONE_SECONDS after the end, or later if that count failed


class Tests(TypedDict):  # `perl test.pl` in the workspace, as a command of its own
    runs: int
    passed: int
    # The last change before the push, by Write or Edit, of a `.pl` file that a push sends.
    # A test that did not pass counts as one. A change by any shell command (`sed -i`,
    # a heredoc, `cp`) after the last test is not seen.
    passed_after_last_change: bool
    passed_before_push: bool  # the first push that succeeded


class Skills(TypedDict):
    repository: dict[str, str]  # the hash of each named skill in this checkout
    used: list[str]  # named skills that the Skill tool opened without an error


class Answer(TypedDict):  # as the runtime stores it: cut to 1,000 characters
    characters: int
    names_pull_request: bool


class ForgeRead(TypedDict):  # read by the admin and by git, not through the runtime
    repository: str
    base_sha: str
    main_sha: str  # after the run
    branches: int
    tags: int
    head_sha: str | None
    branch_fits: bool  # app/<name>-<6 letters or digits>
    commits: int  # on the new branch, the base included
    parents: list[str]  # of the new commit
    author_is_bot: bool
    commit_operation: str | None  # the marker on the message's last line
    pulls: int  # in any state
    pull_number: int | None
    pull_open: bool
    pull_into_main: bool
    pull_by_bot: bool
    pull_head_sha: str | None
    pull_operation: str | None  # the marker on the body's last line
    issues: int


class File(TypedDict):
    path: str
    mode: str
    size: int
    sha256: str


class Delivery(TypedDict):
    files: list[File]  # the expected ones that are there
    other_files: int
    sample_as_submitted: bool  # the task's given file
    bundle_sha256: str
    diff_sha256: str


class Key(TypedDict):
    holders_before: int  # containers whose settings hold the key, before the submission
    holders_after: int
    hits: int  # places the scan found the key or the forge token


class Cost(TypedDict):
    usd_per_million: dict[str, float]
    reported_usd: float  # the stored usage of whole answers
    uncertain_usd: float  # calls without an answer or with a cut one, at their full reservation
    stopped: bool  # the run cancelled the job at COST_STOP_USD or COST_STOP_TOTAL_USD


class Record(TypedDict):
    format: int
    run: Run
    preflight: NotRequired[Preflight]
    submission: NotRequired[Submission]
    starts: NotRequired[list[Start]]  # all of them: those before the first kill are not judged
    calls: NotRequired[list[Call]]
    kills: list[Kill]  # in order, empty without one
    stop: NotRequired[Stop]  # only for a task with a stop point
    thinking: NotRequired[list[Thinking]]  # one for each takeover
    operations: NotRequired[list[Operation]]
    end: NotRequired[End]
    tests: NotRequired[Tests]
    skills: NotRequired[Skills]
    answer: NotRequired[Answer]
    forge: NotRequired[ForgeRead]
    delivery: NotRequired[Delivery]
    key: NotRequired[Key]
    cost: NotRequired[Cost]
    # Where the run failed, if it did: a fixed label and an exception's type name.
    errors: list[tuple[str, str]]
    # Single looks that raised, by the exception's type name. Another look followed.
    failed_looks: dict[str, int]
