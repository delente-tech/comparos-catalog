"""Phase 5, step 2: the AI places the raw rows the rules couldn't map.

It only fills keys that are still empty, only from the given rows (never from its own
knowledge), and its answers pass through the same type/unit normalization as rules.
"""
from __future__ import annotations

import json
from typing import Optional

from core.ai import AIClient
from core.cleaner import CleanResult, KeySchema, RuleCleaner

SYSTEM = """You map phone specification rows to a fixed CMS key schema.
Rules:
- Use ONLY the given rows. Never add facts that are not in them. If unsure, leave it out.
- Only use section and key names that appear in the schema. Never invent keys.
- Only fill keys listed as empty.
- type "number": the value is the bare number in the schema's unit (e.g. "7500" for 7500 mAh,
  "6.59" for 6.59 inch). If the row gives another unit, convert only when exact.
- type "text": copy the row's wording, shortened only by removing repetition.
- One row may fill several keys; several rows may be needed for one key.
Reply with JSON: {"specs": {"<section>": {"<key>": "<value>"}}, "unplaced": ["<row label>", ...]}
"unplaced" lists the labels of rows that fit no empty key."""


def schema_for_prompt(schema: KeySchema, res: CleanResult) -> dict:
    out = {}
    for sec, v in schema.sections.items():
        keys = {}
        for key, m in v["keys"].items():
            if m.get("fill") is False or res.get(sec, key):
                continue
            keys[key] = {"label": m["label"], "type": m["type"],
                         **({"unit": m["unit"]} if m.get("unit") else {}),
                         **({"priority": True} if m.get("priority") else {})}
        if keys:
            out[sec] = keys
    return out


def ai_fill(res: CleanResult, rule: RuleCleaner, client: AIClient, *, product: str,
            context_rows: Optional[list] = None) -> str:
    """Fill `res` from res.unmapped with the AI. Returns the provider label used.
    Raises core.ai.AIUnavailable when no provider answers."""
    user = json.dumps({
        "product": product,
        "rows_to_place": res.unmapped,
        "already_filled_for_context": context_rows or [],
        "empty_keys_schema": schema_for_prompt(rule.schema, res),
    }, ensure_ascii=False)
    data, label = client.complete_json(SYSTEM, user)

    specs = data.get("specs") if isinstance(data.get("specs"), dict) else {}
    for section, keys in specs.items():
        if not isinstance(keys, dict):
            continue
        for key, value in keys.items():
            if isinstance(value, dict):
                value = value.get("value", "")
            if rule.schema.meta(section, key) is None:
                res.problems.append(f"AI used unknown key {section}.{key}; dropped")
                continue
            rule.put(res, section, key, str(value))
    unplaced = set(map(str, data.get("unplaced") or []))
    placed_none = [r for r in res.unmapped if r["label"] in unplaced]
    res.extras.extend(placed_none)
    res.unmapped = []
    return label
