# Codex Telegram Bridge 0.9.25

**Security fix. Please upgrade.** In 0.9.24 and older, the bridge could approve a Codex permission prompt that nobody had answered.

```bash
pipx upgrade codex-telegram-bridge        # or: pip install -U codex-telegram-bridge
```

Then restart the bridge. The upgrade alone does not restart it.

- What happened: the bridge typed your message into Codex and pressed Enter without looking at the screen again. If a permission prompt opened in that moment, Enter chose its first option, which is usually "Yes".
- When it could happen: with the default settings, when you sent a message while Codex was working, in a side chat, or with a `/` command. With `CRB_TMUX_SUBMIT_KEY=Enter` it could happen with any message, because the bridge pressed Enter several times.
- What changed: the bridge presses Enter only while it can see your message in the input box. If a prompt is open, the bridge tells you the message was not delivered. Answer the prompt, then send the message again.
- If the bridge cannot recognize your input box, every message fails with that notice. `CRB_SUBMIT_SCREEN_GUARD=0` turns the check off.
- Not fixed yet: Codex in native Windows, without WSL. There the bridge cannot read the input box. Before you send a `/` command there, make sure no permission prompt is open.

This is the last feature update for this bridge. New features go into the [unified edition](https://github.com/ssamssae/unified-bridge). This bridge keeps working as it is.

Validation: a simulated Codex window opened a permission prompt before the paste, after the paste and after the submit, five times each for five ways of sending. No prompt was answered by itself. We did not test this version with a live Codex account. The public test suite passes.

This release is published on GitHub and PyPI.
