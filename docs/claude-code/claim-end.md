# When a claim ends

A worker runs a `claude_code` job under a claim, and the claim can end while calls of the job's container are under way.
This page says what becomes of them, for [model calls](model-proxy.md) and [runtime tool calls](runtime-tools.md).

![A call waits, its step gets its turn in the step log, then the provider is called or the tool starts. The claim is asked on each way. Any end stops the call there, except on the way to the tool: only a halt or a lost lease does.](../diagrams/claim-end.svg)

[Full-size diagram](../diagrams/claim-end.svg)

## The six ends

| End | When |
|---|---|
| Lost | The lease ran out, or the database refused a write under it |
| Halted | The job's deadline, or a cancel |
| Stopped | The worker stops |
| Budget | A model call did not fit in what is left of the token budget |
| Failed | A call's step could not be written, a call was the 100th counted refusal, or the proxy itself failed |
| Container gone | The coding agent ended, or the removal of its container did, even a failed one |

After any of them no call starts. [The refusal](model-proxy.md#refusals) differs by the end.

## A call under way

| Where the call is | Lost, halted | Stopped | Budget, failed, container gone |
|---|---|---|---|
| It waits: for its body, the body's check, room in the budget, or the end and the check of an [interrupted run](runtime-tools.md#the-same-call-again) | Refused at once | Refused at once | Refused at once. The budget alone: see below. |
| Its `model_request` or `tool_intent` waits for its turn | Not written | Not written | Not written |
| That step's turn has come | No provider call, no tool | No provider call. The tool runs. | No provider call. The tool runs. |
| At the provider | Cut | Cut | Up to 10 s more, then cut |
| In the tool | Given up | Up to 10 s more, then given up | Up to 10 s more, then given up |

- The 10 s start once the removals of the container and its [guard](claude-code-jobs.md#the-network) have ended, even failed
  ones, and hold for all that is left of the call. An answer or a result that comes before they are over is recorded as usual.
- The proxy's own watch can fail: for a halt, a stop or a lost lease while a call is at the provider, for a halt or a lost
  lease while it is in the tool. The claim then ends as failed, and this one call is cut or given up at once: nothing would
  end it in time any more.
- A step whose turn has come is not cut, also not while it waits for the database: it is written, unless the lease is lost.
  A `model_request` with no provider call after it is recorded as `not_sent`, at 0 tokens. Without that record, as after a
  lost lease, the next claim counts its reservation.
- A model call cut at the provider is recorded at its reservation, but not after a lost lease. An answer or a result that
  is complete at the moment the lease is lost is still sent, and so is a record that waits for its turn by then. The
  database takes each only while the job runs under this claim.
- The tool runs so that the next claim finds a result. If its intent alone takes the 10 s, no tool runs, and the next claim
  asks [the tool's check](runtime-tools.md#the-same-call-again).
- A tool that is given up runs on in its thread and can still finish its change outside. Its result is dropped, and the next
  claim asks the check.
- A check of a body that already runs ends in its own process. A model call keeps its slot until then.
  A tool's check, the digest of a request and the reading of an answer end in their threads, and are dropped.
- A repeat of a tool call in flight waits for that call and gets its result. After an error or no result it goes on as
  [the same call again](runtime-tools.md#the-same-call-again).
- The budget alone cuts no wait until the container is gone. What the wait brings is refused, and a tool's check that has
  not begun is not asked. Up to five such model calls are still checked, for [the log](model-proxy.md#refusals).
