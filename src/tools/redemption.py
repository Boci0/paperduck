"""Local recognition of redemption receipts. Never interpret arbitrary page prose as success."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

_RECEIPTS = {
    "redeemed": r"(?:(?:redemption|redeem) successful|(?:code |reward )?(?:successfully redeemed|redeemed successfully)|berjaya ditebus)",
    "expired": r"(?:(?:this )?(?:redemption |gift |promo )?code (?:has |is )?expired|expired code|kod (?:telah )?tamat tempoh)",
    "already used": r"(?:(?:this )?(?:redemption |gift )?code (?:has |was |is )?already (?:been )?(?:used|redeemed)|already redeemed|kod (?:telah |sudah )?digunakan)",
    "invalid": r"(?:invalid (?:redemption |gift |promo )?code|(?:this )?(?:redemption |gift )?code (?:is )?invalid|kod tidak sah)",
}


def receipt(lines: list[str]) -> str:
    """An empty string means no recognized result yet. Conflicting evidence is never a win."""
    normalized = {" ".join(line.casefold().split()).strip(" .!") for line in lines}
    matches = [status for status, pattern in _RECEIPTS.items()
               if any(re.fullmatch(pattern, text) for text in normalized)]
    return matches[0] if len(matches) == 1 else "ambiguous" if matches else ""


def fingerprint(text: str) -> bytes:
    return hashlib.sha256(text.strip().casefold().encode("utf-8")).digest()


def submission(steps: list[dict]) -> bytes | None:
    """One plain item immediately followed by one submission. No multi-submit shortcuts."""
    if len(steps) < 2:
        return None
    entry, last = steps[-2:]
    text = entry.get("text")
    if (entry["tool"] not in ("type_text", "paste_text") or entry.get("html")
            or not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", text)):
        return None
    for step in steps[:-2]:
        if step["tool"] == "press_key" and str(step.get("keys")).lower() in ("ctrl+a", "backspace", "delete"):
            continue
        if step["tool"] not in ("mouse_click", "wait", "wait_for_ui"):
            return None
    if ((last["tool"] == "mouse_click" and not last.get("double") and last.get("button", "left") == "left")
            or (last["tool"] == "ui_action" and last.get("action") == "invoke")
            or (last["tool"] == "press_key" and str(last.get("keys")).lower() == "enter")):
        return fingerprint(text)
    return None


@dataclass
class Redemptions:
    """Per answer. Only digests, ordinal positions and outcomes are retained."""
    items: dict[bytes, str] = field(default_factory=dict)

    def duplicate(self, steps: list[dict]) -> str:
        for step in steps:
            tool = step.get("tool")
            value = (step.get("value") if tool == "ui_action" and step.get("action") == "set_value"
                     else step.get("text") if tool in ("paste_text", "type_text") else None)
            if isinstance(value, str):
                key = fingerprint(value)
                if key in self.items:
                    return (f"error: item {list(self.items).index(key)+1} already attempted ({self.items[key]}). "
                            "Do not resubmit. Continue with the next unattempted item.")
        return ""

    def report(self) -> str:
        return "Items in submission order: " + ", ".join(f"{i} {s}" for i, s in enumerate(self.items.values(), 1))
