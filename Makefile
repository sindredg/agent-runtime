.PHONY: all up up-claude down clean logs test integration escape chaos lab kills kills-claude
.PHONY: switched-off switched-off-rehearsal notify-timing long-up long long-job long-job-claude
.PHONY: claude-code-check claude-code-check-claude claude-code-kills skills-load
.PHONY: claude-code-delivery claude-code-delivery-claude
.PHONY: claude-code-delivery-spec
.PHONY: claude-code-alone claude-code-alone-claude
.PHONY: chaos-cut claude-code-cut
.PHONY: backup restore

# The group that owns the Docker socket. The worker joins it to start a
# container for each sandboxed tool call. Every compose command needs it.
export DOCKER_GID ?= $(shell stat -c %g /var/run/docker.sock)

# The model of `make kills-claude`, as raw text: $(value ...) keeps make from
# expanding a $(shell ...) in it, and override applies that to a value from
# the command line too. ifdef does not expand it either.
ifdef KILLS_MODEL
override export KILLS_MODEL := $(value KILLS_MODEL)
endif
# The same for the model of `make long-job-claude`.
ifdef LONG_JOB_MODEL
override export LONG_JOB_MODEL := $(value LONG_JOB_MODEL)
endif
# And for the model of `make switched-off`.
ifdef SWITCHED_OFF_MODEL
override export SWITCHED_OFF_MODEL := $(value SWITCHED_OFF_MODEL)
endif
# The coding suites pass the model to their Claude API checks this way.
ifdef CLAUDE_CODE_CHECK_MODEL
override export CLAUDE_CODE_CHECK_MODEL := $(value CLAUDE_CODE_CHECK_MODEL)
endif
# The task of both delivery targets, the same way.
ifdef CLAUDE_CODE_DELIVERY_TASK
override export CLAUDE_CODE_DELIVERY_TASK := $(value CLAUDE_CODE_DELIVERY_TASK)
endif
# And the list of both targets without the runtime.
ifdef CLAUDE_CODE_ALONE_TWINS
override export CLAUDE_CODE_ALONE_TWINS := $(value CLAUDE_CODE_ALONE_TWINS)
endif
# The keyed check refuses even an empty test worker image override.
ifdef CLAUDE_CODE_WORKER_IMAGE
override export CLAUDE_CODE_WORKER_IMAGE := $(value CLAUDE_CODE_WORKER_IMAGE)
endif
# And for the database, the file and the folder of `make backup` and `make restore`.
ifdef DATABASE
override export DATABASE := $(value DATABASE)
endif
ifdef BACKUP
override export BACKUP := $(value BACKUP)
endif
ifdef BACKUP_DIR
override export BACKUP_DIR := $(value BACKUP_DIR)
endif

# The default target runs the unit tests.
all: test

# Build the images, start every service, and wait until all are healthy.
# The workers are always on the fake provider.
up:
	docker compose up --build --wait

# The same stack with the workers on the Claude API. Every job costs money.
# Needs CLAUDE_API_KEY in .env; CLAUDE_MODEL picks the model. The test suites
# refuse to run against it, all but the kill runs of `make kills-claude`.
# `make up` puts the workers back on the fake. The first line refuses while
# the kept database holds a job that is not final: a worker with the key
# would take it. It counts without the key; `make clean` deletes such jobs.
# The last line prints the provider and model the worker got, not the key.
up-claude:
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen python scripts/switched_off.py unfinished
	docker compose -f docker-compose.yml -f compose/docker-compose.claude.yml up --build --wait
	docker compose exec -T worker printenv ANTHROPIC_BASE_URL MODEL

# The stack for a job longer than the context window: two workers, no
# sandbox, the fake provider with the scenarios of LONG_SCENARIO_DIR (unset,
# the packaged ones), and issue numbers from 100000. SUMMARY_TRIGGER comes
# from the shell; unset, no job summarises. Starts the stack and runs
# nothing. `make up` puts the normal stack back.
long-up:
	docker compose -f docker-compose.yml -f compose/docker-compose.long.yml up --build --wait

# The long-job suite on that stack: one job longer than the context window,
# run with nobody interrupting it and again with workers stopped and killed,
# each compared request by request with the fake provider's log. The tests
# set the trigger, the scenarios and the failpoints themselves, whatever the
# shell holds. Keeps the database: a job left unfinished by an earlier
# session stops it, and `make clean` removes it. Results and worker logs in
# .long/. `make up` afterwards brings the normal stack back.
# LONG_TESTS, names of tests in tests/long/test_long_job.py, runs only those;
# CI splits the suite over runners with it. Unset, the whole suite runs.
LONG_SELECTED = $(if $(LONG_TESTS),$(addprefix tests/long/test_long_job.py::,$(LONG_TESTS)),tests/long)
long: long-up
	uv run --frozen pytest -v -s $(LONG_SELECTED)

