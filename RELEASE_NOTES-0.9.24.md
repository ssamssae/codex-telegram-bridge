# Codex Telegram Bridge 0.9.24

- Link previews are now off in every message the bridge sends. Telegram no longer opens a link in an answer on its own. Links still work.
- Why: Telegram opens a link in a message to build the preview, even if nobody taps it. If a page or file the AI reads hides an instruction, it could make the AI put a secret into a link in its answer, and that request alone could leak it.
- The option goes on every new message and every edit in both bridges, `codex_repl_bridge.py` and `telegram_agent_bridge.py`, also when they send again after a failure. The preview card under a message is gone. Photos and files look the same.

Validation: the public test suite (438 tests on Python 3.14) with four new tests, which check the request that leaves the bridge, and mutation probes that remove the option in each bridge and see those tests fail.

This release is published on GitHub and PyPI. It does not restart an installed bridge.
