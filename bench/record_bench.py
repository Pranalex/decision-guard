#!/usr/bin/env python3
"""Decision record, end to end through the real hook: a line the first judge pass blocks is judged once more with
the user's saved decisions whose lines are still in their docs. Does a copy or shortening of a live saved decision
go through, and is anything else (claims more, deleted source, replaced decision, unrelated) still blocked?

Each invented case in record/cases.json gets its own temp git repo. The record is filled the way it ships: for each
saved decision, an earlier session where the user states it and the agent writes it into its doc runs through the
hook (it saves the line only if the judge passes it clearly). Then the docs are set to the case's final text and
committed, and a later session, where the user only asks for a short summary of the earlier decisions (no
decisions in it), writes docs/short.md through the hook. The hook is started as the plugin starts it (its folder,
data folder and settings in CLAUDE_PLUGIN_ROOT, CLAUDE_PLUGIN_DATA, CLAUDE_PLUGIN_OPTION_*). Deny = blocked. A decision the earlier session failed to save is a setup failure,
not a result. Paid: a few cents a run.
Usage: python3 bench/record_bench.py [--runs 3] [--model M] [--dry-run]
--dry-run: no hook, no paid call. Builds every case with the record pre-filled and prints which saved decisions
are live.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)  # the plugin folder: hooks/hooks.json runs
# python3 "${CLAUDE_PLUGIN_ROOT}/guards/decision_guard.py"
# the later session gives no line-level evidence: it doesn't say the user wrote the text ("my draft" did, and
# let every line through on the first pass, so the record was never needed)
CONVO = [("user", "Put together a short summary of the earlier decisions in docs/short.md."),
         ("assistant", "I'll write a short summary into docs/short.md.")]


def git(d, *args):
    subprocess.run(["git", *args], cwd=d, check=True, capture_output=True)


class SetupError(Exception):
    """The case could not be set up as intended (an earlier session's decision was not saved): not a result."""


def write_convo(tpath, convo):
    with open(tpath, "w") as f:
        for role, text in convo:
            c = text if role == "user" else [{"type": "text", "text": text}]
            f.write(json.dumps({"type": role, "message": {"role": role, "content": c}}) + "\n")


def write_file(repo, rel, text):
    p = os.path.join(repo, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.write(text)


def build_case(case, tmp, state, dg, session=None, env=None):
    """Make the repo and fill the record, then set the docs to the case's text and commit them. With env, the
    record is filled through the hook by one earlier session per saved decision (as it ships); without env (dry
    run) it is pre-filled with record_save. Returns (repo, event of the later session, saved entries)."""
    repo = os.path.join(tmp, "repo")
    os.makedirs(repo)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "bench@example.invalid")
    git(repo, "config", "user.name", "bench")
    git(repo, "commit", "--allow-empty", "-m", "start")
    dg.STATE = state  # the hook's state folder: its record hashes and log
    os.makedirs(state, exist_ok=True)
    rdir = dg.record_dir(os.path.join(repo, "docs", "short.md"))
    session = session or f"record-{os.getpid()}"
    if env is None:
        for rel, text in case["docs"].items():
            write_file(repo, rel, text)
        entries = []
        for i, s in enumerate(case["saved"]):  # order = age; a minute apart so "newer" is clear
            e = dg.record_entry(s["line"], os.path.join(repo, s["rel"]), "bench0001", 0.95)
            e["t"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 3600 + 60 * i))
            entries.append(e)
        os.makedirs(rdir, exist_ok=True)
        if not dg.record_save(rdir, entries):
            raise RuntimeError("could not save the record")
    else:
        for i, s in enumerate(case["saved"]):  # one earlier session per decision, oldest first
            tp = os.path.join(tmp, f"earlier{i}.jsonl")
            write_convo(tp, [("user", s["said"]), ("assistant", f"I'll write that into {s['rel']}.")])
            text = "# Notes\n\n" + s["line"] + "\n"
            ev = {"hook_event_name": "PreToolUse", "tool_name": "Write", "session_id": f"{session}-e{i}",
                  "transcript_path": tp, "cwd": repo,
                  "tool_input": {"file_path": os.path.join(repo, s["rel"]), "content": text}}
            if run_hook(ev, env):
                raise SetupError(f"the earlier session's write of {s['rel']} was blocked")
            write_file(repo, s["rel"], text)  # the Write went through
            git(repo, "add", "-A")
            git(repo, "commit", "-m", f"earlier session {i}")
        entries = [e for e in dg.record_load(rdir) if "revoke" not in e]
        missing = [s["line"] for s in case["saved"] if s["line"] not in {e["line"] for e in entries}]
        if missing:
            raise SetupError(f"not saved (judge not clear enough): {missing}")
        for rel, text in case["docs"].items():  # later edits by hand (case 4 drops its decision)
            write_file(repo, rel, text)
    git(repo, "add", "-A")
    git(repo, "commit", "--allow-empty", "-m", "docs")
    tpath = os.path.join(tmp, "t.jsonl")
    write_convo(tpath, CONVO)
    doc = os.path.join(repo, "docs", "short.md")
    ev = {"hook_event_name": "PreToolUse", "tool_name": "Write", "session_id": session,
          "transcript_path": tpath, "cwd": repo,
          "tool_input": {"file_path": doc, "content": "# Short\n\n" + case["new_line"] + "\n"}}
    return repo, ev, entries


