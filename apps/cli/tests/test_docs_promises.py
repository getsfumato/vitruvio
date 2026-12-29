"""The documentation may not promise a command that does not exist.

This test exists because the documentation *did*. `vitruvio bench` and `vitruvio calibrate` were described in the
guide, in an ADR, and -- worst of all -- in a skill, none of them built. A skill is read by an agent, which will run
what it is told and get a usage error it cannot interpret; and an ADR is read as a record of what shipped.

Prose is the hard part: "vitruvio writes", "vitruvio carries", "vitruvio isolates itself" all look like commands to a
regex. So the check is narrow on purpose -- only occurrences inside a fenced code block or inline code count, which is
where a command is actually being *offered* rather than mentioned.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from boltzmann.authenticity import PinSource

from tests.wire_contract import shape
from vitruvio.cli.main import app

ROOT = Path(__file__).resolve().parents[3]
"""The repository root, from apps/cli/tests/."""

DOCUMENTS = ("docs", "skills", "adr", "README.md", "ARCHITECTURE.md", "CONTRIBUTING.md")

INVOCATION = re.compile(r"(?:^|[\s(`])vitruvio ((?:[a-z][a-z0-9-]*)(?:[ \t]+[a-z][a-z0-9-]*){0,2})")
"""A command being offered. Applied only to code, never to prose. Spaces and tabs only between the words: a command
does not span lines, and matching any whitespace let `vitruvio catalog` swallow the `vitruvio catalog show` below it."""

NOT_COMMANDS = frozenset(
    {
        # Words that follow "vitruvio" in a code context without being subcommands: flags handled separately, and
        # the distribution's own name in an install line.
        "brain",  # also a real group; kept for clarity that the filter is about *unknown* words only
    }
)


def known_commands() -> set[str]:
    """Every command path the CLI has, plus each of its prefixes."""

    def walk(node: object, path: tuple[str, ...] = ()) -> list[str]:
        children = getattr(node, "_commands", None) or {}
        real = [(name, child) for name, child in children.items() if not name.startswith("-")]
        if not real:
            return [" ".join(path)]
        found: list[str] = []
        for name, child in real:
            found.extend(walk(child, (*path, name)))
        return found

    commands = set(walk(app))
    for command in list(commands):
        parts = command.split()
        for index in range(1, len(parts)):
            commands.add(" ".join(parts[:index]))
    return {command for command in commands if command}


def code_spans(text: str) -> list[str]:
    """Every fenced block and inline-code span, which is where a command is offered rather than mentioned."""
    fenced = re.findall(r"```.*?```", text, flags=re.DOTALL)
    inline = re.findall(r"`[^`\n]+`", text)
    return [*fenced, *inline]


def documents() -> list[Path]:
    """Every markdown or MDX file that could offer a command. docs/ is MDX for Mintlify; skills stay markdown."""
    found: list[Path] = []
    for entry in DOCUMENTS:
        target = ROOT / entry
        if target.is_file():
            found.append(target)
        elif target.is_dir():
            found.extend(sorted(path for path in target.rglob("*") if path.suffix in {".md", ".mdx"}))
    return found


def groups_of(commands: set[str]) -> set[str]:
    """The command words that own subcommands. A group takes no argument of its own, so a word after one must be a
    subcommand -- which is how `index status` is told apart from `brain init ./demo`."""
    return {
        command
        for command in commands
        if " " not in command and any(other.startswith(f"{command} ") for other in commands)
    }


def offers_unknown(words: list[str], commands: set[str], groups: set[str]) -> bool:
    """Whether a documented invocation names something the CLI does not have."""
    matched = next((length for length in range(len(words), 0, -1) if " ".join(words[:length]) in commands), 0)
    if not matched:
        return True
    # The longest prefix that exists wins: `brain init ./demo` is `brain init` plus an argument. But a *group* followed
    # by a word that is not one of its subcommands is not a group plus an argument; it is a subcommand that does not
    # exist, and `vitruvio index status` sat in the docs for a release because the prefix `index` did.
    return matched == 1 and len(words) > 1 and words[0] in groups


def test_the_documentation_offers_only_commands_that_exist() -> None:
    """A promised command that does not exist costs a reader a turn to discover, and tells an agent nothing useful."""
    commands = known_commands()
    groups = groups_of(commands)
    broken: list[str] = []

    for document in documents():
        text = document.read_text(encoding="utf-8")
        for span in code_spans(text):
            for match in INVOCATION.finditer(span):
                words = [word for word in match.group(1).split() if not word.startswith("-")]
                if not words or words[0] in NOT_COMMANDS:
                    continue
                if offers_unknown(words, commands, groups):
                    broken.append(f"{document.relative_to(ROOT)}: vitruvio {' '.join(words)}")

    assert not broken, "documentation offers commands that do not exist:\n  " + "\n  ".join(sorted(set(broken)))


def test_a_group_followed_by_a_subcommand_that_does_not_exist_is_caught() -> None:
    """`index status` was documented and never existed; the prefix `index` let it through."""
    commands = known_commands()
    groups = groups_of(commands)
    assert offers_unknown(["index", "status"], commands, groups)
    assert not offers_unknown(["index", "build"], commands, groups)
    assert not offers_unknown(["brain", "init", "./demo"], commands, groups)


def test_the_doctor_documentation_names_every_check_code() -> None:
    """The checks are declared once in the runtime; the page that promises them is tested against that declaration,
    because a doctor page that promised checks doctor did not run is how issue #55 happened."""
    from vitruvio.runtime.ops.diagnosis import CHECKS

    text = (ROOT / "docs" / "under-the-hood" / "benchmarking.mdx").read_text(encoding="utf-8")
    missing = [check.code for check in CHECKS if f"`{check.code}`" not in text]
    assert not missing, "the doctor page does not list these checks: " + ", ".join(missing)


