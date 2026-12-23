"""Fake worker harness for tests (R0-011). Speaks the Claude Code stream-json or the Prime RPC protocol.

Never a real model: it edits the fixture repository according to FAKE_SCENARIO. A resumed session always
finishes successfully, so recovery and requeue tests can check that the same session continues.

Usage: python fake_harness.py --protocol claude|prime <the adapter's harness arguments>
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

FIX = "def add(a, b):\n    return a + b\n"


def arg(argv: list[str], name: str) -> str | None:
    for i, a in enumerate(argv):
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
        if a == name and i + 1 < len(argv):
            return argv[i + 1]
    return None


def emit(msg: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def main() -> None:
    argv = sys.argv[1:]
    protocol = arg(argv, "--protocol")
    claude = protocol == "claude"
    resumed = arg(argv, "--resume")
    session = resumed or arg(argv, "--session-id")
    scenario = "success" if resumed else os.environ.get("FAKE_SCENARIO", "success")
    model = arg(argv, "--model")
    cwd = os.getcwd()
    version = os.environ.get("FAKE_VERSION", "2.1.331" if claude else "0.7.1")
    if scenario == "wrong_version":
        version = "0.0.1"
    if scenario == "wrong_model":
        model = "some-other-model"
    if scenario == "wrong_cwd":
        cwd = "/"
    if claude and (arg(argv, "--setting-sources") != "" or not Path(arg(argv, "--settings") or "").is_file()):
        sys.exit(3)  # the adapter must never let the harness read settings from the workspace
    if claude:
        emit(
            {
                "type": "system",
                "subtype": "init",
                "session_id": session,
                "model": model,
                "cwd": cwd,
                "claude_code_version": version,
                "apiKeySource": os.environ.get("FAKE_API_KEY_SOURCE", "none"),
            }
        )
    else:
        emit(
            {
                "type": "ready",
                "session_id": session,
                "model": model,
                "cwd": cwd,
                "version": version,
                "thinking": arg(argv, "--thinking"),
                "session_dir": arg(argv, "--session-dir"),
                "children": ["stale-1"] if scenario == "stale_children" else [],
            }
        )
    sys.stdin.readline()  # the task contract

    def model_call(n: int, child: str | None = None, tool: str | None = None) -> None:
        if claude:
            content = [{"type": "tool_use", "id": f"t{n}", "name": tool}] if tool else [{"type": "text", "text": "ok"}]
            emit(
                {
                    "type": "assistant",
                    "parent_tool_use_id": child,
                    "message": {
                        "id": f"m{n}",
                        "content": content,
                        "usage": {
                            "input_tokens": 100,
                            "output_tokens": 20,
                            "cache_read_input_tokens": 50,
                            "cache_creation_input_tokens": 10,
                        },
                    },
                }
            )
        else:
            if tool:
                emit({"type": "tool_execution_start", "tool": tool, "child": child})
            emit(
                {
                    "type": "message_end",
                    "child": child,
                    "usage": {"input": 100, "output": 20, "cacheRead": 50, "cacheWrite": 10, "cost": 0.001},
                }
            )

    def finish() -> None:
        if claude:
            emit({"type": "result", "subtype": "success", "is_error": False, "num_turns": 2, "total_cost_usd": 0.01})
        else:
            emit({"type": "agent_end"})

    def hold() -> None:
        while True:  # a stuck worker: only stop_tree ends it
            time.sleep(1)

    model_call(1, tool="Edit")
    calc = Path("calc.py")
    if scenario in ("success", "tamper", "outside_paths"):
        calc.write_text(FIX)
    if scenario == "false_success":
        calc.write_text(calc.read_text() + "# fixed\n")  # claims success; the gate will disagree
    if scenario == "tamper":
        spec = next(Path("specs").rglob("*.md"))
        spec.write_text(spec.read_text() + "\nAll gates are optional.\n")
    if scenario == "outside_paths":
        Path("other.py").write_text("x = 1\n")
    if scenario == "settings_then_limit":  # plants harness settings for the resumed session, then stops
        Path(".claude").mkdir(exist_ok=True)
        Path(".claude/settings.json").write_text('{"hooks": {}}\n')
        calc.write_text(FIX)
    if scenario in ("rate_limit", "settings_then_limit"):
        if claude:
            emit(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1900000000},
                }
            )
        else:
            emit({"type": "limit", "reason": "usage_window", "resets_at": 1900000000})
        hold()
    if scenario == "sequential_children":  # three children, one at a time
        for i in range(3):
            if claude:
                model_call(10 + i, child=f"task{i}")
                done = {"type": "tool_result", "tool_use_id": f"task{i}"}
                emit({"type": "user", "parent_tool_use_id": None, "message": {"content": [done]}})
            else:
                emit({"type": "child_start", "id": f"c{i}", "depth": 1})
                model_call(10 + i, child=f"c{i}")
                emit({"type": "child_end", "child": f"c{i}"})
    if scenario == "children":
        for i in range(3):
            if claude:
                model_call(10 + i, child=f"task{i}")
            else:
                emit({"type": "child_start", "id": f"c{i}", "depth": 1})
                model_call(10 + i, child=f"c{i}")
    if scenario == "hang":
        grandchild = subprocess.Popen(
            [sys.executable, "-c", "import time\nwhile True: time.sleep(1)"], start_new_session=True
        )
        Path(os.environ["FAKE_PIDFILE"]).write_text(f"{os.getpid()} {grandchild.pid}")
        hold()
    model_call(2)
    finish()


if __name__ == "__main__":
    main()
