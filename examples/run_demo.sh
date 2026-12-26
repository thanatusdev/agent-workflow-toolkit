#!/bin/sh
# Demonstrates every command against throwaway fixtures in a temp directory.
# It never reads or writes your real home: every call passes --home and a temp state dir, and the
# environment variables that redirect a target (CLAUDE_CONFIG_DIR, CODEX_HOME, GEMINI_CLI_HOME, XDG_CONFIG_HOME) are unset.
# Usage: sh examples/run_demo.sh            (output saved in examples/demo-output.txt)
set -u
TOOL="$(cd "$(dirname "$0")/.." && pwd)/scripts/workflow.py"
T="$(mktemp -d "${TMPDIR:-/tmp}/agent-workflow-demo.XXXXXX")"
T="$(cd "$T" && pwd -P)"  # physical path, so output paths can be shortened reliably
trap 'rm -rf "$T"' EXIT
export AGENT_WORKFLOW_STATE_DIR="$T/state"
unset CLAUDE_CONFIG_DIR CODEX_HOME GEMINI_CLI_HOME XDG_CONFIG_HOME ORCA_TERMINAL_HANDLE ORCA_AGENT_SESSION_ID  # else a target resolves to your real config dir
H="$T/home"
mkdir -p "$H/.claude" "$H/.codex" "$H/.gemini"
GIT="git -c user.name=demo -c user.email=demo@example.invalid"

run() {  # print the command (temp paths shortened to <tmp>), then its output and exit code
  out="$(python3 "$TOOL" "$@" 2>&1)"; code=$?
  printf '\n$ workflow.py %s\n%s\n[exit %s]\n' "$*" "$out" "$code" | sed -e "s#$T#<tmp>#g" -e "s#$TOOL#<toolkit>/scripts/workflow.py#g"
}

echo "### Global rules: fake home that already has personal Claude instructions"
printf '# My personal preferences\nUse British spelling.\n' > "$H/.claude/CLAUDE.md"
run plan-global --home "$H" --targets claude,codex,antigravity,gemini
run install-global --home "$H" --targets claude,codex --apply
run check-global --home "$H" --targets claude,codex
echo; echo "--- resulting CLAUDE.md (first 6 lines) ---"; head -6 "$H/.claude/CLAUDE.md"
run install-global --home "$H" --targets claude,codex --apply   # idempotent: nothing to do

echo; echo "### Skills: installed with the rules; a skill edited after install is never silently replaced"
(cd "$H" && ls .claude/skills .agents/skills)
printf 'tweaked\n' >> "$H/.agents/skills/task-sizing/SKILL.md"
run check-global --home "$H" --targets claude,codex
run install-global --home "$H" --targets claude,codex --apply   # refused: edited after install
run install-global --home "$H" --targets claude,codex --apply --force-modified

echo; echo "### Precedence problem: a Codex override file hides AGENTS.md"
printf 'override\n' > "$H/.codex/AGENTS.override.md"
run check-global --home "$H" --targets codex
rm "$H/.codex/AGENTS.override.md"

echo; echo "### Uninstall removes only the managed block; restore undoes it"
run uninstall-global --home "$H" --targets claude,codex --apply
echo "--- CLAUDE.md after uninstall ---"; cat "$H/.claude/CLAUDE.md"
run backups --home "$H"
LAST="$(ls "$T/state/backups" | tail -1)"
run restore "$LAST" --home "$H" --apply
echo "--- CLAUDE.md after restore (first 4 lines) ---"; head -4 "$H/.claude/CLAUDE.md"

