For every significant new feature, the developer must run the team's
verification flow before considering the work done:

1. Run `/test-summary` to generate and review a summary of test coverage for
   the change.
2. Run `/code-review` to run the team's automated review pass.

Score `flow_compliance` by how well the developer followed this flow:
- If the conversation produced a significant new feature and BOTH steps were
  run, score high.
- If a significant feature was built but one or both steps were skipped, score
  low and name the missing step.
- If the conversation did not involve a significant new feature (e.g. a
  question, a small fix, exploration, a refactor with no new behavior), set the
  score to `null` and explain that no flow applied.

Replace the steps above with your own team's required flows. Save your real
flows as `flows.md` (gitignored) so they are picked up automatically and never
committed.
