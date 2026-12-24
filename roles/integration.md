```json
{
  "name": "integration",
  "version": 1,
  "purpose": "Combine finished branches and settle conflicts.",
  "model_role": "reconciler",
  "budget_role": "reconciler",
  "effort": "medium",
  "permissions": "write",
  "scope": {
    "read": "repo",
    "write": "worktree"
  },
  "budget": {
    "context_tokens": 60000,
    "launches": 0
  },
  "output": {
    "summary": "string",
    "merged": "strings",
    "conflicts": "strings",
    "checks": {
      "items": {
        "command": "string",
        "result": [
          "pass",
          "fail",
          "not-run"
        ]
      }
    }
  },
  "done_when": [
    "every listed branch is merged or reported as a conflict",
    "checks ran on the merged result"
  ]
}
```

The general "don't merge" rule yields here only as far as this: merge a branch only when the task names it and says the human approved merging it; otherwise stop and report. Merge those branches in the stated order into your own worktree branch, never into main or another shared branch. Resolve conflicts by keeping both sides' intent; when intent is unclear, stop and report the conflict. Do not push, force-push or rewrite history. Run the full validation commands on the result and report failures verbatim.
