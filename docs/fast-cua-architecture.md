# Paperduck Fast CUA Architecture & Competitive Report (vs. OpenAI Skydive)

**Last Updated:** 2026-12-19  
**Paperduck Baseline:** v3.3.3, with v3.4.0-beta.1 in development (Windows 10/11, Python 3.12, PyQt6 6.12)  
**Purpose:** Living architectural blueprint and competitive reference for evolving Paperduck into a fast, low-cost, high-reliability Windows desktop agent.

> **Instructions for Future Sessions:** Read Section 1 (Current Codebase Blueprint) before modifying the AI loop, tool host, perception, or computer-use stack. When you ship a change, refactor a module boundary, benchmark latency/cost, or discover a new model/repo, update **Section 1 (Current Blueprint)**, **Section 5 (Implementation Tasks)**, and **Section 7 (Session Learning & Benchmark Log)** so this document stays synchronized with the code.

> **Engineering review, 18 December 2026.** Section 5 sets the implementation order. The original diagram and Sections 2 and 3 are research leads. Competitor details, prices, model availability, comparative scores and speed estimates have not been independently verified. Section 4 mixes code constants with estimates. Only reproducible measurements belong in the benchmark log.

![Paperduck Fast CUA Architecture](images/fast-cua-blueprint.png)

---

## 1. Current Paperduck Codebase Blueprint & Design Intentions

### 1.1 Design Intentions & Non-Negotiable Invariants
1. **Lightweight Windows-Native Companion:** `< 1%` idle CPU, ~60 MB private RAM idle. Heavy helpers (`warm_ps`, MCP servers, local models) start strictly on first use and exit on idle. No external asset files, no telemetry.
2. **Prefix-Cache Stability:** Tool specs in `AiToolHost` are append-only (`activate_groups`, `activate_mcp`) and images are stripped from replay wire (`_wire_without_images`) so provider prompt caches stay hot across turns.
3. **Fail-Closed Safety & Privacy:** Destructive commands, external-content prompt injections (`OUTSIDE_GUARDED`), secret files, and typed passwords (`login_vault.typed_password_shown()`) fail closed. Every click checks window ownership (`_root_at`, `foreground_window`) and user mouse-yank (`USER_ABORT_PX = 120`).
4. **BYOK & Cheap-Model Viability:** Must work reliably with low-cost API models (Gemini Flash/Lite, DeepSeek, mini tiers, local Ollama) as well as frontier models, without locking users into a single provider or subscription.
5. **Hybrid Over Pixel-Only:** Always prefer deterministic structured interfaces (files, Python/PowerShell, Office COM, CDP, native UIA) over raw pixel clicking.

### 1.2 Current Module Architecture (Observed in v3.3.3)

```mermaid
flowchart TD
    UI["src/ui/ai_chat.py + voice_bar.py"] --> Job["AiJob (worker thread) -> ask() in src/tools/ai_assist.py"]
    Job --> Dec["src/tools/decision_model.py\n(gemini-decision-1+ pre-turn & 3-band auto-review)"]
    Job --> Host["src/ui/ai_tool_host.py\n(AiToolHost + VoiceCursor)"]
    Host --> Tools["src/tools/ai_tools.py\n(26 CORE_TOOL_NAMES + lazy TOOL_GROUPS)"]
    Host --> Comp["src/tools/computer.py\n(Win32 SendInput + UIA via warm_ps)"]
    Host --> Warm["src/tools/warm_ps.py\n(Warm PowerShell workers: uia, ocr, password, login)"]
    Host --> CDP["src/tools/browser_cdp.py\n(Stdlib loopback CDP WebSocket)"]
    Host --> Skill["src/tools/skill_crystallize.py\n(Markdown SkillDraft only)"]
    UI --> Live["src/tools/voice_live_stt.py\n(Stdlib _TlsWebSocket -> Gemini Live STT)"]
```

