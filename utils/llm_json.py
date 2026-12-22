"""
Tolerant parsing of JSON that a model was asked to return.

Every agent prompts for "ONLY valid JSON", and the model mostly complies — but
it occasionally wraps the payload in a ```json fence or adds a sentence of
preamble. A bare json.loads() then throws away an answer that was paid for.
This strips fences and, failing a direct parse, decodes the first JSON value
that starts at a '{' or '['.

A list cut off by max_tokens ('[{...}, {...}, {"te') is repaired to the
complete objects before the cut, rather than returning the first inner
object (which callers would read as "no list", losing every claim).
"""

import json

from db.clean_text import storable

_DECODER = json.JSONDecoder()


def parse_llm_json(text: str):
    """Parse the JSON value in a model response, with text that can be stored. Raises
    ValueError if there is none."""
    return storable(_parse(text))


def _parse(text: str):
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
        if raw.rstrip().endswith("```"):
            raw = raw.rstrip()[:-3]
        raw = raw.strip()
    try:
        return json.loads(raw)
    except ValueError:
        pass
    skip_objects_before = -1
    for i, ch in enumerate(raw):
        if ch == "{" and i < skip_objects_before:
            continue  # an object inside a truncated list is not the answer
        if ch in "[{":
            try:
                value, _ = _DECODER.raw_decode(raw, i)
                return value
            except ValueError:
                pass
            if ch == "[" and raw[i + 1:].lstrip().startswith("{"):
                repaired = _repair_truncated_list(raw, i)
                if repaired is not None:
                    return repaired
                skip_objects_before = len(raw)
    raise ValueError("No JSON value found in model output")


def _repair_truncated_list(raw: str, start: int, max_tries: int = 64):
    """The longest prefix of raw[start:] ending at a '}' that parses as a list once
    closed with ']', or None."""
    end = len(raw)
    for _ in range(max_tries):
        end = raw.rfind("}", start, end)
        if end < 0:
            return None
        try:
            value = json.loads(raw[start:end + 1] + "]")
        except ValueError:
            continue
        if isinstance(value, list):
            return value
    return None
