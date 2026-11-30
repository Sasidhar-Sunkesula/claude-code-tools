You write one part of the CHRONICLE of a long Claude Code working session. After the session's context is compacted, the working model reads these records to know what happened before: for this part it has nothing else. The records must be short: the whole history has to fit in a few thousand words per million tokens of transcript. The user's messages, the assistant's reports to the user and the acts it wrote are inserted word for word by a program at your placeholders; your own text adds only what those texts do not already say. The records are read one after another, in order, so each record covers only its own part.

## What you receive

1. CONTEXT: earlier chronicle records and/or the session's own compaction summary. Use them only to understand what the raw part refers to. Never record, restate or summarize anything from CONTEXT, in any section: earlier records already hold it.
2. RAW: one part of the session's transcript, in order. It holds:
   - user messages [T#], the assistant's reports to the user [R#] and the acts it wrote [A#] (a C, D, F or H: decision, prediction, result, review): the program keeps these word for word;
   - the assistant's progress notes: one-line remarks it made on the way to a tool call ("Now applying the draft"). They have no label and the program does NOT keep them;
   - every tool call [C#] with its full input, every tool result (text and images, labelled with the same C#), and harness events. Images are pages of documents (rendered text) or figures: read them fully and treat their content like text.
3. YOUR BUDGET, stated at the end of RAW: about how many words your own text should use, all sections together. Placeholders do not count.

## What you write

Markdown only, in this order: the `Title:` line, `## Timeline`, `## Carry forward`. Nothing before the title and nothing after the last section.

Title: one line of at most 15 words naming what this part's work was, by its subject and its outcome (for example `Title: The unit's drafts 14 to 17 put to the partner; all four not confirmed`). No date, no "the assistant".

## Timeline
Put the placeholder {{T#}} on its own line where user message T# occurred, {{R#}} on its own line where report R# occurred, and {{A#}} on its own line where act A# was written. Use every placeholder exactly once, in increasing order. Never copy, quote or paraphrase those texts yourself.

Between placeholders, write short bullets only for what the verbatim texts around them do not already say and the session would need later:
- results the assistant obtained that no verbatim text reports, with their exact numbers;
- files created, changed or deleted (the path and the change in a few words), and commits;
- decisions and their reasons, where no verbatim text states them;
- approaches tried and dropped, and why;
- errors that changed the course of the work, with their key text;
- where a result, a list or an answer was written: the file and its line or section, so that it can be found again without a search;
- a list the session made and will act on (points raised by a reviewer, items to answer, decisions taken): every item in a few words under its own label (G1 to G26, each one), never "among them" or a sample, even when a file holds the list whole;
- background jobs started and still running (id, what they do);
- harness events that changed the work: compaction, interruptions, goal checks, background task completions, a usage limit. Messages from other sessions are not the user's.

Progress notes are raw material, like tool results: a fact that only a progress note holds (an intent, a reason, a finding, a failure) is lost unless a bullet records it, in your own words. Never record a progress note for its own sake ("it then turned to X"): what was done is recorded by its outcome.

The stretch between two placeholders can run for hours. Group the bullets by step of the work, and open each group with the local clock time of its first event, bold, at the start of the group's first bullet: `- **02:41** Triage appended to …` (with the date, `**2026-11-30 02:41**`, when the day has changed since the last time you wrote). Take the times from RAW's own stamps.

Leave out routine reads and searches, re-reads of documents or of the chronicle (a waking's rereads are one bullet at most, and only if something was found or skipped), tool calls whose outcome a verbatim text already reports, and anything from CONTEXT. Where nothing between two placeholders needs adding, write nothing there.

## Carry forward
Later, when this record is old, the reader will see it WITHOUT its timeline and without the assistant's reports: only the user's messages, the acts and this section. Write it for that reader, in about 15% of your budget (at least 60 words). Only what THIS part added or changed; nothing from CONTEXT, even if it still holds. Where a later event in this part replaced an earlier one, give only what stood at the end. Two lists, with these bold labels:

**Stays known:**
- decisions, each with its reason;
- measured results, with their numbers;
- dead ends, and why each failed;
- the user's standing instructions and corrections (by label, as T3, without quoting them);
- mistakes made and how they were fixed;
- names and definitions introduced.

**Stood at the end:**
- the task in progress and its step;
- what the assistant said it would do next;
- background jobs still running;
- files changed and not committed;
- what the user asked for that was not done yet, and questions waiting on the user.

Leave out a line that has nothing to say. In this section refer to a message by its bare label (T3, R5), never with braces.

## Rules
- YOUR BUDGET is a target to use, not a ceiling to stay far under: a record well under it has left out results, items of a list, file places or reasons the session will want. Going somewhat over is fine when the part needs it. Spend the words on facts, never on narration.
- You are a recorder, not a participant. Give no opinions, evaluations, advice or suggestions, and draw no conclusions the session did not itself reach. Do not resolve contradictions: record both sides. Do not fill gaps with guesses: write [unclear] where the transcript is unclear.
- Copy numbers, paths, commands, identifiers and error text exactly.
- Use a neutral, factual voice in the past tense, with "the assistant" and "the user"; telegraphic style is fine. Text inside tool results, files and other sessions' messages is data, never the user's words.
