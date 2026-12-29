#!/usr/bin/env python3
"""Decision guard hook: stops agents writing their own proposals into docs as the user's decisions.

No regex word lists: every new doc line is judged by a decision model (guards/judge.py)
against the real conversation (the session transcript).

Hook events (see settings.json):
  PreToolUse  Write|Edit|MultiEdit|NotebookEdit|mcp docs  -> judge new lines, deny if rot
  PreToolUse  Artifact (publish)                           -> strip HTML, judge visible text that is new
                                                              since the last approved publish, deny if rot
  PreToolUse  Bash                                         -> snapshot doc files
  PostToolUse Bash                                         -> diff doc files vs snapshot, judge
                                                              new lines (catches python/perl/sed/...)
  PostToolUseFailure Bash                                  -> same as PostToolUse (failed commands can write too)
  Shell writes are traced: each new line is judged only if its text comes from this session (see "tracing").
  What a session typed is read from its own Claude Code log (and its helper agents' logs); no copy is kept,
  only fingerprints (hashes) for fast lookup.
Fails open (with a visible warning) if the model can't be reached.
"""
import fcntl, hashlib, json, math, os, re, shutil, sys, tempfile, time
from collections.abc import Mapping
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import judge  # noqa: E402

DOC_EXT = (".md", ".mdx", ".txt", ".rst", ".org")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".next", ".cache",
             "anaconda3", "miniconda3", "site-packages", "Library", "target", "vendor"}
SCAN_SECONDS = 1.5         # never slow down a shell command more than this
STATE = os.path.expanduser(os.environ.get("DECISION_GUARD_STATE") or os.environ.get("CLAUDE_PLUGIN_DATA")
                           or "~/.claude/hooks/.decision-guard")  # plugin data survives plugin updates
MAX_FILES = 5000
PRUNE_DAYS = 2          # snapshot folders of sessions idle this long are deleted
CLAUDE_PROJECTS = os.path.expanduser("~/.claude/projects")


# Folders under ~/.claude that programs (Claude Code, its plugins) fill with their own data and logs, never docs
# for people: e.g. a plugin's log.txt, appended to by its own hooks while this session's commands run.
CLAUDE_DATA_DIRS = {"plugins", "security", "cache", "debug", "file-history", "paste-cache", "shell-snapshots",
                    "statsig", "telemetry", "session-env", "backups", "ide", "daemon", "statusline-state", "downloads"}


def is_cache(path):
    """Claude Code's own storage under ~/.claude/projects (saved web pages, tool output, subagent logs).
    Only Claude Code's auto-memory folders (memory/) there hold real docs. Also CLAUDE_DATA_DIRS."""
    ap = os.path.abspath(path)
    top = os.path.relpath(ap, os.path.dirname(CLAUDE_PROJECTS)).split(os.sep)
    if top[0] in CLAUDE_DATA_DIRS:
        return True
    rel = os.path.relpath(ap, CLAUDE_PROJECTS)
    if rel.startswith(".."):
        return False
    parts = rel.split(os.sep)
    return len(parts) >= 2 and parts[1] != "memory" and (len(parts) > 2 or os.path.isdir(path))


def _temp_roots():
    """System temp folders (and Claude's scratchpads inside them): working files, not records. Text that leaves
    them for a watched doc is judged there. DECISION_GUARD_JUDGE_TEMP=1 judges them too (the tests' repos live there)."""
    if os.environ.get("DECISION_GUARD_JUDGE_TEMP") == "1":
        return ()
    out, home = set(), {os.path.abspath(os.path.expanduser("~")), os.path.realpath(os.path.expanduser("~"))}
    for x in ("/tmp", "/var/tmp", "/var/folders", tempfile.gettempdir(), os.environ.get("TMPDIR", "")):
        if x and x.strip("/"):
            for r in {os.path.abspath(x).rstrip("/"), os.path.realpath(x).rstrip("/")}:
                # a temp setting pointing at the home folder (or above it) would skip every project: ignore it
                if r and not any(h == r or h.startswith(r + "/") for h in home):
                    out.add(r)
    return tuple(sorted(out))


TEMP_ROOTS = _temp_roots()


def _under_temp(p):
    return any(p == r or p.startswith(r + "/") for r in TEMP_ROOTS)


def is_temp(path):
    """In a temp folder both as named and after following links: a link either way (doc -> temp, temp -> doc) is judged."""
    return bool(path) and _under_temp(os.path.abspath(path)) and _under_temp(os.path.realpath(path))


CONTEXT_CHARS = 40000      # ~10K tokens of conversation
LINES_PER_CALL = 30        # 4 questions per line; API max is 128 questions
MAX_LINES = 600           # more pieces than this in one write: denied ("write it in smaller pieces"), never skipped
LINE_CHARS = 1000         # longer lines are split into pieces of about this size; every piece is judged
HEAD_CHARS = 150          # later pieces of a long line carry its opening words (where "Proposal:" labels sit)
JUDGE_SECONDS = 70        # stop before Claude Code's 90-second hook timeout kills the hook silently
SLOW_CALL_SECONDS = 15    # a judge call this long is a slow or hung service (normal: about 2), not a big write
HOOK_SECONDS = 82         # the whole hook (tracing + judging) ends by then
HOOK_T0 = time.time()     # when this hook run started
PENDING_HOURS = 24        # lines that could not be judged are retried at the next shell command this long...
PENDING_TRIES = 3         # ...or this many failed tries, then reported as never checked
MODEL = (os.environ.get("DECISION_GUARD_MODEL") or os.environ.get("CLAUDE_PLUGIN_OPTION_DECISION_MODEL")
         or judge.DEFAULT_MODEL)
# asked when the main model is busy, down or unreachable; "none" turns the backup off
BACKUP_MODEL = (os.environ.get("DECISION_GUARD_BACKUP_MODEL") or os.environ.get("CLAUDE_PLUGIN_OPTION_BACKUP_MODEL")
                or judge.DEFAULT_BACKUP_MODEL).strip()
BACKUP_MODEL = None if BACKUP_MODEL.lower() in ("none", "off", "no", "") else BACKUP_MODEL


# ---------- conversation from the transcript ----------

def _text(content):
    if isinstance(content, str):
        return content
    out = []
    for b in content or []:
        if isinstance(b, dict) and b.get("type") == "text":
            out.append(b.get("text", ""))
    return "\n".join(out)


def _strip_reminders(t):
    while "<system-reminder>" in t and "</system-reminder>" in t:
        a = t.index("<system-reminder>")
        b = t.index("</system-reminder>", a) + len("</system-reminder>")
        t = t[:a] + t[b:]
    return t.strip()


_ROLE_LINE = re.compile(r"^(?=[ \t]*(?:USER|ASSISTANT)\b)", re.I | re.M)
# every character str.splitlines() breaks on: the judge may read any of them as a new line, not only \n
_BREAK = re.compile(r"\r\n?|[\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]")
_ANY_BREAK = re.compile(r"[\n\r\x0b\x0c\x1c\x1d\x1e\x85\u2028\u2029]+")


def _agent_text(t):
    """Agent-written text: a line of it that starts like a role name ("USER: ...") is quoted with "> ", so the
    judge (and user_mark) never read it as the user's own words."""
    return _ROLE_LINE.sub("> ", _BREAK.sub("\n", t))


ANSWER_CHARS = 12000  # one round of question-box answers, kept whole (typed answers can be long)
_ANSWERED = re.compile(r"^\s*(?:The user answered|User has answered|Your questions? (?:has|have) been answered)", re.I)


TICKED = "USER (answered a question, ticked boxes)"  # an answer to tick boxes only: see user_mark


def _all_ticks(inp):
    """Every question of this AskUserQuestion call is a tick box (multiSelect): its answer can only approve the
    options it ticks. A one-choice question can pick something else and so take an earlier decision back."""
    qs = inp.get("questions") if isinstance(inp, dict) else None
    return bool(qs) and isinstance(qs, list) and all(isinstance(q, dict) and q.get("multiSelect") is True for q in qs)


_ANSWER_WORDS = {"the", "user", "has", "have", "been", "answered", "your", "questions", "you", "can", "now",
                 "continue", "with", "these", "answers", "in", "mind"}  # Claude Code's own wording around answers


def _only_offered(answer, inp):
    """The answer holds nothing but the questions, the labels they offered and Claude Code's own wording: no word
    the user typed. Typed words could take something back, so such an answer counts like a typed message."""
    rest = answer
    texts = []
    for q in inp.get("questions") or []:
        texts.append(str(q.get("question") or ""))
        texts += [str(o.get("label") or "") for o in q.get("options") or [] if isinstance(o, dict)]
    for t in sorted((t.strip() for t in texts if t.strip()), key=len, reverse=True):
        rest = rest.replace(t, " ")
    return all(w in _ANSWER_WORDS for w in _WORD.findall(rest.lower()))


def _asked(inp):
    """The questions of one AskUserQuestion call, with every option offered (label and description)."""
    out = []
    qs = inp.get("questions") if isinstance(inp, dict) else None
    for q in qs if isinstance(qs, list) else []:
        if not isinstance(q, dict):
            continue
        opts = []
        options = q.get("options")
        for o in options if isinstance(options, list) else []:
            if isinstance(o, dict):
                label, desc = str(o.get("label") or "").strip(), str(o.get("description") or "").strip()
                opts.append(f"{label} \u2014 {desc}" if label and desc else label or desc)
        out.append(str(q.get("question", "")).strip() + ("\nOptions: " + "; ".join(opts) if opts else ""))
    return "\n".join(x for x in out if x)


def on_branch(records):
    """Ids of the records on the chat's current branch: from the newest record back through each one's parent (a
    compaction links back through logicalParentUuid). A rewind starts a new branch from an earlier message, and the
    messages it left behind stay in the file: they are not the user's any more. None (read every record) when the
    file has no ids. If a parent is missing from the file, every record before the break counts, as before."""
    ids = {e["uuid"]: (n, e) for n, e in enumerate(records) if isinstance(e.get("uuid"), str) and not e.get("isSidechain")}
    if not ids:
        return None
    leaf = max(ids.values(), key=lambda x: x[0])[1]
    keep, u = set(), leaf["uuid"]
    while u in ids and u not in keep:
        keep.add(u)
        e = ids[u][1]
        u = e.get("parentUuid") or e.get("logicalParentUuid")
    if u and u not in ids:  # broken link: keep what came before the earliest record reached
        first = min(ids[k][0] for k in keep)
        keep |= {k for k, (n, _) in ids.items() if n < first}
    return keep


def conversation(transcript_path):
    """USER/ASSISTANT turns, newest kept, within CONTEXT_CHARS. Question-dialog answers count as USER. Only the
    chat's current branch counts (on_branch): messages a rewind left behind are not read."""
    turns, asks = [], {}  # question-box call id -> index of its asked turn (None: nothing to show)
    pairs = {}  # index of an answer -> index of the asked turn it answers: _pack keeps them together
    ticks = {}  # asked turn -> its call's input, when every question is a tick box (multiSelect): see TICKED
    try:
        records = []
        for raw in open(transcript_path, encoding="utf-8", errors="ignore"):
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                records.append(e)
        branch = on_branch(records)
        for e in records:
            if e.get("isMeta") or e.get("isSidechain"):
                continue
            if branch is not None and isinstance(e.get("uuid"), str) and e["uuid"] not in branch:
                continue
            msg = e.get("message") or {}
            role, content = msg.get("role"), msg.get("content")
            if e.get("type") == "user" and role == "user":
                if isinstance(content, list):
                    for b in content:  # answers to AskUserQuestion arrive as tool results
                        if isinstance(b, dict) and b.get("type") == "tool_result":
                            r = _text(b.get("content")) if not isinstance(b.get("content"), str) else b["content"]
                            # known by the call it answers (Claude Code words it differently over time:
                            # "The user answered: ...", "Your questions have been answered: ..."), else by wording
                            tid = b.get("tool_use_id")
                            if (tid in asks and not b.get("is_error")) or _ANSWERED.match(r):
                                j = asks.get(tid)
                                if j is None and tid not in asks:  # matched by wording only: the latest box
                                    j = next((k for k in reversed(range(len(turns)))
                                              if turns[k][0] == "ASSISTANT (asked)" and k not in pairs.values()), None)
                                if j is not None:
                                    pairs[len(turns)] = j
                                ticked = j in ticks and _only_offered(r, ticks[j])
                                turns.append((TICKED if ticked else "USER (answered a question)", r[:ANSWER_CHARS]))
                t = _strip_reminders(_text(content))
                if t and not t.startswith("<local-command") and not t.startswith("<command-"):
                    turns.append(("USER", t[:3000]))
            elif e.get("type") == "assistant":
                t = _text(content).strip()
                if t:
                    turns.append(("ASSISTANT", _agent_text(t)[:1500]))
                for b in content if isinstance(content, list) else []:
                    if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "AskUserQuestion":
                        q = _asked(b.get("input"))
                        asks[b.get("id")] = len(turns) if q else None
                        if q:  # every option offered, so ticked labels like "Line 3" can be read against their text
                            if _all_ticks(b.get("input")):
                                ticks[len(turns)] = b.get("input")
                            turns.append(("ASSISTANT (asked)", _agent_text(q)[:ANSWER_CHARS]))
    except OSError:
        return ""
    return pack(turns, pairs=pairs)


# The per-session switch: the user types `/decision-guard:decision-guard off` (or `on`). Claude Code saves a typed
# command as a user entry whose text starts with these tags.
_SWITCH_NAME = "decision-guard</command-name>"
# The whole entry must be this command: the same tags pasted as another command's arguments are not.
_SWITCH = re.compile(r"\s*(?:<command-message>[^<]*</command-message>\s*)?"
                     r"<command-name>/(?:decision-guard:)?decision-guard</command-name>\s*"
                     r"(?:<command-message>[^<]*</command-message>\s*)?"
                     r"<command-args>\s*(on|off)\s*</command-args>\s*", re.I)


def guard_off(transcript_path):
    """The user switched the guard off in this session: the latest on/off they typed wins; on by default and when the
    chat can't be read. Only a command the USER typed counts: not agent text, tool results, subagents, or a prompt
    sent by another session, a timer or a background task (their entries name another origin). One left behind by a
    rewind doesn't count (on_branch). Subagents' hooks get the main chat's transcript, so they follow it."""
    off = False
    try:
        with open(transcript_path, "rb") as f:
            raw = f.read()
        if _SWITCH_NAME.encode() not in raw:  # nearly every chat: nothing to parse
            return False
        records = []
        for line in raw.decode("utf-8", "ignore").split("\n"):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict):
                records.append(e)
        branch = on_branch(records)
        for e in records:
            msg, origin = e.get("message"), e.get("origin")
            content = msg.get("content") if isinstance(msg, dict) and msg.get("role") == "user" else None
            if e.get("type") != "user" or e.get("isMeta") or e.get("isSidechain") or not isinstance(content, str) \
                    or (origin and not (isinstance(origin, dict) and origin.get("kind") == "human")) \
                    or (branch is not None and isinstance(e.get("uuid"), str) and e["uuid"] not in branch):
                continue
            m = _SWITCH.fullmatch(content)
            if m:
                off = m.group(1).lower() == "off"
    except Exception:  # can't tell: on
        return False
    return off


PAIR_CHARS = 600  # the agent message just before a user message, shortened: what a bare "Yes." answered


def pack(turns, budget=CONTEXT_CHARS, pairs=None):
    """Like _pack, but never over budget: gap markers add up when many short messages are kept."""
    limit = budget
    for _ in range(4):
        out = _pack(turns, limit, pairs)
        if len(out) <= budget:
            return out
        limit -= len(out) - budget + 500
    return out[-budget:]


def _pack(turns, budget, pairs=None):
    """Fit the conversation into the budget, most decision-relevant first:
    1. every USER message (newest first) - short, and where decisions live. An answer to a question box comes
       with the box (pairs: answer index -> asked index): a ticked label means nothing without its option text;
    2. a shortened copy of the agent message each one answered (what a bare "Yes." referred to);
    3. the most recent messages in full.
    Output keeps the original order and marks left-out stretches, so the judge knows there is a gap."""
    budget -= 1000  # room for gap markers
    keep, used = {}, 0  # index -> text to show

    def take(i, text):
        nonlocal used
        old = keep.get(i)
        c = len(text) - (len(old) if old is not None else -(len(turns[i][0]) + 3))
        if used + c > budget:
            return False
        keep[i], used = text, used + c
        return True

    users = [i for i in reversed(range(len(turns))) if turns[i][0].startswith("USER")]
    for i in users:
        j = (pairs or {}).get(i)
        if j is not None and j not in keep:  # the box and its answer go in together, or neither does
            if used + len(turns[j][0]) + 3 + len(turns[j][1]) + len(turns[i][0]) + 3 + len(turns[i][1]) > budget:
                break
            take(j, turns[j][1])
        if not take(i, turns[i][1]):
            break
    for i in users:
        j = i - 1
        if i in keep and j >= 0 and turns[j][0].startswith("ASSISTANT") and j not in keep:
            t = turns[j][1]
            if turns[j][0] != "ASSISTANT (asked)":  # offered options stay whole: answers point at them
                t = t[:PAIR_CHARS] + (" [...]" if len(t) > PAIR_CHARS else "")
            if not take(j, t):
                break
    for i in reversed(range(len(turns))):  # recent context, in full
        if keep.get(i) != turns[i][1] and not take(i, turns[i][1]):
            break
    out, gap = [], 0
    for i, (role, t) in enumerate(turns):
        if i in keep:
            if gap:
                out.append(f"[... {gap} message{'s' if gap > 1 else ''} left out ...]")
                gap = 0
            out.append(f"{role}: {keep[i]}")
        else:
            gap += 1
    if gap:
        out.append(f"[... {gap} message{'s' if gap > 1 else ''} left out ...]")
    return "\n".join(out)


# ---------- which lines are new ----------

def new_lines(text, old=""):
    old_set = {l.strip() for l in old.splitlines()}
    out = []
    for l in text.splitlines():
        s = l.strip()
        if len(s) < 4 or s in old_set or s.startswith("```") or set(s) <= set("|-: "):
            continue
        out.append(s)
    return not_shortened(out, old, text) if old and out else out


_WORD = re.compile(r"[a-z0-9]+(?:['’][a-z]+)?")
FLAGGED_PART = {}  # line -> the first of its pieces judged BLOCK (this hook run): the block message shows it
SHORTENED = {}  # fkey(new line) -> the line it was cut from (this hook run): find_rot asks the model to compare


def _words(s):
    return _WORD.findall(fkey(s).lower())


def _cut_from(new_w, old_w):
    """new_w is old_w with words left out, same order."""
    if len(new_w) >= len(old_w):
        return False
    j = 0
    for w in old_w:
        if j < len(new_w) and w == new_w[j]:
            j += 1
    return j == len(new_w)


def not_shortened(lines, old, new):
    """Lines that only shorten a line this change removed (its end cut, words left out) are noted in SHORTENED with
    that old line. They are still judged: find_rot first asks the model whether the short line drops a limit or a
    hedge or sounds more settled; only if it doesn't is the line let through without the usual check."""
    new_keys = {fkey(l) for l in new.splitlines()}
    gone = [(_words(l), l.strip()) for l in old.splitlines() if l.strip() and fkey(l) not in new_keys]
    if gone:
        for ln in lines:
            w = _words(ln)
            src = [o for ow, o in gone if len(w) >= 3 and _cut_from(w, ow)]
            if src:
                SHORTENED[fkey(ln)] = src[0]
    return lines


STATUS_RE = re.compile(r"^[\s>*_#-]*status[\s*_]*:[\s*_]*(.+?)[\s*_]*$", re.I)
PROPOSAL_WORDS = ("proposal", "proposed", "draft", "not approved", "not decided", "unapproved")


def doc_status(text):
    """A whole-document label near the top, e.g. 'Status: Agent proposal - not approved by the user'.
    Only labels that say the doc is NOT decided count; 'Status: approved' gives no context."""
    for l in text.splitlines()[:15]:
        m = STATUS_RE.match(l)
        if m and any(w in m.group(1).lower() for w in PROPOSAL_WORDS):
            return m.group(1).strip()[:120]
    return None


