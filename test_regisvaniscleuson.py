"""Tests for the Devin review fixes. Each case uses a temporary local git repo."""
import argparse
import builtins
import inspect
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
import regisvaniscleuson as mod


class TempCase(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        for key in list(os.environ):
            if key.startswith("REGISVANISCLEUSON_") or key in {"XDG_STATE_HOME", "LD_PRELOAD"}:
                del os.environ[key]
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        mod._stop = False
        mod._active_worktrees.clear()

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        mod._stop = False
        mod._active_worktrees.clear()
        self.tmp.cleanup()

    def make_repo(self, name="repo"):
        return Repo(self.root / name)

    def make_args(self, repo, state, mode="audit", **kwargs):
        repo_path = repo.path if isinstance(repo, Repo) else Path(repo)
        argv = [
            mode,
            "--repo", str(repo_path),
            "--verify", kwargs.pop("verify", "python3 -c 'import sys; sys.exit(0)'"),
            "--state-dir", str(state),
        ]
        if mode != "audit":
            argv.extend(["--task", kwargs.pop("task", "do the task")])
        rules = kwargs.pop("rules", None)
        if rules:
            argv.extend(["--rules", str(rules)])
        for key, value in kwargs.items():
            flag = "--" + key.replace("_", "-")
            if value is True:
                argv.append(flag)
            elif value is False or value is None:
                continue
            else:
                argv.extend([flag, str(value)])
        return mod.prepare(mod.build_parser().parse_args(argv))


class Repo:
    def __init__(self, path):
        self.path = Path(path)
        self.path.mkdir(parents=True)
        self.git("init", "-b", "main")
        self.git("config", "user.email", "devin@example.com")
        self.git("config", "user.name", "Devin")

    def git(self, *args, check=True):
        proc = subprocess.run(
            ["git", *args],
            cwd=self.path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if check and proc.returncode != 0:
            raise AssertionError(f"git {args} -> {proc.returncode}\n{proc.stdout}\n{proc.stderr}")
        return proc

    def write(self, name, content):
        path = self.path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    def commit(self, name, content, message="update"):
        self.write(name, content)
        self.git("add", "--", name)
        self.git("commit", "-m", message)
        return self.rev()

    def commit_as(self, user, email, name, content, message):
        self.write(name, content)
        self.git("add", "--", name)
        self.git("-c", f"user.name={user}", "-c", f"user.email={email}", "commit", "-m", message)
        return self.rev()

    def rev(self):
        return self.git("rev-parse", "HEAD").stdout.strip()


def git_invocations(calls):
    found = []
    for args, kwargs in calls:
        cmd = args[0] if args else kwargs.get("args")
        shell = kwargs.get("shell", False)
        if shell and isinstance(cmd, str) and cmd.lstrip().startswith("git"):
            raise AssertionError(f"git command went through the shell: {cmd}")
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
            if shell:
                raise AssertionError(f"git argv used the shell: {cmd}")
            if "--all" in cmd or cmd[1] in {"push", "merge", "commit"}:
                raise AssertionError(f"forbidden git argv: {cmd}")
            found.append(list(cmd))
    return found


class Spy:
    def __init__(self):
        self.calls = []
        self._real = subprocess.run

    def __enter__(self):
        def wrapped(*args, **kwargs):
            self.calls.append((args, kwargs))
            return self._real(*args, **kwargs)

        subprocess.run = wrapped
        return self

    def __exit__(self, exc_type, exc, tb):
        subprocess.run = self._real
        return False


class TestSecurity(TempCase):
    def test_markers_shas_and_worktree_paths_are_not_shell_strings(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "base")
        injected = repo.path / "injected"
        evil_marker = ".devin'; touch injected #"
        evil_wt = self.root / "wt'; touch injected; '"
        state = self.root / "state"

        def fake_mkdtemp(prefix="", dir=None):
            evil_wt.mkdir(parents=True, exist_ok=True)
            return str(evil_wt)

        real_mkdtemp = mod.tempfile.mkdtemp
        mod.tempfile.mkdtemp = fake_mkdtemp
        try:
            with Spy() as spy:
                found = mod.find_devin(
                    str(repo.path),
                    "devin",
                    evil_marker,
                    ["refs/heads"],
                    env=mod.command_env([]),
                )
                self.assertTrue(found)
                args = self.make_args(repo, state)
                mod.audit_commit(
                    str(repo.path),
                    repo.rev(),
                    ["author Devin"],
                    "python3 -c 'import sys; sys.exit(0)'",
                    args.state_dir,
                    args.cmd_env,
                )
                cmds = git_invocations(spy.calls)
        finally:
            mod.tempfile.mkdtemp = real_mkdtemp

        self.assertFalse(injected.exists())
        self.assertFalse((self.root / "injected").exists())
        marker_cmds = [cmd for cmd in cmds if evil_marker in cmd]
        self.assertTrue(marker_cmds, cmds)
        self.assertTrue(any(str(evil_wt) in cmd for cmd in cmds), cmds)
        self.assertTrue(all(isinstance(part, str) for cmd in cmds for part in cmd))

    def test_shell_metacharacters_in_sha_and_refs_are_rejected(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n")
        with self.assertRaises(ValueError):
            mod.check_sha("deadbeef; touch injected")
        with self.assertRaises(ValueError):
            mod.check_ref("refs/heads/$(touch injected)")
        with self.assertRaises(ValueError):
            mod.check_ref("--all")
        with self.assertRaises(ValueError):
            mod.check_remote("origin;touch")
        with self.assertRaises(ValueError):
            mod.safe_markers("--upload-pack=touch")
        self.assertFalse((repo.path / "injected").exists())

    def test_fetch_uses_only_allowlisted_remotes(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        bare = self.root / "origin.git"
        other = self.root / "other.git"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)], check=True, capture_output=True)
        subprocess.run(["git", "init", "--bare", "-b", "main", str(other)], check=True, capture_output=True)
        repo.git("remote", "add", "origin", str(bare))
        repo.git("remote", "add", "other", str(other))
        repo.git("push", "origin", "HEAD:refs/heads/main")
        state = self.root / "state"
        args = self.make_args(repo, state, fetch=True, allowed_remotes="origin")
        with Spy() as spy:
            mod.audit_once(args)
        fetches = [cmd for cmd in git_invocations(spy.calls) if len(cmd) > 1 and cmd[1] == "fetch"]
        self.assertEqual(fetches, [["git", "fetch", "--prune", "origin"]])

    def test_ref_scan_ignores_refs_outside_the_allowlist(self):
        repo = self.make_repo()
        repo.commit_as("Alice", "alice@example.com", "a.py", "x = 1\n", "base")
        secret = repo.commit("a.py", "x = 2\n", "devin secret")
        repo.git("update-ref", "refs/remotes/origin/devin", secret)
        repo.git("reset", "--hard", "HEAD~1")
        env = mod.command_env([])
        local = mod.find_devin(str(repo.path), "devin", ".devin", ["refs/heads"], env=env)
        remote = mod.find_devin(str(repo.path), "devin", ".devin", ["refs/remotes/origin"], env=env)
        self.assertNotIn(secret, local)
        self.assertIn(secret, remote)

    def test_verify_environment_is_stripped_unless_passed_through(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        script = self.root / "check_env.py"
        script.write_text(
            "import os, sys\n"
            "sys.exit(3 if 'LD_PRELOAD' in os.environ else 0 if 'REGISVANISCLEUSON_SECRET' in os.environ else 2)\n"
        )
        verify = "python3 " + shlex.quote(str(script))
        os.environ["REGISVANISCLEUSON_SECRET"] = "hunter2"
        os.environ["LD_PRELOAD"] = "/no/such/library.so"
        hidden = self.make_args(repo, self.root / "state-hidden", verify=verify)
        shown = self.make_args(
            repo,
            self.root / "state-shown",
            verify=verify,
            pass_env="REGISVANISCLEUSON_SECRET",
        )
        hidden_result = mod.audit_commit(
            str(repo.path), repo.rev(), ["author Devin"], verify, hidden.state_dir, hidden.cmd_env
        )
        shown_result = mod.audit_commit(
            str(repo.path), repo.rev(), ["author Devin"], verify, shown.state_dir, shown.cmd_env
        )
        self.assertTrue(hidden_result["worktree_ok"])
        self.assertFalse(hidden_result["passed"])
        self.assertIn("tests failed", hidden_result["flags"])
        self.assertNotIn("LD_PRELOAD", hidden_result["verify"])
        self.assertTrue(shown_result["passed"], shown_result["verify"])
        self.assertNotIn("REGISVANISCLEUSON_SECRET", hidden.cmd_env)
        self.assertEqual(shown.cmd_env.get("REGISVANISCLEUSON_SECRET"), "hunter2")
        self.assertNotIn("LD_PRELOAD", shown.cmd_env)

    def test_llm_pass_env_stays_out_of_verify_setup_and_git(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        os.environ["REGISVANISCLEUSON_LLM_KEY"] = "llm-secret"
        os.environ["REGISVANISCLEUSON_VERIFY_TOKEN"] = "verify-secret"
        setup_script = self.root / "setup_env.py"
        verify_script = self.root / "verify_env.py"
        llm_script = self.root / "llm_env.py"
        setup_script.write_text(
            "import os, pathlib, sys\n"
            f"path = pathlib.Path({str(self.root / 'setup_seen')!r})\n"
            "path.write_text('llm=' + str('REGISVANISCLEUSON_LLM_KEY' in os.environ)"
            " + '\\nverify=' + str('REGISVANISCLEUSON_VERIFY_TOKEN' in os.environ))\n"
        )
        verify_script.write_text(
            "import os, sys\n"
            "leaked = 'REGISVANISCLEUSON_LLM_KEY' in os.environ\n"
            "present = os.environ.get('REGISVANISCLEUSON_VERIFY_TOKEN') == 'verify-secret'\n"
            "sys.exit(4 if leaked else 0 if present else 2)\n"
        )
        llm_script.write_text(
            "import json, os, pathlib, sys\n"
            "sys.stdin.read()\n"
            f"path = pathlib.Path({str(self.root / 'llm_seen')!r})\n"
            "path.write_text('llm=' + str(os.environ.get('REGISVANISCLEUSON_LLM_KEY') == 'llm-secret')"
            " + '\\nverify=' + str('REGISVANISCLEUSON_VERIFY_TOKEN' in os.environ))\n"
            "json.dump({'flagged': False, 'findings': []}, sys.stdout)\n"
        )
        os.environ["REGISVANISCLEUSON_LLM_CMD"] = "python3 " + shlex.quote(str(llm_script))
        args = self.make_args(
            repo,
            self.root / "state",
            verify="python3 " + shlex.quote(str(verify_script)),
            setup_cmd="python3 " + shlex.quote(str(setup_script)),
            pass_env="REGISVANISCLEUSON_VERIFY_TOKEN",
            llm_pass_env="REGISVANISCLEUSON_LLM_KEY",
        )
        self.assertNotIn("REGISVANISCLEUSON_LLM_KEY", args.cmd_env)
        self.assertEqual(args.cmd_env.get("REGISVANISCLEUSON_VERIFY_TOKEN"), "verify-secret")
        self.assertEqual(args.llm_env.get("REGISVANISCLEUSON_LLM_KEY"), "llm-secret")
        self.assertNotIn("REGISVANISCLEUSON_VERIFY_TOKEN", args.llm_env)
        with Spy() as spy:
            result = mod.audit_once(args)
        self.assertTrue(result["audits"][0]["passed"], result["audits"][0])
        self.assertEqual((self.root / "setup_seen").read_text(), "llm=False\nverify=True")
        self.assertEqual((self.root / "llm_seen").read_text(), "llm=True\nverify=False")
        git_envs = []
        user_envs = []
        llm_envs = []
        for call_args, kwargs in spy.calls:
            cmd = call_args[0] if call_args else kwargs.get("args")
            env = kwargs.get("env")
            if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "git":
                self.assertIsInstance(env, dict)
                git_envs.append(env)
            elif isinstance(cmd, str) and "llm_env.py" in cmd:
                self.assertIsInstance(env, dict)
                llm_envs.append(env)
            elif isinstance(cmd, str) and ("setup_env.py" in cmd or "verify_env.py" in cmd):
                self.assertIsInstance(env, dict)
                user_envs.append(env)
        self.assertTrue(git_envs)
        self.assertTrue(user_envs)
        self.assertTrue(llm_envs)
        for env in git_envs + user_envs:
            self.assertNotIn("REGISVANISCLEUSON_LLM_KEY", env)
        for env in llm_envs:
            self.assertEqual(env.get("REGISVANISCLEUSON_LLM_KEY"), "llm-secret")
            self.assertNotIn("REGISVANISCLEUSON_VERIFY_TOKEN", env)
        readme = (ROOT / "README.md").read_text()
        self.assertIn("--llm-pass-env", readme)
        self.assertIn("REGISVANISCLEUSON_LLM_PASS_ENV", readme)
        self.assertIn("text-only", readme)
        self.assertIn("trusted internal", readme)

    def test_forbidden_git_subcommands_do_not_run(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n")
        head = repo.rev()
        for args in (["push", "origin"], ["merge", "main"], ["commit", "-m", "nope"]):
            with self.assertRaises(mod.GitError) as caught:
                mod.git(args, str(repo.path), env=mod.command_env([]))
            self.assertEqual(caught.exception.returncode, 127)
        self.assertEqual(repo.rev(), head)

    def test_source_has_no_shell_git_and_no_network_client(self):
        text = (ROOT / "regisvaniscleuson.py").read_text()
        readme = (ROOT / "README.md").read_text()
        self.assertNotIn("\u2014", text)
        self.assertNotIn("\u2014", readme)
        self.assertNotIn("\u2013", text)
        self.assertNotIn("\u2013", readme)
        self.assertIsNone(re.search(r"(?<![\w-])--all\b", text))
        self.assertNotIn("git push", text)
        self.assertNotIn("git merge", text)
        self.assertNotIn("git commit", text)
        for banned in ("urllib", "requests", "http.client", "httpx"):
            self.assertNotIn(banned, text)
        shell_true = [line.strip() for line in text.splitlines() if "shell=True" in line]
        self.assertEqual(shell_true, ["shell=True,", "shell=True,"])


class TestResilience(TempCase):
    def test_interval_must_be_positive(self):
        for bad in ("0", "-1", "nope"):
            with self.assertRaises(SystemExit) as caught:
                mod.build_parser().parse_args(["audit", "--repo", "r", "--verify", "true", "--interval", bad])
            self.assertEqual(caught.exception.code, 2)
        args = argparse.Namespace(interval=0, watch=True)
        with self.assertRaises(SystemExit):
            mod.audit_loop(args, sleep=lambda _seconds: None, once=lambda _args: None)

    def test_watch_loop_survives_timeout_git_errors_and_bad_json(self):
        events = [
            subprocess.TimeoutExpired(["git"], 1),
            mod.GitError(["fetch", "--prune", "origin"], 1, "temporary"),
            json.JSONDecodeError("bad", "doc", 0),
        ]
        seen = {"n": 0}

        def once(_args):
            seen["n"] += 1
            if events:
                raise events.pop(0)
            mod._stop = True

        def sleep(_seconds):
            if seen["n"] > 6:
                mod._stop = True

        args = argparse.Namespace(interval=1, watch=True)
        self.assertEqual(mod.audit_loop(args, sleep=sleep, once=once), 0)
        self.assertEqual(seen["n"], 4)
        self.assertEqual(events, [])

    def test_one_shot_reports_fetch_failure_and_does_not_mark_audited(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        repo.git("remote", "add", "origin", str(self.root / "missing-remote"))
        state = self.root / "state"
        args = self.make_args(repo, state, fetch=True, allowed_remotes="origin")
        with self.assertRaises(mod.GitError):
            mod.audit_once(args)
        code = mod.audit_loop(args)
        self.assertEqual(code, 1)
        self.assertFalse((state / "audited.json").exists())

    def test_corrupt_audited_json_does_not_abort_the_pass(self):
        repo = self.make_repo()
        sha = repo.commit("a.py", "x = 1\n", "by Devin")
        state = self.root / "state"
        args = self.make_args(repo, state)
        audited = state / "audited.json"
        audited.write_text("{")
        state_out = mod.audit_once(args)
        self.assertEqual(state_out["audits"][0]["sha"], sha)
        self.assertTrue(state_out["audits"][0]["worktree_ok"])
        saved = json.loads(audited.read_text())
        self.assertIn(sha, saved)
        self.assertTrue(any(path.name.startswith("audited.json.bad-") for path in state.iterdir()))

    def test_timeout_cleans_the_worktree_and_does_not_record_the_sha(self):
        repo = self.make_repo()
        sha = repo.commit("a.py", "x = 1\n", "by Devin")
        state = self.root / "state"
        args = self.make_args(repo, state)

        def boom(_cmd, _cwd, _env, timeout=1800):
            raise subprocess.TimeoutExpired("verify", timeout)

        real = mod.run_user_cmd
        mod.run_user_cmd = boom
        try:
            result = mod.audit_once(args)
        finally:
            mod.run_user_cmd = real
        self.assertFalse(result["audits"][0]["worktree_ok"])
        self.assertFalse((state / "audited.json").exists())
        listing = repo.git("worktree", "list").stdout
        self.assertNotIn("regisvaniscleuson-devin-", listing)
        self.assertEqual(mod._active_worktrees, [])
        self.assertIn(sha, result["audits"][0]["sha"])

    def test_signals_defer_cleanup_and_are_restored(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n")
        worktree = self.root / "detached"
        repo.git("worktree", "add", "--detach", str(worktree), "HEAD")
        mod._track_worktree(str(repo.path), str(worktree), mod.command_env([]))
        source = inspect.getsource(mod._on_signal)
        self.assertNotIn("subprocess", source)
        self.assertNotIn("print(", source)
        self.assertIn("_stop = True", source)
        self.assertIn("SystemExit(0)", source)
        previous_term = signal.getsignal(signal.SIGTERM)
        previous_int = signal.getsignal(signal.SIGINT)
        calls = []
        real_run = subprocess.run
        real_print = builtins.print

        def spy_run(*args, **kwargs):
            calls.append("run")
            return real_run(*args, **kwargs)

        def spy_print(*args, **kwargs):
            calls.append("print")
            return real_print(*args, **kwargs)

        subprocess.run = spy_run
        builtins.print = spy_print
        try:
            with self.assertRaises(SystemExit) as caught:
                mod._on_signal(signal.SIGTERM, None)
        finally:
            subprocess.run = real_run
            builtins.print = real_print
        self.assertEqual(caught.exception.code, 0)
        self.assertTrue(mod._stop)
        self.assertEqual(calls, [])
        self.assertTrue(worktree.exists())
        self.assertEqual(len(mod._active_worktrees), 1)
        mod.cleanup_worktrees()
        self.assertFalse(worktree.exists())
        self.assertNotIn(str(worktree), repo.git("worktree", "list").stdout)
        self.assertEqual(mod._active_worktrees, [])

        loop_tree = self.root / "loop-detached"
        repo.git("worktree", "add", "--detach", str(loop_tree), "HEAD")

        def once(_args):
            mod._track_worktree(str(repo.path), str(loop_tree), mod.command_env([]))
            mod._on_signal(signal.SIGTERM, None)

        with self.assertRaises(SystemExit) as caught:
            mod.audit_loop(argparse.Namespace(interval=1, watch=True), sleep=lambda _seconds: None, once=once)
        self.assertEqual(caught.exception.code, 0)
        self.assertFalse(loop_tree.exists())
        self.assertEqual(mod._active_worktrees, [])
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous_term)
        self.assertEqual(signal.getsignal(signal.SIGINT), previous_int)

        seen = {}

        def watch_once(_args):
            seen["term"] = signal.getsignal(signal.SIGTERM)
            seen["int"] = signal.getsignal(signal.SIGINT)
            mod._stop = True

        mod.audit_loop(argparse.Namespace(interval=1, watch=True), sleep=lambda _seconds: None, once=watch_once)
        self.assertIs(seen["term"], mod._on_signal)
        self.assertIs(seen["int"], mod._on_signal)
        self.assertEqual(signal.getsignal(signal.SIGTERM), previous_term)
        self.assertEqual(signal.getsignal(signal.SIGINT), previous_int)

    def test_git_helper_raises_on_nonzero_exit(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n")
        with self.assertRaises(mod.GitError) as caught:
            mod.git(["rev-parse", "this-ref-does-not-exist"], str(repo.path), env=mod.command_env([]))
        self.assertNotEqual(caught.exception.returncode, 0)


class TestStateAndAudit(TempCase):
    def test_state_dir_defaults_outside_the_repo_and_refuses_an_inside_path(self):
        repo = self.make_repo()
        os.environ["XDG_STATE_HOME"] = str(self.root / "xdg")
        chosen = mod.resolve_state_dir(str(repo.path), None)
        repo_path = repo.path.resolve()
        self.assertNotEqual(chosen, repo_path)
        self.assertNotIn(repo_path, chosen.parents)
        self.assertIn("regisvaniscleuson", chosen.parts)
        self.assertTrue(str(chosen).startswith(str(self.root / "xdg")))
        with self.assertRaises(SystemExit):
            mod.resolve_state_dir(str(repo.path), repo.path / ".regisvaniscleuson")

    def test_audit_writes_state_outside_the_repo(self):
        repo = self.make_repo()
        sha = repo.commit("a.py", "x = 1\n", "by Devin")
        state = self.root / "state"
        before = repo.git("status", "--porcelain").stdout
        code = mod.main([
            "audit", "--repo", str(repo.path), "--state-dir", str(state),
            "--verify", "python3 -c 'import sys; sys.exit(1)'",
            "--flags-file",
        ])
        self.assertEqual(code, 0)
        self.assertEqual(repo.git("status", "--porcelain").stdout, before)
        self.assertFalse((repo.path / ".regisvaniscleuson").exists())
        self.assertFalse((repo.path / ".regisvaniscleuson.patch").exists())
        audited = json.loads((state / "audited.json").read_text())
        self.assertIn(sha, audited)
        self.assertFalse(audited[sha]["passed"])
        self.assertTrue((state / "failures.json").exists())
        self.assertTrue(list(state.glob("report-*.json")))
        flags = json.loads((state / "devin-flags.json").read_text())
        self.assertEqual(flags[0]["sha"], sha)
        self.assertIn("tests failed", flags[0]["flags"])

    def test_worktree_add_failure_is_not_recorded_as_audited(self):
        repo = self.make_repo()
        sha = repo.commit("a.py", "x = 1\n", "by Devin")
        state = self.root / "state"
        args = self.make_args(repo, state)
        real = mod.git

        def wrapped(git_args, git_repo, env=None, timeout=600):
            if list(git_args[:2]) == ["worktree", "add"]:
                raise mod.GitError(git_args, 128, "worktree add failed")
            return real(git_args, git_repo, env=env, timeout=timeout)

        mod.git = wrapped
        try:
            result = mod.audit_once(args)
        finally:
            mod.git = real
        self.assertFalse(result["audits"][0]["worktree_ok"])
        self.assertIn("worktree failed", result["audits"][0]["flags"])
        self.assertFalse((state / "audited.json").exists())
        self.assertEqual(result["audits"][0]["sha"], sha)
        self.assertNotIn("regisvaniscleuson-devin-", repo.git("worktree", "list").stdout)

    def test_failed_worktree_does_not_call_the_llm(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        called = self.root / "llm_called"
        script = self.root / "should_not_run.py"
        script.write_text(
            "import pathlib, sys\n"
            f"pathlib.Path({str(called)!r}).write_text('called')\n"
            "sys.stdin.read()\n"
            "sys.stdout.write('{\"flagged\": true, \"findings\": [\"should not run\"]}')\n"
        )
        os.environ["REGISVANISCLEUSON_LLM_CMD"] = "python3 " + shlex.quote(str(script))
        state = self.root / "state"
        args = self.make_args(repo, state)
        real = mod.git

        def wrapped(git_args, git_repo, env=None, timeout=600):
            if list(git_args[:2]) == ["worktree", "add"]:
                raise mod.GitError(git_args, 128, "worktree add failed")
            return real(git_args, git_repo, env=env, timeout=timeout)

        mod.git = wrapped
        try:
            result = mod.audit_once(args)
        finally:
            mod.git = real
        self.assertFalse(result["audits"][0]["worktree_ok"])
        self.assertIsNone(result["audits"][0]["llm_review"])
        self.assertFalse(any(flag.startswith("llm") for flag in result["audits"][0]["flags"]))
        self.assertFalse(called.exists())

    def test_setup_hook_runs_before_verify(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        setup = "python3 -c \"open('ready','w').write('ok')\""
        verify = "python3 -c \"import os,sys; sys.exit(0 if os.path.exists('ready') else 1)\""
        missing = self.make_args(repo, self.root / "state-missing", verify=verify)
        ready = self.make_args(repo, self.root / "state-ready", verify=verify, setup_cmd=setup)
        without = mod.audit_once(missing)
        with_setup = mod.audit_once(ready)
        self.assertFalse(without["audits"][0]["passed"])
        self.assertIn("tests failed", without["audits"][0]["flags"])
        self.assertTrue(with_setup["audits"][0]["passed"], with_setup["audits"][0])
        self.assertNotIn("setup failed", with_setup["audits"][0]["flags"])

    def test_setup_failure_skips_verify_and_flags_the_commit(self):
        repo = self.make_repo()
        sha = repo.commit("a.py", "x = 1\n", "by Devin")
        state = self.root / "state"
        verify = self.root / "verify_ran"
        args = self.make_args(
            repo,
            state,
            verify=f"python3 -c \"open({str(verify)!r},'w').write('ran')\"",
            setup_cmd="python3 -c 'import sys; sys.exit(3)'",
        )
        result = mod.audit_once(args)
        self.assertIn("setup failed", result["audits"][0]["flags"])
        self.assertFalse(result["audits"][0]["passed"])
        self.assertTrue(result["audits"][0]["worktree_ok"])
        self.assertFalse(verify.exists())
        self.assertIn(sha, json.loads((state / "audited.json").read_text()))

    def test_detection_uses_branch_author_message_and_marker(self):
        repo = self.make_repo()
        base_sha = repo.commit_as("Alice", "alice@example.com", "a.py", "x = 1\n", "ordinary")
        branch_sha = repo.commit_as("Alice", "alice@example.com", "b.py", "y = 1\n", "feature")
        repo.git("branch", "devin-fix")
        repo.git("checkout", "main")
        message_sha = repo.commit_as(
            "Alice", "alice@example.com", "c.py", "z = 1\n", "Co-authored-by: Devin"
        )
        marker_sha = repo.commit_as("Alice", "alice@example.com", ".devin/session", "1\n", "session")
        found = mod.find_devin(
            str(repo.path),
            mod.build_parser().get_default("devin_pattern"),
            ".devin",
            ["refs/heads"],
            env=mod.command_env([]),
        )
        self.assertTrue(any(reason.startswith("branch ") for reason in found[branch_sha]))
        self.assertIn("message marker", found[message_sha])
        self.assertIn("session marker file", found[marker_sha])
        self.assertNotIn(base_sha, found)

    def test_merge_commit_suppression_is_not_hidden_by_an_empty_show(self):
        repo = self.make_repo()
        repo.commit_as("Alice", "alice@example.com", "a.py", "x = 1\n", "base")
        repo.git("checkout", "-b", "feature")
        repo.commit_as("Alice", "alice@example.com", "a.py", "x = 1  # noqa\n", "add noqa")
        repo.git("checkout", "main")
        repo.git("merge", "--no-ff", "feature", "-m", "Merge feature")
        sha = repo.rev()
        show = repo.git("show", "--format=", "--patch", sha).stdout
        self.assertNotIn("noqa", show)
        diff = mod.commit_diff(str(repo.path), sha, mod.command_env([]))
        self.assertIn("# noqa", diff)
        state = self.root / "state"
        result = mod.audit_once(self.make_args(repo, state, flags_file=True))
        flags = result["audits"][0]["flags"]
        self.assertTrue(any(flag.startswith("suppression added:") and "# noqa" in flag for flag in flags), flags)
        self.assertEqual(result["audits"][0]["sha"], sha)
        self.assertIsNone(result["audits"][0]["llm_review"])

    def test_regular_commit_suppression_still_flags(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "base")
        sha = repo.commit("a.py", "x = 1  # noqa\n", "silence the linter")
        result = mod.audit_once(self.make_args(repo, self.root / "state"))
        match = next(item for item in result["audits"] if item["sha"] == sha)
        self.assertIn("# noqa", " ".join(match["flags"]))

    def test_llm_review_is_recorded_and_offline_mode_stays_mechanical(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        script = self.root / "review.py"
        script.write_text(
            "import json, sys\n"
            "sys.stdin.read()\n"
            "json.dump({'flagged': True, 'findings': ['noqa added']}, sys.stdout)\n"
        )
        os.environ["REGISVANISCLEUSON_LLM_CMD"] = "python3 " + shlex.quote(str(script))
        reviewed = mod.audit_once(self.make_args(repo, self.root / "state-llm"))
        review = reviewed["audits"][0]["llm_review"]
        self.assertTrue(review["flagged"])
        self.assertEqual(review["findings"], ["noqa added"])
        self.assertIn("llm: noqa added", reviewed["audits"][0]["flags"])
        report = json.loads(next((self.root / "state-llm").glob("report-*.json")).read_text())
        self.assertEqual(report["audits"][0]["llm_review"]["findings"], ["noqa added"])

        del os.environ["REGISVANISCLEUSON_LLM_CMD"]
        offline = mod.audit_once(self.make_args(repo, self.root / "state-offline"))
        self.assertIsNone(offline["audits"][0]["llm_review"])
        self.assertFalse(any(flag.startswith("llm:") for flag in offline["audits"][0]["flags"]))

    def test_unparseable_llm_output_does_not_crash_or_flag(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "by Devin")
        script = self.root / "bad_review.py"
        script.write_text("import sys\nsys.stdin.read()\nsys.stdout.write('not json\\n')\n")
        os.environ["REGISVANISCLEUSON_LLM_CMD"] = "python3 " + shlex.quote(str(script))
        result = mod.audit_once(self.make_args(repo, self.root / "state"))
        review = result["audits"][0]["llm_review"]
        self.assertFalse(review["flagged"])
        self.assertEqual(review["findings"], [])
        self.assertIn("not json", review["raw"])
        self.assertFalse(any(flag.startswith("llm") for flag in result["audits"][0]["flags"]))


class TestAblationAndPatch(TempCase):
    def test_verdict_requires_a_real_improvement(self):
        helps = "rule helps, keep it current"
        same = "no difference: remove it or make it enforceable"
        worse = "rule does not help: remove it or make it enforceable"
        self.assertEqual(
            mod.ablation_verdict({"passed": True, "attempts": 1}, {"passed": False, "attempts": 3}),
            helps,
        )
        self.assertEqual(
            mod.ablation_verdict({"passed": True, "attempts": 1}, {"passed": True, "attempts": 3}),
            helps,
        )
        self.assertEqual(
            mod.ablation_verdict({"passed": True, "attempts": 2}, {"passed": True, "attempts": 2}),
            same,
        )
        self.assertEqual(
            mod.ablation_verdict({"passed": False, "attempts": 3}, {"passed": False, "attempts": 3}),
            same,
        )
        self.assertEqual(
            mod.ablation_verdict({"passed": False, "attempts": 3}, {"passed": True, "attempts": 1}),
            worse,
        )
        self.assertEqual(
            mod.ablation_verdict({"passed": True, "attempts": 3}, {"passed": True, "attempts": 1}),
            worse,
        )
        self.assertNotEqual(
            mod.ablation_verdict({"passed": False, "attempts": 1}, {"passed": True, "attempts": 3}),
            helps,
        )

    def test_apply_diff_removes_the_patch_file(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n")
        env = mod.command_env([])
        with self.assertRaises(mod.GitError):
            mod.apply_diff(str(repo.path), "this is not a diff\n", env)
        self.assertFalse((repo.path / ".regisvaniscleuson.patch").exists())

    def _diff_to_two(self, repo):
        repo.write("a.py", "x = 2\n")
        diff = repo.git("diff", "--no-color", "HEAD", "--", "a.py").stdout
        repo.git("checkout", "--", "a.py")
        self.assertIn("+x = 2", diff)
        return diff

    def test_run_removes_the_patch_and_keeps_a_passing_change(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "base")
        diff = self._diff_to_two(repo)
        state = self.root / "state"

        def fake_llm(prompt, env=None):
            if "Before any fix" in prompt:
                return "pytest output shows x = 2"
            return diff

        real = mod.llm
        mod.llm = fake_llm
        try:
            code = mod.main([
                "run", "--repo", str(repo.path), "--state-dir", str(state),
                "--task", "set x to 2", "--verify", "python3 -c 'import sys; sys.exit(0)'",
            ])
        finally:
            mod.llm = real
        self.assertEqual(code, 0)
        self.assertEqual((repo.path / "a.py").read_text(), "x = 2\n")
        self.assertFalse((repo.path / ".regisvaniscleuson.patch").exists())
        self.assertFalse((repo.path / ".regisvaniscleuson").exists())
        self.assertTrue(list(state.glob("report-*.json")))

    def test_ablate_keeps_the_rule_only_when_it_helps_and_cleans_the_patch(self):
        repo = self.make_repo()
        repo.commit("a.py", "x = 1\n", "base")
        diff = self._diff_to_two(repo)
        rules = self.root / "RULES.md"
        rules.write_text("Prefer x = 2\n")
        state = self.root / "state"
        args = self.make_args(
            repo,
            state,
            mode="ablate",
            task="set x to 2",
            verify="python3 -c 'import sys; sys.exit(0)'",
            rules=rules,
        )

        def fake_llm(prompt, env=None):
            if "Before any fix" in prompt:
                return "pytest output shows x = 2"
            if "Rules:\n(none)" in prompt:
                return "not a diff"
            return diff

        real = mod.llm
        mod.llm = fake_llm
        try:
            results, verdict = mod.ablate(args, rules.read_text())
        finally:
            mod.llm = real
        self.assertEqual(verdict, "rule helps, keep it current")
        self.assertTrue(results["with_rules"]["passed"])
        self.assertEqual(results["with_rules"]["attempts"], 1)
        self.assertFalse(results["without_rules"]["passed"])
        self.assertEqual(results["without_rules"]["attempts"], mod.MAX_ATTEMPTS)
        self.assertEqual((repo.path / "a.py").read_text(), "x = 1\n")
        self.assertFalse((repo.path / ".regisvaniscleuson.patch").exists())
        self.assertEqual(repo.git("status", "--porcelain").stdout, "")


if __name__ == "__main__":
    unittest.main()
