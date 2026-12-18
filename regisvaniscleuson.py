"""regisvaniscleuson.py: Regisvaniscleuson, a small agent loop shaped by "Reinventing the SDLC around superintelligence"
(https://grok.com/news/reinvent-the-sdlc-around-superintelligence).

Principle -> code:
1. The codebase is the agent's memory      -> scan_copyable(): lists suppressions agents would copy.
2. Find what the agent copied first        -> scan_copyable() output goes into every prompt as "do not copy".
3. Turn judgment into mechanical checks    -> suggest_check(): a recurring failure becomes a lint/CI proposal, not a new rule.
4. Give agents hands and eyes              -> verify(): the bot runs the app/test command itself and reads the result.
5. Specify the evidence before the fix     -> evidence_spec(): asked and saved before any patch is attempted.
6. Bring back evidence an engineer can judge -> write_report(): spec, attempts, verify output, diff.
7. Start with a small loop you can trust   -> MAX_ATTEMPTS cap, one task per run, nothing merged or pushed.
8. Ablate rules                            -> "ablate" mode: same task with and without a rules file, compare.

Audit mode watches the work of the AI coding agent Devin and only reports on it.
Hook: main() -> audit_loop() -> find_devin() (git) -> audit_commit() per new sha, which reuses verify(),
SUPPRESSIONS, record_failure(), suggest_check(), write_report(), and llm() when REGISVANISCLEUSON_LLM_CMD is set.
- Detection: branch names, author/committer name or email, commit message markers, and commits touching
  session marker files. Patterns: --devin-pattern / REGISVANISCLEUSON_DEVIN_PATTERN (regex, case-insensitive) and
  --devin-markers / REGISVANISCLEUSON_DEVIN_MARKERS (comma-separated relative paths, default ".devin").
- Refs and remotes are allowlisted. --fetch runs "git fetch --prune <remote>" only for --allowed-remotes.
  Scans read --allowed-refs only. There is no fetch of every remote and no scan of every ref.
- Each sha is checked out in a temporary detached git worktree, so the user's working tree is never touched.
  --setup-cmd, when set, runs in that worktree before --verify.
- Git commands are argument lists (shell=False). Markers, worktree paths, commit SHAs, and refs are never
  interpolated into a shell string.
- --verify and --setup-cmd are user shell commands. They inherit a stripped environment, plus names listed
  in --pass-env / REGISVANISCLEUSON_PASS_ENV. Names in --llm-pass-env / REGISVANISCLEUSON_LLM_PASS_ENV
  are copied only into the LLM process, never into --verify, --setup-cmd, or git.
- Flags: tests fail, setup fails, added lines match SUPPRESSIONS, a known failure signature from failures.json
  shows up, or the LLM review sets flagged to true.
- State lives outside the target repo, under --state-dir (default: $XDG_STATE_HOME/regisvaniscleuson or
  ~/.local/state/regisvaniscleuson). Files: audited.json, failures.json, devin-flags.json, report-*.json.
- A commit is not written to audited.json when "git worktree add" fails.
- Merge commits are diffed against the first parent so a clean merge is not an empty patch.
- SIGINT and SIGTERM set a stop flag and exit. The watch loop's finally block removes temporary worktrees.
  --interval must be greater than 0.
- The watcher keeps running after a timeout, a transient git error, or corrupt JSON.
- Never merges, pushes, rejects, or edits Devin's branches. No gh client and no HTTP API calls.

LLM is pluggable: REGISVANISCLEUSON_LLM_CMD is a text-only shell command that reads a prompt on stdin and
prints a reply. The prompt is not concatenated into the command string. Credentials for that command belong
in --llm-pass-env, which is not shared with git or with commands that run inside a checked-out commit.
Without that variable, run/ablate stay offline and audit stays mechanical. A failed worktree add does not
call the LLM, so a retry does not spend a model call until checkout works.
Usage: python regisvaniscleuson.py run    --repo R --task "..." --verify "pytest -q" [--rules RULES.md] [--state-dir DIR]
       python regisvaniscleuson.py ablate --repo R --task "..." --verify "pytest -q" --rules RULES.md [--state-dir DIR]
       python regisvaniscleuson.py audit  --repo R --verify "pytest -q" [--watch --interval 300 --fetch]
           [--flags-file] [--setup-cmd CMD] [--state-dir DIR]
           [--allowed-remotes origin] [--allowed-refs refs/heads] [--pass-env NAME] [--llm-pass-env NAME]
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

MAX_ATTEMPTS = int(os.environ.get("REGISVANISCLEUSON_MAX_ATTEMPTS", "3"))
# Exact forms: eslint-disable, #[allow(, # noqa / #noqa, type: ignore / type:ignore, @ts-ignore, nolint.
SUPPRESSIONS = re.compile(r"eslint-disable|#\[allow\(|# *noqa|type: *ignore|@ts-ignore|nolint")
CODE_EXT = {".py", ".ts", ".tsx", ".js", ".rs", ".go", ".java"}
DIFF_LIMIT = 6000
PATCH_NAME = ".regisvaniscleuson.patch"
SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
REF_RE = re.compile(r"^refs/[A-Za-z0-9][A-Za-z0-9._/-]*$")
ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
KEPT_ENV = (
    "PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "LC_CTYPE",
    "LC_MESSAGES", "TMPDIR", "TEMP", "TMP", "SHELL", "PYTHONIOENCODING",
)
FORBIDDEN_GIT = {"push", "merge", "commit"}
MISSING_REF_MARKERS = (
    "unknown revision",
    "bad revision",
    "does not have any commits",
    "ambiguous argument",
)

# (repo, worktree path, env) for SIGINT/SIGTERM cleanup.
_active_worktrees = []
_stop = False
_previous_handlers = {}


class GitError(RuntimeError):
    """A git command exited non-zero. The watcher treats this as transient."""

    def __init__(self, args, returncode, output):
        self.git_args = list(args)
        self.returncode = returncode
        self.output = (output or "")[-4000:]
        super().__init__(f"git {self.git_args} exited {returncode}: {self.output[-300:]}")


def install_signals():
    global _previous_handlers
    _previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            _previous_handlers[sig] = signal.signal(sig, _on_signal)
        except (ValueError, OSError):
            continue


def restore_signals():
    for sig, handler in list(_previous_handlers.items()):
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            continue
    _previous_handlers.clear()


def _on_signal(signum, frame):
    """Stop the watch loop. The caller's finally block removes worktrees.

    This handler only sets a flag and exits, because a signal can interrupt other calls.
    """
    global _stop
    _stop = True
    raise SystemExit(0)


def _track_worktree(repo, path, env):
    _active_worktrees.append((repo, path, env))


def _untrack_worktree(repo, path):
    kept = [item for item in _active_worktrees if not (item[0] == repo and item[1] == path)]
    _active_worktrees[:] = kept


def cleanup_worktrees():
    items = list(_active_worktrees)
    _active_worktrees.clear()
    for repo, path, env in items:
        remove_worktree(repo, path, env)


def remove_worktree(repo, path, env=None):
    """Remove one detached worktree. Failures are ignored so exit can finish."""
    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", path],
            cwd=repo,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=git_child_env(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass
    shutil.rmtree(path, ignore_errors=True)
    try:
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=repo,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
            env=git_child_env(env),
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def cleanup_patch(repo):
    Path(repo, PATCH_NAME).unlink(missing_ok=True)


def split_csv(value):
    if value is None:
        return []
    return [part.strip() for part in str(value).split(",") if part.strip()]


def check_remote(name):
    if not isinstance(name, str) or name in {".", ".."} or not REMOTE_RE.fullmatch(name):
        raise ValueError(f"remote is not allowlisted: {name!r}")
    return name


def check_ref(ref):
    if not isinstance(ref, str) or not REF_RE.fullmatch(ref):
        raise ValueError(f"ref is not allowlisted: {ref!r}")
    if any(part in {"", ".", ".."} for part in ref.split("/")):
        raise ValueError(f"ref is not allowlisted: {ref!r}")
    return ref


def check_env_name(name):
    if not isinstance(name, str) or not ENV_RE.fullmatch(name):
        raise ValueError(f"env var name is not allowed: {name!r}")
    return name


def check_sha(sha):
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ValueError(f"refusing non-sha commit id: {sha!r}")
    return sha


def safe_markers(value):
    """Relative marker paths only. They are later passed as git argv, not shell text."""
    markers = []
    for raw in split_csv(value):
        if (
            raw.startswith("-")
            or raw.startswith("/")
            or "\x00" in raw
            or "\n" in raw
            or "\r" in raw
            or ".." in raw
        ):
            raise ValueError(f"marker path is not allowed: {raw!r}")
        markers.append(raw)
    return markers


def command_env(pass_env):
    """Stripped environment plus an explicit name list. Host secrets stay out unless listed."""
    env = {}
    for key in KEPT_ENV:
        if key in os.environ and os.environ[key] != "":
            env[key] = os.environ[key]
    env.setdefault("PATH", "/usr/bin:/bin")
    for name in pass_env:
        check_env_name(name)
        if name in os.environ:
            env[name] = os.environ[name]
    return env


def git_child_env(env):
    """Git must not open a pager or wait on a credential prompt."""
    merged = dict(env or command_env([]))
    merged["GIT_TERMINAL_PROMPT"] = "0"
    merged["GIT_PAGER"] = "cat"
    merged.setdefault("PATH", "/usr/bin:/bin")
    return merged


def default_state_dir(repo):
    root = os.environ.get("XDG_STATE_HOME")
    base = Path(root).expanduser() if root else Path.home() / ".local" / "state"
    repo_path = Path(repo).resolve()
    digest = hashlib.sha256(str(repo_path).encode()).hexdigest()[:12]
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", repo_path.name)[:40] or "repo"
    return (base / "regisvaniscleuson" / f"{safe}-{digest}").resolve()


def resolve_state_dir(repo, explicit):
    """State and reports live outside the target repo so audits do not dirty it."""
    chosen = explicit or os.environ.get("REGISVANISCLEUSON_STATE_DIR")
    path = Path(chosen).expanduser().resolve() if chosen else default_state_dir(repo)
    repo_path = Path(repo).resolve()
    if path == repo_path or repo_path in path.parents:
        raise SystemExit(f"--state-dir must be outside the target repo: {path}")
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_json(path, default):
    """Read JSON. A corrupt file is moved aside so the watcher can continue."""
    if not path.exists():
        return default
    text = path.read_text(errors="replace")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        backup = path.with_name(f"{path.name}.bad-{int(time.time())}")
        try:
            path.replace(backup)
        except OSError:
            pass
        print(f"corrupt json moved aside: {backup}", file=sys.stderr)
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


def git(args, repo, env=None, timeout=600):
    """Run git with an argument list. shell stays False. Non-zero exits raise GitError."""
    if not isinstance(args, (list, tuple)) or not args or any(not isinstance(part, str) for part in args):
        raise GitError(args or [], 127, "git arguments must be a list of strings")
    # Subcommand only. Later arguments may be options such as -R or --patch.
    # User data never becomes a shell string, and push, merge, and commit are refused.
    if args[0] in FORBIDDEN_GIT or args[0].startswith("-") or any("\x00" in part for part in args):
        raise GitError(list(args), 127, "forbidden git command")
    cmd = ["git", *args]
    try:
        proc = subprocess.run(
            cmd,
            cwd=repo,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            env=git_child_env(env),
        )
    except subprocess.TimeoutExpired:
        raise
    output = (proc.stdout or "") + (proc.stderr or "")
    if proc.returncode != 0:
        raise GitError(list(args), proc.returncode, output)
    return proc.stdout or ""


def git_optional(args, repo, env=None, timeout=600):
    """Like git(), but a missing ref yields an empty string instead of aborting the scan."""
    try:
        return git(args, repo, env=env, timeout=timeout)
    except GitError as exc:
        lowered = exc.output.lower()
        if any(marker in lowered for marker in MISSING_REF_MARKERS):
            return ""
        raise


def run_user_cmd(cmd, cwd, env, timeout=1800):
    """Run a user shell command (--verify, --setup-cmd) with the stripped environment.

    The command string is the user's own flag value. Commit data is never appended to it.
    """
    if not cmd or not str(cmd).strip():
        raise ValueError("empty command")
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        shell=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )
    return proc.returncode, ((proc.stdout or "") + (proc.stderr or ""))[-4000:]


def llm(prompt, env):
    """Run REGISVANISCLEUSON_LLM_CMD. The prompt is stdin, never part of the shell string.

    Returns None when the variable is unset (offline / mechanical mode).
    """
    cmd = os.environ.get("REGISVANISCLEUSON_LLM_CMD")
    if not cmd:
        return None
    proc = subprocess.run(
        cmd,
        shell=True,
        input=prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
        env=env,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "llm command failed")[-500:]
        raise RuntimeError(detail)
    return proc.stdout


def scan_copyable(repo):
    hits = []
    for path in Path(repo).rglob("*"):
        if path.suffix in CODE_EXT and ".git" not in path.parts and path.is_file():
            for i, line in enumerate(path.read_text(errors="ignore").splitlines(), 1):
                if SUPPRESSIONS.search(line):
                    hits.append(f"{path.relative_to(repo)}:{i}: {line.strip()[:100]}")
    return hits


def evidence_spec(task, state, env):
    prompt = (
        f"Task: {task}\nBefore any fix: what evidence would convince an engineer this change worked? "
        "Name the artifact (test output, trace, screenshot) and how to produce it."
    )
    state["evidence_prompt"] = prompt
    return llm(prompt, env)


def verify(cmd, repo, env):
    code, out = run_user_cmd(cmd, repo, env)
    return code == 0, out


def apply_diff(repo, diff, env, reverse=False):
    """Apply a unified diff, then delete .regisvaniscleuson.patch before returning."""
    patch = Path(repo) / PATCH_NAME
    patch.write_text(diff or "")
    try:
        args = ["apply", "--whitespace=nowarn"]
        if reverse:
            args.append("-R")
        args.append(PATCH_NAME)
        git(args, repo, env=env)
    finally:
        patch.unlink(missing_ok=True)


def attempt(task, repo, verify_cmd, rules, hits, spec, state, state_dir, env, llm_env):
    feedback = ""
    try:
        for n in range(1, MAX_ATTEMPTS + 1):
            prompt = (
                f"Task: {task}\nEvidence required: {spec}\nRules:\n{rules or '(none)'}\n"
                f"Do not copy these suppressed patterns:\n" + "\n".join(hits[:30]) +
                f"\n{feedback}\nReply with only a unified diff."
            )
            try:
                diff = llm(prompt, llm_env) or ""
            except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
                state["attempts"].append({"n": n, "applied": False, "out": str(exc)[:500]})
                feedback = f"LLM failed:\n{exc}"
                continue
            try:
                apply_diff(repo, diff, env)
            except GitError as exc:
                feedback = f"Patch failed to apply:\n{exc.output}"
                state["attempts"].append({"n": n, "applied": False, "out": exc.output})
                continue
            try:
                passed, out = verify(verify_cmd, repo, env)
            except (subprocess.TimeoutExpired, OSError) as exc:
                try:
                    apply_diff(repo, diff, env, reverse=True)
                except GitError:
                    pass
                state["attempts"].append({"n": n, "applied": True, "passed": False, "out": str(exc)[:500], "diff": diff})
                feedback = f"Verification did not finish:\n{exc}"
                continue
            state["attempts"].append({"n": n, "applied": True, "passed": passed, "verify": out, "diff": diff})
            if passed:
                return True
            sig = out.strip().splitlines()[-1][:120] if out.strip() else "no output"
            record_failure(state_dir, sig)
            try:
                apply_diff(repo, diff, env, reverse=True)
            except GitError as exc:
                feedback = f"Rollback failed:\n{exc.output}\nVerification:\n{out}"
                continue
            feedback = f"Attempt {n} failed verification:\n{out}"
        return False
    finally:
        cleanup_patch(repo)


def record_failure(state_dir, sig):
    log = Path(state_dir) / "failures.json"
    data = load_json(log, {})
    if not isinstance(data, dict):
        data = {}
    data[sig] = data.get(sig, 0) + 1
    save_json(log, data)


def suggest_check(state_dir):
    log = Path(state_dir) / "failures.json"
    data = load_json(log, {})
    if not isinstance(data, dict):
        data = {}
    return [
        f"Recurring ({c}x): {s} -> make it impossible with a lint rule, CI check or API change, not another prose rule."
        for s, c in data.items() if isinstance(c, int) and c >= 2
    ]


_report_seq = 0


def write_report(state_dir, state):
    global _report_seq
    _report_seq += 1
    out = Path(state_dir) / f"report-{int(time.time())}-{_report_seq}.json"
    save_json(out, state)
    return out


def ablation_verdict(with_rules, without_rules):
    """The rule helps only when the with-rules trial actually improved.

    Improvement means with_rules passed and without_rules did not, or both passed
    and with_rules needed fewer attempts. A bare difference is not enough.
    """
    if with_rules.get("passed") and not without_rules.get("passed"):
        return "rule helps, keep it current"
    if (
        with_rules.get("passed")
        and without_rules.get("passed")
        and with_rules.get("attempts", 0) < without_rules.get("attempts", 0)
    ):
        return "rule helps, keep it current"
    if with_rules == without_rules:
        return "no difference: remove it or make it enforceable"
    return "rule does not help: remove it or make it enforceable"


def successful_diff(state):
    for item in reversed(state.get("attempts") or []):
        if item.get("applied") and item.get("passed") and item.get("diff"):
            return item["diff"]
    return None


def run(a, rules_text):
    cleanup_patch(a.repo)
    hits = scan_copyable(a.repo)
    state = {"task": a.task, "copyable_examples": hits, "attempts": []}
    try:
        spec = evidence_spec(a.task, state, a.llm_env)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        state["evidence_spec"] = None
        state["llm_error"] = str(exc)[:500]
        state["passed"] = False
        return False, state
    state["evidence_spec"] = spec
    if spec is None:
        state["mode"] = "offline: set REGISVANISCLEUSON_LLM_CMD to let the bot attempt fixes"
        state["passed"] = False
        return False, state
    state["passed"] = attempt(
        a.task, a.repo, a.verify, rules_text, hits, spec, state, a.state_dir, a.cmd_env, a.llm_env
    )
    state["check_proposals"] = suggest_check(a.state_dir)
    return state["passed"], state


def ablate(a, rules_text):
    """Run the task with and without rules, from the same tree, then restore it."""
    results = {}
    try:
        for label, rules in (("with_rules", rules_text), ("without_rules", "")):
            ok, state = run(a, rules)
            results[label] = {"passed": ok, "attempts": len(state["attempts"])}
            diff = successful_diff(state)
            if diff:
                try:
                    apply_diff(a.repo, diff, a.cmd_env, reverse=True)
                except GitError as exc:
                    results[label]["rollback_error"] = exc.output
        verdict = ablation_verdict(results["with_rules"], results["without_rules"])
        return results, verdict
    finally:
        cleanup_patch(a.repo)


def find_devin(repo, pattern, markers, refs, limit=200, env=None):
    """Return {sha: [reasons]} from allowlisted refs only. Read-only git calls, shell=False."""
    pat = re.compile(pattern, re.I)
    found = {}

    def add(sha, why):
        if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
            return
        bucket = found.setdefault(sha, [])
        if why not in bucket:
            bucket.append(why)

    ref_args = [check_ref(ref) for ref in refs]
    marker_args = markers if isinstance(markers, (list, tuple)) else safe_markers(markers)
    limit_n = str(int(limit))
    # for-each-ref accepts a prefix such as refs/heads. git log does not, so resolve
    # the prefix to concrete ref names before reading history.
    listed = git_optional(
        ["for-each-ref", "--format=%(refname)%00%(refname:short)%00%(objectname)", *ref_args],
        repo,
        env=env,
    )
    concrete = []
    for line in listed.splitlines():
        full, sep1, rest = line.partition("\0")
        short, sep2, sha = rest.partition("\0")
        if not sep1 or not sep2:
            continue
        # Ref names come back from git. Keep only ordinary refs so a crafted name
        # cannot be read as a git option.
        if not full.startswith("refs/") or any(ch in full for ch in " \t\n\r\x00"):
            continue
        concrete.append(full)
        if short.endswith("/HEAD"):
            continue
        if pat.search(short) or pat.search(full):
            add(sha.strip(), f"branch {short}")
    if not concrete:
        return found
    log = git_optional(
        ["log", "-n", limit_n, "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e", *concrete],
        repo,
        env=env,
    )
    for rec in log.split("\x1e"):
        parts = rec.strip().split("\x1f")
        if len(parts) < 4:
            continue
        sha, author, committer = parts[0].strip(), parts[1], parts[2]
        message = "\x1f".join(parts[3:])
        if pat.search(author):
            add(sha, f"author {author}")
        if pat.search(committer):
            add(sha, f"committer {committer}")
        if pat.search(message):
            add(sha, "message marker")
    if marker_args:
        touched = git_optional(
            ["log", "-n", limit_n, "--format=%H", *concrete, "--", *marker_args],
            repo,
            env=env,
        )
        for sha in touched.split():
            add(sha, "session marker file")
    return found


def commit_diff(repo, sha, env):
    """Patch for this commit. Merges are diffed against the first parent.

    `git show` on a merge prints a combined diff, which is often empty, so a
    suppression brought in by the merge would be skipped. The first-parent
    diff contains those lines.
    """
    check_sha(sha)
    listing = git(["rev-list", "--parents", "-n", "1", sha], repo, env=env).strip().split()
    if len(listing) >= 2:
        parent = check_sha(listing[1])
        return git(["diff", "--no-color", "--patch", parent, sha], repo, env=env)
    return git(["show", "--no-color", "--format=", "--patch", sha], repo, env=env)


def added_lines(diff):
    return [line[1:] for line in diff.splitlines() if line.startswith("+") and not line.startswith("+++")]


def parse_llm_review(raw):
    """Parse the model's JSON reply. Unparseable text is kept and does not flag the commit."""
    if raw is None:
        return None
    text = raw.strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end < start:
        return {"flagged": False, "findings": [], "raw": text[:2000]}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {"flagged": False, "findings": [], "raw": text[:2000]}
    if not isinstance(data, dict):
        return {"flagged": False, "findings": [], "raw": text[:2000]}
    findings = data.get("findings")
    if not isinstance(findings, list):
        findings = []
    clean = [str(item).strip()[:300] for item in findings if str(item).strip()]
    return {"flagged": bool(data.get("flagged")), "findings": clean, "raw": text[:2000]}