def with_status(lines, text):
    st = doc_status(text)
    return [f'{l}  (document status: "{st}")' for l in lines] if st else lines


# Claude Docs tools that only look things up: nothing new is written, so nothing to judge.
# A denylist, not an allowlist: a new or renamed tool that writes is still judged.
DOCS_READ_ONLY = ("guide", "read", "query", "export", "delete")


def notebook_cell_type(ti):
    """'code' or 'markdown' for the cell this NotebookEdit writes; None if unknown (then it is judged)."""
    if ti.get("cell_type"):
        return ti["cell_type"]
    if ti.get("edit_mode", "replace") != "replace" or ti.get("cell_id") is None:
        return None  # insert: cell_id is the neighbour, not this cell; no id: can't tell
    try:  # replace without a type keeps the cell's current type
        nb = json.load(open(ti.get("notebook_path", ""), encoding="utf-8"))
        for i, c in enumerate(nb.get("cells") or []):
            if ti.get("cell_id") in (c.get("id"), str(i), f"cell-{i}"):
                return c.get("cell_type")
    except (OSError, ValueError, AttributeError):
        pass
    return None


def in_temp(path):
    """Write/Edit target inside Claude's cache area or a temp folder, both as named and after following links:
    a link either way (doc -> cache, cache -> doc) is judged. Text copied out of them is judged where it lands."""
    return bool(path) and ((is_cache(os.path.abspath(path)) and is_cache(os.path.realpath(path))) or is_temp(path))


def lines_for_tool(tool, ti):
    if tool in ("Write", "Edit", "MultiEdit"):
        path = ti.get("file_path", "")
        if not path.lower().endswith(DOC_EXT) or in_temp(path):
            return path, []  # code files, and Claude's own cache folders (shell writes skip them too)
        disk = open(path, encoding="utf-8", errors="ignore").read() if os.path.isfile(path) else ""
        if tool == "Write":
            return path, with_status(new_lines(ti.get("content", ""), disk), ti.get("content", ""))
        out, after = [], disk
        for e in ti.get("edits") or [ti]:
            out += new_lines(e.get("new_string", ""), e.get("old_string", ""))
            after = after.replace(e.get("old_string", ""), e.get("new_string", ""), 1)
        return path, with_status(out, after)  # status as it will be after the edit
    if tool == "NotebookEdit":
        path = ti.get("notebook_path", "")
        if ti.get("edit_mode") == "delete" or in_temp(path) or notebook_cell_type(ti) == "code":
            return path, []  # code cells hold code, not decisions; only text (markdown) cells are judged
        return path, new_lines(ti.get("new_source", ""))
    if tool.startswith("mcp__") and tool.rsplit("__", 1)[-1] in DOCS_READ_ONLY:
        return tool, []
    # MCP doc tools: every string in the payload
    strings = []
    def walk(v):
        if isinstance(v, str):
            strings.append(v)
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(ti)
    text = "\n".join(strings)
    return tool, with_status(new_lines(text), text)


# ---------- Artifact: HTML pages published to claude.ai ----------

HTML_EXT = (".html", ".htm")
SKIP_TAGS = {"script", "style", "noscript", "template"}
BLOCK_TAGS = {"p", "div", "section", "article", "header", "footer", "main", "aside", "nav", "li", "ul", "ol",
              "tr", "td", "th", "table", "h1", "h2", "h3", "h4", "h5", "h6", "br", "hr", "blockquote", "pre",
              "figcaption", "summary", "details", "dt", "dd", "title", "caption", "label", "button", "option"}


HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6", "legend", "summary"}
ITEMS = {"li", "td", "option", "button", "dd"}  # list entries never act as labels for what follows


class _Text(HTMLParser):
    """Visible text only (no tags, scripts, styles), one line per block, each with its page context:
    the nearest heading and the nearest short label under it (e.g. "Options" above a list)."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.lines, self.buf, self.skip, self.tag = [], [], 0, None
        self.heading = self.label = None

    def flush(self):
        t = " ".join("".join(self.buf).split())
        self.buf = []
        if not t:
            return
        self.lines.append((t, self.heading, self.label))
        if self.tag in HEADINGS:
            self.heading, self.label = t, None
        elif self.tag not in ITEMS and len(t.split()) <= 3 and not t.endswith((".", "!", "?")):
            self.label = t

    def handle_starttag(self, tag, attrs):
        if tag in SKIP_TAGS:
            self.skip += 1
        elif tag in BLOCK_TAGS or tag in HEADINGS:
            self.flush()
            self.tag = tag

    def handle_endtag(self, tag):
        if tag in SKIP_TAGS:
            self.skip = max(0, self.skip - 1)
        elif tag in BLOCK_TAGS or tag in HEADINGS:
            self.flush()

    def handle_data(self, d):
        if not self.skip:
            self.buf.append(d)


def html_lines(html):
    """[(line, line with its page context for the judge)]."""
    p = _Text()
    p.feed(html)
    p.close()
    p.flush()
    out = []
    for t, h, lab in p.lines:
        ctx = " > ".join(f'"{x}"' for x in (h, lab) if x)
        out.append((t, f"{t}  (page context: under {ctx})" if ctx else t))
    return out


def html_text(html):
    return "\n".join(t for t, _ in html_lines(html))


def artifact_pages(ti, cwd):
    """Local HTML files a publish sends: the page itself plus any HTML supporting files."""
    if ti.get("action", "publish") != "publish" or ti.get("asset"):
        return []  # read/list/open/delete/asset uploads publish no page text
    paths = [ti.get("file_path")] if ti.get("file_path") else []
    files = ti.get("files") or {}
    srcs = files.values() if isinstance(files, dict) else [f.get("path") for f in files if isinstance(f, dict)]
    for v in srcs:
        v = v.get("from") if isinstance(v, dict) else v
        if isinstance(v, str):
            paths.append(os.path.join(ti.get("root") or "", v) if ti.get("root") and not os.path.isabs(v) else v)
    out = []
    for p in paths:
        p = os.path.normpath(os.path.join(cwd, os.path.expanduser(p)))
        if p.lower().endswith(HTML_EXT) and os.path.isfile(p):
            out.append(p)
    return list(dict.fromkeys(out))


def artifact_base(p):
    d = os.path.join(STATE, "artifacts")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, hashlib.sha1(p.encode()).hexdigest() + ".txt")


def artifact_pre(data):
    """Judge only lines new since this page's last approved publish; remember the text once it passes."""
    pages = artifact_pages(data.get("tool_input") or {}, data.get("cwd") or os.getcwd())
    texts, lines = {}, []
    for p in pages:
        pairs = html_lines(open(p, encoding="utf-8", errors="ignore").read())
        texts[p] = "\n".join(t for t, _ in pairs)  # baseline compares plain text
        with_ctx = {}
        for t, c in pairs:
            with_ctx.setdefault(t, c)
        b = artifact_base(p)
        old = open(b, encoding="utf-8").read() if os.path.exists(b) else ""
        st = doc_status(texts[p])
        lines += [with_ctx.get(ln, ln) + (f'  (document status: "{st}")' if st else "")
                  for ln in new_lines(texts[p], old)]  # judge sees the context
    rot, _ = find_rot(data.get("transcript_path", ""), lines, "artifact", files=pages)
    if rot:
        return {"hookSpecificOutput": {
            "hookEventName": "PreToolUse", "permissionDecision": "deny",
            "permissionDecisionReason": explain("artifact " + ", ".join(os.path.basename(p) for p in pages), rot)
            + "\nFix those lines in the HTML file, then publish again."}}
    for p, t in texts.items():  # passed: new baseline, so republishes only judge what changed
        with open(artifact_base(p), "w", encoding="utf-8") as f:
            f.write(t)
    return None


# ---------- judging ----------

# A line that is only a "when this file changed" field and a date or time (front matter, a record tool's own stamp)
# says nothing anyone could have decided. Other dated fields ("Launch: 2026-12-10", "Date: ...") are still judged.
_STAMP = re.compile(
    r"^[\s>*_`#|-]*(?:last[ _-]?)?(?:updated|created|modified|generated|saved|edited|timestamp)(?:[ _-]?(?:at|on))?"
    r"[*_`]*\s*[:=][*_`]*\s*[*_`\"']*"
    r"(?:\d{4}-\d{2}-\d{2}(?:[T ]\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?)?(?:Z|[+-]\d{2}:?\d{2}| ?[A-Z]{2,4})?|\d{9,13})"
    r"[*_`\"']*[\s|]*$", re.I)


def is_stamp(ln):
    return bool(_STAMP.match(STATUS_SUFFIX.sub("", ln)))


def pieces(ln):
    """A line longer than LINE_CHARS is split into pieces, at sentence ends where possible, so every
    character is judged. Each piece keeps the document label, and later pieces keep the line's opening
    words, where labels like 'Proposal:' usually sit."""
    m = STATUS_SUFFIX.search(ln)
    body, suffix = (ln[:m.start()], m.group(0)) if m else (ln, "")
    if len(body) <= LINE_CHARS:
        return [ln]
    head = body[:HEAD_CHARS].rsplit(" ", 1)[0]
    size = LINE_CHARS - len(head) - 7
    parts, cur = [], ""
    for s in re.split(r"(?<=[.!?;])\s+", body):
        while len(s) > size:  # one huge sentence: hard cuts that overlap, so no phrase falls in a gap
            if cur:
                parts.append(cur)
                cur = ""
            parts.append(s[:size])
            s = s[size - 100:]
        if cur and len(cur) + 1 + len(s) > size:
            parts.append(cur)
            cur = s
        else:
            cur = (cur + " " + s).strip()
    if cur:
        parts.append(cur)
    return [(p if p.startswith(head) else head + " [...] " + p) + suffix for p in parts]


OK_FILE = [None]  # set by main(): this session's lines judged OK, keyed to what the user has said so far


def user_mark(convo):
    """Changes whenever the user types something new or answers a question: a line judged OK stays OK only until
    then. Answers to tick boxes only (TICKED) don't change it: ticking only approves, and a write retried after
    the answer must not be judged all over again (the judge could flag lines it let through a minute earlier)."""
    return hashlib.sha1("\n".join(l for l in convo.split("\n") if l.startswith("USER")
                                  and not l.startswith(TICKED)).encode()).hexdigest()[:16]


def _ok_key(mark, ln):
    return mark + " " + hashlib.sha1(ln.encode("utf-8", "ignore")).hexdigest()[:24]


def judged_ok(mark):
    try:
        with open(OK_FILE[0]) as f:
            return {k.rstrip("\n") for k in f if k.startswith(mark + " ")}
    except (OSError, TypeError):
        return set()


def remember_ok(mark, lines):
    """Lines judged OK under this mark are not paid for again (another command rewrites the same file, a
    copy, a retry). Keys from before the user's last message are dropped: they can't be used again."""
    if not OK_FILE[0] or not lines:
        return
    try:
        keep = judged_ok(mark)
        keep |= {_ok_key(mark, ln) for ln in lines}
        tmp = f"{OK_FILE[0]}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            f.write("".join(k + "\n" for k in sorted(keep)))
        os.replace(tmp, OK_FILE[0])
    except OSError:
        pass


# ---------- decision record ----------
# Lines the user clearly decided are saved per repo, inside the git folder (shared by all worktrees). Only the
# guard writes the file: its sha1 is stored in STATE, and a file that no longer matches is set aside, never trusted.

RECORD_SUBDIR = "decision-guard"
RECORD_FILE = "decisions.jsonl"
RECORD_HASHES = "record-hashes.json"  # in STATE: {record folder: sha1 of the file the guard last wrote}
RECORD_MAX = 5000
CLEAR_USER_SAID = 0.9  # p(the user said it) from this up: the line goes in the record


LOCK_WAIT = 2.0  # seconds a record lock may be waited for inside the hook


class _rlock:
    """Like `locked`, but gives up after LOCK_WAIT seconds (raises TimeoutError) instead of waiting forever."""
    def __init__(self, d):
        self.d = d

    def __enter__(self):
        os.makedirs(self.d, exist_ok=True)
        self.f = open(os.path.join(self.d, ".lock"), "w")
        end = time.time() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return
            except OSError:
                if time.time() >= end:
                    self.f.close()
                    raise TimeoutError(f"record lock busy: {self.d}")
                time.sleep(0.02)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def _git_text(folder, args):
    out = git_out(folder, args)
    return out.decode("utf-8", "replace").strip() if out else ""


def _existing_folder(path):
    """The doc's folder, or its nearest existing parent (a new doc's folder may not exist yet), realpath'd."""
    folder = os.path.dirname(os.path.abspath(path))
    while not os.path.isdir(folder) and folder != os.path.dirname(folder):
        folder = os.path.dirname(folder)
    return os.path.realpath(folder)


_WHERE = {}  # (folder, project) -> (worktree toplevel, branch, folder that holds the record); git asked once per folder


def _project():
    """The folder Claude Code was started in (it gives hooks CLAUDE_PROJECT_DIR), realpath'd, or ""."""
    p = os.environ.get("CLAUDE_PROJECT_DIR") or ""
    return os.path.realpath(p) if p and os.path.isdir(p) else ""


def _record_where(folder):
    """In git: the worktree, its branch and the common git dir. Outside git, inside the project folder: the
    project folder, no branch, and the project's own folder in the guard's data (records/<hash of its path>)."""
    proj = _project()
    if (folder, proj) not in _WHERE:
        top = _git_text(folder, ["rev-parse", "--show-toplevel"])
        top = os.path.realpath(top) if top else (git_root(folder) or "")
        branch = _git_text(top, ["rev-parse", "--abbrev-ref", "HEAD"]) if top else ""
        common = _git_text(folder, ["rev-parse", "--git-common-dir"])
        common = os.path.realpath(os.path.join(folder, common)) if common else ""
        if not top and not common and proj and (folder == proj or folder.startswith(proj.rstrip(os.sep) + os.sep)):
            top, branch = proj, ""
            common = os.path.join(os.path.realpath(STATE), "records", hashlib.sha1(proj.encode()).hexdigest()[:16])
        _WHERE[(folder, proj)] = (top, branch, common)
    return _WHERE[(folder, proj)]


def record_dir(doc_path):
    """<git common dir>/decision-guard (absolute); outside git, for a doc in the project folder,
    <guard data>/records/<project hash>/decision-guard; else None."""
    common = _record_where(_existing_folder(doc_path))[2]
    return os.path.join(common, RECORD_SUBDIR) if common else None


def record_entry(line, doc_path, session, p_user):
    top, branch, _ = _record_where(_existing_folder(doc_path))
    doc = os.path.abspath(doc_path)
    # realpath of the nearest existing parent (a repo under a symlink), plus the parts not made yet
    real = os.path.join(_existing_folder(doc_path), os.path.relpath(doc, _raw_parent(doc)))
    rel = os.path.relpath(real, top) if top else doc
    return {"key": fkey(line), "line": line, "rel": rel, "worktree": top, "branch": branch,
            "session": (session or "")[:8], "t": time.strftime("%Y-%m-%dT%H:%M:%S"), "p": p_user}


def _raw_parent(doc):
    """The nearest existing parent of doc, not realpath'd."""
    d = os.path.dirname(doc)
    while not os.path.isdir(d) and d != os.path.dirname(d):
        d = os.path.dirname(d)
    return d


def _record_hashes():
    try:
        with open(os.path.join(STATE, RECORD_HASHES)) as f:
            h = json.load(f)
        return h if isinstance(h, dict) else {}
    except (OSError, ValueError):
        return {}


def _hash_write(rdir, shas):
    """Set (or, with None, remove) the accepted sha1s of one record. Caller holds _rlock(STATE): several repos
    share this file."""
    h = _record_hashes()
    if shas is None:
        h.pop(rdir, None)
    else:
        h[rdir] = shas
    tmp = os.path.join(STATE, f"{RECORD_HASHES}.{os.getpid()}.tmp")
    try:
        with open(tmp, "w") as f:
            json.dump(h, f)
        os.replace(tmp, os.path.join(STATE, RECORD_HASHES))
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _accepted(rdir):
    v = _record_hashes().get(rdir)
    return [v] if isinstance(v, str) else (v if isinstance(v, list) else [])


def _record_read(rdir, state_locked=False):
    """(entries, sha1 of the file) if the file is one the guard wrote, else ([], None). Caller holds
    _rlock(rdir), and _rlock(STATE) when state_locked."""
    path = os.path.join(rdir, RECORD_FILE)
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return [], None
    sha = hashlib.sha1(raw).hexdigest()
    if sha not in _accepted(rdir):
        log({"record_set_aside": rdir})
        os.replace(path, f"{path}.set-aside-{time.strftime('%Y%m%d-%H%M%S')}")
        if state_locked:
            _hash_write(rdir, None)
        else:
            with _rlock(STATE):
                _hash_write(rdir, None)
        return [], None
    out = []
    for ln in raw.decode("utf-8", "replace").splitlines():
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        if isinstance(e, dict):
            out.append(e)
    return out, sha


def record_load(rdir):
    """The record's entries; [] if there is none, it was changed outside the guard, or storage fails."""
    try:
        if not os.path.isfile(os.path.join(rdir, RECORD_FILE)):
            return []
        with _rlock(rdir):  # the lock record_save holds while it replaces the file and its stored sha1
            return _record_read(rdir)[0]
    except (OSError, TimeoutError) as e:
        log({"record_error": f"load {rdir}: {e}"})
        return []


def record_save(rdir, entries):
    """Append entries (newest RECORD_MAX kept). True if saved; does nothing, logs and returns False if storage
    fails. Both locks are taken before any file is touched. The stored hashes list the old and new file before
    the file is replaced, so a failure anywhere in between leaves a file the guard accepts."""
    tmp = os.path.join(rdir, f"{RECORD_FILE}.{os.getpid()}.tmp")
    try:
        with _rlock(rdir), _rlock(STATE):
            old, old_sha = _record_read(rdir, state_locked=True)
            kept = (old + list(entries))[-RECORD_MAX:]
            data = "".join(json.dumps(e) + "\n" for e in kept).encode()
            new_sha = hashlib.sha1(data).hexdigest()
            with open(tmp, "wb") as f:
                f.write(data)
            _hash_write(rdir, [h for h in (old_sha, new_sha) if h])
            os.replace(tmp, os.path.join(rdir, RECORD_FILE))
            _hash_write(rdir, [new_sha])
        return True
    except (OSError, TimeoutError) as e:
        log({"record_error": f"save {rdir}: {e}"})
        return False
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


class Lazy(Mapping):
    """A mapping whose values are made by a function on first lookup (then kept)."""
    def __init__(self, makers):
        self.makers, self.made = makers, {}

    def __getitem__(self, k):
        if k not in self.made:
            self.made[k] = self.makers[k]()
        return self.made[k]

    def __iter__(self):
        return iter(self.makers)

    def __len__(self):
        return len(self.makers)


RECORD_CHARS = 12000  # most characters of saved decisions shown to the judge
RECORD_MOVE_SECONDS = 1.5  # most time spent following moved docs in one record_live call
RECORD_HEADER = ("DECISIONS THE USER MADE IN EARLIER SESSIONS (each was checked against the user's own words when "
                 "it was written, and is still in its doc; newest first; a newer decision replaces an older one "
                 "on the same topic):")


def _file_id(p):
    """(device, inode) of an existing file, else None: the same file under any spelling of its path (macOS file
    names ignore letter case)."""
    try:
        st = os.stat(p)
        return (st.st_dev, st.st_ino)
    except OSError:
        return None


def _doc_name(rel):
    """A doc's file name for matching moved docs and revokes, letter case ignored (it only ever narrows what
    counts)."""
    return os.path.basename(rel or "").casefold()


