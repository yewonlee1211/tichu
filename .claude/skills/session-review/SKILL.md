---
name: session-review
description: Review the current conversation's token usage and inefficiencies — heaviest stretches, whether they were wasteful, whether they could be reduced, and concrete improvements — and save it as a hand-off report for a later token-saving session. Diagnosis only; never applies fixes. Manual, user-invoked only; never automatic.
metadata:
  origin: project
---

# Session Review

One-line replacement for the end-of-session questions the user otherwise asks by hand:

1. 이번 세션에서 토큰 사용량이 많았던 구간은 언제인가?
2. 불필요한 소비였나?
3. 줄일 수 있나, 없나?
4. 개선책은?

The answers are written to a report file that a **separate token-saving session** later reads and acts on. This skill itself never fixes anything — not memory, not CLAUDE.md, not hooks, not other skills.

## When to Use

- The user runs `/session-review` (typically while wrapping up a session).
- Not automatically, and not as part of `/work-summary` or `commit-checkpoint`.

## Shared paths across worktrees

`.claude/worklog/` is gitignored and not carried into `git worktree add` checkouts. Resolve the main worktree first:

```bash
MAIN_ROOT="$(cd "$(git rev-parse --git-common-dir)/.." && pwd)"
```

Every `.claude/worklog/...` path below means `$MAIN_ROOT/.claude/worklog/...`.

## Steps

The main conversation only gathers identifiers and hands off — it must **not** run the analysis script or read the transcript itself. That's the whole point of delegating: the transcript stats would otherwise land in this (already large) context.

1. **Resolve this conversation's session ID.**
   - Primary: the scratchpad directory in this conversation's system prompt ends in `\<sessionId>\scratchpad` — that UUID is the transcript's filename (`~/.claude/projects/<project>/<sessionId>.jsonl`).
   - Fallback (no scratchpad path visible): run the script's marker search with a freshly made-up random string, e.g.
     `node .claude/skills/session-review/scripts/analyze-transcript.mjs --find SR-<8 random chars>`.
     The command itself gets recorded in this conversation's transcript, so exactly one file matches. If zero or several match, stop and ask the user rather than guess — concurrent sessions in this repo are normal.

2. **Resolve the session slug.**
   - If `/session-start` registered a slug earlier in this conversation, use it. Read its session file `.claude/worklog/sessions/<slug>.md` only for the `상위 세션` value and the `## 목적` line — the reviewer needs the goal to judge what spend was necessary.
   - If no slug is registered, ask the user for a short label (or offer `unregistered-<YYYY-MM-DD>-<first 8 chars of sessionId>`). Don't invent one silently and don't run `/session-start` for them.

3. **Pick the output path** `.claude/worklog/session-reviews/<slug>.md` (create the directory if missing). If the file already exists (an earlier review of the same session), ask: overwrite it, or write `<slug>--<YYYY-MM-DD-HHmm>.md` alongside. Mention that if the old one has checked-off `[x]` items, a token-saving session has already started acting on it.

4. **Delegate to the `session-reviewer` agent** (Agent tool, `subagent_type: session-reviewer`, foreground — the next step depends on it). Pass exactly:
   - session ID
   - absolute path of `analyze-transcript.mjs` (under this skill's `scripts/`)
   - slug, parent slug (or "없음"), and the session's 목적 (or "미등록 세션" + the user's label)
   - absolute output path from step 3
   - absolute path of the auto-memory directory (`~/.claude/projects/<project>/memory/`) and of the repo's `CLAUDE.md`, so it can tell "missing rule" apart from "rule existed but wasn't followed"

5. **Show the result**: the report path plus the agent's short summary (top 3 findings, estimated reducible share). Don't paste the full report into the chat. End with a one-liner reminding that the token-saving session can pick up everything under `.claude/worklog/session-reviews/` with `상태: 미처리`.

## Guardrails

- Diagnosis only. Never edit memory, CLAUDE.md, hooks, settings, or skills from this skill, even if a fix looks trivial — the user deliberately batches those into a separate session.
- Never review a different session's transcript by "most recently modified" guessing — wrong-session reports are worse than none.
- The review reflects the transcript up to the moment it runs; the `/session-review` turn itself is excluded from the findings.
