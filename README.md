# deepcode

A small autonomous coding agent for Windows. Python standard library only.
It runs a tool loop against a local Ollama model by default, and can point at
any OpenAI-compatible API (DeepSeek, OpenRouter, LM Studio).

No web UI, no TUI, no pip dependencies.

## Requirements

- Python 3.10+
- Ollama running at `http://127.0.0.1:11434`
- A tool-capable model, default `qwen3.5:4b`

```powershell
ollama pull qwen3.5:4b
```

## Run

```powershell
cd C:\path\to\project
python C:\path\to\deepcode\deepcode.py

# or pick a workspace explicitly
python deepcode.py --workspace C:\path\to\project
```

## Easy launch

Double-click `deepcode.bat` to open the agent in its own folder. Flags pass
through, and dragging a folder onto the file uses it as the workspace:

```powershell
deepcode.bat --workspace C:\path\to\project
deepcode.bat --resume
```

Type a request at `YOU ›`. `/new` starts a fresh chat, `/history` lists recent
chats, `/resume` reopens one, `/exit` quits, Ctrl+C aborts the current
generation.

## Example

```text
YOU › Fix buggy.py so test_buggy.py passes. Run the test to verify.

  STEP 01   4.0s · 14 tok · 16.2/s
  LIST     .
  │ ...buggy.py  (32 bytes)
  │ ...test_buggy.py  (101 bytes)

  STEP 04   12s · 144 tok · 12.3/s
  SAY
  │ add() subtracts instead of adding.
  EDIT     ...\buggy.py
  │ -     return a - b
  │ +     return a + b

  STEP 06   4.0s · 48 tok · 14.4/s
  SHELL    python ...\test_buggy.py
  │ exit 0 · 1 line
  │ PASS

  ✓ DONE    36s · 7 steps · 385 tokens · 13.6 tok/s
    The test passes.
```

## Tools

| Tool           | What it does                                                |
| -------------- | ----------------------------------------------------------- |
| `shell`        | PowerShell 5.1, full disk, optional `workdir` and `timeout` |
| `read_file`    | line-numbered reads with `offset`/`limit`                   |
| `write_file`   | create or overwrite, parents created                        |
| `edit_file`    | exact replacement, optional `replace_all`, shown as a diff  |
| `list_dir`     | directory listing, optional recursive                       |
| `search_files` | case-sensitive regex content search with glob filter        |
| `update_todo`  | checklist for multi-step work                               |
| `search_history` | what you asked in earlier saved chats, by date or keyword |

A reply with no tool calls ends the turn. There is no `finish()` requirement.

The agent answers questions about this computer (from measured local facts via
`system_note`), its files, this chat, code, and the current date/time. General
knowledge — recipes, history, science, news, prices, weather — is refused with a
pointer to `/search`. That refusal is not left to the model: `is_local_request()`
runs before every turn, so a general question never reaches it and cannot be
invented. A local action cannot smuggle one in either: a content ask (recipe,
poem, story, translation…) is refused even when the same request also says
"file" or "desktop", and `write_file`/`edit_file` reject obvious recipe prose.
Greetings, thanks, capability questions, and exact date/time answers run in code,
so a drifting model cannot turn "hello" into the previous request.

It does remember you across chats: a new conversation starts with a digest of
your recent saved prompts, and questions like "what did I ask yesterday?" are
answered from `history.db` (by date, keyword, or the automatic lookup).

`AGENTS.md` in the workspace is loaded into the system prompt automatically.
The real Desktop path is resolved through the registry, so "put it on my
desktop" works even when OneDrive has redirected known folders.

## Performance profile

Defaults are tuned for a laptop with limited VRAM:

| Flag            | Default | Why                                          |
| --------------- | ------- | -------------------------------------------- |
| `--threads`     | 8       | leaves CPU headroom; biggest heat lever      |
| `--ctx`         | 8192    | room for tools; 4096 starves the agent      |
| `--max-predict` | 1024    | caps runaway generations                     |
| `--max-minutes` | 20      | hard wall-clock stop per request; 0 disables |
| `--max-steps`   | 60      | bounds total model turns                     |

The system prompt is static and the conversation is append-only, so Ollama can
reuse its prompt cache. History is trimmed before each turn from `--ctx` and
`--max-predict`, leaving room for the answer; raise `--ctx` to keep more
history. Tool output is capped at 6,000 characters. 4,096 is not enough for
tool work — the prompt alone (rules, schemas, one file read) fills it, so a
long turn ends in "empty reply"; 8,192 is the default for that reason.

`--doctor` measures the real model once and prints load time, generation speed,
and the GPU/CPU split:

