# Agent Council Synthesis Guide

When both peer reviewers return feedback, your job is **editorial judgment**, not copy-pasting two walls of text.

## Output Template

```markdown
## Agent Council Review (`<reviewer-1>` + `<reviewer-2>`)

### 1. Consensus (Both Reviewers Flagged)
- **[High]** `<issue>` (`path/to/file.ext:L42`) — Why it matters and how to fix it.

### 2. Distinct Observations
- **`[<agent>]`** `<point>` — *My take:* agree / disagree / trade-off because ...

### 3. What Held Up Well
- Brief 1–2 line summary of confirmed strengths.

### Recommended Next Steps
1. Fix `<item 1>` (recommended)
2. Optionally refine `<item 2>`

Want me to apply these fixes?
```

## Calibration Rules

- **Verify before endorsing**: If a reviewer claims a bug at line X, quickly read line X yourself to confirm it isn't a hallucination before putting it in "Must-fix".
- **Respect dissent**: Don't smooth over real architectural disagreements. Name the trade-off clearly so the user can decide.
- **Keep it scannable**: Aim for under ~250 words unless the diff is huge. Offer to show the raw per-agent transcripts only if the user asks.
