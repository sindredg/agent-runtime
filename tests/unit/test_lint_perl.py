"""The Perl lint script passes a clean file and names one with an error or a warning."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "lint_perl.py"


def lint(*paths: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed command, paths come from the test
        [sys.executable, str(SCRIPT), *map(str, paths)],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_the_skills_perl_files_pass() -> None:
    files = sorted((ROOT / "skills").rglob("*.pl"))
    assert files
    ran = lint(*files)
    assert ran.returncode == 0, ran.stderr


@pytest.mark.parametrize(
    "text",
    [
        "use strict; my $a = ;\n",
        "use strict; $undeclared = 1;\n",
        # Compiles, with a warning only.
        "use strict; use warnings; my $x = 1; my $x = 2;\n",
    ],
)
def test_an_error_or_a_warning_fails_and_names_the_file(tmp_path: Path, text: str) -> None:
    good, bad = tmp_path / "good.pl", tmp_path / "bad.pl"
    good.write_text("use strict; use warnings; print 1;\n")
    bad.write_text(text)
    ran = lint(good, bad)
    assert ran.returncode == 1
    assert str(bad) in ran.stderr
    assert str(good) not in ran.stderr


def test_missing_perl_reports_once_and_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    first, second = tmp_path / "first.pl", tmp_path / "second.pl"
    for path in (first, second):
        path.write_text("use strict;\n")
    ran = lint(first, second)
    assert ran.returncode != 0
    assert ran.stderr.splitlines() == ["perl was not found on PATH"]
