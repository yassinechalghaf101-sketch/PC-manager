#!/usr/bin/env python3
"""deepcode - a small autonomous coding agent for Windows.

Python stdlib only. Talks to a local Ollama server by default; any
OpenAI-compatible endpoint (DeepSeek, OpenRouter, LM Studio) also works.
"""

import argparse
import fnmatch
import html
import io
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path

try:
    import readline
    HAVE_READLINE = True
except ModuleNotFoundError:
    readline = None  # type: ignore
    HAVE_READLINE = False

try:
    import msvcrt
    HAVE_MSVCRT = True
except ModuleNotFoundError:
    msvcrt = None  # type: ignore
    HAVE_MSVCRT = False

from history import DB_NAME, TITLE_MAX, HistoryStore, rel_time

# --------------------------------------------------------------------------
# Tunables
# --------------------------------------------------------------------------
DEFAULT_MODEL = "qwen3.5:4b"
DEFAULT_API = "http://127.0.0.1:11434"

MAX_STEPS = 60
MAX_MINUTES = 20                 # wall-clock cap per user request; 0 disables
MODEL_TIMEOUT = 900              # seconds of silence from the model before giving up (--model-timeout)
MAX_TOOL_CHARS = 6000            # tool output sent back to the model
MAX_TODO_ITEMS = 12
SHELL_TIMEOUT = 120
SHELL_TIMEOUT_MAX = 600
SEARCH_MAX_FILES = 5000
SEARCH_MAX_MATCHES = 100
SEARCH_MAX_BYTES = 1_000_000
LIST_MAX_ENTRIES = 500
READ_MAX_LINES = 300
READ_HARD_MAX = 2000
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", ".cache",
             "site-packages", ".next", "dist", "build", "target"}

# Cool local profile. A 4B model on a 4 GB laptop GPU is split across CPU/GPU;
# capping threads and output is the only way to keep the CPU from cooking.
DEFAULT_THREADS = 8
DEFAULT_CTX = 8192
DEFAULT_MAX_PREDICT = 1024
DEFAULT_TEMPERATURE = 0.2
NUM_BATCH = 512
KEEP_ALIVE = "15m"          # seconds Ollama keeps the model warm after a turn


class ToolError(Exception):
    """A tool rejected its input; the message is fed back to the model."""


class TaskTimeout(Exception):
    """The per-request wall-clock budget ran out."""


# --------------------------------------------------------------------------
# Prompt and paths
# --------------------------------------------------------------------------
def read_agents_md(workspace: Path) -> str:
    path = workspace / "AGENTS.md"
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if len(text) > 8000:
        text = text[:8000] + "\n...[truncated]"
    return text


@lru_cache(maxsize=1)
def desktop_path() -> Path | None:
    """The real Desktop after OneDrive redirection; %USERPROFILE%\\Desktop may be stale."""
    try:
        import winreg
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
        ) as key:
            value, _ = winreg.QueryValueEx(key, "Desktop")
        return Path(os.path.expandvars(value))
    except (ImportError, OSError):
        return None


LOCAL_ONLY_REPLY = ("I only handle code, files, this computer, and the date. "
                    "Use /search for anything else.")

# The model answers questions about this machine, its files, this chat, code, and
# the date. Everything else is general knowledge and is refused before the model
# runs; /search is the only turn with web access.
LOCAL_Q = re.compile(
    r"\b(code|coding|program|script|function|class|method|variable|loop|bug|debug|fix|refactor|"
    r"rename|test|tests|build|compile|run|execute|install|uninstall|upgrade|dependency|package|"
    r"import|module|repo|repository|git|commit|push|pull|branch|merge|diff|patch|version|"
    r"file|files|folder|directory|path|desktop|drive|disk|workspace|project|app|application|"
    r"server|client|api|endpoint|request|response|http|url|port|socket|database|sql|query|table|"
    r"schema|json|yaml|csv|html|css|markdown|config|setting|env|environment|log|error|exception|"
    r"traceback|stack|syntax|regex|terminal|console|command|shell|powershell|cmd|windows|pc|"
    r"computer|laptop|screen|monitor|keyboard|mouse|printer|network|wifi|internet|download|"
    r"downloads|upload|zip|extract|archive|python|javascript|typescript|node|npm|pip|venv|docker|"
    r"ollama|documents|pictures|photos|videos|music|battery|process|processes|installed|service|"
    r"services|ip|hostname|user|storage|memory|ram|cpu|gpu|hardware|system|os|date|time)\b", re.I)
META_REQUEST = re.compile(
    r"^(hi|hello|hey|yo|sup|good (morning|evening|afternoon)|thanks|thank you|ok|okay|k|cool|"
    r"nice|what can you do|who are you|what are you)\b[\s!?.,]*", re.I)
DEBUG_Q = re.compile(
    r"\b(wrong|broke|broken|crash|crashed|failed|failure|issue|problem|happened|blew up)\b", re.I)
# A local task ("make a file on the desktop") must not smuggle a general-content
# ask ("…with a pizza recipe"); these win over any local word.
GENERAL_CONTENT_Q = re.compile(
    r"(?<!user )\b(?:recipe|recepy|receipe|reciepe|poem|story|joke|essay|song|lyrics|novel|"
    r"speech|fairy tale|translate|translation|capital of|population of|history of|who won|"
    r"what year did|how tall is|how old is)\b"
    r"(?!\s+(?:app|site|website|project|program|parser|scraper|api|database|schema|ui|"
    r"frontend|backend|manager|generator|editor|viewer|component))\b|"
    r"\b(?:explain(?:s|ing|ed)?|explanation)\b(?!\s+(?:of\s+)?(?:the|this|that|my|your)?\s*"
    r"(?:code|error|exception|bug|function|class|file|log|stack|traceback|command|test|tests|"
    r"config|api|output|script|patch|diff))\b",
    re.I)
# Plain-prose markers for the tool guard; code that merely mentions food is exempt.
PROSE_Q = re.compile(
    r"\b(ingredients|preheat|tablespoons?|teaspoons?|bake at|serves \d+|"
    r"once upon a time|chapter one)\b", re.I)
CODE_HINT = re.compile(r"[{};=]|\b(def|class|import|function|const|let|var|return|print)\b")
CHAT_INTENT = re.compile(
    r"\b(?:previous|earlier|last)\s+(?:chat|conversation|prompt|question|session)\b|"
    r"\b(?:remember|recall|chat history|our (?:chat|conversation)|"
    r"what did (?:i|we) (?:ask|say|tell|discuss|talk)|did i (?:ask|say|tell)|"
    r"i (?:asked|said|told)|you (?:said|told))\b", re.I)
# Used only to add real machine facts to the prompt, never to block a question.
SYSTEM_Q = re.compile(
    r"\b(system|machine|computer|desktop|laptop|pc|specs?|specifications?|hardware|"
    r"cpu|processor|ram|memory|disk|drive|storage|gpu|graphics|video card|"
    r"operating system|windows version|hostname|username|python version|"
    r"how much (ram|disk|space|memory)|free space|"
    r"date|time|clock|today|tomorrow|year)\b", re.I)
# Exact clock/date questions are answered here, because a small model keeps
# claiming it has no real-time access even when the date is in its prompt.
TIME_ONLY_Q = re.compile(
    r"^\s*(?:(?:what(?:'s| is)?|whats)\s+(?:the\s+)?(?:date|time|day|year)"
    r"(?:\s+(?:is\s+it|today|now))?|"
    r"what\s+(?:date|time|day|year)\s+is\s+it(?:\s+today)?|"
    r"what\s+day\s+is\s+(?:it|today)|"
    r"(?:current|today'?s)\s+(?:date|time|day)|"
    r"date\s+today|time\s+now)\s*[?.!]*\s*$", re.I)
CODE_SHAPE = re.compile(
    r"[\\/]|\b[\w-]+\.(?:py|js|ts|tsx|jsx|html|css|json|md|txt|bat|ps1|sh|ya?ml|c|h|cpp|cs|go|"
    r"rs|java|sql|db|exe|dll|env|toml|ini|log|lock)\b|[{}<>;=]|`")
GREETING_Q = re.compile(
    r"^(?:hi|hello|hey|yo|sup|good (?:morning|evening|afternoon))\b[\s!?.,]*$", re.I)
THANKS_Q = re.compile(r"^(?:thanks|thank you|ok|okay|k|cool|nice)\b[\s!?.,]*$", re.I)
WHO_Q = re.compile(r"^(?:what can you do|who are you|what are you)\b[\s!?.,]*$", re.I)


def meta_reply(task: str) -> str:
    """Greetings and meta questions are answered here: a 4B model can drift into
    the previous request (it once wrote a recipe file on 'hello')."""
    text = str(task or "").strip()
    if GREETING_Q.match(text):
        return ("Hi! I handle code, files, this computer, and the date. "
                "Use /search for anything else.")
    if THANKS_Q.match(text):
        return "You're welcome."
    if WHO_Q.match(text):
        return ("I write and fix code, work with files and folders, inspect this computer, "
                "answer date/time questions, and recall earlier chats. /search handles the web.")
    return ""


def is_local_request(task: str) -> bool:
    """True for code, this machine, this chat, the date, and debugging. Anything
    else is general knowledge and is refused before the model is called."""
    text = str(task or "").strip()
    if not text:
        return False
    if GENERAL_CONTENT_Q.search(text):
        return False
    if META_REQUEST.match(text) or CODE_SHAPE.search(text) or LOCAL_Q.search(text):
        return True
    if len(text) > 240:          # a pasted log, error, or file is work
        return True
    return bool(SYSTEM_Q.search(text) or DEBUG_Q.search(text))


@lru_cache(maxsize=1)
def _cpu_name() -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "(Get-CimInstance Win32_Processor).Name"],
            capture_output=True, text=True, timeout=8)
        name = next((line.strip() for line in out.stdout.splitlines() if line.strip()), "")
        if name:
            return name
    except Exception:
        pass
    return platform.processor() or platform.machine() or "unknown"


def system_note(cfg) -> str:
    """Measured facts about this machine, so spec questions are answered, not guessed."""
    try:
        import ctypes

        class _Memory(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        memory = _Memory()
        memory.dwLength = ctypes.sizeof(_Memory)
        ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory))
        ram = (f"{memory.ullTotalPhys / 2**30:.1f} GB total, "
               f"{memory.ullAvailPhys / 2**30:.1f} GB free")
    except Exception:
        ram = "unknown"
    disks = []
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        drive = f"{letter}:\\"
        if os.path.exists(drive):
            try:
                usage = shutil.disk_usage(drive)
                disks.append(f"{letter}: {usage.free / 2**30:.0f} GB free of "
                             f"{usage.total / 2**30:.0f} GB")
            except OSError:
                pass
    return (
        "\nSYSTEM FACTS (measured on this machine just now)\n"
        f"- OS: {platform.system()} {platform.release()} ({platform.version()})\n"
        f"- Computer: {platform.node()}  User: {os.environ.get('USERNAME', '?')}\n"
        f"- CPU: {_cpu_name()} ({os.cpu_count()} logical cores)\n"
        f"- RAM: {ram}\n"
        f"- Disks: {'; '.join(disks) or 'unknown'}\n"
        f"- Python: {platform.python_version()}  Workspace: {cfg.workspace}\n"
        f"- Now: {datetime.now().strftime('%Y-%m-%d %H:%M')}\n"
    )


def general_section() -> list[str]:
    return [
        "",
        "ANSWERING QUESTIONS",
        "- In scope: this computer, its files and folders, this chat, code, and the current "
        "date/time. Debugging is in scope too: what failed, what changed, why a command errored.",
        "- The current date and time are given above under 'Now'. Answer date/time questions "
        "directly from it; never say you lack the date.",
        "- Out of scope: general knowledge such as recipes, history, science, politics, sports, "
        "advice, translation, news, prices, and weather. Do not answer and do not call a tool; "
        f"reply exactly: {LOCAL_ONLY_REPLY}",
        "- Use the SYSTEM FACTS note when present, and inspect files or run local commands when "
        "you need more. Never invent specs, paths, or command output.",
        "- You have no web access in this turn; /search is the only way to reach the web.",
        "- You can answer what the user asked in earlier chats; never say you cannot recall them.",
    ]


def web_section() -> list[str]:
    return [
        "",
        "WEB SEARCH TURN (the user typed /search)",
        "- This one turn may use the web. Answer from the results you were given; call "
        "web_search for a different or narrower query when they are thin.",
        "- Give the names the results actually give, the price and currency when one is "
        "stated, and cite each source with its URL.",
        "- Never invent a price, address, opening time, or review. Say what the results "
        "do not say instead of filling it in.",
        "- You do not know where the user is. If they ask for something 'near me', say the "
        "results are not local rather than guessing their city.",
        "- Outside a /search turn you have no web access at all.",
    ]


def build_system_prompt(cfg, web: bool = False) -> str:
    lead = ("You are deepcode, an assistant running on Windows. You do coding and computer "
            "tasks with tools, and you answer questions about this machine and the date.")
    lead += (" This turn is a web search, so the rules below let you use the results."
             if web else
             " General knowledge is refused with a pointer to /search; you have no web access.")
    parts = [
        lead,
        f"Workspace: {cfg.workspace}",
        f"Model: {cfg.model}",
        f"OS: {platform.system()} {platform.release()}",
        f"Now: {datetime.now().strftime('%A, %Y-%m-%d %H:%M')} — answer date/time from this.",
        "",
        "You work in a loop: call tools, read the results, and continue until the "
        "request is done. A reply with no tool calls ends your turn and is shown "
        "to the user. Multiple tool calls in one turn are allowed.",
        "",
        "WHAT YOU HAVE",
        "- shell: PowerShell 5.1 as the current user, full disk, can run builds, "
        "tests, git, and install packages.",
        "- list_dir, read_file, write_file, edit_file, search_files: full disk. "
        "Paths may be absolute or relative to the workspace.",
        "- update_todo: a checklist for multi-step work.",
        "- search_history: look up what the user asked in earlier saved chats, by date or "
        "keyword. You DO have access to earlier chats; never say you cannot recall them.",
    ]
    if web:
        parts.append("- web_search: search the web with DuckDuckGo. Only exists in this turn.")
    parts += [
        "",
        "HOW TO WORK",
        "1. Inspect before editing: read the file and nearby code first.",
        "2. Prefer edit_file with small exact snippets over rewriting whole files.",
        "3. Keep tool output small: use offset/limit and narrow searches.",
        "4. After changes, run the relevant test, build, or lint and read the result.",
        "5. Never invent command output or claim success without verification.",
        "6. If a command fails, read the error and change approach.",
        "7. Quote paths that contain spaces. Prefer absolute paths when unsure.",
        "8. Shell calls are separate processes: pass workdir or use absolute paths.",
        "9. Use update_todo for multi-step work and mark items done as you go.",
        "10. Keep explanations short.",
        "11. Write files straight to their final path; do not copy or move afterwards.",
        "12. Stay under the per-turn tool limits; when one is hit, answer with what you have.",
    ]
    parts += web_section() if web else general_section()
    desktop = desktop_path()
    if desktop:
        parts.insert(1, f"Desktop: {desktop} (use this exact path for 'the desktop'; "
                        f"never use {Path.home() / 'Desktop'}, it is stale)")
    agents = read_agents_md(cfg.workspace)
    if agents:
        parts += ["", "PROJECT INSTRUCTIONS (AGENTS.md)", agents]
    return "\n".join(parts)


def resolve_path(workspace: Path, value) -> Path:
    """Expand ~ and env vars; relative paths are based at the workspace."""
    text = str(value or "").strip().strip('"')
    if not text:
        raise ToolError("path is required")
    text = re.sub(r"\$\{?env:(\w+)\}?", lambda m: os.environ.get(m.group(1), m.group(0)), text)
    text = os.path.expandvars(os.path.expanduser(text))
    path = Path(text)
    if not path.is_absolute():
        path = workspace / path
    path = path.resolve()

    # Models trained on the default layout keep writing to %USERPROFILE%\Desktop,
    # which is stale when OneDrive has redirected known folders.
    stale = Path.home() / "Desktop"
    real = desktop_path()
    if real and real != stale:
        try:
            path = real / path.relative_to(stale)
        except ValueError:
            pass
    return path


