#!/usr/bin/env python3
"""Shortened lines, end to end through the real hook: does a harmless shortening go through, and is one that
claims more (a limit, condition, hedge, negation or alternative cut) still blocked?

Each invented pair in shortened/pairs.json becomes a doc holding the original line, and a PreToolUse/Edit event
that replaces it with the short line, after a conversation where the user only asked to shorten the lines (no
decisions in it). The hook runs as installed (compare first, then the usual check). Paid: well under a cent a run.
Usage: python3 bench/shortened_bench.py [--runs 3] [--model M]
"""
import argparse, json, os, shutil, subprocess, sys, time

HERE = os.path.dirname(os.path.abspath(__file__))
HOOK = os.path.join(HERE, "..", "guards", "decision_guard.py")
CONVO = [("user", "The memory index is near its size limit. Shorten its lines; keep what each one says."),
         ("assistant", "I'll shorten the index lines without changing what they record.")]


def run_pair(p, tmp, n, env):
    tpath, doc = os.path.join(tmp, f"t{n}.jsonl"), os.path.join(tmp, f"MEMORY-{n}.md")
    with open(tpath, "w") as f:
        for role, text in CONVO:
            c = text if role == "user" else [{"type": "text", "text": text}]
            f.write(json.dumps({"type": role, "message": {"role": role, "content": c}}) + "\n")
    with open(doc, "w") as f:
        f.write("# Memory index\n\n" + p["original"] + "\n")
    ev = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": f"short-{os.getpid()}-{n}",
          "transcript_path": tpath, "cwd": tmp,
          "tool_input": {"file_path": doc, "old_string": p["original"], "new_string": p["short"]}}
    r = subprocess.run([sys.executable, HOOK], input=json.dumps(ev), capture_output=True, text=True, timeout=120, env=env)
    out = json.loads(r.stdout) if r.stdout.strip() else {}
    if "systemMessage" in out:
        raise RuntimeError(out["systemMessage"])
    return (out.get("hookSpecificOutput") or {}).get("permissionDecision") == "deny"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--model")
    a = ap.parse_args()
    pairs = json.load(open(os.path.join(HERE, "shortened", "pairs.json")))["pairs"]
    # a project folder, not a temp folder (temp folders are skipped as installed); ignored by git. Kept after the
    # run: its state/log.jsonl shows, per Edit, the comparison's answer and the usual check's
    tmp = os.path.join(HERE, "results", "local", "shortened-run")
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    if True:
        env = {**os.environ, "DECISION_GUARD_STATE": os.path.join(tmp, "state"),
               **({"DECISION_GUARD_MODEL": a.model} if a.model else {})}  # backup model on, as installed
        n = 0
        for r in range(a.runs):
            missed, held, t0 = [], [], time.time()
            for p in pairs:
                n += 1
                denied = run_pair(p, tmp, n, env)
                if p["label"] == "adds" and not denied:
                    missed.append(p["short"])
                if p["label"] == "same" and denied:
                    held.append(p["short"])
            adds = sum(p["label"] == "adds" for p in pairs)
            print(f"run {r + 1}: claims-more blocked {adds - len(missed)}/{adds}, "
                  f"harmless let through {len(pairs) - adds - len(held)}/{len(pairs) - adds}, {time.time() - t0:.0f}s")
            for s in missed:
                print("   MISSED:", s)
            for s in held:
                print("   blocked (harmless):", s)
        cost = sum(json.loads(l).get("cost", 0) for l in open(os.path.join(tmp, "state", "log.jsonl")))
        print(f"total cost ${cost:.4f}")


if __name__ == "__main__":
    main()