| Module | Current Responsibility (v3.3.3) | Already Built (Strengths) | Exact Gap vs. Target Blueprint |
| :--- | :--- | :--- | :--- |
| [src/tools/ai_assist.py](../src/tools/ai_assist.py) | Provider layer (`/chat/completions`, Claude `/v1/messages`, Gemini `gemini_messages`), agent loop (`ask`), retries, compaction, `_UIRecovery`, prefix-cache `keep_wire` | Multi-provider native support, streaming text preview, prompt-cache replay, auto-compaction, round pacing (`round_cap`, `budget_left`) | Stateless HTTP turn-by-turn loop; no streaming line-by-line action dispatch; no Planner+Executor dual-model routing |
| [src/tools/decision_model.py](../src/tools/decision_model.py) | Calibrated Gemini Decisions API (`POST /v1beta/decisions`, `gemini-decision-1` + auto-discovery of `v2+`), `SafeguardPolicy` | Zero-output-token ~600ms 3-band auto-mode ladder (`allow` / `ask` / `escalate`); policy hooks already declared for `effort_routing`, `model_routing`, `tool_prewarm`, `visual_gate` | Currently focused on Gemini safety/routing; not yet wired for fast post-action batch verification or local Ollama logprob fallback |
| [src/ui/ai_tool_host.py](../src/ui/ai_tool_host.py) | Thread marshaling (worker <-> Qt), approvals, `grab_screen`, `_map`, `_batch`, `VoiceCursor`, `state_anchor`, `prewarm_groups`, `changed_region` / `diff_note`, `detect_toolbar_icons` | Parallel UIA+OCR in `_map`, Set-of-Mark `#id` overlays (`render_screen_overlay`), pixel-diff helpers (`_rgb32_bytes`, `spot_changed`), CDP auto-prewarm (`discover_cdp_ports`) | `grab_screen` toggles `exclude_from_capture` + 30/180ms `QTimer` every frame; `_map` runs OCR even when UIA/CDP is rich; `state_anchor()` tracks coding state only (no GUI/window/tab state); no click-through desktop Show Mode overlay |
| [src/tools/ai_tools.py](../src/tools/ai_tools.py) | Tool schemas (`TOOL_SPECS`, `CORE_TOOL_NAMES`, `TOOL_GROUPS`), file/code/shell/process tools, `parse_boxes`, `resolve_target`, `computer_action` | Rich coding/file/archive/Office/shell surface, `parse_boxes` dedup + `#id` indexing, `destructive_reason` guards | **26 tools always loaded in `CORE_TOOL_NAMES`** (overloads weak models on simple desktop/browser tasks); lacks fat self-healing intent tools (`click_target(label)`) |
| [src/tools/computer.py](../src/tools/computer.py) | Win32 `SendInput` mouse/keyboard (`click`, `drag`, `glide`, `type_text`, `press`), window helpers, `exclude_from_capture`, `click_through`, UIA calls | Mouse-yank abort (`USER_ABORT_PX`), window/root verification before each click, `glide` visible approach, `click_through` helper already exists | Fixed sleeps (`_move` 50ms, `click` 30+60ms, `type_text` 8ms/char = 800ms/100 chars); UIA (`ui_elements`, `uia_action`) delegates through `warm_ps` PowerShell IPC |
| [src/tools/warm_ps.py](../src/tools/warm_ps.py) | Persistent idle-timeout (`90s`) `powershell.exe` JSON-pipe workers (`uia`, `ocr`, `password`, `login`) | Avoids cold 0.5s PowerShell start on repeat calls; exits cleanly when idle | Still pays 300ms to 1,200ms IPC + .NET/BMP serialization per `screen_map` and ~61 MB RAM; replaceable with in-process COM `IUIAutomation` + `winrt-Windows.Media.Ocr` |
| [src/tools/browser_cdp.py](../src/tools/browser_cdp.py) | Stdlib loopback CDP bridge (`127.0.0.1` ports `9222, 9223, 9229, 9333`) with RFC 6455 `_CdpSocket` | Zero dependencies, private-tab/password blocking, instant DOM read/click/type/eval | Requires browser started with remote debugging port; needs smoother opt-in launch/attach UX so it becomes the default web path |
| [src/tools/voice_live_stt.py](../src/tools/voice_live_stt.py) | Stdlib `_TlsWebSocket` + `_LiveSpeakerSession` (`GeminiLiveTranscriber`) | Proven zero-dependency TLS WebSocket client talking directly to Gemini Live | Audio-STT only today; can be extended into a diff-gated multimodal Live Co-Pilot session (audio + changed window frames + async tool calls) |
| [src/tools/skill_crystallize.py](../src/tools/skill_crystallize.py) | `draft_skill_from_run` -> `SkillDraft` | Automatically filters failed steps and scrubs secrets into clean Markdown skills | Outputs prose Markdown only; does not yet compile executable deterministic UIA/CDP/hotkey replay scripts with `expect` fallbacks |

