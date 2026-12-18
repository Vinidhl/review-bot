"""regisvaniscleuson.py: Regisvaniscleuson, a small agent loop shaped by "Reinventing the SDLC around superintelligence"
(https://grok.com/news/reinvent-the-sdlc-around-superintelligence). DRAFT, not yet run.

Principle -> code:
1. The codebase is the agent's memory      -> scan_copyable(): lists suppressions agents would copy.
2. Find what the agent copied first        -> scan_copyable() output goes into every prompt as "do not copy".
3. Turn judgment into mechanical checks    -> suggest_check(): a recurring failure becomes a lint/CI proposal, not a new rule.
4. Give agents hands and eyes              -> verify(): the bot runs the app/test command itself and reads the result.
5. Specify the evidence before the fix     -> evidence_spec(): asked and saved before any patch is attempted.
6. Bring back evidence an engineer can judge -> write_report(): spec, attempts, verify output, diff.
7. Start with a small loop you can trust   -> MAX_ATTEMPTS cap, one task per run, nothing merged or pushed.
8. Ablate rules                            -> "ablate" mode: same task with and without a rules file, compare.

Audit mode (Devin): watches the work of the AI coding agent Devin and only reports on it.
Hook: main() -> audit_loop() -> find_devin() (git) -> audit_commit() per new sha, which reuses verify(),
SUPPRESSIONS, record_failure(), suggest_check() and write_report(), so Devin's failures feed the same checks.
- Detection: branch names, author/committer name or email, commit message markers, and commits touching
  session marker files. Patterns: --devin-pattern / REGISVANISCLEUSON_DEVIN_PATTERN (regex, case-insensitive) and
  --devin-markers / REGISVANISCLEUSON_DEVIN_MARKERS (comma-separated paths, default ".devin").
- Each sha is checked out in a temporary detached git worktree, so the user's working tree is never touched.
- Flags: tests fail, added lines match SUPPRESSIONS, or a known failure signature from failures.json shows up.
- State: .regisvaniscleuson/audited.json (done shas), .regisvaniscleuson/devin-flags.json (with --flags-file), report-*.json.
- Never merges, pushes, rejects or edits Devin's branches. --fetch only runs "git fetch --all --prune".

LLM is pluggable: REGISVANISCLEUSON_LLM_CMD is a shell command that reads a prompt on stdin and prints a reply.
Without it the bot runs offline: it scans, writes the evidence prompt, and stops before patching.
Usage: python regisvaniscleuson.py run    --repo R --task "..." --verify "pytest -q" [--rules RULES.md]
       python regisvaniscleuson.py ablate --repo R --task "..." --verify "pytest -q" --rules RULES.md
       python regisvaniscleuson.py audit  --repo R --verify "pytest -q" [--watch --interval 300 --fetch --flags-file]
"""
import argparse, json, os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path

MAX_ATTEMPTS = int(os.environ.get("REGISVANISCLEUSON_MAX_ATTEMPTS", "3"))
SUPPRESSIONS = re.compile(r"eslint-disable|#\[allow\(|# *noqa|type: *ignore|@ts-ignore|nolint")
CODE_EXT = {".py", ".ts", ".tsx", ".js", ".rs", ".go", ".java"}

def llm(prompt):
    cmd = os.environ.get("REGISVANISCLEUSON_LLM_CMD")
    if not cmd:
        return None  # offline mode
    return subprocess.run(cmd, shell=True, input=prompt, capture_output=True, text=True, timeout=600).stdout

def sh(cmd, cwd):
    p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, timeout=1800)
    return p.returncode, (p.stdout + p.stderr)[-4000:]

def scan_copyable(repo):
    hits = []
    for f in Path(repo).rglob("*"):
        if f.suffix in CODE_EXT and ".git" not in f.parts and f.is_file():
            for i, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                if SUPPRESSIONS.search(line):
                    hits.append(f"{f.relative_to(repo)}:{i}: {line.strip()[:100]}")
    return hits

def evidence_spec(task, state):
    prompt = f"Task: {task}\nBefore any fix: what evidence would convince an engineer this change worked? Name the artifact (test output, trace, screenshot) and how to produce it."
    state["evidence_prompt"] = prompt
    return llm(prompt)

def verify(cmd, repo):
    code, out = sh(cmd, repo)
    return code == 0, out

