"""Hidden verifier for seed-001-slugify. Never shown to the worker; the runner checks its SHA-256 first.

Usage: python -I verify.py <solution.py>, with a one-time nonce on stdin. Prints the pass line only if every case
passes; the nonce is read before the solution is imported, so a solution that exits early cannot fake a pass.
"""

import importlib.util
import sys

CASES = {
    "Hello, World!": "hello-world",
    "  Crème brûlée  ": "creme-brulee",
    "a--b__c": "a-b-c",
    "Ünïcödé 2026": "unicode-2026",
    "---": "",
    "": "",
    "日本語 text": "text",
    "MiXeD123case": "mixed123case",
}

nonce = sys.stdin.readline().strip()
spec = importlib.util.spec_from_file_location("solution", sys.argv[1])
if spec is None or spec.loader is None:
    sys.exit(2)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
for given, expected in CASES.items():
    got = module.slugify(given)
    if got != expected:
        print(f"case {given!r}: expected {expected!r}, got {got!r}", file=sys.stderr)
        sys.exit(1)
print(f"presencebench:pass:{nonce}")
