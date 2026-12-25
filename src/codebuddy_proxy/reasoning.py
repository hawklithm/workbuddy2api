"""Per-request, per-choice reasoning snapshot-to-delta normalization.

Buddy Switch ebcaead protocol/reasoning.rs defines prefix snapshots and true
deltas. No fuzzy substring matching: an unrelated fragment is real output.
"""
from __future__ import annotations
from copy import deepcopy


class ReasoningLoopGuard:
    """Detect only sustained exact cycles in a single reasoning-only SSE stream."""

    WINDOW = 8192
    MAX_PERIOD = 1024
    MIN_CYCLES = 32
    MIN_DELTAS = 64
    CHECK_INTERVAL = 256

    def __init__(self):
        self.tail = ''
        self.deltas = 0
        self.unchecked = 0
        self.disabled = False

    def feed(self, data):
        """Never interrupt answers, tools, multiple choices or unfamiliar delta formats."""
        if self.disabled:
            return
        choices = data.get('choices')
        if choices == []:
            return
        if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
            self.disabled = True
            return
        choice = choices[0]
        delta = choice.get('delta')
        if (choice.get('index', 0) != 0 or choice.get('finish_reason') is not None
                or not isinstance(delta, dict) or any(value for key, value in delta.items()
                if key not in ('role', 'reasoning_content', 'reasoning'))):
            self.disabled = True
            return
        fragment = delta.get('reasoning_content') or delta.get('reasoning')
        if not isinstance(fragment, str) or not fragment:
            return
        limit = self.MIN_CYCLES * self.MAX_PERIOD
        self.tail = (self.tail + fragment[-limit:])[-limit:]
        self.deltas += 1
        self.unchecked += len(fragment)

    def period(self):
        """Check once per 256 new characters, at a complete SSE event boundary."""
        if (self.disabled or len(self.tail) < self.WINDOW or self.deltas < self.MIN_DELTAS
                or self.unchecked < self.CHECK_INTERVAL):
            return None
        self.unchecked = 0
        # A second occurrence of this long prefix must overlap the first one.
        # Verify the remaining suffix too, so even one differing character vetoes it.
        window = self.tail[-self.WINDOW:]
        size = window.find(window[:-self.MAX_PERIOD], 1)
        if size < 1 or len(self.tail) < self.MIN_CYCLES * size:
            return None
        sample = self.tail[-max(self.WINDOW, self.MIN_CYCLES * size):]
        if sample[size:] == sample[:-size] and sample[:size].strip():
            return size
        return None


class ReasoningNormalizer:
    def __init__(self):
        self.sent: dict[int, str] = {}
        self.roles: set[int] = set()

    def normalize(self, chunk: dict) -> dict | None:
        if chunk.get("error") or "choices" not in chunk:
            return chunk
        result = deepcopy(chunk)
        meaningful = result.get("usage") is not None
        for position, choice in enumerate(result.get("choices") or []):
            index = choice.get("index", position)
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                meaningful = meaningful or bool(choice.get("finish_reason"))
                continue
            if not delta.get("tool_calls"):
                delta.pop("tool_calls", None)
            for key in ("extra_fields", "function_call"):
                if delta.get(key) is None:
                    delta.pop(key, None)
            if delta.get("refusal") == "":
                delta.pop("refusal")
            if "reasoning_content" not in delta and isinstance(delta.get("reasoning"), str):
                delta["reasoning_content"] = delta.pop("reasoning")
            fragment = delta.get("reasoning_content")
            if isinstance(fragment, str):
                sent = self.sent.get(index, "")
                added = fragment[len(sent):] if fragment.startswith(sent) else ("" if sent.startswith(fragment) else fragment)
                if added:
                    self.sent[index] = sent + added
                    delta["reasoning_content"] = added
                    if delta.get("content") == "":
                        delta.pop("content")
                else:
                    delta.pop("reasoning_content", None)
            useful = any(delta.get(key) for key in ("role", "content", "reasoning_content", "tool_calls", "function_call", "refusal"))
            if useful and index not in self.roles and not delta.get("role"):
                delta["role"] = "assistant"
            if delta.get("role"):
                self.roles.add(index)
            meaningful = meaningful or useful or bool(choice.get("finish_reason"))
        return result if meaningful else None


def reasoning_tokens(usage: dict | None) -> int:
    usage = usage or {}
    return ((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
            or usage.get("completion_thinking_tokens") or 0)
