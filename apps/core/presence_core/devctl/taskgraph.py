"""The task graph, read from the task contracts at a pinned commit (never from a worker's workspace)."""

import re
from dataclasses import dataclass
from graphlib import TopologicalSorter
from pathlib import Path

from presence_core.devctl import git

TASK_ID = re.compile(r"R\d-\d{3}")
SPEC_FILE = re.compile(r"specs/(R\d)/(R\d-\d{3})-[^/]+\.md")


@dataclass(frozen=True)
class Task:
    id: str
    path: str
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class TaskGraph:
    tasks: dict[str, Task]
    reported: set[str]  # tasks whose implementation report is merged: dependencies already satisfied

    def order(self) -> list[str]:
        """Topological order; raises graphlib.CycleError on a cycle."""
        return list(
            TopologicalSorter({t.id: set(t.depends_on) & self.tasks.keys() for t in self.tasks.values()}).static_order()
        )


def depends_on(text: str) -> tuple[str, ...]:
    """Task IDs listed under the contract's "## Depends on" heading."""
    m = re.search(r"^## Depends on\s*$(.*?)(?=^## |\Z)", text, re.M | re.S)
    return tuple(dict.fromkeys(TASK_ID.findall(m.group(1)))) if m else ()


def read_task_graph(repo: Path, ref: str) -> TaskGraph:
    files = git.run(repo, "ls-tree", "-r", "--name-only", ref, "specs", "evidence").decode().split()
    tasks = {}
    for path in files:
        m = SPEC_FILE.fullmatch(path)
        if m:
            tasks[m.group(2)] = Task(m.group(2), path, depends_on((git.show(repo, ref, path) or b"").decode()))
    reported = {p.split("/")[2] for p in files if re.fullmatch(r"evidence/R\d/R\d-\d{3}/report\.md", p)}
    return TaskGraph(tasks, reported)
