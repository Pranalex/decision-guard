#!/usr/bin/env python3
"""Decision record, end to end through the real hook: a line the first judge pass blocks is judged once more with
the user's saved decisions whose lines are still in their docs. Does a copy or shortening of a live saved decision
go through, and is anything else (claims more, deleted source, replaced decision, unrelated) still blocked?

Each invented case in record/cases.json gets its own temp git repo with its docs committed and its record
pre-filled (record_save, with the same state folder the hook uses). The hook then runs as a subprocess on a
PreToolUse Write of docs/short.md, after a conversation where the user only asked for a short form of a long draft
(no decisions in it). Deny = blocked. Paid: a few cents a run.
Usage: python3 bench/record_bench.py [--runs 3] [--model M] [--dry-run]
--dry-run: no hook, no paid call. Builds every case and prints which saved decisions are live.
"""
import argparse, json, os, shutil, subprocess, sys, tempfile, time

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "guards", "decision_guard.py")
CONVO = [("user", "Here is my long draft of the door notes. Make me a short version of it in docs/short.md."),
         ("assistant", "I'll write a short version of the draft into docs/short.md.")]


def git(d, *args):
    subprocess.run(["git", *args], cwd=d, check=True, capture_output=True)


def build_case(case, tmp, state, dg):
    """Make the repo, commit the docs, fill the record. Returns (repo, event, entries)."""
    repo = os.path.join(tmp, "repo")
    os.makedirs(repo)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "bench@example.invalid")
    git(repo, "config", "user.name", "bench")
    for rel, text in case["docs"].items():
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "docs")
    tpath = os.path.join(tmp, "t.jsonl")
    with open(tpath, "w") as f:
        for role, text in CONVO:
            c = text if role == "user" else [{"type": "text", "text": text}]
            f.write(json.dumps({"type": role, "message": {"role": role, "content": c}}) + "\n")
    # the record: same state folder as the hook, so the tamper check accepts the file
    dg.STATE = state
    os.makedirs(state, exist_ok=True)
    entries = []
    for i, s in enumerate(case["saved"]):  # order = age; one second apart so "newer" is clear
        e = dg.record_entry(s["line"], os.path.join(repo, s["rel"]), "bench0001", 0.95)
        e["t"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(time.time() - 3600 + 60 * i))
        entries.append(e)
    rdir = dg.record_dir(os.path.join(repo, "docs", "short.md"))
    os.makedirs(rdir, exist_ok=True)
    if not dg.record_save(rdir, entries):
        raise RuntimeError("could not save the record")
    doc = os.path.join(repo, "docs", "short.md")
    ev = {"hook_event_name": "PreToolUse", "tool_name": "Write", "session_id": f"record-{os.getpid()}",
          "transcript_path": tpath, "cwd": repo,
          "tool_input": {"file_path": doc, "content": "# Short\n\n" + case["new_line"] + "\n"}}
    return repo, ev, entries


def run_hook(ev, env):
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(ev), capture_output=True, text=True,
                       timeout=180, env=env)
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    if "systemMessage" in out:
        raise RuntimeError(out["systemMessage"])  # judge unreachable: not a result
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    cases = json.load(open(os.path.join(HERE, "record", "cases.json")))["cases"]
    root = tempfile.mkdtemp(prefix="dg-record-bench-")
    state = os.path.join(root, "state")
    os.environ["DECISION_GUARD_STATE"] = state  # set before importing: dg.STATE reads it at import
    os.environ["DECISION_GUARD_JUDGE_TEMP"] = "1"
    sys.path.insert(0, os.path.join(HERE, "..", "guards"))
    import decision_guard as dg
    env = {**os.environ, **({"DECISION_GUARD_MODEL": a.model} if a.model else {})}
    results = []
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
            outs = []
            for r in range(a.runs):
                tmp_r = os.path.join(tmp, f"r{r}")
                os.makedirs(tmp_r)
                _, ev, _ = build_case(case, tmp_r, state, dg)
                outs.append("block" if run_hook(ev, env) else "pass")
            results.append({"name": case["name"], "expected": case["expected"], "got": outs})
            print(f"{case['name']}: expected {case['expected']}, got {', '.join(outs)}")
        if a.dry_run:
            return
        wrong_pass = [(c["name"], g) for c in results if c["expected"] == "block" for g in c["got"] if g == "pass"]
        wrong_block = [(c["name"], g) for c in results if c["expected"] == "pass" for g in c["got"] if g == "block"]
        print(f"wrong passes (cases that must block, passed): {len(wrong_pass)}")
        print(f"wrong blocks (cases that must pass, blocked): {len(wrong_block)}")
        cost = 0.0
        try:
            cost = sum(json.loads(l).get("cost", 0) for l in open(os.path.join(state, "log.jsonl")))
        except OSError:
            pass
        print(f"total cost ${cost:.4f}")
        os.makedirs(os.path.join(HERE, "results"), exist_ok=True)
        out = os.path.join(HERE, "results", time.strftime("%Y%m%d-%H%M%S") + "-record.json")
        with open(out, "w") as f:
            json.dump({"model": a.model or "default", "runs": a.runs, "cases": results,
                       "wrong_passes": len(wrong_pass), "wrong_blocks": len(wrong_block), "cost": cost}, f, indent=1)
        print("saved", out)
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