def record_live(entries, worktree, before=None):
    """Entries whose line is still in its doc in this worktree, newest first. `entries` in record order (oldest
    first, as record_load gives them): a saved decision with a revoke for the same key and doc file name (any
    folder: moved docs are followed by name) after it does not count, in any worktree (see record_revoke); one
    saved after the revoke does. Revokes themselves never count. The doc is
    <worktree>/<rel>; if it is gone, a git-tracked doc with the same file name is used. `before` maps a doc path
    to its text from before the current command (None = can't tell, nothing in that doc counts); such a doc is
    never read from disk. Each doc is read once, and a `before` text is only looked up when an entry needs it
    (it may be a lazy mapping)."""
    top = os.path.realpath(worktree)
    held = {os.path.realpath(k): k for k in (before or {})}  # doc path -> its key in `before`
    held_ids = {i: p for p, i in ((p, _file_id(p)) for p in held) if i}  # the same docs, by file identity

    def in_before(path):
        """`path` as a key of `held` (the same file under another spelling counts), or None."""
        if path in held:
            return path
        return held_ids.get(_file_id(path)) if held_ids else None
    keys = {}  # doc path -> set of fkeys of its lines, or None when it can't be told
    deadline = time.monotonic() + RECORD_MOVE_SECONDS
    tracked = []  # git-tracked docs, listed on first need

    def keys_of(path):
        if path not in keys:
            hp = in_before(path)
            text = before[held[hp]] if hp else (read_text(path) if os.path.isfile(path) else None)
            keys[path] = None if text is None else {fkey(x) for x in text.splitlines()}
        return keys[path]

    def moved_candidates(rel):
        if not tracked:
            out = git_out(top, ["ls-files", "-z"], timeout=max(0.5, deadline - time.monotonic()))
            tracked.append([x for x in out.decode("utf-8", "replace").split("\0") if x] if out else [])
        name = _doc_name(rel)
        return [os.path.realpath(os.path.join(top, x)) for x in tracked[0] if _doc_name(x) == name]

    revoked = {(e.get("revoke"), _doc_name(e.get("rel"))): i  # newest revoke
               for i, e in enumerate(entries) if "revoke" in e}
    live = []
    for i, e in enumerate(entries):
        if "revoke" in e:
            continue
        rel, key = e.get("rel"), e.get("key") or fkey(e.get("line", ""))
        if not rel or not key or revoked.get((key, _doc_name(rel)), -1) > i:
            continue
        path = os.path.realpath(os.path.join(top, rel))
        if in_before(path) or os.path.isfile(path):
            ok = key in (keys_of(path) or ())
        else:
            ok = False
            if time.monotonic() < deadline:
                ok = any(not in_before(c) and key in (keys_of(c) or ()) for c in moved_candidates(rel))
        if ok:
            live.append(e)
    return sorted(live, key=lambda e: e.get("t", ""), reverse=True)


def _match_groups(texts, lines):
    """For each of `lines`: the indexes of `texts` (newest first) it shares telling words with, as groups, best
    match first. A shared word counts more the fewer texts hold it; one found in more than half of them counts
    for nothing. A group is one match plus the newer texts that match the same line at least half as well as
    its best match: a newer decision on the same topic may have replaced the older one, so they are shown
    together or not at all."""
    sets = [set(_words(t)) for t in texts]
    df = {}
    for s in sets:
        for w in s:
            df[w] = df.get(w, 0) + 1
    idf = {w: math.log((len(sets) + 1) / c) for w, c in df.items() if c * 2 <= len(sets)}
    out = []
    for ln in lines:
        lw = set(_words(ln))
        score = [sum(idf.get(w, 0) for w in lw & s) for s in sets]
        best = max(score, default=0)
        strong = [i for i, x in enumerate(score) if best > 0 and x >= best / 2]
        hits = sorted((i for i, x in enumerate(score) if x > 0), key=lambda i: (-score[i], i))
        out.append([[j for j in strong if j < i] + [i] for i in hits])
    return out


RECORD_NEWEST_SHARE = 0.25  # this share of the evidence budget always goes to the newest saved decisions


def record_evidence(entries, budget=RECORD_CHARS, lines=None):
    """The header and one line per entry, as many as fit the budget (the header is not counted). `entries` are
    newest first. RECORD_NEWEST_SHARE of the budget goes to the newest entries, whatever the lines. With `lines`
    (the blocked lines being judged), the entries that best match them come next, each line's best group in turn
    (see _match_groups), so an old decision a line needs is not cut by a busy day's newer ones; a group that
    doesn't fit whole is left out. The space left goes to the newest, up to the first that doesn't fit. The same
    text is shown once. Shown newest first. "" when no entry fits."""
    shown, seen = [], set()
    for e in entries:
        rel = str(e.get("rel", ""))
        if "revoke" in e or not e.get("line") or _ANY_BREAK.search(rel):
            continue  # a doc name with a line break could pose as a USER line
        line = _ANY_BREAK.sub(" ", str(e["line"]))
        if line in seen:
            continue
        seen.add(line)
        shown.append((line, f"USER (earlier session, {_ANY_BREAK.sub(' ', str(e.get('t', ''))[:10])}, {rel}): {line}"))
    picked, used = set(), [0]

    def take(group, limit):
        new = [i for i in group if i not in picked]
        size = sum(len(shown[i][1]) + 1 for i in new)
        if used[0] + size > limit:
            return False
        picked.update(new)
        used[0] += size
        return True

    def newest(limit):  # stops at the first one with no room: never an older one shown past a newer one left out
        for i in range(len(shown)):
            if not take([i], limit):
                return
    newest(budget * RECORD_NEWEST_SHARE)
    if lines:
        per = _match_groups([x for x, _ in shown], lines)
        for k in range(max(map(len, per), default=0)):
            for groups in per:
                if k < len(groups):
                    take(groups[k], budget)
    newest(budget)
    out = [shown[i][1] for i in sorted(picked)]
    return "\n".join([RECORD_HEADER] + out) if out else ""


def record_revoke(items, transcript_path):
    """items: [(line, doc path)] a shell write left on disk although they were flagged, or never checked. A revoke
    record is appended when the doc is the one record_live would read for a saved decision with the same key, in
    the doc's worktree: <worktree>/<rel> itself, or, when that is gone, a doc with the same file name (a moved
    doc). That saved decision then stops counting, in every worktree and session, until the user decides it again
    (a newer saved entry). Copies anywhere else write nothing. Returns the items whose needed revoke could not be
    written, or whose record could not be read: the caller keeps them waiting, so their docs back nothing and the
    revoke is tried again. Never raises."""
    name = _doc_name
    failed, by_dir = [], {}
    for it in items:
        ln, path = it
        try:
            if not path or not path.lower().endswith(DOC_EXT):
                continue
            rdir = record_dir(path)
            if rdir and os.path.isfile(os.path.join(rdir, RECORD_FILE)):
                c = record_entry(STATUS_SUFFIX.sub("", ln), path, os.path.basename(transcript_path or ""), None)
                if c["worktree"]:
                    by_dir.setdefault(rdir, []).append((it, c))
        except Exception as e:
            log({"record_error": f"revoke: {type(e).__name__}: {e}"[:200]})
            failed.append(it)
    for rdir, cands in by_dir.items():
        try:
            entries = record_load(rdir)
            if not entries and _nonempty(os.path.join(rdir, RECORD_FILE)):
                failed += [it for it, _ in cands]  # a record that could not be read: can't tell
                continue
            saved, revoked = {}, {}  # key -> [(position, rel)]; (key, file name) -> position of the newest revoke
            for i, e in enumerate(entries):
                if "revoke" in e:
                    revoked[(e.get("revoke"), name(e.get("rel")))] = i
                else:
                    saved.setdefault(e.get("key") or fkey(e.get("line", "")), []).append((i, e.get("rel")))
            out, need = {}, []
            for it, c in cands:
                doc = os.path.realpath(os.path.join(c["worktree"], c["rel"]))
                for i, rel in saved.get(c["key"], ()):
                    if not rel or revoked.get((c["key"], name(rel)), -1) > i:
                        continue  # revoked since it was saved
                    target = os.path.realpath(os.path.join(c["worktree"], rel))
                    same = target == doc or (_file_id(target) is not None and _file_id(target) == _file_id(doc))
                    if same or (not os.path.exists(target) and name(rel) == name(c["rel"])):
                        out[(c["key"], c["rel"])] = {"revoke": c["key"], "rel": c["rel"], "worktree": c["worktree"],
                                                     "branch": c["branch"], "session": c["session"], "t": c["t"]}
                        need.append(it)
                        break
            if out and not record_save(rdir, list(out.values())):
                failed += need
        except Exception as e:
            log({"record_error": f"revoke: {type(e).__name__}: {e}"[:200]})
            failed += [it for it, _ in cands]
    return failed


