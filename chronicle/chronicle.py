#!/usr/bin/env python3
"""chronicle: a separate model's full-fidelity record of a long Claude Code session, part by part.

At each compaction (the PreCompact hook) everything not yet recorded (every message, tool call and result, every
image; not the thinking) goes to a separate summarizer (claude -p, Opus 5.5, xhigh effort) in records of at most
part_tokens each, one or two calls, and the compaction waits for it; if the record cannot be completed (any failure,
or precompact_timeout), the compaction is blocked. User messages, the assistant's reports to the user (what it said
when it stopped; a line said on the way to a tool call is a progress note, given to the summarizer as raw) and written
acts are inserted verbatim by this program, never by the model. Nothing is retried or repaired silently.
docs/chronicle/now.md is rebuilt after every record; after a compaction the SessionStart hook points the session to it.

Commands:
  chronicle.py hook                      (Claude Code hooks: PreCompact and SessionStart)
  chronicle.py record TRANSCRIPT [--final] [--start-segments N] [--from ISO_TIME] [--effort LEVEL]
  chronicle.py rebuild PROJECT_DIR       (rewrite now.md from the records)
  chronicle.py rerecord PROJECT_DIR TRANSCRIPTS_DIR [--only FILE ...] [--effort LEVEL]
                                         (write existing transcript records again, in place, from the same entries:
                                         after a change to the recorder or its prompt)
  chronicle.py import-log PROJECT_DIR LOG.md [--dry]   (an old lab log's entries before the first transcript record,
                                         copied verbatim as records, one per stretch between wakings and per day)
  chronicle.py status PROJECT_DIR
Config: PROJECT_DIR/.claude/chronicle.json (its presence turns chronicle on for that project).
Standard library only.
"""
import base64, datetime, glob, json, os, re, shutil, struct, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULTS = {
    "title_match": "",            # record only sessions whose title contains this (case-insensitive); "" = any
    "part_tokens": 700000,        # most transcript tokens per record (one summarizer call): real tokens run up to ~15%
                                  # above this estimate and the summarizer's window is 1M, so a compaction's stretch
                                  # (up to ~1M) is recorded in one or two calls
    "words_per_1k": 6,            # the summarizer's own words per 1k transcript tokens (a target, not a limit), beside
                                  # the verbatim messages, replies and acts: about 5k words (7k tokens) per 1M, so a
                                  # 1M stretch comes to roughly 15-20k tokens with them
    "model": "claude-opus-5-5",
    "effort": "xhigh",
    "max_output_tokens": 128000,
    "budget_tokens": 150000,      # size of now.md
    "full_tokens": 110000,        # of which: the most recent records in full
    "precompact_timeout": 3300,   # seconds PreCompact waits for the record before it blocks the compaction; keep it
                                  # below the PreCompact hook's own timeout (a hook that times out lets compaction run)
    "records_dir": "docs/chronicle",
    "state_dir": "docs/chronicle/.tool",
    "acts_dir": "",               # where the project's act script saves each written act whole ("" = state_dir/acts)
    "progress_chars": 600,        # a text said on the way to a tool call is a progress note below this length; at or
                                  # above it, it is a report to the user and stays verbatim (measured: 429 such texts
                                  # under 300 characters, 7 over 1,300, none between)
    "claude": "",                 # path of the claude CLI ("" = from PATH)
    "inject": "import",           # import: CLAUDE.md imports now.md as text; images: the session reads now.md through textimg
    "textimg": os.path.join(os.path.dirname(HERE), "textimg", "textimg.exe" if os.name == "nt" else "textimg"),  # the repo's build
}
SKIP_ATTACH = {"output_style", "deferred_tools_record", "deferred_tools_delta", "skill_listing", "agent_listing_delta",
               "prompt_snapshot", "environment", "model", "output_style_instructions", "session_context", "date",
               "credential_org", "remote_session_change", "silent_turn_reminder", "todo_reminder", "mode"}
CHARS_PER_TOKEN = 3.3
# records' text, measured against the API's own count (a 157k-estimate part was 184k tokens to the API): now.md's
# budget_tokens are real tokens
NOW_CHARS_PER_TOKEN = 2.85
MAX_PARTS = [10 ** 9]  # record at most this many parts in one run (--max-parts)
ACTS = {"dir": None, "used": set()}  # the saved acts' folder and the files already placed in this run
PROGRESS = [600]  # progress_chars of the project being recorded
# the recorder runs without a console (DETACHED_PROCESS): every console program it starts would open a window of its
# own, flashing on screen, unless started with CREATE_NO_WINDOW
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
OVERRIDE = {}  # config values given on the command line for one run (record --effort)


# ---------------------------------------------------------------- basics
def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def local(ts, fmt="%Y-%m-%d %H:%M"):
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime(fmt)
    except Exception:
        return ts or "?"


def find_root(start):
    d = os.path.abspath(start or ".")
    while True:
        if os.path.isfile(os.path.join(d, ".claude", "chronicle.json")):
            return d
        p = os.path.dirname(d)
        if p == d:
            return None
        d = p


class Project:
    def __init__(self, root):
        self.root = root
        cfg = dict(DEFAULTS)
        try:
            cfg.update(json.load(open(os.path.join(root, ".claude", "chronicle.json"), encoding="utf-8")))
        except Exception:
            pass
        cfg.update(OVERRIDE)
        self.cfg = cfg
        self.rec_dir = os.path.join(root, cfg["records_dir"])
        self.st_dir = os.path.join(root, cfg["state_dir"])
        os.makedirs(self.rec_dir, exist_ok=True)
        os.makedirs(self.st_dir, exist_ok=True)
        self.state_path = os.path.join(self.st_dir, "state.json")
        self.lock_path = os.path.join(self.st_dir, "lock.json")

    def log(self, msg):
        with open(os.path.join(self.st_dir, "log.txt"), "a", encoding="utf-8") as f:
            f.write(f"{now_iso()} [{os.getpid()}] {msg}\n")

    def load(self):
        return read_json(self.state_path, lambda: {"records": [], "last_uuid": None})

    def save(self, st):
        write_json(self.state_path, st)


def replace_file(tmp, path):
    """os.replace, waiting out the moment another process has the target open (Windows refuses the swap then)."""
    for _ in range(200):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    try:
        os.replace(tmp, path)
    except OSError:
        os.remove(tmp)
        raise


def read_json(path, default):
    """The file's JSON; default() only when the file does not exist. A read that collides with another process's
    write is tried again; one that keeps failing raises (an unreadable state is never taken for an empty one)."""
    for _ in range(200):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except FileNotFoundError:
            return default()
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.05)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def write_json(path, obj):
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=1)
    replace_file(tmp, path)


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def take_lock(pj, wait_s):
    end = time.time() + wait_s
    while True:
        try:
            fd = os.open(pj.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, json.dumps({"pid": os.getpid(), "since": now_iso()}).encode())
            os.close(fd)
            return True
        except (FileExistsError, PermissionError):
            try:
                with open(pj.lock_path, encoding="utf-8") as f:
                    held = json.load(f)
                stale = not pid_alive(held.get("pid"))
            except FileNotFoundError:
                continue  # released this instant
            except Exception:  # being written this instant: stale only if it stays unreadable for a minute
                try:
                    stale = time.time() - os.path.getmtime(pj.lock_path) > 60
                except OSError:
                    continue
            if stale:
                try:
                    os.remove(pj.lock_path)
                except OSError:
                    pass
                continue
            if time.time() > end:
                return False
            time.sleep(3)


def drop_lock(pj):
    try:
        if json.load(open(pj.lock_path, encoding="utf-8")).get("pid") == os.getpid():
            os.remove(pj.lock_path)
    except Exception:
        pass


def spawn(args, pj):
    """Start a detached background process (it outlives the hook); returns its Popen."""
    out = open(os.path.join(pj.st_dir, "job.log"), "a", encoding="utf-8")
    kw = dict(stdin=subprocess.DEVNULL, stdout=out, stderr=out, close_fds=True, cwd=pj.root)
    if os.name == "nt":
        kw["creationflags"] = 0x00000008 | 0x00000200 | 0x08000000  # DETACHED_PROCESS | NEW_PROCESS_GROUP | NO_WINDOW
    else:
        kw["start_new_session"] = True
    return subprocess.Popen([sys.executable, os.path.abspath(__file__)] + args, **kw)