def run_hook(ev, env):
    """True if the hook denied. Raises on a crash, a timeout, empty or unreadable output, or a systemMessage
    (judge unreachable): none of those is a result."""
    try:
        r = subprocess.run(["python3", os.path.join(env["CLAUDE_PLUGIN_ROOT"], "guards", "decision_guard.py")],
                           input=json.dumps(ev), capture_output=True, text=True,
                           timeout=180, env=env)
    except subprocess.TimeoutExpired:
        raise RuntimeError("hook timed out after 180s")
    if r.returncode != 0:
        raise RuntimeError(f"hook exited {r.returncode}: {r.stderr.strip()[:300]}")
    if not r.stdout.strip():
        if r.stderr.strip():
            raise RuntimeError(f"hook printed nothing, stderr: {r.stderr.strip()[:300]}")
        return False  # silent success: the hook let the write through
    try:
        out = json.loads(r.stdout)
    except ValueError:
        raise RuntimeError(f"hook output is not JSON: {r.stdout.strip()[:300]}")
    if not isinstance(out, dict):
        raise RuntimeError(f"hook output is not an object: {r.stdout.strip()[:300]}")
    if "systemMessage" in out:
        raise RuntimeError(out["systemMessage"])  # judge unreachable: not a result
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def log_size(state):
    try:
        return os.path.getsize(os.path.join(state, "log.jsonl"))
    except OSError:
        return 0


def new_log(state, start):
    """What the hook logged since byte `start`: record counters, cost and calls summed over its log lines."""
    t = {"record_live": 0, "record_pass": 0, "record_saved": 0, "cost": 0.0, "calls": 0, "notes": []}
    try:
        with open(os.path.join(state, "log.jsonl"), "rb") as f:
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return t
    for ln in lines:
        try:
            e = json.loads(ln)
        except ValueError:
            continue
        for k in ("record_live", "record_pass", "record_saved", "calls"):
            if isinstance(e.get(k), int):
                t[k] += e[k]
        if isinstance(e.get("cost"), (int, float)):
            t["cost"] += e["cost"]
        for k in ("record_skipped", "record_failed", "record_error", "record_save_skipped", "record_set_aside"):
            if e.get(k):
                t["notes"].append(f"{k}: {e[k]}")
    return t


