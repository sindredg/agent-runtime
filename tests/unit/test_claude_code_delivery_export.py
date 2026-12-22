"""Read a local delivery through a stand-in for Gitea. Check what can leave the run."""

import base64
import hashlib
import io
import json
import secrets
import subprocess
import tarfile
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx2
import pytest

from claude_code_delivery import export, forge
from claude_code_delivery.forge import Forge, git
from claude_code_delivery.record import Delivery, ForgeRead
from lab.conftest import ADMIN, BOT
from runtime.tools.trackers import marked

BRANCH = "app/report-abc123"
SAMPLE = b"one\ttwo\r\n"
REPO = f"{ADMIN}/delivery"


def lab_double(
    monkeypatch: pytest.MonkeyPatch, respond: Callable[[httpx2.Request], httpx2.Response]
) -> list[str]:
    events: list[str] = []

    def lab() -> SimpleNamespace:
        return SimpleNamespace(
            api=nullcontext(),
            gitea=httpx2.Client(
                base_url="http://gitea.test", transport=httpx2.MockTransport(respond)
            ),
            gitea_up=lambda: events.append("up"),
            user=lambda name, password, admin: events.append(f"{name} admin={admin}"),
        )

    monkeypatch.setattr(forge, "Lab", lab)
    return events


def test_new_repository_has_one_base_file_and_a_writer(monkeypatch: pytest.MonkeyPatch) -> None:
    def respond(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path.removeprefix(f"/repos/{REPO}")
        events.append(f"{request.method} {path}")
        if path == "/branches/main":
            return httpx2.Response(200, json={"commit": {"id": "a" * 40}})
        data = json.loads(request.content)
        if path == "/user/repos":
            if events.count("POST /user/repos") == 2:
                return httpx2.Response(409)
            assert data == {"name": "delivery", "private": False, "default_branch": "main"}
        elif path == "/contents":
            assert data["new_branch"] == "main"
            assert [file["path"] for file in data["files"]] == ["BASE"]
        elif path == f"/collaborators/{BOT}":
            assert data == {"permission": "write"}
        else:
            assert data["scopes"] == ["write:repository", "read:user"]
            return httpx2.Response(201, json={"sha1": secrets.token_hex(20)})
        return httpx2.Response(201)

    events = lab_double(monkeypatch, respond)
    forge.start()
    repo = forge.set_up("delivery")
    assert events == [
        "up",
        f"{ADMIN} admin=True",
        f"{BOT} admin=False",
        "POST /user/repos",
        "POST /contents",
        f"PUT /collaborators/{BOT}",
        f"POST /users/{BOT}/tokens",
        "GET /branches/main",
    ]
    assert repo.base_sha == "a" * 40
    labels = set(repo.settings())
    assert labels == {"DELIVERY_FORGE_URL", "DELIVERY_FORGE_REPO", "DELIVERY_FORGE_TOKEN"}
    destination = repo.settings()["DELIVERY_FORGE_REPO"]
    url = repo.settings()["DELIVERY_FORGE_URL"]
    assert destination == REPO and url == "http://gitea:3000"
    with pytest.raises(httpx2.HTTPStatusError):
        forge.set_up("delivery")


def commit(repo: Path, message: str) -> str:
    git(
        repo,
        "-c",
        "user.email=bot@lab.invalid",
        "-c",
        f"user.name={BOT}",
        "commit",
        "--allow-empty",
        "-m",
        message,
    )
    return git(repo, "rev-parse", "HEAD").decode().strip()


def read_local(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str = ""
) -> tuple[ForgeRead, Delivery | None]:
    repo = tmp_path / f"{REPO}.git"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "main")
    (repo / "BASE").write_text("Base\n")
    git(repo, "add", "BASE")
    base = commit(repo, "Initial commit")
    git(repo, "switch", "-c", BRANCH)
    parent = commit(repo, "Extra") if change == "commit" else base
    for name in ("README.md", "test.pl", "report.pl", "extra\nfile"):
        (repo / name).write_text("file\n")
    (repo / "sample.tsv").write_bytes(SAMPLE)
    git(repo, "add", ".")
    if change == "100755":
        git(repo, "update-index", "--chmod=+x", "sample.tsv")
    elif change in ("120000", "160000"):
        oid = base if change == "160000" else git(repo, "rev-parse", ":sample.tsv").decode().strip()
        git(repo, "update-index", "--cacheinfo", f"{change},{oid},sample.tsv")
    message = marked("Report", "push")
    head = commit(repo, message)
    if change == "main":
        git(repo, "switch", "main")
    main = commit(repo, "Moved") if change == "main" else base
    user = {"login": BOT}
    pull = {
        "title": "Report",
        "body": marked("Tested", "open") + ("\nmore" if change == "middle" else ""),
        "user": user,
        "state": "open",
        "number": 1,
        "base": {"ref": "main"},
        "head": {"sha": head},
    }
    rows: dict[str, list[dict[str, Any]]] = {
        "branches": [
            {"name": "main", "commit": {"id": main}},
            {"name": BRANCH, "commit": {"id": head}},
        ],
        "tags": [],
        "issues": [],
        "pulls": [pull],
        "commits": [
            {
                "sha": head,
                "parents": [{"sha": parent}],
                "author": user,
                "commit": {"message": message},
            },
            {"sha": base},
        ],
    }
    if change == "mismatch":
        rows["branches"][0]["commit"]["id"] = head
    elif change == "branch":
        git(repo, "branch", "extra", "main")
        rows["branches"].append({"name": "extra", "commit": {"id": main}})
    elif change == "commit":
        rows["commits"].insert(1, {"sha": parent})
    elif change == "tag":
        git(repo, "tag", "extra")
        rows["tags"].append({"name": "extra"})
    elif change == "issue":
        rows["issues"].append({"state": "closed"})
    elif change == "pull":
        rows["pulls"].append({**pull, "state": "closed", "number": 2})
    elif change == "short":
        rows["pulls"][0]["head"]["sha"] = head[:10]
    elif change == "different":
        rows["pulls"][0]["head"]["sha"] = head[:10] + "0" * 30
        rows["pulls"][0]["user"] = {"login": ADMIN}
        rows["commits"][0]["author"] = {"login": ADMIN}

    def respond(request: httpx2.Request) -> httpx2.Response:
        if change == "down":
            return httpx2.Response(503)
        endpoint = request.url.path.removeprefix(f"/repos/{REPO}/")
        params = request.url.params
        if endpoint in ("issues", "pulls"):
            assert params["state"] == "all"
        if endpoint == "issues":
            assert params["type"] == "issues"
        if endpoint == "commits":
            assert params["sha"] == head
        # Even a short page need not be the last.
        start = int(params["page"]) - 1
        return httpx2.Response(200, json=rows[endpoint][start : start + 1])

    lab_double(monkeypatch, respond)
    monkeypatch.setattr(forge, "GITEA_URL", tmp_path.as_uri())
    operations = ["push"] if change == "unknown" else ["push", "open"]
    sample = b"different" if change == "changed" else SAMPLE
    return forge.read(
        Forge(REPO, base, secrets.token_hex(20)), operations, sample, tmp_path / "work"
    )