def llm_review_prompt(sha, reasons, diff, verify_out, flags):
    return (
        "Review this commit from the coding agent Devin.\n"
        "Reply with JSON only, in this shape: "
        '{"flagged": false, "findings": []}\n'
        "Set flagged to true when the diff or verify output shows a defect, "
        "a suppression comment, or a bypass.\n"
        f"SHA: {sha}\n"
        f"Why it was selected: {', '.join(reasons)}\n"
        f"Mechanical flags: {flags}\n"
        f"Verify output:\n{verify_out[:2000]}\n"
        f"Diff:\n{diff[:DIFF_LIMIT]}\n"
    )


def attach_llm_review(result, env):
    """Call llm() when REGISVANISCLEUSON_LLM_CMD is set. Offline mode leaves llm_review null."""
    if not os.environ.get("REGISVANISCLEUSON_LLM_CMD"):
        result["llm_review"] = None
        return
    prompt = llm_review_prompt(
        result["sha"], result["reasons"], result.get("diff") or "", result.get("verify") or "", result["flags"]
    )
    try:
        raw = llm(prompt, env)
    except (RuntimeError, subprocess.TimeoutExpired, OSError) as exc:
        result["llm_review"] = None
        result["llm_error"] = str(exc)[:500]
        result["flags"].append("llm review failed")
        result["flagged"] = True
        return
    review = parse_llm_review(raw)
    result["llm_review"] = review
    if review and review.get("flagged"):
        findings = review.get("findings") or ["flagged"]
        result["flags"].extend(f"llm: {item}" for item in findings)
        result["flagged"] = True