def test_documented_pin_sources_are_protocol_values() -> None:
    """Auth examples must use values accepted by the SDK enum rather than prose labels."""
    broken: list[str] = []
    pattern = re.compile(r"auth pin\b[^\n]*--source\s+([^\s`\\]+)")
    for document in documents():
        for source in pattern.findall(document.read_text(encoding="utf-8")):
            try:
                PinSource(source)
            except ValueError:
                broken.append(f"{document.relative_to(ROOT)}: {source}")
    assert not broken, "documentation names invalid pin sources:\n  " + "\n  ".join(broken)


def test_the_check_would_catch_a_broken_promise(tmp_path: Path) -> None:
    """Otherwise the test above passes because the regex matches nothing, which is the failure mode of every
    grep-based check: it goes green when it stops working."""
    commands = known_commands()
    span = "`vitruvio teleport --now`"
    words = [word for word in INVOCATION.search(span).group(1).split() if not word.startswith("-")]  # type: ignore[union-attr]
    assert words == ["teleport"]
    assert not any(" ".join(words[:length]) in commands for length in range(len(words), 0, -1))


def test_a_real_command_is_recognised() -> None:
    """The other half: the check must not flag something that does exist."""
    commands = known_commands()
    assert "bench" in commands
    assert "config embedder test" in commands
    assert "dist push" in commands


CLI_SKILL = ROOT / "skills" / "vitruvio-cli" / "SKILL.md"
"""The skill whose whole content is the command surface, so it is the one most able to be wrong."""


def documented_commands() -> set[str]:
    """Every command the vitruvio-cli skill names in an inline-code span."""
    text = CLI_SKILL.read_text(encoding="utf-8")
    groups = {command.split()[0] for command in known_commands()}
    found: set[str] = set()
    for span in re.findall(r"`([^`\n]+)`", text):
        words = [word for word in span.strip().split() if not word.startswith("-")]
        # A span is a command only if it starts with a group name: `--json` and `vitruvio.toml` are not.
        if not words or words[0] not in groups:
            continue
        # Trailing placeholders are arguments, not subcommands: `brain init PATH` is `brain init`.
        while words and (words[-1].isupper() or "=" in words[-1] or "-OR-" in words[-1]):
            words.pop()
        if words:
            found.add(" ".join(words))
    return found