# The long-job harness on the same stack and the fake provider: the job of
# the committed public seed's access review (36 files), with the fake
# playing a reviewer that reads every file and opens an issue for each
# violation. A worker stops at the first summary and the harness kills the
# job's worker twice more; the job is then graded as a job on a real model
# is. The harness sets the trigger, the scenario and the failpoint itself.
# Prints counts only, and short tracebacks. Records and worker logs in
# .long-job/. `make up` afterwards brings the normal stack back.
long-job: long-up
	LONG_JOB_PROVIDER=fake LONG_JOB_MODE=must-fail LONG_JOB_PHASE=control \
		uv run --frozen pytest -v --tb=short tests/long_job

# The harness on the Claude API: the long stack with compose/docker-compose.claude.yml
# on top, the model named here, the seed of LONG_JOB_SEED and the mode of
# LONG_JOB_MODE, counts or graded: `make long-job-claude LONG_JOB_MODEL=claude-haiku-5-5`.
# Both modes run that model only. Mode must-fail runs only as the list's
# entry, through `make switched-off`, and also on claude-sonnet-5-5.
# Every job costs money. Needs CLAUDE_API_KEY in the environment: the workers
# get it through the overlay, and mode graded counts the job's text with it.
# The first line asks scripts/long_job_keyed.py for the run's refusals, the
# model's among them, before any stack starts. LONG_JOB_MODEL reaches it and
# the harness through the environment, never pasted into a shell line. After
# the checks of the model and the mode, the count of `make up-claude`, on the
# line of the stack's start: checkmake allows a recipe five lines.
# Recorded runs start from the Manual runs workflow. `make up` afterwards
# brings the normal stack back.
long-job-claude:
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY LONG_JOB_PROVIDER=claude uv run --frozen python scripts/long_job_keyed.py check
	@case "$$LONG_JOB_MODEL" in claude-haiku-5-5) ;; *) echo "Name the model: make long-job-claude LONG_JOB_MODEL=claude-haiku-5-5" >&2; exit 1;; esac
	@case "$$LONG_JOB_MODE" in must-fail) echo "Mode must-fail runs as the list's entry: make switched-off SWITCHED_OFF=long-notices-dropped" >&2; exit 1;; esac
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen python scripts/switched_off.py unfinished && env -u LONG_JOB_SEED docker compose -f docker-compose.yml -f compose/docker-compose.long.yml -f compose/docker-compose.claude.yml up --build --wait
	LONG_JOB_PROVIDER=claude LONG_JOB_PHASE=control uv run --frozen pytest -v --tb=short --show-capture=no tests/long_job

# Stop the services and keep the database volume.
down:
	docker compose down

# Stop the services and delete the database volume, and the lab's Gitea data.
clean:
	docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml down --volumes --remove-orphans

# Back up the database DATABASE (default runtime) of the running postgres
# service into BACKUP_DIR (default backups/), through its container
# (docs/guides/backup.md). The file holds every job's spec and steps: keep it as
# safe as the database.
backup:
	uv run --frozen python scripts/backup.py backup

# Restore the backup BACKUP into the database DATABASE (default runtime) of
# the running postgres service. Refuses a database that is not empty or has
# another session (docs/guides/backup.md#restore), and then changes nothing.
# Starts, stops and drops nothing.
restore:
	uv run --frozen python scripts/backup.py restore

logs:
	docker compose logs --follow

test:
	uv run --frozen pytest tests/unit

# Needs the stack from `make up`: the tests use its Postgres server.
integration:
	uv run --frozen pytest tests/integration

# Tries to get out of the sandbox: the network, the host's files, another
# job's workspace, the Docker socket, privileges, processes and memory. Builds
# the sandbox image first; needs no stack. ESCAPE_DOCKER_DEFAULTS=1 runs the
# same attempts with Docker's default container settings, which must fail.
escape:
	docker compose build sandbox-image guard-image
	uv run --frozen pytest -v -s tests/escape