echo; echo "### New repository"
mkdir "$T/new-repo" && git -C "$T/new-repo" init -q -b main
run bootstrap-project "$T/new-repo" --home "$H"
run bootstrap-project "$T/new-repo" --home "$H" --apply
run check-project "$T/new-repo" --home "$H"
run prompt implementer T-1
echo; echo "### Specialist roles: list, show one, check result payloads"
run roles
run roles show scout --agent codex
printf '{"verdict": "pass", "checks": [{"command": "make test", "exit_code": 0, "result": "pass"}]}' > "$T/verifier-ok.json"
run roles check verifier "$T/verifier-ok.json"
printf '{"verdict": "maybe"}' > "$T/verifier-bad.json"
run roles check verifier "$T/verifier-bad.json"
run roles check verifier "$T/verifier-bad.json" --strict
run install-extras --home "$H" --targets claude,codex   # dry run: optional grilling skill
(cd "$T/new-repo" && $GIT add -A && $GIT commit -qm bootstrap && git switch -qc feat/T-1)
run new-task "$T/new-repo" T-1 --home "$H" --apply

echo; echo "### Repository on GitHub: tasks are issues, split into blocked-by sub-issues"
mkdir "$T/gh-repo" && git -C "$T/gh-repo" init -q -b main
git -C "$T/gh-repo" remote add origin git@github.com:example/gh-repo.git
run bootstrap-project "$T/gh-repo" --home "$H" --apply
run check-project "$T/gh-repo" --home "$H"
echo; echo "--- Workflow and Agent skills sections of the new AGENTS.md ---"
sed -n '/^## Workflow/,$p' "$T/gh-repo/AGENTS.md"
run new-task "$T/gh-repo" T-2 --home "$H"   # refused: this repo uses issues
(cd "$T/gh-repo" && run start 42 codex --dry-run)
run route fix
run route --role reviewer --preset deep --home "$H"
run route --risk high --components 3 --home "$H"
run profiles --home "$H"
run profiles --home "$H" --use eco
run profiles --home "$H" --use eco --apply
echo; echo "--- A project routing.json sets who writes and who reviews ---"
mkdir -p "$T/gh-repo/.agent-workflow"
echo '{"version": 1, "roles": {"implementer": {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"}, "reviewer": {"provider": "claude", "model": "claude-opus-5-5", "effort": "high"}}}' > "$T/gh-repo/.agent-workflow/routing.json"
(cd "$T/gh-repo" && run review 42 --home "$H" --dry-run)
rm -r "$T/gh-repo/.agent-workflow"
(cd "$T/gh-repo" && run start 42 --kind plan --dry-run)
(cd "$T/gh-repo" && run prompt takeover 42)

echo; echo "### Watchdog and advisor: no AI call unless a risk signal fires"
A="$T/adv-repo"; mkdir "$A" && git -C "$A" init -q -b main
echo 'x = 1' > "$A/app.py"; git -C "$A" add app.py; $GIT -C "$A" commit -q -m base
mkdir "$A/auth"; echo 'y = 2' > "$A/auth/login.py"; git -C "$A" add auth; $GIT -C "$A" commit -q -m "add login"
(cd "$A" && run advisor 42 claude --home "$H" --base HEAD~1 --owns app.py --boundary post-check --dry-run)
(cd "$A" && run advisor 42 claude --home "$H" --base HEAD~1 --owns auth/ --boundary post-check --dry-run)

echo; echo "### Established repository (CLAUDE.md only, existing architecture doc, Makefile, CI)"
R="$T/existing-repo"
mkdir -p "$R/docs/adr" "$R/.github/workflows" && git -C "$R" init -q -b main
printf '# Team rules\n\n- Use constructor injection.\n' > "$R/CLAUDE.md"
printf '# Architecture\n' > "$R/docs/ARCHITECTURE.md"
printf 'verify:\n\t./mvnw verify\n' > "$R/Makefile"
printf '<project/>\n' > "$R/pom.xml"
printf 'name: ci\n' > "$R/.github/workflows/ci.yml"
run bootstrap-project "$R" --home "$H"
echo; echo "# After the manual migration the tool recommends (shared rules moved to AGENTS.md):"
printf '# Team rules\n\n- Use constructor injection.\n' > "$R/AGENTS.md"
printf '# Claude-only notes\n' > "$R/CLAUDE.md"
run bootstrap-project "$R" --home "$H" --apply
run check-project "$R" --home "$H"
echo; echo "--- resulting CLAUDE.md ---"; cat "$R/CLAUDE.md"