def attempt(task, repo, verify_cmd, rules, hits, spec, state):
    feedback = ""
    for n in range(1, MAX_ATTEMPTS + 1):
        prompt = (f"Task: {task}\nEvidence required: {spec}\nRules:\n{rules or '(none)'}\n"
                  f"Do not copy these suppressed patterns:\n" + "\n".join(hits[:30]) +
                  f"\n{feedback}\nReply with only a unified diff.")
        diff = llm(prompt) or ""
        Path(repo, ".regisvaniscleuson.patch").write_text(diff)
        rc, apply_out = sh("git apply --whitespace=nowarn .regisvaniscleuson.patch", repo)
        if rc != 0:
            feedback = f"Patch failed to apply:\n{apply_out}"; state["attempts"].append({"n": n, "applied": False, "out": apply_out}); continue
        passed, out = verify(verify_cmd, repo)  # the agent sees the result itself
        state["attempts"].append({"n": n, "applied": True, "passed": passed, "verify": out, "diff": diff})
        if passed:
            return True
        sig = out.strip().splitlines()[-1][:120] if out.strip() else "no output"
        record_failure(repo, sig)
        sh("git apply -R .regisvaniscleuson.patch", repo)  # roll back and try again
        feedback = f"Attempt {n} failed verification:\n{out}"
    return False

def record_failure(repo, sig):
    log = Path(repo, ".regisvaniscleuson", "failures.json"); log.parent.mkdir(exist_ok=True)
    data = json.loads(log.read_text()) if log.exists() else {}
    data[sig] = data.get(sig, 0) + 1
    log.write_text(json.dumps(data, indent=2))

def suggest_check(repo):
    log = Path(repo, ".regisvaniscleuson", "failures.json")
    data = json.loads(log.read_text()) if log.exists() else {}
    return [f"Recurring ({c}x): {s} -> make it impossible with a lint rule, CI check or API change, not another prose rule."
            for s, c in data.items() if c >= 2]

def write_report(repo, state):
    out = Path(repo, ".regisvaniscleuson", f"report-{int(time.time())}.json"); out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(state, indent=2)); return out

def run(a, rules_text):
    hits = scan_copyable(a.repo)
    state = {"task": a.task, "copyable_examples": hits, "attempts": []}
    spec = evidence_spec(a.task, state); state["evidence_spec"] = spec
    if spec is None:
        state["mode"] = "offline: set REGISVANISCLEUSON_LLM_CMD to let the bot attempt fixes"
        return False, state
    state["passed"] = attempt(a.task, a.repo, a.verify, rules_text, hits, spec, state)
    state["check_proposals"] = suggest_check(a.repo)
    return state["passed"], state

# ---------- audit mode: Devin ----------
DEVIN_PATTERN = os.environ.get("REGISVANISCLEUSON_DEVIN_PATTERN", r"devin|co-authored-by:\s*devin")
DEVIN_MARKERS = os.environ.get("REGISVANISCLEUSON_DEVIN_MARKERS", ".devin")
DIFF_LIMIT = 6000

def git(cmd, repo):
    """Full, untruncated stdout of a read-only git command (sh() keeps only the tail)."""
    return subprocess.run(cmd, shell=True, cwd=repo, capture_output=True, text=True, timeout=600).stdout

def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default

def find_devin(repo, pattern, markers, limit=200):
    """Return {sha: [reasons]} for Devin branches, commits and marker-file commits. Read-only git calls."""
    pat, found = re.compile(pattern, re.I), {}
    add = lambda sha, why: found.setdefault(sha, []).append(why)
    refs = git("git for-each-ref --format='%(refname:short) %(objectname)' refs/heads refs/remotes", repo)
    for line in refs.splitlines():
        name, _, sha = line.strip().partition(" ")
        if sha and not name.endswith("/HEAD") and pat.search(name):
            add(sha, f"branch {name}")
    log = git(f"git log --all -n {limit} --format='%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e'", repo)
    for rec in log.split("\x1e"):
        parts = rec.strip().split("\x1f")
        if len(parts) < 4:
            continue
        sha, author, committer, msg = parts
        if pat.search(author): add(sha, f"author {author}")
        if pat.search(committer): add(sha, f"committer {committer}")
        if pat.search(msg): add(sha, "message marker")
    paths = " ".join(f"'{m.strip()}'" for m in markers.split(",") if m.strip())
    if paths:
        for sha in git(f"git log --all -n {limit} --format=%H -- {paths}", repo).split():
            add(sha, "session marker file")
    return found