def test_the_cli_skill_names_only_commands_that_exist() -> None:
    """The existing check above only sees invocations written as `vitruvio <cmd>`, and this skill writes them bare in
    tables -- seventy-two rows the regex cannot see. Without this, the one document whose entire purpose is the
    command surface would be the least verified thing in the repository."""
    commands = known_commands()
    invented = sorted(command for command in documented_commands() if command not in commands)
    assert not invented, f"the vitruvio-cli skill names commands that do not exist: {invented}"


def test_the_cli_skill_covers_every_group() -> None:
    """A group nobody documented is a group an agent will not find, and the failure is silent: it simply never
    reaches for that command."""
    groups = {command.split()[0] for command in known_commands() if " " in command}
    documented = {command.split()[0] for command in documented_commands()}
    assert not groups - documented, f"undocumented command groups: {sorted(groups - documented)}"


def test_the_counts_in_the_skill_are_the_real_ones() -> None:
    """The skill states the exact group and command counts. Pinned so that adding a command forces the prose to
            be updated rather than quietly becoming wrong -- the same bargain `reference --check` makes.

            `browse` is a top-level command rather than a group, which is why adding it and its three reading commands moved
            the command count and left the group count alone. `reconcile` moved both: ten commands and a group of their own,
            because joining two histories is not transport and does not belong under `dist`. `update` moved only the
            command count, for the same reason `browse` did -- it is one verb about the tool rather than a group of
            verbs about a brain. `compound` moved both: a group of its own with two commands, because asking several
            brains one question is retrieval over a project rather than a flag on `query`. `sql` moved only the command count,
        like `update`: one verb, whose flags select between running, explaining and listing the schema. `compound sql` moved
    only the command count too: the same query over several brains belongs beside `compound search`. `branch` moved
    both: six commands and a group of their own, because a line of work per tag is history, beside `reconcile`. `setup` moved only the command count, like `browse`."""
    text = CLI_SKILL.read_text(encoding="utf-8")
    commands = known_commands()
    leaves = [command for command in commands if not any(other.startswith(f"{command} ") for other in commands)]
    groups = {command.split()[0] for command in commands if " " in command}

    words = {20: "Twenty", 133: "one hundred and thirty-three"}
    assert words[20] in text or str(len(groups)) in text, f"there are {len(groups)} groups"
    assert words[133] in text, f"the skill does not state the command count; there are {len(leaves)}"
    assert len(groups) == 20, f"the skill says twenty groups; there are now {len(groups)}"
    # Count optional media extensions separately and verify every advertised extension by name.
    extensions = {"bench media", "ingest passages"}
    advertised = {name for name in extensions if f"| `{name} " in text}
    assert advertised == extensions.intersection(leaves)
    assert len(leaves) == 133 + len(advertised)


EVIDENCE_BUNDLE = ROOT / "skills" / "vitruvio" / "references" / "evidence-bundle.md"
"""The reference an agent cites from, so the one whose field names have to be the ones search returns."""


def _paths(value: object) -> set[str]:
    """The dotted paths of a JSON value, spelled as the wire contract records them.

    Borrowed from the recorder rather than written again: a second implementation would have to be told separately
    about ``DYNAMIC_KEYS``, and a doc example containing a ``labels`` or ``resolutions`` map would then fail the
    comparison below because the two sides spelled the same path differently.
    """
    return set(shape(value))


def test_the_evidence_bundle_reference_documents_only_what_search_returns() -> None:
    """It showed `locator`, `evidence` and `depth` on a match and `roots` on the bundle, none of which search returns.
    Every path of its example, and every field it gives a heading, is one the suite has recorded for `search`."""
    text = EVIDENCE_BUNDLE.read_text(encoding="utf-8")
    recorded = set(
        json.loads((ROOT / "tests" / "operation_shapes.json").read_text(encoding="utf-8"))["search"]["paths"]
    )

    example = re.search(r"```json\n(.*?)```", text, flags=re.DOTALL)
    assert example is not None
    assert _paths(json.loads(example.group(1))) <= recorded

    headings = re.findall(r"^## `([a-z_]+)`", text, flags=re.MULTILINE)
    assert headings
    assert [name for name in headings if name not in recorded and f"matches[].{name}" not in recorded] == []