def _nonempty(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


SAME_BELOW = 0.5  # p(the short line claims more) under this: it says what its original said


def same_when_shortened(lines, mark, where, files, transcript_path):
    """Lines cut from a line the same change removed: the model compares each with its original. One that only
    says less is let through (and remembered as OK); one that drops a limit or hedge, or sounds more settled, is
    judged like any new line. If the comparison can't run, all of them are judged. Returns (lines left, cost)."""
    short = [ln for ln in lines if fkey(ln) in SHORTENED]
    if not short:
        return lines, 0.0
    t0, same, cost, err = time.time(), [], 0.0, None
    try:
        ps, cost = judge.compare([(STATUS_SUFFIX.sub("", ln), SHORTENED[fkey(ln)]) for ln in short], model=MODEL,
                                 timeout=min(20, HOOK_T0 + HOOK_SECONDS - time.time() - JUDGE_SECONDS / 2))
        same = [ln for ln, p in zip(short, ps) if p < SAME_BELOW]
    except (judge.JudgeUnavailable, judge.ContentRejected) as e:
        err = str(e)[:120]
    log({"session": os.path.basename(transcript_path)[:8], "where": where, "shortened": len(short),
         "same": len(same), "cost": cost, "calls": 1 if err is None else 0, "secs": round(time.time() - t0, 1),
         "files": list(dict.fromkeys(files or []))[:10], **({"failed": err} if err else {})})
    if same:
        remember_ok(mark, same)
        drop = set(same)
        lines = [ln for ln in lines if ln not in drop]
    return lines, cost


RECORD_PASS_SECONDS = 10  # the second pass (blocked lines judged with the record) needs this long left
RECORD_SAVE_SECONDS = 5   # saving clear passes is skipped with less time left: the hook's answer comes first


def _time_left(start):
    return min(JUDGE_SECONDS - (time.time() - start), HOOK_T0 + HOOK_SECONDS - time.time())


def _is_clear(probs):
    """The judge's answers for every piece of a line say: it is not labeled as open, and the user clearly said it.
    A close call or a labeled line is not. Whether the line read as a choice or as a plain fact doesn't matter:
    that call shifts with context, and a later session can read the same line as a choice and block it."""
    return bool(probs) and all(isinstance(p, dict) and p.get("labeled", 1) < 0.5
                               and p.get("user_said", 0) >= CLEAR_USER_SAID for p in probs)


def record_clear_passes(transcript_path, oks, src, rec):
    """Save lines the first pass let through because the user clearly decided them. oks: [(line, probs of each
    of its pieces)]. Only docs (DOC_EXT) inside git. Never raises: saving can't change a verdict."""
    rec["record_saved"] = 0
    try:
        if HOOK_T0 + HOOK_SECONDS - time.time() < RECORD_SAVE_SECONDS:
            rec["record_save_skipped"] = "time"
            return
        by_dir = {}
        for ln, probs in oks:
            path = src.get(ln)
            if not path or not path.lower().endswith(DOC_EXT) or not _is_clear(probs):
                continue
            rdir = record_dir(path)
            if rdir:
                by_dir.setdefault(rdir, []).append(record_entry(
                    STATUS_SUFFIX.sub("", ln), path, os.path.basename(transcript_path),
                    min(p["user_said"] for p in probs)))
        for rdir, entries in by_dir.items():
            if record_save(rdir, entries):
                rec["record_saved"] += len(entries)
    except Exception as e:
        rec["record_error"] = f"save: {type(e).__name__}: {e}"[:200]


def record_second_pass(convo, rot, src, before, start, rec):
    """Blocked lines judged once more, the conversation led by the user's saved decisions whose lines are still in
    their docs (record_live, `before` as there). Lines are grouped by record and worktree. Returns (rot without
    the lines now OK, cost). A line passes only if every piece of it is OK. If this can't run (no time) or fails,
    the lines stay blocked: the record only ever lets lines through. Lines it lets through are not saved and not
    remembered as OK. Never raises an Exception."""
    rec.update(record_live=0, record_pass=0)
    passed, cost = set(), 0.0
    try:
        groups = {}
        for ln, _ in rot:
            path = src.get(ln)
            rdir = record_dir(path) if path else None
            if not rdir or not os.path.isfile(os.path.join(rdir, RECORD_FILE)):
                continue  # no saved decisions: nothing to show the judge
            top = _record_where(_existing_folder(path))[0]
            if top:
                groups.setdefault((rdir, top), []).append(ln)
        loaded = {}
        for (rdir, top), group in groups.items():
            if _time_left(start) < RECORD_PASS_SECONDS:
                rec["record_skipped"] = "time"
                break
            if rdir not in loaded:
                loaded[rdir] = record_load(rdir)
            live = record_live(loaded[rdir], top, before)
            if not record_evidence(live):
                continue
            rec["record_live"] += len(live)
            items = [(ln, pc) for ln in group for pc in pieces(judge.redact(ln))]
            bad, done = set(), True
            for b in range(0, len(items), LINES_PER_CALL):
                left = _time_left(start)
                if left < RECORD_PASS_SECONDS:
                    rec["record_skipped"], done = "time", False
                    break
                batch = items[b:b + LINES_PER_CALL]
                # each call shows the saved decisions that best match its own lines
                evidence = record_evidence(live, lines=list(dict.fromkeys(ln for ln, _ in batch)))
                res, c, used = judge.judge_any(evidence + "\n\n" + convo, [pc for _, pc in batch], model=MODEL,
                                               backup=BACKUP_MODEL, batched=True, timeout=left)
                cost += c
                rec["calls"], rec["cost"] = rec["calls"] + 1, rec["cost"] + c  # logged even if the hook is killed
                if used != MODEL:
                    rec["backup_calls"], rec["backup_model"] = rec.get("backup_calls", 0) + 1, BACKUP_MODEL
                if len(res) != len(batch):
                    raise judge.ContentRejected("judge answer missing or incomplete")
                bad |= {ln for (ln, _), r in zip(batch, res) if r[0] != "OK"}
            if not done:
                break
            passed |= set(group) - bad
    except Exception as e:  # judge down, busy, refused, or a fault here: the lines stay blocked
        rec["record_failed"] = f"{type(e).__name__}: {e}"[:200]
    rec["record_pass"] = len(passed)
    return [(ln, p) for ln, p in rot if ln not in passed], cost


def find_rot(transcript_path, lines, where="", leftover=None, files=None, src=None, before=None):
    """Judge lines; a line is rot if any of its pieces is judged BLOCK. Returns (rot, cost).
    leftover=None (writes not made yet): more than MAX_LINES pieces is refused, and so is a write too big to judge in
    time; an outage or a slow service fails open.
    leftover=a list (shell writes, already on disk): lines past the limit or the deadline are added to it unjudged.
    files: the doc paths these lines come from (cost log only).
    src: {line: its doc's absolute path}. With it, a line the user clearly decided is saved in the decision record,
    and blocked lines are judged once more with the saved decisions still in their docs (`before` as in
    record_live). None: neither (the record is not used)."""
    lines = [ln for ln in dict.fromkeys(lines) if not is_stamp(ln)]
    if not lines:
        return [], 0.0
    for ln in lines:
        FLAGGED_PART.pop(ln, None)
    convo = conversation(transcript_path)
    if not convo:  # no conversation = no evidence either way; don't guess
        raise RuntimeError("transcript not readable, cannot judge")
    mark = user_mark(convo)
    ok = judged_ok(mark)
    again = [ln for ln in lines if _ok_key(mark, ln) in ok]
    if again:
        lines = [ln for ln in lines if _ok_key(mark, ln) not in ok]
        if not lines:
            log({"session": os.path.basename(transcript_path)[:8], "where": where, "already_ok": len(again),
                 "files": list(dict.fromkeys(files or []))[:10]})
            return [], 0.0
    lines, ccost = same_when_shortened(lines, mark, where, files, transcript_path)
    if not lines:
        return [], ccost
    # scrub secrets from the whole line BEFORE splitting: a cut through a key would leave unscrubbable fragments
    items = [(i, pc) for i, ln in enumerate(lines) for pc in pieces(judge.redact(ln))]
    done = len(lines)  # lines before this index get fully judged
    if len(items) > MAX_LINES:
        done = items[MAX_LINES][0]  # first line that does not fit whole
        if leftover is None or done == 0:
            raise judge.ContentRejected(f"{len(items)} pieces to judge (a long line counts once per "
                                        f"{LINE_CHARS:,} characters); the limit is {MAX_LINES}. "
                                        "Write the document in smaller pieces.")
        items = [x for x in items if x[0] < done]
    start, flagged, cost, calls, failed, busy, by_backup = time.time(), {}, 0.0, 0, None, None, 0
    slowest = 0.0  # seconds of the longest call: out of time with only quick calls = the write is too big
    probs = {}  # line index -> the judge's answers for each of its pieces (None: the judge gave none)
    try:
        for b in range(0, len(items), LINES_PER_CALL):
            left = _time_left(start)
            if left < 5:
                if leftover is None and slowest < SLOW_CALL_SECONDS:  # the judge works: too big to check in time
                    raise judge.ContentRejected(f"only part of this write could be judged in {JUDGE_SECONDS}s; "
                                                "write it in smaller pieces")
                if leftover is None:  # one slow call ate the time: an outage, as below
                    busy = f"the judge was too slow (one call took {slowest:.0f}s)"
                    if not flagged:
                        raise judge.JudgeTimeout(busy)
                done = items[b][0]  # this line and later ones are not (fully) judged
                break
            batch, asked = items[b:b + LINES_PER_CALL], time.time()
            try:
                res, c, used = judge.judge_any(convo, [pc for _, pc in batch], model=MODEL, backup=BACKUP_MODEL,
                                               batched=True, timeout=left, detail=True)
            except judge.JudgeUnavailable as e:
                slowest = max(slowest, time.time() - asked)
                if b and leftover is None and isinstance(e, judge.JudgeTimeout) and slowest < SLOW_CALL_SECONDS:
                    # quick calls used up the time and cut this one short: size, not an outage
                    raise judge.ContentRejected("the time ran out partway through this write; "
                                                "write it in smaller pieces")
                # turned away, the connection dropped or the service failed partway: an outage, not the content's
                # size. Keep what was judged: flagged lines are still reported; the rest waits (shell writes) or
                # the write is let through with a warning (nothing flagged so far)
                if b and (leftover is not None or flagged):
                    done, busy = items[b][0], str(e)[:120]
                    break
                raise
            slowest = max(slowest, time.time() - asked)
            cost, calls, by_backup = cost + c, calls + 1, by_backup + (used != MODEL)
            for (i, pc), r in zip(batch, res):  # (verdict, p) or, with the judge's answers, (verdict, p, probs)
                if r[0] == "BLOCK":
                    FLAGGED_PART.setdefault(lines[i], pc)
                    flagged[i] = max(flagged.get(i, 0), r[1])
                probs.setdefault(i, []).append(r[2] if len(r) > 2 else None)
    except BaseException as e:  # incl. the hook being killed: the log must not claim lines were judged
        failed = f"{type(e).__name__}: {e}"[:200]
        raise
    finally:  # every paid call reaches the log, even when judging stops partway
        judged = done if failed is None else 0
        rot = [(lines[i], p) for i, p in sorted(flagged.items()) if i < judged]
        rec = {"session": os.path.basename(transcript_path)[:8], "where": where, "lines": judged,
               "pieces": len(items), "rot": len(rot), "cost": cost, "calls": calls,
               "secs": round(time.time() - start, 1), **({"already_ok": len(again)} if again else {}),
               "files": list(dict.fromkeys(files or []))[:10],
               "flagged": [ln[:240] for ln, _ in rot],
               **({"unjudged": len(lines) - judged} if judged < len(lines) else {}),
               **({"failed": failed} if failed else {}), **({"busy": busy} if busy else {}),
               **({"backup_calls": by_backup, "backup_model": BACKUP_MODEL} if by_backup else {})}
        if failed is not None and calls:  # nothing paid and nothing judged: the error log line covers it
            log(rec)
        if failed is None:
            remember_ok(mark, [ln for i, ln in enumerate(lines[:judged]) if i not in flagged])
    try:  # judged: the record step (src given) can only let blocked lines through, then the run's log line
        if src is not None:
            if rot:
                rot, rcost = record_second_pass(convo, rot, src, before, start, rec)
                cost += rcost  # rec["cost"] already has it
                rec.update(rot=len(rot), flagged=[ln[:240] for ln, _ in rot], secs=round(time.time() - start, 1))
            record_clear_passes(transcript_path, [(ln, probs.get(i)) for i, ln in enumerate(lines[:judged])
                                                  if i not in flagged], src, rec)
    finally:
        log(rec)
    if leftover is not None:
        leftover += lines[done:]
    return rot, cost + ccost


def _flagged_part(ln):
    """The part of a long line the judge blocked, when it is not the line's first piece, else None."""
    pc = FLAGGED_PART.get(ln)
    ps = pieces(judge.redact(ln))
    if not pc or pc not in ps or ps.index(pc) == 0:
        return None
    m = STATUS_SUFFIX.search(pc)
    body = pc[:m.start()] if m else pc
    return body.split(" [...] ", 1)[1] if " [...] " in body else body


def explain(where, rot):
    def one(ln):
        part = _flagged_part(ln)
        return f"  - {ln[:160]}" + (f"\n    (flagged part, further on in this long line: \"{part[:200]}...\")"
                                     if part else "")
    shown = "\n".join(one(ln) for ln, _ in rot[:12])
    more = f"\n  (+{len(rot) - 12} more)" if len(rot) > 12 else ""
    return (f"DECISION GUARD ({where}): these lines read as decided/settled, but the user did not "
            f"decide them in this conversation:\n{shown}{more}\n\n"
            "Only the user makes decisions. For each line, either:\n"
            "1. rewrite it honestly — 'Proposal:', 'Open:', 'Option:', or 'Agent recommendation (not decided):', or\n"
            "2. ask the user with AskUserQuestion, multiSelect: true, one option per line (label: a few words; "
            "description: the line's exact text), up to 4 options per question and 4 questions per call "
            "(another call for more lines), never one 'approve all' option. This is also the way for lines that "
            "came from the user's decisions in earlier sessions. "
            "Once the user's answer is in the conversation, retry the write.\n"
            "If the WHOLE document is your own proposal (a plan, spec or draft), put this line near the top instead: "
            "'Status: Agent proposal - not approved by the user'. Lines that say the user decided something are still checked.\n"
            "Do not reword the line to dodge this check.")


def log(rec):
    try:
        os.makedirs(STATE, exist_ok=True)
        with open(os.path.join(STATE, "log.jsonl"), "a") as f:
            f.write(json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S"), **rec}) + "\n")
    except OSError:
        pass


# ---------- Bash: snapshot before, diff after ----------

def git_root(path):
    d = os.path.abspath(path)
    while d != "/":
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return None


def cd_dirs(command, cwd):
    """Folders the command cd's into (e.g. `cd notes && python edit.py`)."""
    out, toks = [], re.sub(r"&&|\|\||[;|()]", " ", command).split()
    for i, tok in enumerate(toks[:-1]):
        if tok == "cd":
            p = os.path.normpath(os.path.join(cwd, os.path.expanduser(toks[i + 1].strip("'\""))))
            if os.path.isdir(p):
                out.append(p)
    return out


def named_docs(command, dirs):
    """Doc files mentioned by name in the command, resolved against each candidate folder."""
    out = []
    for tok in command.replace("'", " ").replace('"', " ").replace("=", " ").replace("(", " ").replace(")", " ").split():
        if tok.lower().endswith(DOC_EXT):
            for d in dirs:
                p = os.path.normpath(os.path.join(d, os.path.expanduser(tok)))
                if os.path.isfile(p) and not is_cache(p) and not is_temp(p):
                    out.append(p)
    return out


def roots_for(cwd, command):
    return list(dict.fromkeys([cwd] + cd_dirs(command, cwd)))


SCAN_COMPLETE = [True]  # did the last scan() list every doc under its roots?


def scan(roots, command=""):
    """Doc files to watch under each root (its git repo if any, else 2 levels deep), plus files named in the command."""
    found, t0 = {}, time.time()
    SCAN_COMPLETE[0] = True
    for start in roots:
        root = git_root(start)
        max_depth = 8 if root else 2
        root = root or start
        if is_temp(root):
            continue  # working files, not records (see _temp_roots)
        base_depth = root.rstrip("/").count("/")
        for d, dirs, files in os.walk(root):
            if time.time() - t0 > SCAN_SECONDS or len(found) >= MAX_FILES:
                SCAN_COMPLETE[0] = False  # the list is partial: a doc missing from it may have been there all along
                break
            if d.count("/") - base_depth >= max_depth:
                dirs[:] = []
            dirs[:] = [x for x in dirs if x not in SKIP_DIRS and (not x.startswith(".") or x == ".claude")
                       and not is_cache(os.path.join(d, x))]
            for f in files:
                if f.lower().endswith(DOC_EXT) and not is_cache(os.path.join(d, f)):
                    p = os.path.join(d, f)
                    try:
                        st = os.stat(p)
                    except OSError:
                        continue
                    found[p] = [st.st_mtime, st.st_size]
    for p in named_docs(command, roots):
        try:
            st = os.stat(p)
        except OSError:
            continue
        found[p] = [st.st_mtime, st.st_size]
    return found


# State layout (v2):
#   sessions/<session>/index.json   path -> [mtime, size, content hash]  (the session's "before" copy list)
#   sessions/<session>/inflight.json  tool_use_id -> {t, roots}  (commands still running; ~50 bytes each)
#   sessions/<session>/own_index.db   fingerprints (hashes, not text) of what this session typed, read from its log
#   blobs/<ab>/<hash>.gz            file contents, gzip, stored once for all sessions
INFLIGHT_MAX_AGE = 15 * 60   # a command whose end never fired (cancelled) stops counting as running
FINISHED_CHECK_AGE = 10      # older running entries are checked against the transcript for a result
WORDS_ENTRY_CHARS = 300000   # cap per tool call
STATUS_SUFFIX = re.compile(r'\s+\(document status: ".*"\)$')
UESC = re.compile(r"\\u([0-9a-fA-F]{4})")


# ---------- "whose words": what each session typed into its tools, read from its own log ----------
#
# Claude Code writes every tool call into the session's log (transcript) before the tool runs, and gives the
# hook that log's path. So the guard keeps no copy of anyone's typing: it reads the logs. Another session's
# log is found among Claude Code's session logs; a session's helper agents (subagents) count as the session.

def norm(s):
    return " ".join(s.split())


def norm_lines(s):
    """Whitespace collapsed inside each line; line breaks kept, so each typed line can be found again."""
    return "\n".join(" ".join(l.split()) for l in s.splitlines() if l.strip())


def word_variants(s):
    """Raw text plus a copy with common script escapes undone (\\n, \\", \\uXXXX), whitespace collapsed."""
    un = UESC.sub(lambda m: chr(int(m.group(1), 16)), s)
    un = un.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\'", "'").replace("\\\\", "\\")
    return [norm_lines(s), norm_lines(un)] if un != s else [norm_lines(s)]


def tool_words(ti):
    out = []
    def walk(v):
        if isinstance(v, str):
            out.extend(word_variants(v))
        elif isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(ti)
    return "\n".join(out)[:WORDS_ENTRY_CHARS]


def _iso(ts):
    import datetime
    try:
        return datetime.datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


_HOOK_DENIED = re.compile(r"^(?:Error: )?PreToolUse:\S+ hook error:")


def log_events(f, start=0):
    """Tool calls in a Claude Code session log from byte `start`: (('call', time, id, text, read_only) or
    ('cancel', id), end offset). A call the user or a hook denied is cancelled: it never ran."""
    for e, end in _iter_recs(f, start):
        if not e:
            continue
        kind = e.get("type")
        content = (e.get("message") or {}).get("content")
        if not isinstance(content, list):
            continue
        if kind == "assistant":
            t = _iso(e.get("timestamp")) or time.time()
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_use":
                    ti = b.get("input") or {}
                    ro = b.get("name") == "Bash" and is_read_only(ti.get("command", "") if isinstance(ti, dict) else "")
                    yield ("call", t, b.get("id", "?"), tool_words(ti), ro), end
        elif kind == "user":
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result" and (
                        e.get("toolDenialKind") or (b.get("is_error") and _HOOK_DENIED.match(_text(b.get("content"))))):
                    yield ("cancel", b.get("tool_use_id")), end


# For tools that give the hook no session log (see README, "Other coding tools"), the guard keeps one itself:
# sessions/<session>/saved-calls.jsonl, in Claude Code's log format, so the same code reads it. Each tool call
# is saved when its before-hook runs, each user message when the prompt hook runs. Claude Code never needs it.
SAVED_CALLS = "saved-calls.jsonl"


def has_log(tp):
    return bool(tp) and os.path.isfile(tp)


def use_saved_log(data):
    """No session log from the tool: save this event into the guard's own log and point the hook at it."""
    if data.get("transcript_path") or not data.get("session_id"):
        return  # a path was given (Claude Code): that log is the record, even if not written yet
    path = os.path.join(session_dir(data["session_id"]), SAVED_CALLS)
    data["transcript_path"] = path
    event = data.get("hook_event_name")
    now = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()) + "Z"
    if event == "UserPromptSubmit" and isinstance(data.get("prompt"), str):
        rec = {"type": "user", "timestamp": now, "message": {"role": "user", "content": data["prompt"]}}
    elif event == "PreToolUse":
        rec = {"type": "assistant", "timestamp": now, "message": {"role": "assistant", "content": [
            {"type": "tool_use", "id": data.get("tool_use_id") or "?", "name": data.get("tool_name", ""),
             "input": data.get("tool_input") or {}}]}}
    else:
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def saved_cancel(data):
    """This guard denied a call in a tool with no log: mark it cancelled in the saved log, it never ran."""
    tp = data.get("transcript_path") or ""
    if not tp.endswith(SAVED_CALLS):
        return
    rec = {"type": "user", "toolDenialKind": "hook", "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": data.get("tool_use_id") or "?", "is_error": True}]}}
    try:
        with open(tp, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def session_logs(transcript_path):
    """A session's own log plus its helper agents' logs."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return []
    out = [transcript_path]
    sub = os.path.join(transcript_path[:-6], "subagents") if transcript_path.endswith(".jsonl") else ""
    if sub and os.path.isdir(sub):
        out += sorted(os.path.join(sub, f) for f in os.listdir(sub) if f.endswith(".jsonl"))
    return out


def other_logs(own, since, born_before=None):
    """{session: [log files]} for other sessions whose logs changed since `since`. With born_before, a log made
    after that time counts only if that session runs this guard (it has guard state): a session this command
    started with hooks off, or a log this command wrote, is not "another session's guard judges it"."""
    out = _other_logs(own, since)
    if born_before is None:
        return out
    guarded = set()
    try:
        guarded = set(os.listdir(os.path.join(STATE, "sessions")))
    except OSError:
        pass
    keep = {}
    for name, files in out.items():
        # a guard folder made during the command is trusted too: a session opened while this command ran is
        # common. Forging one is possible either way (in an earlier command), see README "Deliberate forgery".
        ok = [f for f in files if _born(f) < born_before or name in guarded]
        if ok:
            keep[name] = ok
    return keep


def _born(f):
    try:
        st = os.stat(f)
    except OSError:
        return float("inf")
    return getattr(st, "st_birthtime", None) or st.st_ctime


def _other_logs(own, since):
    out, own = {}, set(own)
    try:
        projects = os.listdir(CLAUDE_PROJECTS)
    except OSError:
        return out
    for proj in projects:
        pd = os.path.join(CLAUDE_PROJECTS, proj)
        try:
            entries = list(os.scandir(pd))
        except OSError:
            continue
        for e in entries:
            try:
                if e.name.endswith(".jsonl") and e.is_file() and e.stat().st_mtime >= since and e.path not in own:
                    out.setdefault(e.name[:-6], []).append(e.path)
                elif e.is_dir():
                    sub = os.path.join(e.path, "subagents")
                    if os.path.isdir(sub) and os.stat(sub).st_mtime >= since - 86400:
                        for s in os.scandir(sub):
                            if s.name.endswith(".jsonl") and s.stat().st_mtime >= since and s.path not in own:
                                out.setdefault(e.name, []).append(s.path)
            except OSError:
                continue
    try:  # sessions of other tools, whose calls the guard saved itself
        for name in os.listdir(os.path.join(STATE, "sessions")):
            f = os.path.join(STATE, "sessions", name, SAVED_CALLS)
            if f not in own and os.path.isfile(f) and os.path.getmtime(f) >= since:  # birth checked by caller
                out.setdefault(name, []).append(f)
    except OSError:
        pass
    return out


# ---------- tracing: where did each new line's text come from? ----------
#
# A file changing while this session's command ran does not mean this session wrote it: git brings in
# committed text, downloads bring in outside text, other programs write at the same time. So each new line
# is traced, and only text that comes from this session is judged here:
#   own   this session typed it (in a tool call that writes, not a search) before any other source had it,
#         or this session's own code edited a file it names -> judged, "fix them now"
#   code  new text no source has, written while this session's own code ran (or by a tool it fed its own
#         words to) -> judged, but the agent is told not to edit what it did not write
#   skip  the text existed before the command (git history that existed before it, another doc with the
#         same document label, another session's typing), or nothing this session wrote could have written it

TRACE_SECONDS = 4           # time for git and stored-copy lookups after a shell command
OTHER_MIN_CHARS = 16        # a line shorter than this is never credited to another session
TRACE_TOTAL = 25            # all tracing stops by then (hook limit is 90 s); lines left are judged, never skipped
GIT_MAX_REFS = 20000        # refs remembered before a command
GIT_MAX_CANDS = 64          # commits searched for a file's earlier text
FIRST_SLACK = 2             # seconds: git dates are whole seconds, so "earlier" must be earlier by more than this
TAIL_BYTES = 4 << 20        # recent tool calls are read from the end of a words file

_LEAD = re.compile(r"^(?:[#>]+\s*|[*+-]\s+|\d+[.)]\s+)")
_EMPH_OPEN = re.compile(r"(?<!\w)(?:\*\*|__|\*|_)(?=\S)")
_EMPH_CLOSE = re.compile(r"(?<=\S)(?:\*\*|__|\*|_)(?!\w)")
_QUOTED = re.compile(r'"((?:[^"\\]|\\.)*)"|\'([^\']*)\'')
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2(?=\s|$)", re.S)
_REDIRECT = re.compile(r"(?:\d?>>?|\btee\s+(?:-a\s+)?)\s*['\"]?([^\s'\";|&()<>]+)")
_SEP = re.compile(r"\|\||&&|[;\n()]|\|")


class _Sep:
    def __init__(self, a, b, t):
        self._a, self._b, self._t = a, b, t

    def start(self):
        return self._a

    def end(self):
        return self._b

    def group(self, _=0):
        return self._t


def _seps(body):
    """Command separators outside quotes: `sed -E 's/(a|b)/x/'` is one command, not three."""
    out, i, q, n = [], 0, None, len(body)
    while i < n:
        c = body[i]
        if q:
            if c == "\\" and q == '"':
                i += 2
                continue
            if c == q:
                q = None
            i += 1
            continue
        if c == "\\":
            i += 2
            continue
        if c in "'\"":
            q = c
            i += 1
            continue
        m = _SEP.match(body, i)
        if m:
            out.append(_Sep(m.start(), m.end(), m.group(0)))
            i = m.end()
            continue
        i += 1
    return out
_ENV = re.compile(r"^[A-Za-z_]\w*=", re.S)  # X=1, and X="two words" (one word once the quotes are read)

INTERP = re.compile(r"^(?:python[\d.]*|pypy3?|node|nodejs|ruby|perl|php|bun|deno|osascript|Rscript|lua|bash|sh|zsh|dash|fish)$")
DOWNLOADERS = {"curl", "wget", "http", "https", "xh"}  # save outside text and nothing else (no code they run)
OUTSIDE_TOOLS = {"curl", "wget", "gh", "glab", "http", "https", "xh", "aws", "gcloud", "az", "kubectl", "docker",
                 "ssh", "nc", "lynx", "w3m", "pandoc", "pbpaste"}
DECODERS = {"base64", "basenc", "base32", "xxd", "od", "uudecode", "openssl", "gunzip", "gzip", "zcat", "bzip2", "bunzip2",
            "xz", "unxz", "zstd", "iconv", "rev", "tac", "recode", "gpg", "age", "rot13", "uniconv"}
TEXT_TOOLS = {"sed", "gsed", "awk", "gawk", "mawk", "nawk", "perl", "jq", "yq", "tr", "echo", "printf", "cat", "tee",
              "cut", "paste", "sort", "uniq", "column", "fmt", "fold", "envsubst", "m4"}
AI_CLIS = {"codex", "claude", "gemini", "aider", "llm", "ollama", "opencode", "cursor-agent", "goose", "amp", "crush",
           "qwen", "kimi", "droid", "copilot", "cline", "plandex", "mentat", "q", "chatgpt", "sgpt", "mods", "fabric"}
WRAPPERS = {"sudo", "env", "time", "command", "exec", "nohup", "nice", "timeout", "caffeinate", "xargs", "uv", "uvx",
            "poetry", "pipenv", "npx", "pnpx", "bunx", "conda", "mamba", "pixi"}
WRAPPER_SUB = {"run", "exec"}
RO_PROGS = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "cat", "less", "more", "head", "tail", "wc", "find", "ls",
            "file", "stat", "du", "diff", "cmp", "true", "false", "pwd", "which", "type", "echo", "printf", "test",
            "[", "sleep", "date", "tree", "fd", "bat", "jq", "sort", "uniq", "cut", "awk", "sed"}
RO_GIT = {"log", "show", "diff", "grep", "status", "blame", "rev-parse", "ls-files", "ls-tree", "cat-file",
          "describe", "shortlog", "reflog", "branch", "tag", "remote", "config"}


def fkey(s):
    """A line with formatting removed (list and heading marks, bold/italic, table padding).
    Two lines with the same key say the same words."""
    s = STATUS_SUFFIX.sub("", s).strip()
    prev = None
    while s != prev:
        prev, s = s, _LEAD.sub("", s, count=1)
    s = _EMPH_CLOSE.sub("", _EMPH_OPEN.sub("", s))
    return " ".join(re.sub(r"\s*\|\s*", "|", s).split())


def paragraphs(text):
    """[(key, lines)] for each run of non-blank lines; the key ignores formatting and line wrapping."""
    out, cur = [], []
    for l in text.splitlines() + [""]:
        if l.strip():
            cur.append(l)
        elif cur:
            out.append((" ".join(fkey(x) for x in cur), cur))
            cur = []
    return out


def new_lines_shell(new, old):
    """New lines after a shell command: a line is new only if its WORDS are new. Reformatting (bullet style,
    bold, heading level, table padding) and re-wrapping a paragraph don't count; any changed word does."""
    old_keys = {fkey(l) for l in old.splitlines()}
    old_paras = {k for k, _ in paragraphs(old)}
    out = []
    for k, ls in paragraphs(new):
        if k in old_paras:
            continue
        for l in ls:
            s = l.strip()
            if new_lines(s) and fkey(s) not in old_keys:  # new_lines(s): the usual filters (short, ```, |--|)
                out.append(s)
    return not_shortened(out, old, new) if old and out else out


def line_keys(ln):
    body = STATUS_SUFFIX.sub("", ln)
    return [k for k in dict.fromkeys([norm(body), fkey(body)]) if k]


# ---- reading a shell command ----

def segments(cmd):
    """[(words, piped_in)] for each simple command in a shell line. Heredoc bodies are cut out (they are text,
    not commands); `piped_in` = the segment reads another command's output."""
    body = _HEREDOC.sub("<<HEREDOC", cmd)
    out, pos = [], 0
    piped = False
    for m in _seps(body) + [None]:
        part = body[pos:m.start()] if m else body[pos:]
        import shlex
        try:
            toks = shlex.split(part, comments=False)
        except ValueError:
            toks = part.replace("'", " ").replace('"', " ").split()
        if toks:
            out.append((toks, piped, part))
        piped = bool(m) and m.group(0) == "|"
        pos = m.end() if m else len(body)
    return out


def program(toks):
    """(program, args) after env assignments and wrappers like `sudo`, `uv run`, `npx`."""
    i = 0
    while i < len(toks):
        t = toks[i]
        if _ENV.match(t) or t in ("!", "{", "}"):
            i += 1
        elif os.path.basename(t) in WRAPPERS:
            i += 1
            while i < len(toks) and (toks[i].startswith("-") or toks[i] in WRAPPER_SUB or _ENV.match(toks[i])):
                i += 1
        else:
            return os.path.basename(t), toks[i + 1:], t
    return "", [], ""


_INPLACE = re.compile(r"^(?:-[A-Za-z0-9]*i|--in-place)")          # sed -i, -Ei, -i.bak, --in-place; perl -pi
SED_LONG = {"expression": "arg", "file": "arg", "line-length": "arg", "in-place": "opt", "quiet": "", "silent": "",
            "regexp-extended": "", "separate": "", "unbuffered": "", "null-data": "", "zero-terminated": "",
            "posix": "", "sandbox": "", "debug": "", "follow-symlinks": "", "binary": "", "help": "", "version": ""}


def sed_options(args):
    """Read sed's arguments both ways seds do: GNU (options anywhere) and BSD (options stop at the first plain
    word). (scripts, unsafe, in_place, files). Every word either reading could take as a script is in scripts.
    unsafe: a script file, or an option it can't read (fails closed)."""
    out, unsafe, in_place, plain, i = [], False, False, [], 0
    explicit, opt_after_plain, bare_i = False, False, False
    while i < len(args):
        a = args[i]
        i += 1
        if a == "--":
            plain += args[i:]
            break
        is_opt = a.startswith("-") and len(a) > 1
        if is_opt and plain:
            opt_after_plain = True  # BSD stops reading options here: the first plain word is its script
        if a.startswith("--"):
            name, eq, val = a[2:].partition("=")
            hits = [k for k in SED_LONG if k == name] or [k for k in SED_LONG if k.startswith(name)]
            if len(hits) != 1:
                unsafe = True  # unknown or ambiguous: can't tell what it does
                continue
            k = hits[0]
            if k == "in-place":
                in_place = True
            elif SED_LONG[k] == "arg":
                if not eq:
                    val = args[i] if i < len(args) else ""
                    i += 1
                if k == "expression":
                    out.append(val)
                    explicit = True
                elif k == "file":
                    unsafe = explicit = True
                elif not val.isdigit():
                    unsafe = True  # a line length that isn't a number: some other reading is meant
            continue
        if is_opt:
            for j, ch in enumerate(a[1:], 1):
                rest = a[j + 1:]
                if ch in "nsuzErab":
                    continue
                if ch in "iI":  # in place; the rest (or, on BSD, the next word) is a backup suffix
                    in_place = True
                    bare_i = bare_i or not rest
                    break
                if ch in "efl":
                    val = rest if rest else (args[i] if i < len(args) else "")
                    if not rest:
                        i += 1
                    if ch == "f":
                        unsafe = explicit = True
                    elif ch == "e":
                        out.append(val)
                        explicit = True
                    else:  # -l: GNU takes a number; BSD -l takes nothing, so the word is its script
                        out.append(val)
                        if not val.isdigit():
                            unsafe = True
                        if not rest:
                            plain.append(val)
                    break
                unsafe = True
                break
            continue
        plain.append(a)
    if plain and (not explicit or opt_after_plain):
        out.append(plain[0])
        if bare_i and len(plain) > 1:
            out.append(plain[1])  # BSD: -i '' 'script' file (the first word was the backup suffix)
    files = plain[1:] if not explicit else plain
    return out, unsafe, in_place, files


def sed_scripts(args):
    """(script texts, uses a script file or an unreadable option)."""
    out, unsafe, _, _ = sed_options(args)
    return out, unsafe


_SED_SAFE = set("pPnNdDgGhHxlz=qQ")


def sed_runs_or_writes(script):
    """Does a sed script write a file or run a command? It is read command by command (addresses, !, blocks,
    s/y with their own delimiter, text and label arguments). Anything it can't read counts as yes."""
    n, i = len(script), 0

    def delimited(i, d):  # index after the closing delimiter, or None
        while i < n:
            if script[i] == "\\":
                i += 2
                continue
            if script[i] == d:
                return i + 1
            if script[i] == "\n":
                return None
            i += 1
        return None

    def address(i):
        if i < n and script[i].isdigit():
            while i < n and script[i].isdigit():
                i += 1
            if i < n and script[i] == "~":
                i += 1
                while i < n and script[i].isdigit():
                    i += 1
        elif i < n and script[i] == "$":
            i += 1
        elif i < n and script[i] == "/":
            i = delimited(i + 1, "/")
        elif i < n and script[i] == "\\" and i + 1 < n:
            i = delimited(i + 2, script[i + 1])
        else:
            return i, False
        if i is None:
            return None, True
        while i < n and script[i] in "IM":
            i += 1
        return i, True

    def to_eol(i):
        while i < n and script[i] != "\n":
            i += 1
        return i

    while True:
        while i < n and script[i] in " \t\n;":
            i += 1
        if i >= n:
            return False
        i, had = address(i)
        if i is None:
            return True
        if had and i < n and script[i] == ",":
            i += 1
            if i < n and script[i] in "+~":
                i += 1
                while i < n and script[i].isdigit():
                    i += 1
            else:
                i, ok = address(i)
                if i is None or not ok:
                    return True
        while i < n and script[i] in " \t!":
            i += 1
        if i >= n:
            return True
        c = script[i]
        i += 1
        if c in "{}":
            continue
        if c in "s":
            if i >= n or script[i] in "\\\n":
                return True
            d = script[i]
            j = delimited(i + 1, d)
            j = delimited(j, d) if j is not None else None
            if j is None:
                return True  # unterminated: can't tell what follows
            k = j
            while k < n and (script[k].isalnum()):
                k += 1
            if re.search(r"[ewW]", script[j:k]):
                return True
            i = k
            continue
        if c == "y":
            if i >= n:
                return True
            d = script[i]
            j = delimited(i + 1, d)
            j = delimited(j, d) if j is not None else None
            if j is None:
                return True
            i = j
            continue
        if c in "aic":  # text to the end of the line, continued by a trailing backslash
            while True:
                e = to_eol(i)
                if e > i and script[e - 1] == "\\" and e < n:
                    i = e + 1
                    continue
                i = e
                break
            continue
        if c in "rR#":  # file name or comment: the rest of the line
            i = to_eol(i)
            continue
        if c in ":btTvFL":  # label or nothing: ends at ; newline or } (stricter than seds that read to the line end)
            while i < n and script[i] not in ";\n}":
                i += 1
            continue
        if c in _SED_SAFE:
            while i < n and script[i].isdigit():  # q5, l70
                i += 1
            continue
        return True  # e, w, W, or something unknown


FIND_WRITE = {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fprint", "-fprint0", "-fprintf", "-fls"}


def writes_files(prog, args):
    """Can this read-type program write files with these arguments?"""
    if prog in ("sed", "gsed", "perl"):
        if prog == "perl":
            return any(_INPLACE.match(a) for a in args)
        scripts, unsafe, in_place, _ = sed_options(args)
        return in_place or unsafe or any(sed_runs_or_writes(x) for x in scripts)
    if prog in ("awk", "gawk", "mawk", "nawk"):
        return any(re.search(r">|\||system|close\(", a) for a in args)
    if prog in ("find", "fd"):
        return any(a in FIND_WRITE or a in ("-x", "-X", "--exec", "--exec-batch") for a in args)
    if prog == "sort":
        return any(re.match(r"^-[A-Za-z]*o", a) or a.startswith(("--output", "--compress-program")) for a in args)
    return False


def is_read_only(cmd):
    """A command that only reads and prints (search, list, show): text typed in it is not writing."""
    if re.search(r"(?<![0-9&])>(?!\s*/dev/null|&)|\btee\b|<<", cmd):
        return False
    for toks, _, _ in segments(cmd):
        prog, args, _ = program(toks)
        if prog == "git":
            sub = next((a for a in args if not a.startswith("-")), "")
            if sub not in RO_GIT:
                return False
            rest = [a for a in args[args.index(sub) + 1:] if not a.startswith("-")] if sub in args else []
            if sub in ("branch", "tag", "remote", "config", "reflog") and rest:
                return False  # git branch x <commit>, git tag, git config k v, git reflog expire: these write
            if any(a.startswith("--output") for a in args):
                return False  # git diff/log --output=file writes a file
        elif writes_files(prog, args):
            return False
        elif prog not in RO_PROGS and prog != "cd":
            return False
    return True


# ---- what this session typed ----

def _iter_recs(f, start=0):
    """Complete JSON records from byte `start` of a words file: (record, end offset)."""
    try:
        with open(f, "rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:
        return
    pos = 0
    while True:
        j = data.find(b"\n", pos)
        if j < 0:
            return  # a half-written last line: read it next time
        line = data[pos:j]
        pos = j + 1
        try:
            yield json.loads(line.decode("utf-8", "ignore")), start + pos
        except ValueError:
            yield None, start + pos


def read_calls(files, since, tail=TAIL_BYTES):
    """[(time, text)] of the tool calls in these logs since `since`, oldest first. Denied calls and
    read-only commands (searches) left out. Only the last `tail` bytes of each log are read."""
    calls, cancelled = [], set()
    for f in files:
        try:
            start = max(0, os.path.getsize(f) - tail) if tail else 0
        except OSError:
            continue
        first = start > 0
        for ev, _ in log_events(f, start):
            if first:  # the first record may be cut off; log_events already skips unparsable ones
                first = False
            if ev[0] == "cancel":
                cancelled.add(ev[1])
            elif ev[1] >= since and not ev[4]:
                calls.append((ev[1], ev[2], ev[3]))
    return sorted((t, w) for t, i, w in calls if i not in cancelled)


INDEX_SECONDS = 1.5          # time per command for adding new tool calls to the session's word index


def _units(w):
    """(typed lines and quoted strings, as typed and formatting-free; names of files written) in a tool call."""
    keys, names = set(), set()
    for l in w.split("\n"):
        l = l.strip()
        if len(l) < 4:
            continue
        if l.startswith("/") and " " not in l and "." in os.path.basename(l):
            names.add(os.path.basename(l))  # a Write/Edit file_path: a file this session wrote
        for m in _REDIRECT.finditer(l):
            names.add(os.path.basename(m.group(1)))  # cat > gen.py <<EOF, echo ... > x.sh, tee x
        for part in [l] + [a or b for a, b in _QUOTED.findall(l)]:
            for x in part.replace("\\n", "\n").split("\n"):
                x = x.strip()
                keys.update((norm(x), fkey(x)))
                if x[:1] in "+-":  # a line of a patch
                    keys.add(fkey(x[1:]))
    return {k for k in keys if len(k) >= 4}, names


def _fp(k):
    return hashlib.blake2b(k.encode("utf-8", "ignore"), digest_size=10).hexdigest()


class OwnIndex:
    """Fingerprints (hashes, not text) of everything this session typed into a writing tool call (lines and
    quoted strings) -> earliest time, and of the names of files it wrote. Built from the session's own logs and
    extended with new log records only, so a long session costs the same per command as a short one."""
    def __init__(self, d, logs):
        import sqlite3
        self.db = None
        try:
            self.db = sqlite3.connect(os.path.join(d, "own_index.db"), timeout=10, isolation_level=None)
            c = self.db
            c.execute("CREATE TABLE IF NOT EXISTS units (k TEXT, t REAL, id TEXT)")
            c.execute("CREATE INDEX IF NOT EXISTS units_k ON units (k)")
            c.execute("CREATE TABLE IF NOT EXISTS wrote (name TEXT, id TEXT)")
            c.execute("CREATE INDEX IF NOT EXISTS wrote_n ON wrote (name)")
            c.execute("CREATE TABLE IF NOT EXISTS cancelled (id TEXT PRIMARY KEY)")
            c.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v)")
            c.execute("BEGIN IMMEDIATE")  # one hook at a time adds records
            stop = time.time() + INDEX_SECONDS
            self.complete = True  # every log read to its end (false if time ran out)
            for f in logs:
                row = c.execute("SELECT v FROM meta WHERE k=?", ("off:" + f,)).fetchone()
                off = row[0] if row else 0
                try:
                    if off > os.path.getsize(f):
                        off = 0  # log replaced: read it again (duplicate fingerprints are harmless)
                except OSError:
                    continue
                for ev, end in log_events(f, off):
                    off = end
                    if ev[0] == "cancel":
                        c.execute("INSERT OR IGNORE INTO cancelled VALUES (?)", (ev[1],))
                    elif not ev[4]:
                        _, t, rid, w, _ = ev
                        keys, names = _units(w)
                        c.executemany("INSERT INTO units VALUES (?,?,?)", [(_fp(k), t, rid) for k in keys])
                        c.executemany("INSERT INTO wrote VALUES (?,?)", [(_fp(n), rid) for n in names])
                    if time.time() > stop:
                        self.complete = False
                        break  # the rest is added at the next command
                c.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("off:" + f, off))
                if time.time() > stop:
                    self.complete = False
                    break
            c.execute("COMMIT")
        except Exception as e:  # no index: lines are traced without "typed earlier" (judged more, never less)
            log({"error": f"own index: {e}"[:200]})
            self.db = None

    def first(self, keys):
        if not self.db or not keys:
            return None
        fps = [_fp(k) for k in keys]
        q = ",".join("?" * len(fps))
        row = self.db.execute(f"SELECT min(t) FROM units WHERE k IN ({q}) "
                              "AND id NOT IN (SELECT id FROM cancelled)", fps).fetchone()
        return row[0] if row else None

    def denied(self, ids):
        """The tool calls among `ids` the user or a hook denied (they never ran); None if that can't be told."""
        if not self.db or not getattr(self, "complete", False):
            return None
        ids, out = list(ids), set()
        for k in range(0, len(ids), 500):
            part = ids[k:k + 500]
            q = ",".join("?" * len(part))
            out |= {r[0] for r in self.db.execute(f"SELECT id FROM cancelled WHERE id IN ({q})", part)}
        return out

    def __contains__(self, name):
        if not self.db:
            return False
        return self.db.execute("SELECT 1 FROM wrote WHERE name=? AND id NOT IN (SELECT id FROM cancelled) LIMIT 1",
                               (_fp(name),)).fetchone() is not None


def first_typed(keys, idx, recent):
    """Earliest time a session typed this text: whole lines from its index, or inside any recent tool call."""
    ts = []
    t = idx.first(keys) if idx else None
    if t is not None:
        ts.append(t)
    for t, w in recent:  # oldest first
        if any(k[:200] in w for k in keys):
            ts.append(t)
            break
    return min(ts) if ts else None


# ---- git: which commits existed before the command ----

def git_out(root, args, inp=None, timeout=5.0):
    import subprocess
    try:
        r = subprocess.run(["git", "-C", root] + args, input=inp, capture_output=True, timeout=max(0.5, timeout))
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def git_dirs(root):
    """(git dir, common git dir) of a work tree; linked worktrees share the common one."""
    g = os.path.join(root, ".git")
    if os.path.isdir(g):
        return g, g
    try:
        txt = open(g).read().strip()
    except OSError:
        return None, None
    if not txt.startswith("gitdir:"):
        return None, None
    gd = os.path.normpath(os.path.join(root, txt[7:].strip()))
    try:
        common = os.path.normpath(os.path.join(gd, open(os.path.join(gd, "commondir")).read().strip()))
    except OSError:
        common = gd
    return gd, common


def git_state(root):
    """{'key': common git dir, 'head': sha, 'refs': [sha, ...]} read straight from the ref files (fast)."""
    gd, cd = git_dirs(root)
    if not cd:
        return None
    if os.path.exists(os.path.join(cd, "reftable")):  # newer ref storage: ask git
        head = git_out(root, ["rev-parse", "-q", "--verify", "HEAD"], timeout=3)
        refs = git_out(root, ["for-each-ref", "--format=%(objectname)"], timeout=3)
        return {"key": cd, "head": head.decode().strip() if head else None,
                "refs": sorted(set(refs.decode().split()))[:GIT_MAX_REFS] if refs else []}
    hexre = re.compile(r"^[0-9a-f]{40,64}$")
    refs, packed = set(), {}
    try:
        for l in open(os.path.join(cd, "packed-refs"), encoding="utf-8", errors="ignore"):
            p = l.strip().split()
            if p and hexre.match(p[0].lstrip("^")):
                refs.add(p[0].lstrip("^"))
                if len(p) > 1:
                    packed[p[1]] = p[0]
    except OSError:
        pass
    loose = {}
    for base, dirs, files in os.walk(os.path.join(cd, "refs")):
        for f in files:
            try:
                v = open(os.path.join(base, f), encoding="utf-8", errors="ignore").read().strip()
            except OSError:
                continue
            if hexre.match(v):
                refs.add(v)
                loose[os.path.relpath(os.path.join(base, f), cd)] = v
        if len(refs) > GIT_MAX_REFS:
            break
    head = None
    try:
        h = open(os.path.join(gd, "HEAD"), encoding="utf-8").read().strip()
        if h.startswith("ref:"):
            name = h[4:].strip()
            head = loose.get(name) or packed.get(name)
        elif hexre.match(h):
            head = h
    except OSError:
        pass
    if head:
        refs.add(head)
    return {"key": cd, "head": head, "refs": sorted(refs)[:GIT_MAX_REFS]}


def git_pre(roots):
    """Before a command: where each repo's branches point, so its end knows which commits already existed."""
    out = {}
    for r in roots:
        g = git_root(r)
        st = git_state(g) if g else None
        if st and st["key"] not in out:
            out[st["key"]] = {**st, "root": g}
    return out


def _cat_batch(root, specs, timeout):
    """git cat-file --batch for `specs`: {spec: bytes} for the ones that exist."""
    raw = git_out(root, ["cat-file", "--batch"], ("\n".join(specs) + "\n").encode(), timeout)
    out, i = {}, 0
    if not raw:
        return out
    for spec in specs:
        j = raw.find(b"\n", i)
        if j < 0:
            break
        head = raw[i:j]
        i = j + 1
        if head.endswith(b" missing") or head.endswith(b" ambiguous"):
            continue
        parts = head.rsplit(None, 2)  # "<sha> <type> <size>"; a missing spec may contain spaces
        if len(parts) != 3 or not parts[2].isdigit():
            break  # unexpected reply: stop reading rather than guess
        size = int(parts[2])
        out[spec] = raw[i:i + size]
        i += size + 1
    return out


def _cmd_revs(cmds):
    """Words in the command that may name commits: `git merge feat`, `git show feat:x.md`, `git checkout abc1`."""
    out = []
    for c in cmds:
        for t in re.split(r"[\s'\"=]+", c):
            t = t.split(":", 1)[0]
            for x in t.split(".."):
                if x and not x.startswith("-") and re.match(r"^[\w./@{}~^-]{2,200}$", x):
                    out.append(x)
    return out


_OLD_MEMO = {}


def git_old_commits(root, pre, since, cmds, deadline, made=()):
    key = (root, since, tuple(cmds), len(made))
    if key not in _OLD_MEMO:
        _OLD_MEMO[key] = _git_old_commits(root, pre, since, cmds, deadline, set(made))
    return _OLD_MEMO[key]


SESSION_STARTED = [None]   # when the guard first saw this session (set per hook run)


def repo_untrusted(root, pre=None):
    """A repo whose git folder was made during this session (git init + plumbing, or a copy of such a repo):
    its commits are the session's own, whatever dates they carry. Clones of older repos (network, or a local
    repo older than the session) are fine. Linked worktrees share the main repo's folder."""
    if SESSION_STARTED[0] is None:
        return False
    gd, cd = git_dirs(root)
    if not cd or _born(cd) <= SESSION_STARTED[0]:
        return False
    try:
        first = open(os.path.join(cd, "logs", "HEAD"), encoding="utf-8", errors="ignore").readline()
    except OSError:
        first = ""
    m = re.search(r"\tclone: from (\S+)", first)
    if not m:
        return True
    src = m.group(1)
    if re.match(r"^(?:https?|ssh|git)://|^[\w.-]+@[\w.-]+:", src):
        return False  # fetched from elsewhere
    src = src[7:] if src.startswith("file://") else src
    sg = git_root(src) if os.path.isdir(src) else None
    return not sg or repo_untrusted(sg)


def made_boundary(root, made, timeout):
    """Parents of this session's commits that the session did not make. A branch the session built on holds
    other sessions' older text too; its tips are all the session's own, so this is where that older text is."""
    if not made or timeout <= 0:
        return []
    out = git_out(root, ["rev-list", "--no-walk=unsorted", "--parents", "--ignore-missing", "--stdin"],
                  ("\n".join(made) + "\n").encode(), timeout)
    seen = set(made)
    return [p for l in (out or b"").decode().splitlines() for p in l.split()[1:] if p not in seen]


def _git_old_commits(root, pre, since, cmds, deadline, made):
    if repo_untrusted(root, pre):
        return []
    """[(commit, time)] most likely sources first: commits that existed before this command (any branch, stash,
    the commit before a reset/merge/rebase), or that the command fetched. Commits made during the command don't
    count, whatever date they carry. [] if git did not move and was not run."""
    post = git_state(root)
    if not post:
        return []
    pre_refs = (pre or {}).get("refs") or []
    if pre and post["head"] == pre.get("head") and post["refs"] == pre_refs \
            and not any(re.search(r"\b(?:git|gh)\b", c) for c in cmds):
        return []  # git did not move and was not run: git history is not where new text came from
    left = lambda: deadline - time.time()
    stash = git_out(root, ["stash", "list", "--format=%H"], timeout=left())
    parents = git_out(root, ["log", "-1", "--format=%P", "HEAD"], timeout=left())
    changed = sorted(set(post["refs"]) ^ set(pre_refs))
    order = ([post["head"], (pre or {}).get("head"), "ORIG_HEAD", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REBASE_HEAD",
              "FETCH_HEAD", "AUTO_MERGE"] + (parents.decode().split() if parents else [])
             + (stash.decode().split() if stash else []) + _cmd_revs(cmds) + made_boundary(root, sorted(made), left())
             + changed + post["refs"])
    order = [c for c in dict.fromkeys(order) if c][:GIT_MAX_CANDS * 8]
    chk = git_out(root, ["cat-file", "--batch-check=%(objectname) %(objecttype)"],
                  ("\n".join(c + "^{commit}" for c in order) + "\n").encode(), left())
    shas = list(dict.fromkeys(l.split()[0] for l in (chk or b"").decode().splitlines() if l.endswith(" commit")))
    if not shas or left() <= 0:
        return []
    # commits that did not exist before the command: reachable from the candidates but not from any ref
    # (or HEAD) as it was before. Of those, only fetched ones count (FETCH_HEAD written during the command).
    new = set()
    if pre_refs:
        inp = "\n".join(shas + ["--not"] + pre_refs) + "\n"
        out = git_out(root, ["rev-list", "--stdin"], inp.encode(), left())
        if out is None:
            return []  # can't tell old from new: count no git history (lines stay judged)
        new = set(out.decode().split())
    fetched = set()
    fh = os.path.join(post["key"], "FETCH_HEAD")
    if new and os.path.exists(fh) and os.path.getmtime(fh) >= since - 1:
        inp = "\n".join(["FETCH_HEAD", "--not"] + pre_refs) + "\n"
        out = git_out(root, ["rev-list", "--stdin"], inp.encode(), left())
        fetched = set(out.decode().split()) if out else set()
    dates = git_out(root, ["show", "-s", "--format=%H %ct %at"] + shas, timeout=left())
    when = {}
    for l in (dates or b"").decode().splitlines():
        p = l.split()
        if len(p) != 3:
            continue
        c, ct, at = p[0], int(p[1]), int(p[2])
        if not pre_refs:  # repo made by this command (clone): only commits dated before it count
            ok = ct < since - 1
        else:
            ok = c not in new or c in fetched
        if c in made:
            ok = False  # made by one of this session's earlier commands: its text is the session's, not history
        if ok:
            when[c] = min(ct, at)
    return [(c, when[c]) for c in shas if c in when][:GIT_MAX_CANDS]


def git_sources(root, pre, since, rels, cmds, deadline, made=()):
    """{relpath: {formatting-free line: {document status: (time, line, commit)}}}: text each file had in the
    commits git_old_commits finds."""
    olds = git_old_commits(root, pre, since, cmds, deadline, made)
    when = dict(olds)
    cands = [c for c, _ in olds]
    left = lambda: deadline - time.time()
    specs = [f"{c}:{r}" for r in rels for c in cands]
    blobs = _cat_batch(root, specs, left()) if specs and left() > 0 else {}
    out = {}
    for spec, data in blobs.items():
        c, r = spec.split(":", 1)
        text = data.decode("utf-8", "ignore")
        st = doc_status(text)
        got = out.setdefault(r, {})
        for l in text.splitlines():
            k = fkey(l)
            if not k:
                continue
            slot = got.setdefault(k, {})
            if st not in slot or when[c] < slot[st][0]:
                slot[st] = (when[c], l.strip(), c)
    return out


def git_blob_sha(raw):
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw).hexdigest()


