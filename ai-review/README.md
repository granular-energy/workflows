# Review risk and AI review

Two reusable workflows for a caller repo:

- `.github/workflows/review_risk.yaml` rates each PR Low, Medium or High and sets one `risk: <tier>` label.
- `.github/workflows/ai_review.yaml` runs the team's `code-review` skill on a PR and posts the findings as one COMMENT review. The risk tier selects the pipeline.

The scripts (`scripts/`), the CI prompt and the OpenCode config (this directory) come from the `main` branch of this repository on every run, so a PR in a caller repo cannot change them.

## What the caller repo owns

| File | Default path | Use |
| --- | --- | --- |
| Risk rules | `scripts/review_risk_rules.toml` | Path globs and size limits for the floor tier. `tests/review_risk_rules.toml` shows every kind of rule. |
| Risk prompt | `scripts/review_risk_prompt.md` | Tells the model what the repository is and what is High. The model may raise the floor tier, never lower it. |
| Review extension | `.claude/skill-extensions/code-review.md` | Repository context, bug hotspots, conventions and specialist agents for the skill. |
| Instruction files | every `AGENTS.md` | The review reads `AGENTS.md` only, at the root or next to the changed files. A repo with its instructions in `CLAUDE.md` moves them first. |
| Prompt rules (optional) | `.github/ai-review/repo-rules.md` | Extra lines for the CI prompt, one `- ` line each, for example where the installed packages are. |
| Install script (optional) | none | A bash script that installs the third-party packages for the validator to read. It must run no code from the PR. |

All are read from the caller's default branch. The PR's own copy is used only while the default branch has none, except the install script, which never comes from the PR.

The caller repo also needs:

- the secrets `OPENROUTER_API_KEY` and `MARKETPLACE_SSH_KEY` (the private half of a read-only deploy key on `granular-energy/claude-marketplace`, where the skill is);
- the label `ai-review`. The `risk: <tier>` labels are created on first use.

## Caller workflows

`review_risk.yaml`. The `review` job starts the AI review the first time a PR is rated Low; leave it out to rate only.

```yaml
name: Review risk
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
permissions: {}
concurrency:
  group: review-risk-${{ github.event.pull_request.number }}
  cancel-in-progress: true
jobs:
  risk:
    uses: granular-energy/workflows/.github/workflows/review_risk.yaml@main
    permissions:
      contents: read
      issues: write
      pull-requests: write
    secrets:
      OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
  # A label set with the workflow token starts no workflow, so this job starts the review itself.
  review:
    needs: risk
    if: >-
      ${{ needs.risk.outputs.tier == 'low' && !contains(github.event.pull_request.labels.*.name, 'risk: low') }}
    runs-on: ubuntu-latest
    permissions:
      actions: write
    steps:
      - env:
          GH_TOKEN: ${{ github.token }}
          REPO: ${{ github.repository }}
          PR: ${{ github.event.pull_request.number }}
          REF: ${{ github.event.repository.default_branch }}
        run: gh workflow run ai_review.yaml -R "$REPO" --ref "$REF" -f pr="$PR" -f post=true
```

`ai_review.yaml`:

```yaml
name: AI review
on:
  pull_request:
    types: [labeled]
  workflow_dispatch:
    inputs:
      pr:
        description: PR number
        required: true
      post:
        description: Post the review on the PR
        type: boolean
        default: false
permissions: {}
jobs:
  review:
    uses: granular-energy/workflows/.github/workflows/ai_review.yaml@main
    permissions:
      contents: read
      pull-requests: write
    with:
      pr: ${{ inputs.pr }}
      post: ${{ inputs.post || false }}
    secrets:
      OPENROUTER_API_KEY: ${{ secrets.OPENROUTER_API_KEY }}
      MARKETPLACE_SSH_KEY: ${{ secrets.MARKETPLACE_SSH_KEY }}
```

## Files in this directory

- `opencode.json`: the agents and their models, the host pin for each model (no fallback, zero data retention, no training), and the shell commands an agent may run. CI replaces `$GITHUB_REPOSITORY` with the caller repo.
- `prompt.md`: the CI rules that override the interactive steps of the skill. `$PR_URL`, `$HEAD_SHA`, `$AGENT_RULES` and `$REPO_RULES` are filled in with `envsubst`.
- `agents-low.md`: `$AGENT_RULES` for a Low PR (one review agent and one validator, default model).
- `agents-standard.md`: `$AGENT_RULES` for a Medium or High PR (the Kimi bug agent, one agent for the other review areas, one Kimi validator).

## Run the review locally

From the root of the caller repo, with clones of this repository and the marketplace repository next to it:

```bash
export PR_URL=https://github.com/granular-energy/<repo>/pull/<n> HEAD_SHA=<sha> GITHUB_REPOSITORY=granular-energy/<repo>
export AGENT_RULES="$(cat ../workflows/ai-review/agents-standard.md)"
export REPO_RULES="$(cat .github/ai-review/repo-rules.md)"
mkdir -p .ai-review/skill && cp ../claude-marketplace/plugins/granular-dev/skills/code-review/SKILL.md .ai-review/skill/
envsubst '$GITHUB_REPOSITORY' < ../workflows/ai-review/opencode.json > .ai-review/opencode.json
OPENCODE_CONFIG=.ai-review/opencode.json opencode run --pure -m openrouter/openai/gpt-6.1-sol --format json \
  "$(envsubst '$PR_URL $HEAD_SHA $AGENT_RULES $REPO_RULES' < ../workflows/ai-review/prompt.md)"
```