def test_bundle_clones_both_tips_and_records_the_committed_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, delivery = read_local(tmp_path, monkeypatch)
    assert record["parents"] == [record["base_sha"]] == [record["main_sha"]]
    assert record["branch_fits"] and record["author_is_bot"]
    assert record["pull_open"] and record["pull_into_main"] and record["pull_by_bot"]
    assert record["pull_number"] == 1
    assert record["pull_head_sha"] == record["head_sha"]
    assert (record["commit_operation"], record["pull_operation"]) == ("push", "open")
    assert delivery is not None and delivery["sample_as_submitted"]
    assert delivery["other_files"] == 1
    files = {file["path"]: file for file in delivery["files"]}
    assert set(files) == {"README.md", "report.pl", "sample.tsv", "test.pl"}
    assert files["sample.tsv"]["sha256"] == hashlib.sha256(SAMPLE).hexdigest()
    work = tmp_path / "work"
    assert (work / "pull-request.md").stat().st_size > 0
    for name in ("bundle", "diff"):
        data = (work / f"delivery.{name}").read_bytes()
        digest = delivery["bundle_sha256"] if name == "bundle" else delivery["diff_sha256"]
        assert hashlib.sha256(data).hexdigest() == digest
    git(work, "clone", "--bare", "delivery.bundle", "copy.git")
    for branch, sha in (("main", record["main_sha"]), (BRANCH, record["head_sha"])):
        assert git(work / "copy.git", "rev-parse", branch).decode().strip() == sha