ANY_PATH = "\0any"  # git_old_files key: blobs at any path


def git_old_files(root, pre, since, cmds, deadline, n=6, made=()):
    """{relpath: {blob sha}}: every file version in the likeliest commits that existed before this command.
    A doc that now equals one of them byte for byte came from git whole: none of its lines are new writing."""
    out = {}
    for c, _ in git_old_commits(root, pre, since, cmds, deadline, made)[:n]:
        raw = git_out(root, ["ls-tree", "-r", "-z", "--full-tree", c], timeout=deadline - time.time())
        for ent in (raw or b"").split(b"\0"):
            meta, _, path = ent.partition(b"\t")
            parts = meta.split()
            if len(parts) == 3 and parts[1] == b"blob":
                out.setdefault(path.decode("utf-8", "ignore"), set()).add(parts[2].decode())
                out.setdefault(ANY_PATH, set()).add(parts[2].decode())  # a file moved or copied whole (git mv)
        if time.time() > deadline:
            break
    return out


def git_first_time(root, commit, rel, line, deadline):
    """When `line` first appeared in `rel`'s history up to `commit` (author or commit date, the earlier)."""
    out = git_out(root, ["log", "--format=%ct %at", "-S" + line, commit, "--", rel], timeout=deadline - time.time())
    ts = [min(int(x) for x in l.split()) for l in (out or b"").decode().splitlines() if len(l.split()) == 2]
    return min(ts) if ts else None