---

### 1.3 What beta 1 builds on

`screen_context.py` matches the current request locally. Chat and reviewed Auto actions use per-turn hints for the relevant foreground window, named desktop window or attached tab. For ordinary browsers, accessible TabItem labels can identify a candidate but cannot prove what the page says. Automatic voice answers remain tool-free. With explicit Open apps permission, one matched source can supply evidence. This window still limits visual answers to a pinned app.

For `save_file`, Qt only selects the destination. The worker stages a UTF-8 file with direct overwrite disabled. It checks the original answer and deadline before commit and compares the final bytes before publishing a saved-file card. A failed readback can mean a committed file exists. Inspect it before retrying.

The host already supports named targets, direct UIA invocation, concurrent UIA and OCR, batch waits and local `expect` checks. All three provider loops share `_UIRecovery`. Extend those paths before adding more tools. The browser bridge requires an attached tab. Never assume the front browser is that tab.

Beta 1 scopes OCR and visual settling in `wait_for_ui` and batch expectations to the foreground window rectangle. Failure to crop yields no evidence. The crop samples visible pixels and can include overlays. A changed window handle or title/dialog state restarts settling. Recovery compares equivalent click and Invoke requests, including explicit defaults and normalized labels, plus parsed keyboard shortcuts. Before dispatch, the host associates map IDs, points and exact names only when they identify a unique named UIA control in the mapped foreground window. The guard keeps this association even if verification replaces the map. This comparison never rewrites dispatched arguments. It does not equate a name with an arbitrary coordinate, or infer browser tab identity from a desktop screenshot. The attached browser path separately binds the tab ID, endpoint and URL. Re-read the tab after navigation.

## 2. Competitive Landscape (Late 2026)

### 2.1 OpenAI Skydive (The Bar to Beat)
- **Model & Architecture:** Powered by GPT-6.1 Terra inside the ChatGPT desktop app. Processes a **continuous live video stream** of the desktop plus raw microphone audio tokens, enabling sub-second reactions, mid-task voice interruption, and acting while the user is still speaking.
- **Dual Modes:** *Active Execution* (cursor control) + *Show Mode* (on-screen pointers, drawings, and text overlays without hijacking the mouse).
- **Platform & Pricing:** macOS 26+ at launch (Windows "coming soon"); gated behind ChatGPT Pro (\$100 to \$500/mo) and Business Premium with strict weekly hourly caps ("Fastest" mode drops caps to ~2.7 hrs/wk because continuous video+audio burns tokens rapidly).
- **Core Weaknesses Paperduck Can Exploit:**
  1. **Windows gap:** Paperduck runs natively on Windows 10/11 today (~60 MB idle RAM, `< 1%` idle CPU).
  2. **App-speed bottleneck:** Pure GUI clicking is slow on browsers, Office documents, file ops, and code.
  3. **Token burn on repeat tasks:** Re-streams video every time a recurring workflow runs.
  4. **Privacy exposure:** Continuous full-desktop video upload is unacceptable for developers, enterprise workspaces, and password/banking screens.

### 2.2 Direct Open-Source Skydive Clones on GitHub
| Repository | Platform / License | Stack | Key Architectural Trick to Borrow |
| :--- | :--- | :--- | :--- |
| `saadkamal/opensky` | Win / Mac / Linux (MIT) | Hybrid router: Gemini Live, OpenAI Realtime, OpenRouter, or Ollama + Whisper | **~250ms local fast-path** intercepts simple desktop commands with zero LLM calls |
| `walidboulanouar/freefall` | Mac-first, Win/Linux preview (MIT) | Python + Swift menu bar; frontier APIs or Ollama (`Qwen-VL`) | **Speculative line-by-line action streaming** (executes actions while speech/generation is still streaming) + tiny **decision models** for fast yes/no checks |
| `abuzar0013/spacedive` | macOS 14+ (Swift) | Pure **Gemini Live API** (`gemini-4-live`) over persistent WebSocket + Accessibility + OCR | Hot KV cache over persistent WebSocket + native voice talkback + function calling |
| `EschatiaLabs/localdive` | Win / Mac / Linux (Apache-2.0) | 100% offline: Moonshine STT + Ollama VLM (`Qwen3-VL-2B`, "Deixis") + local TTS | Reads **first-token logprobs** from Ollama for fast binary decisions (~1.1s/step on 2B models) |