# Kills, pauses and crashes workers on purpose and checks what is left.
# Starts the stack with three workers and a short lease first. CHAOS_RUNS
# sets the number of runs with a random kill time (default 20), CHAOS_SEED the times.
# The tests that cut the database (marker `cut`) are left to `make chaos-cut`.
# `make up` afterwards brings the normal stack back.
chaos:
	mkdir -p .chaos
	chmod 777 .chaos
	docker compose -f docker-compose.yml -f compose/docker-compose.chaos.yml up --build --wait
	uv run --frozen pytest -v -s -m "not cut" tests/chaos

# The chaos tests that cut the stack's database for 90 s, or pause a worker
# past its lease, during a model call and a sandboxed command
# (tests/chaos/test_cut.py). The workers get the default lease and a
# sandbox timeout above the cut. CUT_TESTS picks tests by name (pytest -k).
# Each run stops every job on the stack for the cut. `make up` afterwards
# brings the normal stack back.
CUT_SELECT = $(if $(CUT_TESTS),-k '$(CUT_TESTS)')

chaos-cut:
	mkdir -p .chaos
	chmod 777 .chaos
	docker compose -f docker-compose.yml -f compose/docker-compose.chaos.yml up --build --wait
	uv run --frozen pytest -v -s -m cut tests/chaos $(CUT_SELECT)

# The notification's timed run: 50 questions on the stack of `make up`, no kill, each
# first delivery within 5 s of its park. Records in .notify-timing/.
# Recorded runs start from the Manual runs workflow (ADR 0020).
notify-timing: up
	uv run --frozen pytest -v -s tests/notify_timing

# One switched-off run from scripts/switched_off.py, named by SWITCHED_OFF:
# switches one mechanism off in the checkout, starts the stack, runs the tests
# that guard it, and fails unless each ends as the list says (ADR 0021).
# At the end it puts the checkout back. A run that started a stack takes it
# down and removes agent-runtime:dev; `make up` brings it back. The entry names its
# provider. One on the Claude API costs money, and starts only with
# SWITCHED_OFF_PROVIDER=claude and CLAUDE_API_KEY in .env or the environment
# (ADR 0022). SWITCHED_OFF_MODEL names its model when the entry runs on more
# than one; unset, it is the entry's own. Recorded runs start from the Manual
# runs workflow.
switched-off:
	uv run --frozen python scripts/switched_off.py run "$$SWITCHED_OFF"

# An entry of the Claude API on the fake provider: every step of the run, no
# key, no cost, and no result. An entry of the kill runs judged by refusals
# passes only if the test passes and the run's one record says that no job
# sent a rebuilt thinking block; one judged by duplicates only if every job
# shows two issues for one call. The entry of the long-job harness runs its
# control job only, with no edit and no seed, and passes only if the control passes.
switched-off-rehearsal:
	uv run --frozen python scripts/switched_off.py rehearse "$$SWITCHED_OFF"

# The lab demo: create_issue against Gitea in a container, and a worker that
# stops itself in the middle of the call; then push and open_pull_request.
# Sets Gitea up (users, repository, a token that writes issues and the
# repository), then runs the four cases. Fake provider.
# At the end Gitea stops, its data kept, and the normal stack is back.
lab:
	docker compose -f docker-compose.yml -f compose/docker-compose.lab.yml build
	uv run --frozen pytest -v -s tests/lab

# Kill runs that are judged without a reference run: workers killed at
# random times and stopped inside the call that opens an issue. Three
# workers, a 6 s lease, the fake provider. KILLS_RUNS sets the number of
# random kills (default 20), KILLS_SEED the times. KILLS_TESTS picks tests
# by name (pytest -k), for a must-fail run. Records in .kills/.
# `make up` afterwards brings the normal stack back.
KILLS_SELECT = $(if $(KILLS_TESTS),-k '$(KILLS_TESTS)')

kills:
	docker compose -f docker-compose.yml -f compose/docker-compose.kills.yml up --build --wait
	uv run --frozen pytest -x -v -s tests/kills $(KILLS_SELECT)

