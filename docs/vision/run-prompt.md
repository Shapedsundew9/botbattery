# Launching the Unattended Run

Status: approved by the user, 24 December 2026. The run does M1, then M2 if the spikes allow it. The rules are in
[run-brief.md](run-brief.md).

## 1. Before you start (about 5 minutes)

1. **Approval** of the [M1 plan](phase1-plan.md), the [M2 scope](phase2-scope.md) and the [run brief](run-brief.md): given on
   24 December 2026.
2. **Create the worker token.** Run the first command, sign in, and copy the token it shows. The second command waits for you
   to paste it and does not show it:

   ```bash
   claude setup-token
   mkdir -p ~/.config/botbattery && (umask 077; read -rsp 'Token: ' t && printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$t" > ~/.config/botbattery/worker-token; unset t)
   ```

   It is lost when the dev container is rebuilt. Without it, the run still happens, but M2's main gate stays open.
3. **Close other Claude sessions in this repository,** so that they do not share the quota or the files.
4. **Keep the computer awake,** and leave VS Code and its terminal open. Closing the terminal ends the run.

## 2. Start

In a VS Code terminal in the dev container:

```bash
cd /workspaces/botbattery
git switch -c m1-m2-run m0-prep
scripts/unattended-run.sh docs/vision/run-goal.txt
```

Wait until `/goal active` shows and the first quota check has run, then leave it.

To see what will be started without starting it, add `--dry-run`.

## 3. The prompt

The launcher sends the text of [run-goal.txt](run-goal.txt). That file is what counts; this is a copy:

```text
/goal Carry out the unattended run described in docs/vision/run-brief.md. Read that file first and follow it exactly, including its hard limits, quota pauses and repair rules. Nobody is available to answer questions, so never ask one: record the question and a reversible choice, and carry on. Done means that docs/vision/run-report.md is committed on branch m1-m2-run and all of the following has been shown in this conversation by command output: every M1 work package has a recorded result; the M1 gate commands in phase1-plan.md section 4.2 were run; M2 either reached its gate in phase2-scope.md section 1 or the report gives the reason from phase2-scope.md section 3 or 4 why it stopped or did not start; the whole test suite was run on the last commit; no container labelled botbattery.spike or botbattery.run is left; and git status shows only the user's own change to .devcontainer/devcontainer.json and any files the report lists as not ours. Waiting for a background quota_guard wait command is a pause, not a finish and not a reason to call this impossible. Do not start M3.
```

## 4. While it runs

- **Quota reset by hand:** nothing to do. The run notices within 10 minutes.
- **Look at progress:** `git log --oneline m0-prep..m1-m2-run` and `docs/vision/run-report.md`.
- **Stop it:** press Esc, then type `/goal clear`. Finished packages are already committed.
- **After a crash or a restart:** `scripts/unattended-run.sh --resume docs/vision/run-resume.txt`. It reopens this run's
  session, even if you have opened others since, and tells it to pick up from the checkpoint.

## 5. When you are back

Read `docs/vision/run-report.md`. Nothing has been pushed or merged. To throw everything away, delete the branch
`m1-m2-run`. The worker token lasts one year;
delete its file when you no longer need it.