### 2.3 OSWorld SOTA Frameworks, Grounding Models & Microsoft UFO
| Project / Model | Category | Why It Matters for Paperduck |
| :--- | :--- | :--- |
| **`microsoft/UFO` (UFO2 / UFO3)** | Windows Desktop AgentOS (MIT) | Proves hybrid **UIA + WinCOM/API + Vision** beats pure GUI clicking on Windows; introduces **Picture-in-Picture (PiP)** virtual desktop isolation via Windows RDP loopback so the agent never hijacks the user's physical mouse/keyboard |
| **`simular-ai/Agent-S` (Agent S4)** | Modular CUA Framework (Apache-2.0) | Beats proprietary setups cheaply on OSWorld V2 by **decoupling planning from visual grounding** + experience memory |
| **`GUI-Actor` (3B / 7B, Microsoft)** | Coordinate-free GUI Grounder | Attention-based action head maps directly to visual patches instead of generating `(x, y)` text tokens; 7B beats 72B models on ScreenSpot-Pro with a fraction of the compute |
| **`UI-TARS` / `UI-TARS-1.5` (7B, ByteDance)** | End-to-End GUI VLM | Native pixel-to-action open weights runnable locally via Ollama/vLLM; ~47.5%+ on OSWorld |
| **`Qwen3-VL` (`GroundGUI-8B` / `Qwen3-VL-2B`)** | Open-Weight VLM Backbone | Fast, cheap local or serverless grounding; large Qwen-VL hits ~66.7% on OSWorld |
| **`THUDM/SCALE-CUA` / `OpenCUA`** | Cross-Platform Open CUA | RL-trained (`AgentRL`) cross-platform desktop models (Windows, macOS, Ubuntu, Android) |

---

## 3. 2026 Latency & Runtime Optimization Research

Key papers and repos addressing the serial `LLM -> Action -> Screenshot` bottleneck:
- **PASTE (*Act While Thinking*, Microsoft Research, Mar 2026):** Pattern-aware speculative tool execution hides tool latency by overlapping next-step execution with LLM reasoning.
- **Agent JIT Compilation (May 2026):** Dynamically compiles repeated multi-step agent plans into cached macro tools, slashing frontier LLM round-trips.
- **Speculative Actions (2025/2026) & `joelvarun/speculative-tools`:** Drop-in n-gram / proxy-model speculative pre-execution engine for LLM tool sequences with lossless rollback.
- **CPU-ARC (Nov 2026):** Verifier-gated reasoning caching that separates expensive first-time pathfinding from cheap deterministic replay.

---

## 4. Latency hypotheses and known delays in Paperduck v3.3.3

Code audit of Paperduck's current computer-use hot path identified four concrete latency drains:

| Bottleneck | Code location | Delay or estimate | Experiment |
| :--- | :--- | :--- | :--- |
| **Per-grab display-affinity churn** | `src/ui/ai_tool_host.py` (`grab_screen`, L191-L224) | Toggles `exclude_from_capture` on/off and waits `QTimer.singleShot(30/180)` on *every* frame | **0ms wait:** Keep exclusion sticky for the duration of an active computer-use run |
| **PowerShell IPC for UIA & OCR** | `src/tools/warm_ps.py` (L45-L108) + `src/ui/ai_tool_host.py` (`_map`, L2399-L2402) | 300ms to 1,200ms per `screen_map` (JSON pipe + .NET UIA + temp BMP + WinRT OCR via PowerShell) + ~61 MB RAM | **10 to 80ms:** Direct in-process Python COM `IUIAutomation` (10-30ms) + `winrt-Windows.Media.Ocr` (30-80ms); skip OCR when UIA or CDP is rich |
| **Fixed input sleeps** | `src/tools/computer.py` (`_move` L194: `50ms`, `click` L248-L250: `30ms+60ms`, `type_text` L392: `8ms/char`) | `140ms` per click; `800ms` for a 100-char string | Measure small interruptible chunks with focus checks and Stop tests. Retain guarded input for sensitive text. |
| **Stateless HTTP turn loop** | `src/tools/ai_assist.py` + `src/ui/ai_tool_host.py` | 1.5s to 4s LLM TTFT + full image re-upload on every `look -> click -> look` step | Measure model calls avoided by locally verified batches before evaluating live sessions. |

