# Shadow

**An adversarial AI repository maintainer for OSS projects, on AWS Bedrock.**

You maintain a public repo. PRs land faster than you can read them. Issues pile up. Existing AI bots make it worse — they post every plausible finding from one LLM pass and you learn to scroll past them.

Shadow runs a **second agent that has to disprove the first** before anything reaches your repo. One review per PR, not a thread of false positives.

- ✅ Reviews PRs with inline comments + a refutation trail you can audit
- ✅ Triages new issues (responds, escalates, or closes)
- ✅ Replies to follow-up comments on issues until you tell it to stop
- ✅ Optional Slack ping on every escalation
- ✅ Runs in **your** AWS account — no third-party SaaS, no data leaving your perimeter
- ✅ Mean ~$0.61/PR across 9 OSS PRs in 3 languages ([bench](bench/RESULTS.md))

Apache 2.0. Five lines of YAML to install. No fork required.

---

## What Shadow does for your repo

Shadow has four surfaces. Pick the ones you want — they're independent.

### 1. PR review

When a PR is opened or pushed, Shadow reads the diff, investigates with `read_file` / `grep_codebase` / `find_callers` / `find_tests_for`, and posts inline comments on findings that survive a second agent's disprove pass.

Each comment carries a collapsed `<details>` block — the **Refutation Trail** — showing the Investigator's hypothesis and the Critic's failed counter-argument. You can read why each finding survived without leaving the PR.

Inline comments cover the full line range a finding is about. With the bundled prompts, findings that describe the same defect post as one comment that keeps each finding's text. With a text-protocol prompt, overlapping findings on the same lines are merged into the most severe one.

If the Critic checks and overturns every finding, the bot still posts a single `<!-- {bot.name}:clean -->`-marked confirmation so you can see the review ran. (Default `<!-- shadow:clean -->`; renamed if you set `bot.name` in `.shadow.yml`.) A review that skipped files or left possible issues unverified (no verdict, a verdict given because the budget ran out, or a finding the parser could not read or the Investigator never recorded) posts only its verified findings, or nothing, and never carries the marker; the counts go to the run's job summary.

### 2. Issue triage

When an issue is opened or reopened, Shadow classifies it into one of three actions:

- **RESPOND** — Shadow can answer from the codebase itself. Posts a comment citing specific files/lines, then escalates if the user pushes back.
- **ESCALATE** — Adds a configurable label (default `needs-human`) and pings Slack if configured. The bot doesn't engage further until you do. On a PR, an escalation caused by an internal failure adds no comment.
- **CLOSE** — Spam, duplicate, or out-of-scope. Default is conservative — when in doubt, ESCALATE.

The bot is told to default to ESCALATE; maintainer attention is the scarce resource it's protecting.

### 3. Follow-up replies on `issue_comment`

When someone replies to an issue Shadow already commented on, Shadow can reply once more if the comment looks answerable from the codebase, or escalate if the conversation isn't converging. Capped at 2 replies per issue/PR (`BOT_MAX_REPLIES`) before every subsequent comment escalates instead.

### 4. Slack escalation (optional)

Set `SLACK_WEBHOOK_URL` and Shadow posts a one-line summary to a Slack channel on every ESCALATE — title, labels, and a link back to GitHub. Off by default.

### What Shadow does NOT do