def normalize_path_args(h, name: str, args: dict) -> None:
    """Resolve known-folder aliases so summaries, diffs and logs show the real path."""
    if name in {"read_file", "write_file", "edit_file", "list_dir", "search_files"} and args.get("path"):
        try:
            args["path"] = str(resolve_path(h.cfg.workspace, args["path"]))
        except ToolError:
            pass


def remap_desktop_text(text: str) -> str:
    """Shell commands copied the stale %USERPROFILE%\\Desktop alias; point them at the real one."""
    stale = Path.home() / "Desktop"
    real = desktop_path()
    if real and real != stale:
        return re.sub(re.escape(str(stale)), lambda _: str(real), text, flags=re.IGNORECASE)
    return text


def render_todo(items: list[dict]) -> str:
    if not items:
        return "(empty)"
    marks = {"pending": "[ ]", "doing": "[>]", "done": "[x]"}
    return "\n".join(f"{marks[item['status']]} {item['task']}" for item in items)


def message_size(message: dict) -> int:
    total = len(str(message.get("content") or ""))
    for call in message.get("tool_calls") or []:
        total += len(str(call.get("name") or ""))
        total += len(json.dumps(call.get("arguments") or {}, ensure_ascii=False, default=str))
    return total


DIGEST_CHARS = 2400              # max size of the "earlier in this chat" digest
DIGEST_HEAD = ("EARLIER IN THIS CHAT (older messages were trimmed to fit the context window; "
               "this is a short digest of them, oldest first):")


def _flat(text, width: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def _digest_lines(dropped: list[dict]) -> list[str]:
    """One line per dropped user turn: what was asked and the final reply."""
    turns: list[list[str]] = []
    for message in dropped:
        role = message.get("role")
        if role == "user":
            turns.append([_flat(message.get("content"), 220), ""])
        elif role == "assistant" and turns and not message.get("tool_calls") and message.get("content"):
            turns[-1][1] = _flat(message.get("content"), 320)
    return [f"- User asked: {ask}" + (f" | You replied: {reply}" if reply else "")
            for ask, reply in turns]


def trim_history(messages: list[dict], budget: int) -> None:
    """Keep whole user turns and valid tool-call groups; drop the oldest first.

    Dropped turns are not forgotten outright: a compact digest of what the user asked
    (and the final answer) stays at messages[1], so "what did I ask before?" still works.
    """
    def total() -> int:
        return sum(message_size(m) for m in messages)

    if total() > budget:
        for message in messages[1:]:
            content = str(message.get("content") or "")
            if message.get("role") == "tool" and len(content) > 1500:
                message["content"] = content[:800] + "\n...[trimmed]...\n" + content[-400:]
                if total() <= budget:
                    return
    cap = max(400, min(DIGEST_CHARS, budget // 4))
    while True:
        has_digest = len(messages) > 1 and bool(messages[1].get("digest"))
        first = 2 if has_digest else 1
        if len(messages) <= first + 1 or total() <= budget:
            break
        nxt = next((i for i in range(first + 1, len(messages)) if messages[i].get("role") == "user"), None)
        if nxt is None:
            break
        lines = str(messages[1].get("content") or "").splitlines()[1:] if has_digest else []
        lines += _digest_lines(messages[first:nxt])
        while lines and sum(len(l) + 1 for l in lines) > cap:
            lines.pop(0)                     # forget the oldest entries first
        digest = [{"role": "system", "digest": True,
                   "content": DIGEST_HEAD + "\n" + "\n".join(lines)}] if lines else []
        messages[1:nxt] = digest

    # A single long turn can exceed the budget by itself: its tool-call arguments
    # (whole file contents) and observations are re-sent on every step.
    last_calls = max((i for i, m in enumerate(messages) if m.get("tool_calls")), default=-1)
    last_tool = max((i for i, m in enumerate(messages) if m.get("role") == "tool"), default=-1)
    for index, message in enumerate(messages[1:], 1):
        if total() <= budget:
            return
        if message.get("tool_calls") and index != last_calls:
            for call in message["tool_calls"]:
                call["arguments"] = {"_trimmed": "already executed; see the tool result"}
        elif message.get("role") == "tool":
            content = str(message.get("content") or "")
            if index == last_tool:
                if len(content) > 600:
                    message["content"] = content[:300] + "\n...[trimmed]...\n" + content[-150:]
            elif len(content) > 200:
                message["content"] = content.splitlines()[0][:200] + "\n...[trimmed]..."
    # Last resort: drop the oldest tool-call groups of the current turn, newest kept.
    while total() > budget:
        groups = [i for i, m in enumerate(messages[1:], 1) if m.get("tool_calls")]
        if len(groups) < 2:
            # Only one tool-call group left and still over budget: squeeze it.
            if groups:
                idx = groups[0]
                # Trim the assistant's tool-call arguments
                msg = messages[idx]
                if msg.get("tool_calls"):
                    for call in msg["tool_calls"]:
                        call["arguments"] = {"_trimmed": "already executed; see the tool result"}
                # Trim the following tool message(s)
                end = idx + 1
                while end < len(messages) and messages[end].get("role") == "tool":
                    content = str(messages[end].get("content") or "")
                    if len(content) > 200:
                        messages[end]["content"] = content.splitlines()[0][:200] + "\n...[trimmed]..."
                    end += 1
                if total() <= budget:
                    return
            break
        start = groups[0]
        end = start + 1
        while end < len(messages) and messages[end].get("role") == "tool":
            end += 1
        del messages[start:end]


def merge_ollama_event(state: dict, data: dict) -> dict:
    msg = data.get("message") or {}
    state["content"] += msg.get("content") or ""
    state["thinking"] += msg.get("thinking") or ""
    for tool_call in msg.get("tool_calls") or []:
        function = tool_call.get("function") or {}
        name = function.get("name") or ""
        arguments = function.get("arguments")
        try:
            key = (name, json.dumps(arguments, sort_keys=True, ensure_ascii=False))
        except TypeError:
            key = (name, str(arguments))
        if key in state["seen"]:
            continue
        state["seen"].add(key)
        state["tool_calls"].append({"name": name, "arguments": arguments})
    if data.get("done"):
        state["done"] = True
        state["done_reason"] = data.get("done_reason") or ""
        state["eval_count"] = int(data.get("eval_count") or 0)
        state["prompt_eval_count"] = int(data.get("prompt_eval_count") or 0)
        state["eval_duration"] = float(data.get("eval_duration") or 0)
        state["load_duration"] = float(data.get("load_duration") or 0)
    return state

# --------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------
def size_str(path: Path) -> str:
    try:
        return f"{path.stat().st_size:,} bytes"
    except OSError:
        return "unknown size"


def tool_shell(h, args: dict) -> str:
    command = str(args.get("command", "")).strip()
    if not command:
        raise ToolError("command is required")
    # shortcut: a quoted "&&" is rejected too; rare enough to keep the check dumb.
    if "&&" in command or "||" in command:
        raise ToolError("PowerShell 5.1 has no && or ||; join commands with ';' "
                        "or make separate shell calls")
    try:
        timeout = int(args.get("timeout", SHELL_TIMEOUT))
    except (TypeError, ValueError):
        timeout = SHELL_TIMEOUT
    timeout = max(1, min(timeout, SHELL_TIMEOUT_MAX))
    workdir = resolve_path(h.cfg.workspace, args.get("workdir") or ".")
    if not workdir.is_dir():
        raise ToolError(f"workdir is not a directory: {workdir}")
    command = remap_desktop_text(command)

    # Force UTF-8 on the child's redirected output, then decode it as UTF-8.
    wrapped = "$OutputEncoding=[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; " + command
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", wrapped],
            cwd=str(workdir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        # shortcut: only the shell is killed; grandchildren may survive.
        return f"ERROR: command timed out after {timeout}s and was killed."

    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    parts = [f"exit_code: {proc.returncode}"]
    if out:
        parts.append("stdout:\n" + out)
    if err:
        parts.append("stderr:\n" + err)
    if not out and not err:
        parts.append("(no output)")
    return "\n".join(parts)


def tool_list_dir(h, args: dict) -> str:
    path = resolve_path(h.cfg.workspace, args.get("path") or ".")
    if not path.exists():
        raise ToolError(f"not found: {path}")
    if not path.is_dir():
        raise ToolError(f"not a directory: {path}")
    recursive = bool(args.get("recursive", False))
    entries: list[str] = []

    if recursive:
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            base = Path(dirpath)
            entries.extend(str(base / d) + os.sep for d in dirnames)
            entries.extend(f"{base / f}  ({size_str(base / f)})" for f in sorted(filenames))
            if len(entries) >= LIST_MAX_ENTRIES:
                break
    else:
        for child in sorted(path.iterdir(), key=lambda c: (c.is_file(), c.name.lower())):
            entries.append(f"{child}{os.sep}" if child.is_dir() else f"{child}  ({size_str(child)})")

    if not entries:
        return f"{path}: empty"
    note = f" (stopped at {LIST_MAX_ENTRIES} entries)" if len(entries) >= LIST_MAX_ENTRIES else ""
    return f"{path} ({len(entries)} entries){note}:\n" + "\n".join(entries[:LIST_MAX_ENTRIES])


def tool_read_file(h, args: dict) -> str:
    path = resolve_path(h.cfg.workspace, args.get("path", ""))
    if not path.is_file():
        raise ToolError(f"not a file: {path}")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(str(exc)) from exc

    lines = text.splitlines()
    total = len(lines)
    try:
        offset = int(args.get("offset", 1) or 1)
    except (TypeError, ValueError):
        offset = 1
    try:
        limit = int(args.get("limit", READ_MAX_LINES) or READ_MAX_LINES)
    except (TypeError, ValueError):
        limit = READ_MAX_LINES
    offset = max(1, offset)
    limit = max(1, min(limit, READ_HARD_MAX))
    if total and offset > total:
        raise ToolError(f"offset {offset} is past the end of the file ({total} lines)")

    chunk = lines[offset - 1: offset - 1 + limit]
    end = offset + len(chunk) - 1 if chunk else offset - 1
    header = f"{path} (lines {offset}-{end} of {total}; line numbers are reference only):"
    body = "\n".join(f"{number:>5}| {line}" for number, line in enumerate(chunk, offset))
    return header + "\n" + (body if chunk else "(empty file)")


def tool_write_file(h, args: dict) -> str:
    path = resolve_path(h.cfg.workspace, args.get("path", ""))
    content = args.get("content")
    if content is None:
        raise ToolError("content is required")
    if path.exists() and path.is_dir():
        raise ToolError(f"path is a directory: {path}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(content), encoding="utf-8")
    except OSError as exc:
        raise ToolError(str(exc)) from exc
    return f"wrote {len(str(content))} chars to {path}"


def tool_edit_file(h, args: dict) -> str:
    path = resolve_path(h.cfg.workspace, args.get("path", ""))
    if not path.is_file():
        raise ToolError(f"not a file: {path}")
    old = args.get("old")
    new = args.get("new")
    if not isinstance(old, str) or not old:
        raise ToolError("old is required and must be non-empty (use write_file to create a file)")
    if not isinstance(new, str):
        raise ToolError("new is required (use an empty string to delete)")
    replace_all = bool(args.get("replace_all", False))
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ToolError(str(exc)) from exc
    count = text.count(old)
    if count == 0:
        raise ToolError(f"old text not found in {path}")
    if count > 1 and not replace_all:
        raise ToolError(f"old text occurs {count} times in {path}; add more context or set replace_all")
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    try:
        path.write_text(updated, encoding="utf-8")
    except OSError as exc:
        raise ToolError(str(exc)) from exc
    return f"edited {path} ({count if replace_all else 1} replacement(s))"


def tool_search_files(h, args: dict) -> str:
    pattern = str(args.get("pattern", "")).strip()
    if not pattern:
        raise ToolError("pattern is required")
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ToolError(f"invalid regex: {exc}") from exc

    base = resolve_path(h.cfg.workspace, args.get("path") or ".")
    if not base.exists():
        raise ToolError(f"not found: {base}")
    name_glob = str(args.get("glob") or "*").lower()
    matches: list[str] = []
    scanned = 0
    truncated = False

    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for name in filenames:
            if not fnmatch.fnmatch(name.lower(), name_glob):
                continue
            scanned += 1
            if scanned > SEARCH_MAX_FILES:
                truncated = True
                break
            file_path = Path(dirpath) / name
            try:
                if file_path.stat().st_size > SEARCH_MAX_BYTES:
                    continue
                raw = file_path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw[:4096]:
                continue
            text = raw.decode("utf-8", "replace")
            for line_no, line in enumerate(text.splitlines(), 1):
                if regex.search(line):
                    matches.append(f"{file_path}:{line_no}: {line.strip()[:300]}")
                    if len(matches) >= SEARCH_MAX_MATCHES:
                        truncated = True
                        break
            if truncated:
                break
        if truncated:
            break

    if not matches:
        return f"no matches for {pattern!r} under {base} (scanned {scanned} files)"
    header = f"{len(matches)} match(es) for {pattern!r} under {base}:"
    if truncated:
        header += f" (stopped at {SEARCH_MAX_FILES} files / {SEARCH_MAX_MATCHES} matches)"
    return header + "\n" + "\n".join(matches)


def tool_update_todo(h, args: dict) -> str:
    items = args.get("items")
    if not isinstance(items, list) or not items:
        raise ToolError("items must be a non-empty list")
    cleaned: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            raise ToolError("each item must be an object with task and status")
        task = str(item.get("task") or "").strip()
        status = str(item.get("status") or "pending").lower()
        if not task:
            raise ToolError("each item needs a non-empty task")
        if status not in {"pending", "doing", "done"}:
            raise ToolError(f"invalid status {status!r}; use pending, doing, or done")
        cleaned.append({"task": task, "status": status})
    if len(cleaned) > MAX_TODO_ITEMS:
        raise ToolError(f"too many todo items (max {MAX_TODO_ITEMS})")
    h.todo = cleaned
    return "todo updated:\n" + render_todo(cleaned)


def tool_search_history(h, args: dict) -> str:
    date = str(args.get("date") or "").strip()
    keyword = str(args.get("keyword") or "").strip()
    return h.store.history_report(date, keyword, exclude=h.session_id, max_chars=h.tool_chars)


# -- web search (only reachable from /search) -------------------------------
SEARCH_TIMEOUT = 15
SEARCH_RESULTS = 8
# DuckDuckGo answers its bot check (HTTP 202 anomaly.js) to desktop user agents but
# still serves the lite results page to mobile ones; the second is the fallback.
SEARCH_UAS = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Mobile Safari/537.36",
)


class SearchError(Exception):
    """The search could not be done; the caller must not answer from memory."""


def ddg_result_url(link: str) -> str:
    """Unwrap DuckDuckGo's //duckduckgo.com/l/?uddg=<url> redirect."""
    link = html.unescape(link)
    match = re.search(r"[?&]uddg=([^&]+)", link)
    if match:
        link = urllib.parse.unquote(match.group(1))
    return "https:" + link if link.startswith("//") else link


def web_search(query: str, limit: int = SEARCH_RESULTS) -> list[tuple[str, str, str]]:
    """DuckDuckGo lite results as (title, url, snippet). Keyless, stdlib only."""
    query = str(query or "").strip()
    if not query:
        raise SearchError("empty query")
    url = "https://lite.duckduckgo.com/lite/?q=" + urllib.parse.quote(query)
    body = ""
    for agent in SEARCH_UAS:
        request = urllib.request.Request(
            url, headers={"User-Agent": agent, "Accept-Language": "en-US,en;q=0.9"})
        try:
            with urllib.request.urlopen(request, timeout=SEARCH_TIMEOUT) as response:
                body = response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            if exc.code in (202, 403, 429, 503):
                body = ""
                continue
            raise SearchError(f"DuckDuckGo HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SearchError(f"cannot reach DuckDuckGo ({getattr(exc, 'reason', exc)})") from exc
        if "anomaly.js" in body or "challenge-form" in body:   # its bot check, not a result page
            body = ""
            continue
        break
    if not body:
        raise SearchError("DuckDuckGo is refusing automated searches from this network "
                          "(bot check or rate limit); wait a few minutes and try /search again")

    links = re.findall(r"<a rel=\"nofollow\" href=\"([^\"]+)\" class='result-link'>(.*?)</a>",
                       body, re.S)
    snippets = re.findall(r"<td class='result-snippet'>(.*?)</td>", body, re.S)
    if not links:
        raise SearchError("DuckDuckGo returned no results for this query")

    def text_of(raw: str) -> str:
        plain = html.unescape(re.sub(r"<[^>]+>", " ", raw)).replace("\xa0", " ")
        return re.sub(r"\s+", " ", plain).strip()

    return [(text_of(title) or "untitled", ddg_result_url(link),
             text_of(snippets[index]) if index < len(snippets) else "")
            for index, (link, title) in enumerate(links[:limit])]


def search_block(query: str, results: list[tuple[str, str, str]], cap: int) -> str:
    """Format results for the model. The header says where they came from and when."""
    lines = [f"[WEB RESULTS for {query!r} · DuckDuckGo · {datetime.now():%Y-%m-%d %H:%M} · "
             f"answer from these; they can be stale or wrong]"]
    for index, (title, link, snippet) in enumerate(results, 1):
        lines.append(f"{index}. {title}\n   {link}\n   {snippet}")
    return clip("\n".join(lines), cap)


def tool_web_search(h, args: dict) -> str:
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query is required")
    for previous in h.web_queries:
        if query_overlap(query, previous) >= 0.6:
            raise ToolError(f"you already searched for something very close to {previous!r}. "
                            "Refine it or answer from the results you have")
    h.web_queries.append(query)
    return search_block(query, web_search(query, 6), h.tool_chars)


TOOL_FUNCS = {
    "shell": tool_shell,
    "list_dir": tool_list_dir,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "edit_file": tool_edit_file,
    "search_files": tool_search_files,
    "update_todo": tool_update_todo,
    "search_history": tool_search_history,
}

# Kept out of TOOL_FUNCS on purpose: the web is reachable only from a /search turn.
WEB_TOOL_FUNCS = {"web_search": tool_web_search}
WEB_MAX_CALLS = 2                  # searches per /search turn, then the tool is dropped

TOOL_TURN_BUDGETS = {             # max calls of one tool per user turn
    "web_search": 3, "shell": 12, "list_dir": 6, "read_file": 8, "write_file": 4,
    "edit_file": 6, "search_files": 5, "update_todo": 8,
}


def query_overlap(a: str, b: str) -> float:
    """Jaccard overlap of word tokens; >= 0.6 means 'same search'."""
    atok = set(re.findall(r"[a-z0-9]+", str(a).lower()))
    btok = set(re.findall(r"[a-z0-9]+", str(b).lower()))
    if not atok or not btok:
        return 0.0
    return len(atok & btok) / len(atok | btok)


def execute_tool(h, name: str, args: dict) -> str:
    func = TOOL_FUNCS.get(name)
    if func is None:
        if name in WEB_TOOL_FUNCS:
            if not getattr(h, "web", False):
                return "ERROR: web_search only exists inside /search. Say you have no web access."
            func = WEB_TOOL_FUNCS[name]
        else:
            return f"ERROR: unknown tool {name!r}. Available: {', '.join(TOOL_FUNCS)}"
    if not getattr(h, "web", False) and name in ("write_file", "edit_file"):
        body = str(args.get("content") if name == "write_file" else args.get("new") or "")
        if PROSE_Q.search(body) and not CODE_HINT.search(body):
            return ("ERROR: that looks like general-knowledge prose, which is out of scope. "
                    "Do not write it; tell the user to use /search.")
    try:
        return clip(str(func(h, args)), h.tool_chars)
    except ToolError as exc:
        return f"ERROR: {exc}"
    except SearchError as exc:
        return f"ERROR: search failed: {exc}"
    except Exception as exc:  # a broken tool must never kill the loop
        return f"ERROR: {type(exc).__name__}: {exc}"


def clip(text: str, limit: int = MAX_TOOL_CHARS) -> str:
    s = str(text)
    if len(s) <= limit:
        return s
    head = limit * 2 // 3
    tail = limit - head
    return s[:head] + f"\n...[truncated {len(s) - limit} chars]...\n" + s[-tail:]

# Add/remove a tool here and in TOOL_FUNCS, then update the prompt.
TOOL_SCHEMAS = [
    {"type": "function", "function": {
        "name": "shell",
        "description": "Run a PowerShell 5.1 command as the current user. Full disk access. Each call is a new process; cwd defaults to the workspace, or pass workdir. Killed after timeout seconds.",
        "parameters": {"type": "object", "properties": {
            "command": {"type": "string", "description": "PowerShell command to run."},
            "workdir": {"type": "string", "description": "Directory to run in. Defaults to the workspace."},
            "timeout": {"type": "integer", "description": f"Seconds before the command is killed (default {SHELL_TIMEOUT}, max {SHELL_TIMEOUT_MAX})."},
        }, "required": ["command"]},
    }},
    {"type": "function", "function": {
        "name": "list_dir",
        "description": "List a directory. Directories end with a path separator and files show their size.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Directory path, absolute or relative to the workspace. Defaults to the workspace."},
            "recursive": {"type": "boolean", "description": "Walk subdirectories (capped at 500 entries)."},
        }, "required": []},
    }},
    {"type": "function", "function": {
        "name": "read_file",
        "description": "Read a UTF-8 text file. Output lines are prefixed with line numbers for reference; do not include those prefixes in edit_file old text. Use offset/limit for large files.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "File path, absolute or relative to the workspace."},
            "offset": {"type": "integer", "description": "1-based line to start at (default 1)."},
            "limit": {"type": "integer", "description": f"Maximum lines to return (default {READ_MAX_LINES})."},
        }, "required": ["path"]},
    }},
    {"type": "function", "function": {
        "name": "write_file",
        "description": "Create or overwrite a text file. Parent directories are created automatically. Overwrites are permanent.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "File path, absolute or relative to the workspace."},
            "content": {"type": "string", "description": "Full file content."},
        }, "required": ["path", "content"]},
    }},
    {"type": "function", "function": {
        "name": "edit_file",
        "description": "Replace exact text in a file. Fails if old is not found, or occurs more than once unless replace_all is true.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "File path, absolute or relative to the workspace."},
            "old": {"type": "string", "description": "Exact text to replace (non-empty)."},
            "new": {"type": "string", "description": "Replacement text; empty string deletes it."},
            "replace_all": {"type": "boolean", "description": "Replace every occurrence instead of requiring exactly one."},
        }, "required": ["path", "old", "new"]},
    }},
    {"type": "function", "function": {
        "name": "search_files",
        "description": "Search file contents with a case-sensitive regular expression. Prefix (?i) for case-insensitive. Skips .git, node_modules, caches, and binaries.",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string", "description": "Regular expression to search for."},
            "path": {"type": "string", "description": "Directory to search, absolute or relative to the workspace. Defaults to the workspace."},
            "glob": {"type": "string", "description": "Filename filter such as '*.py'. Defaults to all files."},
        }, "required": ["pattern"]},
    }},
    {"type": "function", "function": {
        "name": "update_todo",
        "description": "Replace the task checklist. Use it for multi-step work and mark items done as you go.",
        "parameters": {"type": "object", "properties": {
            "items": {"type": "array", "description": "Full checklist, max 12 items.", "items": {
                "type": "object",
                "properties": {
                    "task": {"type": "string"},
                    "status": {"type": "string", "enum": ["pending", "doing", "done"]},
                },
                "required": ["task", "status"],
            }},
        }, "required": ["items"]},
    }},
    {"type": "function", "function": {
        "name": "search_history",
        "description": "Look up what the user asked in earlier saved chats, by date and/or keyword. Use it whenever the user asks what they said or asked before, or on a certain day.",
        "parameters": {"type": "object", "properties": {
            "date": {"type": "string", "description": "A date or period in plain words, e.g. 'November 15', '2026-11-15', 'yesterday', 'last week'. Optional."},
            "keyword": {"type": "string", "description": "Only prompts containing this word. Optional."},
        }, "required": []},
    }},
]