# ---------------------------------------------------------------- transcript
def index_file(path):
    """uuid -> (offset, length, type, parent, logicalParent, sidechain, subtype, ts) for chain entries; plus file order."""
    idx, order, title = {}, [], None
    with open(path, "rb") as f:
        off = 0
        for raw in f:
            n = len(raw)
            head = raw[:300]
            if b'"custom-title"' in head:
                try:
                    title = json.loads(raw).get("customTitle") or title
                except Exception:
                    pass
            elif b'"uuid"' in raw and (b'"parentUuid"' in head or b'"type":"system"' in head or b'"type": "system"' in head):
                try:
                    d = json.loads(raw)
                except Exception:
                    off += n
                    continue
                u = d.get("uuid")
                if u and d.get("type") in ("user", "assistant", "system", "attachment"):
                    idx[u] = (off, n, d.get("type"), d.get("parentUuid"), d.get("logicalParentUuid"),
                              bool(d.get("isSidechain")), d.get("subtype"), d.get("timestamp"))
                    order.append(u)
            off += n
    return idx, order, title


def read_entry(path, off, n):
    with open(path, "rb") as f:
        f.seek(off)
        return json.loads(f.read(n))


def main_chain(idx, order):
    """uuids of the main line, oldest first, following compaction boundaries to the segment before them."""
    leaf = next((u for u in reversed(order) if not idx[u][5]), None)
    chain, seen, u = [], set(), leaf
    while u and u in idx and u not in seen:
        seen.add(u)
        chain.append(u)
        _, _, typ, parent, lparent, _, sub, _ = idx[u]
        u = parent or (lparent if sub == "compact_boundary" else None)
    chain.reverse()
    return chain