- **Auto-close PRs.** Shadow only comments and labels. You decide what merges.
- **Auto-merge.** Shadow never merges; you decide what merges. (Auto-*approve* is available as an opt-in, off by default — see [Auto-approval](#auto-approval).)
- **Cross-repo refactors.** Shadow scopes to one repo at a time.
- **Check out PR head code.** The workflow uses `pull_request_target` and checks out only the base branch, defending against the [pwn-request attack](https://securitylab.github.com/research/github-actions-preventing-pwn-requests/) where untrusted PR code runs in privileged context.

---

## How it works

```
   Investigator  ──▶  Critic  ──▶  Reporter
   (finds)            (disproves)   (posts only what survives)
```

Three agents. The Investigator emits structured findings with hypothesis, evidence, and confidence. The Critic — running with **independent context, no shared tool trace** — re-reads the cited code with its own tool calls and tries to overturn each finding. Only findings the Critic upheld AND with confidence ≥ 8 (6 under the maintainer profile) are posted. With the bundled prompts, code applies those rules by finding ID and each finding posts from its own record, with no Reporter (see [Structured findings](#structured-findings)).

This is generator–verifier as the **core architecture**, not a re-rank step. A single agent can't disprove itself; the pipeline forces independent verification before anything reaches your repo.

**Cost-aware model split:** Investigator and Critic run on Opus 5.5 (deep search + independent verification). Reporter runs on Haiku 5.5 (cheap structured-JSON formatting). The two reasoning stages dominate token spend; the Reporter is a thin formatting pass. With the bundled prompts the Reporter is not called on PR reviews: one short call to the Critic model groups the checked findings instead.

---

## Install (5 minutes)

No fork required. You'll install three things:

### 1. Caller workflow — `.github/workflows/shadow.yml`

Copy [`examples/caller-workflow.yml`](examples/caller-workflow.yml) verbatim. Subscribes to PRs, issues, and issue comments. Templates the run-name so the rate-limit gate works for issue events. The minimal shape:

```yaml
name: Shadow
run-name: "Shadow #${{ github.event.pull_request.number || github.event.issue.number || inputs.pr_number }}"
on:
  pull_request_target:
    types: [opened, reopened, synchronize]
  issues:
    types: [opened, reopened]
  issue_comment:
    types: [created]    # remove this trigger if you don't want followup replies
  workflow_dispatch:
    inputs:
      pr_number:
        required: true
      dry_run:
        type: boolean
        default: true
permissions:
  actions: read
  checks: read
  contents: read
  id-token: write
  pull-requests: write
  issues: write
  statuses: read
jobs:
  shadow:
    uses: sudsali/shadow/.github/workflows/shadow-review.yml@v2.1
    secrets:
      AWS_ROLE_ARN: ${{ secrets.AWS_ROLE_ARN }}
      GUARDRAIL_ID: ${{ secrets.GUARDRAIL_ID }}
      GUARDRAIL_VERSION: ${{ secrets.GUARDRAIL_VERSION }}
```

`GUARDRAIL_ID`/`GUARDRAIL_VERSION` are provisioned by the Launch Stack and required for production runs (`DRY_RUN=false`) unless you pass `require_guardrail: 'false'` under `with:` — see [step 3](#3-aws-role--guardrail--three-repo-secrets) and [Security model](#security-model).

### 2. Config — `.shadow.yml` at repo root

Only `codebase.src_dir` is required. See [`examples/shadow.example.yml`](examples/shadow.example.yml) for everything you can tune.

```yaml
codebase:
  src_dir: src/    # required — your primary source directory
```

### 3. AWS role + guardrail — repo secrets

[Click the Launch Stack button](#aws-setup) (one click), or [follow the manual setup](#manual-setup-alternative). Paste these stack outputs into repo secrets (Settings → Secrets and variables → Actions):

| Stack output | Repo secret | Required? |
|---|---|---|
| `ShadowRoleArn` (`arn:aws:iam::...:role/shadow-bot-ci-<GitHubOrg>`) | `AWS_ROLE_ARN` | Always |
| `GuardrailId` | `GUARDRAIL_ID` | Production runs (default `ProvisionGuardrail=true`) |
| `GuardrailVersion` | `GUARDRAIL_VERSION` | Production runs |
| `MetricsRoleArn` | `AWS_METRICS_ROLE_ARN` | Only with [auto-approval](#auto-approval) enabled |

A production run (`DRY_RUN=false`) with `GUARDRAIL_ID` unset is refused at load time — Shadow won't run without prompt-injection defense. To opt out (e.g. a custom guardrail, or a dry-run-only fork), pass `require_guardrail: 'false'` under the caller's `with:` block. See [Security model](#security-model).

### 4. Open a PR

Or reopen an issue, or comment on a tracked issue. Shadow runs.

> **Preflight (recommended).** After AWS setup but before your first real PR, validate the wiring locally:
> ```sh
> git clone https://github.com/sudsali/shadow && cd shadow
> pip install -r requirements.txt
> PYTHONPATH=src/scripts python -m shadow.doctor --role-arn $AWS_ROLE_ARN --region us-east-1
> ```
> The doctor validates the role ARN shape, calls Bedrock with a 1-token Converse to confirm model access, parses your `.shadow.yml` (point `--repo-root` at it if you run doctor from a different directory), and verifies prompts load. Each failure prints a fix link.

---

## What it costs

**~$0.61/PR mean** across the [9-PR bench corpus](bench/RESULTS.md), with most PRs landing between $0.23 and $1.11.

That's higher than single-call review bots in the $0.05–$0.30 range. The cost buys verification: the Critic's job is to **overturn false positives so you don't pay attention to noise**. The calculus most adopters land on is "is N false positives more expensive than a dollar?"

You pay the bill — Bedrock is invoked from your AWS account on your credentials. Pin `shadow_ref` to a specific SHA, set the cost levers below, and watch [bench/RESULTS.md](bench/RESULTS.md) to forecast monthly spend on your traffic.

**Cost levers, in order of impact:**

| Lever | Effect | Trade-off |
|---|---|---|
| `investigator_max_tool_calls: "5"` + `critic_max_tool_calls: "4"` (`with:` inputs) | ~50% cost cut | Quality cost on complex PRs |
| Override `BEDROCK_MODEL_ID` to Haiku 5.5 across all stages | ~97% cost cut | Quality cost — bench before adopting |
| `paths-ignore: ['**/*.md', 'docs/**', '.github/**']` in caller workflow | Zero cost on docs PRs | Docs PRs unreviewed |
| Run only on labelled PRs: `if: contains(github.event.pull_request.labels.*.name, 'needs-shadow')` | Linear with label use | Maintainer must label |
| AWS Budgets alarm at $50/month (email alert) | Spend visibility | Email-only today; auto-shutdown via `SHADOW_DISABLED` is a planned upgrade, not automatic |

The CloudFormation Launch Stack provisions the Budget for you; see [Cost protection](#cost-protection).

---

## Configuration

### `.shadow.yml` reference

```yaml
codebase:
  src_dir: aws_lambda_powertools    # required — your primary source directory
  file_ext: .py                     # optional — narrows tool searches
  test_dir: tests                   # optional — bot infers from src_dir if omitted
  language: python                  # optional — used by issue-respond prompt only

bot:
  name: shadow                      # used in marker comments; alphanumeric + '-_' only
  attribution: ""                   # optional one-line footer on posted comments (e.g. "Reviewed by Shadow"); empty = none
  escalate_label: needs-human       # must already exist in your repo's Labels
  max_replies: 2                    # 0..100; cap on followup replies before next user comment ESCALATEs
  max_runs_per_hour: 20             # 0..100; per-(repo, item) rate limit; 0 disables
  escalate_bug_reports: true        # an issue answer labeled `bug` is posted as an escalation so a maintainer is notified
  allowed_labels:                   # labels issue-triage may apply; defaults to bug/enhancement/question/documentation/help-wanted. Add repo-specific labels here (they must exist in your repo's Labels).
    - bug
    - enhancement
    - question
    - documentation

review:
  profile: precise                  # precise (default) | maintainer. maintainer runs one Investigator loop per
                                    # changed source file (tests and docs skipped), keeps a finding unless the
                                    # Critic finds code that disproves it, and posts only BUG and EDGE_CASE
                                    # findings plus DESIGN at confidence 8 or higher.
  depth: fixed                      # fixed (default) | adaptive (maintainer profile only; see BOT_REVIEW_DEPTH).
  tools_read_pr: false              # true lets the tools read the PR's version of the code; see BOT_TOOLS_READ_PR.
  knowledge_base: true              # false leaves the KB_S3_* knowledge base out of PR reviews; issue answers keep it.

# Override per-stage models if you want a different cost/quality trade-off.
# Env vars BEDROCK_MODEL_ID / BEDROCK_REPORTER_MODEL_ID / BEDROCK_CRITIC_MODEL_ID /
# BEDROCK_ISSUE_MODEL_ID take precedence.
models:
  investigator: us.anthropic.claude-opus-5-5
  critic: us.anthropic.claude-opus-5-5
  reporter: us.anthropic.claude-haiku-5-5   # text-protocol PR-review JSON formatting only
  # issue: us.anthropic.claude-sonnet-5-5   # issue/followup answers; defaults to `reporter`.
```

### Engine env vars

GitHub doesn't pass a caller's `env:` block to a reusable workflow. Under `shadow-review.yml`, only the `with:` inputs, secrets and repo variables shown above reach the engine; the matching `.shadow.yml` key works where one exists. The rest of this table applies when you run the engine yourself.

| Env var | Default | Purpose |
|---|---|---|
| `BOT_AGENT_PIPELINE` | `1` | Set `0`/`false`/`no`/`off` to disable PR review (PR events ESCALATE with `pipeline_disabled`). **Issue/issue_comment events still run** — use `SHADOW_DISABLED=true` for a fleet-wide kill-switch. |
| `BOT_INVESTIGATOR_MAX_TOOL_CALLS` | `50` (the workflow passes `10`) | Investigator tool budget. Lower = cheaper, less depth. |
| `BOT_CRITIC_MAX_TOOL_CALLS` | `30` (the workflow passes `8`) | Critic tool budget. |
| `BOT_INVESTIGATOR_MAX_TURNS` | `15` | Hard cap on Investigator agent loop turns. |
| `BOT_CRITIC_MAX_TURNS` | `10` | Hard cap on Critic agent loop turns. |
| `BOT_AGENT_MAX_DIFF_CHARS` | `200000` | Per-agent diff truncation limit. |
| `BOT_PIPELINE_WALL_CLOCK_S` | `480` (`780` under the maintainer profile) | Total agent-pipeline wall-clock budget. Per-file loops stop starting when less than 240s remains, so the Critic and Reporter still run. |
| `BOT_REVIEW_PROFILE` | `precise` | `precise` or `maintainer` (also `.shadow.yml` `review.profile`). The maintainer profile swaps the Critic, Critic commit and Reporter prompts. With bring-your-own prompts it reads `<name>-maintainer-prompt` secrets for those stages (for example `my-bot/pr-critic-maintainer-prompt`), never your base secrets for those stages. If you set a prompt prefix (`SM_*`) and the maintainer secret for the Critic or Reporter is missing, the review escalates instead of running the bundled prompt; with no prefix set it uses the bundled maintainer prompts. |
| `BOT_REVIEW_DEPTH` | `fixed` | `fixed` or `adaptive` (also `.shadow.yml` `review.depth`); `adaptive` needs the maintainer profile, and other profiles run `fixed`. It runs one small Critic per candidate finding in parallel, lets a finding its own Critic upheld after checking clear the Reporter's confidence cut, and gives each file one Investigator tool call per 25 changed lines (between the base budget and `BOT_INVESTIGATOR_FILE_MAX_TOOL_CALLS`, default `30`). Per-finding limits: `BOT_CRITIC_FINDING_MAX_TOOL_CALLS` (`12`), `BOT_CRITIC_FINDING_MAX_TURNS` (`7`); `BOT_CRITIC_MAX_FINDINGS` (`24`) caps the findings checked per review (the rest count as unverified) and `BOT_CRITIC_PARALLELISM` (`8`) the Critics run at once. These parallel Critics' grep accepts literal text, escapes and alternatives of literal text (`foo\|bar`), not groups or quantifiers. The reusable workflow does not forward these variables. |
| `BOT_TOOLS_READ_PR` | off | `true` (also `.shadow.yml` `review.tools_read_pr`) lets the Investigator's and Critic's tools read the PR's version of the code, so files the PR adds can be opened and line numbers match the diff. Shadow rebuilds each changed file in a temporary copy of the base checkout from the PR diff it already has. It never fetches or runs the PR's code. A file it cannot rebuild exactly (binary, symlink, submodule, cut from the diff, or changed on the base branch since the PR forked) is reported to the model as unreadable. If the copy cannot be made, the tools read the base branch as before. The artifact's `tool_tree` block says what was read, and the job summary says so when a file could not be read or the copy could not be made. The reusable workflow does not forward this variable, so use the `.shadow.yml` key there. It is read from the base branch, so a PR cannot turn it on for itself. |
| `BOT_PER_FILE_MAX_FILES` | `12` | Maintainer profile: the most files that get their own Investigator loop (the largest diffs first). |
| `BOT_REPORTER_MIN_REMAINING_S` | `60` | Reporter is pre-empted if less than this remains. On the structured protocol the grouping call is skipped instead, and each finding posts on its own. |
| `BOT_MAX_DIFF_FOR_REVIEW_CHARS` | `0` (off) | Optional pre-flight diff cap. A PR whose diff is larger is skipped before any Bedrock call, with the reason in the job summary; it gets no comment and no label. |
| `BOT_MAX_FILES_FOR_REVIEW` | `0` (off) | Optional pre-flight file-count cap. Same shape as above. |
| `BOT_MAX_RUNS_PER_HOUR` | `20` | Per-(repo, item) hourly run cap. `0` disables. Capped at `100`; values above clamp with a warning. Negative values fall back to default. Hit → ESCALATE with a `<bot.name>:rate-limited` label. |
| `BOT_ALLOWED_LABELS` | `bug,enhancement,question,documentation,help-wanted` | Comma-separated allowlist of labels issue-triage may apply (also settable as a list under `.shadow.yml` `bot.allowed_labels`). Model-proposed labels outside the set are dropped. Empty/garbage falls back to the default. |
| `BOT_ESCALATE_BUG_REPORTS` | `true` | When an issue answer carries the `bug` label, post it as an escalation (escalate label + Slack) instead of a plain reply, so a reported bug always reaches a maintainer. Also `.shadow.yml` `bot.escalate_bug_reports`. |
| `BOT_MAX_REPLIES` | `2` | Followup-reply cap per (issue, PR). Capped at `100`; negative falls back to default. |
| `BOT_GITHUB_ACTOR` | `github-actions[bot]` | Login Shadow's own comments appear under (also `.shadow.yml` `bot.github_actor`). Change it only if Shadow posts with a custom GitHub App token. With the default `github.token` comments always appear as `github-actions[bot]`, and any other value makes Shadow miss its own comments, which turns off the reply cap. |
| `BOT_REQUIRE_GUARDRAIL` | `true` | Production runs (`DRY_RUN=false`) refuse to start when `GUARDRAIL_ID` is unset — Shadow won't run without prompt-injection defense. On the reusable workflow, drive this via the `require_guardrail` **input** (`with: require_guardrail: 'false'`) — accepts `0`/`false`/`no`/`off`. `DRY_RUN=true` bypasses the gate regardless. |
| `BOT_BLOCKED_URL_HOSTS` | unset | Host suffixes, comma or space separated (for example `.corp.example.com`), whose links the output filter blocks, so an internal link never reaches a public reply. Up to 20 entries. On the reusable workflow, set the repo or org variable `SHADOW_BLOCKED_URL_HOSTS`. |
| `DRY_RUN` | `false` | When `true`, Shadow writes the artifact but doesn't post comments. Bypasses the `BOT_REQUIRE_GUARDRAIL` gate. |
| `BEDROCK_MODEL_ID` | `us.anthropic.claude-opus-5-5` | Investigator model. |
| `BEDROCK_REPORTER_MODEL_ID` | `us.anthropic.claude-haiku-5-5` | Reporter model. Default is Haiku because formatting JSON does not need a stronger model. |
| `BEDROCK_CRITIC_MODEL_ID` | falls back to `BEDROCK_MODEL_ID` | Critic model. It also makes the structured protocol's grouping call, so it must support tool use and structured output. `shadow doctor` probes both. |
| `BEDROCK_CRITIC_FALLBACK_MODEL_ID` | `us.anthropic.claude-opus-4-8` | Reruns the Critic once when Bedrock ends its turn with `content_filtered`, which Opus 5.5 can do on ordinary code. The run's `metrics.critic.model_id` names the model that produced the verdicts. Set it with `.shadow.yml` `models.critic_fallback`; the reusable workflow does not forward this variable. Set it equal to the Critic model to turn the retry off. |
| `BEDROCK_ISSUE_MODEL_ID` | falls back to `BEDROCK_REPORTER_MODEL_ID` | Issue/followup answer model. Decoupled from the PR Reporter so you can answer issues on a stronger model while keeping PR-review JSON formatting cheap. **Must support structured output.** |
| `GUARDRAIL_ID` / `GUARDRAIL_VERSION` | unset | Bedrock Guardrail ID + version. **The CFN Launch Stack provisions one by default**; copy the `GuardrailId`/`GuardrailVersion` outputs into these repo secrets after stack deploy. A later stack update that edits the guardrail does not publish a new version: create one and update `GUARDRAIL_VERSION`. **Required for production runs** — with `require_guardrail` defaulting to `true`, a `DRY_RUN=false` run refuses to start when these are unset (pass `require_guardrail: 'false'` under `with:` to opt out). When set, the guardrail scans each PR or issue title and body as untrusted input and filters model output on every Converse call, on top of the local sanitizer and prompt constraints. The diff, tool results and later turns go in plain text blocks and are not scanned by it. |
| `KB_S3_BUCKET` / `KB_S3_KEY` | unset | Optional S3-hosted knowledge base added to the system prompts of PR reviews and issue answers. Useful for project-specific conventions. Every Investigator and Critic call of a PR review sends it, so a large one can be most of the cost. `review.knowledge_base: false` in `.shadow.yml` leaves it out of PR reviews. The IAM role needs `s3:GetObject` on that bucket; CFN doesn't grant this — extend the role yourself. |
| `SLACK_WEBHOOK_URL` | unset | Slack channel webhook for escalation pings. Set to a [Slack incoming webhook URL](https://api.slack.com/messaging/webhooks); the bot posts a one-line summary to that channel on every ESCALATE. The URL must start with `https://hooks.slack.com/services/`; any other value turns Slack off and logs a warning in the act job. |
| `SHADOW_DISABLED` | unset | Set as a repo or org **variable** (Settings → Variables, NOT Secrets) to fleet-wide-disable. |
| `SHADOW_VERIFY_ARTIFACT` | `true` | Verifies analyze→act artifact integrity. Set `false` only for combined-job flows. |
| `SHADOW_CLOUDWATCH_DISABLED` | `false` | Disables CloudWatch metric emission. |
| `SHADOW_CLOUDWATCH_NAMESPACE` | `Shadow` | CloudWatch namespace override (the CFN policy is scoped to `Shadow` — change both together). |

### Bring-your-own prompts

Shadow ships language-agnostic default prompts (`prompts/*.txt`). To run your own — e.g. language-tuned prompts for a Scala, Python, or Java repo — store them in Secrets Manager and point the reusable workflow at the namespace:

```yaml
jobs:
  shadow:
    uses: sudsali/shadow/.github/workflows/shadow-review.yml@<sha>   # replace <sha> with an audited ref (or a @v1.x tag)
    with:
      prompt_sm_prefix: my-bot        # SM namespace holding your prompts
      aws_region: us-east-1           # region of the secrets + Bedrock (match your CFN BedrockRegion)
    secrets:
      AWS_ROLE_ARN: ${{ secrets.AWS_ROLE_ARN }}
```

`prompt_sm_prefix` expands to eight secret names — one per prompt the bot loads, across **all four surfaces** (PR review, issue triage, issue-respond, follow-up) — that the engine fetches in place of its bundled prompts:

| Secret | Surface / Stage | Missing-secret behavior |
|---|---|---|
| `<prefix>/pr-investigator-prompt` | PR — Investigator | **fail closed** — run ESCALATEs (`prompt_load_failed`) |
| `<prefix>/pr-critic-prompt` | PR — Critic | **fail closed** |
| `<prefix>/pr-reporter-prompt` | PR — Reporter | **fail closed** |
| `<prefix>/pr-investigator-commit-prompt` | PR — Investigator commit nudge | falls back to bundled default (doctor WARNs) |
| `<prefix>/pr-critic-commit-prompt` | PR — Critic commit nudge | falls back to bundled default (doctor WARNs) |
| `<prefix>/issue-classify-prompt` | Issue triage — classify | **fail closed** — issue ESCALATEs (`prompt_load_failed`) |
| `<prefix>/issue-respond-prompt` | Issue triage — citation-backed answer | **fail closed** — issue ESCALATEs (`prompt_load_failed: issue_respond`) |
| `<prefix>/followup-prompt` | Follow-up replies (`issue_comment`) | **fail closed** — comment ESCALATEs (`prompt_load_failed`) |

Precedence per prompt: inline `*_PROMPT` env text → `SM_*_PROMPT` secret → bundled disk default. Leave `prompt_sm_prefix` empty (the default) to use the bundled prompts on every surface. Setting the prefix customizes the whole bot with one knob — if you provision only some of the eight secrets, the omitted core prompts fail closed (run `shadow doctor`, which validates all eight and FAILs on a missing one).

Requirements and cautions:
- **IAM** — the role needs `secretsmanager:GetSecretValue` scoped to `<prefix>/*-prompt` (covers all eight; previously `pr-*` only). The CFN Launch Stack does **not** grant this; add it yourself (see [Security model](#security-model)).
- **Region** — set `aws_region` to where the secrets and Bedrock model access live; a region mismatch makes the secrets unreadable (core prompts fail closed, commit prompts silently fall back — run `shadow doctor` to catch it).
- **Trust boundary** — a prompt secret *is* the reviewer's/triager's system prompt. Anyone with `secretsmanager:PutSecretValue` on it can rewrite how the bot reviews PRs or triages issues. Restrict write access and enable CloudTrail on those secrets (see [Security model](#security-model)).

### Structured findings

The Investigator prompt decides how findings travel. When the resolved prompt contains `record_finding`, as the bundled one does, the run uses the structured protocol. Any other prompt runs the text protocol, unchanged. No flag selects it. The artifact's `protocol` field names the one that ran.

On the structured protocol:

- The Investigator submits each finding as a `record_finding` tool call, and code validates it. Text is never read for findings. A finding written as text, a rejected call, or notes with nothing recorded get one repair turn. Whatever is still missing blocks the clean marker.
- A finding posts only when the Critic upheld that finding's ID after a tool result that showed code. A list of paths from `list_dir` or `find_tests_for`, or the note about files the tools could not read, does not count. At `fixed` depth one Critic run covers every finding, so one such result counts for all of them.
- Code applies the maintainer profile's severity floor and the confidence cut: 6 under the maintainer profile, 8 under `precise`. At `adaptive` depth a finding its own Critic upheld clears the cut. **A different cut in a custom Reporter prompt has no effect.**
- Each checked finding posts from its own record: its comment, evidence and trigger, with the Investigator's hypothesis and the Critic's rationale in the Refutation Trail. The Reporter prompt is still loaded, and fails closed, but it is not called.
- One call to the Critic model groups findings that describe the same defect. A group posts as one comment that keeps every finding's text, at the group's highest severity. It posts inline only when every finding in it sits on a diff line. Otherwise, and in the fallback comment GitHub gets when a review is rejected, its findings post on their own, exactly as with no grouping. If the call fails, or a group would be too long for one comment, the findings post on their own.

To move a custom Investigator prompt to this protocol, replace every section that describes STATUS blocks with the version in `prompts/pr-investigator.txt`. No other prompt changes, and the Investigator commit secret is not used. Dry-run a PR and check that the artifact says `"protocol": "structured"`.

> **Rollback order.** An engine without `record_finding` cannot read findings from a structured prompt and can post a false clean review. Restore the previous Investigator secret first, read it back, and only then pin the older engine.

---

## AWS setup

Shadow is BYO-AWS today. The bot calls Bedrock from **your** account, you get the bill, you own the audit trail.

### Recommended: one-click CloudFormation Launch Stack

[![Launch Stack](https://s3.amazonaws.com/cloudformation-examples/cloudformation-launch-stack.png)](https://console.aws.amazon.com/cloudformation/home?region=us-east-1#/stacks/quickcreate?templateURL=https://raw.githubusercontent.com/sudsali/shadow/v2.1/infrastructure/shadow-iam-stack.yaml&stackName=shadow-bot)

The button opens AWS Console with [`infrastructure/shadow-iam-stack.yaml`](infrastructure/shadow-iam-stack.yaml) pre-loaded. Fill in:

| Parameter | What to enter |
|---|---|
| **GitHubOrg** | Your GitHub org or username. The role, guardrail, budget and alarm-topic names carry it, so deploy one stack per org in an AWS account. |
| **GitHubRepo** | Repo name. No default — pick one. Pass `*` only if you've audited every repo in the org. |
| **ShadowSourceRepo** | `sudsali/shadow` (default) — or your fork's `owner/repo` if you maintain a hardened private copy |
| **ShadowWorkflowRef** | Required. A release tag (e.g. `refs/tags/v1.10`) or a 40-char SHA, to pin trust to one audited revision. Wildcards are rejected, so a stack created with `*` needs a tag or SHA on its next update. The pin covers the workflow file only, so set `shadow_ref` in the caller to the same ref: the engine code is checked out from it |
| **BedrockRegion** | Where Bedrock will be invoked. The template accepts `us-east-1`, `us-west-2` and `us-east-2`, because the default models run through the `us.` cross-region inference profiles. The region you pick here must match where you enable model access in the next step. |
| **ExistingOidcProviderArn** | Leave blank if your account has no GitHub OIDC provider yet. **If your account already uses GitHub Actions OIDC, paste the existing provider ARN** (`aws iam list-open-id-connect-providers`). Leaving blank when one exists fails with `EntityAlreadyExists`. |
| **MonthlyBudgetLimit** + **BudgetEmailAddress** | Optional. `MonthlyBudgetLimit > 0` + an email enables an AWS Budget emailing at 80% / 100% of the cap (`0` skips the Budget). **Supplying `BudgetEmailAddress` also provisions the behavioral-anomaly alarms** (see [Cost protection](#cost-protection)) regardless of the limit; blank skips them. Confirm the SNS subscription email or alerts won't arrive. |
| **EscalationSpikeThreshold** / **InvocationSpikeThreshold** | Fleet-wide per-hour alarm thresholds (defaults `25` / `100`). Only used when `BudgetEmailAddress` is set. Raise them above your normal hourly volume to avoid false pages. |
| **ApprovalSpikeThreshold** / **HighRiskApprovalThreshold** | Auto-approval alarm thresholds (defaults `5` / `0`). Only relevant with auto-approval enabled (see [Auto-approval](#auto-approval)). `HighRiskApprovalThreshold: 0` pages on the first auto-approval of a first-time contributor or large diff; raise it if you get many such PRs. |
| **ProvisionGuardrail** | Default `true`. Provisions a Bedrock Guardrail with prompt-attack defense + PII blocks (see [Security model](#security-model)). Set to `false` only if you maintain a custom guardrail and want to point Shadow at it via the `GUARDRAIL_ID`/`GUARDRAIL_VERSION` secrets. |
| **KnowledgeBaseBucketName** | Optional. Creates the knowledge-base bucket with public access blocked, SSE-S3 encryption, versioning, TLS-only access and server access logs to `<name>-logs`, and gives the role read access. To bring an existing bucket under the stack, import it into the stack. Blank creates nothing. |
| **KnowledgeBaseWriterRef** | Optional, needs the bucket. The ref of your own `update-kb.yml` workflow (for example `refs/heads/main`). The stack then creates a separate `KnowledgeBaseWriterRoleArn` role that only that workflow can assume and that can only put objects into the bucket. Use it as its own secret in `update-kb.yml` so the bot role stays read-only. |
| **PromptSecretPrefix** | Optional. Lets the role read Secrets Manager secrets under `<prefix>/*` in the stack's region and nothing else. |

Before a caller moves to a new Shadow tag or SHA, update **ShadowWorkflowRef** to that ref first: the trust policy accepts exactly the ref it names, so a caller on any other ref fails closed.

The stack creates the OIDC provider (if needed), an IAM role with the canonical `job_workflow_ref`-pinned trust policy, a Bedrock-invoke permission scoped to Anthropic models only, AND (by default) a Bedrock Guardrail with prompt-attack + PII filters. After deploy, copy these outputs into repo secrets:

- `ShadowRoleArn` → `AWS_ROLE_ARN` (always required)
- `GuardrailId` → `GUARDRAIL_ID` (when ProvisionGuardrail=true)
- `GuardrailVersion` → `GUARDRAIL_VERSION` (when ProvisionGuardrail=true)

You still need to **enable Bedrock model access** (the stack can't do this for you):

> AWS Console → Bedrock (in your `BedrockRegion`) → Model access → enable `anthropic.claude-opus-5-5` AND `anthropic.claude-haiku-5-5`. Auto-subscribes in ≤ 15 min.

After the stack is up:

```sh
PYTHONPATH=src/scripts python -m shadow.doctor --role-arn $ARN --region $REGION
```

> **Deploy in your Bedrock region.** The button opens CloudFormation in `us-east-1`; if your `BedrockRegion`/`aws_region` is elsewhere, switch the console region before creating the stack. The optional anomaly alarms are regional and only see metrics emitted in their own region, so a region mismatch leaves them permanently green.

> **Heads-up on the template URL:** the Launch Stack button resolves `…/sudsali/shadow/v2.1/infrastructure/shadow-iam-stack.yaml` at click time — pinned to the `v2.1` release tag, so it's stable as long as you use this button. If you bump to a newer Shadow release, grab that release's Launch Stack URL. For fully reproducible IAM provisioning, download the YAML at a specific SHA and upload it manually.

### Manual setup (alternative)

If you prefer not to run CloudFormation:

1. **Bedrock model access** — same Console step as above.

2. **GitHub OIDC provider** in IAM (idempotent):
   - Provider URL: `https://token.actions.githubusercontent.com`
   - Audience: `sts.amazonaws.com`

3. **IAM role** `shadow-bot-ci`. Trust policy:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [{
       "Effect": "Allow",
       "Principal": {"Federated": "arn:aws:iam::ACCT:oidc-provider/token.actions.githubusercontent.com"},
       "Action": "sts:AssumeRoleWithWebIdentity",
       "Condition": {
         "StringEquals": {"token.actions.githubusercontent.com:aud": "sts.amazonaws.com"},
         "StringLike": {
           "token.actions.githubusercontent.com:sub": "repo:YOUR_ORG/YOUR_REPO:*",
           "token.actions.githubusercontent.com:job_workflow_ref": "sudsali/shadow/.github/workflows/shadow-review.yml@refs/tags/v1.10"
         }
       }
     }]
   }
   ```
   Replace `ACCT` with your account ID and `YOUR_ORG/YOUR_REPO` with your GitHub repo. **If you forked Shadow**, replace `sudsali/shadow` in `job_workflow_ref` with your fork. The two `StringLike` claims combine with **AND**: `sub` limits which repo can assume the role; `job_workflow_ref` pins to Shadow's workflow file. For monorepo installs use `repo:YOUR_ORG/*:*` only if you've audited every repo.

   Permission policy. Replace `REGION` with your Bedrock region (`us-east-1`, `us-west-2` or `us-east-2`). The three foundation-model ARNs stay as written: a `us.` inference profile can route a call to any of those regions. The second statement is only needed if you set a `GUARDRAIL_ID` (the default production path); scope it to your guardrail's ARN:
   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {
         "Effect": "Allow",
         "Action": ["bedrock:InvokeModel", "bedrock:Converse", "bedrock:InvokeModelWithResponseStream"],
         "Resource": [
           "arn:aws:bedrock:us-east-1::foundation-model/anthropic.*",
           "arn:aws:bedrock:us-east-2::foundation-model/anthropic.*",
           "arn:aws:bedrock:us-west-2::foundation-model/anthropic.*",
           "arn:aws:bedrock:REGION:*:inference-profile/us.anthropic.*"
         ]
       },
       {
         "Effect": "Allow",
         "Action": ["bedrock:ApplyGuardrail", "bedrock:GetGuardrail"],
         "Resource": "arn:aws:bedrock:REGION:ACCT:guardrail/YOUR_GUARDRAIL_ID"
       }
     ]
   }
   ```
   The Launch Stack adds the `bedrock:ApplyGuardrail` and `bedrock:GetGuardrail` (used by `shadow doctor`) statement automatically when `ProvisionGuardrail=true`; manual-setup adopters must add it themselves, or production runs hit `AccessDeniedException` on the guardrail-wrapped Converse call.

4. **Set `AWS_ROLE_ARN` repo secret** to the role's ARN (e.g., `arn:aws:iam::123456789012:role/shadow-bot-ci`).

---

## Auto-approval

Off by default. Shadow is comment-only until a maintainer sets the repo/org variable `SHADOW_AUTO_APPROVE=true`, because a bot approval can satisfy branch protection's required review — so enabling it means a clean PR can be approved without a human approval on the path. Enable it only where that trade-off is acceptable.

To enable: copy [`examples/auto-approve.yml`](examples/auto-approve.yml) to `.github/workflows/`, set the CI workflow name in the two marked places, and set `SHADOW_AUTO_APPROVE=true`. It approves a PR only when Shadow's review is clean (`<!-- shadow:clean -->`), CI passed for that exact SHA, and the PR touches no guarded path (`.github/`, `.shadow.yml`). It never merges.

The workflow also publishes `ApprovalGranted` / `HighRiskApproval` metrics so the approval-spike and high-risk-approval alarms fire. This runs in a separate OIDC-only job that assumes a dedicated `PutMetricData`-only role (the stack's `MetricsRoleArn` output → set as the `AWS_METRICS_ROLE_ARN` secret) — so no job holds both GitHub-write and AWS, and the approval workflow never gets the engine's Bedrock/Secrets/S3 role. High-risk = first-time contributor or large diff (>500 lines or >20 files). The emit job's `aws-region` must match your `BedrockRegion`, or those regional alarms never see the data.

---

## Security model

You're letting a bot read your repo and post on your behalf. Here's the trust boundary.

- **Base-branch lock.** The workflow uses `pull_request_target` with the **base branch** checked out — never the PR head. `.shadow.yml` and Shadow code execute from the locked baseline, not from untrusted PR content. With `review.tools_read_pr` on, the model's read-only tools see a temporary copy with the PR's changes applied as plain text. Nothing in it is executed. This is the documented mitigation for the [pull_request_target attack pattern](https://securitylab.github.com/research/github-actions-preventing-pwn-requests/).
- **Two-job permission split.** The `analyze` job has `id-token: write` (calls Bedrock) but **cannot post to GitHub**. The `act` job has `pull-requests: write` + `issues: write` but **cannot call AWS**. Compromise of either job has reduced blast radius.
- **OIDC trust scoping.** The `job_workflow_ref` claim pins your AWS role to **this workflow file at this version**. A fork that copies the workflow path can't assume your role — the claim is checked by AWS STS, not by Shadow.
- **`.shadow.yml` path validation.** Absolute paths and `..` segments in `codebase.src_dir`/`test_dir` are rejected at load time; the field falls back to default with a workflow-log warning.
- **`bot.name` is sanitized.** Names that would render an HTML-comment-breaking marker (`shadow--evil`) or one matching the prompt-injection sanitizer (`system`) are rejected and fall back to the default.
- **Comment marker.** Clean reviews carry `<!-- {bot.name}:clean -->` for grep-ability — `<!-- shadow:clean -->` by default. Re-runs post a new review; edit-in-place is not currently implemented.
- **Bedrock data privacy.** Per [AWS Bedrock data protection](https://docs.aws.amazon.com/bedrock/latest/userguide/data-protection.html): Bedrock does not use your inputs/outputs to train base models, and Anthropic has no access to your prompts or completions. **Caveat:** if your AWS account has [CloudWatch model invocation logging](https://docs.aws.amazon.com/bedrock/latest/userguide/model-invocation-logging.html) enabled, full request/response payloads (including PR diffs) land in your CloudWatch logs.
- **Bedrock Guardrail provisioned by default.** The CloudFormation Launch Stack creates a Shadow-owned Bedrock Guardrail (`ProvisionGuardrail=true` is the default) with **PROMPT_ATTACK at HIGH input strength** (Bedrock's headline jailbreak/instruction-override scanner), denied topics for system-prompt extraction and instruction-override (matched by example), `AWS_ACCESS_KEY` and `AWS_SECRET_KEY` BLOCK on the PII filter, and custom regex blocks for GitHub PATs (`ghp_`/`gho_`/`ghs_`/`github_pat_`) and Anthropic API keys (`sk-ant-`). After the stack deploys, paste the `GuardrailId` and `GuardrailVersion` outputs into your repo secrets (alongside `AWS_ROLE_ARN`) so the bot wires the guardrail into every Converse call. This stacks on top of the local sanitizer (`tests/security/`) — defense in depth, not either-or. Set `ProvisionGuardrail=false` only if you maintain a custom guardrail and want to point Shadow at it via the same secrets. Filter strengths are conservative defaults; tune in the AWS Console if the guardrail false-positives on legitimate PR text.

### Supply-chain pinning

Pick the trade-off:

- **`@v1.8`** (numbered release tag) — a specific version, fixed by release convention (not force-moved like `v0` was). Bump it yourself when you want a newer one. **Recommended starting point** — readable and stable. Note a tag is not cryptographically immutable — it *can* be re-pointed by whoever controls the source repo — so for the strongest guarantee, pin the SHA below. Browse the [Releases page](https://github.com/sudsali/shadow/releases) for the changelog.
- **`@<40-char SHA>`** — frozen at the exact commit you audited. Set `shadow_ref` to the same SHA: the bot's Python is checked out from `shadow_ref`, not from the `uses:` ref. Strongest supply-chain guarantee (a tag *could* in principle be re-pointed; a SHA can't). **Recommended for production.** Add a Dependabot config so SHA/tag bumps land as PRs you can review:
  ```yaml
  # .github/dependabot.yml — bumps @<SHA> and @v1.x pins as reviewable PRs
  version: 2
  updates:
    - package-ecosystem: github-actions
      directory: "/"
      schedule: { interval: weekly }
  ```
- **Fork into your org and pin to your fork's SHA** — full org control. Recommended when your trust boundary is the org, not an individual GitHub account.

> **Versioning.** Shadow ships as numbered releases on the `v1.x` track (`v1.6`, `v1.7`, `v1.8`, …) — each a fixed tag (not force-moved) with a matching [GitHub Release](https://github.com/sudsali/shadow/releases). Pin to a specific `v1.x` tag (or, for a guarantee no tag re-point can break, its SHA) and bump deliberately. The old `@v0` "latest" tag is **frozen** at its final pre-`v1.x` revision and no longer advances — if you pinned `@v0`, move to a numbered tag to get current fixes. SHA-pinned adopters are unaffected either way.

---

## Audit trail

Every analyze run writes a `shadow_result.json` artifact, retained 7 days by GitHub. Read these blocks if you need to audit what Shadow did on your PR:

- **`provenance`** — per-stage prompt fingerprints (SHA-256), a rollup hash, the Shadow git ref, and the model IDs that ran. Tampering with `prompts/*.txt` upstream changes the rollup. The per-prompt `source` field takes one of three values: `file:prompts/<name>` (Shadow's bundled default), `env:VAR_NAME` (inline `*_PROMPT` override), or `sm:<secret-name>` (a Secrets Manager prompt via [`prompt_sm_prefix`](#bring-your-own-prompts)). A commit-phase prompt whose SM secret is missing shows `file:` (it falls back to the bundled default); the core prompts fail closed instead. Provenance covers **all eight** prompts the bot loads — the five PR-pipeline prompts *and* the three issue-triage / follow-up prompts (`issue_classify`, `issue_respond`, `followup`) — so a swap or override of any customer-visible prompt on any surface changes the rollup. The rollup also covers the structured protocol's three built-in prompts: commit, repair and grouping. All eight also honor `prompt_sm_prefix`.
- **`protocol`** and **`findings`**: `structured` or `text`. A structured run lists every recorded finding with its `verdict`, whether that verdict was `checked`, its `text_source` (`investigator`) and one `outcome`: `posted`, `grouped` (posts inside the comment of the finding named in `grouped_into`), `disproved`, `below_floor`, `overturned`, `no_verdict` (no checked verdict), `below_cut`, `filtered` (outside the push, or a NIT on a push) or `not_posted` (the run failed before posting). `grouped` records analyze's decision: act still posts the finding on its own when its group cannot post inline. Each posted comment carries `order`, and a group carries `members` and `standalone`, the comment each finding would post alone. `metrics.investigator` adds `findings`, `missed`, `miss_kinds` before and after the repair turn, and `repair_turns`. On the structured protocol `metrics.reporter` describes the grouping call: `model_id` is the Critic model, and `grouping_failure` is null or one of `deadline`, `circuit_open`, `throttled`, `guardrail`, `incomplete`, `timeout`, `bedrock_failed`, `partial_json`, `wrong_shape_json` or `partition`.
- **`security_events`** — per-PR histogram of sanitizer blocks during the analyze stage. Categories like `aws_access_key`, `github_pat`, `jwt`, `ignore previous instructions` — never the matched value itself. The `by_category` list shows which categories fired and how often. (Sanitizer blocks during the act stage land in workflow logs, not the artifact.)
- **`critic_verdicts`**: the Critic's `VERDICT:` line for each finding it checked (its full reply when one Critic reviewed all findings), secret-scanned like `investigator_summary`. A finding with no line got no verdict. Absent when the Critic did not run or returned nothing.
- **`_integrity`** — SHA-256 of the artifact body, bound to `(repo, run_id, pr_number)`. The `act` job verifies this before posting; a replayed or tampered artifact is rejected. `RUN_ATTEMPT` is intentionally excluded so `gh run rerun --failed-only` still verifies. Set `SHADOW_VERIFY_ARTIFACT=false` to opt out (combined-job flows only).
- **Refutation Trail in posted comments** — UPHELD findings include a collapsed `<details>` block showing the Investigator's hypothesis and the Critic's disprove attempt when either is non-empty. The disprove pattern is *auditable* because adopters can read why each surviving finding survived.
- **CloudWatch custom metrics** — `Shadow/CostPerPR`, `Shadow/CriticOverturnRate`, `Shadow/InputTokens`, `Shadow/OutputTokens`, `Shadow/Invocations`, `Shadow/Escalations` per analyze run, plus `Shadow/Throttled` on throttled runs. The act job has no AWS credentials, so it emits no metrics. Dimensions: `Repository`, `Pipeline`, and `Reason`. Set `SHADOW_CLOUDWATCH_DISABLED=true` to opt out. CloudFormation grants `cloudwatch:PutMetricData` scoped to the `Shadow` namespace.

---

## Cost protection

The per-PR levers (under [What it costs](#what-it-costs)) bound a single review. These three guards bound **fleet-wide** spend, defending against PR/issue spam and runaway traffic:

- **Per-(repo, item) hourly rate limit** (`BOT_MAX_RUNS_PER_HOUR`, default `20`). Caps how many times a single PR or issue can trigger Shadow per rolling hour. Beyond the limit, the bot ESCALATES with a `<bot.name>:rate-limited` label instead of running the agent pipeline. Defends against an adversary closing/reopening or editing a PR title in a loop. Set to `0` to disable. **Issue/issue_comment events** require `run-name: "Shadow #${{ github.event.issue.number || ... }}"` in your caller workflow so the rate-limit gate can match prior runs (see [`examples/caller-workflow.yml`](examples/caller-workflow.yml)).
- **Optional pre-flight diff/file caps** (`BOT_MAX_DIFF_FOR_REVIEW_CHARS`, `BOT_MAX_FILES_FOR_REVIEW`, off by default). Large PRs are reviewed: the per-file Investigator, the diff cuts and the pipeline time limit bound the work, and in the structured protocol a finding left unchecked does not post. A repository that wants a cost ceiling can set either cap; a PR over it is skipped before any Bedrock call, with the reason in the job summary and no comment or label on the PR.
- **AWS Budgets opt-in via CFN** (`MonthlyBudgetLimit` parameter on `shadow-iam-stack.yaml`). Set a positive USD amount + a `BudgetEmailAddress` and the stack creates an `AWS::Budgets::Budget` filtered to Amazon Bedrock spend, with email alerts at 80% and 100%. `0` skips Budget creation (default — AWS Budgets bills $0.02/budget/day, so opt-in only). Email-only today; auto-shutdown via `SHADOW_DISABLED` is a planned upgrade.
- **Behavioral-anomaly alarms via CFN** (provisioned when `BudgetEmailAddress` is set). Four CloudWatch alarms aggregate the `Shadow` namespace fleet-wide via a Metrics Insights query (`SELECT SUM(...) FROM "Shadow"`): an **escalation spike** (`EscalationSpikeThreshold`, default `25`/hr — flags prompt-injection/abuse bursts or systemic failures), an **invocation spike** (`InvocationSpikeThreshold`, default `100`/hr — flags public-trigger floods driving Bedrock spend, faster than the monthly Budget), an **approval spike** (`ApprovalSpikeThreshold`, default `5`/hr — flags a burst of auto-approvals), and a **high-risk approval** alarm (`HighRiskApprovalThreshold`, default `0` — pages on the first auto-approval of a first-time contributor or large diff). The last two only receive data where auto-approval is enabled (see [Auto-approval](#auto-approval)). All notify the `AlarmTopicArn` SNS topic (`BudgetEmailAddress` auto-subscribed — confirm the email). Detection latency is up to 1 hour; tune thresholds to your fleet volume to avoid false pages. **Deploy the stack in the same region as your `aws_region`/`BedrockRegion`** — CloudWatch alarms are regional and see only metrics emitted in their own region; the auto-approve workflow's emit job must use that same region. The alarms depend on Shadow's metric emission, so they are blind if `SHADOW_CLOUDWATCH_DISABLED=true` (they sit green, not red — absence of data isn't a breach). These are Metrics Insights query alarms, billed per alarm plus the metrics each query scans (which grows with your repo/reason cardinality) — small but not flat; see [CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/).

---

## Incident controls

None of these needs Bedrock or a code change. Each takes effect on the next run.

| Need | Action | Effect |
|---|---|---|
| Stop all activity | Set the repo or org **variable** `SHADOW_DISABLED=true` | Both jobs skip: no model call, no AWS session, nothing posted. Unset it to resume. |
| Stop PR reviews, keep issues | Set the repo or org **variable** `BOT_AGENT_PIPELINE=0` | A PR event gets the `needs-human` label and a Slack ping if one is configured (reason `pipeline_disabled`), with no comment. Issue events still run. |
| Switch model | Change `models` in `.shadow.yml`. A `BEDROCK_*_MODEL_ID` secret overrides it only if the caller forwards that secret. | The next run uses it. Every comment footer names the model and prompt that wrote it. |
| Roll back the engine | Set the `uses:` ref and `shadow_ref` to the previous tag or SHA | The role trusts one ref (CloudFormation `ShadowWorkflowRef`), so update the stack to the older ref first and roll back every caller with it. A caller on any other ref cannot assume the role, so its run never reaches the model. With a structured Investigator secret, restore the secret first (see [Structured findings](#structured-findings)). |
| Roll back a prompt | Bundled prompts roll back with the engine ref. For prompts in Secrets Manager, write the `AWSPREVIOUS` value back with `put-secret-value`. | The next run loads it. |
| Revoke AWS access | Delete the role, as in Removing Shadow | Every run fails before the model call. |

While Shadow is disabled it stays silent. It does not comment on each PR to say it is off, because that would add noise to every repository it covers.

---

## Removing Shadow

| Scope | How |
|---|---|
| **Single repo** | Delete `.github/workflows/shadow.yml`. |
| **Org-wide pause** | Set repo or org **variable** `SHADOW_DISABLED=true` (Settings → Secrets and variables → Actions → **Variables tab**, NOT Secrets — GitHub doesn't allow `secrets.*` in `workflow_call` job-level `if:`). Both jobs skip. Faster than deleting workflow files across many repos. |
| **AWS cleanup** | Delete or revoke the `shadow-bot-ci-<GitHubOrg>` IAM role to drop the Bedrock-invoke permission. |

If you previously tried to set `SHADOW_DISABLED` as a Secret rather than a Variable: move it to Variables — the secret form silently never gated the workflow.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Could not assume role` from configure-aws-credentials | OIDC trust policy mismatch | Verify `sub` matches `repo:YOUR_ORG/YOUR_REPO:*` and `job_workflow_ref` includes the Shadow workflow path. Run `aws sts get-caller-identity` from a minimal workflow first. |
| `AccessDeniedException` on Bedrock | Model access not enabled in region | AWS Console → Bedrock → Model access → enable Opus 5.5 + Haiku 5.5. |
| `ValidationException` on Bedrock call | Wrong model ID format | Check `BEDROCK_MODEL_ID` is `us.anthropic.claude-opus-5-5` (no `-v1` suffix). |
| `BOT_REQUIRE_GUARDRAIL=true and DRY_RUN=false but GUARDRAIL_ID is unset`, run exits 1 | Production run started without a guardrail wired in | Paste the stack's `GuardrailId`/`GuardrailVersion` outputs into the `GUARDRAIL_ID`/`GUARDRAIL_VERSION` repo secrets and forward them in the caller workflow's `secrets:`. To run without one, pass `require_guardrail: 'false'` under `with:`. |
| `AccessDeniedException` on `bedrock:ApplyGuardrail` | IAM role lacks `bedrock:ApplyGuardrail` for the configured guardrail | Manual-setup only — add the `bedrock:ApplyGuardrail` statement scoped to your guardrail ARN (see [Manual setup](#manual-setup-alternative)). The Launch Stack grants it automatically. |
| `AccessDeniedException` on `secretsmanager:GetSecretValue` (or every PR/issue/followup escalates with `prompt_load_failed` after setting `prompt_sm_prefix`) | Using [BYO prompts](#bring-your-own-prompts) but the IAM role can't read the secrets | Add a `secretsmanager:GetSecretValue` statement scoped to `arn:aws:secretsmanager:<region>:<acct>:secret:<prefix>/*-prompt*` (covers all eight prompt secrets — the five `pr-*` plus `issue-classify`/`issue-respond`/`followup`). The CFN Launch Stack does NOT grant this — you extend the role. Also confirm the secrets exist in `aws_region`. |
| `[WARN] SM prompt(s) configured but fell back to bundled defaults` from `shadow doctor` | An `SM_*` prompt secret is missing/unreadable/in the wrong region, so a commit prompt silently used the bundled default | Verify the secret names exist and the role has `GetSecretValue` in `aws_region`. Core prompts fail closed loudly; commit prompts fall back silently, which is why the doctor flags it. |
| `Required prompt missing: prompts/pr-investigator.txt` | pinned ref (`@v1.x` or SHA) doesn't include `prompts/` | Verify the ref in `sudsali/shadow` includes the `prompts/` directory. If you forked, ensure your tag does too. |
| No comments posted, workflow green | `dry_run: true` | Set `dry_run: false` in caller-workflow inputs. |
| A PR's push run never started and later events skip with `already_commented` | Shadow skips a PR it or another `github-actions[bot]` workflow already commented on, except on a new push | Run the caller workflow with `workflow_dispatch` and the PR number; a manual run on a PR always reviews. |
| A PR escalates with `critic_failed` | The Critic produced no verdicts. One cause is a `content_filtered` turn on both the Critic and the fallback model | Read the run artifact's `metrics.critic.model_id`, then retry with `workflow_dispatch` or set `models.critic_fallback` to another model. |
| Every PR escalates with `prompt_load_failed` | `prompts/` not present at the pinned `shadow_ref` | Same as above. |
| `existing_feedback` always empty | Caller workflow missing `pull-requests: read` | Reusable workflow declares this; if you customized the caller, ensure permissions include `pull-requests: read`. |
| `Artifact integrity check failed: artifact from different workflow_run` | `act` downloaded an artifact from a different run (manual replay, race) | Re-trigger from latest commit. For combined-job flows set `SHADOW_VERIFY_ARTIFACT=false`. |
| CFN stack fails with `EntityAlreadyExists: GitHubOidcProvider` | Account already has the GitHub OIDC provider | Re-run with `ExistingOidcProviderArn` set to the existing ARN (`aws iam list-open-id-connect-providers`). |
| `bot.name=… would render a marker tripping the sanitizer` warning | `bot.name` ends in `system` (or matches a future-reserved suffix) | Pick a different `bot.name` — it'd otherwise null every clean response to ESCALATE. |

---

## Roadmap

**Implemented** (shipped, covered by tests + CI):

- BYO-AWS reusable workflow with two-job security split (`analyze` / `act`)
- One-click CloudFormation Launch Stack for IAM, OIDC trust, AWS Budget, optional behavioral-anomaly CloudWatch alarms (escalation, invocation, approval, and high-risk-approval spikes), **and a default Bedrock Guardrail** with prompt-attack + PII filters (set `ProvisionGuardrail=false` to skip)
- `shadow doctor` preflight CLI (verifies role, Bedrock access, prompts)
- Audit trail in artifact: prompt-hash provenance, security-events histogram, SHA-256 integrity stamp bound to `(repo, run_id, pr_number)`
- Refutation Trail rendered into posted comments (`<details>` block per finding)
- CloudWatch custom metrics (cost, overturn rate, tokens, invocations, escalations)
- `.shadow.yml` config: per-stage model overrides, custom marker name, escalate label, reply/run caps
- Multi-PR bench results across Python / Java / Go forks ([`bench/RESULTS.md`](bench/RESULTS.md))
- Issue triage (RESPOND / ESCALATE / CLOSE) + followup replies on `issue_comment`
- Slack escalation pings (optional via `SLACK_WEBHOOK_URL`)

**In progress** (not shipped):

- Eval harness gating prompt changes against a fixture corpus
- False-positive rate measurement on a clean-PR corpus (we have an [adversarial-corpus pass](bench/RESULTS.md) and a 9-PR known-bug bench; the FP rate on PRs with no bugs is the missing data point)

**Under discussion** (no commitment):

- Haiku-first model split for cost reduction
- Hosted variant where Anthropic / a third party operates the AWS account, eliminating BYO-AWS setup
- Auto-shutdown action when AWS Budget alarm fires (currently email-only)

---

## License

Apache 2.0. See [LICENSE](LICENSE).

## Contributing

Issues and PRs welcome. The bot reviews its own PRs.

```sh
pip install -r requirements.txt pytest
python -m pytest tests/
```

The suite has three tiers: `tests/unit/` (pure helpers), `tests/integration/` (yaml + filesystem), `tests/contract/` (response schema + prompt presence). CI runs all three plus `actionlint` on every PR.
