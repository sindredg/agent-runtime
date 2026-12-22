"""Free checks from inside each worker. Only fixed fields leave the worker."""

import json

from claude_code_workers import IMAGE, Workers, docker_cli
from lab.conftest import BOT
from runtime.worker.model_proxy import FORWARDED_BETAS

from . import settings
from .forge import Forge
from .record import Preflight

QUESTIONS = """
import json, sys
from os import environ as env
import httpx2

def ask(method, url, **more):
    try:
        return client.request(method, url, **more)
    except httpx2.HTTPError as error:
        return httpx2.Response(599, text=type(error).__name__)

bot, model, betas = sys.argv[1:]
with httpx2.Client(timeout=15, trust_env=False) as client:
    forge = env["FORGE_URL"] + "/api/v1"
    auth = {"Authorization": "token " + env["FORGE_TOKEN"]}
    user = ask("GET", forge + "/user", headers=auth)
    base = ask("GET", forge + "/repos/" + env["FORGE_REPO"] + "/branches/main", headers=auth)
    api = env["ANTHROPIC_BASE_URL"] + "/v1"
    headers = {"x-api-key": env["ANTHROPIC_API_KEY"], "anthropic-version": "2023-06-01"}
    page = ask("GET", api + "/models/" + model, headers=headers)
    messages = [
        {"role": "user", "content": "Hello"},
        {"role": "system", "content": [], "output_config": {"effort": "medium"}},
    ]
    count = ask("POST", api + "/messages/count_tokens",
                headers={**headers, "anthropic-beta": betas},
                json={"model": model, "messages": messages})
    print(json.dumps({
        "refusals": [r.text[:2000] for r in (user, base, page, count) if r.status_code != 200],
        "user": user.status_code,
        "bot": user.status_code == 200 and user.json()["login"] == bot,
        "base": base.json()["commit"]["id"] if base.status_code == 200 else None,
        "page": page.status_code,
        "model": page.status_code == 200 and page.json()["id"] == model,
        "count": count.status_code,
        "tokens": count.status_code == 200 and count.json()["input_tokens"] > 0,
    }))
"""


def holders(workers: Workers) -> int:
    """Count even stopped holders. Two only counts if both are these test workers."""
    ids = docker_cli("ps", "--all", "--quiet", "--no-trunc").split()
    containers = json.loads(docker_cli("inspect", *ids))
    key = workers.env["CLAUDE_API_KEY"]
    names = {
        item["Name"].lstrip("/")
        for item in containers
        if any(key in entry for entry in item["Config"]["Env"] or [])
    }
    if names != set(workers.names(include_exited=True)):
        raise ValueError("Unexpected key holders.")
    return len(names)


def check(workers: Workers, repository: Forge, refusals: list[str]) -> Preflight:
    """Ask in each worker. `refusals` gets the texts of refused answers, for the sealed files."""
    names = workers.names()
    containers = json.loads(docker_cli("inspect", *names))
    expected = {
        "CLAUDE_CODE_IMAGE": IMAGE,
        "WORKER_KINDS": "claude_code",
        "ANTHROPIC_BASE_URL": workers.provider_url,
        "ANTHROPIC_API_KEY": workers.env["CLAUDE_API_KEY"],
        "SANDBOX_DENY_NETWORKS": "agent-runtime_default,agent-runtime_lab,agent-runtime_models",
        "LEASE_SECONDS": str(settings.LEASE_SECONDS),
        "HEARTBEAT_SECONDS": str(settings.HEARTBEAT_SECONDS),
        "TRACKER_URL": "",
        **{k.removeprefix("DELIVERY_"): v for k, v in repository.settings().items()},
    }
    match = (
        len(names) == len(containers) == settings.WORKERS
        and len({c["Image"] for c in containers}) == 1
    )
    for container in containers:
        env = dict(item.split("=", 1) for item in container["Config"]["Env"])
        match &= expected.items() <= env.items()
    result = Preflight(
        workers_match=match, forge_user=[], forge_base=[], model=[], count_tokens=[], wrong=[]
    )
    if match:
        for name in names:
            data = json.loads(
                docker_cli(
                    "exec",
                    name,
                    "python",
                    "-c",
                    QUESTIONS,
                    BOT,
                    settings.MODEL,
                    ",".join(sorted(FORWARDED_BETAS)),
                )
            )
            right = {
                "login": data["bot"],
                "base commit": data["base"] == repository.base_sha,
                "model": data["model"],
                "token count": data["tokens"],
            }
            refusals += data["refusals"]
            result["forge_user"].append(data["user"])
            result["forge_base"].append(right["base commit"])
            result["model"].append(data["page"])
            result["count_tokens"].append(data["count"])
            result["wrong"] += [k for k in right if not right[k] and k not in result["wrong"]]
    return result


def ready(result: Preflight | None) -> bool:
    return result == Preflight(
        workers_match=True,
        forge_user=[200] * settings.WORKERS,
        forge_base=[True] * settings.WORKERS,
        model=[200] * settings.WORKERS,
        count_tokens=[200] * settings.WORKERS,
        wrong=[],
    )
