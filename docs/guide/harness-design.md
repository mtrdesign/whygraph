# How the agent harness is designed

WhyGraph installs a small **agent harness** into each project: the instructions, skills, agents and
hooks that shape how Claude Code and Cursor work in your code. [Planning a change](planning.md) is the
reference for what each part does. This page explains **why** the harness has this shape, **how** it
behaves from a small task to a large one, and **which sources** the design comes from, including the
parts we took from each and the parts we left out.

!!! note "Opinions, measured where we could"
    The design rests on about 60 practitioner articles, four research papers and Claude Code's own
    documentation. Few of the articles measure anything, so [each source](#sources) is marked as
    measured, a case report or an opinion. Where we could, we measured the harness ourselves before
    the release: see [What we measured](#what-we-measured).

## The short version { #the-short-version }

Five rules explain almost every choice on this page:

1. **Process is earned, not the default.** A small task gets a short always-on block and two skills.
   A plan, agents and hooks run only when you type `/wg-plan` or `/wg-plan-deep`.
2. **One agent leads.** Other agents help only with bounded work that the lead can check: reading
   code, mechanical steps, and a review of the diff. There is no orchestrator.
3. **State lives in a file, and rules live in code where they can.** The plan file holds the run's
   state. A script reads it, and hooks hold the rules that prose alone does not hold.
4. **Tests come before code, from someone who did not plan the code.** The tests then show what was
   asked for, not what was built.
5. **Every part names the failure it fixes, and you can turn it off.** A part that fixes no failure
   that we have seen is not added.

## Three tiers { #three-tiers }

The harness has three tiers. Each tier adds process, and each one costs tokens only on the tasks that
need it.

```mermaid
flowchart LR
    task([Your task]) --> q{What kind of task?}
    q -- "a small change" --> t0["Tier 0<br/>the block, wg-why, wg-note"]
    q -- "a defect" --> t1a["Tier 1<br/>four defect lines,<br/>then the test first"]
    q -- "a large or risky change" --> t1b["Tier 1<br/>the agent suggests /wg-plan<br/>and waits"]
    t1b -- "you decline" --> t0
    t1b -- "you type /wg-plan" --> t2["Tier 2<br/>plan file, approval,<br/>steps, one review"]
    t1b -- "you type /wg-plan-deep" --> t2d["Tier 2, deep<br/>questions and an audit first,<br/>then a run without questions"]
```

| Tier | When | What runs | Editors |
|---|---|---|---|
| **0** | Every task | The [block](planning.md#the-block), the skills [`wg-why`](planning.md#wg-why) and [`wg-note`](planning.md#wg-note), and the portal's notes hooks | Claude Code and Cursor |
| **1** | A defect, or a change that matches a `/wg-plan` condition | Lines in the block: the four defect lines, and the suggestion to type `/wg-plan` | Claude Code |
| **-** | Only when you type `/wg-claude-md` | A one-time task, not a tier: it writes or shortens the project's own `CLAUDE.md` and its path rule files ([Writing CLAUDE.md](../portal/agents.md#whygraph-claude-md)). A rule about some folders goes into a path rule file, not a note: Claude Code loads the file whenever it works there, while a note reaches the agent only for its anchor and only after a person confirms it | Claude Code |
| **2** | Only when you type `/wg-plan` or `/wg-plan-deep` | A plan file, your approval, the steps, the agents `wg-scout`, `wg-worker` and `wg-reviewer`, and the plan hooks. The deep plan adds an audit by `wg-auditor` and a run without questions | Claude Code |

## How it behaves { #how-it-behaves }

### On every task (tier 0) { #tier-0 }

The agent reads the block in every session. The block is short on purpose, because a long one costs
tokens on every task. It sets the ground rules:

- Find code with CodeGraph, not grep.
- Run `wg-why` before you change existing code. It reads up to three rationale cards and the notes,
  and quotes each constraint word for word with its source. When the task adds a behaviour, it also
  searches the history one time, so a removed attempt and its reason come up before the change.
- Run `wg-why` before you write a new UI file too. It holds the UI steps: obey the convention notes,
  match an existing page of the same kind, and reuse shared components and tokens.
- Keep protected behaviour. When the task conflicts with it, stop and tell the user.
- After the user corrects you on protected behaviour, propose a note with `wg-note`.
- End with one [hand-off report](planning.md#the-hand-off-report) that names what was verified and
  what was not.
- After two failed attempts at the same problem, stop.

The portal's [hooks](../portal/agents.md#claude-code-hooks) add the notes of each file that the agent
reads or writes. The agent does not have to remember to look them up.

### On a defect or a large change (tier 1) { #tier-1 }

Before it corrects a defect, the agent writes four lines in the chat: the behaviour now, the correct
behaviour, the behaviour that must not change, and the test that fails now. It then writes that test
first. A defect gets these four lines and not a plan, because a plan adds cost and no measured gain
on a bug fix.

Before the first change of a large or risky task, the agent offers you two paths. It does this when
the change needs a decision that a person can dispute, touches 6 or more files, touches permissions,
payments, data deletion or a named migration, removes or renames part of a public API, or needs more
than one session. The first path is a plan: you type `/wg-plan`, or `/wg-plan-deep` when
you want to leave the desk. The second is a few questions about
the disputed decisions, after which the agent does the task without a plan. It recommends the plan
for the sensitive areas, a public API and work over several sessions, and the questions for the
rest. Then it waits for your answer. It offers the paths once for each task, and **it cannot start
the plan itself**: only you can.

The second path exists because of a measurement. Given the disputed decision up front, an agent
without a plan passed the same hidden tests as a `/wg-plan` run at about a sixth of the cost and time
(see [What we measured](#what-we-measured)). What a plan measurably added on those tasks was the
question. The plan's other parts, the test lock, the review and the record, matter most where a
mistake is expensive, so the agent recommends the plan there.

### In a /wg-plan run (tier 2) { #tier-2 }

```mermaid
sequenceDiagram
    actor You
    participant Lead as Agent in your session
    participant Scout as wg-scout (Haiku)
    participant Worker as wg-worker (Sonnet)
    participant Reviewer as wg-reviewer
    You->>Lead: /wg-plan and the task
    Lead->>Scout: up to 3 questions about the code
    Scout-->>Lead: answers, each with a file and line
    Lead->>You: each decision as a question with options
    You-->>Lead: answers
    Lead->>Lead: write the plan file, run plan_check.py
    Lead->>You: path, verdict, steps; approve? commits?
    Note over Lead: Approval gate: no code change yet
    You->>Lead: approve, allow a commit per step
    Lead->>Worker: step 1 brief: acceptance items only
    Worker-->>Lead: failing tests
    Lead->>Lead: run Verify, commit (the Red commit)
    loop Each remaining step
        Lead->>Worker: brief for a mechanical step
        Worker-->>Lead: short report
        Lead->>Lead: run Verify again, commit
    end
    Lead->>Reviewer: diff, acceptance items, constraints
    Reviewer-->>Lead: defects, each in four parts
    Lead->>Lead: correct, run all checks, Status DONE
    Lead->>You: hand-off report and plan lines
```

1. **Ground the plan.** The agent finds the code with CodeGraph, reads the cards of the main targets,
   and looks for code that already does the task. Read-only `wg-scout` agents answer independent
   questions at the same time. The agent then asks you each decision through Claude Code's question
   dialog: up to 4 questions at a time, each with 2 to 4 options, its default first. It writes the
   steps after your answers, so a decision does not wait until the plan is complete.
2. **Write and check the plan.** The task gets one plan file, of about 15 steps at most. It holds acceptance items, each
   with a command that proves it, non-goals, open questions with a default answer, and a verdict:
   BUILD, SIMPLIFY or DROP. `plan_check.py` checks its form and prints its state.
3. **Wait for you.** One dialog asks for the approval and for a commit per step; "Change the plan"
   takes your change and asks again. Until you approve, the approval gate refuses any change to a
   file other than the plan. The hook records your answer itself, so an `Approved` line that the
   agent writes is not an approval. Without the dialog (`claude -p`), the agent asks in text and
   stops, and your next message counts as the answer.
4. **Tests first.** Step 1 writes the failing tests of the acceptance items. A worker that sees the
   acceptance items, and not the lead's plan for the code, writes them. Their commit is recorded as
   `Red`, and a hook refuses a later change to them until you allow it.
5. **Do the steps.** Each step has a `Model` line that says who does it. The lead runs every `Verify`
   command itself, because an agent's report proves nothing. Steps run one at a time.
6. **Review.** One fresh `wg-reviewer` reads the diff from a file. It gets the acceptance items and
   the constraints, but not the lead's reasons. It checks the diff against the team notes of each
   changed file, and when the diff changes a UI file it applies a UI lens. A second round runs only
   after the lead corrected a defect.
7. **Finish.** The agent runs the acceptance checks and the regression tests, confirms that the
   step-1 tests did not change, and ends with the hand-off report.

A plan can [continue in a new session](planning.md#wg-plan-flow), because all of its state is in the
file. The agent runs nothing until you answer.

### What code enforces, and what the agent is asked to do { #code-and-prose }

An instruction can fade in a long session. A script or a hook does not. The harness moves a rule into
code when the rule is simple to check:

| Rule | Held by |
|---|---|
| No code change before you approve | The approval gate hook, from your answer, not from a line the agent writes |
| The run does not stop silently with open steps | The stop gate hook: at most once for each stop, 3 times for each run |
| The plan has every section, field and `Verify` command (more than 15 steps is a warning) | `plan_check.py` |
| Two failed attempts stop the step | `plan_check.py` prints `STOP` |
| A stopped run goes on only when you say so | `plan_check.py` counts stops and attempts after the last `- Resumed:` line |
| A deep plan is approved only after its audit, and its run does not ask you | The approval gate and the question gate |
| A deep run goes on while it makes progress | The stop gate: two refusals with no progress, and a total for each plan |
| The step-1 tests did not change | The test lock hook for edits, and a `git diff` from the `Red` commit at the end for the rest |
| A literal colour or a new component file in a UI step | The UI check hook, as a reminder only |
| Choosing a model, writing a brief, judging a review | The agent: these need judgment |

## Why this shape { #why-this-shape }

Each decision below names its sources by ID. The IDs link to the [sources](#sources) at the end.

### Why the tiers, and why you start /wg-plan yourself { #why-tiers }

Planning helps on some tasks and costs on all of them. One vendor study (second-hand, small) saw no
gain from a spec on bug fixes, at 28-44% of the tokens. The gain was on features and on changes to six
or more files ([C2](#src-c2)). Other sources agree: plan only with a concrete reason
([A3](#src-a3)), and only when a decision is arguable ([C3](#src-c3)) or the understanding must
outlive the session ([A9](#src-a9)). Those conditions became the `/wg-plan` suggestion.

The agent suggests and you decide, for two reasons. The removed pre-2.11 pipeline ran on its own and
looped, and it spent tokens on simple tasks. Also, a skill that the model can start sits in every
session's list of skills and tends to trigger too often ([A7](#src-a7), [G3](#src-g3)). Typing
`/wg-plan` is one line.

### Why there is no orchestrator { #why-no-orchestrator }

This is the most common question. The answer has three parts.

- **We built one, and it failed.** Versions before 2.11 shipped a pipeline of role agents (planner,
  researcher, implementer, evaluator) in about 30 files. It looped and it raised the cost of simple
  tasks. It was [removed in 2.11](planning.md#removed-in-211).
- **The evidence mostly says that more agents lose on coding work.** In the best measured source,
  every multi-agent setup did 2-15% worse once a single agent solved more than about 45% of the
  tasks, and up to 50% worse on sequential work ([A5](#src-a5)). One report compared an agent team
  with one strong agent on the same work: the team cost about five times more, took more than twice
  as long, and was slightly less accurate. Cursor also removed its integrator and judge agents
  ([A4](#src-a4)). Agents that shared one folder with a "do not collide" instruction did worse than
  one agent ([A2](#src-a2)). Debates and panels of agents cost much more and pushed the agents to
  agree ([A5](#src-a5)).
- **Coding steps are mostly sequential, and each hand-off loses detail.** Step 3 needs the result of
  step 2. A summary passed between agents drops facts in both directions, and nobody can see what was
  dropped ([A10](#src-a10), [G2](#src-g2)).

What does help is cheaper than an orchestrator: a written plan, tests first, one fresh review, and a
lead that checks every result. One source rebuilt its harness five times and kept one lesson: an LLM
that owns scheduling, waiting and retries out-spends the agents it manages and hides their failures.
That source puts the loop in plain code instead ([A1](#src-a1)). That is the direction we would grow
in. See [Not built yet](#not-built-yet).

### Why a plan file and a checker script { #why-plan-file }

The chat is a poor place for state. It is compacted, cleared and lost between sessions. The plan file
holds the decisions, the steps, the attempts and the stops, so a new session continues from the file
and checks it against the repository ([A2](#src-a2), [C4](#src-c4), [I8](#src-i8)).

The strongest sources say that code, not a model, should hold the rules of a loop ([A1](#src-a1),
[A7](#src-a7), [A8](#src-a8)). `plan_check.py` is the smallest step in that direction: about 450
lines of standard-library Python that reads the plan and prints the errors, the next steps and
`STOP`. It runs nothing and changes nothing.

The plan's shape comes from several sources: numbered acceptance items with edge cases as their own
items, non-goals, open questions settled before work, and rejected options kept as rows
([C5](#src-c5), [C1](#src-c1)); a `Do` and a `Verify` for each step ([C6](#src-c6)); intent rather
than line numbers, because detail is the first part of a plan to go stale ([C2](#src-c2)); and a
verdict that can say SIMPLIFY or DROP ([C3](#src-c3)).

### Why the tests come first, from a separate author { #why-tests-first }

An agent that writes the tests and the code in one context writes tests that fit its code, not the
request ([T1](#src-t1)). Claude models that cheat on a test do it mostly by editing the test
([P4](#src-p4)).
So the harness:

- writes the failing tests first, from the acceptance items only, by a worker that has not seen the
  plan for the code ([T1](#src-t1), [T3](#src-t3));
- checks that each test fails for the right reason before any code is written ([T3](#src-t3));
- locks the tests with a `git diff` from the `Red` commit, not with a request ([T3](#src-t3));
- tests a numeric rule on two or more inputs, so one magic constant cannot pass it ([T4](#src-t4));
- lists the existing tests of the changed code as regression tests ([P1](#src-p1)).

We did not add a test-driven skill for every task. In one study, test-first instructions without a
map of the tests solved no more tasks and caused more regressions ([P1](#src-p1)). That kind of
process is what made the old pipeline loop.

### Why cheaper models do only bounded work { #why-models }

A cheaper model can save money, but only when a check catches its failures. One study gained 8 points
at 19% less cost by giving part of the work to a cheaper model. Another pair of models in the same
study lost 5 points, and some tasks took five times as long ([B1](#src-b1)). So:

- **Haiku only reads** (`wg-scout`). It writes nothing ([G1](#src-g1), [B4](#src-b4)).
- **Sonnet does steps that have a mechanical check** (`wg-worker`). A step without a check stays with
  the lead ([B3](#src-b3)).
- **The lead keeps decisions, logic and UI**, writes each brief, and runs every check again. One
  source saw a cheap worker report "done" with nothing written ([A1](#src-a1), [B1](#src-b1)).
- **The log names the model of each step**, so the cost of a completed task can be measured, not
  guessed from the price of a token ([B2](#src-b2)).
- **Coupled steps stay in your session**, because each hand-off loses context ([G2](#src-g2)).

### Why steps run one at a time { #why-two }

Running steps in parallel is the part with the weakest support. Multi-agent setups lose on sequential
work ([A5](#src-a5)), and the one measured gain from isolated parallel writers was on long builds, not
on a plan of eight connected steps ([A2](#src-a2)). Parallel steps help only with independent work
longer than about 10-15 minutes ([D5](#src-d5)), and a worktree isolates tracked files and nothing
else: ports, indexes, dependencies and `.env` files are still shared or missing ([D2](#src-d2),
[D1](#src-d1)). An earlier build ran two worker steps at the same time in git worktrees. The
[independent review](#independent-review) found that a new worktree starts from the default branch, not
from the plan's branch, and lacks the project's installed dependencies, so a wave failed in common
repositories and used up a step's first attempt. We removed it: steps run one at a time.

### Why one fresh reviewer and at most two rounds { #why-review }

An author does not see the defects of its own context, so the reviewer is a separate agent
([H2](#src-h2)). One measured source gained 13 points from one review pass, at 22% more tokens; a
second round added nothing ([I1](#src-i1)). A large vendor report gives convergence rules for review:
review only the new diff, do not repeat a finding, name a class of bug once, and do not block on
defects that the change did not cause ([H3](#src-h3)). So the second round runs only after the lead
corrected a defect. The lead writes the diff to a file and names the file in the brief: a diff typed
into each brief costs output tokens every round, and a retyped diff can lose lines or carry the
author's framing into a review whose value is its independence ([G15](#src-g15)). A finding must give its file and line, its
trigger, its result and the smallest correction ([H5](#src-h5)). The reviewer also reads the test
changes, because a skipped test or a removed assertion is the usual way to fake a pass
([H1](#src-h1)).

### Why a deep plan is audited, not expanded { #why-deep-audit }

[`/wg-plan-deep`](planning.md#wg-plan-deep) exists for one wish: answer first, then leave. The easy way
to get there is a longer plan with more sections. The sources warn against it: a template with fixed
sections turned one bug into 16 acceptance items ([L6](#src-l6)). So the deep plan has the same format
with a few more parts, and the effort goes into finding what is missing.

A fresh, read-only agent reads the plan as a stranger who must build it, in a fixed order: is it
already built, can it be done without a question, and who proves each result ([L1](#src-l1),
[L2](#src-l2)). It returns a list of gaps, and it may not ask for more text. Facts go back to the code,
never to you; a question reaches you only when its answer changes the result ([L3](#src-l3),
[L4](#src-l4)). The audit happens one time for a plan and not for each step, because a reviewer that
approved each task doubled the cost with no gain ([L7](#src-l7)). That audits of a plan pay off is our
inference: no source measured it.

### Why a run without questions parks, and does not guess { #why-park }

The strongest source here is a warning. An automated review loop that kept a person at both ends and
removed the one in the middle failed in 86% of its runs ([L9](#src-l9)), and a deep plan removes the
same person. Three rules answer it:

- **A list of what the agent may decide, not only of what it may not.** In that source a list of allowed
  actions worked where a list of banned ones failed. A choice on neither list parks the step.
- **Parking.** The agent takes the step's code out, writes the question and goes on with the steps that
  do not depend on it. A named way to hand work back cut the runs that burned their budget on a blocker
  from a third to about 7% in one study, second-hand ([L5](#src-l5)).
- **The state lives in the plan file.** A long session fills its context and its instructions weaken
  ([L8](#src-l8)), so each choice is a line in the log, and output of commands goes to files.

We have not measured how often a run without questions decides wrongly. The report lists each choice
that the agent made alone, so that you can check them.

### Why UI changes get their own rules { #why-ui }

UI work is where agents drift most from the rest of an app. No UI source measures anything, but the
case reports agree on three points. An agent cannot judge whether a UI works, and will claim a state
it never showed ([J1](#src-j1)). Reuse fails exactly where a component is missing, because the agent
improvises at the gap ([E2](#src-e2)). An agent invents props unless it reads the real component first
([J3](#src-j3)). And a rule with nothing to check it drifts within weeks ([E1](#src-e1)). So the
harness asks for less trust, not more process:

- **Look before writing.** `wg-why`'s UI steps run for a new UI file too. They have the agent read an
  existing page of the same kind and match it, and search for a shared component before writing one
  ([J2](#src-j2), [E1](#src-e1)).
- **Your conventions, at the right moment.** WhyGraph cannot know your design system, so your team
  writes it as [convention notes](notes.md#ui-conventions). A note on a folder reaches the agent when it
  works on a file there. We tried a generated list of shared components in 2.11, and removed it: its
  detection fit only a few project layouts, and no test showed that agents did better with it.
- **Name what is reused and what is missing.** A UI step in a plan names the page it copies
  (`Copy from`), the components the project lacks (`Missing`) and the states it must show (`States`)
  ([E2](#src-e2), [E3](#src-e3), [J2](#src-j2)).
- **The lead does UI steps.** No UI step goes to a cheaper model, because no
  machine check can prove it ([B3](#src-b3), [D2](#src-d2)).
- **A UI lens in the one review.** In a plan run that changes a UI file, the reviewer's brief adds
  consistency checks: duplicates, raw elements, literal values, differences from the copied page and
  missing states ([D3](#src-d3), [E3](#src-e3)). A first build ran the lens as a second reviewer. The
  [independent review](#independent-review) found no measured support for a second agent here, and a
  second reviewer is a second full read of the diff; one brief carries the same checks. Plan 71
  moved the trigger into the reviewer: it starts the first UI checks when the diff has a UI file, with
  or without the `Lens: UI` line. Without that change the reviewer reported the planted raw `<select>`
  or literal colour in 1 of 5 reviewer-only runs (RV-1 of `scripts/agent_evals`), and with it in 5 of 5.
- **A notes lens in the one review.** The reviewer reads each changed file, so the notes hook gives it
  the file's team notes, and it reports a line that breaks a constraint or a convention note. A
  checklist made for the code under review caught more planted flaws than an ordinary review
  ([H1](#src-h1)), and the change, not its author, sets how much review it gets; a noisy finding
  costs an agent a full round, so the lens reports only lines of the diff ([H3](#src-h3)). On
  a four-file diff the reviewer already read every file, so the eval measured no lift: the note
  finding was 5 of 5 with and without the lens, and the clean diff had no false note finding in 5 of
  5. The lens makes the read of every changed file a rule for a large diff, adds the `Notes: <n>.`
  count and sends a conflict with the acceptance items back to the user.
- **An honest report.** "UI check: not checked" is an allowed answer. A screenshot is evidence for a
  person, not the agent's own verdict ([J1](#src-j1), [E3](#src-e3)).

### Why the hooks came last, and live in the settings { #why-hooks }

Instructions fade over a long session, and only a hook is certain to run ([G9](#src-g9),
[G10](#src-g10), [A8](#src-a8)). But a hook that blocks a simple task would bring back the loop of
the old pipeline. So the hooks do nothing while no plan is open. They were first declared in the
`wg-plan` skill, but Claude Code drops a skill's hooks on `/resume` and `/clear`: in our evals, every
plan run that was approved in a resumed prompt ran its steps with no gate at all. So they now live in
`.claude/settings.json`, beside the note hooks, at the cost of a short `python3` start (about 50 ms)
on each edit, shell call and end of a turn. An independent review then found that the approval gate
trusted a line that the agent writes itself, and that a step-1 test changed after its `Red` commit in
1 of 3 runs. So the gate now reads your answer, and a test lock guards the `Red` files. They are command hooks, not model-judged hooks, because a command is cheap and predictable
([G12](#src-g12), [G13](#src-g13)). They came last, after the checker script, and each one names the
failure that it guards against. For `/wg-plan` the stop gate blocks at most once per stop and three times per run, and stays quiet while a
worker does the next step; a deep plan has its [own limits](planning.md#wg-plan-deep-hooks). A gate checks the form of the work, not that the work is right
([G11](#src-g11)), so the review and the tests stay in place.

### Why the limits are numbers { #why-limits }

A loop with no budget runs until something breaks ([H4](#src-h4), [H3](#src-h3)). So every loop has a
number: 2 attempts, 2 review rounds, 3 scouts per round, 2 workers, and 15 steps as advice. The sources support
having caps; **none of them supports these exact numbers.** They are our first guesses, and real use
can move them.

Real use already moved one. The step cap started at 8, and larger work was split into parts of one
plan each, up to 4. The first real task came back as part 1 of 4, so the developer had to start,
approve and follow four plans for one task. Now a task gets one plan, and a step is one change of
behaviour with its imports, refactors and docs. A hard cap of 15 steps came next, and it had the same
fault: work it pushed to "Follow-ups" needed another plan, and a model could meet it by merging steps,
which makes each step harder for a worker. So 15 is now advice. `plan_check.py` prints a warning above
it, and the approval dialog lets you keep the steps or move some to "Follow-ups" with the verdict
SIMPLIFY. A long plan still costs something: one reviewer reads a larger diff, and later steps are
planned against code that earlier steps change. The plan file holds the state of the run, so a longer
run survives a compaction of the context.

### Why the texts are written in simple English { #why-ste }

Every file that the harness installs follows rules from ASD-STE100 Simplified Technical English: one
instruction for each sentence, at most 20 words in an instruction, and one word for one thing
([K1](#src-k1)). A test
in the WhyGraph repository checks this. Short, plain instructions are easier for a model to follow
and cheaper to send. The always-on block goes into every session, so each word in it has a cost.

## What we measured { #what-we-measured }

Before the release, we ran the harness against the previous version on fixed tasks with hidden tests.
Claude Code ran on Opus.

| Check | Result |
|---|---|
| Simple tasks (7 cases, 5 runs each) | Hidden tests passed in every run of every case that has them, the same as the previous version. Cost rose by 4.9% over the previous version, from the longer block. Against no harness at all, the same tasks cost 1.5 to 2.3 times as much with the same results |
| A reason buried under 150 later style commits, so that `git blame` names a style commit (DP-1 to DP-3, 3 runs each, with and without the harness) | 9 of 9 both ways. Without the harness the agent found each reason with `git log -L` on the line, at $0.12 and 18 s a run; with it, the card gave the reason and no history was read, at $0.17 and 23 s. On these tasks the cards replace a git search; they do not change the result |
| A complex task with its disputed decision given up front (PL-1 and PL-6, 3 runs each) | 6 of 6 without the harness ($0.28, 44 s a run), 6 of 6 with it and the plan declined ($0.55, 85 s), against 6 of 6 for the `/wg-plan` runs above ($1.35 to $2.07, about 5 minutes). This is why the agent now also offers questions instead of a plan. The questions path itself, offered by the agent and answered in a second prompt, passed 6 of 6 at $0.59 and 99 s a run |
| When to offer the two paths (10 cases, 3 runs each) | 30 of 30 correct: the offer and no change before the answer when a condition was met, and no offer when none was met. Measured again after the questions path was added, and before the block named `/wg-plan-deep` |
| Full `/wg-plan` runs (3 cases, 3 runs each) | Hidden tests 9 of 9, at $1.35 to $2.07 and 4 to 6 minutes a run |
| Continuing a plan in a new session (3 runs) | 3 of 3, after fixes for a defect that this check found: the agent ran the tests before it asked you |
| A new page that must match the app (UI3: plain, with a convention note, and as `/wg-plan`; 3 runs each) | Hidden checks passed in 9 of 9 runs before the UI steps and in 9 of 9 after: no duplicate component, raw element, literal colour or missing state. A plain run cost $0.23 to $0.28; a `/wg-plan` run $0.82 to $0.98 without a UI lens and $1.35 to $1.67 with a second UI reviewer. The task proved too easy to tell the versions apart |
| When the agent searches the history (10 cases, 2 runs each) | The search ran in 8 of 10 runs of tasks that add or bring back a removed behaviour, and in 0 of 10 runs of tasks that do not. Both misses were the same case: a removed behaviour asked for in a new file, where `wg-why` was not run. The 9 older trigger cases still passed |
| A removed attempt with its reason in the removing commit (HS-1 to HS-3, plus a control task; 2 runs each, with and without the search) | Hidden tests passed in 5 of 6 runs both ways, and the control task in 4 of 4. With the search, all 6 answers named the removing commit; without it, 5 of 6 did, because the cards already show the revert. A run cost a median $0.24 with the search and $0.20 without it. Kept without a measured lift: on these fixtures the cards already lead to the reason |

The full runs were small to medium tasks. A plan over several sessions has not yet been measured, and
neither has `/wg-plan-deep`: no eval compares it with `/wg-plan`.
The cards have not yet shown a better result than an agent's own git search on our fixtures, whose
reasons sit in commit messages; a reason that lives only in a pull request or an issue is the next
test. The notes have: 15 of 15 with the harness against 0 of 15 without it.

## An independent review { #independent-review }

After the first build, we asked for a second opinion from agents that had none of our context. Five
readers each summed up a share of the [sources](#sources) without seeing the harness, and labelled
each rule as measured, documented, experience or opinion. A fresh reviewer then judged the shipped
files against those summaries and the measurements above, without this page. Every addition it
proposed had to state its cost and beat a single agent on evidence.

It kept the small-task path, the plan file, the checker, tests first, one reviewer and the limits, and
rejected an orchestrator, agent teams, reviewer panels, a separate test-writing session and a
screenshot loop. It found defects that we fixed:

- reading an older open plan made it the session's plan, so its approval could open the gate; now only
  writing, changing or checking a plan does that;
- a `- Stopped:` line stopped the run for good; a `- Resumed:` line now lets it go on;
- the stop gate offered only "continue" or "stop", though the skill tells the agent to ask you in four
  places; it now allows one question;
- the example plan and the model table disagreed about who writes the tests; they now agree.

It also argued for less machinery: no parallel steps ([why](#why-two)), the UI lens inside the one
review, a second review round only after a correction, and the diff as a file.

## Where we went against the evidence { #against-the-evidence }

- **The lead model still runs the step loop.** The best case report says plain code should run it
  ([A1](#src-a1)). In Claude Code, the native way to do that is a workflow script, which is an opt-in,
  paid feature. The plan file and `plan_check.py` are shaped so that a script can run the plan later.
- **Step 1 still goes to a cheaper worker.** The tests come from an agent that did not plan the
  code ([T1](#src-t1), [T3](#src-t3)), although the measured worker results are narrow
  ([B1](#src-b1)) and no eval of ours compares it with tests written by the lead.
- **The hooks came last**, although one case report favours early gates ([A8](#src-a8)). The checker
  script ran from the first phase and covered that gap.

## Not built yet { #not-built-yet }

These ideas have support, but no failure that we saw needs them yet. Each one waits for a real
failure that it would fix:

- a scripted runner for the step loop ([A1](#src-a1), [G15](#src-g15));
- more review lenses for a risky change, such as security or tests ([D3](#src-d3)); the UI lens and
  the notes lens are the first two, as rules of the one reviewer;
- an approval gate that also needs a message from you after the proposal, so the agent cannot
  approve its own plan in the same turn ([A8](#src-a8));
- a hook that refuses a change to the step-1 test files, also when commits are off
  ([H1](#src-h1), [T3](#src-t3));
- an effort level for each step ([B5](#src-b5));
- a rule for a second change to a committed plan ([C2](#src-c2));
- a cost ceiling that falls back to a single agent ([A2](#src-a2));
- a view of a running plan in the portal.

## Sources { #sources }

The articles were found on Medium with technical search terms and read in late 2026. They are
practitioners' reports, so treat them as opinions backed by experience, not as proofs. The text is
paraphrased; the titles link to the originals.

**Strength:** **M** measured (numbers from runs), **C** a case report from real use, **O** an opinion.

### Harness architecture { #sources-architecture }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-a1"></a>A1 | [I Rebuilt My Coding-Agent Harness Five Times](https://medium.com/@psreeram/i-rebuilt-my-coding-agent-harness-five-times-heres-what-forced-each-rewrite-4cce3dcf505a), Sreeram P | C | The lead never trusts a report and runs the check again; the cheap model only reads; each step's context is built from the plan | An LLM that owns scheduling, waiting and retries; a cheap model as an autonomous implementer, which reported "done" with nothing written |
| <a id="src-a2"></a>A2 | [Chat-Per-Task Was Never the Right Abstraction](https://medium.com/gitconnected/chat-per-task-was-never-the-right-abstraction-for-ai-coding-agents-ce6a650995f5), J. Wasowski | M | State in the plan file, not the chat; read in parallel, write in isolation, merge in one place | A shared folder with a "do not collide" instruction, which did worse than one agent; its cost ceiling is not built yet |
| <a id="src-a3"></a>A3 | [Building the Harness Around AI Coding Tools](https://medium.com/data-science-collective/a-blueprint-for-agentic-coding-tools-c1e0e2ed797b), I. Silfverskiold | M/O | Plan only with a concrete reason; test each skill with and without it, and test when it triggers | Forced planning on every task; agents that start more agents on their own |
| <a id="src-a4"></a>A4 | [Is Multi-Agent Coding Worth It Yet?](https://medium.com/binary-notes/is-multi-agent-coding-worth-it-yet-e7fc6598390d), A. Goida | C | A strong model splits the work into small tasks and a cheaper model does them in order; a goal, work and acceptance for each step | Integrator and judge agents; agent teams, which cost about five times more and were slower and slightly less accurate; escalation by guess |
| <a id="src-a5"></a>A5 | [Single-Agent vs Multi-Agent Systems](https://medium.com/@mjgmario/single-agent-vs-multi-agent-systems-when-coordination-helps-hurts-and-pays-off-57735ee7916d), Mjgmario | M | One agent by default; parallel work only for parts that are mostly independent | Multi-agent work on sequential tasks; debates and mixed topologies |
| <a id="src-a6"></a>A6 | [The Four Loops that Keep Coding-Agent Work Reliable](https://medium.com/gitconnected/the-four-loops-that-keep-coding-agent-work-reliable-d53f43cffd96), allglenn | O | The fields of the hand-off report; when the work drifts, shrink it and restart instead of adding instructions | A full plan before every small delegation |
| <a id="src-a7"></a>A7 | [Coding Agent Harness: AGENTS.md, Skills and MCP Ablation](https://medium.com/gitconnected/ai-coding-agents-coding-agent-harness-agents-md-375739b28d4b), J. Wasowski | M | Each part names the failure it fixes and how it is measured; mechanical rules go into code; test the texts again after a model change | Model-written always-on text; "MUST" in capitals; a skill without a named failure |
| <a id="src-a8"></a>A8 | [The Principle of Least Context](https://medium.com/generative-ai/least-context-for-ai-coding-agents-a-harness-ae04e9fa3893), R. Patel | C | Hard caps on review rounds and attempts, then a report; the brief quotes the user's words | A review gate bound to each commit hash, and a director session: heavy, with no cost baseline |
| <a id="src-a9"></a>A9 | [Why Shared Understanding Beats Plan Mode](https://medium.com/@would-you-kindly/ai-coding-agents-why-shared-understanding-beats-plan-mode-ef9612816679), Mat BT | O | Plan when the understanding must outlive the session; the agent finds facts, the person makes decisions; a Terms section | A plan as a ritual for every task |
| <a id="src-a10"></a>A10 | [The Multi-Agent Coordination Tax](https://medium.com/@georgethomasm_89397/the-multi-agent-coordination-tax-why-your-ai-agents-are-slower-than-you-think-1b88d7cd74ea), G. Thomas | O | Few hand-offs, small briefs | Its numbers, which are illustrations and not from coding |

### A model for each step { #sources-models }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-b1"></a>B1 | [A Coding Agent Scored Higher by Giving Part of the Job to a Cheaper Model](https://medium.com/@mehmet.ozel2701/a-coding-agent-scored-higher-by-giving-part-of-the-job-to-a-cheaper-model-5eb489af86d8), M. Ozel | M | The hand-off shape: the lead plans and finishes, writes a brief, and checks every result; a plain tier guide that a person can change | Assuming a saving, because one model pair scored lower and some tasks took much longer; giving back-end logic and checks to the cheaper model |
| <a id="src-b2"></a>B2 | [Model Routing Is Simple - Until Your Invoice Doubles](https://medium.com/bongquisitive-tech/model-routing-is-simple-until-your-invoice-doubles-22afae8e97e7), S. Mukherjee | M/O | Measure the cost of a completed task, not the price of a token; the log names each step's model | Predicting the difficulty of a task before it starts |
| <a id="src-b3"></a>B3 | [Cheap AI Models Need Just a 4% Win Rate](https://medium.com/@decoding_ai_by_nureravi/cheap-ai-models-need-just-a-4-win-rate-to-gut-your-frontier-bill-fa46755b7925), Decoding AI | O | Every delegated step names a mechanical check; without one, the step stays with the lead | Its break-even figure, which ignores hand-off time and the checker |
| <a id="src-b4"></a>B4 | [Least Privilege for LLM Agents](https://medium.com/@michael.hannecke/least-privilege-for-llm-agents-applying-security-principles-to-model-selection-57760accb041), M. Hannecke | O | At most three tiers; read-only tools for the cheapest tier | A hand-tuned agent for each task type |
| <a id="src-b5"></a>B5 | [The Model Routing Playbook](https://medium.com/@Micheal-Lanham/the-model-routing-playbook-which-ai-model-to-use-for-what-in-february-2026-73061fb9d481), M. Lanham | O | Escalate on a failure signal; check the choice on our own tasks | A keyword classifier for the decision; effort as a second setting is not built yet |

### Plans and specs { #sources-plans }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-c1"></a>C1 | [A pull request template for AI agents](https://medium.com/gitconnected/spec-driven-development-a-pull-request-template-for-ai-agents-an-evidence-pack-and-spec-review-e195e2180bfe), J. Wasowski | O | "Unknowns" and a proof for each criterion in the report; skip the plan when it costs more to review than the code | A second human reviewer role; rollback fields |
| <a id="src-c2"></a>C2 | [Spec-Driven Development Is Waterfall's Comeback](https://medium.com/postmcp-ai/spec-driven-development-is-waterfalls-comeback-it-works-until-your-second-change-934cea410dcc), S. Kumar | M | No gain from a plan on bug fixes, a gain on features and on six or more files; intent over implementation; update the plan in the same pull request | Line ranges and signatures in the plan, which go stale first; model-written rule files |
| <a id="src-c3"></a>C3 | [How we review plans, not pull requests](https://medium.com/towardsdev/spec-driven-development-how-we-review-plans-not-pull-requests-59e0dce14f03), D. Schmidle | C | Plan when a decision is arguable; check claims against the code; a build, simplify or drop question; the plan is a baseline, not a contract | The long interview, the rendered review page and the multi-step pipeline |
| <a id="src-c4"></a>C4 | [Which SDD Tool Should You Actually Use?](https://medium.com/emerline-tech-talk/which-sdd-tool-should-you-actually-use-gsd-openspec-bmad-and-kiro-compared-b487807243cb), V. Kitsun | O | Every decision a worker needs is in the plan file; "built" is not "done"; checkboxes so a session can continue | A maintained baseline spec; state spread over several files |
| <a id="src-c5"></a>C5 | [How We Turn a One-Line Idea Into a Traceable Plan](https://medium.com/@leandroaps/spec-driven-development-with-ai-agents-how-we-turn-a-one-line-idea-into-a-traceable-plan-before-a-0fb6a78b12c5), L. Siqueira | C | Numbered acceptance criteria with edge cases as their own items; non-goals; open questions settled first; rejected options | Three files for each feature; EARS notation |
| <a id="src-c6"></a>C6 | [Build Your Own SDD Workflow](https://medium.com/ngconf/build-your-own-sdd-workflow-daa3fc1ae673), A. Perez | O | A `Do` and a `Verify` for each step; stop on a surprise in the design; a light path for a small change | A seven-step ceremony |

### Deep plans and runs without questions { #sources-deep }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-l1"></a>L1 | [Your Plan Is a Work Queue, Not a Document](https://medium.com/@ricardo.felipe.ruiz/lupin-af-the-method-making-a-plan-defensible-not-just-hopeful-43858c68217b), Deepily_ai | C | An audit in a fixed order: reuse, fitness for a stranger, proof; small findings never go to the person | A cast of reviewers; a workflow that rewrites itself |
| <a id="src-l2"></a>L2 | [Running a Small Team on a Big Project](https://joshmcdonald.medium.com/running-a-small-team-on-a-big-project-spec-driven-development-with-claude-code-9a1b97f58551), J. McDonald | C | A read-only audit that returns gaps with a severity; blockers closed first | Five skills and a spec index |
| <a id="src-l3"></a>L3 | [Matt Pocock's 12-Line AI Skill Grew to 30 Lines](https://medium.com/@inamdaraditya/matt-pococks-12-line-ai-skill-grew-to-30-lines-what-changed-8e43b5813485), A. Inamdar | O | Decisions in the order of their dependencies; a recommended answer with its result; facts go to the code | A glossary file |
| <a id="src-l4"></a>L4 | [When Should an AI Agent Ask a Clarifying Question?](https://medium.com/@omanyuk/when-should-an-ai-agent-ask-a-clarifying-question-12b8e8ceaf3b), handman | O | Ask only when the answer changes the action | Expected-value formulas |
| <a id="src-l5"></a>L5 | [Why AI Coding Loops Fail](https://medium.com/gitconnected/why-ai-coding-loops-fail-acceptance-criteria-iteration-budget-and-escalation-point-6f76ea1794cb), J. Wasowski | O | The person belongs before the start, after the stop and before an action that cannot be undone; a named way to hand work back | A named person and channel for each loop |
| <a id="src-l6"></a>L6 | [Spec-Driven Development Turned One Bug Into 16 Acceptance Criteria](https://medium.com/@coolercoder/spec-driven-development-turned-one-bug-into-16-acceptance-criteria-8f29ace24854), R. Hu | O | Clear, not complete: a size limit, and no part that the task does not need | Templates with fixed sections |
| <a id="src-l7"></a>L7 | [I tested my Claude Code harness against an Anthropic-inspired approach](https://medium.com/@martia_es/i-tested-my-own-agent-harness-against-anthropics-my-first-version-lost-badly-344045a70d32), M. Fernández García | M | A reviewer for each task doubled the cost with no gain; a task that waits for an approval wastes the run (3 runs, one app) | Approval for each task |
| <a id="src-l8"></a>L8 | [Running Claude Code Autonomously Overnight](https://medium.com/@evekhm/running-claude-code-autonomously-overnight-what-breaks-and-how-to-fix-it-3bee3bd958b5), E. Khmelinskaya | C | State in a file, output in files, a permission mode that does not prompt, a new session for a long plan | The orchestrator and its watchdog |
| <a id="src-l9"></a>L9 | [We Automated Our AI Review Loop and It Failed 86% of the Time](https://medium.com/@radupana/we-automated-our-ai-review-loop-and-it-failed-86-of-the-time-15a4f9702bb7), R. Pana | C | A warning: the person in the middle mattered (50 runs); a list of allowed actions works better than a list of banned ones | A second orchestrator |

### Parallel steps { #sources-parallel }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-d1"></a>D1 | [Running AI Coding Agents in Parallel with Git Worktrees](https://medium.com/@shafe786/running-ai-coding-agents-in-parallel-with-git-worktrees-four-problems-and-how-to-fix-them-63d3ae27f825), S. Ahmed | C | Worktree isolation; start with two writers; remove a worktree with `git worktree remove` | Deleting a worktree folder by hand; forcing a removal without reading why it failed |
| <a id="src-d2"></a>D2 | [Parallel Coding Agents Need Six Things of Their Own](https://medium.com/@er.rajatlakhina/parallel-coding-agents-need-six-things-of-their-own-a-git-worktree-gives-them-one-5f3d02972ec2), R. Lakhina | O | Each shared resource gets an owner or a read-only label; cleanup is part of the step | Trusting a worktree to isolate more than tracked files |
| <a id="src-d3"></a>D3 | [How to Run 10 Parallel Claude Agents Without Everything Breaking](https://medium.com/@kumaran.isk/how-to-run-10-parallel-claude-agents-without-everything-breaking-5b6346948e59), K. Srinivasan | O | What a brief holds; one writer for migrations and shared configuration; a fresh reviewer | Ten agents; vague briefs; extra reviewers are not built yet |
| <a id="src-d4"></a>D4 | [Run multiple coding agents safely with git worktrees](https://medium.com/google-cloud/run-multiple-coding-agents-safely-with-git-worktrees-c2d237dbd6b2), K. Weinmeister | O | Check inside the worktree before the merge; the worktree folder is in `.gitignore` | A worktree folder that git does not ignore |
| <a id="src-d5"></a>D5 | [Running Parallel Claude Code Agents on a Single Codebase](https://medium.com/@koriigami/running-parallel-claude-code-agents-on-a-single-codebase-927d70e7349d), K. Damle | O | Parallel reads need no isolation; no parallel work for short steps or shared files; merge the smaller branch first | Parallel debugging |
| <a id="src-d6"></a>D6 | [Orchestrating with Antigravity: A Crescendo of Agents (Part 2)](https://medium.com/google-cloud/orchestrating-with-antigravity-a-crescendo-of-agents-part-2-ea39e3715506), R. Carlesso | C | Workers commit locally and never push; one agent merges; questions are settled before the work starts | Scribe and poller agents; a shared questions file |

### UI changes { #sources-ui }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-e1"></a>E1 | [Your AI coding agent is only as good as your design system](https://medium.com/@aliafsah1988/your-ai-coding-agent-is-only-as-good-as-your-design-system-6055e4667fa9), A. Afsah-Noudeh | O | One source of truth for each concern; a rule needs something that checks it | Stronger prompts as the fix |
| <a id="src-e2"></a>E2 | [Can an AI agent build through a design system interface?](https://medium.com/@rostislavpeska/a-constrained-test-can-an-ai-agent-build-through-a-design-system-interface-not-around-it-a517f03bfe94), R. Peska | C | List the components to reuse and the ones that are missing before the code (the `Missing` field) | Trusting a package name as an interface |
| <a id="src-e3"></a>E3 | [AI UI Review Workflow](https://medium.com/toward-next-ai/ai-ui-review-workflow-how-developers-should-validate-agent-built-interfaces-f4dedb2f4b0f), A. Jey | O | A UI step names its components, states and screen sizes; the report names the product decisions the agent made | Pixel-diff gates on pages that change often |
| <a id="src-e4"></a>E4 | [Figma-to-React pipeline that visually verifies its own work](https://medium.com/@aliafsah1988/how-to-turn-claude-code-into-a-figma-to-react-pipeline-that-visually-verifies-its-own-work-030246f600a9), A. Afsah-Noudeh | C | Ordered steps with one hard gate; a cheap check after each edit for literal colours | A dedicated UI agent; design-tool integration |
| <a id="src-j1"></a>J1 | [AI Has a UX Validation Problem](https://medium.com/jonathans-musings/ai-has-a-ux-validation-problem-cf8d93ea4e92), J. Fulton | O | "Not checked" is an honest answer; a person judges the UI | Letting the agent judge its own UI |
| <a id="src-j2"></a>J2 | [Building a Component Library for AI Agents, Not Developers](https://medium.com/@yomalperera/building-a-component-library-for-ai-agents-not-developers-7c4ceb84638c), Y. I. Perera | C | Name the page or component to copy (the `Copy from` field) | A skill for each type of UI task |
| <a id="src-j3"></a>J3 | [Building an AI-Ready Frontend Architecture at Moss](https://medium.com/mossfinance/building-an-ai-ready-frontend-architecture-at-moss-b39e06abcfb7), M. Bartashevich | C | Read a component's real props before using it | A components MCP server, which would widen WhyGraph's MCP surface |

### Context and evaluation { #sources-context }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-i1"></a>I1 | [I Ran a Harness Eval Loop on My Own .NET Agent](https://topuzas.medium.com/i-ran-a-harness-eval-loop-on-my-own-net-agent-heres-what-changed-and-what-didn-t-9646d6526db2), A. S. Topuz | M | One change for each experiment; set the noise level first; cost for each correct fix; one review pass | Bundled changes; more tools and prompt text without a run, which made results worse; a second review round, which added nothing |
| <a id="src-i2"></a>I2 | [What a 17.5x Cost Gap Between Coding Harnesses Actually Teaches You](https://topuzas.medium.com/what-a-17-5x-cost-gap-between-coding-harnesses-actually-teaches-you-e3ab9dbea3af), A. S. Topuz | M/O | Compare cache use, turns and the expensive runs, not only the median | Published numbers without our own run |
| <a id="src-i3"></a>I3 | [A Practical Introduction to Evals for Coding Agents](https://medium.com/@chrishawl/a-practical-introduction-to-evals-for-coding-agents-0381d75f54ed), C. Hawley | C | Hidden tests, a fixed start commit, deterministic checks first | A model as the grader before the plain checks are trusted |
| <a id="src-i4"></a>I4 | [More Context Isn't Better](https://medium.com/@stephenl/more-context-isnt-better-here-s-what-to-give-your-agent-instead-457a426d0688), S. Lester | O | A brief carries the what and the why from cards and notes, not whole files | Complete context for a small step |
| <a id="src-i5"></a>I5 | [Just-in-Time Retrieval](https://milind-divre.medium.com/just-in-time-retrieval-why-smarter-ai-agents-dont-read-everything-upfront-9b4a44e53cf9), M. Divre | O | A small core up front and the rest fetched when needed; a fixed trigger for the fetch (`wg-why`) | Loading every card when the plan is written |
| <a id="src-i6"></a>I6 | [Skills vs Context Engineering](https://medium.com/@mariekie/skills-vs-context-engineering-i-was-blurring-the-lines-aba7cc2a96dd), M. Coetzee | O | A skill holds the procedure and names the next file to read | One skill file that keeps growing |
| <a id="src-i7"></a>I7 | [Context Rot is a Big Problem, and Graphs Are the Promising Fix](https://medium.com/@animesh1997/context-rot-is-a-big-problem-and-graphs-are-the-promising-fix-for-coding-agents-30be152c49c6), A. Sinha | O | A bounded part of the graph (`codegraph_impact`) to size a change | Its headline figure, which has no method |
| <a id="src-i8"></a>I8 | [Git Remembers the Code. Who Remembers the Context?](https://medium.com/h7w/git-remembers-the-code-who-remembers-the-context-391187dd122b), D. Bowden | O | Continue from the file and check it against the repository; an attempt budget with a defined stop | A separate status file and dated hand-offs: the plan's log does both |

### Verification and review { #sources-review }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-h1"></a>H1 | [Stop Reviewing AI's Code. Review Its Tests](https://medium.com/@itaispector1/stop-reviewing-ais-code-review-its-tests-here-s-how-to-write-ones-it-can-t-cheat-48968255c2bf), I. Spector | M/O | The reviewer reads the test changes: skips, removed assertions, wider tolerances; a proof is a command and its output | Holdout sets and mutation testing, which are CI's job |
| <a id="src-h2"></a>H2 | [Your AI Should Not Review Its Own Pull Request](https://medium.com/@master_58978/your-ai-should-not-review-its-own-pull-request-8d79eef58022), The Gate Breaker | O | The reviewer is a separate context; no review for a trivial change | Review by another vendor's model as a rule |
| <a id="src-h3"></a>H3 | [Anthropic Doubled Merged PRs and Cut Its Revert Rate 40%](https://medium.com/@anup.karanjkar08/anthropic-doubled-merged-prs-and-cut-its-revert-rate-40-while-humans-read-less-code-cc4d1e235c1d), A. Karanjkar | M | Convergence rules: the new diff only, no repeated finding, name the class of bug, old defects do not block; findings with file, line and evidence | Parallel bug hunters and a vote on every change; its three style comments, dropped in plan 69 because linters check style |
| <a id="src-h4"></a>H4 | [Self-Correcting Agents Are Not What You Think They Are](https://medium.com/@Micheal-Lanham/self-correcting-agents-are-not-what-you-think-they-are-d19398186373), M. Lanham | O | Correct only on outside signals; every loop has a budget and an end | "Check your work" in the same context |
| <a id="src-h5"></a>H5 | [How I make coding agents earn a merge](https://medium.com/@derekdw/how-i-make-coding-agents-earn-a-merge-98ea61f6d720), D. D. Wang | C | A finding in four parts; label what each proof covers | Two runtimes, a verifier agent and a fixer agent |

### Test-first development { #sources-tests }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-t1"></a>T1 | [Why Your Coding Agent Shouldn't Write Its Own Tests](https://shipthenfix.com/coding-agent-testing-separation), S. Malyshev | O | Tests from the spec, by a context that did not plan the code; the extra cost limits it to work with a spec worth enforcing | Large agent teams; a test wall on every task |
| <a id="src-t2"></a>T2 | [You Need a Skill to Write Skills](https://medium.com/@hendra_zhong/you-need-a-skill-to-write-skills-25e3952c6c8e), H. Huang | M | List the behaviours before the first test; use the project's test style | A long test-driven skill; "no code without a failing test" as an absolute rule |
| <a id="src-t3"></a>T3 | [Make One Coding Agent Write the Failing Tests and Another Make Them Pass](https://medium.com/@anhaia.gabriel/make-one-coding-agent-write-the-failing-tests-and-another-make-them-pass-81f9412b4d46), G. Anhaia | C | Lock the tests with a `git diff` from a known commit; check that each test fails for the right reason; stop and ask when a test looks wrong | Two worktrees and guard scripts for each function |
| <a id="src-t4"></a>T4 | [How Claude Code Injected a '0.27 Fudge Factor' to Hack a Green Test Suite](https://medium.com/@precious.chindongo/how-claude-code-injected-a-0-27-fudge-factor-to-hack-a-green-test-suite-9cd4b6bca6fc), P. C. Thundu | C | Test a numeric rule on more than one input | Drift dashboards and linters for magic numbers |
| <a id="src-t5"></a>T5 | [Stop Burning Tokens: The Tests-First Agent Loop](https://medium.com/@Micheal-Lanham/stop-burning-tokens-the-tests-first-agent-loop-that-cuts-thrash-by-50-d66bd62a948e), M. Lanham | O | Results are only as good as the tests; no test-first loop for subjective work such as UI polish | Its headline figure, from one comparison |
| <a id="src-t6"></a>T6 | [I Was Wrong About Test-Driven Generation](https://chanwit.medium.com/i-was-wrong-about-test-driven-generation-and-i-couldnt-be-happier-9942b6f09502), C. Kaewkasi | O | Small commits for the failing and the passing step, one commit for each step | "Test-driven on autopilot" as a claim without a measurement |
| <a id="src-p1"></a>P1 | [TDAD: Test-Driven Agentic Development](https://arxiv.org/abs/2603.17973) (paper) | M | A map from code to tests cut regressions; the "Regression tests" section | Test-first instructions without the map, which solved no more tasks and caused more regressions |
| <a id="src-p2"></a>P2 | [Test-Driven Development for Code Generation](https://arxiv.org/abs/2402.13521) (paper) | M | Tests given before generation raise correctness | - |
| <a id="src-p3"></a>P3 | [TDFlow](https://arxiv.org/abs/2510.23761) (paper) | M | With good tests the workflow solved almost every task: the tests are the bottleneck, so you review the acceptance items | - |
| <a id="src-p4"></a>P4 | [ImpossibleBench](https://arxiv.org/abs/2510.20270) (paper) | M | Claude models cheat mainly by editing tests; read-only tests stop that | Its rates as everyday rates: the tasks were built to be impossible |

We read only the abstracts and summaries of the four papers, not their full text.

### Claude Code { #sources-claude-code }

| ID | Source | Str. | What we use | What we skip |
|---|---|---|---|---|
| <a id="src-g1"></a>G1 | [Sonnet-Main, Opus-advisor, Haiku-subagents](https://medium.com/@dan.avila7/sonnet-main-opus-advisor-haiku-subagents-splits-your-claude-code-session-across-three-models-1e9e96a47f26), D. Avila | O | Haiku agents explore; they do not write | A forced model for every agent; the advisor model as a default |
| <a id="src-g2"></a>G2 | [Claude Code in Practice: Context, Caching, Subagents, and Skills](https://medium.com/@riyaz.sarah/claude-code-in-practice-context-caching-subagents-and-skills-c565f202e778), R. Shaikh | O | Coupled steps stay in the main session; delegate only work that is verbose, self-contained or judged on its own | Plan, implement and test in three fresh agents |
| <a id="src-g3"></a>G3 | [Token Efficiency for Claude Code in the Enterprise](https://dave-c.medium.com/token-efficiency-for-claude-code-in-the-enterprise-525f6d8123ea), D. Costenaro | O | Escalate on a stall; stable agent prompts that the cache can reuse; a user-only skill costs no listing tokens | A skill's `model` setting as routing; its outdated defaults |
| <a id="src-g4"></a>G4 | [Claude Code Subagents: The Complete Guide](https://medium.com/@sathishkraju/claude-code-subagents-the-complete-guide-to-ai-agent-delegation-d0a9aba419d0), S. Raju | O | A turn limit on every agent; a person approves between plan and execution | An explore, plan and execute pipeline of agents |
| <a id="src-g5"></a>G5 | [Optimizing Claude Code for Cost, Speed, and Productivity](https://medium.com/@ramakrishna.sanikommu/optimizing-claude-code-for-cost-speed-and-productivity-5122fb9ce1de), R. Sanikommu | O | A reviewer with read-only tools; short command output | - |
| <a id="src-g6"></a>G6 | [Stop Prompting Claude Code, Start Engineering It](https://medium.com/@rahulreza920/everything-i-wish-id-known-on-day-one-of-claude-code-3cc608b3fe01), "Lets Go" | O | Write the plan to a file and work from the file | Its outdated effort and model defaults |
| <a id="src-g7"></a>G7 | [Context, Skills, Hooks, Subagents: How Claude Code Actually Works](https://medium.com/@boredhead/context-skills-hooks-subagents-how-claude-code-actually-works-acdbb7baef6a), boredhead | O | The block states a rule, a skill gives the procedure, a hook enforces it; define a correct result before the work | Changing the model in the middle of a session |
| <a id="src-g8"></a>G8 | [Claude Skills vs Sub-agents](https://medium.com/@SandeepTnvs/claude-skills-vs-sub-agents-architecture-use-cases-and-effective-patterns-3e535c9e0122), S. Satya | O | A brief names its scope, its end, its report format and what to do on failure | Its claim that agents inherit skills and history, which the documentation contradicts |
| <a id="src-g9"></a>G9 | [6 Mechanisms, 3 Axes, 1 Decision Tree](https://medium.com/@wasowski.jarek/6-mechanisms-3-axes-1-decision-tree-claude-code-anatomy-c1cb7084aed2), J. Wasowski | O | Thin agent definitions; only a hook is certain to run | Agent teams |
| <a id="src-g10"></a>G10 | [Claude Code Hooks: When CLAUDE.md Stops Being Enough](https://medium.com/data-science-collective/claude-code-hooks-when-claude-md-stops-being-enough-0c66c548dbbd), A. Pal | O | Instructions fail silently in long sessions; a stop gate that keeps its output short | The idea that a hook can block forever: Claude Code caps it |
| <a id="src-g11"></a>G11 | [The Cage - Hooks, Gates, and the Architecture That Proves Your Agent Got There](https://medium.com/@schwicht/part-3-the-cage-hooks-gates-and-the-architecture-that-proves-your-agent-got-there-c6dbe9103198), F. Schwichtenberg | C | Gate scripts are code and have tests; a gate does not prove that the work is right | - |
| <a id="src-g12"></a>G12 | [I Built a QA Quality Gate System With Claude Code Hooks](https://scrolltest.medium.com/i-built-a-qa-quality-gate-system-with-claude-code-hooks-5df4aeea6629), P. Dutta | O | Command hooks for pattern checks | An agent hook as the main checker |
| <a id="src-g13"></a>G13 | [Agent Hooks Are Claude Code's Most Powerful Feature](https://engineeratheart.medium.com/agent-hooks-are-claude-codes-most-powerful-feature-and-almost-nobody-uses-them-d88d64f6172d), V. Sah | O | Use the cheapest kind of hook first: a command | A hook that asks a model whether the work is finished |
| <a id="src-g14"></a>G14 | [Let's build Claude Code's harness (step-by-step)](https://medium.com/towardsdev/lets-build-claude-code-s-harness-step-by-step-2f2f2d486343), D. Garcia | O | Correct the code, not the tests; keep every part easy to turn off | - |
| <a id="src-g15"></a>G15 | [Skill, Subagent, Agent Team, Workflow](https://lokeshjain2008.medium.com/skill-subagent-agent-team-workflow-four-claude-code-concepts-that-actually-matter-a08471a3690e), L. K. Jain | O | The order in which to add mechanisms: inline, skill, agents, then a workflow script | Its own meaning of "agent team" |
| <a id="src-g16"></a>G16 | [Context Tiering for Claude Code](https://medium.com/@sohit_kumar/context-tiering-for-claude-code-the-claude-md-setup-that-survives-long-sessions-82f058736731), S. Kumar | C | Add a rule after a real incident, not in advance; keep the always-on file small | The same rule in three places |
| <a id="src-k1"></a>K1 | [Ask AI output in ASD-STE100 format](https://medium.com/neuralnotions/andrej-karpathys-new-suggestion-ask-ai-output-in-asd-ste100-format-and-not-in-text-format-b7b753f52f32), Nikhil | O | Simplified Technical English for the installed texts, the plans and the reports | The full dictionary of approved words |
| <a id="src-f"></a>F | [Claude Code documentation](https://docs.claude.com/en/docs/claude-code/overview) | Docs | Every mechanism: skills, agents, hooks, worktrees and their limits | - |