# The same runs with the workers on the Claude API. Every job costs money:
# 33 jobs of at most 50,000 tokens each. Needs CLAUDE_API_KEY in .env or the
# environment, and the model named here: `make kills-claude
# KILLS_MODEL=claude-haiku-5-5`. Recorded runs start from the Manual runs
# workflow (ADR 0020). Stops after the first test that fails. `make up` puts the
# workers back on the fake.
# KILLS_MODEL reaches the recipe through the environment, never pasted into a
# shell line, and the whole string must be a model id: no newline, no other
# character. It is taken as raw text where it is defined, below. After the
# checks of the model, the count of `make up-claude`.
kills-claude:
	@case "$$KILLS_MODEL" in claude-?*) ;; *) echo "Name the model: make kills-claude KILLS_MODEL=claude-haiku-5-5" >&2; exit 1;; esac
	@case "$$KILLS_MODEL" in *[!a-z0-9.-]*) echo "Not a model id: lower-case letters, digits, dots and hyphens only" >&2; exit 1;; esac
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen python scripts/switched_off.py unfinished
	docker compose -f docker-compose.yml -f compose/docker-compose.kills.yml -f compose/docker-compose.claude.yml up --build --wait
	KILLS_PROVIDER=claude uv run --frozen pytest -x -v -s tests/kills $(KILLS_SELECT)

# Fill the Docker volume SKILLS_VOLUME with the skill folders of SKILLS_DIR
# (docs/claude-code/skills.md), replacing what it held. Run it with no claude_code job
# running. A first container only looks: the load goes on when the volume is
# empty, holds the marker an earlier load wrote, or holds nothing but skill
# folders with a SKILL.md (a load from before the marker). Anything else,
# such as another service's volume, is refused. Then one container of the
# app image, as root with only the capabilities
# a copy needs, no network and a read-only root; the source is bound
# read-only. `cp -a` copies a link as a link: the worker refuses it later.
# The folders end owned by root, not writable by others, without setuid or
# setgid. A volume name or folder that would change the mounts or the command
# is refused first: SKILLS_UNSAFE finds a comma, a quote, `$` or a backtick.
comma := ,
SKILLS_UNSAFE = $(findstring $(comma),$1)$(findstring ",$1)$(findstring ',$1)$(findstring `,$1)$(findstring $$,$1)
SKILLS_DIR ?= skills
SKILLS_IMAGE ?= agent-runtime:dev
SKILLS_LOAD_FLAGS = --rm --user root --cap-drop ALL --cap-add CHOWN --cap-add DAC_OVERRIDE \
  --cap-add FOWNER --security-opt no-new-privileges --network none --read-only \
  --mount type=bind,source="$(abspath $(SKILLS_DIR))",target=/from,readonly \
  --mount type=volume,source="$(SKILLS_VOLUME)",target=/to --entrypoint /bin/sh
# The file at the volume's top that says a load filled it.
SKILLS_MARKER = .skills-load
# The marker goes last: SKILLS_DIR may not hold one of its own.
SKILLS_LOAD_COPY = find /to -mindepth 1 -delete && cp -a /from/. /to/ \
  && chown -R root:root /to && chmod -R a+rX,go-w,ug-s /to && : > /to/$(SKILLS_MARKER)
# The look before it: as nobody, with no capability and the volume read-only.
SKILLS_LOOK_FLAGS = --rm --user 65534:65534 --cap-drop ALL --security-opt no-new-privileges \
  --network none --read-only \
  --mount type=volume,source="$(SKILLS_VOLUME)",target=/to,readonly --entrypoint /bin/sh
# Prints what the folder $$1 holds: marked, other, skills or empty. A link
# is other. A folder it cannot enter or list is unreadable: a folder it may
# enter but not list would look empty.
SKILLS_LOAD_LOOK = cd "$$1" 2>/dev/null && [ -r . ] || { echo unreadable; exit 0; }; \
  m=; s=; o=; \
  for e in * .[!.]* ..?*; do \
    if [ -L "$$e" ]; then o=1; elif [ ! -e "$$e" ]; then continue; \
    elif [ "$$e" = $(SKILLS_MARKER) ] && [ -f "$$e" ]; then m=1; \
    elif [ -d "$$e" ] && [ ! -L "$$e/SKILL.md" ] && [ -f "$$e/SKILL.md" ]; then s=1; \
    else o=1; fi; \
  done; \
  if [ -n "$$m" ]; then echo marked; elif [ -n "$$o" ]; then echo other; \
  elif [ -n "$$s" ]; then echo skills; else echo empty; fi
# What the look found: the load goes on, or stops with the reason.
SKILLS_LOOK_PASSES = case "$$found" in marked|empty|skills) ;; \
  unreadable) echo "The volume $(SKILLS_VOLUME) cannot be read by the look: not emptied. Name the skills volume, or empty this one by hand (docs/claude-code/skills.md)" >&2; exit 1;; \
  *) echo "The volume $(SKILLS_VOLUME) holds more than skill folders, and no $(SKILLS_MARKER) from an earlier load: not emptied. Name the skills volume, or empty this one by hand (docs/claude-code/skills.md)" >&2; exit 1;; esac