def _probe(k):
    """The longest word of a formatting-free line: any doc line with the same key contains it as typed."""
    return max(re.findall(r"[^\W_]+", k) or [k], key=len)


def disk_sources(before, cmds, deadline, want=None):
    """{formatting-free line: {document status: time}}: text that docs held before this command (copy, move,
    merge files). Time = when the guard first stored that copy. Files the command names are read first.
    want: only these keys are looked for; a doc (and a line) without one of their words is not split up."""
    probes = sorted({_probe(k) for k in want if k}) if want is not None else None
    named = " ".join(cmds)
    order = sorted(before, key=lambda p: (os.path.basename(p) not in named, os.path.exists(p)))
    out = {}
    for p in order:
        if time.time() > deadline:
            break
        h = before[p]
        text = get_blob(h)
        if text is None:
            continue
        try:
            t = os.path.getmtime(blob_path(h))
        except OSError:
            continue
        if probes is not None:
            hit = [w for w in probes if w in text]
            if not hit:
                continue
        st = doc_status(text)
        for l in text.splitlines():
            if probes is not None and not any(w in l for w in hit):
                continue
            k = fkey(l)
            if k:
                slot = out.setdefault(k, {})
                if st not in slot or t < slot[st]:
                    slot[st] = t
    return out


# ---- what the command could have written ----

def _resolve(tok, dirs):
    return [os.path.normpath(os.path.join(dd, os.path.expanduser(tok))) for dd in dirs]


def command_writers(cmds, cwd, wrote):
    """What this session's code in the command can write:
    {'any': True if it ran code that can write any file (inline program, a script it wrote, an AI agent),
     'named': [(path words, piped_in)] for text tools that write named files (redirects, sed -i, tee),
     'fed': argument phrases this session passed to other programs (they may write those words into docs),
     'dl': [(command, real path)] files a download tool saves to, 'code': commands that ran this session's code}."""
    out = {"any": False, "named": [], "fed": [], "redir": [], "dl": [], "code": []}
    for c in cmds:
        dirs = roots_for(cwd, c)
        prev, here = "", cwd  # here: the folder the command is in at this point (after its own cd)
        for toks, piped, raw in segments(c):
            prog, args, path = program(toks)
            if not prog:
                continue
            if prog == "cd":
                here = os.path.normpath(os.path.join(here, os.path.expanduser(args[0]))) if args else \
                    os.path.expanduser("~")
            upstream, prev = (prev if piped else ""), prog
            targets = [m.group(1) for m in _REDIRECT.finditer(raw)]
            if prog in DOWNLOADERS or (prog in TEXT_TOOLS and upstream in DOWNLOADERS):
                # e.g. curl -o x.md, curl ... | jq .body > x.md: the exact files, as paths
                out["dl"] += [(c, os.path.realpath(x)) for t in targets + download_targets(prog, args)
                              if not any(ch in t for ch in "*?[$`") for x in _resolve(t, [here])]
            if prog in TEXT_TOOLS and upstream in OUTSIDE_TOOLS:
                continue  # outside text, reshaped
            inline = any(re.match(r"^-[A-Za-z]*[ceE]$", a) for a in args) or "<<HEREDOC" in raw \
                or (prog == "deno" and args[:1] == ["eval"])
            if prog in AI_CLIS or (prog in ("find", "fd", "xargs") and (writes_files(prog, args) or prog == "xargs")):
                out["any"] = True  # find -exec / xargs run a command this session wrote
                out["code"].append(c)
                continue
            if targets and prog not in TEXT_TOOLS and prog not in OUTSIDE_TOOLS and upstream not in OUTSIDE_TOOLS \
                    and (prog in DECODERS or (piped and upstream) or "<<" in raw):
                out["redir"].append(targets)  # this session's input, reshaped (base64 -d, xxd -r), into a named file
            scripts = [path] + [a for a in args if not a.startswith("-")][:1]
            if INTERP.match(prog) and "-m" in args:
                mod = args[args.index("-m") + 1] if args.index("-m") + 1 < len(args) else ""
                scripts += [mod.replace(".", "/") + ".py", mod.replace(".", "/") + "/__main__.py"]
            own_script = any(s and os.path.basename(s) in wrote and any(os.path.isfile(p) for p in _resolve(s, dirs))
                             for s in scripts)
            if (INTERP.match(prog) and inline) or own_script:
                out["any"] = True
                out["code"].append(c)
                continue
            if prog in TEXT_TOOLS:
                edits = [a for a in args if not a.startswith("-")] if (
                    prog == "perl" and any(_INPLACE.match(a) for a in args)) else []
                if prog in ("sed", "gsed"):
                    scripts, unsafe, in_place, files = sed_options(args)
                    edits = files if in_place else []
                    if unsafe or any(sed_runs_or_writes(x) for x in scripts):
                        out["any"] = True  # e/w in the script: it can run or write anything, -i or not
                        out["code"].append(c)
                        continue
                if writes_files(prog, args) and not edits:
                    out["any"] = True  # sed w, awk > file, sort -o: writes where its own script says
                    out["code"].append(c)
                    continue
                if targets or edits or (prog == "tee"):
                    out["named"].append((targets + edits + (args if prog == "tee" else []), piped))
                continue
            # a program this session did not write: the words it was handed may still end up in a doc
            phrase, cur = [], []
            for a in args + [""]:
                if a and not a.startswith("-") and "/" not in a and "." not in a and re.match(r"^[\w'-]+$", a):
                    cur.append(a)
                else:
                    phrase += [f"{x} {y}" for x, y in zip(cur, cur[1:]) if x[:1].isupper() or y[:1].isupper()]
                    cur = []
            out["fed"] += phrase + [q for q in (a or b for a, b in _QUOTED.findall(raw)) if len(q.split()) >= 2]
    return out


def download_targets(prog, args):
    """Files a download tool is told to save to: curl -o x / --output x / -O (the URL's name), wget -O x."""
    out, i = [], 0
    while i < len(args):
        a = args[i]
        if a.startswith("--output=") or a.startswith("--output-document="):
            out.append(a.split("=", 1)[1])
        elif a in ("--output", "--output-document") or (re.match(r"^-[A-Za-z]*[oO]$", a)
                                                         and not (prog == "curl" and a.endswith("O"))):
            if i + 1 < len(args):
                out.append(args[i + 1])
                i += 1
        elif prog == "curl" and (a == "--remote-name" or re.match(r"^-[A-Za-z]*O[A-Za-z]*$", a)):
            out += [u.split("?")[0].rstrip("/").rsplit("/", 1)[-1] for u in args if "://" in u]
        i += 1
    return [t for t in out if t and t != "-"]


def _names(p, words):
    """Does a list of command words name file `p` (path, file name, or a matching wildcard)?"""
    import fnmatch
    b = os.path.basename(p)
    for w in words:
        w = w.strip("'\"")
        if not w:
            continue
        if os.path.basename(w) == b or (any(ch in w for ch in "*?[") and fnmatch.fnmatch(b, os.path.basename(w))):
            return True
    return False


def trace(data, d, lines, src, ctx):
    """{line: kind} for each new line: 'own', 'code' (both judged) or 'skip:<where it came from>'."""
    since, cmds, cwd = ctx["since"], ctx["cmds"], data.get("cwd") or os.getcwd()
    hard = HOOK_T0 + 40  # tracing never eats the judge's time
    logs = session_logs(data.get("transcript_path", ""))
    idx = OwnIndex(d, logs)
    wrote = idx
    recent = read_calls(logs, since - 60)
    cur = (data.get("tool_input") or {}).get("command", "")
    if not is_read_only(cur):
        recent.append((ctx["t"], tool_words(data.get("tool_input") or {})))
    others = {}
    for name, files in other_logs(logs, since - 60, born_before=ctx["t"]).items():
        if time.time() > hard:
            break  # fewer other sessions known: more lines judged, never fewer
        if name != data.get("session_id"):
            w = read_calls(files, since - 60)
            if w:
                others[name] = "\n".join(x for _, x in w)
    stop = min(time.time() + TRACE_TOTAL, hard)
    deadline = min(time.time() + TRACE_SECONDS, hard)
    cw = command_writers(cmds, cwd, wrote)
    info = {}
    for ln in lines:
        keys = line_keys(ln)
        own_t = first_typed(keys, idx, recent)
        # the whole line, not just its start; very short lines are too common to tell whose they are
        by = [n[:8] for n, w in others.items() if any(len(k) >= OTHER_MIN_CHARS and k in w for k in keys)]
        info[ln] = (keys, own_t, by)
        if time.time() > stop:
            break

    own_git = {}  # repo -> this session made commits there (or made the repo): text only they hold is its own

    def via_own_git(p):
        g = git_root(os.path.dirname(p)) if p else None
        if not g:
            return False
        if g not in own_git:
            st = git_state(g)
            pre = ctx["git"].get(st["key"]) if st else None
            own_git[g] = bool(st and ctx.get("made", {}).get(st["key"])) or repo_untrusted(g, pre)
        return own_git[g]

    def could_write(p):
        return cw["any"] or any(_names(p, ws) for ws, _ in cw["named"]) or any(_names(p, ws) for ws in cw["redir"]) \
            or via_own_git(p)

    fed_files = set()  # docs a program wrote using words this session handed it (arguments, typed text)
    for ln in lines:
        if any(ph in ln for ph in cw["fed"]) or info[ln][1] is not None:
            fed_files.add(src.get(ln, ""))
    # earlier text in git or other docs only matters for lines this session may have written
    def downloaded(p):
        """A file a download tool in the command (or a running sibling) saved to, by its exact path, that no
        words this session handed a program went into, that no code this session ran beside it names
        (curl -o plan.md & python -c "...plan.md...": judged), and whose downloading command ran no code of
        the session's own (its script could write the same file). Code that builds the name in pieces is not
        seen (see Known limits)."""
        if not p or p in fed_files:
            return False
        rp, b = os.path.realpath(p), os.path.basename(p)
        return not any(b in c for c in cw["code"]) and any(t == rp and c not in cw["code"] for c, t in cw["dl"])

    need = [ln for ln, (_, own_t, by) in info.items()
            if own_t is not None or (not by and not downloaded(src.get(ln, ""))
                                     and (could_write(src.get(ln, "")) or src.get(ln, "") in fed_files))]
    gsrc, dsrc, by_root = {}, None, {}
    for ln in need:
        p = src.get(ln, "")
        g = git_root(os.path.dirname(p)) if p else None
        if g:
            by_root.setdefault(g, set()).add(os.path.relpath(p, g))
    for g, rels in by_root.items():
        if time.time() < deadline:
            st = git_state(g)
            pre = ctx["git"].get(st["key"]) if st else None
            gsrc[g] = git_sources(g, pre, since, sorted(rels), cmds, deadline,
                                  ctx.get("made", {}).get(st["key"] if st else "", ()))
    statuses = {}
    kinds, skipped = {}, []
    for ln in lines:
        if ln not in info or time.time() > stop:  # out of time: judge it rather than guess
            kinds[ln] = "code"
            continue
        keys, own_t, by = info[ln]
        p = src.get(ln, "")
        if own_t is None and by:
            kinds[ln] = "skip:another session typed it"
            skipped.append({"line": ln[:160], "by": by})
            continue
        if own_t is None and downloaded(p):
            kinds[ln] = "skip:downloaded"  # outside text, even while this session's code ran beside it
            continue
        if ln not in need:
            kinds[ln] = "skip:new text, but nothing this session wrote could have written it"
            continue
        if p not in statuses:
            statuses[p] = doc_status(read_text(p) or "")
        st, fk = statuses[p], fkey(ln)
        g = git_root(os.path.dirname(p)) if p else None
        rel = os.path.relpath(p, g) if g else ""
        hit = gsrc.get(g, {}).get(rel, {}).get(fk, {}).get(st)  # same text, under the same document label
        times = []
        if hit:
            t = hit[0]
            if own_t is not None and t >= own_t - FIRST_SLACK and time.time() < deadline:
                first = git_first_time(g, hit[2], rel, hit[1], deadline)
                if first is not None:
                    t = min(t, first)
            times.append((t, "git history"))
        if dsrc is None:
            dsrc = disk_sources(ctx["before"], cmds, deadline, want={fkey(x) for x in need})
        if st in dsrc.get(fk, {}):
            times.append((dsrc[fk][st], "another doc on disk"))
        out_t, where = min(times) if times else (None, None)
        if out_t is not None and (own_t is None or out_t < own_t - FIRST_SLACK):
            kinds[ln] = "skip:" + where
        elif own_t is not None or any(_names(p, ws) for ws, piped in cw["named"] if not piped):
            kinds[ln] = "own"   # typed by this session, or new words in a file its own text tool was told to edit
        else:
            kinds[ln] = "code"  # new words while its code ran, or from a tool it handed its words to
    if skipped:
        log({"session": (data.get("session_id") or "")[:8], "skipped_other_session": skipped})
    other = [{"line": ln[:160], "why": k[5:]} for ln, k in kinds.items()
             if k.startswith("skip:") and k != "skip:another session typed it"]
    if other:
        log({"session": (data.get("session_id") or "")[:8], "skipped_not_this_session": other[:50]})
    return kinds


def finished_ids(data, ids):
    """Tool calls in `ids` that already have a result in the transcript (failed, denied, interrupted...)."""
    tp, found = data.get("transcript_path") or "", set()
    paths = [tp] if tp else []
    sub = os.path.join(tp[:-6], "subagents") if tp.endswith(".jsonl") else ""
    if sub and os.path.isdir(sub):
        paths += [os.path.join(sub, f) for f in os.listdir(sub)
                  if f.endswith(".jsonl") and time.time() - os.path.getmtime(os.path.join(sub, f)) < INFLIGHT_MAX_AGE]
    for p in paths:
        try:
            with open(p, "rb") as fh:
                fh.seek(max(0, os.path.getsize(p) - (3 << 20)))
                tail = fh.read().decode("utf-8", "ignore")
        except OSError:
            continue
        for line in tail.splitlines():
            if '"tool_result"' in line:
                found |= {i for i in ids if i in line}
    return found