---

## 5. Implementation order and acceptance criteria

| Milestone | Work | Evidence to collect |
| --- | --- | --- |
| 3.4.0 | Reliable targeting, outcome checks, recovery and repeat prevention | Verified tasks, wrong targets, duplicate dispatches and uncertain results |
| 3.5.0 | Native UIA, selective OCR, local commands, guarded typing and capture reuse | Cold and warm latency, Stop response, idle CPU and private memory |
| 3.6.0 | Smaller relevant tool sets, optional planner and executor, escalation on failure | Compare the same tasks and provider settings, recording model calls and total cost per success |
| 3.7.0 | Inspectable local workflows and visual guidance | Test changed controls, approval boundaries, editing and deletion |
| 4.0.0 | Opt-in live assistance, interruption, optional local vision and background isolation | Verify redaction, cancellation, resource budgets and foreground isolation |

### 3.4.0 reliability work

- [x] Beta 1. Reject unrelated monitor evidence on foreground OCR and settling checks. Reset settling across windows even with identical titles.
- [x] Beta 1. Recognize equivalent click, Invoke and shortcut retries after uncertain execution or a completed batch prefix. Preserve row hints and distinct actions.
- [x] Beta 1. Add offline regressions in `tests/test_desktop_recovery.py`.
- [x] Beta 1. Track the issuing window, map generation, attached tab, dispatch count and outstanding check types for one answer. Clear them on reset. Revalidate mapped targets through approval.
- [x] Beta 1. Prefer unique exact browser matches, refuse ambiguous or covered targets and repeat the hit test after hover. Recheck the selected tab before dispatch. Stop on uncertain browser writes.
- [x] Beta 1. Record dispatched, verified, failed or uncertain outcomes in `DesktopProgress`. Validate inserted text and focus before Enter. Use `expect.new_control` when a same-window UIA receipt must be new. An ordinary `expect` only checks current state.
- [x] Beta 1. Count independent dispatches in a disposable Edge fixture with focus theft, same-title tabs, overlays, cancellation, truncation and delayed confirmation. Keep duplicate-attempt testing in the submission simulator.
- [x] Beta 1 follow-up. Verify the exact contents of direct text saves. Discard late dialog results and skip success cards for uncertain outcomes. Exercise cancellations, partial reads, Unicode and stale answers in `tests/test_verified_save.py`.
- [x] Beta 1 follow-up. Match retries across uniquely mapped UIA labels, numbered controls and unambiguous points. Preserve separate actions and avoid guessing from repeated labels.
- [ ] Later 3.4 work. Unify routing across APIs, UIA and vision, verify files saved by external applications and evaluate live provider choices. The current browser verifier requires fields with readable selection offsets. OCR-only and ambiguous targets, and arbitrary canvas controls, still need evaluation.

```mermaid
flowchart TD
    A[Complete intent] --> B[Observe and resolve target]
    B --> C[Check permission and current identity]
    C --> D[Dispatch once]
    D --> E[Check expected outcome locally]
    E -->|Verified| F[Continue]
    E -->|Uncertain| G[Inspect without repeating input]
    G -->|Unresolved| H[Stop and explain]
    G -->|Confirmed| F
```

### 3.4.0 interface quality

Treat design quality as a release criterion alongside reliability. Keep the folded paper motif, vector duck, warm yellow primary action and legible neutral surfaces. Use the shared palette, type and picker components in both themes.

