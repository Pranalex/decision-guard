---
name: decision-guard
description: Turn the decision guard on or off for this session only. The user types the command with `on` or `off`.
argument-hint: on | off
disable-model-invocation: true
---
The decision guard reads this command itself from the user's message; you do nothing to apply it.

Reply with one line only:
- `off`: "Decision guard is off for this session. Use the same command with `on` to turn it back on."
- `on`: "Decision guard is on for this session."
- anything else: "Use the command with `on` or `off`. It is on unless turned off."