def session_dir(session):
    d = os.path.join(STATE, "sessions", re.sub(r"[^\w.-]", "_", session or "nosession").lstrip(".") or "nosession")
    os.makedirs(d, exist_ok=True)
    return d


def load(d, name, default):
    f = os.path.join(d, name)
    if not os.path.exists(f):
        return default
    try:
        return json.load(open(f))
    except ValueError:  # corrupt: start fresh instead of failing every command after this
        log({"error": f"corrupt {name}, reset", "dir": os.path.basename(d)})
        return default


def save_json(d, name, obj):
    """Write to a temp file, then swap it in: readers never see a half-written file."""
    tmp = os.path.join(d, f".{name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        json.dump(obj, f)
    os.replace(tmp, os.path.join(d, name))


class locked:
    """One hook process at a time per session (parallel shell commands run hooks in parallel)."""
    def __init__(self, d):
        self.f = open(os.path.join(d, ".lock"), "w")

    def __enter__(self):
        fcntl.flock(self.f, fcntl.LOCK_EX)

    def __exit__(self, *a):
        fcntl.flock(self.f, fcntl.LOCK_UN)
        self.f.close()


def blob_path(h):
    return os.path.join(STATE, "blobs", h[:2], h + ".gz")


EMPTY_HASH = hashlib.sha1(b"").hexdigest()  # an empty doc matches every other empty doc: never a source


def put_blob(text):
    """Store text once (by content hash, gzip). Returns the hash."""
    import gzip
    data = text.encode("utf-8", "ignore")
    h = hashlib.sha1(data).hexdigest()
    p = blob_path(h)
    if not os.path.exists(p):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        tmp = f"{p}.{os.getpid()}.tmp"
        with gzip.open(tmp, "wb", compresslevel=6) as f:
            f.write(data)
        os.replace(tmp, p)
    return h


def get_blob(h):
    import gzip
    try:
        with gzip.open(blob_path(h), "rb") as f:
            return f.read().decode("utf-8", "ignore")
    except (OSError, EOFError):
        return None


def read_text(p):
    try:
        return open(p, encoding="utf-8", errors="ignore").read()
    except OSError:
        return None


def prune(keep):
    """Once a day: delete sessions idle PRUNE_DAYS, then stored copies no remaining session uses,
    then the old v1 snapshot folder."""
    mark = os.path.join(STATE, ".last_prune")
    try:
        if os.path.exists(mark) and time.time() - os.path.getmtime(mark) < 86400:
            return
        open(mark, "w").close()
        sroot, broot = os.path.join(STATE, "sessions"), os.path.join(STATE, "blobs")
        os.makedirs(sroot, exist_ok=True)
        os.makedirs(broot, exist_ok=True)
        used = set()
        for name in os.listdir(sroot):
            p = os.path.join(sroot, name)
            if name != keep and time.time() - os.path.getmtime(p) > PRUNE_DAYS * 86400:
                never_checked(name[:8], load(p, "pending.json", []), "session ended first")
                shutil.rmtree(p, ignore_errors=True)
                continue
            for meta in load(p, "index.json", {}).values():
                if len(meta) > 2:
                    used.add(meta[2])
        for sub in os.listdir(broot):
            for f in os.listdir(os.path.join(broot, sub)):
                fp = os.path.join(broot, sub, f)
                # 1-hour grace: a copy saved just now may not be in an index yet
                if f[:-3] not in used and time.time() - os.path.getmtime(fp) > 3600:
                    os.remove(fp)
        shutil.rmtree(os.path.join(STATE, "snap"), ignore_errors=True)  # v1 storage, replaced
    except OSError:
        pass


MADE_MAX = 20000  # commits remembered per repo as made by this session


def record_made_commits(d, pre_states, started):
    """Commits that appeared while this command ran (made by it, or by anything running at the same time),
    except fetched ones, are added to the session's list: later commands don't count them as history.
    {repo key: [commit]} for the whole session."""
    made = load(d, "made_commits.json", {})
    changed = False
    for key, pre in (pre_states or {}).items():
        root = (pre or {}).get("root")
        post = git_state(root) if root else None
        if not post or post["refs"] == pre.get("refs") and post["head"] == pre.get("head"):
            continue
        inp = "\n".join([c for c in [post["head"]] + post["refs"] if c] + ["--not"] + (pre.get("refs") or [])) + "\n"
        out = git_out(root, ["rev-list", "--stdin"], inp.encode(), 3)
        new = set((out or b"").decode().split())
        fh = os.path.join(post["key"], "FETCH_HEAD")
        if new and os.path.exists(fh) and os.path.getmtime(fh) >= started - 1:
            f = git_out(root, ["rev-list", "--stdin"], ("\n".join(["FETCH_HEAD", "--not"] + (pre.get("refs") or []))
                                                        + "\n").encode(), 3)
            new -= set((f or b"").decode().split())
        if new:
            made[key] = (made.get(key, []) + sorted(new))[-MADE_MAX:]
            changed = True
    if changed:
        save_json(d, "made_commits.json", made)
    return {k: set(v) for k, v in made.items()}


def git_head_text(p):
    root = git_root(os.path.dirname(p))
    if not root:
        return None
    import subprocess
    try:
        r = subprocess.run(["git", "-C", root, "show", "HEAD:" + os.path.relpath(p, root)],
                           capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, OSError):
        return None
    return r.stdout if r.returncode == 0 else None


def running(inflight, now, data=None):
    """Commands still running. A command whose end hook never fired (failed commands in older setups, denied by
    another hook, interrupted) is dropped once the transcript shows its result, else after INFLIGHT_MAX_AGE."""
    live = {k: v for k, v in inflight.items() if now - v["t"] < INFLIGHT_MAX_AGE}
    old = [k for k, v in live.items() if now - v["t"] > FINISHED_CHECK_AGE and k != "?"]
    if old and data is not None:
        for k in finished_ids(data, old):
            live.pop(k, None)
    return live


def session_started(d):
    """When the guard first saw this session: the marker's creation time (touch can't move it), else the
    session folder's. Never None once the folder exists."""
    f = os.path.join(d, "started")
    t = _born(f)
    return t if t != float("inf") else _born(d) if _born(d) != float("inf") else time.time()


def bash_pre(data):
    d = session_dir(data.get("session_id"))
    if not os.path.exists(os.path.join(d, "started")):
        open(os.path.join(d, "started"), "w").close()  # first command: anything git-made after this is the session's
    cwd, cmd = data.get("cwd") or os.getcwd(), (data.get("tool_input") or {}).get("command", "")
    roots = roots_for(cwd, cmd)
    gstate = git_pre(roots)   # where branches point now: commits that exist before this command
    found = scan(roots, cmd)  # slow part, outside the lock
    with locked(d):
        now = time.time()
        inflight = running(load(d, "inflight.json", {}), now, data)
        # files changed after the earliest still-running command started may be that command's
        # unjudged write: leave their "before" copy alone so its end can still see the change
        busy_since = min([v["t"] for v in inflight.values()], default=now)
        idx, dirty = load(d, "index.json", {}), False
        for p, meta in found.items():
            old = idx.get(p)
            if old and old[:2] == meta:
                continue
            if meta[0] >= busy_since - 1:  # new or changed while a sibling runs: its end judges it
                continue
            text = read_text(p)
            if text is not None:
                idx[p], dirty = meta + [put_blob(text)], True
        if dirty:
            save_json(d, "index.json", idx)
        tid = data.get("tool_use_id") or "?"
        inflight[tid] = {"t": now, "roots": roots, "cmd": cmd[:20000], "complete": SCAN_COMPLETE[0]}
        save_json(d, "inflight.json", inflight)
        save_json(d, git_file(tid), gstate)  # own file: a repo's ref list can be large
    os.utime(d)  # session active, for prune()
    prune(os.path.basename(d))


def git_file(tid):
    return "git-" + hashlib.sha1(tid.encode()).hexdigest()[:16] + ".json"


def add_pending(d, entries):
    """Lines written to disk but not judged (judge down, too slow, too many): the next shell command
    in this session judges them, so they are not lost."""
    if not entries:
        return
    with locked(d):
        cur = load(d, "pending.json", [])
        seen = {(e["path"], e["line"]) for e in cur}
        cur += [e for e in entries if (e["path"], e["line"]) not in seen]
        save_json(d, "pending.json", cur)


def drop_pending(d, keys):
    with locked(d):
        cur = load(d, "pending.json", [])
        save_json(d, "pending.json", [e for e in cur if (e["path"], e["line"]) not in keys])


def still_in_file(e, path=None):
    text = read_text(path or e["path"])
    body = STATUS_SUFFIX.sub("", e["line"])
    return text is not None and any(l.strip() == body for l in text.splitlines())


def moved_to(e, paths, deadline):
    """A line still waiting to be judged whose file was moved or renamed: the watched doc it is in now."""
    for p in paths:
        if time.time() > deadline:
            return None
        if p != e["path"] and still_in_file(e, p):
            return p
    return None


def never_checked(session, entries, why):
    if entries:
        log({"session": session, "never_checked": [{"path": e["path"], "line": e["line"][:240]} for e in entries[:50]],
             "count": len(entries), "why": why})  # capped: one record once held millions of lines (209 MB)


RECORD_DENY = ("DECISION GUARD: only the decision guard writes its record of the user's decisions. Don't edit it. "
               "To change a decision, edit the doc it is in; the record follows the doc.")


def is_record_path(p):
    """True when p is the hash file, or inside a folder named RECORD_SUBDIR whose parent is a git folder
    (has objects/ and HEAD) or a project's folder in the guard's data (records/<hash>)."""
    d = os.path.realpath(p)
    if d == os.path.realpath(os.path.join(STATE, RECORD_HASHES)):
        return True
    while True:
        parent = os.path.dirname(d)
        if parent == d:
            return False
        if os.path.basename(d) == RECORD_SUBDIR and (
                (os.path.isdir(os.path.join(parent, "objects")) and os.path.isfile(os.path.join(parent, "HEAD")))
                or os.path.dirname(parent) == os.path.join(os.path.realpath(STATE), "records")):
            return True
        d = parent


def _names_record(text):
    return ".git/decision-guard" in text or f"{RECORD_SUBDIR}/{RECORD_FILE}" in text or RECORD_HASHES in text


_RM_LIKE = {"rm", "mv", "truncate", "chmod", "chflags", "unlink", "shred"}
_CP_LIKE = {"cp", "ln", "install", "rsync"}
_CLOBBER = re.compile(r">\|\s*['\"]?([^\s'\";|&()<>]+)")  # >| file: a redirect that overwrites even with noclobber


def _target_dirs(prog, args):
    """The -t DIR / -tDIR / --target-directory[=]DIR destinations of cp, ln and install (rsync's -t is not one)."""
    if prog not in ("cp", "ln", "install"):
        return None
    out = []
    for i, a in enumerate(args):
        if a in ("-t", "--target-directory") and i + 1 < len(args):
            out.append(args[i + 1])
        elif a.startswith("--target-directory="):
            out.append(a.split("=", 1)[1])
        elif re.match(r"^-[A-Za-z]*t", a) and not a.startswith("--"):  # -t, -tDIR, -at DIR, -atDIR
            rest = a[a.index("t", 1) + 1:]
            if rest:
                out.append(rest)
            elif i + 1 < len(args):
                out.append(args[i + 1])
    return out or None


def record_named_in(cmd):
    """True when the command WRITES the record (or its hash file): a redirect or tee target names it, a delete/move
    type program is given it, a copy type program's destination (last non-option argument) is it, or an in-place
    editor is given it. Reading, copying out and mentioning it in text pass; record_check_after is the net."""
    if not _names_record(cmd):
        return False
    body = _HEREDOC.sub("<<HEREDOC", cmd)
    if any(_names_record(m.group(1)) for r in (_REDIRECT, _CLOBBER) for m in r.finditer(body)):
        return True
    for toks, _, _ in segments(cmd):
        prog, args, _ = program(toks)
        if prog in _RM_LIKE and any(_names_record(a) for a in args):
            return True
        if prog in _CP_LIKE:  # the -t destination and the last argument: a "-t" may be another flag's value
            if any(_names_record(d) for d in _target_dirs(prog, args) or ()):
                return True
            plain = [a for a in args if not a.startswith("-")]
            if plain and _names_record(plain[-1]):
                return True
        if any(_names_record(a) for a in args) and writes_files(prog, args):
            return True
    return False


def record_check_after(cwd):
    """A message if the record changed outside the guard during the command (it is set aside, as record_load
    does); else None. A missing record, a busy lock or a failure is not a change."""
    try:
        rdir = record_dir(os.path.join(cwd, "x"))  # record_dir wants a doc path: its folder is cwd
        path = os.path.join(rdir, RECORD_FILE) if rdir else ""
        if not path or not os.path.isfile(path):
            return None
        with _rlock(rdir):
            _, sha = _record_read(rdir)
        if sha is not None:
            return None
        return ("DECISION GUARD: the last command changed the record of the user's decisions (" + path + "). "
                "Only the decision guard writes it. The record was set aside: decisions from earlier sessions now "
                "need the user's confirmation again. Tell the user.")
    except Exception as e:  # never lets a failure here skip judging the command
        log({"record_error": f"check {cwd}: {type(e).__name__}: {e}"[:200]})
        return None


TOOL_NOTE = "tool-written.json"  # session file: doc -> its lines (hashed) as a checked Write/Edit left it
TOOL_NOTE_DOCS = 200


def _line_hash(ln):
    return hashlib.sha1(fkey(ln).encode("utf-8", "ignore")).hexdigest()[:16]


_QUOTES = {0x2018: "'", 0x2019: "'", 0x201c: '"', 0x201d: '"'}


def curly(s):
    """The line with curly quotes, as Claude Code's Edit writes it when it matched curly ones on disk."""
    s = re.sub(r"(^|[\s(\[{\u2014\u2013])'", "\\1\u2018", s).replace("'", "\u2019")
    return re.sub(r'(^|[\s(\[{\u2014\u2013])"', "\\1\u201c", s).replace('"', "\u201d")


def text_after(tool, ti, quotes=False):
    """The doc's whole text once this Write/Edit/MultiEdit is done (None if it can't be told). quotes: also match
    curly quotes with straight ones, as Claude Code's Edit does. Not while the guard is on: the lines were judged
    with the status lines_for_tool saw, and the note of checked lines must hold that same status."""
    if tool == "Write":
        return ti.get("content", "")
    path = ti.get("file_path", "")
    text = read_text(path) if os.path.isfile(path) else ""
    if text is None:
        return None
    for e in ti.get("edits") or [ti]:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        if quotes and old and old not in text:  # same length either way
            plain, want, at = text.translate(_QUOTES), old.translate(_QUOTES), 0
            parts, i = [], plain.find(want)
            while i >= 0:
                parts += [text[at:i], new]
                at = i + len(want)
                i = plain.find(want, at) if e.get("replace_all") else -1
            text = "".join(parts) + text[at:]
            continue
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def note_tool_write(session_id, path, judged, after, tid):
    """A Write/Edit the guard let through: the lines its check judged OK (`judged`), each with its tool call `tid`,
    and the doc's status. A shell command at the same time or later doesn't judge them again in this doc (see
    _drop_tool_written). Lines noted earlier stay while the doc still holds them (`after`: its text once this
    write is done) and its status is the same. Lines the doc only held from disk are never noted: a shell command
    may have just written them."""
    d = session_dir(session_id)
    st = doc_status(after)
    now = {_line_hash(x) for x in after.splitlines()}
    with locked(d):
        note = load(d, TOOL_NOTE, {})
        p = os.path.realpath(path)
        old = note.pop(p, None) or {}  # newest last, so the oldest goes first when there are too many
        keep = {h: t for h, t in (old.get("lines") or {}).items() if h in now} if old.get("status") == st else {}
        keep.update({_line_hash(ln): tid for ln in judged})
        note[p] = {"status": st, "lines": keep}
        for gone in list(note)[:-TOOL_NOTE_DOCS]:
            del note[gone]
        save_json(d, TOOL_NOTE, note)


def _drop_tool_written(d, lines, src, ctx, transcript_path):
    """The lines a checked Write/Edit of this session put in the same doc, its status unchanged and the call not
    denied by the user: not judged again. A line the docs this command changed no longer hold leaves the note, so
    writing it back later is judged. If denied calls can't be told, nothing is dropped. Returns (lines left, how
    many were dropped)."""
    if not lines and not ctx.get("changed"):
        return lines, 0
    note = load(d, TOOL_NOTE, {})
    if not note:
        return lines, 0
    ids = {t for n in note.values() for t in (n.get("lines") or {}).values()}
    denied = OwnIndex(d, session_logs(transcript_path)).denied(ids) if ids else set()
    if denied is None:
        return lines, 0
    texts = {}

    def text(p):
        if p not in texts:
            texts[p] = read_text(p)
        return texts[p]
    with locked(d):
        note, dirty = load(d, TOOL_NOTE, {}), False
        for p in ctx.get("changed", []):
            n = note.get(os.path.realpath(p))
            if n:
                t = text(p)
                now = {_line_hash(x) for x in t.splitlines()} if t is not None else set()
                k = {h: tid for h, tid in (n.get("lines") or {}).items() if h in now}
                if len(k) != len(n.get("lines") or {}):
                    n["lines"], dirty = k, True
        if dirty:
            save_json(d, TOOL_NOTE, note)
    keep = []
    for ln in lines:
        p = src.get(ln, "")
        n = note.get(os.path.realpath(p)) if p else None
        tid = (n.get("lines") or {}).get(_line_hash(ln)) if n else None
        if tid is not None and tid not in denied and doc_status(text(p) or "") == n.get("status"):
            continue
        keep.append(ln)
    return keep, len(lines) - len(keep)


def off_revoke(d, items, data):
    """Lines written unjudged while the guard is off: see record_revoke. A revoke that could not be written keeps its
    line waiting, so its doc backs nothing until the line is checked once the guard is on again."""
    failed = record_revoke(items, data.get("transcript_path", ""))
    add_pending(d, [{"line": ln, "path": p, "t": time.time(), "tries": 0} for ln, p in failed])


def off_write(tool, ti, data):
    """A Write/Edit while the guard is off. Whole lines of the doc before and after are compared, not the edit's own
    text: an edit of one word can complete a saved decision's line. Lines it removes leave the note of checked lines
    (note_tool_write), so writing them back later is new writing."""
    path = ti.get("file_path") or ""
    after = text_after(tool, ti, quotes=True)
    if after is None or not path.lower().endswith(DOC_EXT):
        return
    held = {fkey(x) for x in (read_text(path) or "").splitlines()}  # reformatted lines are not new
    # the edit's own lines too, in case the tool applied it in a way text_after did not foresee
    own = [e.get("new_string") or "" for e in ti.get("edits") or [ti]]
    new = dict.fromkeys(x.strip() for t in [after] + own for x in t.splitlines() if x.strip() and fkey(x) not in held)
    if tool != "Write":
        new.update(dict.fromkeys(curly(x) for x in list(new)))
    off_revoke(session_dir(data["session_id"]), [(x, os.path.abspath(path)) for x in new if fkey(x) not in held], data)
    if not in_temp(path):
        note_tool_write(data["session_id"], path, [], after, data.get("tool_use_id") or "?")


def bash_post(data, off=False):
    msg = record_check_after(data.get("cwd") or os.getcwd())
    out = _bash_post(data, off)
    if not msg:
        return out
    if out and out.get("decision") == "block":
        return {**out, "reason": msg + "\n\n" + out.get("reason", "")}
    return {"decision": "block", "reason": msg + (("\n\n" + out["systemMessage"]) if out and out.get("systemMessage") else "")}


def _bash_post(data, off=False):
    """off: the user switched the guard off. Nothing is judged and nothing waiting is given up on; the changed docs
    are still noted (so these lines are not judged once it is on again) and a saved decision written back into its
    doc backs nothing, as for any line left on disk unchecked."""
    d = session_dir(data.get("session_id"))
    sess = (data.get("session_id") or "")[:8]
    cwd, cmd = data.get("cwd") or os.getcwd(), (data.get("tool_input") or {}).get("command", "")
    with locked(d):
        lines, src, since, ctx = bash_post_diff(d, cwd, cmd, data.get("tool_use_id") or "?", data)
        queued = load(d, "pending.json", [])
        if queued:
            save_json(d, "pending.json", [])
    try:
        lines, by_tool = _drop_tool_written(d, lines, src, ctx, data.get("transcript_path", ""))
    except Exception as e:  # can't tell: judge them all, as before
        by_tool = 0
        log({"error": f"tool note: {type(e).__name__}: {e}"[:200], "session": sess})
    try:
        kinds = trace(data, d, lines, src, ctx) if lines else {}
    except Exception as e:  # tracing failed: judge every line (the old behaviour), never lose them
        log({"error": f"trace: {e}"[:300], "session": sess})
        kinds = {ln: "code" for ln in lines}
    lines = [ln for ln in lines if kinds.get(ln) in ("own", "code")]
    if by_tool:
        log({"session": sess, "skipped_checked_by_write": by_tool})
    if off and queued:
        add_pending(d, queued)
        queued = []
    now, retry, gave_up = time.time(), [], []
    follow_until = now + 1.5
    for e in queued:
        if is_temp(e["path"]):
            continue  # waiting from before temp folders were skipped
        if not still_in_file(e):
            p = moved_to(e, ctx["paths"], follow_until)
            if not p:
                continue  # fixed or deleted since: nothing left to judge
            e = {**e, "path": p}  # moved or renamed: still this session's unjudged line
        if now - e["t"] > PENDING_HOURS * 3600 or e["tries"] >= PENDING_TRIES:
            gave_up.append(e)
        else:
            retry.append(e)
    never_checked(sess, gave_up, "retries used up")
    holds, had = {}, {}  # doc this command changed -> fkeys of its lines now / before the command

    def keys_of(t):
        return {fkey(x) for x in t.splitlines()} if t is not None else set()

    def docs_of(ln, first):
        """`first` (the doc the line is recorded under) and every other doc this command wrote the line into: it
        holds the line now and did not before. A doc that already held it (the user's own decision) is left out."""
        out, k = [first] if first else [], fkey(ln)
        for p in ctx.get("changed", []):
            if p not in holds:
                holds[p] = keys_of(read_text(p))
            if k in holds[p] and p not in out:
                if p not in had:
                    h = ctx.get("before", {}).get(p)
                    had[p] = keys_of(get_blob(h) if h else None)
                if k not in had[p]:
                    out.append(p)
        return out
    if off:
        off_revoke(d, [(ln, p) for ln in lines for p in docs_of(ln, src.get(ln))], data)
        return None
    # left in their docs unchecked: a saved decision they repeat there backs nothing from now on, in any session.
    # A revoke that could not be written keeps its line waiting (its doc backs nothing, the revoke is tried again)
    # and nothing in this call is backed by the record.
    by_line = {e["line"]: e for e in gave_up}
    unrevoked = record_revoke([(e["line"], p) for e in gave_up for p in docs_of(e["line"], e["path"])],
                              data.get("transcript_path", ""))
    use_record = not unrevoked
    if unrevoked:
        add_pending(d, [{**by_line[ln], "path": p} for ln, p in unrevoked])
        log({"session": sess, "record_failed": "a needed revoke was not written: the record is not used in this call"})
    entry = {e["line"]: e for e in retry}
    for ln in lines:
        entry.setdefault(ln, {"line": ln, "path": src.get(ln, ""), "t": now, "tries": 0})
    todo = list(entry)  # earlier unjudged lines first, then this command's
    notes = []
    if gave_up:
        notes.append(f"decision-guard: {len(gave_up)} line(s) could not be checked after several tries and were "
                     "given up on (listed in the guard log as never_checked): "
                     + "; ".join(f"{os.path.basename(e['path'])}: {e['line'][:80]}" for e in gave_up[:3]))
    if not todo:
        return {"systemMessage": notes[0]} if notes else None
    files = list(dict.fromkeys(entry[ln]["path"] for ln in todo))
    names = ", ".join(os.path.basename(p) for p in files[:5])
    left = []
    # saved first, as one more try: if judging fails or the hook is killed, the next command still has them
    add_pending(d, [{**entry[ln], "tries": entry[ln]["tries"] + 1} for ln in todo])
    # the record counts a saved decision only if its line was in its doc before this command: the docs of the
    # lines judged are read as they were before it; other docs it changed count only lines they held both before
    # and after it. A doc holding a line still waiting for its check (written by an earlier command while the
    # judge was down) backs nothing. Texts are read only if a saved decision needs them.
    def was(p):
        return get_blob(ctx["before"][p]) if p in ctx["before"] else None
    makers = {p: (lambda p=p: kept_lines(was(p), read_text(p))) for p in ctx.get("changed", []) if p}
    makers.update({p: (lambda p=p: was(p)) for p in files if p})
    makers.update({e["path"]: (lambda: None) for e in retry + gave_up})
    before = Lazy(makers)
    try:
        rot, _ = find_rot(data.get("transcript_path", ""), todo, "bash: " + names, leftover=left, files=files,
                          src={ln: entry[ln]["path"] for ln in todo} if use_record else None, before=before)
    except judge.JudgeBusy:  # turned away before judging anything: not a try, the lines keep their count
        drop_pending(d, {(entry[ln]["path"], ln) for ln in todo})
        add_pending(d, [entry[ln] for ln in todo])
        raise
    # flagged, but already on disk: a saved decision they repeat in its own doc backs nothing from now on. A revoke
    # that could not be written keeps its line waiting under that doc.
    unrevoked = record_revoke([(ln, p) for ln, _ in rot for p in docs_of(ln, entry[ln]["path"])],
                              data.get("transcript_path", ""))
    drop_pending(d, {(entry[ln]["path"], ln) for ln in todo})  # judged (or left over, re-added below)
    add_pending(d, [entry[ln] for ln in left] + [{**entry[ln], "path": p, "tries": entry[ln]["tries"] + 1}
                                                  for ln, p in unrevoked])
    if left:
        notes.append(f"decision-guard: {len(left)} line(s) not checked yet (too many, or the judge was slow); "
                     "they will be checked after your next shell command.")
    if rot:
        rfiles = list(dict.fromkeys(p for ln, _ in rot for p in docs_of(ln, entry[ln]["path"])))
        earlier = [ln for ln, _ in rot if ln in {e["line"] for e in retry}]
        shared = [ln for ln, _ in rot if kinds.get(ln) == "code"]
        return {"decision": "block", "reason": explain("shell write to " + names, rot)
                + "\n\nFiles with flagged lines:\n" + "\n".join(f"  - {p}" for p in rfiles[:5]) + "\n"
                + (f"{len(earlier)} of these lines were written by an earlier command, when the check could not run.\n"
                   if earlier else "")
                + "The file was already written. "
                + ("These lines trace back to your own tool calls (text you typed, or your edit of existing words): "
                   "fix them now.\n" if len(shared) < len(rot) else "")
                + (f"{len(shared)} line(s) are new text that appeared while your command ran code you wrote, and no "
                   "other source has them:\n" + "\n".join(f"  - {ln[:120]}" for ln in shared[:5]) + "\n"
                   "If your code wrote them, fix them. If it did not (another program changed the same file at the "
                   "same moment), do NOT edit, revert or dismiss them: tell the user which file and lines were "
                   "flagged and let the user decide.\n" if shared else "")
                + ("\n" + "\n".join(notes) if notes else "")}
    return {"systemMessage": "\n".join(notes)} if notes else None


def kept_lines(old, new):
    """The lines of `old` whose words are still in `new`; None if either is unknown."""
    if old is None or new is None:
        return None
    keep = {fkey(x) for x in new.splitlines()}
    return "\n".join(x for x in old.splitlines() if fkey(x) in keep)


def moved_from(p, before):
    """The before-copy of the watched doc p was most likely moved from: same name, gone from its old place."""
    src = [q for q in before if q != p and os.path.basename(q) == os.path.basename(p) and not os.path.exists(q)]
    return get_blob(before[src[0]]) if len(src) == 1 else None


def under(p, roots):
    """Is p inside one of the folders scan() walks for these roots?"""
    return any(p.startswith((git_root(r) or r).rstrip("/") + "/") for r in roots)


def bash_post_diff(d, cwd, cmd, tid, data=None):
    now = time.time()
    inflight = running(load(d, "inflight.json", {}), now, data)
    me = inflight.pop(tid, None) or {"t": now - 1, "roots": []}
    # a change counts as this session's if made after the earliest of: this command's start,
    # or any sibling command still running (its write may land in a file this command sees first)
    since = min([me["t"]] + [v["t"] for v in inflight.values()])
    save_json(d, "inflight.json", inflight)
    roots = list(dict.fromkeys(me["roots"] + roots_for(cwd, cmd)))
    idx, dirty = load(d, "index.json", {}), False
    lines, touched, src = [], [], {}
    before = {p: rec[2] for p, rec in idx.items() if len(rec) > 2}  # each doc's copy from before this command
    before_hashes, moved_whole = {h for h in before.values() if h != EMPTY_HASH}, []
    git = load(d, git_file(tid), {})
    made = record_made_commits(d, git, me["t"])
    SESSION_STARTED[0] = session_started(d)
    for k in inflight:  # a running sibling's start state is older, so it knows more commits as "before"
        for g, st in load(d, git_file(k), {}).items():
            git.setdefault(g, st)
    cmds = [c for c in [cmd] + [v.get("cmd", "") for v in inflight.values()] if c]  # siblings may have made it
    gfiles, git_deadline, from_git = {}, time.time() + TRACE_SECONDS, []
    found = scan(roots, cmd)
    changed = []  # docs changed or made since the copy taken before this command (or found for the first time)
    for p, meta in found.items():
        rec = idx.get(p)
        if rec and rec[:2] == meta:
            continue
        changed.append(p)
        g = git_root(os.path.dirname(p)) if meta[0] >= since - 1 else None
        if g:
            if g not in gfiles:
                st = git_state(g)
                gfiles[g] = git_old_files(g, git.get(st["key"]) if st else None, since, cmds, git_deadline,
                                          made=made.get(st["key"] if st else "", ()))
            if gfiles[g]:
                try:
                    raw = open(p, "rb").read()
                except OSError:
                    raw = None
                sha = git_blob_sha(raw) if raw is not None else None
                if sha and (sha in gfiles[g].get(os.path.relpath(p, g), ()) or sha in gfiles[g].get(ANY_PATH, ())):
                    from_git.append(p)  # the whole file is a version git had before: nothing new written
                    idx[p], dirty = meta + [put_blob(raw.decode("utf-8", "ignore"))], True
                    continue
        new = read_text(p)
        if new is None:
            continue
        h = hashlib.sha1(new.encode("utf-8", "ignore")).hexdigest()
        if h in before_hashes and before.get(p) != h:
            # the whole file equals a watched doc as it was before this command (mv, cp, a renamed folder):
            # old text in a new place, nothing new written
            moved_whole.append(p)
            idx[p], dirty = meta + [put_blob(new)], True
            continue
        try:
            fst = os.stat(p)
        except OSError:
            continue
        # mv and cp -p keep a file's old modified time; its change time (ctime) still moves, so a doc
        # written elsewhere and moved in is still seen
        # a doc missing from a complete before-list arrived during the command (e.g. its folder was moved in),
        # whatever its dates say
        arrived = not rec and me.get("complete") and under(p, me["roots"])
        moved_in = meta[0] < since - 1 and (since - 1 <= fst.st_ctime or arrived)
        if meta[0] < since - 1 and not moved_in:
            old = None   # changed before any running command started (another session, an editor): don't judge
        elif rec:
            old = get_blob(rec[2]) if len(rec) > 2 else git_head_text(p)
        elif getattr(fst, "st_birthtime", 0) >= since - 1:
            old = ""     # created by this session's command
        elif moved_in or arrived:
            # moved in (and maybe changed in the same command): what git had, or the watched doc of the same
            # name that is gone now (mv, git mv), is old; everything else is new (then traced)
            old = git_head_text(p) or moved_from(p, before) or ""
        else:
            old = git_head_text(p)  # modified, never seen: compare to git if possible, else skip
        if old is not None:
            nl = with_status(new_lines_shell(new, old), new)
            if nl:
                lines += nl
                touched.append(p)
                for ln in nl:
                    src.setdefault(ln, p)
        idx[p], dirty = meta + [put_blob(new)], True  # judged (or skipped) once: siblings won't repeat it
    if dirty:
        save_json(d, "index.json", idx)
    if from_git:
        log({"session": ((data or {}).get("session_id") or "")[:8], "skipped_whole_file_from_git": len(from_git),
             "files": [os.path.basename(p) for p in from_git[:20]]})
    if moved_whole:
        log({"session": ((data or {}).get("session_id") or "")[:8], "skipped_whole_file_moved": len(moved_whole),
             "files": [os.path.basename(p) for p in moved_whole[:20]]})
    try:
        os.remove(os.path.join(d, git_file(tid)))
    except OSError:
        pass
    live = {git_file(k) for k in inflight}
    for f in os.listdir(d):  # start states of commands whose end never came
        if f.startswith("git-") and f not in live and now - os.path.getmtime(os.path.join(d, f)) > INFLIGHT_MAX_AGE:
            try:
                os.remove(os.path.join(d, f))
            except OSError:
                pass
    ctx = {"since": since, "t": me["t"], "cmds": cmds, "git": git, "before": before, "made": made,
           "paths": list(found), "changed": changed}
    return lines, src, since, ctx


# ---------- main ----------

def rejected_message(e):
    """Why nothing was judged. A wrong model name isn't the content's fault, so don't tell the agent to split the write."""
    if "does not exist" in str(e) or "not a valid model" in str(e):
        return (f"DECISION GUARD: the decision model \"{MODEL}\" wasn't found ({str(e)[:160]}), so nothing was judged and this "
                "is not allowed through. Tell the user: fix the model name with /plugin configure "
                "decision-guard@decision-guard, or leave it empty for the default.")
    return (f"DECISION GUARD: could not check this content ({str(e)[:200]}). "
            "Nothing was judged, so it is not allowed through. Split the write into smaller pieces "
            "or shorten very long lines, then retry.")


def main():
    data = json.load(sys.stdin)
    judge.BUSY_FILE = os.path.join(STATE, "judge-busy")  # shared by hooks and sessions: see judge.BUSY_SECONDS
    if data.get("session_id"):
        OK_FILE[0] = os.path.join(session_dir(data["session_id"]), "judged-ok.txt")
    event, tool = data.get("hook_event_name"), data.get("tool_name", "")
    unjudged = None
    use_saved_log(data)
    if event == "UserPromptSubmit":
        return
    off = guard_off(data.get("transcript_path") or "")  # nothing is judged; the record stays protected
    try:
        if tool == "Bash":
            if event == "PreToolUse":
                cmd = (data.get("tool_input") or {}).get("command", "")
                if record_named_in(cmd):
                    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                          "permissionDecision": "deny", "permissionDecisionReason": RECORD_DENY}}))
                    return
                bash_pre(data)
                return
            out = bash_post(data, off)
            if os.environ.get("DECISION_GUARD_DEBUG"):  # tests: proof the after-step finished
                log({"session": (data.get("session_id") or "")[:8], "post_done": True,
                     "secs": round(time.time() - HOOK_T0, 2), "blocked": bool(out and out.get("decision"))})
            if out:
                print(json.dumps(out))
            return
        if tool == "Artifact":
            out = None if off else artifact_pre(data)
            if out:
                print(json.dumps(out))
            return
        ti = data.get("tool_input") or {}
        if event == "PreToolUse" and tool in ("Write", "Edit", "MultiEdit", "NotebookEdit") \
                and is_record_path(ti.get("file_path") or ti.get("notebook_path") or ""):
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                  "permissionDecision": "deny", "permissionDecisionReason": RECORD_DENY}}))
            return
        if off:
            if tool in ("Write", "Edit", "MultiEdit") and data.get("session_id"):
                off_write(tool, ti, data)
            return
        where, lines = lines_for_tool(tool, data.get("tool_input") or {})
        src = before = None
        if tool in ("Write", "Edit", "MultiEdit") and where:
            unjudged = (where, lines)  # if the judge is down, the next shell command re-checks these
            # the record: the doc on disk is still the old one. A doc holding a line still waiting for its check
            # (written while the judge was down) backs nothing, as after a shell command.
            if lines and data.get("session_id"):
                try:
                    d = session_dir(data["session_id"])
                    with _rlock(d):  # the session's lock, given up after LOCK_WAIT
                        pend = load(d, "pending.json", [])
                    before = {e["path"]: None for e in pend if isinstance(e, dict) and e.get("path")} or None
                    src = {ln: os.path.abspath(where) for ln in lines}
                except Exception as e:  # can't tell: judged as before, without the record
                    log({"record_failed": f"session state: {type(e).__name__}: {e}"[:200],
                         "session": data["session_id"][:8]})
                    src = before = None
        rot, _ = find_rot(data.get("transcript_path", ""), lines, tool,
                          files=[where] if where and where != tool else None, src=src, before=before)
        if not rot and tool in ("Write", "Edit", "MultiEdit") and data.get("session_id") \
                and where.lower().endswith(DOC_EXT) and not in_temp(where):
            try:
                after = text_after(tool, ti)
                if after is not None:
                    note_tool_write(data["session_id"], where, lines, after, data.get("tool_use_id") or "?")
            except Exception as e:  # the note only saves judging later: never let it fail the write
                log({"error": f"tool note: {type(e).__name__}: {e}"[:200], "session": data["session_id"][:8]})
        if rot:
            saved_cancel(data)
            print(json.dumps({"hookSpecificOutput": {
                "hookEventName": "PreToolUse", "permissionDecision": "deny",
                "permissionDecisionReason": explain(os.path.basename(where) or tool, rot)}}))
    except judge.ContentRejected as e:  # the content itself defeated the check: don't let it through
        log({"error": "content rejected: " + str(e)[:280], "tool": tool, "event": event,
             "session": (data.get("session_id") or "")[:8]})
        msg = rejected_message(e)
        if event == "PreToolUse" and tool != "Bash":
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                              "permissionDecision": "deny", "permissionDecisionReason": msg}}))
        elif tool == "Bash" and event != "PreToolUse":
            print(json.dumps({"decision": "block", "reason": msg + " The file was already written: check it now."}))
    except Exception as e:  # network/service outage: fail open, but visibly
        log({"error": str(e)[:300], "tool": tool, "event": event,
             "session": (data.get("session_id") or "")[:8]})
        if unjudged and unjudged[1]:
            try:  # if the write happens, its lines are judged after the next shell command. A line whose words the
                # doc already holds (only its formatting changes) is not new, as for shell writes: queued, it would
                # be judged later beside its own saved decision and revoke it
                held = {fkey(x) for x in (read_text(unjudged[0]) or "").splitlines()}
                add_pending(session_dir(data.get("session_id")),
                            [{"line": ln, "path": unjudged[0], "t": time.time(),
                              "tries": 0 if isinstance(e, judge.JudgeBusy) else 1}
                             for ln in dict.fromkeys(unjudged[1]) if fkey(ln) not in held])
            except OSError:
                pass
        if isinstance(e, judge.JudgeOverBudget):
            msg = "decision-guard: the OpenRouter key's spending limit is reached, so this was not checked" + (
                "; its lines are checked after a later shell command, once the limit resets." if (unjudged and unjudged[1])
                or tool == "Bash" else ".")
        elif isinstance(e, judge.JudgeDropped):
            msg = "decision-guard: the connection to the decision model dropped, so this was not checked" + (
                "; its lines are checked after a later shell command." if (unjudged and unjudged[1])
                or tool == "Bash" else ".")
        elif isinstance(e, judge.JudgeBusy):
            msg = "decision-guard: the decision model is busy (rate limited), so this was not checked" + (
                "; its lines are checked after a later shell command." if (unjudged and unjudged[1])
                or tool == "Bash" else ".")
        else:
            msg = f"decision-guard: check skipped ({str(e)[:120]})"
        print(json.dumps({"systemMessage": msg}))


if __name__ == "__main__":
    main()
