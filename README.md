# zalf-rdm organization workflows

This repository holds workflows shared by repositories in the `zalf-rdm`
organization.

## GWDG PR review (`/review`)

[`.github/workflows/gwdg-pr-review.yml`](.github/workflows/gwdg-pr-review.yml)
is a reusable workflow that asks the GWDG AcademicCloud API to review a pull
request. It is deliberately conservative: it reports only concrete defects
introduced by changed lines, keeps the full review in one sticky comment, and
batches inline findings into a single review notification.

### Enable it in a repository

The quickest way is the organization starter workflow: in the repository, open
**Actions → New workflow** and choose **GWDG PR Review**.

To add it manually, create `.github/workflows/gwdg-pr-review.yml`:

```yaml
name: GWDG PR Review

on:
  issue_comment:
    types: [created]

jobs:
  review:
    permissions:
      contents: read
      pull-requests: write
      issues: write
    uses: zalf-rdm/.github/.github/workflows/gwdg-pr-review.yml@main
    secrets: inherit
```

The caller must be on the default branch: GitHub only runs `issue_comment`
workflows from the default branch.

Then comment `/review` (at the start of the comment) on a pull request. Only
comments from `OWNER`, `MEMBER`, or `COLLABORATOR` trigger a run.

### Secrets

The workflow needs `ACADEMICCLOUD_API_KEY`. It is currently an organization
secret with `private` visibility, so private repositories can use it via
`secrets: inherit`. Public repositories need a repository secret with the same
name, or the organization secret's visibility must be extended to them.

### Optional manual trigger

Repositories that also want a "Run workflow" button can add
`workflow_dispatch` to the caller:

```yaml
on:
  issue_comment:
    types: [created]
  workflow_dispatch:
    inputs:
      pr:
        description: Pull request number
        required: true
      model:
        description: Model id
        required: false
        default: ""

jobs:
  review:
    permissions:
      contents: read
      pull-requests: write
      issues: write
    uses: zalf-rdm/.github/.github/workflows/gwdg-pr-review.yml@main
    with:
      pr: ${{ inputs.pr }}
      model: ${{ inputs.model }}
    secrets: inherit
```

### Tuning

The reusable workflow accepts these optional inputs:

| Input | Default | Meaning |
| --- | --- | --- |
| `model` | `""` | Model id; falls back to the `GWDG_REVIEW_MODEL` repository/organization variable, then `deepseek-v4.1-flash-1017` |
| `tooling-ref` | `main` | Ref of this repository to load the Python scripts from; pin it if you pin the workflow ref in the caller |
| `max-inline-comments` | `5` | Maximum number of inline comments per run |
| `min-inline-severity` | `medium` | Lowest severity posted inline (`low`, `medium`, or `high`); lower severities stay in the sticky summary |

### Why a caller is required

An `issue_comment` event only triggers workflows in the repository where the
comment was posted. GitHub organization required workflows support
`pull_request` events only, so they cannot provide a `/review` command. Each
repository therefore needs the small caller above. The review logic itself
lives here, so updates apply to every caller.