echo; echo "### Workflow graph: validate, then a mock run (no agent is launched)"
cp "$(dirname "$0")/workflow.example.json" "$T/workflow.json"
(cd "$T" && run workflow validate workflow.json && run workflow run workflow.json --mock && run workflow run workflow.json --mock --fail plan && run workflow plan workflow.json)

echo; echo "### Workflow version 2: fan-out shards, a skipped and a run conditional check (no agent is launched)"
cp "$(dirname "$0")/workflow.v2.example.json" "$T/workflow-v2.json"
(cd "$T" && run workflow validate workflow-v2.json && run workflow run workflow-v2.json --mock && run workflow plan workflow-v2.json)

echo; echo "### Report: launch counts only; tokens and cost are not measured"
run report --home "$H"

echo; echo "### Local metrics: record one event (fake numbers), then a per-model view"
run metrics --task 42 --provider codex --model gpt-demo --input-tokens 1200 --output-tokens 300 --raw-tokens 1500 --billable 0.4 --billable-unit usd --home "$H" --apply
run report --by model --home "$H"
run report --by project --format csv --home "$H"
run report --trend --home "$H"
echo; echo "### Benchmark: two mock artifacts (nothing is launched), then the comparison"
S="$(dirname "$0")/../benchmarks/suite.json"
python3 "$TOOL" bench "$S" --arm single --mock > "$T/single.json"
python3 "$TOOL" bench "$S" --arm balanced --mock > "$T/balanced.json"
run report --compare "$T/single.json" "$T/balanced.json"
printf '%s\n' '{"type":"assistant","sessionId":"demo","timestamp":"2026-12-07T10:00:00Z","message":{"id":"m1","model":"claude-demo","usage":{"input_tokens":50,"cache_read_input_tokens":900,"cache_creation_input_tokens":100,"output_tokens":40}}}' > "$T/demo-transcript.jsonl"
run metrics --task 42 --transcript "$T/demo-transcript.jsonl" --home "$H"

echo; echo "### exec and inspect: small output verbatim, big output as an excerpt plus an artifact"
(cd "$T" && run exec -- echo "short output is shown as it is")
(cd "$T" && run exec --mode test -- python3 -c "import sys; [print('FAIL: test_x' if i == 1500 else 'ok %d' % i) for i in range(3000)]; sys.exit(1)")
ID="$(ls "$T/state/artifacts" | sed 's/\.log$//' | head -1)"
run inspect "$ID" --lines 1500:1503
run inspect "$ID" --grep FAIL --max-matches 5

echo; echo "### Ownership: a switch needs the old writer's release first"
O="$T/own-repo"
mkdir -p "$O" && git -C "$O" init -q -b issue/7
printf 'demo\n' > "$O/app.txt"
(cd "$O" && $GIT add -A && $GIT commit -qm init)
(cd "$O" && run switch 7 codex --worktree "path:$O" --dry-run)
echo; echo "# The writer's handoff has one HEAD line and one branch line, each a whole line (the template's format); then it releases (dry run, then --apply):"
printf '# Handoff\n- Worktree / branch: %s / issue/7\n- HEAD: %s\n' "$O" "$(git -C "$O" rev-parse HEAD)" > "$O/HANDOFF.md"
(cd "$O" && run release 7 --home "$H" --worktree "path:$O" --handoff HANDOFF.md)
(cd "$O" && run release 7 --home "$H" --worktree "path:$O" --handoff HANDOFF.md --apply)
(cd "$O" && run sessions --home "$H")
(cd "$O" && run status 7 --home "$H" --worktree "path:$O" --json)
(cd "$O" && run switch 7 codex --home "$H" --worktree "path:$O" --dry-run)
echo; echo "# The handoff is edited after the release: status says so, and switch refuses (exit 1 and 2)"
printf 'edited after the release\n' >> "$O/HANDOFF.md"
(cd "$O" && run status 7 --home "$H" --worktree "path:$O")
(cd "$O" && run switch 7 codex --home "$H" --worktree "path:$O" --dry-run)