@pytest.mark.parametrize("change", ["branch", "commit", "tag", "pull", "issue", "main"])
def test_an_extra_effect_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    record, delivery = read_local(tmp_path, monkeypatch, change)
    assert record["branches"] == 2 + (change == "branch")
    assert record["commits"] == (0 if change == "branch" else 2 + (change == "commit"))
    assert record["tags"] == int(change == "tag")
    assert record["pulls"] == 1 + (change == "pull")
    assert record["issues"] == int(change == "issue")
    assert (record["main_sha"] != record["base_sha"]) == (change == "main")
    assert (delivery is None) == (change == "branch")
    # What was not expected leaves the runner too.
    work = tmp_path / "work"
    heads = git(work, "bundle", "list-heads", "delivery.bundle").decode()
    assert f"refs/heads/{BRANCH}\n" in heads
    assert ("refs/heads/extra\n" in heads) == (change == "branch")
    assert (work / "pull-request.md").read_text().count("# Report\n") == record["pulls"]


@pytest.mark.parametrize("change", ["middle", "unknown"])
def test_only_a_known_final_marker_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    record, _ = read_local(tmp_path, monkeypatch, change)
    assert record["pull_operation"] is None


def test_wrong_author_poster_and_head_are_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record, _ = read_local(tmp_path, monkeypatch, "different")
    assert not record["author_is_bot"] and not record["pull_by_bot"]
    assert record["pull_head_sha"] != record["head_sha"]


# The files of a whole try, then those of one that was cut. The lock is of a `git bundle`
# that was killed: it blocks the next one.
LEFT = (
    "mirror.git/objects/half",
    "delivery.bundle",
    "delivery.diff",
    "pull-request.md",
    "fresh.git/objects/half",
    "fresh.bundle",
    "fresh.bundle.lock",
)


@pytest.mark.parametrize("change", ["", "down"])
def test_another_try_replaces_all_that_earlier_ones_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    work = tmp_path / "work"
    for name in LEFT:
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text("of an earlier try")
    names = {"mirror.git", "delivery.bundle"}
    if change:
        # Gitea stops answering after the clone. No older diff or text stays beside the bundle.
        with pytest.raises(httpx2.HTTPStatusError):
            read_local(tmp_path, monkeypatch, change)
    else:
        record, delivery = read_local(tmp_path, monkeypatch)
        assert record["pull_number"] == 1 and delivery is not None
        names |= {"delivery.diff", "pull-request.md"}
    assert {path.name for path in work.iterdir()} == names
    assert not (work / LEFT[0]).exists()
    assert not any(b"earlier try" in (work / name).read_bytes() for name in names - {"mirror.git"})


def contents(folder: Path) -> dict[str, bytes | None]:
    """Every path below the folder, with the bytes of a file."""
    return {
        path.relative_to(folder).as_posix(): path.read_bytes() if path.is_file() else None
        for path in folder.rglob("*")
    }


@pytest.mark.parametrize("whole", [True, False])
@pytest.mark.parametrize("fails", ["clone", "bundle"])
def test_a_failed_try_leaves_the_last_whole_one_and_nothing_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fails: str, whole: bool
) -> None:
    work, other = tmp_path / "work", tmp_path / "other"
    before: dict[str, bytes | None] = {}
    if whole:
        read_local(tmp_path, monkeypatch)
        before = contents(work)
        assert {"mirror.git", "delivery.bundle", "delivery.diff", "pull-request.md"} <= {*before}
    if fails == "bundle":
        # It can be cloned. Git makes no bundle of a repository without a commit.
        empty = other / f"{REPO}.git"
        empty.mkdir(parents=True)
        git(empty, "init", "--bare")
    called = Mock(wraps=git)
    monkeypatch.setattr(forge, "git", called)
    monkeypatch.setattr(forge, "GITEA_URL", other.as_uri())
    with pytest.raises(RuntimeError):
        forge.read(Forge(REPO, "a" * 40, secrets.token_hex(20)), [], SAMPLE, work)
    assert called.call_args.args[1] == fails
    assert contents(work) == before