```text
BACKEND    ollama
MODEL      qwen3.5:4b
LOAD       0.01s
GEN        17.0 tok/s (16 tokens)
SETTINGS   ctx 8192 · 8 threads · max predict 1024
MEMORY     3.7 GB · GPU 50% · CPU 50%
! WARN     CPU fallback is active; expect heat.
```

On a 4 GB GPU, a 3.7 GB model is split across CPU and GPU. No harness setting
changes that. If it still runs hot, lower `--threads 6` (or 4), use a smaller
model such as `qwen3.5:2b`, or use a remote API.

## Remote API

The OpenAI-compatible path is selected automatically when `--api` ends in `/v1`:

```powershell
python deepcode.py `
  --api https://api.deepseek.com/v1 `
  --model deepseek-chat `
  --key $env:DEEPSEEK_API_KEY
```

`--key` can also come from `DEEPCODE_API_KEY`, `DEEPSEEK_API_KEY`, or
`OPENAI_API_KEY`. Remote calls are currently non-streaming; local Ollama calls
stream so Ctrl+C stops generation immediately.

## Chat history

Every chat is saved to a SQLite database, `sessions/history.db` (see
`--session-dir`). All of the SQLite code lives in one file, `history.py`, which
must stay next to `deepcode.py`. A chat is created when you send its first request, so opening
the app and quitting leaves nothing behind. The title is the first request.

| Command             | What it does                                                             |
| ------------------- | ------------------------------------------------------------------------ |
| `/history [N\|all]` | list recent chats (default 15), newest first, current one marked `●`     |
| `/resume [N]`       | reopen chat number N from the list; without N it shows the list and asks |
| `/rename TITLE`     | rename the current chat                                                  |
| `/delete N`         | delete chat N after a y/N confirmation                                   |
| `/new`              | start a fresh chat; the previous one stays saved                         |

```text
YOU › /history

  RECENT CHATS
  ● 1  Fix buggy.py so test_buggy.py passes                  2 turns · 5m ago
      C:\Users\you\project
    2  Can you give me the path of FIFA23.exe                4 turns · 2d ago
      C:\Users\you\Downloads\PC-manager-main

YOU › /resume 2

  ↺ RESUMED Can you give me the path of FIFA23.exe          4 turns · 2d ago

YOU › Can you give me the path of FIFA23.exe
    · 1 tool call
    AGENT
    │ The path of FIFA23.exe is: C:\\Users\\you\\Desktop\\FIFA23.exe

YOU › I want you to open microsoft edge
    · 1 tool call
    AGENT
    │ Microsoft Edge has been opened.
```

Resuming restores the full conversation and replays it on screen: every prompt
and every agent reply, in order, with a one-line count of tool calls per turn
(tool output itself is not reprinted). The current launch's workspace and model are
used; if the chat was started in a different workspace you get a warning.

From the command line:

```powershell
python deepcode.py --history           # list chats and exit
python deepcode.py --resume            # latest chat
python deepcode.py --resume 3          # chat #3 from --history
```

An interrupted tool-call tail is dropped when a chat is loaded. Tables:
`sessions`, `messages` (one JSON message per row), and `events` (timing, tool
calls, errors). Old `sessions/*.jsonl` logs are imported into the database
automatically the first time it is opened; the files are left in place.
`--resume path\to\old.jsonl` still works.

## Telegram (unified)

The Telegram bot is now built into the main `deepcode.py` — one interface,
one process. Start `deepcode.py` normally, then type `/bot` to launch the
bot in a background thread. It shares the same `history.db`, so chats from
your phone appear in `/history` on the PC and vice versa.

### Setup (once)

```powershell
# 1. Create bot with @BotFather, copy token
setx DEEPCODE_TG_TOKEN "8123456789:AAH..."

# 2. Get your numeric id
python deepcode.py --whoami
# send any message to the bot from your phone; it prints chat_id=...

# 3. Allowlist (new terminal so setx takes effect)
setx DEEPCODE_TG_ALLOW "123456789"
```

### Running

```powershell
# Start deepcode, then type /bot inside the REPL
python deepcode.py --workspace C:\code\myproject
YOU › /bot
```

Or run the standalone `telegram_bot.py` / `deepcode-telegram.bat` as before —
they still work and use the same database.

### Commands (in the REPL)

