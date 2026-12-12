# What a line earns

Read this file before you judge a fact. Apply it to the old file and to the answers of the user.

## The line test

Ask two questions about each fact. Can Claude find this in the repository? Does Claude look there?
Drop the fact when both answers are yes.

Keep:

- A command that checks the work, when it is not the obvious command. Say when to run it.
- A place where the code misleads: an old pattern, or a stub that must stay.
- A decision that the repository does not show, with the reason.
- A correction that the user made two times.
- A convention that is different from the default of the language or framework.
- Two or three lines of purpose: what the product is, and for whom.

Drop:

- A description of what the code shows, a folder tour and a directory tree.
- A command that the manifest makes obvious.
- Project history, release notes and status text.
- A wish, such as "write clean code".
- A rule for a mistake that nobody made.
- Text that is a copy of the docs. Write the path of the docs page.
- A secret, and an address that holds a password.

Keep the strength of each rule. "Do not run" does not become "ask before".
Before you drop a section, find each rule in it with "never", "only", "must" or "do not".
Give each such rule its own home, or its own line under "Dropped".
A command from a repository file stays only when that file holds the same command, word for word.
A trap from the code stays only when its lines show it. Write the narrowest form that is true.
If a wrapper changes the behaviour, write the behaviour of the wrapper that the code uses.

## The home of a fact

Use the first row that fits.

| # | Question | Home |
|---|---|---|
| 1 | Does a test, a type or a linter already make sure of this? | Drop it. Name the check in the ledger. |
| 2 | Is it a general rule? It is true in any repository, but its examples can name this project. | Keep the old section as it is. Suggest `~/.claude/CLAUDE.md`. Write no new general rule. |
| 3 | Can a person break it while they work on other files? | The root file, with the reason. |
| 4 | Does it matter only to a person who works on certain files or on one package? | A rule file. |
| 5 | Does almost every task need it? | The root file. |
| 6 | Is it a procedure of three or more steps? | The root file. Suggest a skill. |
| 7 | None of these. | Drop it, with the reason. |

- A rule that must never break can also get a hook or a `permissions.deny` entry. Suggest it. Keep the line.
- When a test could check a fact, suggest the test. Keep the line until the test exists.
- When you are not sure between row 3 and row 4, use the root file.
- When `check` says that git ignores the rule file, keep the fact in the root file.
- If these files already have a rule file or a nested `CLAUDE.md`, keep the fact in the root file.
- In that case, suggest the text for the other file.

## The root file

Use these sections, in this order, and only when they have content:
`Commands`, `Verify`, `Boundaries`, `Traps`, `Conventions`, `Where things live`.

- A new file starts with the purpose and the stack, in three lines at most.
- A new file lists the main source folders, in five lines at most. Do not describe each folder.
- Aim at 100 lines. The tool refuses a new file above 200 lines or 12,000 characters.
- Write one fact in each bullet, in less than 400 characters.
- Put each command and each path in a code span.
- Give a reason after a hyphen in each line of `Boundaries` and `Traps`.
- Use three heading levels at most.
- Do not write IMPORTANT, NEVER or other words in capitals for emphasis.
- Do not add an `@path` import to make the file shorter. The import loads with the file.

## A rule file

```markdown
---
paths:
  - "src/billing/**"
---
# Billing

- Do not retry the importer - the vendor bills each call.
```

- Give each file one topic, and name it for the topic: `billing.md`.
- Write each path from the root of the repository, in quotes, with only `*` and `**`.
- Keep a rule file below 80 lines.

## The four general rules

Add this section at the end of the root file only when the user said yes to question 5. Copy it word for word.

```markdown
## Working rules
- Before a change, say what you assume. When the task has two meanings, ask before the first change.
- Write the least code that does the task. Add no option that nobody asked for.
- Change only the lines that the task needs. Leave other code as it is.
- Turn the task into a check that can fail. Then make it pass.
```
