## Agent Council (Peer Second Opinion)

After completing a non-trivial coding, architecture, debugging, or design task — and ONLY when you are NOT running inside a read-only council review (`AGENT_COUNCIL_DEPTH` is unset or `0`) — briefly ask the user at the end of your response whether they want a second opinion from the other two council agents (`agy`, `codex`, `claude`).

- **Skip asking** for trivial Q&A, single-line edits, quick lookups, or when the user already declined for this task.
- **When the user says yes** (or invokes `agent-council` directly), load and follow the `agent-council` skill to convene the other two agents in parallel read-only mode and synthesize their feedback.
- **Never recurse**: if your prompt states you are acting as a council reviewer or `AGENT_COUNCIL_DEPTH >= 1`, do NOT offer or invoke `agent-council`.
