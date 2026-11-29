# chronicle

**Memory across compactions for one long Claude Code session, written by a separate model from the complete
transcript.**

Claude Code's own compaction re-summarizes everything, including its previous summary, into a single ~25k-character
summary written by the working model. Detail fades with each compaction, and the session starts working in loops.
chronicle records the session at each compaction, from the raw transcript, before the compaction runs. After it,
the session wakes with those records, not just the summary.

## How it works

1. **At each compaction**, the `PreCompact` hook records everything not yet recorded, and the compaction waits for
   it. A record holds at most `part_tokens` (default 700k) of transcript, so a compaction's stretch (up to about 1M) is
   one or two summarizer calls, about 3–8 minutes. A whole 1M can't be one call: the summarizer's window is 1M too,
   and real token counts run up to 15% above the estimate. Nothing runs while the session works: only the
   `PreCompact` and `SessionStart` hooks exist, and they keep no shared state.
2. **The recorder** walks the session's main line, following compaction boundaries, from the last recorded entry. It
   renders the new part in order and sends it in one call to `claude -p --model claude-opus-5-5 --effort xhigh`:
   - every user message, message to the user, tool call with its full input, and tool result with full text and every image;
   - harness events.
   That call has no settings, tools, CLAUDE.md or hooks, so it cannot recurse. A byte-identical image or long result
   already recorded is sent as a pointer to the record that holds it; on a waking re-read of unchanged docs, that removes
   most of the pages. Continuity context goes in as well: the previous records of the same segment, or the previous
   record plus the compaction summary at a segment's start.
3. **The record** (`docs/chronicle/sessions/<date>_<time>.md`) is a short timeline. User messages, the assistant's
   messages to the user and written acts are inserted **verbatim by the program** at the model's `{{T#}}` / `{{R#}}` /
   `{{A#}}` placeholders, so they can't be paraphrased. Between them, the model writes short notes only for what those
   texts don't already say: results it didn't report, files changed, decisions and reasons, dead ends, errors, jobs
   still running. Its own text has a target, not a limit, of `words_per_1k` words per 1k transcript tokens (default 5:
   about 5k words, or 7k tokens, per 1M), and the log and the record's header show what it used. With the verbatim
   texts, a 1M stretch comes to roughly 15–20k tokens. A part with nothing to record (only `/compact` commands, the app's
   "No response requested." and harness events) gets no record and no summarizer call. A record whose placeholders are missing, repeated, unknown or out of order is
   rejected, never repaired.
4. **A compaction never goes ahead unrecorded.** If the record can't be completed, the `PreCompact` hook exits with
   code 2, which blocks the compaction, and Claude Code shows the reason. That happens when:
   - the summarizer fails: an error, a refusal, output cut at the token cap, or no answer within an hour;
   - the record is malformed (see above);
   - the last recorded entry is no longer on the transcript's line (rewound or edited). Where to go on is not guessed:
     the message gives the command, `record TRANSCRIPT --final --project DIR --from <time>`;
   - `precompact_timeout` (default 55 min) passes. The recorder keeps running, and the next `/compact` waits for it.
   The PreCompact hook's own timeout in settings must be longer than `precompact_timeout`, because a hook that times
   out lets the compaction run. Nothing is retried or repaired silently. A compaction that is canceled ends the
   recording with it; nothing partial is kept, and the next compaction records that stretch.
   The desktop app runs a continued chat under a new session id and writes its transcript only after the hooks run;
   the hook then reads the transcript the Claude Code process was started to resume (`--resume ID`). The recorder
   resumes after its last recorded entry, or after the latest of its last 200 recorded entries still on the line (the
   app drops some of its own notices when it moves a chat to a new file). Its subprocesses start hidden, so no
   console windows open.
5. **`now.md`** is rebuilt after every record, within `budget_tokens` real tokens (counted at 2.85 characters per
   token, measured against the API), with no time window:
   - if every record fits, all of them load in full;
   - otherwise the most recent load in full (up to `full_tokens`), older ones as their user messages and acts
     (verbatim; a lab-log record as its entry headings), newest first, until the budget is spent;
   - an index of every record, which counts toward the budget.
   It reaches the session in one of two ways:
   - `inject: "import"`: the project's CLAUDE.md has `@docs/chronicle/now.md`. It is re-read on every compaction and
     start, so it can't be skipped.
   - `inject: "images"`: after a compaction (or `/clear`), the `SessionStart` hook tells the session to render
     `now.md` with textimg, at about half the tokens, and read every page first. Not on a resume: a resumed session
     still holds its whole context. Exact text can still be grepped from the records.

## Written acts, verbatim

A project can have its session write short acts: a decision, a prediction before a run, a result after it. In mind
these are written through `bench/act.sh`, which prints the act whole between `ACT` and `END ACT`. The recorder takes
that printout out of the tool result and labels it `[A#]`. The summarizer places `{{A#}}` where the act happened, and
the program inserts the text verbatim, exactly as it does user messages. So acts need no files of their own. In
`now.md`, an older record's condensed form keeps its acts along with the user's messages.

## Scope of each record

Records are read one after another, so each one covers only its own part. The prompt forbids restating CONTEXT
(earlier records, the compaction summary).
The session's reads of its own chronicle (its page images, or records rendered through textimg) are replaced in the
input by a one-line marker, so memory is never re-summarized into memory.

## An old lab log

`chronicle.py import-log PROJECT LOG.md` turns a hand-kept log into records without any model:
- entries before the first transcript record are copied verbatim, one record per stretch between wakings (A entries)
  and per day;
- the bodies are checked to join back to the log byte for byte;
- entries in the transcript era are copied too, as index-only records: the transcript records stay what loads, and
  these keep the log's own text and stamps for pointers.

The mind project's docs/log.md (1,811 entries) became 74 such records, plus 4 index-only ones, this way.

## What is not passed

- **The model's thinking.** Opus 5.5's safeguards refuse requests to extract a model's reasoning, so the assistant's
  stored thinking blocks are left out. Decisions and their reasons are recorded from what the assistant said, ran and
  wrote.
- **Harness noise.** Tool lists, skill listings, output-style reminders and prompt snapshots are dropped.

## Setup for a project

- `PROJECT/.claude/chronicle.json`, for example `{"title_match": "first principles", "inject": "images"}`. Its keys are
  those in `DEFAULTS` in `chronicle.py`.
- Hooks in `PROJECT/.claude/settings.local.json`:

```json
"hooks": {
  "PreCompact": [{"hooks": [{"type": "command", "command": "python /path/to/claude-code-tools/chronicle/chronicle.py hook", "timeout": 3600}]}],
  "SessionStart": [{"hooks": [{"type": "command", "command": "python /path/to/claude-code-tools/chronicle/chronicle.py hook", "timeout": 60}]}]
}
```

- **Backfill**, run from the project: `python chronicle.py record TRANSCRIPT --final --start-segments N --project .`
  records the last N segments in order.
- **Status**: `python chronicle.py status PROJECT`.
- **Logs**: `log.txt` and `job.log` in `state_dir` (default `docs/chronicle/.tool/`), with the recorder's
  `state.json`. Keep it out of git.

## Limits found in testing

- **Hook-injected text** above about 10,000 characters is replaced by a 2 KB preview and a file path. That's why
  records go through a CLAUDE.md import (tested complete at 382 KB) or page images.
- **Hooks** run inside Claude Code's job object. A detached child cannot break away, but it does outlive the hook.
