"""The job spec: what a job is asked to do. Stored in `jobs.spec`."""

from pathlib import PurePosixPath
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator
from pydantic_core import PydanticCustomError

from runtime.scope import MAX_TARGETS, Target
from runtime.tools.paths import check_relative
from runtime.unknown_keys import refuse_unknown_keys, shown

# The spec is one database row. Files that seed the workspace are part of it,
# so they are bounded. The limit counts paths and contents (ADR 0032).
MAX_FILES_BYTES = 8 * 1024 * 1024
# Files plus the directories their paths make, and levels of directories.
# Both stay far under the workspace watcher's 100,000 entries and 256 levels,
# so a seed leaves the job room and the watcher can measure it (ADR 0032).
MAX_FILES_ENTRIES = 10_000
MAX_FILES_DEPTH = 32
# Limits most file systems have: one name, and a whole path.
MAX_NAME_BYTES = 255
MAX_PATH_BYTES = 1024
# Characters in `prompt` and in `system`.
MAX_TEXT_LENGTH = 1_000_000
# Tools a spec can name in `needs_approval`, and characters in one name.
MAX_GATED_TOOLS = 100
MAX_TOOL_NAME_LENGTH = 200
# Skills a spec can name. A name is the Agent Skills specification's
# (https://agentskills.io/specification): 1 to 64 characters, lowercase
# letters, digits and single hyphens, no hyphen first or last. The coding
# agent's skills docs (https://code.claude.com/docs/en/skills) refuse only
# control, invisible and direction characters, odd blanks, `<` and `>`: this
# rule is the tighter one. No name can be `.`, `..` or hold a `/`: it names
# one folder of the skills volume.
MAX_SKILLS = 16
MAX_SKILL_NAME_LENGTH = 64
SKILL_NAME = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SkillName = Annotated[
    StrictStr, Field(min_length=1, max_length=MAX_SKILL_NAME_LENGTH, pattern=SKILL_NAME)
]


def _size(text: str) -> int:
    # surrogatepass: text that is not valid Unicode is still measured here.
    # The store refuses it with its own error.
    return len(text.encode("utf-8", "surrogatepass"))


class JobSpec(BaseModel):
    # Each collection field has fail_fast: its validation stops at the first
    # bad element. Without it every bad element is one error, and a body can
    # hold millions of them. Unknown keys are one error too.
    model_config = ConfigDict(extra="forbid", frozen=True)

    # The first user message.
    prompt: str = Field(min_length=1, max_length=MAX_TEXT_LENGTH)
    system: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_LENGTH)
    # Left out, the worker's configured model is used.
    model: str | None = Field(default=None, min_length=1, max_length=200)
    # Text files written into the job's workspace before it starts:
    # relative path -> content.
    files: dict[str, str] = Field(default_factory=dict, fail_fast=True)
    # What the job's tools may reach on the network (ADR 0009). Left out, they
    # reach nothing. The job cannot change it.
    scope: tuple[Target, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_TARGETS, fail_fast=True
    )
    # Names of tools whose calls wait for a person's approval in this job, on
    # top of the tools that always do (ADR 0011). A list of names can only
    # add: there is no way to write that a tool needs none.
    needs_approval: (
        tuple[Annotated[StrictStr, Field(min_length=1, max_length=MAX_TOOL_NAME_LENGTH)], ...]
        | None
    ) = Field(default=None, max_length=MAX_GATED_TOOLS, fail_fast=True)
    # Skill folders the job runs with, by name (ADR 0050). Each is mounted
    # read-only into the job's container. `prompt` is the input.
    skills: tuple[SkillName, ...] | None = Field(
        default=None, min_length=1, max_length=MAX_SKILLS, fail_fast=True
    )

    @model_validator(mode="before")
    @classmethod
    def _unknown_keys_as_one_error(cls, data: Any) -> Any:
        return refuse_unknown_keys(cls, data)

    @field_validator("skills")
    @classmethod
    def _each_skill_once(cls, skills: tuple[str, ...] | None) -> tuple[str, ...] | None:
        if skills is not None and len(set(skills)) != len(skills):
            raise ValueError("skills name a skill more than once")
        return skills

    @field_validator("files", mode="before")
    @classmethod
    def _each_content_is_text(cls, files: Any) -> Any:
        """Refuse a content that is not a string, naming its path cut.

        Left to the type, the error's location holds the whole path, and the
        API copies it before its 422 can cut it: one path can be most of a
        72 MiB body. Here the location is `files` and the path is cut.
        """
        if isinstance(files, dict):
            for path, content in files.items():
                if not isinstance(content, str):
                    # No context: the text is not a template.
                    raise PydanticCustomError(
                        "string_type",
                        f"Input should be a valid string: the content of {shown(path)}",
                    )
        return files

    @field_validator("files")
    @classmethod
    def _files_can_all_be_written(cls, files: dict[str, str]) -> dict[str, str]:
        """Refuse a set of files that could not all exist side by side.

        Each path has to be in its plain form, so two spellings of one path
        (`a` and `./a`) cannot both be given. No path may be a directory of
        another (`a` and `a/b`). The counts and sizes are checked first, so
        the work is bounded and no error quotes a path longer than
        MAX_PATH_BYTES.
        """
        if len(files) > MAX_FILES_ENTRIES:
            raise ValueError(f"files name more than {MAX_FILES_ENTRIES:,} paths")
        size = sum(_size(path) + _size(content) for path, content in files.items())
        if size > MAX_FILES_BYTES:
            raise ValueError(f"files hold {size} bytes; the limit is {MAX_FILES_BYTES}")
        for path in files:
            if _size(path) > MAX_PATH_BYTES:
                raise ValueError(f"a path is longer than {MAX_PATH_BYTES} bytes")
            plain = check_relative(path)
            if str(plain) != path:
                # The reason first: a 422 keeps the start and end of a long message.
                raise ValueError(f"a path is not a plain path; write {str(plain)!r} for {path!r}")
            if any(_size(part) > MAX_NAME_BYTES for part in plain.parts):
                raise ValueError(f"a name in a path is longer than {MAX_NAME_BYTES} bytes")
            if len(plain.parts) > MAX_FILES_DEPTH:
                raise ValueError(f"a path is more than {MAX_FILES_DEPTH} levels deep")
        directories: set[str] = set()
        for path in files:
            # parents ends with `.`, the workspace itself.
            for parent in PurePosixPath(path).parents[:-1]:
                if str(parent) in files:
                    raise ValueError(f"{str(parent)!r} is given as a file and as a directory")
                directories.add(str(parent))
        if len(files) + len(directories) > MAX_FILES_ENTRIES:
            raise ValueError(
                f"files and their directories are more than {MAX_FILES_ENTRIES:,} entries"
            )
        return files