def failure_result(sha, reasons, exc):
    return {
        "sha": sha,
        "reasons": sorted(set(reasons)),
        "passed": False,
        "worktree_ok": False,
        "flagged": True,
        "flags": [type(exc).__name__],
        "verify": str(exc)[:500],
        "diff": "",
        "llm_review": None,
    }


def audit_commit(repo, sha, reasons, verify_cmd, state_dir, env, setup_cmd=None, llm_env=None):
    """Test one sha in a throwaway worktree and decide whether to flag it."""
    diff = commit_diff(repo, sha, env)
    added = added_lines(diff)
    tmp = tempfile.mkdtemp(prefix="regisvaniscleuson-devin-")
    _track_worktree(repo, tmp, env)
    worktree_ok = False
    setup_out = ""
    test_out = ""
    passed = False
    verify_ran = False
    try:
        try:
            git(["worktree", "add", "--detach", tmp, check_sha(sha)], repo, env=env)
            worktree_ok = True
        except GitError as exc:
            test_out = f"worktree failed: {exc.output}"
        if worktree_ok and setup_cmd:
            try:
                setup_rc, setup_out = run_user_cmd(setup_cmd, tmp, env)
            except subprocess.TimeoutExpired:
                raise
            if setup_rc != 0:
                test_out = setup_out
                passed = False
            else:
                passed, test_out = verify(verify_cmd, tmp, env)
                verify_ran = True
        elif worktree_ok:
            passed, test_out = verify(verify_cmd, tmp, env)
            verify_ran = True
    finally:
        remove_worktree(repo, tmp, env)
        _untrack_worktree(repo, tmp)

    flags = []
    if not worktree_ok:
        flags.append("worktree failed")
    elif setup_cmd and not verify_ran:
        flags.append("setup failed")
    elif not passed:
        flags.append("tests failed")
    flags.extend(
        f"suppression added: {line.strip()[:100]}" for line in added if SUPPRESSIONS.search(line)
    )
    known = load_json(Path(state_dir) / "failures.json", {})
    if not isinstance(known, dict):
        known = {}
    flags.extend(
        f"known failure: {sig}"
        for sig in known
        if sig != "no output" and (sig in test_out or any(sig in line for line in added))
    )
    if verify_ran and not passed:
        signature = test_out.strip().splitlines()[-1][:120] if test_out.strip() else "no output"
        record_failure(state_dir, signature)
    result = {
        "sha": sha,
        "reasons": sorted(set(reasons)),
        "passed": bool(passed and worktree_ok and verify_ran),
        "worktree_ok": worktree_ok,
        "flagged": bool(flags),
        "flags": flags,
        "verify": test_out,
        "diff": diff[:DIFF_LIMIT],
    }
    if setup_cmd:
        result["setup"] = setup_out
    # A failed checkout is retried. Do not spend an LLM call until the worktree exists.
    if worktree_ok:
        attach_llm_review(result, command_env([]) if llm_env is None else llm_env)
    else:
        result["llm_review"] = None
    return result


