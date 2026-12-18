# Regisvaniscleuson

Regisvaniscleuson is a small agent loop for one task at a time. It follows the ideas in [Reinventing the SDLC around superintelligence](https://grok.com/news/reinvent-the-sdlc-around-superintelligence). This copy is a draft and has not been run against a repository yet.

The codebase is the agent's memory. The loop scans for suppression comments an agent might copy, asks what evidence would show a change worked, runs the verify command itself, and writes a report an engineer can judge. Recurring failures become proposals for a lint rule, a CI check, or an API change. Attempts are capped. Nothing is merged or pushed.

## Modes

```bash
python regisvaniscleuson.py run    --repo R --task "..." --verify "pytest -q" [--rules RULES.md]
python regisvaniscleuson.py ablate --repo R --task "..." --verify "pytest -q" --rules RULES.md
python regisvaniscleuson.py audit  --repo R --verify "pytest -q" [--watch --interval 300 --fetch --flags-file]
```

`--repo` and `--verify` are required in every mode. `--task` is required for `run` and `ablate`.

### run

Scans the target repo for suppression comments (`eslint-disable`, `noqa`, `type: ignore`, `@ts-ignore`, `nolint`, `#[allow(`), records an evidence prompt, then tries up to `REGISVANISCLEUSON_MAX_ATTEMPTS` patches (default 3). Each attempt must be a unified diff. The bot applies it, runs `--verify`, and rolls the patch back when verification fails.

Without `REGISVANISCLEUSON_LLM_CMD`, `run` stays offline. It scans, saves the evidence prompt in the report, and stops before patching.

`--rules PATH` includes that file's text in the prompt.

### ablate

Runs the same task twice from a clean working tree: once with `--rules` and once without. It prints both outcomes and a short verdict on whether the rules changed the result. Tracked local changes stop the run before either trial.

### audit

Watches work attributed to the coding agent Devin and only reports on it. It does not merge, push, reject, or edit Devin's branches.

A commit is included when any of these match:

- the branch name
- the author or committer name or email
- the commit message
- a path listed as a session marker

`--devin-pattern` (environment variable `REGISVANISCLEUSON_DEVIN_PATTERN`) is a case-insensitive regular expression. The default is `devin|co-authored-by:\s*devin`.

`--devin-markers` (environment variable `REGISVANISCLEUSON_DEVIN_MARKERS`) is a comma-separated list of paths. The default is `.devin`.

Each matching commit is checked out in a temporary detached git worktree, so the current working tree stays untouched. The commit is flagged when tests fail, added lines match a known suppression, or a signature already stored in `failures.json` shows up.

- `--watch` keeps scanning until Ctrl+C.
- `--interval SECONDS` sets the pause between scans when `--watch` is set. The default is `300`.
- `--fetch` runs `git fetch --all --prune` before each scan. That updates remote-tracking refs only.
- `--flags-file` appends flagged commits to `.regisvaniscleuson/devin-flags.json`.

## Environment variables

| Variable | Role |
| --- | --- |
| `REGISVANISCLEUSON_LLM_CMD` | Shell command that reads a prompt on stdin and prints a reply. When unset, the bot stays offline and does not patch. |
| `REGISVANISCLEUSON_MAX_ATTEMPTS` | Patch attempts per task. Default: `3`. |
| `REGISVANISCLEUSON_DEVIN_PATTERN` | Default for `--devin-pattern`. |
| `REGISVANISCLEUSON_DEVIN_MARKERS` | Default for `--devin-markers`. |

## Reports

State and reports are written inside the target repo, under `.regisvaniscleuson/`:

- `report-*.json` holds the evidence spec, attempts, verify output, and diff.
- `failures.json` counts failure signatures and feeds check proposals.
- `audited.json` lists commits audit mode has already checked.
- `devin-flags.json` lists flagged commits, and is written only with `--flags-file`.

`run` and `ablate` also write `.regisvaniscleuson.patch` in the target repo while a diff is applied.

## Report-only guarantee

Regisvaniscleuson never merges and never pushes. `run` and `ablate` try a patch in the target working tree, roll it back when verification fails, and leave a report. `audit` reads git history, checks each commit in a throwaway worktree, and writes a report. The only git command that talks to a remote is `--fetch`, and that command is `git fetch --all --prune`.