| Command          | Description                                    |
|------------------|------------------------------------------------|
| `/help`          | Show all commands                              |
| `/new`           | Start a fresh chat                             |
| `/history [N|all]` | List recent chats                            |
| `/resume N`      | Reopen chat N from history                     |
| `/rename TITLE`  | Rename current chat                            |
| `/delete N`      | Delete chat N (confirms)                       |
| `/search QUERY`  | Search the web, answer from the results        |
| `/bot`           | Start Telegram bot in background               |
| `/bot-stop`      | Stop the background bot                        |
| `/exit` / `/quit`| Quit                                           |

Command list while typing: start a line with `/` and the matching commands
appear above the input line, each with a one-line hint. Keep typing to narrow
the list, press **Tab** to complete, **Enter** to run. On Unix the line is read
by `readline`, so use **Tab** to complete there instead.

### /search (the only way out)

```
YOU › /search what is the price of a new nike shirt
  web · DuckDuckGo · searching…
  web · 8 results · answering from them
```

`/search` fetches the results in Python *first*, hands them to the model as
part of the prompt, and lets it run one more query itself (`web_search`) if
those results are thin. Every answer has to come from them.

Nothing else changes. Every other turn is exactly as restricted as before:

| | normal turn | `/search` turn |
|---|---|---|
| tools sent to the model | the same 8, no web tool | those 8 plus `web_search` |
| system prompt | `ANSWERING QUESTIONS` | `WEB SEARCH TURN` |
| the local-only gate | applies (general knowledge never reaches the model) | skipped, the query is answered |
| a web tool call | `ERROR: web_search only exists inside /search` | runs |

The web tool is left out of `TOOL_SCHEMAS` on purpose, so the model cannot see
or call it outside `/search` — the restriction is enforced by what is sent, not
by asking the model nicely. If the fetch fails (offline, rate-limited,
DuckDuckGo's bot check) the command stops with an error and **no turn runs**, so
nothing gets invented from memory. There is no API key: it reads
`lite.duckduckgo.com`, which is an undocumented page and can rate-limit a burst
of searches. It sends a mobile user agent because DuckDuckGo answers its
`anomaly.js` bot check to desktop ones; if both agents are refused, the error
says the network is blocked instead of blaming the page layout.

The query is sent exactly as typed — "near me" included. The model is told it
does not know where the user is, so it reports what the results say instead of
guessing a city.

### From the phone

Send a request like `fix the failing test in buggy.py`, or one of
`/history [N|all]`, `/resume N`, `/new`, `/rename TITLE`, `/delete N`,
`/search QUERY`, `/status`, `/help`. One request runs at a time; long turns
answer with "working on it" first, then send the result split across messages
at Telegram's 4,096-character limit.

The bot refuses to start without an allowlist. It uses the same
`sessions/history.db` as the terminal. Keep the PC awake (sleep stops the
poll) and don't share the token.

## Flags

| Flag            | Default                  | Meaning                                                                |
| --------------- | ------------------------ | ---------------------------------------------------------------------- |
| `--model`       | `qwen3.5:4b`             | Ollama model or API model                                              |
| `--api`         | `http://127.0.0.1:11434` | Native Ollama URL, or OpenAI base ending in `/v1`                      |
| `--key`         | env                      | API key for remote backends                                            |
| `--backend`     | `auto`                   | `auto`, `ollama`, `openai`                                             |
| `--workspace`   | current dir              | Base for relative paths                                                |
| `--max-steps`   | 60                       | Model turns per request                                                |
| `--max-minutes` | 20                       | Wall-clock cap per request                                             |
| `--threads`     | 8                        | Ollama CPU threads, 0 = auto                                           |
| `--ctx`         | 8192                     | Context window in tokens                                               |
| `--max-predict` | 1024                     | Max generated tokens per call                                          |
| `--temperature` | 0.2                      | Sampling temperature                                                   |
| `--color`       | `auto`                   | `auto`, `always`, `never`                                              |
| `--session-dir` | folder next to `deepcode.py` | Folder holding `history.db`                                        |
| `--resume`      | off                      | Latest chat, a chat number from `--history`, or a legacy `.jsonl` path |
| `--history`     | off                      | List recent chats and exit                                             |
| `--doctor`      | off                      | Measure model speed and GPU split                                      |
| `--self-check`  | off                      | Local sanity checks, no model                                          |

## Safety

- **No path clamp.** File tools reach the whole disk. Shell runs as you.
- **No confirmations.** The model executes what it emits.
- **No undo.** Overwrites and deletes are permanent. Use git for checkpoints.
- **Chat history is not a backup.** It records what happened; it cannot restore files.
- Standard library only; no network calls except the configured model API.

## Self-check

```powershell
python deepcode.py --self-check
```

Checks path resolution, history trimming, tool schemas, OpenAI/Ollama message
conversion, streaming chunk merging, todo validation, colors, and the spinner.
