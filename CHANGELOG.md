# Changelog

## Unreleased: review fixes, 2026-12-27

Tests that need Postgres have not been run on these changes yet. CI runs them.

### Changed behaviour

- **The default model is now Claude Sonnet 5.6** (`us.anthropic.claude-sonnet-5-6`), because AWS
  retires Claude Sonnet 4.5 on 2027-04-08. The output limit rises from 4,096 to 16,000 tokens to
  leave room for the model's thinking. The live app keeps its old model until the AWS settings
  change: see "Changing the Bedrock model" in `AWS_DEPLOYMENT.md`. Not yet tested on Bedrock.
- **The compliance check fails closed.** A plan passes only if the rate, forbearance and term
  fields are each present once as a single whole number. Previously a missing or unreadable
  value skipped its cap, and `4,500` was read as `4`. (`app/agent/nodes.py`)
- **Term extensions over 24 months are rejected.** `underwriting_general.md` section 2 set this
  limit, but the code never checked it.
- **Human rejections are bounded.** They share the 3-revision limit with the compliance loop. The
  next rejection after that escalates the case instead of paying for another draft.
- **The human decision is audited.** Each sign-off adds a `HUMAN_APPROVED` or `HUMAN_REJECTED` row
  to `audit_logs`, with the reviewer's notes. It is kept even if the workflow then fails.
- **One decision at a time per case.** A second approve or reject that arrives while one is being
  processed gets a 409. Previously both could resume the workflow.
- **Database errors no longer reach the caller.** The 503 body says `database unavailable`; the SQL
  detail goes to the log only.

### Added

- **`REVIEWER_API_KEY`** (optional). When set, approve and reject also need an `X-Reviewer-Key`
  header, and the MCP tool `resume_remediation_case` gets a 403. Without it, an AI client that holds
  `API_KEY` can approve the plan it asked for, so startup logs a warning.
- `tests/test_compliance.py`: compliance rules with no database or model, including a check that the
  hard-coded state rate caps match the policy documents.

### To deploy

Merging to `main` deploys to AWS. No schema change is needed. To turn on reviewer separation, add
`REVIEWER_API_KEY` to the task definition as a secret.
