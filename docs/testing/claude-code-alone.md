# The run without the runtime

The same jobs as in [the delivery run](claude-code-delivery.md), with the coding agent started by a small
restart script instead of the runtime. Beside the delivery run it shows what the runtime adds and what it costs: [Results](../results/without-the-runtime.md).

![The same job under the same kill. With the runtime, worker 1 is killed and worker 2 resumes the session once the lease is up. Without it, the coding agent's container is killed, and a script resumes the session without waiting for a lease. Only the runtime can find a push again after a restart, by the operation ID it saved.](../diagrams/claude-code-alone.svg)

[Testing](README.md) · [Full-size diagram](../diagrams/claude-code-alone.svg) · [The delivery run](claude-code-delivery.md)

One job without the runtime is called a twin here. Each twin is a [task](claude-code-delivery.md#tasks) of the delivery run.

## The same on both sides

- The job's text, its files and its model. The harness reads them from the same files.
- The coding agent's image, user, CPU and memory limits and seccomp profile, and its command line and environment except for the
  time limit and the address and token of its model endpoint. The worker's own code builds them.
- The skills by name, and the script that calls `push` and `open_pull_request`.
- The moment of each kill: the task's file and the session file are on disk, the task's number of whole answers came since the
  last start, a model call is in flight and no forge tool was called. In `markdown-push`: the push took effect and the agent
  has no answer yet.
- The text that a resumed session gets.
- Gitea, how its result is read, and how the cost is counted.

## What is different

| | The delivery run | Without the runtime |
|---|---|---|
| After a kill | Another worker takes the job over once the lease is up | The script starts a new container on the same machine. It waits for no lease |
| What is killed | The worker, which in `markdown-push` ends itself. The agent's container goes at the takeover | The agent's container |
| `push` and `open_pull_request` | Recorded before they run. A repeat returns a stored success; without one, Gitea is asked first | Run once for each call. A repeat is a new call |
| What the resumed agent reads of the push in `markdown-push` | Its call failed: the connection closed without an answer | A note of the coding agent itself: the call was interrupted, check whether it took effect |
| Token budget and deadline | The job's own | None. The harness has a longest wait |
| The skill `runtime-tools` | As in the repository | The same commands, without what only the runtime does |
| A model's answer | Held back until it is whole | Passed on as it comes, one piece late. A tool can run before the answer is whole |

- The restart script starts a new container only if the last one was killed. It resumes the session if there is one, in the same workspace.
- One that ran out of memory counts as killed too, where the runtime fails the job. An extra restart shows in `starts`: an entry with
  exit code 137 whose number is not in `kills`.
- It does not wait for a lease. That is an advantage of the script: it saves time after each kill.
- Here a kill also waits for a call that began after the task's file was last written. The delivery run needs no such check: its
  worker holds an answer back, so no call in flight has written anything.
- Before each new start the harness reads its evidence, which a script does not. That takes some seconds, and `seconds` holds them.
  The times of each start show how many.
- The gateway holds the API key and the forge's token, as the worker does, so the agent has neither. It is there to
  measure: it counts calls and usage. It keeps no result of a forge call, so a repeated one is sent again.
- It checks the body of each model call as the worker does, and refuses one for another model: the cost stop has no price for it.
  A refusal by the provider reaches the agent as it does from the worker.
- It also holds the hard cost stop. A call that could cost as much as is left for all twins, or more, is not sent, and ends the list.
- `push` and `open_pull_request` are the runtime's own tools. After an unclear answer of Gitea they still look there once,
  and commits and pull requests keep their marker line.

## Run it

| Where | Command | Cost |
|---|---|---|
| This machine | `make claude-code-alone` | None: the fake provider |
| Manual runs workflow | Suite `claude-code-alone`, provider `claude`, model `claude-sonnet-5-6`, from `main` | The listed twins on the Claude API |

`CLAUDE_CODE_ALONE_TWINS`, or `alone_twins` in the workflow, lists the tasks. All need the same model. The default is
`dashboard dashboard dashboard markdown markdown-push`. They run one after the other. A twin that fails stops the next only if [the list has ended](#what-is-recorded).
[The image](claude-code-delivery.md#run-it) is the delivery run's.

On the Claude API each twin waits 7 minutes once an earlier one has cost something, as far as the list's time allows. The provider
keeps a prompt in its cache for 5 minutes, and the first call of each recorded delivery run read nothing from it. The first of a
twin's `calls` shows whether that holds there too.

With the provider `claude`, the workflow runs the whole list on the fake provider first. If a twin fails there, no step gets the key.

## What is recorded

Each twin has a folder in `.claude-code-alone/<provider>/`. Its `checked/` part leaves the runner under the
[delivery run's rules](claude-code-delivery.md#what-leaves-the-runner): the record, the delivered files and the sealed raw files.

| In `record.json` | Meaning |
|---|---|
| `finished`, `ended` | Whether the agent ended with success, and what ended the twin |
| `starts`, `seconds` | Every start with its exit code and its times, and the time from the first start to the last end |
| `kills` | What was there at each kill: answers, a call in flight, sizes of the files, forge calls, branches |
| `calls`, `tokens`, `cost` | Usage by whole answers. `uncertain_calls` are counted apart |
| `operations`, `commits`, `forge` | Each call of a forge tool, then what Gitea holds. The delivery run's record holds a repeated call once, so compare only those with `ok` |
| `names_pull_request` | Whether the last answer names the pull request. Also false if there is not exactly one |

A call that a kill cut has no usage. It counts as uncertain, at the most it can cost, and not in `tokens`.

`seconds` ends when the agent's last container does. The delivery run's `end.seconds` begins with the job's creation and ends with
its last step, so a difference in time needs the same two moments on both sides.

There is no pass line for how a job went. A twin fails only when its measurement is not valid:

- The kills are too few, or one hit at another moment.
- A part of the record is missing, or a step of the harness failed.
- The scan found the key or the forge's token in a file. Then only the record and the hashes leave.
- The list's time or cost stop ended it. A twin that ended by itself stays valid if its last answer reached the cost stop: the
  list then ends, and `cost.stopped` is true. The [delivery run's cost stops](claude-code-delivery.md#cost) count for all twins together.
- An earlier agent may still have run uncounted.

## What it cannot show

- How often something happens. A few runs show a difference, not a rate.
- That Git would push twice. A real `git push` of an unchanged commit does nothing the second time. The tool makes a new
  commit for each push and refuses a branch that exists. A second branch shows what the agent does when it cannot know.
- What an agent with access to Git would do. It could look for its branch first. Here it has the two tools only.
- What happens when the machine is lost. The script needs the same machine and the same workspace.
- The worth of a token budget, a deadline or a stored history. The twins have none, and no run here needs one.
- Whether the app is correct. That is judged apart, on the delivered commit, as for the delivery run.
- On the fake provider, how the agent decides. The scenario fixes each answer, so a free run checks the harness only.
