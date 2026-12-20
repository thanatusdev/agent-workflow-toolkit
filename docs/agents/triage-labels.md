# Triage labels

The skills name five triage roles. This table maps each role to the label string used in this repo. Edit the second column if the repo already uses other names.

| Role | Label in this repo | Meaning |
|---|---|---|
| `needs-triage` | `needs-triage` | A maintainer needs to evaluate it |
| `needs-info` | `needs-info` | Waiting on the reporter |
| `ready-for-agent` | `ready-for-agent` | Fully specified; an agent can pick it up |
| `ready-for-human` | `ready-for-human` | Needs a person (judgment, access, manual testing) |
| `wontfix` | `wontfix` | Will not be done |

Each triaged issue carries one category (`bug` or `enhancement`) and one role. Create missing labels once with `gh label create <name> --force`.
