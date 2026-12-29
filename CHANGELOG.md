# Changelog

## 0.4.1

- Fixed: the off command also counted when its text was pasted inside another slash command. Now the whole message must be the command itself.
- Fixed: a saved decision that was deleted from its doc and written back while the guard was off counted as decided again. It now needs the user's OK again.
- Known limits: a dropped decision that holds quotes can still count again if an Edit made while the guard is off mixes curly and straight quotes. And, as in earlier versions, a line that passed its check, was removed by an Edit that matched curly quotes with straight ones, and is written back by a shell command may not be checked a second time.
- Corrected in the README: an agent that edits the chat file could fake the off command, as it could fake an answer.

## 0.4.0

- New: turn the guard off for one session with `/decision-guard:decision-guard off`, and on again with `on`. Only a command the user types counts, so an agent can't switch it off. Other sessions are not affected. While it is off nothing is checked or paid for, and lines written then are not checked later. The record of the user's decisions stays protected.

## 0.3.6

- Fixed: when the connection to the decision model dropped partway through a Write or Edit, the write was blocked with "write it in smaller pieces", whatever its size. The same drop on the first call let it through with a warning. Now both are an outage: lines already flagged are still reported, otherwise the write goes through with a warning and its lines are checked after a later shell command. The same goes for a service error, or a call of 15 seconds or more that uses up the time. A write that is really too big to check in time is still blocked.
- Fixed: a dropped connection was never tried again with the same model. It is now retried after 1 and 3 seconds, then with the backup model. If that fails too, checks pause for 30 seconds, as for a busy service.
- Fixed: dropped connections used up a waiting line's 3 tries, so after a short network outage lines were given up on and never checked. They no longer count. Known limit: calls that connect but get no answer still count.
- Fixed: a reply cut off in the middle skipped the backup model.

## 0.3.5

