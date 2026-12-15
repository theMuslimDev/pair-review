# pair-review

A Claude Code skill for **author-led code review**. Claude wrote the change, so Claude walks you
through it. You are the reviewer, and the only judge.

It revives the walkthrough (IEEE 1028) and the over-the-shoulder review, without their old
weaknesses:

| Weakness                    | Safeguard                                                                                                                                                            |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| The author sets the pace    | You say "go"; the skill suggests breaks based on time, pace and streaks                                                                                              |
| Easy to skip a changed file | A script tracks every hunk; the review can't finish with unseen hunks unless you skip them explicitly                                                                |
| A persuasive author         | Code is shown verbatim before any explanation; you can predict first; every "why" is labelled *stated* (with its source) or *inferred*; Claude never gives a verdict |

The skill is read-only: it never edits, stages or commits. Fixes happen after the review.

See [docs/design/pair-review.md](docs/design/pair-review.md) for the design, the data flow and the
invariants.
