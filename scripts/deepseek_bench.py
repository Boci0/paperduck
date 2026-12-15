"""Offline DeepSeek request replay. No keys, files from the user's project or real tools.

Compare identical scripted jobs at every effort. Prompt tokens are an ASCII
JSON length proxy (4 chars/token). Only the exact prefix of the preceding
request is credited. Reasoning counts are scenario inputs, not measurements.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.tools import ai_assist as ai
from src.tools.ai_tools import TOOL_SPECS

_, URL, MODEL = ai.PRESETS["deepseek"]
THOUGHT = {"off": 0, "low": 128, "high": 512, "max": 1024}


class Fixture:
    specs = [s for s in TOOL_SPECS if s["function"]["name"] == "read_file"]

    def __init__(self, steps, level):
        self.steps = steps
        self.level = level
        self.previous = ""
        self.reads = 0
        self.budget = 0

    def run(self, name, args):
        assert name == "read_file"
        self.reads += 1
        return args["path"] + "\n" + ("def example(): return 42\n" * 64)

    def request(self, url, key, path, body, *args, **kwargs):
        assert body["thinking"]["type"] == ("disabled" if self.level == "off" else "enabled")
        if self.level != "off":
            assert body["reasoning_effort"] == self.level
        wire = json.dumps([body.get("tools"), body["messages"]], separators=(",", ":"))
        prompt = (len(wire) + 3) // 4
        hit = len(os.path.commonprefix([self.previous, wire])) // 4
        self.previous = wire
        thought = THOUGHT[self.level]
        self.budget += ai._billable(prompt - hit, hit, thought + 32)
        msg = {"role": "assistant", "content": "Summary."}
        if thought:
            msg["reasoning_content"] = "plan" * thought
        if self.reads < self.steps and body.get("tools") and body.get("tool_choice") != "none":
            msg.update(content=None, tool_calls=[{"id": f"c{self.reads}", "type": "function", "function": {
                "name": "read_file", "arguments": json.dumps({"path": f"module{self.reads}.py"})}}])
        return {"model": MODEL, "choices": [{"message": msg, "finish_reason": "tool_calls" if msg.get("tool_calls") else "stop"}],
                "usage": {"prompt_tokens": prompt, "prompt_cache_hit_tokens": hit, "completion_tokens": thought + 32,
                          "completion_tokens_details": {"reasoning_tokens": thought}}}


def replay(steps, level):
    host = Fixture(steps, level)
    messages = [{"role": "system", "content": ai.SYSTEM_PROMPT},
                {"role": "user", "content": f"Review {steps} modules and summarize them."}]
    with patch.object(ai, "_request", host.request):
        reply = ai._post(URL, "fixture", MODEL, messages, level, None, tools=True, host=host, web=False)
    assert host.reads == min(steps, ai.round_cap(level)), (steps, level, host.reads)
    assert reply.reasoning_tokens == (host.reads + 1) * THOUGHT[level]
    assert reply.cache_input_tokens == reply.prompt_tokens and reply.cached_tokens > 0
    return host.reads, reply, host.budget


WORKFLOWS = {
    "Explorer": ({"tool": "ui_action", "name": "Folder", "action": "invoke"}, {"window_title": "Folder"}),
    "Edge": ({"tool": "mouse_click", "name": "Confirm"}, {"window_title": "Done"}),
    "Editor": ({"tool": "type_text", "text": "Suffix"}, {"text": "sampleSuffix"}),
}


def workflow(name, verified):
    """Replay fixed tool traces. Frame counts include the images resent with history."""
    action, expected = WORKFLOWS[name]
    tool, args = action["tool"], {k: v for k, v in action.items() if k != "tool"}
    calls = ([("screen_map", {}), ("computer_batch", {"steps": [action], "expect": expected})]
             if verified else [("screen_map", {}), (tool, args), ("screen_map", {}), ("screen_map", {})])
    host = Fixture(len(calls), "low")
    host.specs = [s for s in TOOL_SPECS if s["function"]["name"] in {"screen_map", "computer_batch", tool}]
    frames = []
    pending = []

    def request(url, key, path, body, *a):
        frames.append(sum(part.get("type") == "image_url" for msg in body["messages"]
                          if isinstance(msg.get("content"), list) for part in msg["content"]))
        data = host.request(url, key, path, body, *a)
        if host.reads < len(calls):
            fn = data["choices"][0]["message"]["tool_calls"][0]["function"]
            fn["name"], params = calls[host.reads]
            fn["arguments"] = json.dumps(params)
        return data

    def run(tool_name, params):
        assert (tool_name, params) == calls[host.reads]
        host.reads += 1
        if tool_name == "screen_map":
            # The second look still shows the initial state, the third shows completion.
            pending.append("data:image/png;base64," + ("AAAA" if host.reads < 4 else "BBBB"))
            return "Screen mapped"
        return "Verified: " + str(expected) if verified else "Action dispatched"

    host.run = run
    host.take_image = lambda: pending.pop() if pending else ""
    with patch.object(ai, "_request", request):
        reply = ai._post(URL, "fixture", MODEL, [{"role": "user", "content": name}], "low", None,
                         tools=True, host=host, web=False)
    assert host.reads == len(calls) and reply.text == "Summary."
    return frames, reply.reasoning_tokens


def map_replay(return_to_first=False, *, trimmed=False):
    """Count map text on the final request, excluding the rest of the prompt."""
    host = Fixture(4 if return_to_first else 3, "low")
    host.specs = [s for s in TOOL_SPECS if s["function"]["name"] == "screen_map"]
    original = "".join(f"#{i} Button Item {i}\n" for i in range(150))
    maps = [original, original, original.replace("Item 75", "Done 75")]
    if return_to_first:
        maps.append(original)
    sent = []

    def request(url, key, path, body, *args):
        sent[:] = [m["content"] for m in body["messages"] if m["role"] == "tool"]
        if len(sent) in (1, 3):
            assert maps[len(sent) - 1] in sent[-1]
        data = host.request(url, key, path, body, *args)
        for call in data["choices"][0]["message"].get("tool_calls", []):
            call["function"].update(name="screen_map", arguments="{}")
        return data

    def run(name, params):
        assert name == "screen_map"
        host.reads += 1
        return maps[host.reads - 1]

    host.run = run
    with patch.object(ai, "_request", request):
        ai._post(URL, "fixture", MODEL, [{"role": "user", "content": "Inspect controls"}],
                 "low", None, tools=True, host=host, web=False)
    if return_to_first:
        if trimmed:
            assert original in sent[3] and original not in sent[0]
        else:
            assert "Map unchanged" in sent[3]
    assert len(sent) == len(maps) and "Map unchanged" in sent[1]
    return sum(map(len, maps)), sum(map(len, sent))


if __name__ == "__main__":
    print("Simulated return to first map, raw and sent:", *map_replay(True))
    print("Simulated final map characters, raw and sent:", *map_replay())
    print("Synthetic prefix and token estimates only. Reasoning tokens per request:", THOUGHT)
    print("goal effort cap reads prefix% reasoning budget_used")
    for goal in (1, 8, 45):
        for effort in ai.thinking_levels(URL, MODEL):
            reads, result, budget = replay(goal, effort)
            print(goal, effort, ai.round_cap(effort), reads, result.cache_rate, result.reasoning_tokens, budget)

    print("Scripted workflow: requests, cumulative image parts, fixture reasoning tokens")
    for name in WORKFLOWS:
        for verified in (False, True):
            frames, thought = workflow(name, verified)
            print(name, "verified batch" if verified else "separate checks", len(frames), sum(frames), thought)