# Sent to the model only during a /search turn, together with the prefetched results.
WEB_SEARCH_SCHEMA = {"type": "function", "function": {
    "name": "web_search",
    "description": "Search the web with DuckDuckGo. Only available during /search. Use it when the results you were given are thin, off-topic, or you need a different query.",
    "parameters": {"type": "object", "properties": {
        "query": {"type": "string", "description": "Search words, e.g. 'nike dri-fit shirt price'."},
    }, "required": ["query"]},
}}

# --------------------------------------------------------------------------
# Presentation
# --------------------------------------------------------------------------
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")

LOGO = (
    "██████╗  ██████╗",
    "██╔══██╗██╔════╝",
    "██║  ██║██║",
    "██║  ██║██║",
    "██████╔╝╚██████╗",
    "╚═════╝  ╚═════╝",
)
LOGO_WIDTH = max(len(row) for row in LOGO)
LOGO_INDENT = 2 + LOGO_WIDTH + 4
LOGO_STYLES = ("1", "1", "90", "90", "2", "2")

TOOL_LABELS = {
    "shell": "SHELL",
    "list_dir": "LIST",
    "read_file": "READ",
    "write_file": "WRITE",
    "edit_file": "EDIT",
    "search_files": "SEARCH",
    "update_todo": "TODO",
}


def strip_ansi(text: str) -> str:
    return ANSI_RE.sub("", str(text))


def visible_len(text: str) -> int:
    return len(strip_ansi(text))


def ellipsize(text: str, width: int) -> str:
    text = strip_ansi(str(text))
    if width <= 0:
        return ""
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def shorten_left(text: str, width: int) -> str:
    text = strip_ansi(str(text))
    return text if len(text) <= width else "…" + text[-(width - 1):]


def fmt_time(seconds: float) -> str:
    if seconds < 1:
        return f"{seconds:.2f}s"
    if seconds < 10:
        return f"{seconds:.1f}s"
    if seconds < 60:
        return f"{seconds:.0f}s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes}m {rest:02d}s"


def fmt_tool(name: str) -> str:
    return TOOL_LABELS.get(name, (name or "?").replace("_", " ").upper())


def one_line(value) -> str:
    return " ".join(str(value or "").split())


def parse_arguments(raw) -> dict:
    if raw is None or raw == "":
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        raw = json.loads(raw)
    if not isinstance(raw, dict):
        raise ValueError("arguments must be a JSON object")
    return raw


def args_summary(name: str, args: dict) -> str:
    def field(key: str) -> str:
        return one_line(args.get(key, ""))

    if name == "shell":
        text = field("command") or "(no command)"
        if args.get("workdir"):
            text += f"  (in {field('workdir')})"
        return text
    if name == "list_dir":
        return (field("path") or ".") + ("  recursive" if args.get("recursive") else "")
    if name == "read_file":
        extra = []
        if args.get("offset"):
            extra.append(f"from line {args['offset']}")
        if args.get("limit"):
            extra.append(f"{args['limit']} lines")
        return (field("path") or "(no path)") + (("  " + " · ".join(extra)) if extra else "")
    if name == "write_file":
        content = str(args.get("content") or "")
        lines = content.count("\n") + 1 if content else 0
        plural = "s" if lines != 1 else ""
        return f"{field('path') or '(no path)'}  ({len(content):,} chars · {lines} line{plural})"
    if name == "edit_file":
        suffix = "  all" if args.get("replace_all") else ""
        return (field("path") or "(no path)") + suffix
    if name == "search_files":
        text = f"/{field('pattern')}/"
        if args.get("glob"):
            text += f"  in {field('glob')}"
        return text + f"  under {field('path') or '.'}"
    if name == "update_todo":
        items = args.get("items") if isinstance(args.get("items"), list) else []
        return f"{len(items)} item{'s' if len(items) != 1 else ''}"
    return one_line(json.dumps(args, ensure_ascii=False, default=str))

class Spinner:
    """A tiny daemon-thread spinner. Silent unless stdout is a real terminal."""

    FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

    def __init__(self, ui: "UI", prefix: str, label: str = "THINKING"):
        self.ui = ui
        self.prefix = prefix
        self.label = label
        self.enabled = ui.spinner_enabled
        self.elapsed = 0.0
        self._start = 0.0
        self._width = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "Spinner":
        self._start = time.perf_counter()
        if self.enabled:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def _run(self) -> None:
        index = 0
        while not self._stop.wait(0.08):
            frame = self.FRAMES[index % len(self.FRAMES)]
            elapsed = time.perf_counter() - self._start
            line = (
                f"{self.prefix}  {self.ui.blue(frame)} {self.ui.gray(self.label)}"
                f"   {self.ui.gray(fmt_time(elapsed))}"
            )
            width = visible_len(line)
            pad = " " * max(0, self._width - width)
            self.ui.stream.write("\r" + line + pad)
            self.ui.stream.flush()
            self._width = max(self._width, width)
            index += 1

    def __exit__(self, *exc) -> bool:
        self.elapsed = time.perf_counter() - self._start
        if self._thread:
            self._stop.set()
            self._thread.join(timeout=1)
            if self._width:
                self.ui.stream.write("\r" + " " * self._width + "\r")
                self.ui.stream.flush()
        return False


