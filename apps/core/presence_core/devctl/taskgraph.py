"""The task graph, read from the task contracts at a pinned commit (never from a worker's workspace)."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path

from presence_core.devctl import git

TASK_REFERENCE = re.compile(
    r"`?\b(?P<release>R\d)-(?P<start>\d{3})\b`?"
    r"(?:(?:\s+(?i:through|to)\s+|\s*[-\u2013\u2014]\s*)`?\b(?P<end_release>R\d)-(?P<end>\d{3})\b`?)?"
)
TRAILING_RANGE = re.compile(r"<TASK>(?:[*_`]+|\s*\([^)]*\))?(?:\s+(?i:through|thru|to)\b|\s*[-\u2013\u2014])")
DEFERRED = re.compile(r"if it is not merged yet|if those merge later|later in the task order", re.I)
SPEC_FILE = re.compile(r"specs/R(\d)/(R\1-\d{3})-([^/]+)\.md")
EXIT_SLUG = re.compile(r"(?:^|-)exit(?:-audit)?$")
EVIDENCE_REPORT = re.compile(r"evidence/R(\d)/(R\1-\d{3})/report\.md")
# Release exit audits only unlock the next release once merged with exactly one unambiguous acceptance line (review M1).
EXIT_ACCEPTANCE_LINE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?(?:\*\*)?(?i:Owner acceptance:)(?:\*\*)?[ \t]*([^\r\n]*)$",
    re.M,
)
EXIT_ACCEPTANCE_VALUE = re.compile(r"ACCEPTED(?: \(\d{4}-\d{2}-\d{2}\))?")


def _exit_accepted(content: str) -> bool:
    """True only when the report mentions Owner acceptance once and its whole value is ACCEPTED [ (YYYY-MM-DD) ]."""
    visible: list[str] = []
    fence_char: str | None = None
    fence_length = 0
    for line in content.splitlines():
        if fence_char is not None:
            closing = re.match(rf"^[ \t]{{0,3}}{re.escape(fence_char)}{{{fence_length},}}[ \t]*$", line)
            if closing:
                fence_char = None
                fence_length = 0
            continue
        fence = re.match(r"^[ \t]{0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            marker, info = fence.group(1), fence.group(2)
            if not (marker[0] == "`" and "`" in info):
                fence_char, fence_length = marker[0], len(marker)
                continue
        if line.startswith(("    ", "\t")):
            continue
        visible.append(line)
    # Strip HTML comments (including unclosed ones) with a newline so comments cannot splice split words together.
    content = re.sub(r"<!--[\s\S]*?(?:-->|\Z)", "\n", "\n".join(visible))
    values = [match.group(1).strip() for match in EXIT_ACCEPTANCE_LINE.finditer(content)]
    return (
        len(re.findall(r"owner acceptance", content, re.I)) == 1
        and len(values) == 1
        and bool(EXIT_ACCEPTANCE_VALUE.fullmatch(values[0]))
    )


@dataclass(frozen=True)
class Task:
    id: str
    path: str
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class TaskGraph:
    tasks: dict[str, Task]
    reported: set[str]  # tasks whose merged report satisfies dependencies (exit tasks also need owner acceptance)
    exit_tasks: frozenset[str] = frozenset()

    def order(self) -> list[str]:
        """Topological order; raises graphlib.CycleError on a cycle."""
        return list(
            TopologicalSorter({t.id: set(t.depends_on) & self.tasks.keys() for t in self.tasks.values()}).static_order()
        )

    def satisfied(self, done_runs: Iterable[str]) -> set[str]:
        """Dependencies considered complete. Exit tasks only open via merged, owner-accepted reports (review M1)."""
        return self.reported | (set(done_runs) - self.exit_tasks)


def _task_ids(sentence: str) -> Iterator[str]:
    """Expand same-release ranges bounded by the three-digit task numbers. Fails closed on bad ranges."""
    expanded: list[str] = []

    def _collect(match: re.Match[str]) -> str:
        release, first = match.group("release"), match.group("start")
        end_release, last = match.group("end_release"), match.group("end")
        if end_release and end_release != release:
            raise ValueError(f"cross-release task range: {release}-{first}..{end_release}-{last}")
        if last and int(first) > int(last):
            raise ValueError(f"reversed task range: {release}-{first}..{release}-{last}")
        expanded.append(f"{release}-{first}")
        if last:
            for number in range(int(first) + 1, int(last)):
                expanded.append(f"{release}-{number:03}")
            expanded.append(f"{release}-{last}")
        return "<TASK>"

    scrubbed = TASK_REFERENCE.sub(_collect, sentence)
    if TRAILING_RANGE.search(scrubbed):
        raise ValueError(f"malformed task range: {sentence!r}")
    yield from expanded


def _chunks(block: str) -> Iterator[str]:
    """Group bullet/paragraph continuation lines so wrapped ranges stay together."""
    current: list[str] = []
    for raw in block.splitlines():
        stripped = raw.strip()
        if not stripped:
            if current:
                yield " ".join(current)
                current = []
            continue
        if re.match(r"^[ \t]*[-*+][ \t]+", raw):
            if current:
                yield " ".join(current)
            current = [stripped]
        else:
            current.append(stripped)
    if current:
        yield " ".join(current)


def depends_on(text: str, *, task_id: str | None = None) -> tuple[str, ...]:
    """Hard prerequisites in contract order, excluding deferred work and the task itself."""
    section = re.search(r"^## Depends on\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    if not section:
        return ()

    dependencies: list[str] = []
    for chunk in _chunks(section.group(1)):
        if DEFERRED.search(chunk):
            continue
        for sentence in re.split(r"\.\s+", chunk.lstrip(" \t-*+")):
            if not sentence.lower().startswith("later "):
                dependencies.extend(_task_ids(sentence))
    return tuple(dict.fromkeys(dep for dep in dependencies if dep != task_id))


def read_task_graph(repo: Path, ref: str) -> TaskGraph:
    files = git.run(repo, "ls-tree", "-r", "--name-only", ref, "specs", "evidence").decode().splitlines()
    specs = [m for path in files if (m := SPEC_FILE.fullmatch(path))]
    exits: dict[int, str] = {}
    releases: set[int] = set()
    seen_ids: set[str] = set()
    for m in specs:
        rel, tid, slug = int(m[1]), m[2], m[3]
        if tid in seen_ids:
            raise ValueError(f"duplicate spec for {tid}")
        seen_ids.add(tid)
        releases.add(rel)
        if EXIT_SLUG.search(slug):
            if rel in exits:
                raise ValueError(f"multiple exit specs in R{rel}: {exits[rel]}, {tid}")
            exits[rel] = tid
    if releases:
        lowest = min(releases)
        for rel in sorted(releases):
            if rel > lowest and (rel - 1) not in exits:
                raise ValueError(f"missing exit spec in R{rel - 1} required to gate R{rel}")
    tasks = {}
    for spec in specs:
        release, task_id, _ = spec.groups()
        path = spec[0]
        dependencies = depends_on((git.show(repo, ref, path) or b"").decode(), task_id=task_id)
        prior_exit = exits.get(int(release) - 1)
        if prior_exit and prior_exit not in dependencies:
            dependencies += (prior_exit,)
        tasks[task_id] = Task(task_id, path, dependencies)
    exit_set = frozenset(exits.values())
    reported: set[str] = set()
    for path in files:
        ev = EVIDENCE_REPORT.fullmatch(path)
        if not ev:
            continue
        tid = ev[2]
        if tid in exit_set:
            content = (git.show(repo, ref, path) or b"").decode(errors="replace")
            if _exit_accepted(content):
                reported.add(tid)
        else:
            reported.add(tid)
    return TaskGraph(tasks, reported, exit_tasks=exit_set)