skills-load:
	$(if $(call SKILLS_UNSAFE,$(value SKILLS_VOLUME)$(value SKILLS_DIR)),$(error SKILLS_VOLUME and SKILLS_DIR take no comma or quote or $$ or backtick))
	@case '$(SKILLS_VOLUME)' in ''|[!A-Za-z0-9]*|*[!A-Za-z0-9_.-]*) echo "Name the volume: make skills-load SKILLS_VOLUME=<name>, of letters, digits, _ . and -" >&2; exit 1;; esac
	@if [ -e '$(abspath $(SKILLS_DIR))/$(SKILLS_MARKER)' ] || [ -L '$(abspath $(SKILLS_DIR))/$(SKILLS_MARKER)' ]; then echo "SKILLS_DIR holds $(SKILLS_MARKER), the name of the load's own marker: rename or remove it" >&2; exit 1; fi
	found=$$(docker run $(SKILLS_LOOK_FLAGS) $(SKILLS_IMAGE) -c '$(SKILLS_LOAD_LOOK)' look /to) && $(SKILLS_LOOK_PASSES)
	docker run $(SKILLS_LOAD_FLAGS) $(SKILLS_IMAGE) -c '$(SKILLS_LOAD_COPY)'

# One `claude_code` job through a worker of its own and its model proxy, on
# the fake provider (tests/claude_code_keyed): the rehearsal of the keyed
# check below. Prints a line per call, K1 to K3, and what it recorded.
claude-code-check: up
	CLAUDE_CODE_CHECK_PROVIDER=fake uv run --frozen pytest -v -s --tb=short tests/claude_code_keyed

# Checks the task's name. All but `dashboard` give the job the CommonMark specification,
# which is CC-BY-SA 4.0: it is fetched, not committed. A file with the right hash is not
# fetched again.
DELIVERY_SPEC = .claude-code-delivery/commonmark-0.31.2.txt
DELIVERY_SPEC_URL = https://raw.githubusercontent.com/commonmark/commonmark-spec/0.31.2/spec.txt
DELIVERY_SPEC_SHA256 = 257c41ad946f7a1414a499aca402a1aa8fdac3678532266611348c1cf54f4b80
DELIVERY_SPEC_CHECK = echo "$(DELIVERY_SPEC_SHA256)  $(DELIVERY_SPEC)" | sha256sum --check
claude-code-delivery-spec:
	@case "$$CLAUDE_CODE_DELIVERY_TASK" in ""|dashboard) ;; \
	markdown|markdown-kills|markdown-push|markdown-haiku|site|site-kills) $(DELIVERY_SPEC_CHECK) --status 2>/dev/null || { \
	mkdir -p $(dir $(DELIVERY_SPEC)) && env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY curl --fail --silent --show-error \
	--max-time 60 --output $(DELIVERY_SPEC) $(DELIVERY_SPEC_URL) && $(DELIVERY_SPEC_CHECK); };; \
	*) echo "CLAUDE_CODE_DELIVERY_TASK is not a delivery task." >&2; exit 1;; esac

# Build an app, lose its workers and deliver one pull request to Gitea.
# Exercise the count and cleanup on the fake provider too.
claude-code-delivery: claude-code-delivery-spec up
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen --no-env-file python tests/claude_code_project.py check
	@status=0; env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY CLAUDE_CODE_CHECK_PROVIDER=fake uv run --frozen --no-env-file pytest -v -s --tb=short --show-capture=no tests/claude_code_delivery || status=$$?; \
	env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup || { cleanup=$$?; echo 'Coding test cleanup failed' >&2; if [ "$$status" = 0 ]; then exit "$$cleanup"; fi; }; \
	exit "$$status"

# The stack and coding image must be ready before the key reaches this step.
claude-code-delivery-claude:
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen --no-env-file python tests/claude_code_project.py check
	@case "$$CLAUDE_CODE_CHECK_MODEL" in claude-haiku-5-5|claude-sonnet-5-6) ;; *) echo "Name the model of the task: make claude-code-delivery-claude CLAUDE_CODE_CHECK_MODEL=claude-sonnet-5-6 (markdown-haiku: claude-haiku-5-5)" >&2; exit 1;; esac
	@status=0; CLAUDE_CODE_CHECK_PROVIDER=claude uv run --frozen --no-env-file pytest -v -s --tb=short --show-capture=no tests/claude_code_delivery || status=$$?; \
	env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup || { cleanup=$$?; echo 'Coding test cleanup failed' >&2; if [ "$$status" = 0 ]; then exit "$$cleanup"; fi; }; \
	exit "$$status"

