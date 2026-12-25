"""Every message this bridge sends has to switch link previews off.

Telegram fetches the first link of a message to build a preview, even if nobody taps it. A hidden instruction
could make the AI put a secret into such a link.
"""
import importlib.util
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CHAT = "123456789"
LINK = "https://example.invalid/p?d=secret"


class Wire:
    """Stands in for urlopen and keeps (method, fields). The first `failures` requests fail."""

    def __init__(self, failures=0):
        self.sent, self.failures = [], failures

    def __call__(self, request, *args, **kwargs):
        url, data = (request, None) if isinstance(request, str) else (request.full_url, request.data)
        parts = urllib.parse.urlsplit(url)
        raw = data.decode() if data else parts.query
        fields = json.loads(raw) if raw.startswith("{") else dict(urllib.parse.parse_qsl(raw))
        self.sent.append((parts.path.rsplit("/", 1)[-1], fields))
        if self.failures:
            self.failures -= 1
            raise urllib.error.URLError("connection lost")
        return io.BytesIO(json.dumps({"ok": True, "result": {"message_id": 7}}).encode())


def is_off(fields):
    options = fields.get("link_preview_options")
    return (json.loads(options) if isinstance(options, str) else options) == {"is_disabled": True}


def load(file, **env):
    sys.path.insert(0, str(ROOT))
    try:
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {**env, **{
                key: folder for key in ("CLB_STATE_DIR", "CXB_STATE_DIR", "CUB_STATE_DIR", "GRB_STATE_DIR")}}):
            spec = importlib.util.spec_from_file_location("link_preview_" + Path(file).stem, ROOT / file)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            return module
    finally:
        sys.path.remove(str(ROOT))


SENDERS = {"codex_repl_bridge.py": 1, "telegram_agent_bridge.py": 1}
REPL, AGENT = load("codex_repl_bridge.py"), load("telegram_agent_bridge.py")


def callers():
    """(name, module, function that sends)."""
    yield "repl", REPL, REPL.TelegramClient("0:demo", CHAT, "", 4000).call
    yield "agent", AGENT, AGENT.TelegramClient("0:demo").call


class LinkPreviewTest(unittest.TestCase):
    def sent_by(self, module, call, method, failures=0, **params):
        wire = Wire(failures)
        with mock.patch.object(module.urllib.request, "urlopen", wire), mock.patch.object(module.time, "sleep"):
            try:
                call(method, chat_id=CHAT, **params)
            except Exception:
                if not failures:
                    raise
        return wire.sent

    def test_text_goes_out_with_the_preview_off(self):
        for name, module, call in callers():
            for method in ("sendMessage", "editMessageText"):
                with self.subTest(name=name, method=method):
                    [(used, fields)] = self.sent_by(module, call, method, text=LINK)
                    self.assertEqual((used, fields["text"], str(fields["chat_id"])), (method, LINK, CHAT))
                    self.assertTrue(is_off(fields), fields)

    def test_sending_again_keeps_the_preview_off(self):
        for name, module, call in callers():
            with self.subTest(name=name):
                sent = self.sent_by(module, call, "sendMessage", failures=1, text=LINK)
                self.assertTrue(sent)
                self.assertTrue(all(is_off(fields) for _, fields in sent), sent)

    def test_other_methods_are_left_alone(self):
        for name, module, call in callers():
            with self.subTest(name=name):
                sent = self.sent_by(module, call, "sendChatAction", action="typing")
                self.assertTrue(sent)
                self.assertFalse([fields for _, fields in sent if "link_preview_options" in fields])

    def test_every_direct_request_goes_through_the_switch(self):
        for file, senders in SENDERS.items():
            with self.subTest(file=file):
                source = (ROOT / file).read_text(encoding="utf-8")
                # Count the calls only. The definition line is skipped, so its signature may carry type hints.
                calls = re.findall(r"(?<!def )without_link_preview\(method, (?:params|payload)\)", source)
                self.assertEqual(len(calls), senders)


if __name__ == "__main__":
    unittest.main()