def audit_commit(repo, sha, reasons, verify_cmd):
    """Run the tests on one sha in a throwaway worktree and decide whether to flag it."""
    diff = git(f"git show --format= --patch {sha}", repo)
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
    tmp = tempfile.mkdtemp(prefix="regisvaniscleuson-devin-")
    try:
        rc, out = sh(f"git worktree add --detach '{tmp}' {sha}", repo)
        passed, test_out = verify(verify_cmd, tmp) if rc == 0 else (False, f"worktree failed: {out}")
    finally:
        sh(f"git worktree remove --force '{tmp}'", repo); shutil.rmtree(tmp, ignore_errors=True)
    flags = [] if passed else ["tests failed"]
    flags += [f"suppression added: {l.strip()[:100]}" for l in added if SUPPRESSIONS.search(l)]
    known = load_json(Path(repo, ".regisvaniscleuson", "failures.json"), {})
    flags += [f"known failure: {s}" for s in known if s != "no output" and (s in test_out or any(s in l for l in added))]
    if not passed:
        record_failure(repo, test_out.strip().splitlines()[-1][:120] if test_out.strip() else "no output")
    return {"sha": sha, "reasons": sorted(set(reasons)), "passed": passed, "flagged": bool(flags),
            "flags": flags, "verify": test_out, "diff": diff[:DIFF_LIMIT]}

def audit_once(a):
    if a.fetch:
        sh("git fetch --all --prune", a.repo)  # updates remote-tracking refs only
    done_path = Path(a.repo, ".regisvaniscleuson", "audited.json"); done_path.parent.mkdir(exist_ok=True)
    done = load_json(done_path, {})
    todo = {s: r for s, r in find_devin(a.repo, a.devin_pattern, a.devin_markers).items() if s not in done}
    state = {"mode": "audit", "agent": "Devin", "audits": []}
    for sha, reasons in todo.items():
        res = audit_commit(a.repo, sha, reasons, a.verify)
        state["audits"].append(res)
        done[sha] = {"at": int(time.time()), "passed": res["passed"], "flagged": res["flagged"]}
        done_path.write_text(json.dumps(done, indent=2))  # save as we go so a crash does not redo work
    if not todo:
        return state
    state["check_proposals"] = suggest_check(a.repo)
    flagged = [{k: r[k] for k in ("sha", "reasons", "flags")} for r in state["audits"] if r["flagged"]]
    if a.flags_file:
        fp = Path(a.repo, ".regisvaniscleuson", "devin-flags.json")
        fp.write_text(json.dumps(load_json(fp, []) + flagged, indent=2))
    print(f"audited {len(todo)} Devin sha(s), flagged {len(flagged)}; report: {write_report(a.repo, state)}")
    return state

def audit_loop(a):
    if not a.watch:
        audit_once(a); return
    print(f"watching for Devin activity every {a.interval}s (Ctrl+C to stop)")
    try:
        while True:
            audit_once(a); time.sleep(a.interval)
    except KeyboardInterrupt:
        print("stopped")

def main():
    p = argparse.ArgumentParser(); p.add_argument("mode", choices=["run", "ablate", "audit"])
    p.add_argument("--repo", required=True); p.add_argument("--task")
    p.add_argument("--verify", required=True); p.add_argument("--rules")
    p.add_argument("--watch", action="store_true"); p.add_argument("--interval", type=int, default=300)
    p.add_argument("--fetch", action="store_true"); p.add_argument("--flags-file", action="store_true")
    p.add_argument("--devin-pattern", default=DEVIN_PATTERN); p.add_argument("--devin-markers", default=DEVIN_MARKERS)
    a = p.parse_args()
    if a.mode == "audit":
        return audit_loop(a)
    if not a.task:
        p.error("--task is required for run and ablate")
    rules = Path(a.rules).read_text() if a.rules else ""
    if a.mode == "run":
        ok, state = run(a, rules); print("report:", write_report(a.repo, state), "passed:", ok)
    else:  # ablation: same task with and without the rules, starting from the same commit
        if sh("git status --porcelain --untracked-files=no", a.repo)[1].strip():
            sys.exit("ablate needs a clean working tree")
        results = {}
        for label, r in (("with_rules", rules), ("without_rules", "")):
            ok, state = run(a, r); results[label] = {"passed": ok, "attempts": len(state["attempts"])}
            if ok: sh("git apply -R .regisvaniscleuson.patch", a.repo)  # undo so both runs start equal
        verdict = "rule helps, keep it current" if results["with_rules"] != results["without_rules"] else "no difference: remove it or make it enforceable"
        print(json.dumps(results, indent=2), "\n", verdict)

if __name__ == "__main__":
    sys.exit(main())
