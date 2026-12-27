# Paperduck

<p align="center">
  <img src="docs/images/idle.png" width="144" alt="Paperduck idling">
  <img src="docs/images/spin.png" width="144" alt="Paperduck quacking">
</p>

An agentic AI desktop companion for Windows, living on your screen as a small origami rubber duck. It
gives you an opt-in AI chat with PC, browser, and phone-bridge tools behind a click, a hold, a drag, or
a hotkey, alongside quick snips, macros, errands, and a git project HUD.

Windows 10 / 11, PyQt6 (the installed app bundles its own Python). No telemetry, no asset files: the duck
is drawn and animated in code.

## Install

Per-user, no admin rights. In PowerShell:

```powershell
irm https://raw.githubusercontent.com/Boci0/paperduck/main/install.ps1 | iex
```

It downloads the latest signed release (a standalone `Paperduck.exe` build, no Python needed) and
refuses to install it unless the signature checks out. Re-running it over an older install replaces it.

Coming from ByteSprite (any version, even 1.0.0)? Run the same command. It closes ByteSprite, copies its
settings, pet state, saved chats, skills and MCP servers over, keeps Start with Windows and the Desktop
shortcut if you had them, and removes the old program. Your old data stays in `ByteSprite-backup` and
`.bytesprite-backup` until you delete it. Saved API keys carry over by themselves.

Or from a clone, which installs from source into a private Python 3.11+ environment:

```powershell
git clone https://github.com/Boci0/paperduck.git
cd paperduck
powershell -ExecutionPolicy Bypass -File .\install.ps1 -DesktopShortcut
```

Options: `-DesktopShortcut`, `-StartWithWindows`, `-NoLaunch`. A clone install needs Python; if it is
missing: `winget install Python.Python.3.12`.

| Location | Contents |
| :--- | :--- |
| `%LOCALAPPDATA%\Paperduck\app` | Program files (`Paperduck.exe` and `_internal`, or `src` and `assets` for a clone install, plus `uninstall.ps1`) |
| `%LOCALAPPDATA%\Paperduck\venv` | Private Python environment (clone installs only) |
| `%USERPROFILE%\.paperduck` | Settings and state (kept on update and uninstall) |
| `Downloads\Paperduck` | Images dropped from a browser |
| `Pictures\Paperduck` | Screen snips |

The installer adds a Start Menu shortcut and an entry in **Settings > Apps**, which runs the uninstaller.
Launch it from the Start Menu (search "Paperduck"), or re-run the installer with `-DesktopShortcut` for a
desktop icon. The `.exe` is not code-signed, so antivirus tools may be wary of it on first run.

### Updating

Right-click the pet, then **Settings > Check for Updates**. It downloads the newest GitHub release
(about 39 MB for the standalone build, which ships its whole runtime), swaps in the new version and restarts. Updates are signed: the app only installs a release whose
signature matches the Paperduck release key built into it (toast `BAD SIG` or `UNSIGNED` otherwise),
so a hijacked GitHub account or an intercepted download cannot push code to you. An installed copy
also checks quietly once per launch and shows a toast when a release is out. Re-running `install.ps1` updates too (and refreshes dependencies).
A copy run straight from a git clone has no install marker, so **Check for Updates** only opens the
release page there; `git pull` instead.

### Uninstalling

**Settings > Apps > Paperduck > Uninstall**, or:

```powershell
powershell -ExecutionPolicy Bypass -File "$env:LOCALAPPDATA\Paperduck\app\uninstall.ps1" -Purge
```

`-Purge` also deletes your settings.

## AI chat (opt-in)

Hold the pet and pick **Ask AI**, use **AI Assist > Open AI Chat**, or press `Ctrl+Shift+Alt+A` (or `Ctrl+Shift+Alt+Q`
for the 1-line Quick Command Bar). The first time it opens on Setup: pick a provider (DeepSeek, OpenAI,
OpenRouter, Google Gemini, Claude, or any OpenAI-compatible URL), a model and your API key. The key lives
in Windows Credential Manager, never in the settings file. **Save and test** sends a short test request.