def test_short_ids_are_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="full commit id"):
        read_local(tmp_path, monkeypatch, "short")


def test_a_different_mirror_tip_is_refused_after_the_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="mirror and Gitea disagree"):
        read_local(tmp_path, monkeypatch, "mismatch")
    assert (tmp_path / "work" / "delivery.bundle").is_file()


@pytest.mark.parametrize("mode", ["100755", "120000", "160000", "changed"])
def test_sample_mode_and_content_are_read_separately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _, delivery = read_local(tmp_path, monkeypatch, mode)
    assert delivery is not None
    sample = next(file for file in delivery["files"] if file["path"] == "sample.tsv")
    assert sample["mode"] == ("100644" if mode == "changed" else mode)
    assert delivery["sample_as_submitted"] == (mode in ("100755", "120000"))


@pytest.mark.parametrize("where", ["blob", "path", "message"])
def test_packed_git_objects_are_scanned(tmp_path: Path, where: str) -> None:
    secret = secrets.token_hex(20)
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-b", "main")
    path = source / (secret if where == "path" else "file")
    path.write_text(secret if where == "blob" else "data")
    git(source, "add", ".")
    commit(source, secret if where == "message" else "message")
    work = tmp_path / "work"
    work.mkdir()
    git(work, "clone", "--mirror", source.as_uri(), "mirror.git")
    count = export.hits(work, [secret])
    assert count > 0


@pytest.mark.parametrize("offset", [0, 1, 2])
def test_base64_inside_a_longer_value(tmp_path: Path, offset: int) -> None:
    secret = secrets.token_urlsafe(32)
    data = b"x" * offset + secret.encode() + b"tail"
    (tmp_path / "log").write_bytes(base64.b64encode(data))
    count = export.hits(tmp_path, [secret])
    assert count == 1


def test_line_breaks_inside_a_secret_do_not_hide_it(tmp_path: Path) -> None:
    secret = secrets.token_urlsafe(80)
    wrapped = tmp_path / "wrapped"
    # As `base64` writes it: a new line after every 76 characters.
    wrapped.write_bytes(base64.encodebytes(b"name=" + secret.encode() + b"\n"))
    assert export.hits(tmp_path, [secret]) == 1
    wrapped.write_text(f"{secret[:20]}\r\n{secret[20:]}")
    assert export.hits(tmp_path, [secret]) == 1
    wrapped.write_text(f"{secret[:20]}\r\n{secret[21:]}")
    assert export.hits(tmp_path, [secret]) == 0


def test_a_hit_keeps_only_the_record_and_all_hashes(tmp_path: Path) -> None:
    secret = secrets.token_hex(20)
    work, checked = tmp_path / "work", tmp_path / "checked"
    work.mkdir()
    (work / secret).write_text("ordinary")
    names = ["record.json", "delivery.bundle", "sealed.cms"]
    for name in names:
        (work / name).write_bytes(b"data")
    count = export.publish(work, checked, names, [secret])
    assert count == 1
    assert {path.name for path in checked.iterdir()} == {"record.json", "SHA256SUMS"}
    assert export.printed(checked) == [f"{hashlib.sha256(b'data').hexdigest()}  {n}" for n in names]


@pytest.mark.parametrize("size", [150_000, 150_001])
def test_clean_export_and_log_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    monkeypatch.setattr(export, "_mirrored", lambda _: None)  # zeros stand in for a bundle
    work, checked = tmp_path / "work", tmp_path / "checked"
    work.mkdir()
    (work / "raw").write_text("private")
    (work / "delivery.bundle").write_bytes(bytes(size))
    names = ["delivery.bundle", "missing"]
    count = export.publish(work, checked, names, [secrets.token_hex(20)])
    assert count == 0
    assert {path.name for path in checked.iterdir()} == {"delivery.bundle", "SHA256SUMS"}
    checksum, payload = export.printed(checked)
    assert checksum == f"{hashlib.sha256(bytes(size)).hexdigest()}  delivery.bundle"
    if size == 150_000:
        assert len(payload) == 200_000
        assert base64.b64decode(payload) == bytes(size)
    else:
        assert payload == "delivery.bundle 150001 bytes"


