"""Deterministic test adapter. Spends nothing and calls no network; keeps tests and smoke runs reproducible."""

import hashlib
import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

from presence_core.ai.gateway import UNAVAILABLE, AdapterCall, AdapterResult, Grade, Measure, Operation, Usage


class FakeAdapter:
    def __init__(self, outputs: Mapping[Operation, Any] | None = None) -> None:
        self.outputs = dict(outputs or {})
        self.calls: list[AdapterCall] = []

    def invoke(self, call: AdapterCall) -> AdapterResult:
        self.calls.append(call)
        text = json.dumps(call.inputs, sort_keys=True, default=str)
        digest = hashlib.sha256(text.encode()).hexdigest()[:12]
        output = self.outputs.get(call.operation, f"fake:{call.operation}:{digest}")
        return AdapterResult(
            output=output,
            usage=Usage(
                input_tokens=Measure(len(text.split()), Grade.D),  # word count, an estimate
                output_tokens=Measure(len(str(output).split()), Grade.D),
                provider_cache_read_tokens=UNAVAILABLE,
                provider_cache_write_tokens=UNAVAILABLE,
                harness_cache_tokens=UNAVAILABLE,
                cost_usd=Measure(Decimal(0), Grade.A),  # exact: the fake is free
                model_calls=Measure(1, Grade.A),
                tool_calls=Measure(0, Grade.A),
            ),
        )