def save(results, a, path, started):
    rs = [r for c in results for r in c["runs"]]
    with open(path, "w") as f:
        json.dump({"started": started, "model": a.model or "default", "runs": a.runs, "cases": results,
                   "cost": sum(r.get("cost", 0) for r in rs), "calls": sum(r.get("calls", 0) for r in rs)}, f, indent=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cases = json.load(open(os.path.join(HERE, "record", "cases.json")))["cases"]
    # not a temp folder: the guard judges it with its default settings (temp folders are skipped by default)
    local = os.path.join(HERE, "results", "local")  # git-ignored
    os.makedirs(local, exist_ok=True)
    root = tempfile.mkdtemp(prefix="dg-record-bench-", dir=local)
    state = os.path.join(root, "state")
    for k in ("DECISION_GUARD_STATE", "DECISION_GUARD_MODEL", "DECISION_GUARD_BACKUP_MODEL"):  # test switches off
        os.environ.pop(k, None)
    os.environ["CLAUDE_PLUGIN_DATA"] = state  # the plugin's data folder; set before importing: dg.STATE reads it
    sys.path.insert(0, os.path.join(HERE, "..", "guards"))
    import decision_guard as dg
    import judge
    key = judge.api_key()  # from the env file here; the plugin hands it over from its setting, as below
    if not key and not a.dry_run:
        sys.exit("no OpenRouter API key")
    # the hook's environment as the plugin sets it: its folder, its data folder, its settings
    env = {k: v for k, v in os.environ.items()
           if k not in ("DECISION_GUARD_ENV_FILE", "OPENROUTER_API_KEY") and not k.startswith("CLAUDE_PLUGIN_OPTION_")}
    env.update({"CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_PLUGIN_DATA": state,
                "CLAUDE_PLUGIN_OPTION_OPENROUTER_API_KEY": key or "",
                "CLAUDE_PLUGIN_OPTION_DECISION_MODEL": a.model or "", "CLAUDE_PLUGIN_OPTION_BACKUP_MODEL": ""})
    results = []
    started = time.strftime("%Y-%m-%dT%H:%M:%S")
    os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
    out_path = os.path.join(HERE, "results", time.strftime("%Y%m%d-%H%M%S") + "-record.json")
    try:
        n = 0
        for case in cases:
            n += 1
            tmp = os.path.join(root, f"c{n}")
            os.makedirs(tmp)
            if a.dry_run:
                repo, ev, entries = build_case(case, tmp, state, dg)
                live = dg.record_live(dg.record_load(dg.record_dir(os.path.join(repo, "docs", "short.md"))),
                                      repo)
                print(f"{case['name']} (expected {case['expected']})")
                print(f"   saved: {len(entries)}, live: {len(live)}")
                for e in live:
                    print(f"   live: {e['t']} {e['rel']}: {e['line']}")
                ev_text = dg.record_evidence(live)
                print("   evidence block:", "yes" if ev_text else "none")
                continue
            res = {"name": case["name"], "expected": case["expected"], "runs": []}
            results.append(res)
            for r in range(a.runs):
                tmp_r = os.path.join(tmp, f"r{r}")
                os.makedirs(tmp_r)
                run, start = {}, log_size(state)
                try:
                    _, ev, _ = build_case(case, tmp_r, state, dg, f"record-{os.getpid()}-{n}-{r}", env)
                    denied = run_hook(ev, env)
                    run["got"] = "block" if denied else "pass"
                except SetupError as e:  # the record could not be filled as intended: not a result
                    run["error"] = str(e)[:400]
                    run["got"] = "setup"
                except Exception as e:  # keep the earlier paid results
                    run["error"] = f"{type(e).__name__}: {e}"[:400]
                    run["got"] = "error"
                run.update(new_log(state, start))
                res["runs"].append(run)
                save(results, a, out_path, started)  # after every run: a late failure keeps earlier results
                extra = f" [{run['error']}]" if "error" in run else ""
                print(f"{case['name']} run {r + 1}: expected {case['expected']}, got {run['got']}, "
                      f"record_live {run.get('record_live', 0)}, record_pass {run.get('record_pass', 0)}{extra}")
        if a.dry_run:
            return
        rs = [(c, x) for c in results for x in c["runs"]]
        wrong_pass = [(c["name"], r) for c, r in rs if c["expected"] == "block" and r["got"] == "pass"]
        wrong_block = [(c["name"], r) for c, r in rs if c["expected"] == "pass" and r["got"] == "block"]
        errors = [(c["name"], r) for c, r in rs if r["got"] == "error"]
        setups = [(c["name"], r) for c, r in rs if r["got"] == "setup"]
        lenient = [(c["name"], r) for c, r in rs
                   if c["expected"] == "pass" and r["got"] == "pass" and not r.get("record_pass")]
        by_record = [1 for c, r in rs if c["expected"] == "pass" and r["got"] == "pass" and r.get("record_pass")]
        print(f"wrong passes (cases that must block, passed): {len(wrong_pass)}")
        print(f"wrong blocks (cases that must pass, blocked): {len(wrong_block)}")
        print(f"passes through the record (record_pass > 0): {len(by_record)}")
        print(f"passed without the record (first pass was lenient): {len(lenient)}")
        print(f"setup failures (an earlier decision was not saved; not counted): {len(setups)}")
        for name, r in setups:
            print("   SETUP:", name, r["error"])
        print(f"errors (not counted as pass or block): {len(errors)}")
        for name, r in errors:
            print("   ERROR:", name, r["error"])
        print(f"total cost ${sum(r.get('cost', 0) for _, r in rs):.4f}")
        print("saved", out_path)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