def img_tokens(block):
    src = block.get("source") or {}
    data = src.get("data") or ""
    try:
        head = base64.b64decode(data[:65536] + "=" * (-len(data[:65536]) % 4))
    except Exception:
        return 1600
    w = h = 0
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        w, h = struct.unpack(">II", head[16:24])
    elif head[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(head):
            if head[i] != 0xFF:
                i += 1
                continue
            m = head[i + 1]
            if m in (0xC0, 0xC1, 0xC2):
                h, w = struct.unpack(">HH", head[i + 5:i + 9])
                break
            i += 2 + struct.unpack(">H", head[i + 2:i + 4])[0]
    if not w:
        return 1600
    s = min(1.0, (1932 * 1932 / (w * h)) ** 0.5, 2576 / max(w, h))  # the API's own downscaling bound
    return int(w * s * h * s / 750) + 70


def text_of(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    return ""


def strip_tags(s):
    return re.sub(r"</?(local-command-stdout|local-command-stderr|command-message|command-name|command-args)>", "", s).strip()


def saved_act(ts, printed):
    """The act an act-script call wrote, from the file the script saved (named by its stamp, YYYY-MM-DD_HHMM_L.md; a
    second one of the same minute and letter ends -2), or None. A call wrote an act only if its printout shows the
    act's first line ("ACT <stamp> <letter>") or its last ("END ACT"): a session often cuts that printout for the
    screen (| tail -3), so the printout alone cannot be trusted to hold the act whole. The file is the one the first
    line names, else the one stamped nearest the result's own time (the script stamps by the clock)."""
    d = ACTS["dir"]
    if not d or not os.path.isdir(d):
        return None
    m = re.search(r"^ACT (\d{4}-\d\d-\d\d), (\d\d):(\d\d) ([A-Z])\s*$", printed, re.M)
    if m:
        stems = [f"{m.group(1)}_{m.group(2)}{m.group(3)}_{m.group(4)}"]
    elif re.search(r"^END ACT\s*$", printed, re.M):
        try:
            t = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone()
        except Exception:
            return None
        stems = [(t - datetime.timedelta(minutes=k)).strftime("%Y-%m-%d_%H%M_") for k in (0, 1, 2)]
    else:
        return None
    names = sorted(os.listdir(d))
    for stem in stems:
        for name in names:
            if name.startswith(stem) and name.endswith(".md") and name not in ACTS["used"]:
                ACTS["used"].add(name)
                with open(os.path.join(d, name), encoding="utf-8") as f:
                    return f.read().strip("\n")
    return None


def items_of(e, calls):
    """Render one transcript entry into items: (kind, ts, payload). kinds: user, other, reply, thinking, call,
    result, event, summary, boundary."""
    t, ts = e.get("type"), e.get("timestamp")
    out = []
    if t == "system":
        sub = e.get("subtype")
        if sub == "compact_boundary":
            out.append(("boundary", ts, f"compaction ({(e.get('compactMetadata') or {}).get('trigger', '?')}, "
                                        f"{(e.get('compactMetadata') or {}).get('preTokens', '?')} tokens before it)"))
        elif sub == "stop_hook_summary":
            extra = e.get("hookAdditionalContext") or e.get("stopReason")
            if extra:
                out.append(("event", ts, "stop hook: " + json.dumps(extra, ensure_ascii=False)[:3000]))
        else:
            c = strip_tags(str(e.get("content") or ""))
            if c:
                out.append(("event", ts, f"{sub}: {c[:3000]}"))
    elif t == "attachment":
        a = e.get("attachment") or {}
        k = a.get("type")
        if k in SKIP_ATTACH:
            return out
        if k == "queued_command":
            p = a.get("prompt")
            p = p if isinstance(p, str) else text_of(p)
            if (a.get("origin") or {}).get("kind") == "human" or a.get("commandMode") == "prompt":
                out.append(("user", ts, p))
            else:
                out.append(("event", ts, f"{a.get('commandMode', 'queued')}: {p[:4000]}"))
        elif k == "file":
            c = a.get("content")
            body = ""
            if isinstance(c, dict):
                body = ((c.get("file") or {}).get("content")) or json.dumps(c, ensure_ascii=False)
            out.append(("event", ts, f"file attached to the context after compaction: {a.get('filename')}\n{body}"))
        elif k == "compact_file_reference":
            out.append(("event", ts, f"file referenced after compaction: {a.get('filename')}"))
        elif k == "goal_status":
            out.append(("event", ts, f"goal check: met={a.get('met')}"))
        elif k == "instructions":
            out.append(("event", ts, "instruction files loaded: " + ", ".join(x.get("path", "?") for x in a.get("files") or [])))
        elif k == "invoked_skills":
            out.append(("event", ts, "skills loaded: " + ", ".join(x.get("name", "?") for x in a.get("skills") or [])))
        else:
            out.append(("event", ts, f"{k}: " + json.dumps(a, ensure_ascii=False)[:1500]))
    elif t == "user":
        c = (e.get("message") or {}).get("content")
        if e.get("isCompactSummary"):
            out.append(("summary", ts, text_of(c)))
            return out
        if isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
            for x in c:
                if x.get("type") != "tool_result":
                    continue
                cc = x.get("content")
                parts = [cc] if isinstance(cc, str) else [y for y in (cc or []) if isinstance(y, dict)]
                # a written act is kept verbatim, like a user message: from the file the act script saved (whole,
                # whatever the command did to its printout), else from a printout between "ACT" and "END ACT". The
                # result is known by its command or, where the app dropped the call's entry when it moved the chat
                # to a new transcript file (seen: 2026-11-29), by the act's own first or last line in the printout
                joined = "\n".join(y if isinstance(y, str) else y.get("text", "") for y in parts
                                   if isinstance(y, str) or y.get("type") == "text")
                if ("act.sh" in calls.get("_cmd", {}).get(x.get("tool_use_id"), "")
                        or re.search(r"^(?:ACT \d{4}-\d\d-\d\d, \d\d:\d\d [A-Z]|END ACT)\s*$", joined, re.M)):
                    saved = saved_act(ts, joined)
                    rest = []
                    for y in parts:
                        t = y if isinstance(y, str) else (y.get("text", "") if y.get("type") == "text" else None)
                        if t is None:
                            rest.append(y)
                            continue
                        if saved is None:
                            for m in re.finditer(r"^ACT [^\n]*\n(.*?)\nEND ACT$", t, re.S | re.M):
                                out.append(("act", ts, m.group(1).strip("\n")))
                        t = re.sub(r"^ACT [^\n]*\n.*?\nEND ACT$", "[the act, kept verbatim above]", t, flags=re.S | re.M)
                        rest.append(t)
                    if saved is not None:
                        out.append(("act", ts, saved))
                        rest.append("[the act this command wrote is kept verbatim above; lines of it printed here are "
                                    "pieces of that same text]")
                    parts = rest
                out.append(("result", ts, {"id": calls.get(x.get("tool_use_id"), "?"), "error": bool(x.get("is_error")), "parts": parts}))
            return out
        txt = text_of(c)
        imgs = [y for y in c if isinstance(y, dict) and y.get("type") == "image"] if isinstance(c, list) else []
        if e.get("isMeta"):
            if txt.strip() and not txt.startswith("<local-command-caveat>"):
                out.append(("event", ts, "harness note: " + txt[:3000]))
            return out
        s = txt.strip()
        if s.startswith("<command-name>"):
            name = re.search(r"<command-name>(.*?)</command-name>", s, re.S)
            args = re.search(r"<command-args>(.*?)</command-args>", s, re.S)
            out.append(("user", ts, ((name.group(1).strip() if name else "/?") + " " + (args.group(1).strip() if args else "")).strip()))
        elif s.startswith("<local-command-stdout>") or s.startswith("<local-command-stderr>"):
            out.append(("event", ts, "command output: " + strip_tags(s)[:3000]))
        elif s.startswith("[Request interrupted"):
            out.append(("event", ts, "the user interrupted the assistant"))
        elif e.get("turnOrigin") == "host_synthetic":
            out.append(("event", ts, "harness: " + s[:2000]))
        elif "<cross-session-message" in s:
            out.append(("other", ts, s))
        elif s.startswith("<task-notification>"):
            out.append(("event", ts, "task notification: " + s[:4000]))
        elif s or imgs:
            out.append(("user", ts, {"text": txt, "images": imgs} if imgs else txt))
    elif t == "assistant":
        msg = e.get("message") or {}
        for b in msg.get("content") or []:
            k = b.get("type")
            if k == "text" and b.get("text", "").strip():
                if e.get("isApiErrorMessage") or msg.get("model") == "<synthetic>":
                    # the app's own line in the assistant's place (a usage limit, "Prompt is too long"): not its words
                    out.append(("event", ts, "the app, in the assistant's place: " + b["text"].strip()[:1000]))
                elif msg.get("stop_reason") == "tool_use" and len(b["text"]) < PROGRESS[0]:
                    # said on the way to a tool call ("Now applying the draft"): a progress note, not a report. It
                    # goes to the summarizer as raw; only what the assistant said when it stopped, or said at length,
                    # is kept verbatim
                    out.append(("progress", ts, b["text"]))
                else:
                    out.append(("reply", ts, b["text"]))
            elif k == "tool_use":
                calls["_n"] = calls.get("_n", 0) + 1
                cid = f"C{calls['_n']}"
                calls[b.get("id")] = cid
                inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                calls.setdefault("_cmd", {})[b.get("id")] = str(inp.get("command", ""))
                out.append(("call", ts, {"id": cid, "name": b.get("name"), "input": b.get("input")}))
    return out


def trivial(item):
    """An item with nothing to record: harness events, the /compact command, and the app's own reply to a command
    ("No response requested.")."""
    k, _, p = item
    if k in ("event", "boundary", "summary"):
        return True
    if k == "user" and isinstance(p, str):
        return p.strip().split(" ")[0] == "/compact"
    if k == "reply":
        return p.strip() == "No response requested."
    return False


def est(item):
    k, _, p = item
    if k == "result":
        n = 0
        for x in p["parts"]:
            if isinstance(x, str):
                n += len(x) / CHARS_PER_TOKEN
            elif x.get("type") == "image":
                n += img_tokens(x)
            else:
                n += len(x.get("text", "")) / CHARS_PER_TOKEN
        return int(n) + 10
    if k == "call":
        return int(len(json.dumps(p["input"], ensure_ascii=False)) / CHARS_PER_TOKEN) + 10
    if k == "user" and isinstance(p, dict):
        return int(len(p["text"]) / CHARS_PER_TOKEN) + sum(img_tokens(i) for i in p["images"])
    return int(len(p if isinstance(p, str) else json.dumps(p)) / CHARS_PER_TOKEN) + 5


# ---------------------------------------------------------------- summarizer input
def render_call(p):
    inp = p["input"] if isinstance(p["input"], dict) else {"input": p["input"]}
    name = p["name"]
    if name == "Bash":
        body = inp.get("command", "") + (f"\n# {inp['description']}" if inp.get("description") else "")
    elif name in ("Read", "Glob", "Grep"):
        body = json.dumps(inp, ensure_ascii=False)
    elif name == "Write":
        body = f"file_path: {inp.get('file_path')}\ncontent:\n{inp.get('content', '')}"
    elif name == "Edit":
        body = (f"file_path: {inp.get('file_path')}{' (replace_all)' if inp.get('replace_all') else ''}\n"
                f"old_string:\n{inp.get('old_string', '')}\nnew_string:\n{inp.get('new_string', '')}")
    else:
        body = json.dumps(inp, ensure_ascii=False, indent=1)
    return f"[{p['id']} call {name}]\n{body}"


def build_content(items, labels, context_blocks, part_info, seen=None, fresh=None, budget=None):
    """Anthropic content blocks for the summarizer's single user message. An image or long tool result that is
    byte-identical to one already recorded (seen: hash -> record file) is replaced by a pointer to that record;
    fresh collects the hashes of what this part sends in full."""
    import hashlib
    seen = seen if seen is not None else {}
    fresh = fresh if fresh is not None else {}
    blocks = []

    def known(data):
        h = hashlib.sha1(data.encode("utf-8", "ignore")).hexdigest()
        if h in seen:
            return seen[h]
        if h in fresh:
            return "an earlier result in this same part"
        fresh[h] = None
        return None

    def text(s):
        if blocks and blocks[-1]["type"] == "text":
            blocks[-1]["text"] += s
        else:
            blocks.append({"type": "text", "text": s})

    text("CONTEXT (for continuity only; already recorded or summarized; do not record again)\n\n")
    for title, body in context_blocks:
        text(f"=== {title} ===\n{body}\n\n")
    text(f"RAW ({part_info})\n\n")
    for i, (k, ts, p) in enumerate(items):
        when = local(ts, "%Y-%m-%d %H:%M:%S")
        if k == "user":
            if isinstance(p, dict):
                text(f"[{labels[i]} USER {when}]\n{p['text']}\n")
                for im in p["images"]:
                    blocks.append({"type": "image", "source": im["source"]})
                text("\n")
            else:
                text(f"[{labels[i]} USER {when}]\n{p}\n\n")
        elif k == "other":
            text(f"[{labels[i]} MESSAGE FROM ANOTHER SESSION, not the user {when}]\n{p}\n\n")
        elif k == "reply":
            text(f"[{labels[i]} ASSISTANT TO USER {when}]\n{p}\n\n")
        elif k == "progress":
            text(f"[assistant's progress note, said on the way to a tool call; NOT kept verbatim {when}]\n{p}\n\n")
        elif k == "act":
            text(f"[{labels[i]} ACT WRITTEN BY THE ASSISTANT (a C, D, F or H) {when}]\n{p}\n\n")
        elif k == "thinking":
            text(f"[assistant thinking {when}]\n{p}\n\n")
        elif k == "call":
            text(render_call(p) + f"   ({when})\n\n")
        elif k == "result":
            text(f"[{p['id']} result{' ERROR' if p['error'] else ''}]\n")
            for x in p["parts"]:
                if isinstance(x, dict) and x.get("type") == "text":
                    x = x.get("text", "")
                if isinstance(x, str):
                    where = known(x) if len(x) > 3000 else None
                    text((f"[this result's text ({len(x)} chars) is byte-identical to one already recorded in {where}]"
                          if where else x) + "\n")
                elif x.get("type") == "image" and x.get("source"):
                    where = known((x["source"].get("data") or "")[:200000])
                    if where:
                        text(f"[image byte-identical to one already recorded in {where}: the same page, unchanged]\n")
                    else:
                        blocks.append({"type": "image", "source": x["source"]})
                        text("\n")
            text("\n")
        elif k == "event":
            text(f"[event {when}] {p}\n\n")
        elif k == "boundary":
            text(f"[event {when}] {p}\n\n")
    text("END OF RAW." + (f" YOUR BUDGET: about {budget} words of your own text (placeholders do not count)."
                          if budget else "")
         + " Write the record now, following the format exactly: the 'Title:' line, '## Timeline', '## Carry forward'.")
    return blocks


def summarize(pj, blocks, tag):
    cfg = pj.cfg
    claude = cfg["claude"] or shutil.which("claude") or shutil.which("claude.exe") or "claude"
    work = os.path.join(tempfile.gettempdir(), "chronicle_work")  # throwaway: the system temp folder, not the project
    os.makedirs(work, exist_ok=True)
    msg = json.dumps({"type": "user", "message": {"role": "user", "content": blocks}}, ensure_ascii=False)
    env = dict(os.environ, CLAUDE_CODE_MAX_OUTPUT_TOKENS=str(cfg["max_output_tokens"]))
    args = [claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
            "--model", cfg["model"], "--effort", cfg["effort"], "--setting-sources", "", "--tools", "",
            "--strict-mcp-config", "--system-prompt-file", os.path.join(HERE, "prompt.md"), "--no-session-persistence"]
    # one attempt: any failure (an error, a refusal, output cut at the token cap, a timeout) is raised, never retried
    t0 = time.time()
    try:
        r = subprocess.run(args, input=msg + "\n", capture_output=True, text=True, encoding="utf-8",
                           env=env, cwd=work, timeout=3600, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired:
        raise RuntimeError("the summarizer did not finish within an hour")
    res = None
    for line in r.stdout.splitlines():
        line = line.strip()
        if line.startswith("{"):
            try:
                d = json.loads(line)
            except Exception:
                continue
            if d.get("type") == "result":
                res = d
    if not res:
        raise RuntimeError(f"the summarizer gave no result (exit {r.returncode}): {(r.stderr or r.stdout)[-600:]}")
    stop = res.get("stop_reason")
    if res.get("is_error") or res.get("subtype") != "success" or stop not in (None, "end_turn") \
            or not (res.get("result") or "").strip():
        raise RuntimeError(f"the summarizer failed (subtype {res.get('subtype')}, stop_reason {stop}): "
                           f"{json.dumps(res, ensure_ascii=False)[:600]}")
    pj.log(f"{tag}: summarized in {time.time() - t0:.0f}s, usage {json.dumps(res.get('usage', {}))[:300]}")
    return res["result"]


# ---------------------------------------------------------------- record assembly
def quote(s):
    return "\n".join("> " + l if l.strip() else ">" for l in s.rstrip().split("\n"))


def assemble(raw, items, labels, header):
    """Insert verbatim user messages, replies and acts at the model's placeholders. A record that is malformed (no
    Timeline; a placeholder missing, repeated, unknown or out of order) is an error, never repaired."""
    s = raw.strip()
    s = re.sub(r"^```(?:markdown|md)?\s*\n", "", s)
    s = re.sub(r"\n```\s*$", "", s)
    i = s.find("## Timeline")
    if i < 0:
        raise RuntimeError("the summarizer's record has no '## Timeline' section")
    tm = re.search(r"^\**Title:\**\s*(.+)$", s[:i], re.M)
    title = tm.group(1).strip().strip("*").strip().rstrip(".")[:160] if tm else ""
    s = s[i:]
    seq = [labels[i] for i in range(len(items)) if labels[i]]
    body = {labels[i]: (i, items[i]) for i in range(len(items)) if labels[i]}
    pat = re.compile(r"\{\{([TRA]\d+)\}\}")
    got = [m.group(1) for ln in s.split("\n") for m in [pat.fullmatch(ln.strip())] if m]
    if got != seq:
        missing = [x for x in seq if x not in got]
        extra = [x for x in got if x not in body or got.count(x) > 1]
        raise RuntimeError(f"the summarizer's placeholders do not match the part's messages in order: missing "
                           f"{missing[:20]}, unknown or repeated {extra[:20]}"
                           + ("" if missing or extra else ", out of order"))

    def verbatim(lab):
        i, (k, ts, p) = body[lab]
        when = local(ts)
        if k == "user":
            txt = p["text"] + f"\n[{len(p['images'])} image(s) attached]" if isinstance(p, dict) else p
            return f"**[{lab}] User · {when}**\n{quote(txt)}"
        if k == "other":
            return f"**[{lab}] Message from another session (not the user) · {when}**\n{quote(p)}"
        if k == "act":
            return f"**[{lab}] Act · {when}**\n{quote(p)}"
        return f"**[{lab}] Assistant to the user · {when}**\n{quote(p)}"

    out = []
    for ln in s.split("\n"):
        m = pat.fullmatch(ln.strip())
        if m:
            out.append(verbatim(m.group(1)))
        else:
            out.append(pat.sub(lambda mm: f"[{mm.group(1)}]", ln))  # a mention inside a sentence stays a reference
    if title:
        header = header.replace("\n", " · " + title + "\n", 1)
    return header + "\n" + "\n".join(out).rstrip() + "\n", title


# ---------------------------------------------------------------- recording
def record(transcript, final=False, start_segments=1, project=None, from_ts=None):
    root = find_root(project or os.getcwd())
    if not root:
        print("chronicle: no .claude/chronicle.json above the project directory", file=sys.stderr)
        return 1
    pj = Project(root)
    if not take_lock(pj, pj.cfg["precompact_timeout"] if final else 5):
        if not final:  # a recording is already running: it does this job
            pj.log("record: another recorder holds the lock; exiting")
            return 0
        fail_state(pj, "the lock stayed held by another recorder for the whole wait")
        return 1
    try:
        rc = _record(pj, transcript, final, start_segments, from_ts)
        st = pj.load()
        if st.pop("failure", None):
            pj.save(st)
        return rc
    except Exception as ex:
        import traceback
        pj.log("record failed: " + "".join(traceback.format_exception(ex))[-3000:])
        fail_state(pj, str(ex))
        return 1
    finally:
        drop_lock(pj)


def fail_state(pj, err):
    """A failed recording is kept in the state until a recording succeeds; the hooks show it to the user."""
    pj.log("record failed: " + err[:1500])
    st = pj.load()
    st["failure"] = {"at": now_iso(), "error": err[:1500]}
    pj.save(st)


def set_project(pj):
    ACTS["dir"] = (os.path.join(pj.root, pj.cfg["acts_dir"]) if pj.cfg.get("acts_dir")
                   else os.path.join(pj.st_dir, "acts"))
    ACTS["used"] = set()
    PROGRESS[0] = int(pj.cfg.get("progress_chars", 600))


def _record(pj, transcript, final, start_segments, from_ts=None):
    set_project(pj)
    st = pj.load()
    idx, order, title = index_file(transcript)
    chain = main_chain(idx, order)
    if not chain:
        if final:
            raise RuntimeError(f"no conversation entries found in {transcript}")
        return 0
    # Results of parallel tool calls hang off their call's entry as side branches; the model saw them, so they are
    # taken in (only tool results: a rewound branch's messages are not). Everything is ordered by file position.
    fpos = {u: i for i, u in enumerate(order)}
    on = set(chain)
    side = {u for u in order if u not in on and idx[u][2] == "user" and idx[u][3] in on and not idx[u][5]}
    last = st.get("last_uuid")
    if from_ts:  # a restart point the user chose: every entry on the current line after that time
        lp = max([fpos[u] for u in on | side if (idx[u][7] or "") <= from_ts] or [-1])
        pj.log(f"record: starting after {from_ts}, as asked")
    elif last in fpos and (last in on or last in side):
        lp = fpos[last]
    elif [u for u in st.get("tail_uuids", []) if u in fpos and (u in on or u in side)]:
        # the last recorded entry is gone from this line (the app drops some of its own notices when it resumes or
        # continues a session into a new transcript): go on after the latest recorded entry that is still on it
        keep = [u for u in st["tail_uuids"] if u in fpos and (u in on or u in side)][-1]
        lp = fpos[keep]
        pj.log(f"record: the last recorded entry {last} is not on this line; going on after {keep}, the latest "
               f"recorded entry still on it")
    elif last:
        end = (st.get("records") or [{}])[-1].get("end", "?")
        raise RuntimeError(
            f"the last recorded entry ({last}) is not on this transcript's current line: the transcript was rewound, "
            f"edited or replaced, so where to go on is not guessed. The last record ends at {end}. To go on, record "
            f"from a time you choose: python \"{os.path.abspath(__file__)}\" record \"{transcript}\" --final "
            f"--project \"{pj.root}\" --from {end}")
    else:  # the first recording of this project: the last start_segments segments
        bounds = [i for i, u in enumerate(chain) if idx[u][6] == "compact_boundary"]
        start = bounds[-start_segments] if len(bounds) >= start_segments else 0
        lp = fpos[chain[start]] - 1
    todo = sorted((u for u in on | side if fpos[u] > lp), key=fpos.get)
    if not todo:
        return 0
    entries = []
    for u in todo:
        off, n = idx[u][0], idx[u][1]
        e = read_entry(transcript, off, n)
        if u in side:
            c = (e.get("message") or {}).get("content")
            if not (isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c)):
                continue
        entries.append(e)
    # split at compaction boundaries: each segment is recorded on its own
    segs, cur = [], []
    for e in entries:
        if e.get("type") == "system" and e.get("subtype") == "compact_boundary" and cur:
            segs.append(cur)
            cur = []
        cur.append(e)
    segs.append(cur)
    for si, seg in enumerate(segs):
        closed = si < len(segs) - 1  # a later compaction exists: this segment is complete
        if seg[0].get("type") == "system" and seg[0].get("subtype") == "compact_boundary":
            st["segment"] = seg[0].get("timestamp")
        elif not st.get("segment"):
            st["segment"] = seg[0].get("timestamp")
        calls = {}
        units = []  # (entry uuid, [items])
        for e in seg:
            units.append((e.get("uuid"), items_of(e, calls)))
        # cut into parts at entry boundaries; a call and its result stay together
        parts, cur, tok = [], [], 0
        for k, (u, its) in enumerate(units):
            cur.append((u, its))
            tok += sum(est(x) for x in its)
            nxt = units[k + 1][1] if k + 1 < len(units) else []
            ends_with_call = any(x[0] == "call" for x in its) and not any(x[0] == "result" for x in its)
            if tok >= pj.cfg["part_tokens"] and not ends_with_call and not (nxt and nxt[0][0] == "result"):
                parts.append(cur)
                cur, tok = [], 0
        if cur and not (final or closed):
            while cur and any(x[0] == "call" for x in cur[-1][1]):  # its result is not in the transcript yet
                cur.pop()
        if cur:
            parts.append(cur)
        for part in parts:
            if MAX_PARTS[0] <= 0:
                return 0
            MAX_PARTS[0] -= 1
            items = [x for _, its in part for x in its]
            if all(trivial(x) for x in items):  # nothing a record would hold: no summarizer call
                st["last_uuid"] = part[-1][0]
                st["tail_uuids"] = (st.get("tail_uuids", []) + [u for u, _ in part])[-200:]
                pj.save(st)
                continue
            write_part(pj, st, items, part, title)
            st["last_uuid"] = part[-1][0]
            st["tail_uuids"] = (st.get("tail_uuids", []) + [u for u, _ in part])[-200:]
            pj.save(st)
            rebuild(pj)
    return 0


def place_saved_acts(items):
    """A saved act stamped inside this part that no command result placed is put in by its stamp, so a written act is
    never lost: the app can drop an act command's result when it moves the chat to a new transcript file (seen
    2026-11-29: the act was stamped and committed, and the surviving line of the chat holds neither call nor result)."""
    d = ACTS["dir"]
    tss = [ts for _, ts, _ in items if ts]
    if not d or not os.path.isdir(d) or not tss:
        return items
    lo, hi = min(tss), max(tss)
    out = list(items)
    utc = datetime.timezone.utc
    for name in sorted(os.listdir(d)):
        m = re.match(r"(\d{4})-(\d\d)-(\d\d)_(\d\d)(\d\d)_[A-Z]", name)
        if not m or not name.endswith(".md") or name in ACTS["used"]:
            continue
        t = datetime.datetime(*map(int, m.groups())).astimezone()  # the stamp is the local clock's minute
        a = t.astimezone(utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        b = (t + datetime.timedelta(seconds=59)).astimezone(utc).strftime("%Y-%m-%dT%H:%M:%S.999Z")
        if b < lo or a > hi:
            continue
        ACTS["used"].add(name)
        with open(os.path.join(d, name), encoding="utf-8") as f:
            text = f.read().strip("\n")
        k = max((i for i, x in enumerate(out) if x[1] and x[1] <= b), default=-1) + 1
        out[k:k] = [("event", a, "an act was written at this time; its command's result is not in this transcript (the app "
                                 "dropped it), and its text, next, is from the file the act script saved"),
                    ("act", a, text)]
    return out


def write_part(pj, st, items, part, title, replace=None):
    """Record one part. replace: an existing record's entry in the state, written again in place (rerecord)."""
    items = place_saved_acts(items)
    # labels: T# for user/other messages, R# for messages to the user, A# for written acts (numbered within the record)
    labels, nt, nr, na = [], 0, 0, 0
    for k, _, _ in items:
        if k in ("user", "other"):
            nt += 1
            labels.append(f"T{nt}")
        elif k == "reply":
            nr += 1
            labels.append(f"R{nr}")
        elif k == "act":
            na += 1
            labels.append(f"A{na}")
        else:
            labels.append(None)
    summary = next((p for k, _, p in items if k == "summary"), None)
    ctx = []
    segment = replace["segment"] if replace else st.get("segment")
    recs = st.get("records", [])
    merged = all_records(pj, st)
    before = (sorted((r for r in merged if r.get("kind") != "log" and r["start"] < replace["start"]),
                     key=lambda r: r["start"]) if replace else merged)
    prev_same = [r for r in before if r.get("segment") == segment]
    if summary or not prev_same:
        if before:
            ctx.append((f"the previous record ({before[-1]['file']})", read_text(pj, before[-1]["file"])))
        if summary:
            ctx.append(("the session's own compaction summary, at the start of this part (written by the working model)", summary))
    else:
        budget = 60000 * CHARS_PER_TOKEN
        chosen = []
        for r in reversed(prev_same):
            t = read_text(pj, r["file"])
            if sum(len(x[1]) for x in chosen) + len(t) > budget and chosen:
                break
            chosen.insert(0, (f"earlier record of this segment ({r['file']})", t))
        ctx.extend(chosen)
    raw_items = [x for x in items if x[0] != "summary"]
    raw_labels = [labels[i] for i in range(len(items)) if items[i][0] != "summary"]
    ts0 = next((ts for _, ts, _ in raw_items if ts), None) or now_iso()
    ts1 = next((ts for _, ts, _ in reversed(raw_items) if ts), None) or ts0
    tok = sum(est(x) for x in raw_items)
    n_img = sum(1 for k, _, p in raw_items if k == "result" for x in p["parts"] if isinstance(x, dict) and x.get("type") == "image")
    info = (f"{title or 'session'}: {local(ts0)} to {local(ts1)}, about {tok // 1000}k tokens, "
            f"{sum(1 for k, _, _ in raw_items if k in ('user', 'other'))} user message(s), "
            f"{sum(1 for k, _, _ in raw_items if k == 'reply')} report(s) to the user, "
            f"{sum(1 for k, _, _ in raw_items if k == 'progress')} progress note(s), "
            f"{sum(1 for k, _, _ in raw_items if k == 'act')} act(s), "
            f"{sum(1 for k, _, _ in raw_items if k == 'call')} tool call(s), {n_img} image(s)")
    raw_items = drop_own_reads(raw_items)
    # the summarizer's own words, beside the verbatim texts: in proportion to what this part holds (own reads dropped)
    budget = max(60, int(sum(est(x) for x in raw_items) * pj.cfg["words_per_1k"] / 1000))
    seen = st.setdefault("seen", {})
    fresh = {}
    me = f"{pj.cfg['records_dir']}/{replace['file']}" if replace else None
    # written again in place: only what the records before this one hold counts as already recorded
    seen_use = {h: f for h, f in seen.items() if f < me} if replace else seen
    blocks = build_content(raw_items, raw_labels, ctx, info, seen_use, fresh, budget)
    name = replace["file"] if replace else "sessions/" + local(ts0, "%Y-%m-%d_%H%M") + ".md"
    k = 2
    known = set() if replace else {r["file"] for r in recs}
    while name in known:
        name = "sessions/" + local(ts0, "%Y-%m-%d_%H%M") + f"-{k}.md"
        k += 1
    n_dedup = sum(1 for b in blocks if b["type"] == "text" for _ in re.finditer("byte-identical to one already recorded", b["text"]))
    info += f"; {n_dedup} unchanged page(s)/result(s) pointed to earlier records" if n_dedup else ""
    pj.log(f"recording {name}: {info}")
    if os.environ.get("CHRONICLE_DRY"):
        txt = "".join(b.get("text", "") if b["type"] == "text" else "\n[IMAGE]\n" for b in blocks)
        with open(os.path.join(pj.st_dir, "dry_" + os.path.basename(name).replace(".md", ".txt")), "w", encoding="utf-8") as f:
            f.write(txt)
        print(f"DRY {name}: {info}; context {len(ctx)} block(s); input text {len(txt) // 1000}k chars, "
              f"{sum(1 for b in blocks if b['type'] == 'image')} images")
        if not replace:
            recs.append({"file": name, "segment": segment, "start": ts0, "end": ts1, "tokens_in": tok, "chars": 0, "first_user": ""})
            seen.update({h: name for h in fresh})
        return
    out = summarize(pj, blocks, name)
    own = len(re.sub(r"\{\{[TRA]\d+\}\}", " ", out).split())
    pj.log(f"{name}: the summarizer wrote {own} words of its own (budget {budget})")
    header = (f"# Chronicle · {local(ts0)} → {local(ts1, '%H:%M') if local(ts0)[:10] == local(ts1)[:10] else local(ts1)}\n"
              f"- {info}.\n"
              f"- Entries {part[0][0]} … {part[-1][0]}. Written by {pj.cfg['model']} ({pj.cfg['effort']}) at {now_iso()}: "
              f"{own} words of its own (budget {budget}); user messages, reports to the user and acts are verbatim, "
              f"inserted by the program; progress notes are not kept.\n")
    text, rtitle = assemble(out, raw_items, raw_labels, header)
    if "## Carry forward" not in text:
        pj.log(f"{name}: the summarizer wrote no '## Carry forward' section")
    path = os.path.join(pj.rec_dir, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    first_user = next((p if isinstance(p, str) else p.get("text", "") for k, _, p in raw_items if k == "user"), "")
    new = {"file": name, "segment": segment, "start": ts0, "end": ts1, "tokens_in": tok, "chars": len(text),
           "first_user": first_user.strip().replace("\n", " ")[:120], "title": rtitle}
    if replace:
        replace.update(new)
    else:
        recs.append(new)
    st["records"] = recs
    seen.update({h: f"{pj.cfg['records_dir']}/{name}" for h in fresh})
    pj.save(st)


def rerecord(root, tdir, only=None):
    """Write existing transcript records again, in place, from the same transcript entries: after a change to the
    recorder or its prompt. Each record keeps its file name and its entry range (the header's "Entries A … B"); the
    transcript is the newest file in tdir that holds both. A record that fails stays as it was and the run stops."""
    pj = Project(root)
    if not take_lock(pj, 7200):
        print("chronicle: the recorder holds the lock; try again later")
        return 1
    try:
        set_project(pj)
        st = pj.load()
        todo = [r for r in sorted(st.get("records", []), key=lambda r: r["start"]) if r.get("kind") != "log"
                and (not only or r["file"] in only or os.path.basename(r["file"]) in only)]
        files = sorted(glob.glob(os.path.join(tdir, "*.jsonl")), key=os.path.getmtime, reverse=True)
        ends = {}
        for r in todo:
            m = re.search(r"Entries (\S+) … (\S+)\. Written by", read_text(pj, r["file"]))
            if not m:
                raise RuntimeError(f"{r['file']}: no entry range in its header")
            ends[r["file"]] = (m.group(1), m.group(2))
        want = {u for ab in ends.values() for u in ab}
        holds, idxs = {}, {}
        for f in files:  # a cheap look at each file's bytes, once, before any is indexed
            with open(f, "rb") as fh:
                data = fh.read()
            holds[f] = {u for u in want if u.encode() in data}
            del data
        for r in todo:
            old = read_text(pj, r["file"])
            a, b = ends[r["file"]]
            src = None
            for f in files:
                if a not in holds[f] or b not in holds[f]:
                    continue
                if f not in idxs:
                    idx, order, title = index_file(f)
                    idxs[f] = (idx, order, title, main_chain(idx, order))
                idx, order, title, chain = idxs[f]
                if a in idx and b in idx and a in set(chain):
                    src = f
                    break
            if not src:
                raise RuntimeError(f"{r['file']}: no transcript in {tdir} holds its entries {a} … {b}")
            idx, order, title, chain = idxs[src]
            fpos = {u: i for i, u in enumerate(order)}
            on = set(chain)
            side = {u for u in order if u not in on and idx[u][2] == "user" and idx[u][3] in on}
            calls, items = {}, []
            for u in sorted((u for u in on | side if fpos[a] <= fpos[u] <= fpos[b]), key=fpos.get):
                e = read_entry(src, idx[u][0], idx[u][1])
                if u in side:
                    c = (e.get("message") or {}).get("content")
                    if not (isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c)):
                        continue
                items += items_of(e, calls)
            was = re.search(r"(\d+) user message\(s\).*?(\d+) tool call\(s\), (\d+) image\(s\)", old)
            n_now = (sum(1 for k, _, _ in items if k in ("user", "other")), sum(1 for k, _, _ in items if k == "call"),
                     sum(1 for k, _, p in items if k == "result" for x in p["parts"]
                         if isinstance(x, dict) and x.get("type") == "image"))
            if was and tuple(int(x) for x in was.groups()) != n_now:
                raise RuntimeError(f"{r['file']}: the entries found ({n_now[0]} user messages, {n_now[1]} tool calls, "
                                   f"{n_now[2]} images) are not the ones it was written from ({', '.join(was.groups())})")
            print(f"rerecord {r['file']} from {os.path.basename(src)}", flush=True)
            write_part(pj, st, items, [(a,), (b,)], title, replace=r)
            pj.save(st)
        rebuild(pj)
        return 0
    finally:
        drop_lock(pj)


OWN = re.compile(r"(runs|docs)[\\/]+chronicle([\\/]|$)", re.I)


def drop_own_reads(items):
    """The session's reads of its own chronicle (the page images, or records rendered by textimg) are not sent again:
    their content is the earlier records. A one-line marker stays in their place."""
    # only Read calls on the chronicle's pages or records, and on page images textimg rendered from a chronicle record
    # (a Bash result is kept whole: a search or a status line that merely names the chronicle is real work)
    own, out = set(), []
    pages = set()
    for k, ts, p in items:
        if k == "call":
            inp = p["input"] if isinstance(p["input"], dict) else {}
            fp = str(inp.get("file_path", ""))
            if p["name"] == "Read" and fp and (OWN.search(fp) or os.path.normcase(fp) in pages):
                own.add(p["id"])
        elif k == "result":
            for x in p["parts"]:
                t = x if isinstance(x, str) else (x.get("text", "") if isinstance(x, dict) else "")
                head = re.match(r"textimg: (.+?) \|", t)
                if head and OWN.search(head.group(1)):
                    pages.update(os.path.normcase(m.group(1)) for m in re.finditer(r"^PAGE (\S+)", t, re.M))
            if p["id"] in own:
                p = {"id": p["id"], "error": p["error"], "parts": ["[the session read its own chronicle (its memory of "
                     "earlier parts) here; that content is the earlier records and is not sent again]"]}
        out.append((k, ts, p))
    return out


def read_text(pj, name):
    try:
        return open(os.path.join(pj.rec_dir, name), encoding="utf-8").read()
    except OSError:
        return ""


# ---------------------------------------------------------------- now.md
def condensed(text):
    """User messages and written acts (verbatim) and the carried-forward list of a record."""
    out = []
    lines = text.split("\n")
    i = 0
    while i < len(lines):
        if re.match(r"\*\*\[(T\d+\] (User|Message from another session)|A\d+\] Act)", lines[i]):
            out.append(lines[i])
            i += 1
            while i < len(lines) and lines[i].startswith(">"):
                out.append(lines[i])
                i += 1
            out.append("")
            continue
        i += 1
    m = re.search(r"^## Carry forward\s*\n(.*?)(?=^## |\Z)", text, re.S | re.M)
    if m:
        out.append("Carried forward:")
        out.append(m.group(1).strip())
    if not out and text.startswith("# Chronicle (from the lab log)"):
        # a record copied from the lab log has no [T#] blocks or carried list: its entry headings stand for it, less
        # the wakings and the rereads (bookkeeping: what they read is in the pages)
        heads = [l[3:] for l in text.split("\n") if l.startswith("## ")]
        keep = [h for h in heads if not LOG_ROUTINE.match(h)]
        left = f"; {len(heads) - len(keep)} waking and reread entries not listed" if len(keep) < len(heads) else ""
        out = [f"Entries (headings; the full text is in the record{left}):"] + ["- " + h for h in keep]
    return "\n".join(out).strip()


LOG_ROUTINE = re.compile(r"\d{4}-\d\d-\d\d(?:, \d\d?:\d\d)?:? (?:A \(|E: (?:the )?reread\b)")


def all_records(pj, st=None):
    """Merge Claude state.json records with tracked docs/chronicle/index.json records,
    deduplicated by file path and sorted strictly by start timestamp."""
    if st is None:
        st = pj.load()
    by_file = {}
    for r in st.get("records", []):
        by_file[r["file"]] = r
    p = os.path.join(pj.rec_dir, "index.json")
    if os.path.isfile(p):
        try:
            data = json.load(open(p, encoding="utf-8"))
            for r in data.get("records", []):
                f = r.get("file")
                if f and f not in by_file:
                    by_file[f] = r
        except Exception:
            pass
    return sorted(by_file.values(), key=lambda r: r["start"])


def rebuild(pj):
    st = pj.load()
    recs = all_records(pj, st)
    cfg = pj.cfg
    rel = cfg["records_dir"].replace("\\", "/")
    # every record can load (log records copied for a stretch the transcript records also cover are index-only); no
    # time window: if all of them fit in budget_tokens they all load in full, otherwise the newest load in full (up to
    # full_tokens) and the older ones condensed, newest first, until the budget is spent, and the rest is index-only
    cand = [r for r in recs if r.get("era") != "transcript"]
    texts = {r["file"]: read_text(pj, r["file"]) for r in cand}
    tok = lambda s: int(len(s) / NOW_CHARS_PER_TOKEN)
    index = [f"- {local(r['start'])} → {local(r['end'], '%H:%M')} · {rel}/{r['file']} · "
             f"{r.get('title') or r.get('first_user') or '(continuing work)'}" for r in recs]
    budget = cfg["budget_tokens"] - tok("\n".join(index)) - 500  # the index and the header count too
    if sum(tok(texts[r["file"]]) for r in cand) <= budget:
        full, cond = list(cand), []
    else:
        full, used = [], 0
        for r in reversed(cand):
            t = tok(texts[r["file"]])
            if full and used + t > cfg["full_tokens"]:
                break
            full.insert(0, r)
            used += t
        cond = []
        for r in reversed([r for r in cand if r not in full]):
            c = condensed(texts[r["file"]])
            if used + tok(c) > budget:
                break
            cond.insert(0, (r, c))
            used += tok(c)
    has_astra = any(r.get("kind") == "astra-evidence" for r in recs)
    has_ext = any(r.get("kind") not in (None, "log", "transcript", "astra-evidence") for r in recs)
    if has_astra or has_ext:
        out = [
            "# Session chronicle (generated by tools/chronicle; do not edit)",
            "",
            "Oldest first, IST. All records live in `docs/chronicle/sessions/` (tracked external entries indexed in "
            "`docs/chronicle/index.json`). Full-transcript records keep user messages, reports to the user and written "
            "acts verbatim, inserted by program; progress notes are summarized.",
        ]
        if has_astra:
            out += [
                "",
                "Records from 2026-12-13 00:29:24 through 2026-12-14 10:08:56 IST (`r001`–`r125`) are Astra project "
                "evidence checkpoints, not verbatim transcripts or compaction boundaries; see `docs/chronicle/index.json` "
                "for hashes, gaps and reply references.",
            ]
        out.append("")
    else:
        out = ["# Session chronicle (generated by tools/chronicle; do not edit)", "",
               "These are records of this session's own transcript, written part by part by a separate model (Opus 5.5) "
               "from the complete raw transcript. User messages, the assistant's reports to the user (what it said when it "
               "stopped; its one-line progress notes on the way to a tool call are not kept) and written acts are "
               "verbatim; between them, short notes on what was done, found and decided, each group opened by its clock "
               "time; a record ends with Carry forward: what it added that must stay known, and where the work stood at "
               "its end. Oldest first; the last record ends where the most "
               "recent recorded part ended. They are the session's memory across compactions: read them as what this "
               "session itself did and was told. Any record's full text is in " + rel + "/ (index at the end).", ""]
    if cond:
        out.append("## Earlier parts: the user's messages and the acts verbatim, and what each part carried forward")
        for r, c in cond:
            out += ["", f"### {local(r['start'])} → {local(r['end'])} ({rel}/{r['file']})", "", c]
        out.append("")
    if full:
        out.append("## Most recent parts in full")
        for r in full:
            t = texts[r["file"]]
            t = re.sub(r"^# ", "### ", t, count=1)
            t = re.sub(r"^## ", "#### ", t, flags=re.M)
            out += ["", t.strip()]
        out.append("")
    out.append("## Index of all records")
    out += index
    text = "\n".join(out) + "\n"
    tmp = os.path.join(pj.rec_dir, "now.md.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    now = os.path.join(pj.rec_dir, "now.md")
    replace_file(tmp, now)
    return len(text)


LOG_HEAD = re.compile(r"^## (\d{4}-\d{2}-\d{2})(?:, (\d{1,2}):(\d{2}))?")
LOG_WAKE = re.compile(r"^## [\d-]+, \d{1,2}:\d{2}: A(?: \(|:| and B)")
LOG_PART = {"later": (12, 0), "evening": (18, 0), "night": (22, 0)}


def log_entries(text):
    """Split a lab log into (heading datetime local, raw text) entries, byte for byte. The text before the first
    heading goes with the first entry; a heading without a clock time takes its date's part of day or the time of the
    entry before it."""
    lines = text.splitlines(keepends=True)
    starts = [i for i, l in enumerate(lines) if l.startswith("## ")]
    out, prev = [], None
    for k, i in enumerate(starts):
        a = 0 if k == 0 else i
        b = starts[k + 1] if k + 1 < len(starts) else len(lines)
        m = LOG_HEAD.match(lines[i])
        when = prev
        if m:
            d = datetime.datetime.strptime(m.group(1), "%Y-%m-%d")
            if m.group(2):
                when = d.replace(hour=int(m.group(2)), minute=int(m.group(3)))
            else:
                word = lines[i][len(m.group(0)):].lstrip(", ").split(":")[0].strip()
                hm = LOG_PART.get(word)
                when = d.replace(hour=hm[0], minute=hm[1]) if hm else (prev if prev and prev.date() == d.date() else d)
                if prev and when < prev:
                    when = prev
        out.append((when, "".join(lines[a:b]), lines[i].rstrip("\n")))
        prev = when
    return out


def import_log(root, log_path, dry=False):
    """Turn the lab log into chronicle records: entries before the first transcript record are copied verbatim, one
    record per stretch between wakings (A entries); entries in the transcript era are kept only if no transcript record
    mentions their stamp. Nothing is rewritten."""
    pj = Project(root)
    if not dry and not take_lock(pj, 7200):
        print("chronicle: the recorder holds the lock; try again later")
        return 1
    try:
        st = pj.load()
        tr = sorted([r for r in st.get("records", []) if r.get("kind") != "log"], key=lambda r: r["start"])
        cut = (datetime.datetime.fromisoformat(tr[0]["start"].replace("Z", "+00:00")).astimezone().replace(tzinfo=None)
               if tr else datetime.datetime.max)
        text = open(log_path, encoding="utf-8").read()
        ents = log_entries(text)
        assert "".join(e[1] for e in ents) == text, "the log's entries do not join back to the file"
        before = [e for e in ents if e[0] is None or e[0] < cut]
        after = [e for e in ents if e[0] is not None and e[0] >= cut]
        # group the entries into stretches that each begin at a waking or a new day. The transcript era's entries are
        # copied too, as index-only records: the transcript records stay what loads, and these keep the log's own text
        # and stamps, which pointers and act stamps resolve against.
        def group(es):
            gs, cur = [], []
            for e in es:
                if cur and (LOG_WAKE.match(e[2]) or (e[0] and cur[0][0] and e[0].date() != cur[-1][0].date())):
                    gs.append(cur)
                    cur = []
                cur.append(e)
            if cur:
                gs.append(cur)
            return gs
        groups, late = group(before), group(after)
        new = []
        utc = lambda dt: dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        note = ("- The lab log's own entries for this stretch, copied verbatim from docs/log.md (written at the time by the "
                "working model; not made from the transcript). A pointer \"log <date>, <time>\" resolves to the heading "
                "\"## <date>, <time>\" below.\n\n")
        for g in groups + late:
            t0, t1 = g[0][0], g[-1][0]
            era = "transcript" if any(g is x for x in late) else "log"
            name = "sessions/" + t0.strftime("%Y-%m-%d_%H%M") + ".md"
            head = (f"# Chronicle (from the lab log) · {t0:%Y-%m-%d %H:%M} → {t1:%Y-%m-%d %H:%M}\n"
                    + (note if era == "log" else note.replace("for this stretch", "for this stretch, a time the transcript "
                       "records also cover (index only: those records are what loads)")))
            body = "".join(e[1] for e in g)
            new.append(({"file": name, "segment": "log", "kind": "log", "era": era, "start": utc(t0), "end": utc(t1),
                         "tokens_in": 0, "chars": len(head) + len(body), "first_user": g[0][2][3:][:120]}, head + body))
        print(f"log: {len(ents)} entries; {len(before)} before the first transcript record ({cut:%Y-%m-%d %H:%M}) in "
              f"{len(groups)} records; {len(after)} in the transcript era in {len(late)} index-only records")
        for r, _ in new[:3] + new[-3:]:
            print(f"  {r['file']}  {r['chars'] // 1000} KB  {r['first_user'][:70]}")
        if dry:
            return 0
        for r, body in new:
            os.makedirs(os.path.join(pj.rec_dir, "sessions"), exist_ok=True)
            with open(os.path.join(pj.rec_dir, r["file"]), "w", encoding="utf-8", newline="") as f:
                f.write(body)
        st = pj.load()
        st["records"] = sorted([r for r in st.get("records", []) if r.get("kind") != "log"] + [r for r, _ in new],
                               key=lambda r: r["start"])
        pj.save(st)
        # verify: the copied bodies join back to the log, byte for byte
        got = "".join(open(os.path.join(pj.rec_dir, r["file"]), encoding="utf-8", newline="").read().split("\n\n", 1)[1]
                      for r, _ in new)
        want = text
        print("verbatim check:", "OK" if got == want else "MISMATCH")
        rebuild(pj)
        return 0 if got == want else 1
    finally:
        if not dry:
            drop_lock(pj)


# ---------------------------------------------------------------- hooks
def title_of(transcript):
    """The session's title: the last custom-title entry near the end of its transcript."""
    title = None
    size = os.path.getsize(transcript)
    with open(transcript, "rb") as fh:
        fh.seek(max(0, size - 8_000_000))
        for raw in fh:
            if b'"custom-title"' in raw[:200]:
                try:
                    title = json.loads(raw).get("customTitle") or title
                except Exception:
                    pass
    return title


def tracked(pj, transcript):
    """Whether this session is one the project records (its title contains title_match; any session if empty)."""
    want = (pj.cfg.get("title_match") or "").lower()
    return not want or want in (title_of(transcript) or "").lower()


def hook():
    """Claude Code hooks: PreCompact and SessionStart (other events are ignored). PreCompact lets the compaction go
    ahead only once every part of the session up to it is recorded; otherwise it blocks it (exit 2, the reason on
    stderr). Nothing else in the session runs the recorder."""
    raw = sys.stdin.buffer.read()
    try:
        inp = json.loads(raw.decode("utf-8") or "{}")
    except Exception as ex:
        return hook_error("PreCompact" if b"PreCompact" in raw else "", f"the hook's input could not be read: {ex}")
    ev = inp.get("hook_event_name", "")
    if ev not in ("PreCompact", "SessionStart"):
        return 0
    try:
        return _hook(inp, ev)
    except Exception as ex:
        import traceback
        return hook_error(ev, "".join(traceback.format_exception(ex))[-1500:])


def resumed_from():
    """The session id the running Claude Code process was started with (--resume ID), read from this hook's
    ancestor processes, or None."""
    pid = os.getpid()
    for _ in range(6):
        try:
            if os.name == "nt":
                out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                      f"$p = Get-CimInstance Win32_Process -Filter 'ProcessId={pid}'; "
                                      f"\"$($p.ParentProcessId)`t$($p.CommandLine)\""],
                                     capture_output=True, text=True, timeout=20, creationflags=NO_WINDOW).stdout.strip()
                ppid, _, cmd = out.partition("\t")
            else:
                ppid = open(f"/proc/{pid}/stat").read().split(")")[-1].split()[1]
                cmd = open(f"/proc/{pid}/cmdline").read().replace("\0", " ")
        except Exception:
            return None
        m = re.search(r"--resume[= ]\"?([0-9a-f-]{36})", cmd or "")
        if m and "claude" in cmd.lower():
            return m.group(1)
        if not ppid.strip().isdigit() or int(ppid) in (0, pid):
            return None
        pid = int(ppid)
    return None


def previous_transcript(sid, folder):
    """The transcript a session continued from when its own file is not written yet: the one its Claude Code
    process was started to resume, else the newest existing one among the earlier ids in the desktop app's record of
    the chat, or None."""
    r = resumed_from()
    if r and os.path.isfile(os.path.join(folder, r + ".jsonl")):
        return os.path.join(folder, r + ".jsonl")
    base = os.path.join(os.environ.get("APPDATA", ""), "Claude", "claude-code-sessions")
    for rec in glob.glob(os.path.join(base, "*", "*", "local_*.json")):
        try:
            with open(rec, encoding="utf-8") as f:
                d = json.load(f)
        except Exception:
            continue
        if d.get("cliSessionId") != sid:
            continue
        for p in reversed(d.get("priorCliSessionIds") or []):
            f = os.path.join(folder, p + ".jsonl")
            if os.path.isfile(f):
                return f
    return None


def hook_error(ev, msg):
    if ev == "PreCompact":
        sys.stderr.write("Chronicle blocked this compaction: " + msg)
        return 2
    sys.stdout.write(json.dumps({"systemMessage": "Chronicle hook error: " + msg}))
    return 0


def _hook(inp, ev):
    root = find_root(inp.get("cwd") or os.getcwd())
    if not root:
        return 0
    pj = Project(root)
    transcript = inp.get("transcript_path") or ""
    if transcript and not os.path.isfile(transcript):
        # the desktop app continues a session into a new transcript (a new session id) and writes that file only
        # after the hooks have run: the work so far is in the transcript the session was resumed from
        prev = previous_transcript(inp.get("session_id", ""), os.path.dirname(transcript))
        if prev:
            pj.log(f"{ev}: {os.path.basename(transcript)} is not written yet; using the session's previous "
                   f"transcript {os.path.basename(prev)}")
            transcript = prev
    if not transcript or not os.path.isfile(transcript):
        if ev == "PreCompact":
            raise RuntimeError(f"the session's transcript ({transcript or 'none given'}) cannot be read")
        return 0
    if not tracked(pj, transcript):
        return 0
    if ev == "PreCompact":
        limit = pj.cfg["precompact_timeout"]
        t_end = time.time() + limit
        p = spawn(["record", transcript, "--final", "--project", pj.root], pj)
        pj.log(f"PreCompact: recording everything up to the compaction (pid {p.pid}); the compaction waits for it")
        while p.poll() is None and time.time() < t_end:
            time.sleep(2)
        if p.poll() is None:
            msg = (f"the record of the work before this compaction is not finished after "
                   f"{f'{limit // 60} min' if limit >= 120 else f'{limit} s'}. The "
                   f"recorder keeps running; compact again once it has ended ({pj.cfg['state_dir']}/log.txt).")
        elif p.returncode != 0:
            fl = pj.load().get("failure") or {}
            msg = (f"recording failed: {fl.get('error') or 'exit code ' + str(p.returncode)} "
                   f"({pj.cfg['state_dir']}/log.txt)")
        else:
            pj.log("PreCompact: everything up to the compaction is recorded; the compaction goes ahead")
            return 0
        pj.log("PreCompact: blocked the compaction: " + msg[:1500])
        sys.stderr.write("Chronicle blocked this compaction: " + msg[:3000])
        return 2
    # SessionStart: only when the context was just emptied. A resumed session (the app restarting it) still holds
    # everything, and being told to reread now.md there doubles it in the context
    if inp.get("source") not in ("compact", "clear"):
        return 0
    recs = all_records(pj)
    if not recs:
        return 0
    if pj.cfg.get("inject") == "images":
        now = os.path.join(pj.rec_dir, "now.md").replace("\\", "/")
        msg = (f"CHRONICLE, your memory of this session before this point: records written by a separate model from "
               f"the complete transcript (user messages verbatim), up to {local(recs[-1]['end'])}; fuller than the "
               f"compaction summary. Before anything else, read ALL of {pj.cfg['records_dir']}/now.md with textimg: "
               f"run `{pj.cfg['textimg'].replace(chr(92), '/')} {now} --max-pages 60` and open every PAGE it prints "
               f"with the Read tool, in one parallel call. For an exact quote or number, Grep {pj.cfg['records_dir']}/ "
               f"(the same records as text).")
    else:
        msg = (f"Chronicle: {pj.cfg['records_dir']}/now.md, loaded through CLAUDE.md, holds this session's own records "
               f"(written from the complete transcript) up to {local(recs[-1]['end'])}: your memory of the work before "
               f"this point, fuller than the compaction summary.")
    sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": msg}}))
    return 0


# ---------------------------------------------------------------- cli
def status(root):
    pj = Project(root)
    st = pj.load()
    recs = all_records(pj, st)
    print(f"project {root}; records {len(recs)} (state {len(st.get('records', []))}); last entry {st.get('last_uuid')}")
    for r in recs[-10:]:
        print(f"  {r['file']}  {local(r['start'])} -> {local(r['end'])}  in ~{r.get('tokens_in', 0) // 1000}k  out {r.get('chars', 0) // 1000}k chars")
    if os.path.exists(pj.lock_path):
        print("  recorder running:", open(pj.lock_path).read())
    if st.get("failure"):
        print(f"  LAST RECORDING FAILED at {st['failure']['at']}: {st['failure']['error'][:400]}")
    now = os.path.join(pj.rec_dir, "now.md")
    if os.path.exists(now):
        print(f"  now.md: {os.path.getsize(now) // 1000} KB, ~{int(os.path.getsize(now) / CHARS_PER_TOKEN) // 1000}k tokens")


def main():
    a = sys.argv[1:]
    if not a or a[0] in ("-h", "--help"):
        print(__doc__)
        return 0
    if a[0] == "hook":
        return hook()
    if a[0] == "record":
        final = "--final" in a
        n = int(a[a.index("--start-segments") + 1]) if "--start-segments" in a else 1
        proj = a[a.index("--project") + 1] if "--project" in a else None
        if "--max-parts" in a:
            MAX_PARTS[0] = int(a[a.index("--max-parts") + 1])
        if "--effort" in a:  # this run only; the project's config stays as it is
            OVERRIDE["effort"] = a[a.index("--effort") + 1]
        frm = a[a.index("--from") + 1] if "--from" in a else None
        return record(a[1], final, n, proj, frm)
    if a[0] == "rerecord":
        if "--effort" in a:
            OVERRIDE["effort"] = a[a.index("--effort") + 1]
        only = []
        if "--only" in a:
            for x in a[a.index("--only") + 1:]:
                if x.startswith("--"):
                    break
                only.append(x.replace("\\", "/"))
        return rerecord(find_root(a[1]) or a[1], a[2], only)
    if a[0] == "import-log":
        return import_log(find_root(a[1]) or a[1], a[2], "--dry" in a)
    if a[0] == "rebuild":
        pj = Project(find_root(a[1]) or a[1])
        print(f"now.md: {rebuild(pj)} chars")
        return 0
    if a[0] == "status":
        status(find_root(a[1] if len(a) > 1 else os.getcwd()) or (a[1] if len(a) > 1 else os.getcwd()))
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    sys.exit(main())