def fetch_remotes(repo, remotes, env):
    """Fetch only allowlisted remote names, one `git fetch --prune <remote>` each."""
    if not remotes:
        raise ValueError("--fetch requires at least one allowlisted remote")
    for remote in remotes:
        git(["fetch", "--prune", check_remote(remote)], repo, env=env)


def audit_once(a):
    if a.fetch:
        fetch_remotes(a.repo, a.remotes, a.cmd_env)
    done_path = Path(a.state_dir) / "audited.json"
    done = load_json(done_path, {})
    if not isinstance(done, dict):
        done = {}
    found = find_devin(a.repo, a.devin_pattern, a.markers, a.refs, env=a.cmd_env)
    todo = {sha: reasons for sha, reasons in found.items() if sha not in done}
    state = {
        "mode": "audit",
        "agent": "Devin",
        "state_dir": str(a.state_dir),
        "allowed_refs": list(a.refs),
        "allowed_remotes": list(a.remotes),
        "audits": [],
    }
    for sha, reasons in todo.items():
        try:
            res = audit_commit(
                a.repo, sha, reasons, a.verify, a.state_dir, a.cmd_env,
                setup_cmd=a.setup_cmd, llm_env=a.llm_env,
            )
        except (GitError, subprocess.TimeoutExpired, OSError, ValueError, json.JSONDecodeError) as exc:
            res = failure_result(sha, reasons, exc)
        state["audits"].append(res)
        # A failed worktree add is retried next pass. Do not record it as audited.
        if not res.get("worktree_ok"):
            continue
        done[sha] = {"at": int(time.time()), "passed": res["passed"], "flagged": res["flagged"]}
        save_json(done_path, done)
    if not state["audits"]:
        return state
    state["check_proposals"] = suggest_check(a.state_dir)
    flagged = [
        {key: item[key] for key in ("sha", "reasons", "flags")}
        for item in state["audits"]
        if item.get("flagged") and item.get("worktree_ok")
    ]
    if a.flags_file:
        fp = Path(a.state_dir) / "devin-flags.json"
        previous = load_json(fp, [])
        if not isinstance(previous, list):
            previous = []
        save_json(fp, previous + flagged)
    print(
        f"checked {len(state['audits'])} Devin sha(s), "
        f"recorded {sum(1 for item in state['audits'] if item.get('worktree_ok'))}, "
        f"flagged {len(flagged)}; report: {write_report(a.state_dir, state)}"
    )
    return state