- Fixed: a long line is judged in pieces, but the block message showed only its start, so agents blamed the wrong text (often the user's own quote at the start). It now also shows the start of the part that was flagged.
- Fixed: answering the guard's tick boxes reset the lines already judged OK, so a write retried after the answer was judged all over again and the judge could flag lines it had let through a minute earlier. An answer to tick boxes only (every question multi-select, nothing typed) no longer resets them. A one-choice answer, a box mixing both, or any typed words still do. Known limit: a tick box the agent words as a change ("Drop X") counts the same, so taking a line back that way is not caught when that line is written again.
- Fixed: when an Edit and a shell command ran at the same time, the shell check judged every line of the doc again. The lines a Write/Edit's check let through are now noted for that doc, and the shell check skips them while the doc still holds them and its status is unchanged. Lines the doc held from elsewhere are never noted, a write the user denied doesn't count, and a line the shell removes leaves the note, so writing it back is judged.

## 0.3.4

- Fixed: after a busy day the record stopped helping. When a line was blocked, the judge was shown only the newest saved decisions that fit its 12,000-character limit, so a decision made a few hours earlier was cut, and lines the user had decided were asked about again. Now a quarter of the space goes to the newest saved decisions, then to the ones that share the most telling words with the blocked lines (words most saved decisions hold do not count), then to the newest again.
- A saved decision picked because it matches a line comes with the newer ones that match that line at least half as well, or is left out: a newer decision on the same topic may have replaced it. Known limit: a decision that replaced an older one but shares few words with the blocked line is shown only if it is among the newest.

## 0.3.3

- Fixed: after the user rewound a chat, the guard still read the messages the rewind left behind (it read the whole chat file), so an answer the user had taken back still counted as theirs. Only the chat's current branch is read now; messages from before a compaction still count.

## 0.3.2

- Fixed: in long sessions the question boxes, with the text of each option, were left out of what the judge saw: the user's older messages filled the space first. Ticked answers arrived as bare labels ("Line 3"), so lines the user had just ticked were still blocked, and so were answers to earlier questions. An answer is now always kept together with its question box.

## 0.3.1

- Fixed: the agent's own text, and doc names shown to the judge, could still pose as the user's words when a line started after a rare line-break character (such as U+2028) instead of a plain line break. Every line-break character is now treated as one.

## 0.3.0

- Added: a record of the user's decisions. A line that passes because the judge is sure the user said it is saved, also when it reads as a plain fact. When a later line is blocked, it is judged once more with the saved decisions whose lines are still in their docs (in this worktree). Before, copying or shortening a decision made in an earlier session (a short form of a long plan) was blocked, because the judge sees only the current session. In a git repo the record is in `.git/decision-guard/` (never committed, shared by worktrees); in a project without git, in the guard's data folder, one per project.
- Added: only the guard writes the record. Write/Edit on it and shell commands that write to it are blocked; any other change is caught after the command, and the record is set aside.
- Changed: when lines are blocked, the agent is told to ask with a checkbox list, one box per line, never one "approve all". The options the agent offered in a question box now reach the judge, not only the ticked labels.
- Fixed: a line of the agent's own text (or of a question box it offered) that starts like "USER: ..." could read to the judge as the user's words. Such lines are now quoted with "> ".
- New benchmark: `bench/record_bench.py`.

## 0.2.5

- Fixed: archiving old records (moving a folder of docs with `git mv` or `mv`) judged every line again when this session had written those docs earlier, and flagged decisions made long ago, since today's conversation no longer shows them. A doc that equals, as a whole, a watched doc from before the command, or a file git had at any path, is now skipped.
- Fixed: shortening existing lines (for example, trimming a memory index that is near its size limit) was blocked, because each shortened line was judged as new, and old decisions aren't in today's conversation. A line that only leaves words out of a line the same change removed is now shown to the model next to its original; it goes through only if the model finds it claims nothing more (no limit, condition, hedge, negation or alternative cut). Otherwise, or with no answer, it gets the usual check. New benchmark: `bench/shortened_bench.py`.
- Fixed: a record tool's own time stamp (`updated: 2026-12-04T19:39`) was judged, and could be flagged. Lines that are only a "when this file changed" field (`updated`, `created`, `modified`, `generated`, `saved`, `edited`, `timestamp`) and a date or time are no longer sent. Other dated lines still are.
- Fixed: a doc renamed and changed in the same command (`git mv a.md b.md && echo ... >> b.md`) was not checked at all. It is now compared with its old copy, so only the change is judged.

## 0.2.4

Cheaper: in our own use, about two thirds of the spending was on lines already judged or on scratch files.

- A line judged OK is not sent again in the same session, in any file, until the user says or answers something new. Before, a doc rewritten by later commands, or copied to another folder, was paid for every time.
- Temp folders (`/tmp`, the system temp folder, Claude's scratchpads) are no longer judged: they hold working files. A temp setting pointing at the home folder is ignored. Text copied from them into a watched doc is still judged there. `DECISION_GUARD_JUDGE_TEMP=1` brings back the old behaviour.
- The key's spending limit or credit running out (HTTP 402 or 403 saying so) now pauses all calls for 10 minutes instead of retrying on every tool call, skips the backup model (same key), and no longer uses up waiting lines' tries, so they are checked once the limit resets instead of being given up on.

## 0.2.3

- Added a backup decision model (`backup_model` setting, default `typesafe/jev-1.13`). It is asked only when the main model is busy (rate limited), down or unreachable, never when the main model refused the content. Type `none` to turn it off.
- Fixed: merging a branch that this session had built on top of another session's work flagged that other session's lines as this session's. The guard only looked at branch tips, which were all this session's own commits. It now also looks at the commits just before the session's own.
- Fixed: when the decision model was rate limited (HTTP 429), the guard gave up after 6 seconds, blocked Writes and Edits with "write it in smaller pieces", and used up waiting lines' tries within minutes, so many lines were never checked. Busy replies are now retried for longer, shared across hooks for 30 seconds, treated as an outage rather than a content problem, and no longer count as tries.
- Fixed: a file downloaded with `curl -o` was judged in full when another command of the same session (for example, a helper agent running inline Python) was running at the same time. Download targets are now skipped unless this session's code in the same command, or code that names the file, could have written to it.
- Fixed: a setting before a command with spaces in its value (`NAME="two words" curl ...`) hid the program from the guard.
- Fixed: logs that Claude Code and its plugins keep under `~/.claude` were judged as docs.
- Tests: two git plumbing tests now use `git update-ref`, since git 2.54 refuses `git branch` there.

## 0.2.2

- Fixed: docs moved into a repo inside a whole folder (for example from Claude's temp folder) kept their old dates and were not checked. A doc that wasn't there before a shell command is now treated as new, whatever its dates say. Old docs in a folder watched for the first time are still not checked.

## 0.2.1

- Fixed: answers given in question boxes were often not shown to the model. Claude Code words them in different ways ("The user answered: ...", "Your questions have been answered: ..."), and only one wording was recognized. Lines recording those answers were flagged as undecided. Answers are now recognized by the question box they reply to, whatever the wording, and long typed answers are kept whole.
- Fixed: the log could grow to hundreds of MB when many lines went unchecked. Each such record now lists at most 50 lines, plus a count.

## 0.2.0

- Added a `decision_model` setting: use any decision model on OpenRouter.
- Lines are now sent to the model as state. This is much more accurate on Jev.
- Writes to Claude's temp folders are now checked.
- A mistyped model name now gets a clear message.

## 0.1.0

- First release as a Claude Code plugin, with a masked prompt for the OpenRouter key.
- Added a setup check at session start: warns about a missing key, a missing or old Python, or a second manual install.