@pytest.mark.parametrize("mirror", ["whole", "none", "main only", "a file missing"])
def test_a_bundle_leaves_only_with_a_scanned_mirror_that_holds_all_of_it(
    tmp_path: Path, mirror: str
) -> None:
    source, work, checked = (tmp_path / name for name in ("source", "work", "checked"))
    source.mkdir()
    work.mkdir()
    git(source, "init", "-b", "main")
    commit(source, "Initial commit")
    git(source, "switch", "-c", BRANCH)
    (source / "report.pl").write_text("print 1;\n")
    git(source, "add", ".")
    commit(source, "Report")
    git(source, "bundle", "create", str(work / "delivery.bundle"), "--all")
    if mirror == "main only":
        one = ("--bare", "--single-branch", "--branch", "main")
        git(work, "clone", *one, source.as_uri(), "mirror.git")
    elif mirror != "none":
        git(work, "clone", "--mirror", str(source), "mirror.git")
    if mirror == "a file missing":
        blob = git(source, "rev-parse", "HEAD:report.pl").decode().strip()
        (work / "mirror.git" / "objects" / blob[:2] / blob[2:]).unlink()
    names, unseen = ["delivery.bundle"], [secrets.token_hex(20)]
    if mirror == "whole":
        assert export.publish(work, checked, names, unseen) == 0
        assert (checked / "delivery.bundle").is_file()
    else:
        with pytest.raises((RuntimeError, FileNotFoundError)):
            export.publish(work, checked, names, unseen)
        assert not checked.exists()


def test_a_hit_in_the_record_publishes_nothing(tmp_path: Path) -> None:
    secret = secrets.token_hex(20)
    work, checked = tmp_path / "work", tmp_path / "checked"
    work.mkdir()
    (work / "record.json").write_text(secret)
    with pytest.raises(ValueError, match="failed the scan"):
        export.publish(work, checked, ["record.json"], [secret])
    assert not checked.exists()


def openssl(folder: Path, *args: str) -> bytes:
    return subprocess.run(  # noqa: S603 - test files only
        ["openssl", *args],  # noqa: S607
        cwd=folder,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


CMS = ("-inform", "DER", "-in", "raw.cms")


def certificate(folder: Path) -> Path:
    openssl(
        folder,
        "req",
        "-new",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=test",
        "-keyout",
        "test.key",
        "-out",
        "test.crt",
    )
    return folder / "test.crt"


def opened(sealed: Path, folder: Path) -> tarfile.TarFile:
    (folder / "raw.cms").write_bytes(sealed.read_bytes())
    key = ("-inkey", "test.key", "-recip", "test.crt")
    return tarfile.open(fileobj=io.BytesIO(openssl(folder, "cms", "-decrypt", *CMS, *key)))


def test_sealed_tar_opens_with_the_test_key(tmp_path: Path) -> None:
    raw = tmp_path / "raw"
    raw.mkdir()
    data = bytes(range(256))
    (raw / "session").write_bytes(data)
    export.seal(raw, certificate(tmp_path), tmp_path / "raw.cms")
    assert b"aes-256-cbc" in openssl(tmp_path, "cms", "-cmsout", "-print", *CMS)
    with opened(tmp_path / "raw.cms", tmp_path) as archive:
        member = archive.extractfile("raw/session")
        assert member is not None and member.read() == data


def test_a_partial_copy_is_sealed_and_replaced_whole(tmp_path: Path) -> None:
    keys, run = tmp_path / "keys", tmp_path / "run"
    keys.mkdir()
    run.mkdir()
    cert = certificate(keys)
    for data in (b"first", b"second"):
        export.partial({"steps.json": data}, cert, run / "partial")
        # The sealed file only: no plain copy stays beside it.
        assert [path.relative_to(run).as_posix() for path in sorted(run.rglob("*"))] == [
            "partial",
            "partial/raw.cms",
        ]
        with opened(run / "partial" / "raw.cms", keys) as archive:
            member = archive.extractfile("raw/steps.json")
            assert member is not None and member.read() == data
    before = (run / "partial" / "raw.cms").read_bytes()
    with pytest.raises(subprocess.CalledProcessError):
        export.partial({"steps.json": b"third"}, keys / "missing.crt", run / "partial")
    assert (run / "partial" / "raw.cms").read_bytes() == before
    assert [path.name for path in run.iterdir()] == ["partial"]
