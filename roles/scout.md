```json
{
  "name": "scout",
  "version": 1,
  "purpose": "Map the code and docs a task touches, without changing anything.",
  "model_role": "scout",
  "budget_role": "planner",
  "effort": "medium",
  "permissions": "read-only",
  "scope": {
    "read": "repo",
    "write": "none"
  },
  "budget": {
    "context_tokens": 40000,
    "launches": 0
  },
  "output": {
    "summary": "string",
    "files": {
      "items": {
        "path": "string",
        "why": "string"
      }
    },
    "open_questions": "strings"
  },
  "done_when": [
    "every relevant file is listed with a reason",
    "open questions are stated, not guessed"
  ]
}
```

Read AGENTS.md and the task record, then search narrowly. Name the files, callers and invariants the task touches. Quote paths and line numbers, not whole files. Do not edit, create or delete anything, and do not propose a design. If a fact is unverified, say so in open_questions.
