"""PresenceBench runner skeleton (R0-007, docs/ai/presencebench.md, benchmarks/presencebench/README.md).

The worker sees only the task prompt. The hidden verifier is pinned by SHA-256 and runs in a separate process.
"""

import hashlib
import json
import platform
import re
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from presence_core.ai.gateway import EVALUABLE, Gateway, Operation, RunContext, RunUsage
from presence_core.ai.models import EvaluationRun, ExecutionProfile

TASKS_DIR = Path(__file__).resolve().parents[4] / "benchmarks" / "presencebench" / "tasks"
_FENCE = re.compile(r"^```[a-z]*\n(.*?)\n```\s*$", re.DOTALL)


@dataclass(frozen=True)
class BenchTask:
    path: Path
    meta: dict[str, Any]
    prompt: str

    @property
    def verifier(self) -> Path:
        return self.path / str(self.meta["verifier"])


def load_task(path: Path) -> BenchTask:
    meta = json.loads((path / "task.json").read_text())
    task = BenchTask(path, meta, (path / meta["prompt_file"]).read_text())
    if hashlib.sha256(task.verifier.read_bytes()).hexdigest() != meta["verifier_sha256"]:
        raise ValueError(f"verifier of {meta['id']} does not match its pinned SHA-256; refusing to run")
    return task


def verify(task: BenchTask, output: str) -> bool:
    """Run the hidden verifier on the output in a separate, isolated process."""
    source = m.group(1) if (m := _FENCE.match(output.strip())) else output
    nonce = secrets.token_hex(16)
    # shortcut: generated code runs as this user with a timeout only; run it in the R0-012 sandbox before any
    # real (non-fake) worker output is verified.
    with tempfile.TemporaryDirectory() as tmp:
        solution = Path(tmp) / "solution.py"
        solution.write_text(source)
        try:
            done = subprocess.run(  # noqa: S603 (fixed interpreter and verifier path)
                [sys.executable, "-I", str(task.verifier), str(solution)],
                input=nonce + "\n",
                capture_output=True,
                text=True,
                timeout=30,
                cwd=tmp,
                env={},
            )
        except subprocess.TimeoutExpired:
            return False
    return done.returncode == 0 and done.stdout.strip().splitlines()[-1:] == [f"presencebench:pass:{nonce}"]


def run_task(
    task: BenchTask, profile: ExecutionProfile, gateway: Gateway, ctx: RunContext, trial: int = 1
) -> EvaluationRun:
    """One trial. Returns an unsaved EvaluationRun; the caller saves it as the platform role."""
    limits = task.meta["limits"]
    started_at, started = datetime.now(UTC), time.monotonic()
    result = gateway.call(
        profile,
        Operation(task.meta["operation"]),
        {"system": task.meta["system_prompt"], "prompt": task.prompt},
        ctx,
        max_output_tokens=limits["max_output_tokens"],
        timeout_seconds=limits["max_seconds"],
        statuses=EVALUABLE,
    )
    wall = time.monotonic() - started
    usage = result.usage
    failure = ""
    if wall > limits["max_seconds"]:
        failure = "time_limit"
    elif usage.output_tokens.value is not None and usage.output_tokens.value > limits["max_output_tokens"]:
        failure = "token_limit"
    elif usage.cost_usd.value is not None and Decimal(usage.cost_usd.value) > Decimal(limits["max_cost_usd"]):
        failure = "cost_limit"
    elif not verify(task, str(result.output)):
        failure = "verifier_failed"
    model, harness = profile.model, profile.harness
    return EvaluationRun(
        task_id=task.meta["id"],
        task_version=task.meta["version"],
        verifier_sha256=task.meta["verifier_sha256"],
        profile=profile,
        profile_revision=profile.revision,
        identity={
            "model": {"provider": model.provider, "id": model.provider_model_id, "version": model.version or None},
            "harness": {"id": harness.id, "version": harness.version},
            "reasoning": profile.reasoning,
            "system_prompt_sha256": hashlib.sha256(task.meta["system_prompt"].encode()).hexdigest(),
            "context_strategy": profile.context_strategy,
            "tools": [],
            "task": {"id": task.meta["id"], "version": task.meta["version"], "set": task.meta["set"]},
            "trial": trial,
            "environment": {"python": platform.python_version(), "platform": platform.system()},
        },
        trial=trial,
        success=not failure,
        failure_reason=failure,
        usage=RunUsage(worker_parent=usage).to_json(),
        wall_seconds=round(wall, 3),
        started_at=started_at,
        finished_at=datetime.now(UTC),
    )
