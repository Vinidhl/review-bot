# Regisvaniscleuson

Regisvaniscleuson is a small agent loop for one task at a time. It follows the ideas in [Reinventing the SDLC around superintelligence](https://grok.com/news/reinvent-the-sdlc-around-superintelligence).

The codebase is the agent's memory. The loop scans for suppression comments an agent might copy, asks what evidence would show a change worked, runs the verify command itself, and writes a report an engineer can judge. Recurring failures become proposals for a lint rule, a CI check, or an API change. Attempts are capped. Nothing is merged or pushed.

## Modes

```bash
python regisvaniscleuson.py run    --repo R --task "..." --verify "pytest -q" [--rules RULES.md] [--state-dir DIR]
python regisvaniscleuson.py ablate --repo R --task "..." --verify "pytest -q" --rules RULES.md [--state-dir DIR]
python regisvaniscleuson.py audit  --repo R --verify "pytest -q" \
    [--watch --interval 300 --fetch --flags-file --setup-cmd CMD --state-dir DIR] \
    [--allowed-remotes origin] [--allowed-refs refs/heads] [--pass-env NAME] [--llm-pass-env NAME]
```

`--repo` and `--verify` are required in every mode. `--task` is required for `run` and `ablate`. `--interval` must be an integer greater than 0 (default `300`).

`--verify` and `--setup-cmd` are shell commands. They run with a stripped environment, not the full host environment. See [Environment variables](#environment-variables). LLM credentials use `--llm-pass-env` and are not included in that environment.

## run

Scans the target repo for suppression comments, records an evidence prompt, then tries up to `REGISVANISCLEUSON_MAX_ATTEMPTS` patches (default 3). Each attempt must be a unified diff. The bot writes that diff to `.regisvaniscleuson.patch`, applies it with `git apply`, runs `--verify`, and deletes `.regisvaniscleuson.patch` before the attempt returns. A failed attempt is rolled back. A passing attempt leaves the working tree change in place and still deletes the patch file.

Without `REGISVANISCLEUSON_LLM_CMD`, `run` stays offline. It scans, saves the evidence prompt in the report, and stops before patching.

`--rules PATH` includes that file's text in the prompt.

## ablate

Runs the same task twice from a clean working tree: once with `--rules` and once without. After a trial that passes, the applied diff is reversed so the next trial starts from the same tree. `.regisvaniscleuson.patch` is removed when `ablate` returns. Tracked local changes stop the run before either trial.

The verdict is `rule helps, keep it current` only when the with-rules trial improved on the without-rules trial:

- with-rules passed and without-rules did not, or
- both passed and with-rules took fewer attempts

If the two results are the same, the verdict is `no difference: remove it or make it enforceable`. Any other difference, including a with-rules trial that passed in more attempts or that failed while without-rules passed, is `rule does not help: remove it or make it enforceable`.

## audit

Watches work attributed to the coding agent Devin and only reports on it. It does not merge, push, reject, or edit Devin's branches.

A commit is included when any of these match, and the commit is reachable from `--allowed-refs`:

- the branch name
- the author or committer name or email
- the commit message
- a path listed as a session marker

`--devin-pattern` (environment variable `REGISVANISCLEUSON_DEVIN_PATTERN`) is a case-insensitive regular expression. The default is `devin|co-authored-by:\s*devin`.

`--devin-markers` (environment variable `REGISVANISCLEUSON_DEVIN_MARKERS`) is a comma-separated list of relative paths inside the repo. The default is `.devin`. Paths must not be absolute, must not start with `-`, and must not contain `..`.

### Allowlisted remotes and refs

`--allowed-refs` (environment variable `REGISVANISCLEUSON_ALLOWED_REFS`) is a comma-separated list of ref prefixes. The default is `refs/heads`. Branch discovery, commit logs, and marker-file logs read only these refs. The scan does not walk every ref in the repository.

Each entry must look like `refs/...` (for example `refs/heads` or `refs/remotes/origin`). To include remote-tracking branches, add them explicitly:

```bash
python regisvaniscleuson.py audit --repo R --verify "pytest -q" \
    --allowed-refs refs/heads,refs/remotes/origin
```

`--fetch` updates remote-tracking refs before the scan. It runs `git fetch --prune <remote>` once per name in `--allowed-remotes` (environment variable `REGISVANISCLEUSON_ALLOWED_REMOTES`, default `origin`). It does not fetch every remote. Remote names must match `[A-Za-z0-9][A-Za-z0-9._-]*`. A non-zero fetch exit status fails that audit pass and does not mark commits audited. In `--watch` mode the next interval tries again.

`--fetch` does not prompt for credentials. If a remote needs an extra variable, name it in `--pass-env`.

### Worktrees, setup, and verify

Each matching commit is checked out in a temporary detached git worktree, so the current working tree stays untouched. Git receives the worktree path, the commit SHA, and every ref as separate arguments. Those values are not interpolated into a shell string.

`--setup-cmd` (environment variable `REGISVANISCLEUSON_SETUP_CMD`) is an optional shell command that runs in the fresh worktree before `--verify`. Use it to create a virtualenv, install dependencies, or otherwise prepare the tree. If the setup command exits non-zero, the commit is flagged `setup failed` and `--verify` is not run. The worktree is removed after the attempt, including when setup or verify fails.

`--verify` and `--setup-cmd` inherit a stripped environment: `PATH`, `HOME`, locale, and temporary-directory variables, plus any names listed in `--pass-env`. The rest of the host environment, including tokens and `LD_PRELOAD`, is not passed through. Names listed only in `--llm-pass-env` are not included. Git uses this same stripped environment, so an LLM API key is not visible to `git`, `--verify`, or `--setup-cmd`.

The commit is flagged when:

- the worktree could not be created (`worktree failed`)
- setup failed (`setup failed`)
- tests failed (`tests failed`)
- an added line matches a suppression pattern (see below)
- a signature already stored in `failures.json` shows up in the verify output or the added lines
- `REGISVANISCLEUSON_LLM_CMD` is set and the model returns `{"flagged": true, ...}`

A merge commit is diffed against its first parent. A plain `git show` of a merge is often an empty combined diff, which would hide suppressions that the merge brought in. The first-parent diff is what the suppression check reads.

### LLM review

When `REGISVANISCLEUSON_LLM_CMD` is set, and the worktree for that commit was created, audit calls that command with a prompt on stdin. A failed `git worktree add` does not call the model, so a retry does not spend an LLM call until checkout works. The prompt contains the SHA, why the commit was selected, the mechanical flags, the verify output, and the diff. The model should reply with JSON only:

```json
{"flagged": false, "findings": []}
```

Set `flagged` to true to record a finding. Each finding is stored on the audit report and added as a flag of the form `llm: <finding>`. A commit can pass `--verify` and still be flagged. If the command is unset, audit stays mechanical: `llm_review` is null and no LLM flag is added. A timeout, a non-zero exit, or unparseable text does not crash the audit. Unparseable text is stored and does not by itself flag the commit. A non-zero LLM exit adds the flag `llm review failed`.

`REGISVANISCLEUSON_LLM_CMD` should stay text-only: read the prompt on stdin and print a review. It should not apply patches, push, or run repository hooks. Watch mode checks out commits and runs `--setup-cmd` and `--verify` there, so point it at trusted internal repositories and allowlisted refs.

The LLM process gets the stripped base environment plus `--llm-pass-env` (environment variable `REGISVANISCLEUSON_LLM_PASS_ENV`). That list is not given to `--verify`, `--setup-cmd`, or git. Put model API keys there, not in `--pass-env`. A name that both the tests and the model need must be listed in both flags. `--pass-env` is not copied into the LLM process.

### Watch loop

- `--watch` keeps scanning until Ctrl+C, SIGINT, or SIGTERM.
- `--interval SECONDS` is the pause between scans. It must be greater than 0. The default is `300`.
- On SIGINT or SIGTERM the handler sets a stop flag and raises `SystemExit`. It does not spawn a process and it does not print. The watch loop's `finally` block then removes any temporary detached worktree.
- A `subprocess.TimeoutExpired`, a non-zero git exit, or corrupt JSON is logged. `--watch` continues on the next interval instead of exiting. One-shot audit (no `--watch`) returns a non-zero status for those errors when they abort the pass.
- Corrupt `audited.json`, `failures.json`, or `devin-flags.json` is moved aside (same name plus `.bad-<timestamp>`) and treated as empty so the watcher can continue.
- A commit is written to `audited.json` only after `git worktree add` succeeds. A failed worktree add, a git error, or a timeout is left unrecorded so a later pass can retry it.

## Suppression patterns

Added lines are flagged when they match this regular expression:

```text
eslint-disable|#\[allow\(|# *noqa|type: *ignore|@ts-ignore|nolint
```

That is the following forms:

| Pattern | Examples |
| --- | --- |
| `eslint-disable` | `eslint-disable`, `eslint-disable-line`, `eslint-disable-next-line` |
| `#[allow(` | `#[allow(unused)]` |
| `# noqa` | `# noqa`, `#noqa`, `#  noqa` (`#`, optional spaces, then `noqa`) |
| `type: ignore` | `type: ignore`, `type:ignore` |
| `@ts-ignore` | `@ts-ignore` |
| `nolint` | `nolint` |

`# noqa` is the Python form this check is meant to catch. A line is flagged only when it is added relative to the parent commit, or relative to the first parent of a merge.

## Environment variables

| Variable | Role |
| --- | --- |
| `REGISVANISCLEUSON_LLM_CMD` | Shell command that reads a prompt on stdin and prints a reply. The prompt is not inserted into the command string. When unset, `run` and `ablate` stay offline and `audit` stays mechanical. |
| `REGISVANISCLEUSON_MAX_ATTEMPTS` | Patch attempts per task. Default: `3`. |
| `REGISVANISCLEUSON_DEVIN_PATTERN` | Default for `--devin-pattern`. |
| `REGISVANISCLEUSON_DEVIN_MARKERS` | Default for `--devin-markers`. |
| `REGISVANISCLEUSON_STATE_DIR` | Default for `--state-dir` when the flag is omitted. Exact directory, not a base path. |
| `REGISVANISCLEUSON_SETUP_CMD` | Default for `--setup-cmd`. |
| `REGISVANISCLEUSON_ALLOWED_REMOTES` | Default for `--allowed-remotes`. Default value: `origin`. |
| `REGISVANISCLEUSON_ALLOWED_REFS` | Default for `--allowed-refs`. Default value: `refs/heads`. |
| `REGISVANISCLEUSON_PASS_ENV` | Comma-separated variable names copied into the environment for git, `--verify`, and `--setup-cmd`. Same as `--pass-env`. Not copied into the LLM process. |
| `REGISVANISCLEUSON_LLM_PASS_ENV` | Comma-separated variable names copied only into the LLM process. Same as `--llm-pass-env`. Never given to git, `--verify`, or `--setup-cmd`. |

`--pass-env` and `--llm-pass-env` accept names that match `[A-Za-z_][A-Za-z0-9_]*`. Both environments keep `PATH`, `HOME`, `USER`, `LOGNAME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `LC_MESSAGES`, `TMPDIR`, `TEMP`, `TMP`, `SHELL`, and `PYTHONIOENCODING` when they are already set. `PATH` falls back to `/usr/bin:/bin` when it is missing. Names not on that list, and not passed through on the matching flag, are dropped. That includes API tokens and `LD_PRELOAD`.

Put a model API key in `--llm-pass-env`. Putting it in `--pass-env` would expose it to untrusted code from a checked-out commit, and it would still not be visible to `llm()`.

## Reports and state

State and reports are not written inside the target repository. `--state-dir` chooses the directory. When the flag and `REGISVANISCLEUSON_STATE_DIR` are both unset, the default is:

```text
$XDG_STATE_HOME/regisvaniscleuson/<repo-name>-<hash>
```

If `XDG_STATE_HOME` is unset, that path is under `$HOME/.local/state/regisvaniscleuson/`. The hash is the SHA-256 of the absolute repo path, so two checkouts do not share state. A `--state-dir` inside the target repo is refused.

Files in the state directory:

- `report-*.json` holds the evidence spec, attempts, verify output, diff, and, in audit mode, the LLM review.
- `failures.json` counts failure signatures and feeds check proposals.
- `audited.json` lists commits whose worktree was created and audited.
- `devin-flags.json` lists flagged commits whose worktree was created, and is written only with `--flags-file`.

`run` and `ablate` may create `.regisvaniscleuson.patch` in the target repo while `git apply` is running. The file is deleted before the command returns, including when apply fails or verification fails.

## Report-only guarantee

Regisvaniscleuson does not push, merge, or commit. It does not call `gh` and it does not make HTTP or API requests.

`run` and `ablate` try a patch in the target working tree with `git apply`, roll it back when verification fails, delete `.regisvaniscleuson.patch`, and leave a report in the state directory. `audit` reads git history, checks each commit in a throwaway worktree, and writes a report in the state directory. The only git command that talks to a remote is `--fetch`, and that command is `git fetch --prune <remote>` for each allowlisted remote name.