# The jobs of the delivery run without the runtime, one after the other, to compare with it
# (tests/claude_code_alone). CLAUDE_CODE_ALONE_TWINS names them, by the delivery's tasks.
claude-code-alone: up
	@$(MAKE) --no-print-directory claude-code-delivery-spec CLAUDE_CODE_DELIVERY_TASK=markdown
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen --no-env-file python tests/claude_code_project.py check
	@status=0; env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY CLAUDE_CODE_CHECK_PROVIDER=fake uv run --frozen --no-env-file pytest -v -s --tb=short --show-capture=no tests/claude_code_alone || status=$$?; \
	env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup || { cleanup=$$?; echo 'Coding test cleanup failed' >&2; if [ "$$status" = 0 ]; then exit "$$cleanup"; fi; }; \
	exit "$$status"

# After the free run, which leaves the stack, the image and the specification ready.
claude-code-alone-claude:
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen --no-env-file python tests/claude_code_project.py check
	@case "$$CLAUDE_CODE_CHECK_MODEL" in claude-haiku-5-5|claude-sonnet-5-6) ;; *) echo "Name the model of the tasks: make claude-code-alone-claude CLAUDE_CODE_CHECK_MODEL=claude-sonnet-5-6 (markdown-haiku: claude-haiku-5-5)" >&2; exit 1;; esac
	@status=0; CLAUDE_CODE_CHECK_PROVIDER=claude uv run --frozen --no-env-file pytest -v -s --tb=short --show-capture=no tests/claude_code_alone || status=$$?; \
	env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup || { cleanup=$$?; echo 'Coding test cleanup failed' >&2; if [ "$$status" = 0 ]; then exit "$$cleanup"; fi; }; \
	exit "$$status"

# Kill runs of `claude_code` jobs on the fake provider and the fake forge
# (tests/claude_code_kills): builds killed at random times and at each
# failpoint, then a worker paused past its lease. Needs the stack from `make
# up`; builds the coding agent's image unless CLAUDE_CODE_TEST_IMAGE is
# there. The counts and the seed come from CLAUDE_CODE_KILLS_RUNS,
# CLAUDE_CODE_KILLS_POINT_RUNS, CLAUDE_CODE_KILLS_STALE_RUNS and
# CLAUDE_CODE_KILLS_SEED (tests/claude_code_kills/settings.py).
claude-code-kills:
	uv run --frozen pytest -v -s -m "not cut" tests/claude_code_kills

# The same job with the stack's database cut for 90 s, paused and stopped
# (tests/claude_code_kills/test_cut.py), on two workers with the default
# lease. Needs the stack from `make up`. Each run stops every job on the
# stack for the cut.
claude-code-cut:
	uv run --frozen pytest -v -s -m cut tests/claude_code_kills

# The same job on the Claude API: `make claude-code-check-claude
# CLAUDE_CODE_CHECK_MODEL=claude-haiku-5-5` (or claude-sonnet-5-5). It costs
# money. The 300,000-token budget estimates input before each call.
# Needs CLAUDE_API_KEY in the environment, the stack of `make up` and the
# coding agent's image built (CLAUDE_CODE_TEST_IMAGE). Host processes and
# the test worker see the key. The unfinished job count runs without it.
# Recorded runs start from the Manual runs workflow, from main.
claude-code-check-claude:
	env -u CLAUDE_API_KEY -u ANTHROPIC_API_KEY uv run --frozen --no-env-file python tests/claude_code_project.py check
	@case "$$CLAUDE_CODE_CHECK_MODEL" in claude-haiku-5-5|claude-sonnet-5-5) ;; *) echo "Name the model: make claude-code-check-claude CLAUDE_CODE_CHECK_MODEL=claude-haiku-5-5 (or claude-sonnet-5-5)" >&2; exit 1;; esac
	@status=0; CLAUDE_CODE_CHECK_PROVIDER=claude uv run --frozen --no-env-file pytest -v -s --tb=short --show-capture=no tests/claude_code_keyed || status=$$?; \
	env -i PATH="$$PATH" HOME="$$HOME" uv run --frozen --no-env-file --offline python tests/claude_code_project.py cleanup || { cleanup=$$?; echo 'Coding test cleanup failed' >&2; if [ "$$status" = 0 ]; then exit "$$cleanup"; fi; }; \
	exit "$$status"