For DeepSeek, choose **DeepSeek** and leave the model on `deepseek-flash`. This alias follows
[the latest Flash release](https://api-docs.deepseek.com/updates/). Changing provider clears the
helper model, so you can choose a new one from that provider's model menu.

When available, the line below a reply shows the percentage of measured input tokens served
from cache across tool calls. Hover over it on desktop for hit and miss counts. **0% cached**
means the provider reported no hits. An absent percentage means no usable measurement.
DeepSeek handles [prefix caching](https://api-docs.deepseek.com/guides/kv_cache/) automatically.
Paperduck keeps unchanged instructions in place for follow-ups. Prices marked `~` are
estimates for chat tokens. They exclude speech and search charges and may differ on Chinese
public holidays. See [DeepSeek pricing](https://api-docs.deepseek.com/quick_start/pricing/).

For coding work it reads the project's structure (`file_outline`, `read_symbol`, `find_references`), runs the
project's own test suite with `run_tests` (pytest, npm/vitest/jest, cargo, go, dotnet, gradle or maven, detected
from what the project already configures), and loads built-in `debugging`, `code-review` and `dsa-coach` skills
when a task matches. Answers name time and space complexity, reproduce a failure before fixing it, and only
claim tests pass when the runner just said so.

Attach with `+`, paste, or drag-and-drop files or browser images straight onto the pet or chat: text
files and Office/PDF documents are read as text, and images are read with local OCR or vision when
supported.

While answering, the model can search the web, fetch pages, inspect or control a loopback Chrome/Edge
CDP tab (`127.0.0.1`), recall structured FTS5 memory, and use your PC: read and search files anywhere
(relative paths start in your **Project Folder**, or your home folder when none is set), read your
clipboard or the screen, click and type, and run pet actions, macros, or errands. Anything that changes
something asks you first in the chat (approve or deny with `Ctrl+Shift+Alt+Y` / `N`, or `Alt+Y` / `N`
while the chat is focused): every file edit shows its diff, every command shows the exact command line,
and a `.env` or key file is read only after you allow that file. Once it has read your files, clipboard
or screen, a link it made up itself shows you the full address first before it can be fetched or opened.

<p align="center">
  <img src="docs/images/moods.png" width="720" alt="Idle, music, focus, quack, sleep and cheer poses">
  <br><sub>Idle, music, focus, quack, sleep, cheer</sub>
</p>

### Computer control

For multi-step tasks, tell Paperduck how to recognize success. For example, ask it to
open a folder and check both its window title and the name of a file inside it.
Use `wait_for_ui` before a dependent action and `expect` to check the final result.
Choose `exact_control` for a unique full label when a partial match could be misleading,
such as "Ready" inside "Not ready". Case and extra spaces are ignored.

If a desktop action fails or a wait expires, Paperduck skips subsequent desktop
input in the same model reply. It can still inspect the screen. Check which steps
finished before resuming, especially after a submission or save.

Named buttons can use Windows UI Automation. Paperduck checks mapped targets again
before clicking and stops typing if the window loses focus. If Windows blocks a
switch, refocus the intended window before continuing.

### Paperduck Gallery

Open **Settings > Paperduck Gallery** or run `python -m src.main --gallery` in the project
environment. Browse animations, pause and scrub frames, compare compact and wide chat,
or copy colors from the palette. **Mobile** uses Edge or Chrome to render sample conversations,
approvals, the menu and pairing at phone and tablet sizes in both themes. It works without a
paired phone or an API key.

### Windows desktop tasks

For a task with several steps, ask Paperduck to check each result before continuing.
When a desktop step fails, Paperduck asks the model to inspect the current window before
sending more input. Repeated clicks can pause the task. Use **Stop** to interrupt it.

For a list of redemption codes, try this request:

> Use tracked redemption in this window. Submit one code at a time. Read each popup
> before closing it, skip previously attempted codes, and stop if the result is unclear.

When the model selects tracked redemption, Paperduck checks for common English or Malay
messages using Windows controls or text recognition. It reports each item's position
and outcome. The duplicate check lasts for the current answer. Before starting another
request, check any uncertain submissions in the app.

### Working with what's open

For a request like “Explain this error”, Paperduck prioritizes the foreground app. Name a
different window or tab, such as “Summarize the Atlas tab”, to direct it elsewhere.
Chat and Quick Command use a local title match to suggest which tool the model should
try first. A tied match calls for clarification. Attachments and explicit instructions
take precedence. Existing approvals still apply to actions.

### Voice actions

Open the microphone in chat. Under **More**, **Auto speech** prefers the active provider when supported and
configured, then checks Gemini, Groq, OpenAI and DeepSeek. To keep audio on one service,
select it explicitly before listening. [DeepSeek ASR](https://api-docs.deepseek.com/guides/asr/)
and Whisper transcribe completed phrases. Gemini Live can show partial captions.

Review the words above the action row in either regular chat or Interview Mode.

- **Auto · All apps** lets **Run** use the usual tools and approval settings across apps.
- **Window only** lets **Use cursor** ask you to confirm one window for keyboard and mouse input.
- **Draft** copies the request into an empty composer for editing.

Before running a request, you can add a step or correct the last spoken phrase.
Try saying "Open the editor", then "Kemudian taip hello", then "Maksud saya, taip hi".
Use separate phrases within 12 seconds of each other, with the same speaker. Check
the numbered phrases on the updated card before pressing **Run**. Say "Undo last step"
or "Buang langkah terakhir" to remove just the last phrase. "Cancel that" or "Tak jadi" dismisses your
pending request. The transcript retains the original words.

Switching modes never starts a task. Running a task pauses listening and leaves any unsent
draft alone. **Stop** interrupts it. Plan mode keeps actions off.

### Interview Mode

Enable **Settings > Interview Mode**, then open AI Chat. Use meeting audio only with permission.

1. Choose **Meeting only** for speaker audio, **Mic only** for your voice, or **Meeting + mic**
   for both. Use **More > Devices** to select a specific output or microphone.
2. Click **More > Test audio** and speak or play a sample. The ten-second check stays on your PC.
   It reports the highest level for each source. If a source is quiet, check its volume.
   If it's unavailable, reconnect it or choose another device.
3. Click **Listen** to send audio to your transcription provider. **Auto reply** answers questions
   from the meeting. Click **Answer now** with Auto on or off to finish the current phrase
   without waiting for silence. Paperduck waits for that transcript and keeps listening.
   If a voice reply is already underway, the button lets it finish despite new questions.
   Turn Auto off for manual replies only. Answer now keeps the most recent question and
   its constraints in focus during a digression. Clear the transcript to reset it.
4. **Pause** stops capture and keeps the transcript. **Transcript** expands the conversation.
   **More > Clear transcript** removes local transcript entries and queued questions. Listening continues if active.

Open **More > Stats** to check devices, transcription mode and response times. If Gemini Live drops,
Paperduck can transcribe short clips while it retries. If a microphone reconnects during a
meeting, pause and resume to use it again.

While listening, choose what voice answers may use. Sharing starts off.

- **This window** asks permission to share a specific foreground window for visual questions.
- **Open apps** allows a relevant foreground screenshot or text from one matching open
  app or attached browser tab. Other speakers' questions can trigger this too. In a browser
  without a debugging connection, Paperduck can match visible tab labels and may ask you
  to bring the page forward.

The selected evidence goes to your AI provider. Overlapping windows may appear in a
screenshot, and answers can quote shared content in saved chat history. Uncheck the
selected option or pause listening to end sharing. Voice answers never operate the PC.
Use the separate action controls to run a reviewed request.

For coding questions, **Cursor edit** below the answer opens a review of the proposed
edit. Check it, bring the intended editor forward, choose **Use cursor**, and confirm the
window. Additional action approvals may appear. This path uses only mouse and keyboard
input in that window. Ordinary typed messages such as "go" can use direct file tools
even during Interview Mode.

Paperduck displays silent key points. **Shorter**, **Explain** and **Example** request another
version without a new screenshot. Leave the helper model unset to use the selected chat model
for spoken replies. The model shown beside the key points is the one that replied.

Interview **Settings** adjusts note length, reading size and opacity. New chat clears the profile,
practice turns and usage counters. Sent questions and replies can remain in saved chat history.
Transcription and model calls may incur provider charges.

## What else it does

- **Click** cycles the HUD: AI Assist, Project (git status), Deadlines, Dev Growth, and Errands.
- **Double-click** snips a screen region to the clipboard (or runs your chosen macro).
- **Hold** opens a tool wheel: OCR, Ask AI, Quick Bar, Mute, and web shortcuts.
  Drag onto a slice and release to run it; release over the center or off the ring to close it.
  **Settings > Customize...** lets you edit wheel slices, menu pins/visibility, hotkeys, and macros.
- **Drag files or browser images onto the pet** to attach them straight to AI Chat (browser images are
  decoded in memory and saved as a clean PNG with metadata stripped).
- **Hide Pet to Tray** hides the duck while keeping AI Chat, Quick Bar, Errands, and Phone Control active;
  **Phone Control** lets you pair a phone over Tailscale or your local network with a QR code.
- **Deadlines** watches dated items (submissions, renewals, bills, releases): it shows the nearest one on the
  HUD, reminds you a day and two hours ahead, and the AI can add or finish one from the chat.
- **Dev Growth** levels the duck up from real coding: tracked editor minutes, file edits, commits and passing
  tests earn XP, a streak and achievements; **Dev Profile** shows the totals.
- **Hotkeys:** `Ctrl+Shift+Alt+S` snip image, `T` snip text (OCR), `C` pick a color, `A` AI chat,
  `Q` Quick Bar, `Y` approve action, `N` deny action.

## Development

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes -r requirements-dev.txt
.\.venv\Scripts\python.exe -m src.main --console
.\.venv\Scripts\pytest.exe
```

### Releasing

1. Bump `__version__` in `src/__init__.py` (the single version source) and commit.
2. Build, sign and publish with Python 3.12 (the standalone build bundles the Python that runs the
   script): `python scripts/release.py publish vX.Y.Z`. It refuses a dirty tree, builds
   `dist/paperduck.zip` (source) with `git archive` and `dist/paperduck-win64.zip` (PyInstaller, from
   `paperduck.spec` in a fresh venv with the hash-pinned `requirements-build.txt`, launched once as a
   smoke test), signs both with the key at `~/.paperduck-signing/release_ed25519.key`, tags `HEAD`,
   pushes the branch and tag, and runs `gh release create --verify-tag` with both zips and their `.sig`
   files. A release without them cannot be installed by the updater.

The signing key is created once with `python scripts/release.py keygen`; its public half is
`RELEASE_PUBLIC_KEY` in `src/updater.py`. Never commit or upload the private key, and back it up
offline: if it is lost, installs can only move to a new key by re-running `install.ps1`.

Installed copies pick the release up through **Check for Updates**. A standalone install swaps its
whole app folder. A clone install replaces `src/` only; when `requirements.txt` changes, it asks the user
to re-run `install.ps1`. Every pin carries sha256 hashes, which pip checks automatically, so a version
bump must also update its hashes (all files PyPI lists for that version). The one-line installer
verifies the release zip against `RELEASE_PUBLIC_KEY` pinned in `install.ps1` (in PowerShell for the
standalone build; with a hash-pinned `src/signing.py` for the source fallback); if either changes,
update the pins there (`tests/test_updater.py` fails until they match).

## License

MIT, see [LICENSE](LICENSE).