def audit_loop(a, sleep=time.sleep, once=None):
    """Watch for Devin commits. One bad iteration does not kill the loop."""
    global _stop
    _stop = False
    if int(a.interval) <= 0:
        raise SystemExit("--interval must be > 0")
    runner = once or audit_once
    install_signals()
    try:
        if not a.watch:
            try:
                runner(a)
            except (subprocess.TimeoutExpired, GitError, OSError, json.JSONDecodeError, ValueError) as exc:
                print(f"audit failed ({type(exc).__name__}): {exc}", file=sys.stderr)
                return 1
            return 0
        print(f"watching for Devin activity every {a.interval}s (Ctrl+C to stop)")
        while not _stop:
            try:
                runner(a)
            except (subprocess.TimeoutExpired, GitError, OSError, json.JSONDecodeError, ValueError) as exc:
                print(f"audit iteration failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            except Exception as exc:
                # Unexpected errors stay in the log. The next interval tries again.
                print(f"audit iteration failed ({type(exc).__name__}): {exc}", file=sys.stderr)
            if _stop:
                break
            sleep(a.interval)
        print("stopped")
        return 0
    except KeyboardInterrupt:
        print("stopped")
        return 0
    except SystemExit:
        # The signal handler only sets _stop and raises. Say so here, then let finally clean up.
        print("stopped")
        raise
    finally:
        cleanup_worktrees()
        restore_signals()


def positive_int(text):
    try:
        value = int(text)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("--interval must be > 0")
    if value <= 0:
        raise argparse.ArgumentTypeError("--interval must be > 0")
    return value


def build_parser():
    parser = argparse.ArgumentParser(prog="regisvaniscleuson.py")
    parser.add_argument("mode", choices=["run", "ablate", "audit"])
    parser.add_argument("--repo", required=True)
    parser.add_argument("--task")
    parser.add_argument("--verify", required=True)
    parser.add_argument("--rules")
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--interval", type=positive_int, default=300)
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--flags-file", action="store_true")
    parser.add_argument(
        "--devin-pattern",
        default=os.environ.get("REGISVANISCLEUSON_DEVIN_PATTERN", r"devin|co-authored-by:\s*devin"),
    )
    parser.add_argument(
        "--devin-markers",
        default=os.environ.get("REGISVANISCLEUSON_DEVIN_MARKERS", ".devin"),
    )
    parser.add_argument("--state-dir", default=None)
    parser.add_argument("--setup-cmd", default=os.environ.get("REGISVANISCLEUSON_SETUP_CMD"))
    parser.add_argument(
        "--allowed-remotes",
        default=os.environ.get("REGISVANISCLEUSON_ALLOWED_REMOTES", "origin"),
    )
    parser.add_argument(
        "--allowed-refs",
        default=os.environ.get("REGISVANISCLEUSON_ALLOWED_REFS", "refs/heads"),
    )
    parser.add_argument("--pass-env", default=os.environ.get("REGISVANISCLEUSON_PASS_ENV", ""))
    parser.add_argument(
        "--llm-pass-env",
        default=os.environ.get("REGISVANISCLEUSON_LLM_PASS_ENV", ""),
    )
    return parser


def prepare(a):
    """Resolve paths, allowlists, and the stripped command environment."""
    a.repo = str(Path(a.repo).resolve())
    if not Path(a.repo).exists():
        raise SystemExit(f"--repo does not exist: {a.repo}")
    if int(a.interval) <= 0:
        raise SystemExit("--interval must be > 0")
    try:
        re.compile(a.devin_pattern)
    except re.error as exc:
        raise SystemExit(f"invalid --devin-pattern: {exc}")
    try:
        a.refs = [check_ref(ref) for ref in split_csv(a.allowed_refs)]
        a.remotes = [check_remote(remote) for remote in split_csv(a.allowed_remotes)]
        a.markers = safe_markers(a.devin_markers)
        a.pass_env_list = [check_env_name(name) for name in split_csv(a.pass_env)]
        a.llm_pass_env_list = [check_env_name(name) for name in split_csv(getattr(a, "llm_pass_env", ""))]
    except ValueError as exc:
        raise SystemExit(str(exc))
    if not a.refs:
        raise SystemExit("--allowed-refs must list at least one ref")
    if a.fetch and not a.remotes:
        raise SystemExit("--fetch requires at least one allowlisted remote")
    a.state_dir = resolve_state_dir(a.repo, a.state_dir)
    # cmd_env is for git, --verify, and --setup-cmd. llm_env is only for llm().
    a.cmd_env = command_env(a.pass_env_list)
    a.llm_env = command_env(a.llm_pass_env_list)
    if a.setup_cmd is not None and not str(a.setup_cmd).strip():
        a.setup_cmd = None
    return a


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    prepare(args)
    if args.mode == "audit":
        return audit_loop(args)
    if not args.task:
        parser.error("--task is required for run and ablate")
    rules = Path(args.rules).read_text(errors="replace") if args.rules else ""
    if args.mode == "run":
        ok, state = run(args, rules)
        print("report:", write_report(args.state_dir, state), "passed:", ok)
        cleanup_patch(args.repo)
        return 0
    status = git(["status", "--porcelain", "--untracked-files=no"], args.repo, env=args.cmd_env)
    if status.strip():
        raise SystemExit("ablate needs a clean working tree")
    results, verdict = ablate(args, rules)
    print(json.dumps(results, indent=2))
    print(verdict)
    return 0


if __name__ == "__main__":
    sys.exit(main())