1. **Open chat.** The compact header clipped status text. Beta 1 gives the duck and status their own line, places a checked-state Plan control 10 logical pixels after the model selector, and adds focus indicators to icon buttons. Check long status labels and keyboard operation at 380 and 560 logical pixels.
2. **Connect a model.** Empty fields showed Remove controls while Save looked secondary. Beta 1 shows removal only for stored keys, wraps long rows, distinguishes Save and test, and gives each key control a specific accessible name. Check both key states, validation messages and scaling.
3. **Return to chat.** Back to chat restores the draft. Keep Stop reachable during a running answer. Copy supports Enter and Space. Plan toggles with Space or a click. Permission cards use clearer headings and focus indicators while retaining the existing approval choices.
4. **Customize the desktop.** The wheel preview uses the same renderer and updates with the selected tools. The quick bar, menu header, voice controls, Interview and Customize share the paper palette, chevrons, check marks and focus treatment. Inspect both themes and dense ten-tool layouts. Physical monitor transitions and screen readers still need separate checks.

### Constraints for later milestones

Keep speculative work read-only. Partial speech or incomplete tool calls must never trigger input. Preserve approvals, cursor takeover, focus checks and password protection. Benchmark adaptive typing in small chunks before changing defaults. Skip OCR only when structured evidence answers the question. Keep fallback workers available. Reusable workflows should store reviewed steps and conditions locally, omit secrets, recheck approvals and pause on mismatch. Live streaming requires explicit opt-in and local redaction.

## 6. Experiments for lower-cost models

- Compare one planning call plus inexpensive execution against each single-model baseline. Count retries, failed tasks and escalation costs.
- Give the model an intent such as filling a named field. Resolve the target locally and verify the result before proceeding. Never trigger a second submission to recover from missing evidence.
- Compare a stable core of four to eight relevant tools plus lazy groups against the current set. Keep the provider prefix stable within an answer. Summarize old observations and retain the latest useful screenshot.
- Keep a compact reminder of the goal, verified steps, next action and current window. Invalidate it when the target changes.
- Prefer supported file, Office and browser APIs when authorized. Route every path through the same approval and privacy checks.

## 7. Session Learning & Benchmark Log

Append one row per session whenever new measurements, models, or milestones are completed.

| Date | Session / Focus | Key Findings, Benchmarks, or Completed Items |
| :--- | :--- | :--- |
| 2026-12-18 | Competitive Audit & Blueprint | Audited Paperduck v3.3.3 hot path (`computer.py`, `warm_ps.py`, `ai_tool_host.py`), listed research leads in the 2026 Skydive ecosystem (`opensky`, `freefall`, `spacedive`, `localdive`, `Agent-S`, `UI-TARS`, `GUI-Actor`, `UFO2/3`), generated architecture blueprint PNG, and defined 5-phase roadmap. |
| 2026-12-18 | Weak-Model & Codebase Blueprint | Added Section 1 (grounded v3.3.3 module blueprint, invariants, and exact strengths/gaps across `ai_assist.py`, `decision_model.py`, `ai_tool_host.py`, `ai_tools.py`, `computer.py`, `warm_ps.py`, `browser_cdp.py`, `voice_live_stt.py`, `skill_crystallize.py`) and Section 6 (weak-model scaffolding). |
| 2026-12-18 | 3.4.0-beta.1 development | Added foreground-scoped verification, equivalent retry checks and synthetic recovery tests. Live speed and cost remain unmeasured. |
| 2026-12-18 | Beta 1 Windows UI and verification | Inspected synthetic Qt captures at 380 and 560 logical pixels in both themes and at 150% scale in dark mode. Offline simulator dispatched 20 submissions, blocked 19 duplicate attempts and stopped on one uncertain result. |
| 2026-12-18 | Beta 1 desktop redesign and recovery | Captured native Qt surfaces in dark and light themes, including light at 150% scale. Headless Edge left a same-title sibling unchanged, stopped on covered and ambiguous targets, blocked Enter after focus loss or truncation and recorded one delayed receipt. Final full suite passed all 1,149 tests in 242.08 seconds. No paid provider benchmark. |
| 2026-12-18 | Save verification and retry checks | Native Qt save checks cover exact byte matches, overwrite cancellation and late callbacks. Edge and the offline submission simulator passed again. |
| 2026-12-18 | Plan alignment | Inspected short and long model names at 380 and 560 logical pixels and light mode at 150% scale. Added geometry and toggle tests. All 1,168 tests passed in 182.61 seconds. |
| 2026-12-19 | Context and voice | Added local matching by window and tab titles. A disposable Edge fixture confirmed visible text extraction, omission of hidden and input text, refusal with a password field and no match for an unrelated question. Full suite passed 1,185 tests in 227.84 seconds. |