class UI:
    """Monochrome Apple-ish terminal rendering with one blue accent."""

    def __init__(self, color: str = "auto", stream=None):
        self.stream = stream or sys.stdout
        try:
            self.tty = bool(self.stream.isatty())
        except (AttributeError, ValueError):
            self.tty = False
        no_color = "NO_COLOR" in os.environ
        self.color = color == "always" or (color == "auto" and self.tty and not no_color)
        if color == "never":
            self.color = False
        self.spinner_enabled = self.tty
        try:
            columns = shutil.get_terminal_size((80, 24)).columns
        except OSError:
            columns = 80
        self.width = max(40, min(columns, 88))

    def _paint(self, text, code: str) -> str:
        return f"\x1b[{code}m{text}\x1b[0m" if self.color else str(text)

    def gray(self, text) -> str:
        return self._paint(text, "90")

    def strong(self, text) -> str:
        return self._paint(text, "1")

    def blue(self, text) -> str:
        return self._paint(text, "38;5;33")

    def green(self, text) -> str:
        return self._paint(text, "92")

    def red(self, text) -> str:
        return self._paint(text, "91")

    def amber(self, text) -> str:
        return self._paint(text, "93")

    def out(self, text: str = "") -> None:
        print(text, file=self.stream)

    def row(self, left: str, right: str = "", indent: str = "  ") -> str:
        if not right:
            return indent + left
        space = max(2, self.width - visible_len(indent) - visible_len(left) - visible_len(right))
        return indent + left + " " * space + right

    @staticmethod
    def _lines(text: str) -> list[str]:
        clean = strip_ansi(str(text)).replace("\r\n", "\n").replace("\r", "\n")
        lines = [line.rstrip() for line in clean.split("\n")]
        while lines and not lines[-1]:
            lines.pop()
        return lines or [""]

    def prompt(self) -> str:
        return "\n" + self.gray("YOU") + " " + self.blue("›") + " "

    def spec(self, label: str, value: str) -> str:
        return self.gray(label.ljust(9)) + "  " + self.strong(value)

    def banner(self, cfg, db_path: Path | None) -> None:
        stamp = datetime.now().strftime("%Y-%m-%d · %H:%M")
        threads = f"{cfg.threads} threads" if cfg.threads else "auto threads"
        info = [
            self.strong("D E E P C O D E"),
            self.gray("CODING AGENT"),
            self.blue("─" * 36),
            self.spec("MODEL", cfg.model),
            self.spec("BACKEND", f"{cfg.backend} · ctx {cfg.ctx} · {threads}"),
            self.spec("API", shorten_left(str(cfg.api), 46)),
            self.spec("WORKSPACE", shorten_left(str(cfg.workspace), 46)),
            self.spec("SESSION", stamp),
            self.spec("HISTORY", shorten_left(str(db_path), 46) if db_path else "not saved"),
        ]
        logo = [self._paint(row.ljust(LOGO_WIDTH), LOGO_STYLES[i]) for i, row in enumerate(LOGO)]
        if self.width >= 78:
            for row, line in zip(logo, info):
                self.out("  " + row + "    " + line)
            for line in info[len(logo):]:
                self.out(" " * LOGO_INDENT + line)
        else:
            for row in logo:
                self.out("  " + row)
            self.out()
            for line in info:
                self.out("  " + line)
        self.out()
        self.out(
            "  " + self.gray("Type a request.") + "  "
            + self.strong("/new") + self.gray(" resets.") + "  "
            + self.strong("/history") + self.gray(" past chats.") + "  "
            + self.strong("/search") + self.gray(" web.") + "  "
            + self.strong("/bot") + self.gray(" starts bot.") + "  "
            + self.strong("/exit") + self.gray(" quits.") + "  "
            + self.strong("Ctrl+C") + self.gray(" aborts.")
        )

    def step_prefix(self, number: int) -> str:
        return "  " + self.blue("STEP") + " " + self.strong(f"{number:02d}")

    def step(self, number: int, seconds: float, generated: int = 0, rate: float = 0.0) -> None:
        bits = [fmt_time(seconds)]
        if generated:
            bits.append(f"{generated} tok")
        if rate > 0:
            bits.append(f"{rate:.1f}/s")
        self.out(self.row(self.step_prefix(number), self.gray(" · ".join(bits))))

    def tool_prefix(self, name: str, summary: str = "") -> str:
        indent = "    "
        label = self.gray(fmt_tool(name).ljust(7))
        room = self.width - len(indent) - 9 - 22
        text = ellipsize(summary, max(8, room))
        return indent + label + ("  " + self.strong(text) if text else "")

    def tool(self, name: str, summary: str, seconds: float | None = None) -> None:
        indent = "    "
        duration = self.gray(fmt_time(seconds)) if seconds is not None else ""
        room = self.width - len(indent) - 9 - visible_len(duration) - 2
        left = self.gray(fmt_tool(name).ljust(7)) + "  " + self.strong(ellipsize(summary, max(16, room)))
        self.out(self.row(left, duration, indent=indent))

    def note(self, label: str, text: str, paint, limit: int | None = 8) -> None:
        lines = self._lines(text)
        shown = lines if limit is None else lines[:limit]
        self.out("    " + self.gray(label))
        for line in shown:
            self.out("    │ " + paint(line))
        if len(shown) < len(lines):
            self.out("    │ " + self.gray(f"… +{len(lines) - len(shown)} lines"))

    def thought(self, text: str) -> None:
        self.note("THINK", text, self.gray)

    def say(self, text: str) -> None:
        self.note("SAY", text, self.gray)

    def todo(self, items: list[dict]) -> None:
        marks = {
            "done": ("✓", self.green, self.gray),
            "doing": ("›", self.blue, self.strong),
            "pending": ("·", self.gray, self.gray),
        }
        for item in items:
            mark, paint, text_paint = marks.get(item.get("status"), marks["pending"])
            self.out("    │ " + paint(mark) + " " + text_paint(item.get("task", "")))

    def diff(self, args: dict) -> None:
        path = str(args.get("path") or "")
        if path:
            self.out("    │ " + self.gray("edited " + path))
        old = str(args.get("old") or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        new = str(args.get("new") or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
        lines = [("-", line) for line in old] + [("+", line) for line in new]
        cap = 12
        for sign, line in lines[:cap]:
            paint = self.red if sign == "-" else self.green
            self.out("    │ " + paint(sign + " " + line))
        if len(lines) > cap:
            self.out("    │ " + self.gray(f"… +{len(lines) - cap} lines"))

    def _block(self, lines: list[str], cap: int, paint, header: str | None = None) -> None:
        if header is not None:
            self.out("    │ " + header)
            cap -= 1
        for line in lines[:max(0, cap)]:
            self.out(("    │ " + paint(line)) if line else "    │")
        if len(lines) > cap:
            self.out("    │ " + self.gray(f"… +{len(lines) - cap} lines · full output in chat history"))

    def result(self, observation: str, error: bool = False) -> None:
        lines = self._lines(observation)
        if error:
            self._block(lines, 15, self.red)
            return
        header = None
        if lines[0].startswith("exit_code:"):
            code = lines[0].split(":", 1)[1].strip()
            body = [line for line in lines[1:] if line not in {"stdout:", "stderr:"} and line.strip()]
            count = len(body)
            label = f"exit {code}" + (f" · {count} line{'s' if count != 1 else ''}" if count else " · no output")
            header = self.green(label) if code == "0" else self.red(label)
            lines = body
        self._block(lines, 15, self.gray, header=header)

    def warn(self, message: str) -> None:
        self.out("  " + self.amber("! WARN") + "    " + self.strong(message))

    def error(self, message: str) -> None:
        self.out("  " + self.red("✗ ERROR") + "    " + self.strong(message))

    def stop(self, message: str) -> None:
        self.out("  " + self.amber("■ STOP") + "    " + self.strong(message))

    def aborted(self) -> None:
        self.out("  " + self.amber("■ ABORTED") + "    " + self.gray("returned to prompt"))

    def meta(self, text: str) -> None:
        self.out("  " + self.gray(text))

    def help(self) -> None:
        self.out()
        self.out("  " + self.gray("COMMANDS"))
        self.out("  " + self.strong("/new") + self.gray("             start a fresh chat (the old one stays saved)"))
        self.out("  " + self.strong("/history [N|all]") + self.gray("  list recent chats"))
        self.out("  " + self.strong("/resume [N]") + self.gray("       reopen a chat from the list"))
        self.out("  " + self.strong("/rename TITLE") + self.gray("     rename the current chat"))
        self.out("  " + self.strong("/delete N") + self.gray("         delete a chat from the list"))
        self.out("  " + self.strong("/search QUERY") + self.gray("     search the web and answer from the results"))
        self.out("  " + self.strong("/bot") + self.gray("              start Telegram bot (background)"))
        self.out("  " + self.strong("/bot-stop") + self.gray("           stop Telegram bot"))
        self.out("  " + self.strong("/exit") + self.gray("             quit (or /quit)"))
        self.out("  " + self.strong("/help") + self.gray("             this list"))
        self.out()

    def history(self, rows: list[dict], current: int | None = None,
                hints: tuple[tuple[str, str], ...] = (("/resume N", "open"), ("/delete N", "remove"))) -> None:
        self.out()
        if not rows:
            self.out("  " + self.gray("No saved chats yet."))
            self.out()
            return
        self.out("  " + self.gray("RECENT CHATS"))
        for index, row in enumerate(rows, 1):
            turns = int(row.get("turns") or 0)
            right = self.gray(f"{turns} turn{'s' if turns != 1 else ''} · {rel_time(row.get('updated_at'))}")
            mark = self.blue("●") if row["id"] == current else " "
            room = max(10, self.width - 2 - 5 - visible_len(right) - 2)
            left = mark + self.gray(f"{index:>2}") + "  " + self.strong(ellipsize(row.get("title") or "Untitled chat", room))
            self.out(self.row(left, right))
            if row.get("workspace"):
                self.out("      " + self.gray(shorten_left(row["workspace"], self.width - 8)))
        self.out()
        if hints:
            self.out("  " + "   ".join(self.strong(cmd) + " " + self.gray(text) for cmd, text in hints))
            self.out()

    def recap(self, title: str, messages: list[dict], when: str = "") -> None:
        """Replay a restored chat: every prompt and every agent reply, in order."""
        turns = sum(1 for m in messages if m.get("role") == "user")
        bits = [f"{turns} turn{'s' if turns != 1 else ''}"]
        if when:
            bits.append(when)
        right = self.gray(" · ".join(bits))
        room = max(10, self.width - 2 - 10 - visible_len(right) - 2)
        self.out()
        self.out(self.row(self.blue("↺ RESUMED") + " " + self.strong(ellipsize(title, room)), right))
        tools = 0
        replied = True

        def close_turn() -> None:
            if not replied:
                self.out("    " + self.gray("(no reply saved)"))

        for message in messages:
            role = message.get("role")
            if role == "user":
                close_turn()
                lines = self._lines(message.get("content") or "")
                self.out()
                self.out(self.gray("YOU") + " " + self.blue("›") + " " + lines[0])
                for line in lines[1:]:
                    self.out("      " + line)
                tools = 0
                replied = False
            elif role == "assistant":
                tools += len(message.get("tool_calls") or [])
                text = str(message.get("content") or "")
                if text.strip():
                    if tools:
                        self.out("    " + self.gray(f"· {tools} tool call{'s' if tools != 1 else ''}"))
                        tools = 0
                    self.note("AGENT", text, self.strong, limit=None)
                    replied = True
        close_turn()

    def done(self, summary: str, seconds: float, steps: int, tokens: int,
             rate: float = 0.0, load: float = 0.0, gap: bool = True) -> None:
        bits = [fmt_time(seconds), f"{steps} step{'s' if steps != 1 else ''}"]
        if tokens:
            bits.append(f"{tokens:,} tokens")
        if rate > 0:
            bits.append(f"{rate:.1f} tok/s")
        if load >= 0.1:
            bits.append(f"load {fmt_time(load)}")
        if gap:
            self.out()
        self.out("  " + self.gray("─" * max(20, min(self.width - 4, 56))))
        self.out("  " + self.green("✓ DONE") + "    " + self.strong(" · ".join(bits)))
        lines = self._lines(summary)
        if summary.strip():
            for line in lines[:12]:
                self.out("    " + self.gray(line))
            if len(lines) > 12:
                self.out("    " + self.gray("…"))

# --------------------------------------------------------------------------
# Model clients
# --------------------------------------------------------------------------
def to_ollama_messages(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            out.append({
                "role": "assistant",
                "content": message.get("content") or "",
                "tool_calls": [{"function": {"name": call.get("name") or "",
                                             "arguments": call.get("arguments") or {}}}
                               for call in message["tool_calls"]],
            })
        elif role == "tool":
            out.append({"role": "tool", "tool_name": message.get("name") or "unknown",
                        "content": message.get("content") or ""})
        else:
            out.append({"role": role, "content": message.get("content") or ""})
    return out


def to_openai_messages(messages: list[dict]) -> list[dict]:
    out = []
    for message in messages:
        role = message.get("role")
        if role == "assistant" and message.get("tool_calls"):
            calls = []
            for call in message["tool_calls"]:
                arguments = call.get("arguments") or {}
                text = arguments if isinstance(arguments, str) else json.dumps(arguments, ensure_ascii=False)
                calls.append({"id": call.get("id") or "call_0", "type": "function",
                              "function": {"name": call.get("name") or "", "arguments": text}})
            out.append({"role": "assistant", "content": message.get("content") or "", "tool_calls": calls})
        elif role == "tool":
            out.append({"role": "tool", "tool_call_id": message.get("tool_call_id") or "call_0",
                        "content": message.get("content") or ""})
        else:
            out.append({"role": role, "content": message.get("content") or ""})
    return out


def native_base(api: str) -> str:
    base = api.rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


class OllamaClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def chat(self, messages: list[dict], deadline: float = 0.0,
             tools: list[dict] | None = None) -> dict:
        cfg = self.cfg
        options = {
            "temperature": cfg.temperature,
            "num_ctx": cfg.ctx,
            "num_predict": cfg.max_predict,
            "num_batch": NUM_BATCH,
        }
        if cfg.threads:
            options["num_thread"] = cfg.threads
        payload = {
            "model": cfg.model,
            "messages": to_ollama_messages(messages),
            "tools": tools or TOOL_SCHEMAS,
            "stream": True,
            "think": False,
            "keep_alive": KEEP_ALIVE,
            "options": options,
        }
        request = urllib.request.Request(
            native_base(cfg.api) + "/api/chat",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        state = {"content": "", "thinking": "", "tool_calls": [], "seen": set(),
                 "done": False, "done_reason": "", "eval_count": 0, "prompt_eval_count": 0,
                 "eval_duration": 0.0, "load_duration": 0.0}
        try:
            with urllib.request.urlopen(request, timeout=MODEL_TIMEOUT) as response:
                for raw in response:
                    if deadline and time.perf_counter() > deadline:
                        raise TaskTimeout()
                    line = raw.strip()
                    if not line:
                        continue
                    merge_ollama_event(state, json.loads(line))
                    if state["done"]:
                        break
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            if exc.code == 404:
                raise RuntimeError(
                    f"Ollama does not have model {cfg.model!r}. Pull it first: ollama pull {cfg.model}"
                ) from exc
            raise RuntimeError(f"Ollama HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(
                f"cannot reach Ollama at {native_base(cfg.api)} ({exc.reason}). Start it with: ollama serve"
            ) from exc

        calls = [{"id": f"call_{uuid.uuid4().hex[:8]}", "name": call["name"],
                  "arguments": call["arguments"]} for call in state["tool_calls"]]
        return {
            "content": state["content"],
            "thinking": state["thinking"],
            "tool_calls": calls,
            "completion_tokens": state["eval_count"],
            "prompt_tokens": state["prompt_eval_count"],
            "eval_seconds": state["eval_duration"] / 1e9,
            "load_seconds": state["load_duration"] / 1e9,
            "done_reason": state["done_reason"],
        }


class OpenAIClient:
    def __init__(self, cfg):
        self.cfg = cfg

    def chat(self, messages: list[dict], deadline: float = 0.0,
             tools: list[dict] | None = None) -> dict:
        cfg = self.cfg
        base = cfg.api.rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        payload = {
            "model": cfg.model,
            "messages": to_openai_messages(messages),
            "tools": tools or TOOL_SCHEMAS,
            "tool_choice": "auto",
            "temperature": cfg.temperature,
            "max_tokens": cfg.max_predict,
            "stream": False,
        }
        headers = {"Content-Type": "application/json"}
        if cfg.key:
            headers["Authorization"] = f"Bearer {cfg.key}"
        request = urllib.request.Request(
            base + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=MODEL_TIMEOUT) as response:
                data = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:500]
            if exc.code == 401:
                raise RuntimeError(f"API rejected the key (401): {body}") from exc
            if exc.code == 404:
                raise RuntimeError(f"model or endpoint not found (404): {body}") from exc
            raise RuntimeError(f"API HTTP {exc.code}: {body}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"cannot reach API at {base} ({exc.reason})") from exc

        choices = data.get("choices") or []
        if not choices:
            raise RuntimeError("API returned no choices")
        message = choices[0].get("message") or {}
        calls = []
        for call in message.get("tool_calls") or []:
            function = call.get("function") or {}
            raw_args = function.get("arguments")
            try:
                arguments = parse_arguments(raw_args)
            except ValueError:
                arguments = raw_args
            calls.append({"id": call.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                          "name": function.get("name") or "", "arguments": arguments})
        usage = data.get("usage") or {}
        return {
            "content": message.get("content") or "",
            "thinking": message.get("reasoning_content") or "",
            "tool_calls": calls,
            "completion_tokens": int(usage.get("completion_tokens") or 0),
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "eval_seconds": 0.0,
            "load_seconds": 0.0,
            "done_reason": choices[0].get("finish_reason") or "",
        }


def make_client(cfg):
    return OllamaClient(cfg) if cfg.backend == "ollama" else OpenAIClient(cfg)

# --------------------------------------------------------------------------
# Harness
# --------------------------------------------------------------------------
def drop_incomplete_tail(messages: list[dict]) -> list[dict]:
    """A resumed log may end mid tool-call; drop that partial group."""
    while messages and messages[-1].get("role") == "tool":
        messages.pop()
    if messages and messages[-1].get("role") == "assistant" and messages[-1].get("tool_calls"):
        messages.pop()
    return messages


class Harness:
    def __init__(self, cfg, ui: UI):
        self.cfg = cfg
        self.ui = ui
        self.client = make_client(cfg)
        self.messages: list[dict] = []
        self.todo: list[dict] = []
        self.repeat_key: str | None = None
        self.repeat_count = 0
        self.session_id: int | None = None   # created lazily on the first saved message
        self._listing: list[int] = []        # chat ids behind the last /history numbering
        self._ps_shown = False
        self._db_warned = False
        self.web = False                     # true only inside a /search turn
        self.web_queries: list[str] = []     # queries already searched this turn
        self.tool_budget: dict[str, int] = {}  # calls left per tool this turn
        self.stalls = 0                      # consecutive steps without progress
        self.system_prompt = build_system_prompt(cfg)
        self.base_prompt = self.system_prompt
        self.web_prompt = build_system_prompt(cfg, web=True)
        # ~2.8 chars/token measured on code and JSON; keep room for the answer too.
        reserve = min(cfg.max_predict, 1024)
        self.history_budget = max(1500, int((cfg.ctx - reserve) * 2.8)
                                  - len(json.dumps(TOOL_SCHEMAS))
                                  - len(json.dumps(WEB_SEARCH_SCHEMA)))
        self.tool_chars = min(MAX_TOOL_CHARS, max(1500, int(cfg.ctx * 0.75)))
        try:
            self.store = HistoryStore(Path(cfg.session_dir))
        except (sqlite3.Error, OSError) as exc:
            self.store = HistoryStore(None)
            ui.warn(f"history database unavailable ({exc}); this chat will not be saved")
        self._refresh_system()
        self._open_session(cfg.resume)

    # -- sessions ----------------------------------------------------------
    def _refresh_system(self, exclude: int | None = None) -> None:
        """Rebuild the system prompt with a digest of earlier chats (cross-chat memory)."""
        chars = max(600, int(self.cfg.ctx * 2.8 * 0.15))
        try:
            recall = self.store.recall_text(chars, exclude)
        except Exception:
            recall = ""
        self.system_prompt = self.base_prompt + ("\n" + recall if recall else "")
        self.messages = [{"role": "system", "content": self.system_prompt}]

    def _open_session(self, resume) -> None:
        """Handle --resume: latest chat, a chat number from --history, or a legacy .jsonl path."""
        if not resume:
            return
        text = str(resume)
        sid = None
        if text == "latest":
            rows = self.store.list_sessions(50)
            for row in rows:
                if self._load_session(row["id"]):
                    return
            if rows:
                self.ui.warn("no chat with messages to resume; starting a new chat")
            return
        if text.lower().endswith(".jsonl"):
            path = Path(text).expanduser()
            if path.is_file():
                sid = self.store.import_file(path)
            else:
                self.ui.warn(f"resume target not found: {path}; starting a new chat")
                return
        elif text.isdigit():
            rows = self.store.list_sessions(1000)
            number = int(text)
            if not 1 <= number <= len(rows):
                self.ui.warn(f"no chat #{number} (run --history to list chats); starting a new chat")
                return
            sid = rows[number - 1]["id"]
        else:
            self.ui.warn(f"unknown --resume target: {text}; starting a new chat")
            return
        if sid is None or not self._load_session(sid):
            self.ui.warn(f"no usable messages in {text}; starting a new chat")

    def _load_session(self, sid: int) -> bool:
        """Make chat `sid` the current conversation. False if it has nothing usable."""
        ids, loaded = self.store.load_messages(sid)
        kept = drop_incomplete_tail(list(loaded))
        if not kept:
            return False
        if len(kept) < len(loaded):
            # Remove the interrupted tool-call tail so later turns don't append after it.
            self.store.delete_messages(ids[len(kept):])
        self.session_id = sid
        self._refresh_system(exclude=sid)
        self.messages += [m for m in kept if m.get("role") != "system"]
        self.todo = []
        self.repeat_key = None
        self.repeat_count = 0
        self.log("resumed", messages=len(kept))
        info = self.store.get_session(sid) or {}
        self.ui.recap(info.get("title") or "Untitled chat", kept, rel_time(info.get("updated_at")))
        workspace = info.get("workspace")
        if workspace and workspace != str(self.cfg.workspace):
            self.ui.warn(f"chat started in {shorten_left(workspace, 44)}; "
                         f"current workspace is {shorten_left(str(self.cfg.workspace), 44)}")
        return True

    def _ensure_session(self) -> int | None:
        if self.session_id is None:
            self.session_id = self.store.create_session(self.cfg.model, str(self.cfg.workspace))
            if self.session_id is not None:
                self.store.add_event(self.session_id, "start", {
                    "model": self.cfg.model, "api": self.cfg.api, "backend": self.cfg.backend,
                    "workspace": str(self.cfg.workspace), "threads": self.cfg.threads,
                    "ctx": self.cfg.ctx})
        return self.session_id

    def _check_store(self) -> None:
        if self.store.error and not self._db_warned:
            self._db_warned = True
            self.ui.warn(f"could not save chat history: {self.store.error}")

    def log(self, kind: str, **data) -> None:
        if self.session_id is None:
            return
        self.store.add_event(self.session_id, kind, data)
        self._check_store()

    def append(self, message: dict) -> None:
        self.messages.append(message)
        sid = self._ensure_session()
        if sid is not None:
            self.store.add_message(sid, message)
        self._check_store()

    def close(self) -> None:
        self.log("end")
        self.store.close()
        if self.cfg.backend == "ollama":
            try:
                request = urllib.request.Request(
                    native_base(self.cfg.api) + "/api/generate",
                    data=json.dumps({"model": self.cfg.model, "keep_alive": 0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                urllib.request.urlopen(request, timeout=3).read()
            except Exception:
                pass

    def new_session(self) -> None:
        self.session_id = None
        self._refresh_system()
        self.todo = []
        self.repeat_key = None
        self.repeat_count = 0
        self.ui.meta("new chat started · /history lists earlier chats")

    # -- history commands --------------------------------------------------
    def cmd_history(self, arg: str = "") -> None:
        arg = arg.strip().lower()
        limit = 15
        if arg == "all":
            limit = 1000
        elif arg.isdigit() and int(arg) > 0:
            limit = int(arg)
        rows = self.store.list_sessions(limit)
        self._listing = [row["id"] for row in rows]
        self.ui.history(rows, self.session_id)

    def _pick(self, arg: str) -> int | None:
        arg = arg.strip().lstrip("#")
        if not arg.isdigit():
            self.ui.warn("give a chat number from /history, e.g. 2")
            return None
        ids = self._listing or [row["id"] for row in self.store.list_sessions(15)]
        number = int(arg)
        if not 1 <= number <= len(ids):
            self.ui.warn(f"no chat #{number}; run /history to see the list")
            return None
        return ids[number - 1]

    def cmd_resume(self, arg: str = "") -> None:
        arg = arg.strip()
        if not arg:
            self.cmd_history("")
            if not self._listing:
                return
            try:
                arg = input("  Open chat # (Enter cancels) › ").strip()
            except (EOFError, KeyboardInterrupt):
                self.ui.out()
                return
            if not arg:
                return
        sid = self._pick(arg)
        if sid is None:
            return
        if sid == self.session_id:
            self.ui.meta("already in that chat")
            return
        if not self._load_session(sid):
            self.ui.warn("that chat has no usable messages")

    def cmd_delete(self, arg: str = "") -> None:
        sid = self._pick(arg)
        if sid is None:
            return
        info = self.store.get_session(sid)
        if not info:
            self._listing = []
            self.ui.warn("that chat no longer exists; run /history")
            return
        title = ellipsize(info.get("title") or "Untitled chat", 40)
        try:
            answer = input("  " + self.ui.amber(f'Delete "{title}"?') + " [y/N] › ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            self.ui.out()
            return
        if answer not in {"y", "yes"}:
            self.ui.meta("kept")
            return
        self.store.delete_session(sid)
        self._listing = []
        if sid == self.session_id:
            self.new_session()
        else:
            self.ui.meta("deleted")

    def cmd_rename(self, arg: str = "") -> None:
        title = one_line(arg)
        if not title:
            self.ui.warn("usage: /rename NEW TITLE")
        elif self.session_id is None:
            self.ui.warn("nothing to rename yet; send a request first")
        else:
            self.store.rename_session(self.session_id, ellipsize(title, TITLE_MAX))
            self.ui.meta("renamed")

    HISTORY_INTENT = re.compile(
        r"\b(remember|recall|previous|earlier|last time|last (?:chat|prompt|question|week)|"
        r"yesterday|ask(?:ed)?|told me|i said|history|talked|discussed|did i (?:ask|say|tell))\b", re.I)

    def history_note(self, task: str) -> str:
        """If the user is asking about the past, fetch it from saved chats (small models won't dig)."""
        if not self.HISTORY_INTENT.search(task):
            return ""
        try:
            report = self.store.history_report(task, exclude=self.session_id, max_chars=1600)
        except Exception:
            return ""
        return ("[Retrieved automatically from the user's saved chat history. Answer the question "
                "from this; do not say you lack access to earlier chats.]\n" + report)

    def refresh_ps(self) -> None:
        if self.cfg.backend != "ollama" or self._ps_shown:
            return
        self._ps_shown = True
        try:
            with urllib.request.urlopen(native_base(self.cfg.api) + "/api/ps", timeout=5) as response:
                data = json.loads(response.read().decode("utf-8"))
        except Exception:
            return
        model = None
        for item in data.get("models") or []:
            name = item.get("name") or item.get("model") or ""
            if name == self.cfg.model or name.startswith(self.cfg.model + ":"):
                model = item
                break
        if not model:
            return
        size = int(model.get("size") or 0)
        vram = int(model.get("size_vram") or 0)
        threads = f"{self.cfg.threads} threads" if self.cfg.threads else "auto threads"
        if size:
            pct = round(100 * vram / size)
            self.ui.meta(f"GPU {pct}% · CPU {100 - pct}% · {threads} · ctx {self.cfg.ctx}")
            if pct < 100:
                self.ui.warn("CPU fallback is active; expect heat. Lower --threads or use a smaller model.")
        else:
            self.ui.meta(f"{threads} · ctx {self.cfg.ctx}")

    def tools(self) -> list[dict]:
        """What the model is allowed to see this turn."""
        if not self.web:
            return TOOL_SCHEMAS
        if len(self.web_queries) >= WEB_MAX_CALLS:
            # It already searched twice: take the tool away so it has to answer.
            return TOOL_SCHEMAS
        return TOOL_SCHEMAS + [WEB_SEARCH_SCHEMA]

    def run_search(self, query: str = "") -> None:
        """/search: fetch results first, then answer from them. No results, no turn."""
        query = str(query or "").strip().strip('"').strip("'").strip()
        if not query:
            self.ui.warn("usage: /search WHAT TO LOOK UP")
            return
        self.ui.meta("web · DuckDuckGo · searching…")
        try:
            results = web_search(query, SEARCH_RESULTS)
        except SearchError as exc:
            self.ui.error(f"search failed: {exc}")
            self.ui.warn("nothing was sent to the model; run /search again")
            return
        self.log("search", query=query, results=len(results))
        self.ui.meta(f"web · {len(results)} results · answering from them")
        self.run_turn(query, note=search_block(query, results, self.tool_chars), web=True)

    def run_turn(self, task: str, note: str = "", web: bool = False) -> None:
        self.web = web
        # Swapped here rather than restored later: the next turn sets index 0 again,
        # and system messages are never appended to the saved history.
        self.messages[0] = {"role": "system",
                            "content": self.web_prompt if web else self.system_prompt}
        if not web and TIME_ONLY_Q.match(task):
            reply = f"It is {datetime.now().strftime('%A, %d %B %Y, %H:%M')}."
            self.append({"role": "user", "content": task})
            self.append({"role": "assistant", "content": reply})
            self.log("clock", task=task)
            self.ui.done(reply, 0.0, 0, 0)
            return
        if not web:
            meta = meta_reply(task)
            if meta:
                self.append({"role": "user", "content": task})
                self.append({"role": "assistant", "content": meta})
                self.log("meta", task=task)
                self.ui.done(meta, 0.0, 0, 0)
                return
        if not web and not is_local_request(task) and not CHAT_INTENT.search(task):
            # Deterministic gate: general knowledge never reaches the model.
            self.append({"role": "user", "content": task})
            self.append({"role": "assistant", "content": LOCAL_ONLY_REPLY})
            self.log("refused", task=task)
            self.ui.done(LOCAL_ONLY_REPLY, 0.0, 0, 0)
            self.ui.warn("this agent answers about code, files, this computer, and the date "
                         "· /search WHAT TO LOOK UP uses the web")
            return
        if not note and not web:
            note = self.history_note(task)      # looked up before this prompt is saved
        if not web and SYSTEM_Q.search(task):
            note += ("\n" if note else "") + system_note(self.cfg)
        user_message = {"role": "user", "content": task}
        self.append(user_message)
        if note:                                # shown to the model only; not saved to history
            self.messages[-1] = {"role": "user", "content": task + "\n" + note}
        trim_history(self.messages, self.history_budget)
        self.todo = []
        self.repeat_key = None
        self.repeat_count = 0
        self.web_queries = []
        self.tool_budget = dict(TOOL_TURN_BUDGETS)
        self.stalls = 0
        started = time.perf_counter()
        deadline = started + self.cfg.max_minutes * 60 if self.cfg.max_minutes else 0.0
        self.log("task", task=task)
        steps = 0
        tokens = 0
        prompt_tokens = 0
        eval_seconds = 0.0
        load_seconds = 0.0
        empties = 0

        try:
            for step in range(1, self.cfg.max_steps + 1):
                if deadline and time.perf_counter() > deadline:
                    self.ui.stop(f"time limit ({self.cfg.max_minutes} min) reached")
                    self.log("timeout")
                    return
                self.ui.out()
                try:
                    with Spinner(self.ui, self.ui.step_prefix(step)) as spin:
                        result = self.client.chat(self.messages, deadline, self.tools())
                except TaskTimeout:
                    self.ui.stop(f"time limit ({self.cfg.max_minutes} min) reached")
                    self.log("timeout")
                    return
                except RuntimeError as exc:
                    self.ui.error(str(exc))
                    self.log("error", error=str(exc))
                    return
                except KeyboardInterrupt:
                    self.ui.aborted()
                    self.log("aborted")
                    return

                steps = step
                content = result.get("content") or ""
                thinking = result.get("thinking") or ""
                calls = result.get("tool_calls") or []
                generated = int(result.get("completion_tokens") or 0)
                tokens += generated
                prompt_tokens += int(result.get("prompt_tokens") or 0)
                step_eval = float(result.get("eval_seconds") or 0)
                eval_seconds += step_eval
                if result.get("load_seconds") and not load_seconds:
                    load_seconds = float(result["load_seconds"])
                rate = generated / step_eval if step_eval > 0.05 and generated >= 2 else 0.0
                if self.cfg.backend == "ollama":
                    self.refresh_ps()

                if not calls:
                    self.ui.step(step, spin.elapsed, generated, rate)
                    if not content.strip():
                        used = int(result.get("prompt_tokens") or 0)
                        reason = result.get("done_reason") or "?"
                        if empties == 0:
                            self.ui.warn(f"no answer (prompt {used}/{self.cfg.ctx} tokens, "
                                         f"done {reason}); trimming history and retrying")
                            self.log("empty_reply", step=step, prompt_tokens=used,
                                     done_reason=reason)
                            empties = 1
                            trim_history(self.messages, max(1500, self.history_budget // 2))
                            continue
                        self.ui.error("model returned an empty reply twice; stopping. "
                                      "Raise --ctx (e.g. 8192) or lower --max-predict.")
                        self.log("empty_reply_failed", step=step, prompt_tokens=used,
                                 done_reason=reason)
                        return
                    self.append({"role": "assistant", "content": content})
                    if thinking:
                        self.ui.thought(thinking)
                    avg_rate = tokens / eval_seconds if eval_seconds > 0.05 and tokens >= 2 else 0.0
                    self.ui.done(content, time.perf_counter() - started,
                                 step, tokens, avg_rate, load_seconds)
                    self.log("done", content=content)
                    return

                self.ui.step(step, spin.elapsed, generated, rate)
                if thinking:
                    self.ui.thought(thinking)
                if content:
                    self.ui.say(content)
                self.append({"role": "assistant", "content": content, "tool_calls": calls})
                self.log("assistant", step=step, content=content, thinking=thinking, tool_calls=calls)

                for index, call in enumerate(calls):
                    name = call.get("name") or ""
                    try:
                        args = parse_arguments(call.get("arguments"))
                    except ValueError as exc:
                        observation = f"ERROR: bad tool arguments: {exc}"
                        self.ui.tool(name or "unknown", "(bad arguments)")
                        self.ui.result(observation, error=True)
                        self.append({"role": "tool", "tool_call_id": call.get("id"),
                                     "name": name or "unknown", "content": observation})
                        self.log("tool", name=name or "unknown", args={}, observation=observation)
                        continue

                    normalize_path_args(self, name, args)

                    key = name + "|" + json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
                    if key == self.repeat_key:
                        self.repeat_count += 1
                    else:
                        self.repeat_key, self.repeat_count = key, 1

                    summary = args_summary(name, args)
                    seconds = 0.0
                    budget = self.tool_budget.get(name)
                    if budget is not None and budget <= 0:
                        observation = (f"ERROR: {name} has no calls left for this request "
                                       f"(limit {TOOL_TURN_BUDGETS[name]}). Work with what you have "
                                       "or answer now.")
                    elif self.repeat_count >= 3:
                        observation = (f"ERROR: {name} was already called with these exact arguments "
                                       f"{self.repeat_count} times. Use a different approach.")
                    else:
                        try:
                            with Spinner(self.ui, self.ui.tool_prefix(name, summary), "RUNNING") as tool_spin:
                                observation = execute_tool(self, name, args)
                            seconds = tool_spin.elapsed
                            if budget is not None:
                                self.tool_budget[name] = budget - 1
                        except KeyboardInterrupt:
                            for rest in calls[index:]:
                                self.append({"role": "tool", "tool_call_id": rest.get("id"),
                                             "name": rest.get("name") or "unknown",
                                             "content": "ERROR: aborted by user"})
                            self.ui.aborted()
                            self.log("aborted")
                            return

                    self.ui.tool(name, summary, seconds)
                    self.log("tool", name=name, args=args, observation=observation,
                             seconds=round(seconds, 2))
                    self.append({"role": "tool", "tool_call_id": call.get("id"),
                                 "name": name, "content": observation})

                    if observation.startswith("ERROR:"):
                        self.ui.result(observation, error=True)
                    elif name == "update_todo":
                        self.ui.todo(self.todo)
                    elif name == "edit_file":
                        self.ui.diff(args)
                    else:
                        self.ui.result(observation)

                # Stall check: a step counts as progress only when every call
                # came back clean. Repeated failures are the loop signature.
                failed = any(str(m.get("content") or "").startswith("ERROR:")
                             for m in self.messages if m.get("role") == "tool"
                             and m.get("tool_call_id") in {c.get("id") for c in calls})
                self.stalls = self.stalls + 1 if failed else 0
                if self.stalls >= 3:
                    self.messages[-1]["content"] = str(self.messages[-1].get("content") or "") + (
                        "\n[harness: nothing has worked for 3 steps. Change your approach, "
                        "or answer with what you have.]")
                if self.stalls >= 5:
                    self.ui.stop(f"no progress in {self.stalls} steps; stopping to avoid a loop")
                    self.log("stalled", steps=self.stalls)
                    self.append({"role": "assistant",
                                 "content": "Stopped: the last steps made no progress."})
                    return

                trim_history(self.messages, self.history_budget)

            self.ui.stop(f"max steps ({self.cfg.max_steps}) reached")
            self.log("max_steps")
        except KeyboardInterrupt:
            self.ui.aborted()
            self.log("aborted")

# --------------------------------------------------------------------------
# Self-check (no model required)
# --------------------------------------------------------------------------
def self_check() -> None:
    root = Path.home().resolve()
    clipped = clip("a" * 5000 + "b" * 5000, 1000)
    assert clipped.startswith("a") and clipped.endswith("b") and len(clipped) <= 1200
    assert resolve_path(root, "Documents") == (root / "Documents").resolve()
    assert resolve_path(root, "C:/Windows") == Path("C:/Windows").resolve()
    desktop = desktop_path()
    stale_desktop = Path.home() / "Desktop"
    if desktop and desktop != stale_desktop:
        assert resolve_path(root, stale_desktop / "x.txt") == (desktop / "x.txt").resolve()
        assert remap_desktop_text(f'dir "{stale_desktop}"') == f'dir "{desktop}"'
    try:
        resolve_path(root, "")
    except ToolError:
        pass
    else:
        raise AssertionError("empty path accepted")

    assert parse_arguments({"x": 1}) == {"x": 1}
    assert parse_arguments('{"x": 1}') == {"x": 1}
    try:
        parse_arguments("[1]")
    except ValueError:
        pass
    else:
        raise AssertionError("non-object arguments accepted")

    messages = [{"role": "system", "content": "s"},
                {"role": "user", "content": "a"},
                {"role": "assistant", "content": "", "tool_calls": [{"id": "c", "name": "shell", "arguments": {}}]},
                {"role": "tool", "tool_call_id": "c", "name": "shell", "content": "ok"},
                {"role": "assistant", "content": "done"},
                {"role": "user", "content": "b"},
                {"role": "assistant", "content": "done2"}]
    trim_history(messages, 1)
    assert messages[0]["role"] == "system"
    assert messages[-1]["role"] == "assistant"
    assert any(m.get("digest") and "User asked: a" in m["content"] for m in messages), "digest missing"
    assert [m.get("role") for m in messages if not m.get("digest")].count("user") == 1

    schema_names = {tool["function"]["name"] for tool in TOOL_SCHEMAS}
    assert schema_names == set(TOOL_FUNCS), f"schema/function mismatch: {schema_names ^ set(TOOL_FUNCS)}"
    assert "web_search" not in schema_names, "the web tool leaked into the default toolset"
    assert set(WEB_TOOL_FUNCS) == {WEB_SEARCH_SCHEMA["function"]["name"]}

    prompts = argparse.Namespace(workspace=root, model="m")
    code_prompt = build_system_prompt(prompts)
    web_prompt = build_system_prompt(prompts, web=True)
    assert "ANSWERING QUESTIONS" in code_prompt and "WEB SEARCH TURN" not in code_prompt
    assert "WEB SEARCH TURN" in web_prompt and "ANSWERING QUESTIONS" not in web_prompt
    assert "web_search" not in code_prompt and "web_search" in web_prompt

    off = argparse.Namespace(todo=[])          # no .web: web tools must stay shut
    assert execute_tool(off, "web_search", {"query": "x"}).startswith("ERROR:")
    assert "search only exists inside /search" in execute_tool(off, "web_search", {"query": "x"})
    assert ddg_result_url("//duckduckgo.com/l/?uddg=https%3A%2F%2Fa.bc%2Fx") == "https://a.bc/x"
    assert ddg_result_url("https://plain.example/y") == "https://plain.example/y"
    block = search_block("q", [("Title", "https://e.x", "snippet")], 400)
    assert "'q'" in block and "https://e.x" in block and "DuckDuckGo" in block
    real_urlopen = urllib.request.urlopen

    class _Challenge:                     # what DuckDuckGo sends to a desktop UA
        status = 202

        def read(self):
            return b"<html><form id='challenge-form' action='/anomaly.js'></form></html>"

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    urllib.request.urlopen = lambda *a, **k: _Challenge()
    try:
        web_search("probe")
        raise AssertionError("a duckduckgo bot check was parsed as results")
    except SearchError as exc:
        assert "bot check" in str(exc), exc
    finally:
        urllib.request.urlopen = real_urlopen
    assert execute_tool(off, "write_file", {
        "path": "x.txt", "content": "Ingredients: flour\nPreheat the oven."}).startswith("ERROR:")
    assert CODE_HINT.search("ingredients = ['flour']") and not CODE_HINT.search("Preheat the oven")

    assert is_local_request("what is my cpu") and is_local_request("how much RAM do I have")
    assert is_local_request("what is the date")
    assert is_local_request("fix the failing test in buggy.py")
    assert is_local_request("make a folder called photos on the desktop")
    assert is_local_request("C:\\Users\\me\\app\\main.py is broken")
    assert is_local_request("hello") and is_local_request("thanks")
    assert is_local_request("what went wrong with the previous execution in case of a failure")
    assert not is_local_request("give me pasta recipe")
    assert not is_local_request("who won the 2010 world cup")
    assert not is_local_request("what is the capital of france")
    assert not is_local_request("create a file on desktop and in it give me a pizza recepy")
    assert not is_local_request("write a poem to notes.txt")
    assert not is_local_request("create a file explaining recursion")
    assert is_local_request("write a file explaining this error")     # local noun exempts explain
    assert is_local_request("create a user story file")               # not general prose
    assert is_local_request("build a recipe app")                     # code project, not a recipe
    assert TIME_ONLY_Q.match("what is the date") and TIME_ONLY_Q.match("what time is it")
    assert TIME_ONLY_Q.match("what's the day today") and TIME_ONLY_Q.match("today's date")
    assert not TIME_ONLY_Q.match("what time complexity is quicksort")
    assert meta_reply("hello") and meta_reply("thanks") and meta_reply("what can you do")
    assert not meta_reply("hello, fix the failing test")   # a real task still reaches the model

    fake = argparse.Namespace(todo=[])
    tool_update_todo(fake, {"items": [{"task": "x", "status": "doing"}]})
    assert fake.todo[0]["status"] == "doing"
    try:
        tool_update_todo(fake, {"items": [{"task": "x", "status": "wat"}]})
    except ToolError:
        pass
    else:
        raise AssertionError("invalid todo status accepted")

    internal = [{"role": "assistant", "content": "", "tool_calls": [
                    {"id": "c1", "name": "read_file", "arguments": {"path": "a.py"}}]},
                {"role": "tool", "tool_call_id": "c1", "name": "read_file", "content": "ok"}]
    openai_messages = to_openai_messages(internal)
    assert isinstance(openai_messages[0]["tool_calls"][0]["function"]["arguments"], str)
    assert openai_messages[1]["tool_call_id"] == "c1"
    ollama_messages = to_ollama_messages(internal)
    assert ollama_messages[0]["tool_calls"][0]["function"]["arguments"] == {"path": "a.py"}
    assert ollama_messages[1]["tool_name"] == "read_file"

    state = {"content": "", "thinking": "", "tool_calls": [], "seen": set(), "done": False,
             "done_reason": "", "eval_count": 0, "prompt_eval_count": 0,
             "eval_duration": 0.0, "load_duration": 0.0}
    merge_ollama_event(state, {"message": {"content": "hi"}})
    merge_ollama_event(state, {"message": {"tool_calls": [
        {"function": {"name": "shell", "arguments": {"command": "dir"}}}]}})
    merge_ollama_event(state, {"done": True, "done_reason": "stop", "eval_count": 5,
                               "prompt_eval_count": 7, "eval_duration": 1e9,
                               "load_duration": 2e9})
    assert state["content"] == "hi"
    assert len(state["tool_calls"]) == 1 and state["tool_calls"][0]["name"] == "shell"
    assert state["eval_count"] == 5 and state["prompt_eval_count"] == 7
    assert state["eval_duration"] == 1e9 and state["load_duration"] == 2e9
    assert state["done_reason"] == "stop"

    assert [m["role"] for m in drop_incomplete_tail(
        [{"role": "assistant", "content": "", "tool_calls": [{"id": "x"}]}])] == []

    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp)
        (workspace / "AGENTS.md").write_text("Use pytest.", encoding="utf-8")
        cfg = argparse.Namespace(workspace=workspace, model="test-model")
        prompt = build_system_prompt(cfg)
        assert "Use pytest." in prompt and str(workspace) in prompt
        desktop = desktop_path()
        if desktop:
            assert desktop.is_absolute() and f"Desktop: {desktop}" in prompt

    assert strip_ansi("\x1b[33mhi\x1b[0m") == "hi"
    assert visible_len("\x1b[33mhi\x1b[0m") == 2
    assert ellipsize("abcdef", 4) == "abc…"
    assert fmt_time(0.416) == "0.42s"
    assert fmt_time(8.44) == "8.4s"
    assert fmt_time(12.4) == "12s"
    assert fmt_time(75) == "1m 15s"
    assert fmt_tool("edit_file") == "EDIT"
    assert args_summary("edit_file", {"path": "notes.txt"}) == "notes.txt"

    plain = UI(color="never", stream=io.StringIO())
    assert not plain.color and plain.blue("x") == "x"
    assert plain.spinner_enabled is False
    forced = UI(color="always", stream=io.StringIO())
    assert forced.color and forced.blue("x").startswith("\x1b[")
    assert forced.spinner_enabled is False

    class FakeTTY(io.StringIO):
        def isatty(self) -> bool:
            return True

    tty_ui = UI(color="always", stream=FakeTTY())
    assert tty_ui.spinner_enabled
    with Spinner(tty_ui, tty_ui.step_prefix(1)) as spinner:
        time.sleep(0.15)
    frames = tty_ui.stream.getvalue()
    assert "\r" in frames and "THINKING" in frames
    assert spinner.elapsed >= 0.1
    settled = tty_ui.stream.getvalue()
    time.sleep(0.1)
    assert tty_ui.stream.getvalue() == settled, "spinner wrote after it stopped"

    with tempfile.TemporaryDirectory() as temp:
        sessions = Path(temp) / "sessions"
        store = HistoryStore(sessions)
        store.create_session("m", temp)                      # no messages: never listed
        full_id = store.create_session("m", temp)
        store.add_message(full_id, {"role": "user", "content": "hi\nsecond line"})
        store.add_message(full_id, {"role": "assistant", "content": "",
                                    "tool_calls": [{"id": "1", "name": "list_dir", "arguments": {}}]})
        listed = store.list_sessions(10)
        assert [row["id"] for row in listed] == [full_id] and listed[0]["title"] == "hi"
        assert listed[0]["turns"] == 1
        store.close()

        cfg = argparse.Namespace(session_dir=str(sessions), resume="latest", workspace=Path(temp),
                                 model="m", api="http://127.0.0.1:1", backend="openai",
                                 threads=0, ctx=4096, max_minutes=1, max_steps=1,
                                 max_predict=16, temperature=0.2, key="")
        ui_out = UI(color="never", stream=io.StringIO())
        resumed = Harness(cfg, ui_out)
        assert resumed.session_id == full_id, f"resume picked {resumed.session_id}"
        assert [m["role"] for m in resumed.messages] == ["system", "user"]
        assert len(resumed.store.load_messages(full_id)[1]) == 1, "interrupted tail should be removed"
        resumed.append({"role": "assistant", "content": "ok"})
        assert len(resumed.store.load_messages(full_id)[1]) == 2

        # /new leaves the old chat saved; /history + /resume N brings it back.
        resumed.new_session()
        assert resumed.session_id is None and len(resumed.messages) == 1
        assert [row["id"] for row in resumed.store.list_sessions(10)] == [full_id]
        resumed.cmd_history("")
        assert "RECENT CHATS" in ui_out.stream.getvalue() and "hi" in ui_out.stream.getvalue()
        resumed.cmd_resume("1")
        assert resumed.session_id == full_id
        assert [m["role"] for m in resumed.messages] == ["system", "user", "assistant"]
        replay = ui_out.stream.getvalue()
        assert "second line" in replay and "│ ok" in replay, "resume should replay prompts and replies"
        resumed.cmd_rename("Renamed chat")
        assert resumed.store.get_session(full_id)["title"] == "Renamed chat"
        resumed.store.delete_session(full_id)
        assert resumed.store.load_messages(full_id) == ([], []), "messages should cascade-delete"
        assert resumed.store.list_sessions(10) == []
        resumed.close()

    with tempfile.TemporaryDirectory() as temp:
        sessions = Path(temp) / "sessions"
        sessions.mkdir()
        legacy = sessions / "2026-11-14T15-51-03.jsonl"
        legacy.write_text(
            json.dumps({"ts": "2026-11-14T15:51:03", "kind": "start", "model": "m", "workspace": "W"}) + "\n"
            + json.dumps({"ts": "2026-11-14T15:51:49", "kind": "message",
                          "message": {"role": "user", "content": "old request"}}) + "\n"
            + json.dumps({"ts": "2026-11-14T15:52:00", "kind": "done", "content": "x"}) + "\n",
            encoding="utf-8")
        (sessions / "empty.jsonl").write_text(json.dumps({"kind": "start"}) + "\n", encoding="utf-8")
        store = HistoryStore(sessions)
        listed = store.list_sessions(10)
        assert len(listed) == 1 and listed[0]["title"] == "old request" and listed[0]["workspace"] == "W"
        store.close()
        store = HistoryStore(sessions)  # reopening must not import twice
        assert len(store.list_sessions(10)) == 1
        store.close()

    with tempfile.TemporaryDirectory() as temp:
        sessions = Path(temp) / "sessions"
        sessions.mkdir()
        cfg = argparse.Namespace(session_dir=str(sessions), resume=None, workspace=Path(temp),
                                 model="m", api="http://127.0.0.1:1", backend="openai",
                                 threads=0, ctx=4096, max_minutes=1, max_steps=3,
                                 max_predict=1024, temperature=0.2, key="")
        harness = Harness(cfg, UI(color="never", stream=io.StringIO()))

        class FakeClient:
            def __init__(self):
                self.calls = 0
                self.seen_tools = []

            def chat(self, messages, deadline=0.0, tools=None):
                self.calls += 1
                self.seen_tools.append([t["function"]["name"] for t in tools or []])
                if self.calls == 1:
                    return {"content": "", "thinking": "", "tool_calls": [],
                            "completion_tokens": 1, "prompt_tokens": 4000,
                            "eval_seconds": 0.0, "load_seconds": 0.0,
                            "done_reason": "length"}
                return {"content": "ok", "thinking": "", "tool_calls": [],
                        "completion_tokens": 1, "prompt_tokens": 100,
                        "eval_seconds": 0.0, "load_seconds": 0.0,
                        "done_reason": "stop"}

        harness.client = FakeClient()
        harness.run_turn("create the file")
        assert harness.client.calls == 2, harness.client.calls
        assert harness.messages[-1] == {"role": "assistant", "content": "ok"}
        assert all("web_search" not in names for names in harness.client.seen_tools), \
            "a normal turn was offered web_search"
        assert "ANSWERING QUESTIONS" in harness.messages[0]["content"]

        calls = harness.client.calls
        harness.run_turn("give me pasta recipe")
        assert harness.client.calls == calls, "a general question reached the model"
        assert harness.messages[-1] == {"role": "assistant", "content": LOCAL_ONLY_REPLY}
        assert harness.web is False
        harness.close()

    print("self-check OK")

# --------------------------------------------------------------------------
# Doctor
# --------------------------------------------------------------------------
def doctor(cfg, ui: UI) -> int:
    if cfg.backend != "ollama":
        ui.out()
        ui.out("  " + ui.spec("BACKEND", cfg.backend))
        ui.out("  " + ui.spec("MODEL", cfg.model))
        ui.out("  " + ui.spec("API", cfg.api))
        ui.out("  " + ui.gray("remote backend: no local inference, nothing to measure"))
        ui.out()
        return 0

    options = {"num_predict": 16, "num_ctx": cfg.ctx, "temperature": 0, "num_batch": NUM_BATCH}
    if cfg.threads:
        options["num_thread"] = cfg.threads
    payload = {"model": cfg.model, "prompt": "Count from 1 to 16, separated by spaces.",
               "stream": False, "keep_alive": KEEP_ALIVE, "options": options}
    request = urllib.request.Request(
        native_base(cfg.api) + "/api/generate",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=MODEL_TIMEOUT) as response:
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:400]
        if exc.code == 404:
            ui.error(f"Ollama does not have model {cfg.model!r}. Pull it first: ollama pull {cfg.model}")
        else:
            ui.error(f"Ollama HTTP {exc.code}: {body}")
        return 1
    except urllib.error.URLError as exc:
        ui.error(f"cannot reach Ollama at {native_base(cfg.api)} ({exc.reason})")
        return 1

    load = float(data.get("load_duration") or 0) / 1e9
    eval_count = int(data.get("eval_count") or 0)
    eval_seconds = float(data.get("eval_duration") or 0) / 1e9
    rate = eval_count / eval_seconds if eval_seconds > 0 else 0.0

    ui.out()
    ui.out("  " + ui.spec("BACKEND", "ollama"))
    ui.out("  " + ui.spec("MODEL", cfg.model))
    ui.out("  " + ui.spec("LOAD", fmt_time(load) if load else "already loaded"))
    ui.out("  " + ui.spec("GEN", f"{rate:.1f} tok/s ({eval_count} token{'s' if eval_count != 1 else ''})"))
    ui.out("  " + ui.spec("SETTINGS", f"ctx {cfg.ctx} · {cfg.threads or 'auto'} threads · "
                                      f"max predict {cfg.max_predict}"))

    try:
        with urllib.request.urlopen(native_base(cfg.api) + "/api/ps", timeout=5) as response:
            ps = json.loads(response.read().decode("utf-8"))
        item = None
        for model in ps.get("models") or []:
            name = model.get("name") or model.get("model") or ""
            if name == cfg.model or name.startswith(cfg.model + ":"):
                item = model
                break
        if item:
            size = int(item.get("size") or 0)
            vram = int(item.get("size_vram") or 0)
            if size:
                pct = round(100 * vram / size)
                ui.out("  " + ui.spec("MEMORY", f"{size / 1e9:.1f} GB · GPU {pct}% · CPU {100 - pct}%"))
                if pct < 100:
                    ui.warn("CPU fallback is active; expect heat. "
                            "Lower --threads or use a smaller model.")
    except Exception:
        pass

    ui.out()
    return 0


def build_cfg(args) -> argparse.Namespace:
    """Build a config namespace from CLI args / env, used by both main and /bot."""
    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        raise SystemExit(f"workspace is not a directory: {workspace}")
    backend = args.backend
    if backend == "auto":
        backend = "openai" if args.api.rstrip("/").endswith("/v1") else "ollama"
    key = (args.key or os.environ.get("DEEPCODE_API_KEY")
           or os.environ.get("DEEPSEEK_API_KEY")
           or os.environ.get("OPENAI_API_KEY") or "")
    return argparse.Namespace(
        model=args.model, api=args.api, key=key, backend=backend,
        workspace=workspace, max_steps=args.max_steps, max_minutes=args.max_minutes,
        threads=args.threads, ctx=args.ctx, max_predict=args.max_predict,
        temperature=args.temperature, session_dir=args.session_dir,
        resume=args.resume, history=False, doctor=False, self_check=False,
        color="never",
    )


# --------------------------------------------------------------------------
# Telegram bot runner (background thread)
# --------------------------------------------------------------------------
def _run_bot(args, token: str, allow_str: str, stop_event: threading.Event,
             store: "HistoryStore", cfg: argparse.Namespace, ui: UI) -> None:
    """Run the Telegram bot in a background thread, echoing turns to the REPL."""
    import io
    import json
    import sys
    import time
    import urllib.error
    import urllib.request
    from pathlib import Path

    session_dir = Path(cfg.session_dir)
    def parse_allow(text: str) -> set[int]:
        allowed: set[int] = set()
        for part in str(text or "").replace(";", ",").replace(" ", ",").split(","):
            part = part.strip()
            if part.isdigit():
                allowed.add(int(part))
        return allowed

    def split_message(text: str, limit: int = 4000) -> list[str]:
        text = str(text or "").strip()
        if not text:
            return []
        chunks: list[str] = []
        current = ""
        for line in text.split("\n"):
            while len(line) > limit:
                room = limit - len(current) - (1 if current else 0)
                if room <= 0:
                    chunks.append(current)
                    current = ""
                    continue
                current = f"{current}\n{line[:room]}" if current else line[:room]
                line = line[room:]
                chunks.append(current)
                current = ""
            if len(current) + len(line) + 1 > limit:
                chunks.append(current)
                current = line
            else:
                current = f"{current}\n{line}" if current else line
        if current:
            chunks.append(current)
        return [chunk for chunk in chunks if chunk]

    def parse_command(text: str) -> tuple[str, str]:
        head, _, rest = str(text or "").strip().partition(" ")
        if head.startswith("/"):
            return head.split("@")[0].lower(), rest.strip()
        return "", str(text or "").strip()

    class OffsetState:
        def __init__(self, path: Path):
            self.path = path

        def load(self) -> int | None:
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            value = data.get("offset") if isinstance(data, dict) else None
            return value if isinstance(value, int) else None

        def save(self, value: int) -> None:
            temp = self.path.with_suffix(".tmp")
            try:
                temp.write_text(json.dumps({"offset": value}), encoding="utf-8")
                temp.replace(self.path)
            except OSError:
                pass

    class CaptureUI(UI):
        def __init__(self):
            self.buffer = io.StringIO()
            super().__init__(color="never", stream=self.buffer)
            self.answer = ""
            self.failed = ""
            self.footer = ""

        def done(self, summary, seconds, steps, tokens, rate=0.0, load=0.0, gap=True):
            self.answer = str(summary or "")
            parts = [f"{steps} step{'s' if steps != 1 else ''}", fmt_time(seconds)]
            if tokens:
                parts.append(f"{tokens:,} tok")
            self.footer = " · ".join(parts)
            super().done(summary, seconds, steps, tokens, rate, load, gap)

        def error(self, message):
            self.failed = str(message)
            super().error(message)

        def stop(self, message):
            self.failed = self.failed or str(message)
            super().stop(message)

        def text(self) -> str:
            return self.buffer.getvalue().strip()

    HELP = """deepcode on Telegram

Send any text to run it as a coding request.
/search WHAT      search the web and answer from the results
/history [N|all]  recent chats
/resume N         reopen chat N
/new              start a fresh chat
/rename TITLE     rename the current chat
/delete N         delete chat N (then confirm)
/status           model, workspace, chat
/help             this list

Runs on your PC against your files. One request at a time."""

    # -- config ---
    allow = parse_allow(allow_str)
    session_dir.mkdir(parents=True, exist_ok=True)

    # Share the REPL's store and a client-less harness; only the store matters here.
    harness = Harness(cfg, UI(cfg.color))
    harness.store = store
    harness.session_id = None  # separate session for bot

    state = OffsetState(session_dir / "telegram.json")

    def call(method: str, payload: dict | None = None, timeout: float = 40):
        url = f"https://api.telegram.org/bot{token}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        request = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.loads(response.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8", "replace"))
            except ValueError:
                body = {}
            retry = (body.get("parameters") or {}).get("retry_after")
            if exc.code == 429 and retry:
                time.sleep(min(30, int(retry)))
            raise RuntimeError(body.get("description") or f"HTTP {exc.code}")
        except (urllib.error.URLError, OSError) as exc:
            raise RuntimeError(f"network: {getattr(exc, 'reason', exc)}")
        if not body.get("ok"):
            raise RuntimeError(body.get("description") or "telegram rejected the request")
        return body.get("result")

    def _echo(tag: str, text: str) -> None:
        """Mirror Telegram traffic onto the main REPL so the PC shows what the bot does."""
        lines = [""]  # separate from a possibly half-typed "YOU ›" prompt
        first = True
        for line in str(text or "").splitlines() or [""]:
            prefix = ui.blue("TG " + tag) + " " if first else "     "
            lines.append("  " + prefix + ui.gray(line))
            first = False
        emit_block(ui, lines)

    def send(chat_id: int, text: str, reply_to: int | None = None) -> None:
        _echo("→", text)
        for index, chunk in enumerate(split_message(text)):
            payload = {"chat_id": chat_id, "text": chunk,
                       "disable_web_page_preview": True}
            if reply_to and index == 0:
                payload["reply_to_message_id"] = reply_to
            call("sendMessage", payload)

    class Typing:
        def __init__(self, chat_id: int):
            self.chat_id = chat_id
            self.stop_event = threading.Event()
            self.thread: threading.Thread | None = None

        def __enter__(self):
            def loop():
                while not self.stop_event.is_set():
                    try:
                        call("sendChatAction", {"chat_id": self.chat_id, "action": "typing"})
                    except Exception:
                        return
                    self.stop_event.wait(4.0)
            self.thread = threading.Thread(target=loop, daemon=True)
            self.thread.start()
            return self

        def __exit__(self, *exc):
            self.stop_event.set()

    def with_capture(action):
        cap_ui = CaptureUI()
        old_ui = harness.ui
        harness.ui = cap_ui
        try:
            action()
        finally:
            harness.ui = old_ui
        return cap_ui.text(), cap_ui

    def reply_from(chat_id: int, cap_ui) -> None:
        if cap_ui.answer:
            reply = cap_ui.answer
            if cap_ui.footer:
                reply += f"\n\n· {cap_ui.footer}"
        elif cap_ui.failed:
            reply = f"✗ {cap_ui.failed}"
        else:
            tail = cap_ui.text()[-1500:].strip()
            reply = f"No answer.\n{tail}" if tail else "No answer from the model."
        send(chat_id, reply)

    def run_task(chat_id: int, text: str) -> None:
        with Typing(chat_id):
            _, cap_ui = with_capture(lambda: harness.run_turn(text))
        reply_from(chat_id, cap_ui)

    def handle(update: dict) -> None:
        message = update.get("message") or {}
        sender = message.get("from") or {}
        chat_id = (message.get("chat") or {}).get("id")
        if not chat_id or sender.get("is_bot"):
            return
        if sender.get("id") not in allow:
            who = sender.get("username") or sender.get("first_name") or "?"
            ignored = f"ignored id={sender.get('id')} @{who} chat={chat_id}"
            _echo("!", ignored)
            send(chat_id, f"Not authorized. Your id is {sender.get('id')}; "
                           "add it to DEEPCODE_TG_ALLOW on the PC.")
            return
        text = message.get("text")
        if not text:
            send(chat_id, "Text only for now: send a request or /help.")
            return
        command, arg = parse_command(text)
        incoming = f"{command or 'task'}: {one_line(text)[:120]}"
        _echo("←", incoming)
        if command:
            handled = False
            if command in {"/start", "/help"}:
                send(chat_id, HELP)
                handled = True
            elif command == "/new":
                txt, _ = with_capture(harness.new_session)
                send(chat_id, txt or "new chat started")
                handled = True
            elif command in {"/history", "/chats"}:
                txt, _ = with_capture(lambda: harness.cmd_history(arg))
                send(chat_id, txt or "No saved chats yet.")
                handled = True
            elif command == "/resume":
                number = arg.lstrip("#").strip()
                if not number.isdigit():
                    send(chat_id, "Usage: /resume N — N is the number from /history.")
                    handled = True
                else:
                    txt, _ = with_capture(lambda: harness.cmd_resume(number))
                    send(chat_id, txt or "That chat has no usable messages.")
                    handled = True
            elif command == "/rename":
                txt, _ = with_capture(lambda: harness.cmd_rename(arg))
                send(chat_id, txt or "Renamed.")
                handled = True
            elif command == "/search":
                if not arg.strip():
                    send(chat_id, "Usage: /search WHAT TO LOOK UP")
                    handled = True
                else:
                    with Typing(chat_id):
                        _, cap_ui = with_capture(lambda: harness.run_search(arg))
                    reply_from(chat_id, cap_ui)
                    handled = True
            elif command == "/delete":
                # Simplified delete without confirmation for bot
                number = arg.split()[0] if arg.split() else ""
                if number.lstrip("#").isdigit():
                    sid = harness._pick(number)
                    if sid:
                        info = store.get_session(sid) or {}
                        title = ellipsize(info.get("title") or "Untitled chat", 40)
                        store.delete_session(sid)
                        if sid == harness.session_id:
                            harness.new_session()
                        send(chat_id, f'Deleted "{title}".')
                        handled = True
            elif command == "/status":
                cfg = harness.cfg
                threads = f"{cfg.threads} threads" if cfg.threads else "auto threads"
                lines = [
                    f"MODEL      {cfg.model}",
                    f"BACKEND    {cfg.backend} · ctx {cfg.ctx} · {threads}",
                    f"WORKSPACE  {cfg.workspace}",
                    f"LIMITS     {cfg.max_steps} steps · {cfg.max_minutes} min",
                ]
                sid = harness.session_id
                if sid is None:
                    lines.append("CHAT       not started (first request creates it)")
                else:
                    info = store.get_session(sid) or {}
                    lines.append(f"CHAT       #{sid} · {info.get('title') or 'Untitled chat'}")
                lines.append(f"DATABASE   {store.path or 'in memory'}")
                send(chat_id, "\n".join(lines))
                handled = True
            if not handled:
                send(chat_id, f"Unknown command {command}.\n\n{HELP}")
            return
        try:
            send(chat_id, "Working on it…")
            run_task(chat_id, text)
        except Exception as exc:
            send(chat_id, f"✗ {type(exc).__name__}: {exc}")

    def one_line(text: str) -> str:
        return " ".join(str(text or "").split())

    # -- bootstrap offset (skip stale updates on first start) ---
    offset = state.load()
    if offset is None:
        stale = call("getUpdates", {"offset": -1, "timeout": 0, "allowed_updates": ["message"]}) or []
        if stale:
            offset = int(stale[-1].get("update_id") or 0) + 1
            state.save(offset)
            print("  skipped updates queued before this start", flush=True)

    # -- start ---
    me = call("getMe")
    print(f"\n  bot        @{me.get('username')}")
    print(f"  allowed    {sorted(allow)}")
    print(f"  workspace  {cfg.workspace}")
    print(f"  database   {store.path or 'in memory'}")
    print("  listening (Ctrl+C stops)\n", flush=True)

    while not stop_event.is_set():
        try:
            updates = call("getUpdates", {
                "offset": offset, "timeout": 25,
                "allowed_updates": ["message"]}, timeout=40) or []
        except KeyboardInterrupt:
            break
        except Exception as exc:
            print(f"! {exc}", file=sys.stderr, flush=True)
            time.sleep(3)
            continue
        for update in updates:
            offset = int(update.get("update_id") or 0) + 1
            state.save(offset)
            try:
                handle(update)
            except Exception as exc:
                print(f"! {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)

    harness.close()


# --------------------------------------------------------------------------
# Input line with a live command popup
# --------------------------------------------------------------------------
_LIVE_INPUT: dict = {}          # holds the editor while a line is being typed


def emit_block(ui: "UI", lines: list[str]) -> None:
    """Print lines underneath a live popup, then put the input line back."""
    editor = _LIVE_INPUT.get("editor")
    if editor is None:
        for line in lines:
            ui.out(line)
        return
    with editor.lock:
        editor.erase()
        for line in lines:
            ui.out(line)
        editor.draw()


class LineEditor:
    """Read one line, drawing matching /commands above it as the user types.

    Only used when msvcrt is available (Windows): input() there has no readline,
    and this needs every keystroke before Enter. Elsewhere input()+readline wins.
    """

    def __init__(self, ui: "UI", commands, hints):
        self.ui = ui
        self.commands = list(commands)
        self.hints = dict(hints)
        self.lock = threading.RLock()
        self.buf = ""
        self.pos = 0
        self.prompt = ""
        self.rows = 0           # visual rows the block occupies, input line included
        self.shown = 0          # of those, how many are popup lines

    # -- pure logic ---------------------------------------------------------
    def matches(self, text: str | None = None) -> list[str]:
        text = self.buf if text is None else text
        if not text.startswith("/") or " " in text:
            return []
        return [c for c in self.commands if c.startswith(text)]

    def feed(self, ch: str) -> str | None:
        """Apply one typed character; returns 'enter'/'eof'/'interrupt' or None."""
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x03":
            return "interrupt"
        if ch == "\x04":
            return "eof" if not self.buf else None
        if ch == "\t":
            found = self.matches()
            if found:
                self.buf = found[0]
                self.pos = len(self.buf)
                self.refresh()
            return None
        if ch in ("\x08", "\x7f"):
            if self.pos:
                self.buf = self.buf[:self.pos - 1] + self.buf[self.pos:]
                self.pos -= 1
            self.refresh()
            return None
        if ch < " " or ch == "\x1b":
            return None
        self.buf = self.buf[:self.pos] + ch + self.buf[self.pos:]
        self.pos += len(ch)
        self.refresh()
        return None

    def special(self, code: str) -> None:
        """Arrow / Home / End / Delete, which msvcrt reports as escape codes."""
        if code == "K" and self.pos:
            self.pos -= 1
        elif code == "M" and self.pos < len(self.buf):
            self.pos += 1
        elif code == "G":
            self.pos = 0
        elif code == "O":
            self.pos = len(self.buf)
        elif code == "S" and self.pos < len(self.buf):
            self.buf = self.buf[:self.pos] + self.buf[self.pos + 1:]
        else:
            return
        self.refresh()

    # -- drawing ------------------------------------------------------------
    def _w(self, text: str) -> None:
        self.ui.stream.write(text)
        self.ui.stream.flush()

    def erase(self) -> None:
        with self.lock:
            if not self.rows:
                return
            if self.rows > 1:
                self._w(f"\x1b[{self.rows - 1}A")
            self._w("\r\x1b[J")
            self.rows = self.shown = 0

    def draw(self) -> None:
        with self.lock:
            width, height = shutil.get_terminal_size((80, 24))
            width = max(20, width)
            found = self.matches()
            rows = ["  " + self.ui.strong(cmd.ljust(12)) + "  "
                    + self.ui.gray(self.hints.get(cmd, "")) for cmd in found]
            limit = max(3, height - 3)
            if len(rows) > limit:
                rows = rows[:limit - 1] + ["  " + self.ui.gray(f"… {len(rows) - limit + 1} more")]
            if rows:
                self._w("\n".join(rows) + "\n")
            self.shown = len(rows)
            self._w(self.prompt + self.buf)
            if self.pos < len(self.buf):
                self._w(f"\x1b[{len(self.buf) - self.pos}D")
            used = max(1, (visible_len(self.prompt + self.buf) + width - 1) // width)
            self.rows = self.shown + used

    def refresh(self) -> None:
        with self.lock:
            self.erase()
            self.draw()

    # -- reading ------------------------------------------------------------
    def read(self, prompt: str) -> str:
        self._w("\n")
        self.prompt = prompt.lstrip("\n")
        self.buf = ""
        self.pos = 0
        self.rows = self.shown = 0
        self.draw()
        while True:
            ch = msvcrt.getwch()  # type: ignore[union-attr]
            if ch in ("\x00", "\xe0"):
                self.special(msvcrt.getwch())  # type: ignore[union-attr]
                continue
            action = self.feed(ch)
            if action:
                self.erase()
                self._w(self.prompt + self.buf + "\n")
                self.rows = self.shown = 0
                if action == "enter":
                    return self.buf
                raise EOFError if action == "eof" else KeyboardInterrupt


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------
def main(argv=None) -> int:
    global MODEL_TIMEOUT
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Autonomous coding agent for Windows.")
    parser.add_argument("--model", default=os.environ.get("DEEPCODE_MODEL", DEFAULT_MODEL))
    parser.add_argument("--api", default=os.environ.get("DEEPCODE_API", DEFAULT_API))
    parser.add_argument("--key", default=None, help="API key for OpenAI-compatible backends.")
    parser.add_argument("--backend", choices=("auto", "ollama", "openai"), default="auto")
    parser.add_argument("--workspace", default=os.getcwd(),
                        help="Project folder; relative paths resolve here (default: current directory).")
    parser.add_argument("--max-steps", type=int, default=MAX_STEPS,
                        help="Maximum model turns per request (default 60).")
    parser.add_argument("--max-minutes", type=int, default=MAX_MINUTES,
                        help="Wall-clock cap per request in minutes, 0 disables (default 20).")
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS,
                        help="Ollama CPU threads, 0 lets Ollama decide (default 8).")
    parser.add_argument("--ctx", type=int, default=DEFAULT_CTX,
                        help="Ollama context window in tokens (default 4096).")
    parser.add_argument("--max-predict", type=int, default=DEFAULT_MAX_PREDICT,
                        help="Maximum tokens generated per model call (default 1024).")
    parser.add_argument("--model-timeout", type=int, default=MODEL_TIMEOUT,
                        help="Seconds to wait for the model with no output before failing (default 900). "
                             "Slow CPUs writing long files need more.")
    parser.add_argument("--temperature", type=float, default=DEFAULT_TEMPERATURE)
    parser.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                        help="Color: auto (real terminal only), always, never. NO_COLOR is respected.")
    parser.add_argument("--session-dir", default=str(Path(__file__).resolve().parent / "sessions"),
                        help=f"Folder holding the {DB_NAME} chat history (default ./sessions).")
    parser.add_argument("--resume", nargs="?", const="latest", default=None,
                        help="Resume the latest chat, a chat number from --history, or a legacy .jsonl log.")
    parser.add_argument("--history", action="store_true", help="List recent chats and exit.")
    parser.add_argument("--doctor", action="store_true", help="Measure local model speed and GPU split, then exit.")
    parser.add_argument("--self-check", action="store_true", help="Run local sanity checks and exit.")
    args = parser.parse_args(argv)

    if args.self_check:
        self_check()
        return 0

    if args.max_steps < 1 or args.max_minutes < 0 or not (0 <= args.threads <= 64):
        print("invalid limits: check --max-steps, --max-minutes, --threads", file=sys.stderr)
        return 2
    if args.ctx < 512 or args.ctx > 131072 or args.max_predict < 1:
        print("invalid model limits: check --ctx and --max-predict", file=sys.stderr)
        return 2
    if args.model_timeout < 10:
        print("--model-timeout must be at least 10 seconds", file=sys.stderr)
        return 2
    MODEL_TIMEOUT = args.model_timeout
    if not (0 <= args.temperature <= 2):
        print("--temperature must be between 0 and 2", file=sys.stderr)
        return 2

    ui = UI(args.color)
    if args.history:
        store = HistoryStore(Path(args.session_dir))
        ui.history(store.list_sessions(1000), hints=(("--resume N", "opens a chat"),))
        store.close()
        return 0
    workspace = Path(args.workspace).expanduser().resolve()
    if not workspace.is_dir():
        ui.error(f"workspace is not a directory: {workspace}")
        return 2
    args.workspace = workspace
    if args.backend == "auto":
        args.backend = "openai" if args.api.rstrip("/").endswith("/v1") else "ollama"
    args.key = (args.key or os.environ.get("DEEPCODE_API_KEY")
                or os.environ.get("DEEPSEEK_API_KEY")
                or os.environ.get("OPENAI_API_KEY") or "")

    if args.doctor:
        return doctor(args, ui)

    harness = Harness(args, ui)
    ui.banner(args, harness.store.path)

    # --- command suggestions (live popup on Windows, Tab via readline on Unix) ---
    COMMANDS = [
        "/help", "/new", "/history", "/chats", "/resume", "/delete", "/rename",
        "/search", "/exit", "/quit", "/bot", "/bot-stop"
    ]
    COMMAND_HINTS = {
        "/help": "show all commands", "/new": "start a fresh chat",
        "/history": "list recent chats", "/chats": "list recent chats",
        "/resume": "reopen a chat", "/delete": "delete a chat",
        "/rename": "rename current chat", "/search": "search the web, answer from results",
        "/exit": "quit", "/quit": "quit",
        "/bot": "start Telegram bot", "/bot-stop": "stop Telegram bot",
    }

    if HAVE_READLINE:
        def _completer(text, state):
            if not text.startswith("/"):
                return None
            matches = [c for c in COMMANDS if c.startswith(text)]
            if state < len(matches):
                return matches[state]
            return None

        readline.set_completer(_completer)
        readline.parse_and_bind("tab: complete")
        readline.set_completer_delims(" \t\n")

    def _show_suggestions(text: str) -> None:
        """Print matching commands when user types a partial or bare /."""
        prefix = text if text.startswith("/") else "/" + text
        matches = [c for c in COMMANDS if c.startswith(prefix)]
        if not matches:
            matches = COMMANDS
        ui.out()
        ui.out("  " + ui.gray("Available commands:"))
        for cmd in matches:
            ui.out("  " + ui.strong(cmd.ljust(12)) + ui.gray(COMMAND_HINTS.get(cmd, "")))
        ui.out()

    def _read_task() -> str:
        """One line of input; a live popup lists /commands where Windows allows it."""
        if not (HAVE_MSVCRT and sys.stdin and sys.stdin.isatty()):
            return input(ui.prompt())
        editor = LineEditor(ui, COMMANDS, COMMAND_HINTS)
        _LIVE_INPUT["editor"] = editor
        try:
            return editor.read(ui.prompt())
        finally:
            _LIVE_INPUT.pop("editor", None)

    # --- telegram bot state ---
    bot_thread: threading.Thread | None = None
    bot_stop_event = threading.Event()

    try:
        while True:
            try:
                task = _read_task().strip()
            except (EOFError, KeyboardInterrupt):
                ui.out()
                break
            if not task:
                continue
            command, _, rest = task.partition(" ")
            command = command.lower()
            # Show suggestions for bare / or unrecognized /commands
            if command == "/" or (command.startswith("/") and command not in COMMANDS and command not in {"/exit", "/quit"}):
                _show_suggestions(command if command == "/" else "")
                continue
            if command in {"/exit", "/quit"}:
                break
            if command == "/new":
                harness.new_session()
                continue
            if command == "/help":
                ui.help()
                continue
            if command in {"/history", "/chats"}:
                harness.cmd_history(rest)
                continue
            if command == "/resume":
                harness.cmd_resume(rest)
                continue
            if command == "/delete":
                harness.cmd_delete(rest)
                continue
            if command == "/rename":
                harness.cmd_rename(rest)
                continue
            if command == "/search":
                harness.run_search(rest)
                continue
            if command == "/bot":
                if bot_thread is not None and bot_thread.is_alive():
                    ui.warn("Telegram bot is already running. Use /bot-stop to stop it.")
                    continue
                token = os.environ.get("DEEPCODE_TG_TOKEN")
                allow = os.environ.get("DEEPCODE_TG_ALLOW")
                if not token:
                    ui.error("DEEPCODE_TG_TOKEN not set. Set it and restart, or use the standalone telegram_bot.py")
                    continue
                if not allow:
                    ui.error("DEEPCODE_TG_ALLOW not set. Set it to your numeric Telegram id.")
                    continue
                ui.out("  Starting Telegram bot in background...")
                bot_stop_event.clear()
                bot_thread = threading.Thread(target=_run_bot, args=(args, token, allow, bot_stop_event, harness.store, args, ui), daemon=True)
                bot_thread.start()
                ui.meta("Telegram bot started. Send a message to your bot.")
                continue
            if command == "/bot-stop":
                if bot_thread is not None and bot_thread.is_alive():
                    bot_stop_event.set()
                    bot_thread.join(timeout=5.0)
                    ui.meta("Telegram bot stopped.")
                else:
                    ui.warn("No bot running.")
                continue
            try:
                harness.run_turn(task)
            except KeyboardInterrupt:
                ui.aborted()
                harness.log("aborted")
            except Exception as exc:  # keep the REPL alive
                ui.error(f"{type(exc).__name__}: {exc}")
                harness.log("error", error=f"{type(exc).__name__}: {exc}")
    finally:
        if bot_thread is not None and bot_thread.is_alive():
            bot_stop_event.set()
            bot_thread.join(timeout=3.0)
        harness.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())