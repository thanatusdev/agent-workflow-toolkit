# Issue tracker: GitHub

Tasks for this repo live as GitHub issues. Use the `gh` CLI (`gh` infers the repo from `git remote`). Before the first `gh issue create` of a session, check the target with `gh repo view --json nameWithOwner`; in a fork, `gh` can default to the upstream repo.

## Shape of the work
- **Task**: one issue. Its body holds the objective, scope, acceptance criteria (a `- [ ]` list) and the validation commands. Small tasks need no issue.
- **Spec**: one issue for a feature too big for one session (problem, solution, user stories, decisions, out of scope).
- **Ticket**: a sub-issue of the spec. Each ticket is a thin vertical slice that is verifiable on its own and fits one fresh context window. Order comes from blocking edges, not from numbering.
- **Frontier**: the open tickets whose blockers are all closed and that have no assignee. Work them first come, first served.
- **Handoff**: a comment on the issue that starts with `## Handoff` (see the task-handoff skill). The newest one is current.
- **Branch**: `issue/<n>`, one per issue. A PR closes it with `Closes #<n>`.

## Operations
- Create: `gh issue create --title "..." --body-file - <<'EOF' ... EOF` (add `--label ready-for-agent` when it is fully specified).
- Read with comments: `gh issue view <n> --comments`. JSON: `gh issue view <n> --json number,title,body,labels,state,assignees,comments`.
- List: `gh issue list --state open --label ready-for-agent`.
- Sub-issue: `gh issue create --parent <parent> ...`, or `gh issue edit <parent> --add-sub-issue <child>` (gh 2.94+). Older gh: `gh api --method POST repos/{owner}/{repo}/issues/<parent>/sub_issues -F sub_issue_id=<child database id>`, where the database id is `gh api repos/{owner}/{repo}/issues/<child> --jq .id`. Without sub-issues, start the child body with `Part of #<parent>`.
- Blocked by: `gh issue create --blocked-by <n>,<n> ...` or `gh issue edit <child> --add-blocked-by <blocker>` (gh 2.94+). Older gh: `gh api --method POST repos/{owner}/{repo}/issues/<child>/dependencies/blocked_by -F issue_id=<blocker database id>`. Without dependencies, start the child body with `Blocked by: #<n>, #<n>`.
- Open blockers: `gh api repos/{owner}/{repo}/issues/<n> --jq .issue_dependencies_summary.blocked_by` (0 means it can start).
- Claim: `gh issue edit <n> --add-assignee @me`, the first write of a session.
- Comment: `gh issue comment <n> --body-file - <<'EOF' ... EOF`
- Labels: `gh issue edit <n> --add-label "..." --remove-label "..."`; create the vocabulary once with `gh label create <name> --force`.
- Close: comment the reason first, then `gh issue close <n>`.

## Rules
- File issues only in this repo. Publishing an issue or comment is outward-facing: show the user the draft first unless they asked you to publish.
- Never close or edit a parent issue while working one of its tickets.
- Describe behavior and interfaces, not file paths or line numbers: they go stale while the issue waits.

## When a skill says "publish to the issue tracker"
Create a GitHub issue.

## When a skill says "fetch the relevant ticket"
`gh issue view <n> --comments`.
