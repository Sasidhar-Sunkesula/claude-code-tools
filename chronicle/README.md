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
3. **The record** (`docs/chronicle/sessions/<date>_<time>.md`) has a title, a timeline and a carry-forward list.
   - **Verbatim, by the program.** User messages, the assistant's reports to the user and written acts are inserted at
     the model's `{{T#}}` / `{{R#}}` / `{{A#}}` placeholders, so they can't be paraphrased.
   - **A report, not a progress note.** A report is what the assistant said when it stopped (its message did not end
     in a tool call), or anything it said at length (`progress_chars`, default 600). A short text said on the way to a
     tool call ("Now applying the draft") is a progress note: it goes to the summarizer as raw material and is not
     kept. Measured on one session's ten days: 429 such notes, all under 300 characters, against 58 reports; kept
     verbatim they were 90% of the "messages to the user" and a fifth of the record, and each restated what the note
     beneath it said. The app's own lines in the assistant's place (a usage limit, "Prompt is too long") are events.
   - **Notes.** Between the verbatim texts the model writes short notes only for what those texts don't already say:
     results not reported, files changed and where a result was written (file and line), decisions and reasons, dead
     ends, errors, jobs still running, every item of a list the session will act on. Each group of notes opens with
     its clock time, since a stretch between two reports can run for hours.
   - **Carry forward.** The record ends with what the part added that must stay known (decisions with reasons,
     results, dead ends, standing instructions, mistakes) and where the work stood at its end (the step in progress,
     what was to come next, what the user asked that was not done). This is what remains of the model's text when the
     record grows old (see `now.md`).
   - **Title.** One line naming the part's work; it heads the record and is its line in the index.

   The model's own text has a target, not a limit, of `words_per_1k` words per 1k transcript tokens (default 6:
   about 6k words, or 8k tokens, per 1M), and the log and the record's header show what it used. With the verbatim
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
   app drops a few entries when it moves a chat to a new file: its own notices, and at times the last tool call or
   the last user message of the old file; what the new file's line does not hold is not recorded). Its subprocesses
   start hidden, so no console windows open.
5. **`now.md`** is rebuilt after every record, within `budget_tokens` real tokens (counted at 2.85 characters per
   token, measured against the API), with no time window:
   - if every record fits, all of them load in full;
   - otherwise the most recent load in full (up to `full_tokens`), older ones as their user messages and acts
     (verbatim) and their Carry forward (a lab-log record as its entry headings, less the wakings and rereads),
     newest first, until the budget is spent;
   - an index of every record, which counts toward the budget.
   It reaches the session in one of two ways:
   - `inject: "import"`: the project's CLAUDE.md has `@docs/chronicle/now.md`. It is re-read on every compaction and
     start, so it can't be skipped.
   - `inject: "images"`: after a compaction (or `/clear`), the `SessionStart` hook tells the session to render
     `now.md` with textimg, at about half the tokens, and read every page first. Not on a resume: a resumed session
     still holds its whole context. Exact text can still be grepped from the records.

## Written acts, verbatim

A project can have its session write short acts: a decision, a prediction before a run, a result after it. In mind
these are written through `bench/act.sh`, which saves the act whole to `acts_dir` (default `<state_dir>/acts/`, as
`YYYY-MM-DD_HHMM_L.md`, named by the act's stamp) and prints it between `ACT <stamp> <letter>` and `END ACT`. The
recorder labels it `[A#]`, the summarizer places `{{A#}}` where the act happened, and the program inserts the text
verbatim, exactly as it does user messages. In `now.md`, an older record's condensed form keeps its acts along with
the user's messages.

The saved file is the source, not the printout: a session cuts the printout for its own screen
(`bash bench/act.sh C 2>&1 | tail -3`), and in mind 20 of the first 21 acts reached the records as a first line or
not at all for that reason. The recorder finds an act three ways, in this order:
- the result of an act command shows the act's first line: the file of that stamp;
- it shows only `END ACT`: the unused file stamped nearest the result's own time (within two minutes);
- no result placed it (the app dropped the command's entries when it moved the chat to a new transcript file): any
  saved act stamped inside the part is put in at its stamp, with a note.
Where no file was saved, a printout whole between the two marker lines is used, as before.

## Writing records again

`chronicle.py rerecord PROJECT_DIR TRANSCRIPTS_DIR [--only FILE ...]` writes existing transcript records again, in
place, after a change to the recorder or its prompt. Each record keeps its file name and its entry range (its header's
`Entries A … B`); the transcript is the newest file in TRANSCRIPTS_DIR that holds both, and the run stops if the
entries found do not match the record's own counts of user messages, tool calls and images. A record that fails
stays as it was. It holds the recorder's lock, so a compaction waits for it: run long batches in halves.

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
