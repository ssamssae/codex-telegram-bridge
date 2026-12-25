#!/usr/bin/env python3
"""Telegram bridge for a visible Codex REPL.

The default transport targets the existing `cx` / `tmux -L codex` REPL. An
opt-in native Windows transport talks to a foreground bridge-owned ConPTY host.

- Telegram text is pasted into the visible Codex TUI.
- Main-thread final answers are read from Codex's JSONL session file.
- Ephemeral /btw replies use a separately owned, completed-pane mirror.
- Answers typed directly in the REPL are mirrored to Telegram too.

There is no supported late-attach input API for an arbitrary Codex TUI. The
tmux transport attaches only to its configured pane; the native host launches
and owns its child. The /btw fallback is scoped to this transport's pane.
"""

from __future__ import annotations

import glob
import hashlib
import json
import mimetypes
import os
import re
import secrets
import signal
import sqlite3
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

_SCRIPTS_DIR = str(Path(__file__).resolve().parent)
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)
import bridge_flow_progress as _flow_progress  # noqa: E402
from bridge_public_text import strip_memory_citation  # noqa: E402
from bridge_i18n import Language, translate  # noqa: E402
from codex_async_questions import (
    AsyncQuestions, QuestionNotSubmitted, UnsupportedChoiceAnswer, freeform_editor, PREFIX as ASYNC_QUESTION_PREFIX,
    QUEUED_INPUTS_TITLE, QUEUED_INPUTS_LEGACY_TITLE, QUEUED_INPUTS_HEADER_RE, QUEUED_INPUTS_FOOTER_RE,
    EDITOR_SUBMIT_HINT_RE, EDITOR_SUBMIT_SKIP_HINT_RE, EMPTY_ANSWER_HINT_RE, is_other_label,
)
from codex_side_reply import SideReplyMirror, latest_completed_side_reply, is_side_screen, prompt_key  # noqa: E402

try:
    import fcntl
except ImportError:  # Native Windows uses the ConPTY transport and host queue.
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # POSIX — fcntl path above is authoritative.
    msvcrt = None  # type: ignore[assignment]


def lock_handle_nb(handle) -> None:
    """Exclusive non-blocking OS file lock; BlockingIOError if already held.

    Both backends keep the singleton invariant the pid-lock flock guard relies
    on: the kernel drops the lock when the owning process dies, so a stale pid
    can never wedge restarts (issues/2026-06-26-codex-bridge-stale-pid-loop.md).
    """
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return
    if msvcrt is not None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise BlockingIOError(str(exc)) from exc
        return
    raise RuntimeError("no OS file-lock backend available (fcntl/msvcrt)")


def unlock_handle(handle) -> None:
    if fcntl is not None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return
    if msvcrt is not None:
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


HOME = Path.home()
KST = timezone(timedelta(hours=9), "KST")
# mesh_send.py can spend 30s in three requests plus 3s in default backoff.
DEFAULT_BRIDGE_MESH_SEND_TIMEOUT = 35.0
NODE_EMOJI_LINES = {"\U0001f34e", "\U0001f3ed", "\U0001fa9f", "\U0001f5a5", "\U0001f4bb", "\U0001f916"}


def is_private_chat_id(chat_id: object) -> bool:
    try:
        return int(str(chat_id).strip()) > 0
    except (TypeError, ValueError):
        return False


def strip_leading_emoji_decoration(text: str) -> str:
    value = (text or "").lstrip()
    index = 0
    seen_decoration = False
    while index < len(value):
        codepoint = ord(value[index])
        if (
            0x1F1E6 <= codepoint <= 0x1F1FF
            or 0x1F300 <= codepoint <= 0x1FAFF
            or 0x2190 <= codepoint <= 0x2BFF
            or 0x1F3FB <= codepoint <= 0x1F3FF
            or codepoint in {0x200D, 0xFE0E, 0xFE0F}
        ):
            seen_decoration = True
            index += 1
            continue
        if seen_decoration and value[index].isspace():
            index += 1
            continue
        break
    return value[index:].lstrip() if seen_decoration else value
REASONING_HEADER = "\U0001f9e0 코덱스 사고"
REASONING_MIRROR_LIMIT = 3500
# T-260728-076: 클로드 브릿지의 사고 미러 표시 수리 2건을 쌍둥이에 맞춘다.
#   원본 = T-260728-095(마커 raw 유출) + T-260728-100(볼드 별표 평문화).
#   두 브릿지의 미러는 같은 화면(사용자 폰)에 같은 모양으로 나가야 하므로 표시
#   규칙은 런타임 휴면 여부와 무관하게 동일해야 한다.
# TAG_RE = 완전한 태그(열기·닫기·공백 변종). 안의 문구는 사고 내용이라 남긴다.
# TAIL_RE = 초안이 잘려 닫는 '>' 가 없는 파편 — 줄 끝까지 걷어낸다.
#   반드시 TAG_RE 부터다: TAIL_RE 를 먼저 물리면 `<추천답변 …>초안</추천답변>` 한 줄에서
#   초안 본문까지 통째로 먹는다.
SUGGESTED_REPLY_MARKER_TAG_RE = re.compile(r"<\s*/?\s*추천답변(?:\s[^>\r\n]*)?\s*>")
SUGGESTED_REPLY_MARKER_TAIL_RE = re.compile(r"<\s*/?\s*추천답변[^\r\n]*")
# 미러는 parse_mode 없이 sendMessage 로 나가므로 `**볼드**` 가 별표째 글자로 보인다.
#   파스모드를 켜는 대신 벗기는 이유 = 사고 원문은 마크다운 특수문자가 빽빽해
#   이스케이프 하나만 새도 400 이 나고 미러가 통째로 사라진다.
#   ⚠️ 홑별표는 건드리지 않는다 — 글롭(test_mesh_*·*.sh)·곱셈에 흔해 짝지어 지우면
#   사이의 본문을 통째로 먹는다.
MIRROR_BOLD_RE = re.compile(r"\*\*(?=\S)(.+?)(?<=\S)\*\*")
FLOW_MIRROR_HEADER = "⚙️ 작업 흐름"
FLOW_MIRROR_LIMIT = 1500
# T-260714-43: default-OFF flow mirror gate. The env override matches the existing public
# configuration surface; the flag file gives local REPL users Claude-bridge
# parity without changing a service definition.
FLOW_MIRROR_ENV = "CRB_FLOW_MIRROR"
FLOW_MIRROR_FLAG = os.path.expanduser("~/.config/codex-telegram-bridge/flow-mirror.on")
# Default user cards hide tools/commands/paths. Opt-in restores the previous
# detailed lines without changing the flow-mirror on/off flag.
FLOW_MIRROR_DETAIL_ENV = "CRB_FLOW_MIRROR_DETAIL"
FLOW_MIRROR_DETAIL_FLAG = os.path.expanduser("~/.config/codex-telegram-bridge/flow-mirror-detail.on")
FLOW_STAGE_READ = _flow_progress.FLOW_STAGE_READ
FLOW_STAGE_EDIT = _flow_progress.FLOW_STAGE_EDIT
FLOW_STAGE_TEST = _flow_progress.FLOW_STAGE_TEST
FLOW_STAGE_WORK = _flow_progress.FLOW_STAGE_WORK
FLOW_STAGE_WRAP = _flow_progress.FLOW_STAGE_WRAP
FLOW_EASY_STAGES = _flow_progress.FLOW_EASY_STAGES
# Turn-end footer. These are turn states, not "user goal complete".
FLOW_DONE_LABELS = dict(_flow_progress.FLOW_DONE_LABELS)
# ⚙️ 침묵구간 하트비트 (T-260727-104 — claude 브릿지 T-260727-076 의 쌍둥이).
# 카드는 이벤트가 있을 때만 렌더된다. 워커가 한 도구를 오래 도는 구간엔 이벤트가 없어 카드가
# 정지하고, 그 정지는 죽은 턴과 화면상 완전히 같다. 값은 claude 쪽과 동일하게 둔다 —
# 쌍둥이가 갈라지면 사용자가 노드마다 다른 규칙을 외워야 한다.
# T-261206-176: claude 쪽 45→60초에 맞춤(쌍둥이 상수 시험). 코덱스 엔진은 12/06 오프보딩이라 동작 영향 없음.
FLOW_HEARTBEAT_SECONDS = 60.0
# ⚠️ 상한이 안전핀이다. 무한 하트비트는 **죽은 턴이 영원히 살아있어 보이는** 정반대 사고이고,
# 원 증상보다 위험하다. 상한을 넘기면 갱신을 멈추고 카드를 얼린다(= 종전 동작).
FLOW_HEARTBEAT_MAX_TICKS = 40
FLOW_HEARTBEAT_MAX_FAILURES = 3
# Per-step line cap: each flow event is collapsed to ONE short line (claude
# parity) instead of the full multi-line narration. Keeps many steps inside one
# edit-in-place card instead of overflowing into many long messages.
FLOW_MIRROR_LINE_LIMIT = 100
# Sliding-window size: the flow card keeps only the last N step lines in ONE
# edit-in-place message (no length-based rollover to a new message). Older steps
# scroll off instead of spawning multiple long cards. (T-260628-36)
FLOW_MIRROR_WINDOW = 6


def _flow_mirror_edit_min_seconds(default: float = 1.0) -> float:
    # T-260719-028 b안 저빈도 뷰어: ConPTY 단일 경로에서 흐름 카드가 유일한 가시 창이라
    # 편집 페이싱을 런처가 env 로 늘릴 수 있게 한다 (conpty 런처 기본 5s). 0~60 클램프.
    raw = os.environ.get("CRB_FLOW_MIRROR_EDIT_MIN_SECONDS", "").strip()
    if not raw:
        return default
    try:
        return min(60.0, max(0.0, float(raw)))
    except ValueError:
        return default


FLOW_MIRROR_EDIT_MIN_SECONDS = _flow_mirror_edit_min_seconds()
FLOW_MIRROR_SCREEN_CAPTURE_LINES = 120
FLOW_MIRROR_SCREEN_FALLBACK_SECONDS = 2.0
# ⚙️ A2 받은-지시 카드 (T-260630-22): 노드/오케가 codex REPL 에 주입한 디렉티브를 결과(코덱스
# 답)보다 먼저 1~2줄로 보여줘 맥락이 끊기던 문제 보완. codex 는 TUI 라 JSONL terminal-origin
# 에 수동입력이 섞여 origin 만으론 노드주입을 못 가리므로(claude 헤드리스와 다름), 신뢰성 있는
# directive-received-ack.sh 가 주입 시 남긴 신호파일을 브릿지가 tail 해 카드화한다. flow_mirror
# 토글 게이트. claude-telegram-bridge.py 의 '📥 받은 지시'(PR#248, node-origin 직접감지)와 한 쌍.
AMBIENT_DIRECTIVE_HEADER = "📥 받은 지시"
SENT_DIRECTIVE_HEADER = "📤 보낸 지시"
# T-260709-56: 터미널 에코(자기→자기)는 라우팅 줄이 "작업 노드 → 작업 노드" 으로 읽혀 혼선 —
# 자기 노드 입력은 수신 경로와 미확인 출처 + 본문. 노드간(from≠to)은 📤 라우팅 카드 유지.
TERMINAL_INPUT_HEADER = "📥 받은 입력 — 터미널 경로 · 지시자/전달 프로그램 미확인"
AMBIENT_DIRECTIVE_LIMIT = 400
DIRECTIVE_SIGNAL_ENV = "CRB_DIRECTIVE_SIGNAL_PATH"
# Codex REPL "dead/interrupted mid-turn" markers. When these appear at the
# BOTTOM of the pane, codex aborted the turn but the bridge can keep pulsing
# typing for up to CRB_TYPING_MAX_SECONDS (default 7200s = 2h). The typing loop
# watches for these and self-terminates. (T-260628-15)
CODEX_INTERRUPT_MARKERS = ("Conversation interrupted", "Something went wrong")
TASK_ID_RE = re.compile(r"\bT-\d{6}-\d+\b")
CODE_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
IMAGE_DELIVERY_CLAIM_IMAGE_RE = re.compile(
    r"(이미지|사진|그림|첨부|파일|image|photo|picture|attachment|png|jpe?g|webp)",
    re.IGNORECASE,
)
IMAGE_DELIVERY_CLAIM_SENT_RE = re.compile(
    r"(보냈|전송했|첨부했|올렸|sent|uploaded|attached|delivered)",
    re.IGNORECASE,
)
IMAGE_DELIVERY_CLAIM_NEGATIVE_RE = re.compile(
    r"(안\s*보냈|못\s*보냈|전송\s*실패|첨부\s*실패|업로드\s*실패|"
    r"not\s+sent|did(?:\s+not|n't)\s+send|could(?:\s+not|n't)\s+send|"
    r"failed\s+to\s+(?:send|upload|attach))",
    re.IGNORECASE,
)


def utf16_code_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_by_utf16_budget(text: str, budget: int) -> list[str]:
    """Split ``text`` into chunks each ≤ ``budget`` UTF-16 code units.

    Telegram's sendMessage length limit is counted in UTF-16 code units, not
    Python str code points. A non-BMP character (emoji, U+10000+) costs 2 units;
    a BMP character costs 1. Slicing by ``text[:budget]`` (code points) can thus
    overflow the real limit: an emoji-heavy chunk near the budget nearly doubles
    in UTF-16 length, the API returns 400, and that chunk (and everything after
    it) drops silently while earlier chunks already sent. We iterate whole
    characters — never splitting a surrogate pair, since Python str chars are
    atomic — and start a new chunk before the running UTF-16 cost would exceed
    ``budget``. Always returns at least one chunk (possibly empty) so callers
    that iterate the result keep working. (T-260720-035, mirrors T-260720-034)
    """
    if budget < 1:
        budget = 1
    chunks: list[str] = []
    current: list[str] = []
    units = 0
    for ch in text:
        weight = 2 if ord(ch) > 0xFFFF else 1
        if current and units + weight > budget:
            chunks.append("".join(current))
            current = []
            units = 0
        current.append(ch)
        units += weight
    if current or not chunks:
        chunks.append("".join(current))
    return chunks




def split_answer_for_code_blocks(text: str) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    cursor = 0
    for match in CODE_FENCE_RE.finditer(text):
        before = text[cursor : match.start()].strip()
        if before:
            segments.append({"body": before, "code": False})
        language = match.group(1).strip()
        code = match.group(2)
        if code.endswith("\n"):
            code = code[:-1]
        if code:
            item: dict[str, Any] = {"body": code, "code": True}
            if language:
                item["language"] = language
            segments.append(item)
        cursor = match.end()
    tail = text[cursor:].strip()
    if tail:
        segments.append({"body": tail, "code": False})
    return segments or [{"body": text, "code": False}]


def pre_entities_json(text: str, language: str = "") -> str:
    entity: dict[str, Any] = {
        "type": "pre",
        "offset": 0,
        "length": utf16_code_units(text),
    }
    if language:
        entity["language"] = language
    return json.dumps([entity], ensure_ascii=False)


IMAGE_DELIVERY_PROMPT_OBJECT_RE = re.compile(
    r"(이미지|사진|그림|표지|로고|배너|썸네일|포스터|카드뉴스|짤|"
    r"image|photo|picture|cover|logo|banner|thumbnail|poster|png|jpe?g|webp)",
    re.IGNORECASE,
)
IMAGE_DELIVERY_PROMPT_ACTION_RE = re.compile(
    r"(만들어\s*(?:줘|주세요|달)|생성\s*해\s*(?:줘|주세요|달)|생성해\s*(?:줘|주세요|달)|"
    r"그려\s*(?:줘|주세요|달)|보내\s*(?:줘|주세요|달)|전송\s*해\s*(?:줘|주세요|달)|"
    r"전송해\s*(?:줘|주세요|달)|첨부\s*해\s*(?:줘|주세요|달)|첨부해\s*(?:줘|주세요|달)|"
    r"올려\s*(?:줘|주세요|달)|generate|create|draw|send|upload|attach)",
    re.IGNORECASE,
)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
IMAGE_ATTACHMENT_EXTENSIONS = IMAGE_EXTENSIONS | {".bmp", ".tif", ".tiff"}
AUDIO_EXTENSIONS = {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".aac", ".wav", ".flac", ".weba"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv"}
MEDIA_ATTACHMENT_EXTENSIONS = IMAGE_ATTACHMENT_EXTENSIONS | AUDIO_EXTENSIONS | VIDEO_EXTENSIONS
VOICE_ATTACHMENT_EXTENSIONS = {".ogg", ".oga", ".opus"}
APPROVAL_CALLBACK_PREFIX = "crb_approval"
CHOICE_CALLBACK_PREFIX = "crb_choice"
BRIDGE_RESTART_CALLBACK_PREFIX = "crb_restart"
STATUS_COMMANDS = {"status", "/status"}
CONTEXT_COMMANDS = {"context", "/context"}
LONG_RUNNING_SLASH_COMMANDS = {"/goal"}
SESSION_RESET_SLASH_COMMANDS = {"/clear"}
CLEAR_SLASH_COMPLETE = "세션을 클리어했습니다."
CLEAR_SLASH_DELIVERED = "클리어 요청을 전달했습니다. 세션 전환을 확인하면 완료로 알려줄게."
CLEAR_SLASH_BUSY = "지금 다른 작업 중이라 클리어는 실행하지 않았습니다. 작업이 끝난 뒤 다시 요청해 주세요."
CLEAR_SLASH_SIDE_UNAVAILABLE = "이전 /clear는 보조 대화에서 거부돼 세션을 비우지 않았어. 이제 텔레그램에서 /clear를 다시 보내면 메인 대화 전환부터 처리할게."
CLEAR_SLASH_SWITCH_FAILED = "메인 대화로 전환된 것을 확인하지 못해 초기화하지 않았어. 잠시 뒤 텔레그램에서 /clear를 다시 보내줘."
CLEAR_SLASH_TIMEOUT = "세션 전환 확인이 지연됐습니다. 초기화 실패로 단정하지 않으며, 완료로 표시하지 않습니다."
CLEAR_WATCH_TIMEOUT_SEC = 90
# ─ Codex screen vocabulary — the ONE place these TUI markers are spelled (T-261015-010) ──
# Every reader of the visible Codex pane (clear identity probe, pending-clear
# confirm, question focus, suggestion confirm, status text) must go through the
# names below. 2026-10-11~14 the same /clear screen symptom was patched 12 times
# because the same wording lived in eight inline copies; one TUI change now
# lands here once. scripts/tests/test_codex_bridge_screen_vocabulary.py fails
# when a new inline copy appears outside this block.
CODEX_PRODUCT_NAME = "OpenAI Codex"
CODEX_COMPOSER_PLACEHOLDERS = ("Ask Codex to do anything", "Ask a follow-up question")
CODEX_COMPOSER_PLACEHOLDER_PATTERN = r"Ask (?:Codex to do anything|a follow-up question)"
# Stripped prompt line of an empty composer (main or follow-up).
CODEX_EMPTY_COMPOSER_RE = re.compile(r"[›»] " + CODEX_COMPOSER_PLACEHOLDER_PATTERN)
# Stripped prompt line of the empty MAIN composer only (a fresh thread).
CODEX_EMPTY_MAIN_COMPOSER_RE = re.compile(r"[›»] " + CODEX_COMPOSER_PLACEHOLDERS[0])
CODEX_FOOTER_WARNINGS_PATTERN = r"(?:\s+⚠\ufe0f?\s*\d+\s+warnings?\s*·\s*f2 to view)?"
# Last footer line: "? for shortcuts", optionally with the warnings tail …
CODEX_FOOTER_SHORTCUTS_RE = re.compile(r"\? for shortcuts" + CODEX_FOOTER_WARNINGS_PATTERN)
# … and optionally the 0.162 "← for agents ·" prefix.
CODEX_FOOTER_SHORTCUTS_OR_AGENTS_RE = re.compile(
    r"(?:← for agents\s*·\s*)?\? for shortcuts" + CODEX_FOOTER_WARNINGS_PATTERN)
CODEX_TITLE_RE = re.compile(r">_ OpenAI Codex \(v[^)]+\)")
CODEX_TITLE_LINE_RE = re.compile(r"\s*" + CODEX_TITLE_RE.pattern + r"\s*")
CODEX_SESSION_FIELD_RE = re.compile(r"Session(?: ID)?:")
CODEX_SESSION_FIELD_VALUE_RE = re.compile(CODEX_SESSION_FIELD_RE.pattern + r"\s*(.*)")
CODEX_BRAILLE_RE = re.compile(r"[\u2800-\u28ff]")
CODEX_BRAILLE_ONLY_RE = re.compile(r"[ \u2800-\u28ff]+")
# Inside a fresh /status reply nothing but the command echo and an empty
# composer may precede the card: another command, a draft or foreign input
# means the reply is not ours.
CLEAR_PROBE_FOREIGN_INPUT_RE = re.compile(
    r"(?m)^\s*(?:/(?!status\s*$)\w+|[›»] (?!" + CODEX_COMPOSER_PLACEHOLDER_PATTERN + r"\s*$|/status\s*$)\S)")
# A Session row inside a bordered or borderless card.
CLEAR_STATUS_SESSION_ROW_RE = re.compile(r"(?m)^\s*(?:│\s*)?" + CODEX_SESSION_FIELD_RE.pattern)
# Footer rows under the composer. A dialog replaces the composer and its footer.
CODEX_COMPOSER_FOOTER_RE = re.compile(
    r"\bContext \d{1,3}%|for shortcuts|\bSide from main thread\b|\bto queue\b", re.IGNORECASE)
# Key hints on the last rows of approval, question and picker panels.
CODEX_DIALOG_HINT_RE = re.compile(
    r"\b(?:press enter|enter submit|enter to (?:confirm|select|continue)|"
    r"esc(?:ape)? to (?:cancel|go back|close|skip))\b", re.IGNORECASE)
CODEX_PASTED_CONTENT_RE = re.compile(r"\[PastedContent(\d+)chars\]")
# ─ end Codex screen vocabulary ────────────────────────────────────────────────
CLEAR_IDLE_COMPOSER_RE = re.compile(CODEX_COMPOSER_PLACEHOLDERS[0], re.IGNORECASE)
CLEAR_RESUME_HINT_RE = re.compile(
    r"To continue this session,\s*run\s+codex resume.*?([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
    re.IGNORECASE | re.DOTALL,
)
CLEAR_RESUME_HINT_INTRO_RE = re.compile(
    r"To continue this session,\s*run\s+codex resume",
    re.IGNORECASE,
)
CLEAR_RESUME_UUID_LINE_RE = re.compile(
    r"^\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)$",
    re.IGNORECASE,
)
CLEAR_RESUME_UUID_AT_END_RE = re.compile(
    r"\(([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\)\s*$",
    re.IGNORECASE,
)
CLEAR_RESUME_UUID_INCOMPLETE_OPEN_RE = re.compile(
    r"\(([0-9a-f-]{0,36})$",
    re.IGNORECASE,
)
# Native wrap: intro + adjacent title fragments. UUID may be its own line,
# at the end of a continuation, or split mid-token by Codex TUI hard wrap
# (capture-pane -J does not join that wrap). Blank line ends the block.
CLEAR_RESUME_HINT_WRAP_LINES = 5
CLEAR_DISABLED_RE = re.compile(r"'/clear' is disabled while a task is in progress", re.IGNORECASE)
# Codex 0.162.1 /status fields above Session, in render order, and whether
# the card always renders them (tui/src/status/card.rs).
CLEAR_STATUS_IDENTITY_FIELDS = (
    ("Model", True), ("Model provider", False), ("Directory", True),
    ("Permissions", True), ("Agents.md", True), ("Account", False),
    ("Thread name", False), ("Collaboration mode", False),
)
# A field row keeps the card's two-column indent; value continuations are deeper.
CLEAR_STATUS_FIELD_ROW_RE = re.compile(r" {0,2}([^\s:][^:]*):(?:\s.*)?")
# ─ /clear probe screen sidecar (T-261015-010) ───────────────────────────────
# The identity probe logs stage codes only (never terminal text). When a stage
# fails because the screen was not recognised, keep a MASKED copy of that screen
# under <state_dir>/clear-screen-sidecar so the next fix starts from the real
# capture instead of a hand-rebuilt one (2026-10-11~14: the same symptom was
# patched 12 times while only 2 of ~21 test screens were real captures).
# Masking keeps every line's length and columns so wraps and crops survive:
# hex ids → 0, e-mail/home user → u/x, thread name → x. Files are 0600, newest
# CLEAR_SIDECAR_KEEP groups only. CRB_CLEAR_SIDECAR=0 turns it off.
CLEAR_SIDECAR_SCHEMA = "codex-repl-bridge-clear-screen-sidecar/v1"
CLEAR_SIDECAR_DIRNAME = "clear-screen-sidecar"
CLEAR_SIDECAR_KEEP = 20
CLEAR_SIDECAR_MAX_CHARS = 65536
CLEAR_SIDECAR_REASONS = frozenset({
    "composer_not_idle", "composer_changed_after_view_clear",
    "reset_view_unrecognized", "fresh_status_unrecognized", "status_not_submitted",
})
_CLEAR_SIDECAR_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_CLEAR_SIDECAR_HOME_RE = re.compile(r"((?:^|[\s/\\])(?:Users|home)[/\\])([^/\\\s]+)")
_CLEAR_SIDECAR_HEX_TOKEN_RE = re.compile(
    r"(?<![0-9A-Za-z_.])(?=[0-9a-fA-F-]*[0-9a-fA-F])[0-9a-fA-F-]{8,}(?![0-9A-Za-z_.])")
_CLEAR_SIDECAR_HEX_TAIL_RE = re.compile(r"^(\s*)((?=[0-9a-fA-F-]*[0-9a-fA-F])[0-9a-fA-F-]{4,})(\s*)$")
_CLEAR_SIDECAR_THREAD_RE = re.compile(r"^(\s*Thread name:\s*)(.*)$")
_CLEAR_SIDECAR_FIELD_RE = re.compile(r"^\s{0,2}[A-Za-z][A-Za-z. ]*:")


def _clear_sidecar_zero_hex(match: "re.Match[str]") -> str:
    return re.sub(r"[0-9a-fA-F]", "0", match.group(0))


def mask_clear_screen(text: str) -> str:
    """Mask identities in a pane capture while keeping each line's length."""
    out = []
    thread_value = False
    for line in text.splitlines():
        thread = _CLEAR_SIDECAR_THREAD_RE.match(line)
        if thread:
            line = thread.group(1) + re.sub(r"\S", "x", thread.group(2))
            thread_value = True
        elif thread_value and re.match(r"^\s{10,}\S", line) and not _CLEAR_SIDECAR_FIELD_RE.match(line):
            line = re.sub(r"\S", "x", line)
        else:
            thread_value = False
        line = _CLEAR_SIDECAR_EMAIL_RE.sub(
            lambda m: "u" * len(m.group(1)) + "@" + re.sub(r"[^.]", "x", m.group(2)), line)
        line = _CLEAR_SIDECAR_HOME_RE.sub(lambda m: m.group(1) + "u" * len(m.group(2)), line)
        line = _CLEAR_SIDECAR_HEX_TOKEN_RE.sub(_clear_sidecar_zero_hex, line)
        line = _CLEAR_SIDECAR_HEX_TAIL_RE.sub(
            lambda m: m.group(1) + re.sub(r"[0-9a-fA-F]", "0", m.group(2)) + m.group(3), line)
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def _write_private_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def prune_clear_probe_sidecar(directory: Path, keep: int = CLEAR_SIDECAR_KEEP) -> int:
    """Drop the oldest capture groups (.txt/.reply.txt/.json) beyond ``keep``."""
    groups = sorted(
        p for p in directory.glob("*.txt") if not p.name.endswith(".reply.txt"))
    removed = 0
    for stale in groups[:-keep] if keep > 0 else groups:
        for sibling in (stale, stale.with_suffix(".reply.txt"), stale.with_suffix(".json")):
            try:
                sibling.unlink()
                removed += 1
            except OSError:
                pass
    return removed


def write_clear_probe_sidecar(state_dir, reason: str, visible: str, reply: str = "",
                              alternate=None):
    """Keep a masked copy of a screen the /clear probe could not recognise."""
    if os.environ.get("CRB_CLEAR_SIDECAR", "1").strip().lower() in {"0", "off", "false", "no"}:
        return None
    if reason not in CLEAR_SIDECAR_REASONS or not state_dir or not (visible or reply):
        return None
    try:
        directory = Path(state_dir) / CLEAR_SIDECAR_DIRNAME
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        base = f"{time.strftime('%Y%m%dT%H%M%S', time.localtime())}-{reason}"
        path = directory / f"{base}.txt"
        serial = 1
        while path.exists():
            serial += 1
            path = directory / f"{base}-{serial}.txt"
        screen = mask_clear_screen(visible or "")[:CLEAR_SIDECAR_MAX_CHARS]
        extra = ""
        if reply and reply != visible:
            extra = mask_clear_screen(reply)[:CLEAR_SIDECAR_MAX_CHARS]
        rows = screen.splitlines()
        meta = {
            "schema": CLEAR_SIDECAR_SCHEMA, "reason": reason, "recorded_at": now_ts(),
            "alternate": alternate, "rows": len(rows),
            "cols": max((len(row) for row in rows), default=0), "masked": True,
            "screen_file": path.name,
            "reply_file": path.with_suffix(".reply.txt").name if extra else None,
        }
        _write_private_text(path, screen)
        if extra:
            _write_private_text(path.with_suffix(".reply.txt"), extra)
        _write_private_text(path.with_suffix(".json"), json.dumps(meta, ensure_ascii=False, indent=1) + "\n")
        prune_clear_probe_sidecar(directory)
        log("CLEAR", f"probe screen sidecar: {reason} -> {path.name}")
        return path
    except Exception as exc:  # the sidecar must never break the probe
        log("CLEAR", f"probe screen sidecar skipped: {type(exc).__name__}")
        return None


ROLLOUT_SESSION_ID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})(?:\.jsonl)?$",
    re.IGNORECASE,
)
STATUS_WIDE_CAPTURE_COLUMNS = 132
ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
REPL_BUSY_RE = re.compile(
    r"esc to interrupt|interrupt to stop|\bWorking\b|Churning|Saut[eé]ed|✻|✽",
    re.IGNORECASE,
)
REPL_ACTIVE_BUSY_RE = re.compile(
    r"esc to interru|interrupt to stop|^[•◦*]\s*Working\b|"
    r"^[•◦*]\s*Waiting for background terminal\s*\(\d|Churning|Saut[eé]ed|✻|✽",
    re.IGNORECASE,
)
# A live Codex status row, including narrow-pane truncation and background count.
# Prose mentioning Working or the interrupt shortcut is not such a row.
REPL_WORKING_STATUS_RE = re.compile(
    r"^(?:[•◦*]\s*)?Working(?:\s*\([^)]*\)?(?:\s*[·•].*)?)?$",
    re.IGNORECASE,
)
REPL_QUEUED_RE = re.compile(r"\b" + re.escape(QUEUED_INPUTS_TITLE) + r"\b", re.IGNORECASE)
REPL_IDLE_DONE_RE = re.compile(r"\bGoal achieved\b", re.IGNORECASE)
REPL_PROMPT_READY_RE = re.compile(r"^[›>]\s*(?:$|.+)")
FOOTER_CONTEXT_RE = re.compile(r"\bContext\s+(?P<used>\d{1,3})%\s+used\b", re.IGNORECASE)
FOOTER_FIVE_HOUR_RE = re.compile(r"\b5h\s+(?P<left>\d{1,3})%\s+left\b", re.IGNORECASE)
FOOTER_WEEKLY_RE = re.compile(
    r"\b(?:weekly|week|w)\w*\s+(?P<left>\d{1,3})%\s+left\b",
    re.IGNORECASE,
)
STATUS_BOX_LIMIT_RE = re.compile(r"\blimit\s*:", re.IGNORECASE)
STATUS_BOX_FRAGMENT_RE = re.compile(r"^(?:\(?r|on|\d{1,2}|[A-Z][a-z]?)$")
UNRECOGNIZED_COMMAND_RE = re.compile(r"Unrecognized command ['\"](?P<command>/[^'\"]+)['\"]")
MARKDOWN_LOCAL_PATH_RE = re.compile(r"!?\[[^\]]*]\((?P<path>[^)\n]+)\)")
MEDIA_ATTACHMENT_SUFFIX_RE = "|".join(
    re.escape(ext) for ext in sorted(MEDIA_ATTACHMENT_EXTENSIONS, key=len, reverse=True)
)
RAW_LOCAL_ATTACHMENT_PATH_RE = re.compile(
    rf"(?P<path>(?:(?:file://)?/|[A-Za-z]:[\\/])(?:[^\s\])<>\"']+?)(?:{MEDIA_ATTACHMENT_SUFFIX_RE}))",
    re.IGNORECASE,
)


def env(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def release_hold_response(text: str) -> str | None:
    # Personal release-hold automation is stripped from the public export.
    return None


def int_env(name: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(env(name, str(default)) or default)
    except (TypeError, ValueError):
        return default
    return value if value >= minimum else default


def bool_env(name: str, default: bool = False) -> bool:
    fallback = "1" if default else "0"
    return (env(name, fallback) or fallback).lower() in {"1", "true", "yes", "on"}


SUGGESTED_REPLY_OPEN_RE = re.compile(r"^<추천답변(?P<attrs>(?:\s+[^>\r\n]*)?)>")
SUGGESTED_REPLY_CLASS_RE = re.compile(
    r'(?:^|\s)class\s*=\s*(?:"(?P<quoted>[^"]+)"|(?P<bare>[^\s>]+))',
    re.I,
)
SUGGESTED_REPLY_CLOSE_RE = re.compile(r"\s*<\s*/\s*[^<>\r\n]+\s*>\s*$")
SUGGESTED_REPLY_FORCED_CLASSES = {"auto-ok", "hold"}


@dataclass(frozen=True)
class SuggestedReply:
    body: str
    reply: str
    declared_class: str


def parse_suggested_reply(text: str) -> SuggestedReply:
    original = text or ""
    lines = original.rstrip("\r\n").splitlines()
    if not lines:
        return SuggestedReply(original, "", "")
    marker = lines[-1]
    open_match = SUGGESTED_REPLY_OPEN_RE.match(marker)
    if not open_match:
        return SuggestedReply(original, "", "")
    body = "\n".join(lines[:-1]).rstrip()
    class_match = SUGGESTED_REPLY_CLASS_RE.search(open_match.group("attrs"))
    declared_class = (
        (class_match.group("quoted") or class_match.group("bare") or "")
        if class_match
        else ""
    ).strip().lower()
    content = SUGGESTED_REPLY_CLOSE_RE.sub("", marker[open_match.end() :]).strip()
    return SuggestedReply(body, content, declared_class)


def suggested_reply_messages(text: str, enabled: bool, surface: str) -> list[str]:
    original = text or ""
    parsed = parse_suggested_reply(original)
    if not parsed.reply:
        if parsed.body == original:
            return [original]
        return [parsed.body] if parsed.body else [""]
    # Disabled means no suggestion content, including marker-only and classified replies.
    if not enabled:
        return [parsed.body] if parsed.body else [""]
    if not parsed.body:
        return [parsed.reply]
    if surface == "aniki_dm":
        return [parsed.body, parsed.reply]
    return [parsed.body]


SUGGESTED_REPLY_CONFIRMATION_EMOJI = "👀"


def suggested_reply_confirmation(
    message_ids: list[int] | None,
    surface: str,
    enabled: bool = True,
    origin: str = "telegram",
) -> dict[str, Any] | None:
    if not enabled or surface != "aniki_dm" or origin != "telegram" or not message_ids:
        return None
    for message_id in message_ids:
        if isinstance(message_id, int) and message_id > 0:
            return {"message_id": message_id, "emoji": SUGGESTED_REPLY_CONFIRMATION_EMOJI}
    return None


def apply_suggested_reply_confirmation(
    telegram: Any,
    message_ids: list[int] | None,
    surface: str,
    enabled: bool = True,
    origin: str = "telegram",
) -> None:
    confirmation = suggested_reply_confirmation(message_ids, surface, enabled, origin)
    if confirmation is None:
        return
    try:
        reacted = telegram.set_message_reaction(
            confirmation["message_id"],
            confirmation["emoji"],
        )
    except Exception as exc:  # noqa: BLE001
        log("SEND", f"suggested reply confirmation failed (non-fatal): {exc}")
        return
    if not reacted:
        log("SEND", "suggested reply confirmation failed (non-fatal)")


# Static activity notice: cosmetic edits waste Telegram API requests.
EYE_ACTIVITY_SUFFIXES = ("",)
EYE_ACTIVITY_EDIT_MIN_SECONDS = 3.0
EYE_ACTIVITY_MAX_EDITS = 0

def eye_activity_frames(label: str, enabled: bool, surface: str) -> list[str]:
    if not enabled or surface != "aniki_dm":
        return []
    clean_label = " ".join((label or "응답 처리 중").split())[:80] or "응답 처리 중"
    return [f"{clean_label}{suffix}" for suffix in EYE_ACTIVITY_SUFFIXES]


def codex_activity_indicator_context(
    label: str,
    enabled: bool,
    surface: str,
    origin: str | None,
    prompt: str,
    message_id: int,
) -> tuple[list[str], int]:
    """Render Codex activity without quoting the user's prompt.

    ``message_id`` remains an input so fixtures prove that even a valid reply
    candidate is intentionally ignored.  The final answer keeps its native
    reply contract; only this ephemeral progress card is detached.
    """
    if origin != "telegram" or not normalize_prompt(prompt):
        return [], 0
    frames = eye_activity_frames(label, enabled, surface)
    if not frames:
        return [], 0
    return frames, 0


def start_eye_activity_loop(
    telegram: Any,
    stop_event: threading.Event,
    frames: list[str],
    reply_to_message_id: int = 0,
) -> threading.Thread | None:
    send_activity = getattr(telegram, "send_activity_indicator", None)
    edit_activity = getattr(telegram, "edit_activity_indicator", None)
    delete_activity = getattr(telegram, "delete_activity_indicator", None)
    if not frames or not all(callable(method) for method in (send_activity, edit_activity, delete_activity)):
        return None

    def loop() -> None:
        if stop_event.is_set():
            return
        try:
            message_id = send_activity(frames[0], reply_to_message_id or None)
        except Exception as exc:  # noqa: BLE001
            log("ACTIVITY", f"eyes start skipped: {exc}")
            return
        if not message_id:
            log("ACTIVITY", "eyes start skipped: send failed")
            return
        try:
            # Keep the single notice until the turn ends; never animate it.
            stop_event.wait()
        finally:
            try:
                if not delete_activity(message_id):
                    log("ACTIVITY", "eyes cleanup skipped: delete failed")
            except Exception as exc:  # noqa: BLE001
                log("ACTIVITY", f"eyes cleanup skipped: {exc}")

    worker = threading.Thread(target=loop, daemon=True, name="crb-eyes-activity")
    worker.start()
    return worker


def clamp(value: int, minimum: int, maximum: int) -> int:
    return max(minimum, min(maximum, value))


def path_env_list(raw: str | None, fallback: list[Path]) -> tuple[Path, ...]:
    if not raw:
        return tuple(path.expanduser().resolve() for path in fallback)
    paths = []
    for item in raw.split(os.pathsep):
        item = item.strip()
        if item:
            paths.append(Path(item).expanduser().resolve())
    return tuple(paths)


def optional_path_env(name: str, default: str | None = None) -> Path | None:
    raw = env(name, default)
    if raw is None:
        return None
    value = raw.strip()
    if not value or value.lower() in {"0", "off", "false", "none", "null"}:
        return None
    return Path(value).expanduser()


def parse_signal_prompt(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        return ""
    if not raw.startswith("{"):
        return raw
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    if not isinstance(payload, dict):
        return raw
    for key in ("prompt", "text", "message"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def now_ts() -> str:
    return time.strftime("%H:%M:%S")


def run_midreport_obligation(args: list[str]) -> None:
    if not bool_env("CRB_PROGRESS_OBLIGATION", True):
        return
    raw_cmd = env("CRB_PROGRESS_OBLIGATION_CMD")
    if raw_cmd:
        cmd = shlex.split(raw_cmd)
        if len(cmd) == 1 and cmd[0].endswith(".py"):
            cmd = [sys.executable, cmd[0]]
    else:
        helper = Path(__file__).resolve().parent / "midreport-obligation.py"
        if not helper.exists():
            return
        cmd = [sys.executable, str(helper)]
    try:
        subprocess.run(
            [*cmd, *args],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log("PROG", f"midreport obligation failed: {exc}")


def log(label: str, message: str) -> None:
    line = f"[{now_ts()}] {label:<5} {message}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        # Redirected stdout on Windows uses the ANSI code page (e.g. cp1252),
        # which cannot encode Korean text. A log line must never abort the
        # caller's error handling, so escape what the stream cannot show.
        encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
        print(line.encode(encoding, "backslashreplace").decode(encoding), flush=True)


# ─ codex-CLI-style startup version check + button/auto self-update ─────────────
# When a newer release exists on PyPI, offer a one-tap Telegram "update" button
# (or fully auto-update with CRB_AUTO_UPDATE=1). Only active for pip-installed
# copies — source/editable checkouts, offline state, errors, or opt-out all leave
# the running version untouched. Requested 2026-06-29 (Seonyeob Rim feedback).
SELF_UPDATE_PACKAGE = "codex-telegram-bridge"
SELF_UPDATE_MODULE = "codex_repl_bridge"
SELF_UPDATE_PREFIX = "CRB"
SELF_UPDATE_CALLBACK = "crb_update"
SELF_UPDATE_PYPI_TIMEOUT = 4


def _self_update_installed_version() -> str | None:
    try:
        from importlib.metadata import version, PackageNotFoundError  # noqa: F401
    except Exception:  # noqa: BLE001
        return None
    try:
        return version(SELF_UPDATE_PACKAGE)
    except Exception:  # noqa: BLE001
        return None


def _self_update_is_pip_managed() -> bool:
    path = str(Path(__file__).resolve())
    return "site-packages" in path or "dist-packages" in path


def _self_update_is_local_install() -> bool:
    """Return True for direct/local installs that PyPI must not overwrite.

    PEP 610 requires pip to write ``direct_url.json`` when a distribution came
    from a wheel path, source tree, VCS checkout, or another direct URL. Normal
    package-index installs do not carry that file. Treat even malformed direct
    origin metadata as local so an internal build fails closed.
    """
    try:
        from importlib.metadata import distribution

        direct_url = distribution(SELF_UPDATE_PACKAGE).read_text("direct_url.json")
        return direct_url is not None
    except Exception as exc:  # noqa: BLE001 — missing metadata means index install
        log("UPDATE", f"install origin check skipped: {exc}")
        return False


def _self_update_version_tuple(text: str) -> tuple[int, ...]:
    parts: list[int] = []
    for chunk in str(text).split("."):
        digits = ""
        for ch in chunk:
            if ch.isdigit():
                digits += ch
            else:
                break
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def _self_update_marker_path() -> Path:
    """Disk twin of the ``<PREFIX>_SELF_UPDATED`` env guard.

    The env marker only survives ``os.execv``. Any restart from outside that
    lineage — systemd ``Restart=always``, the watchdog, a manual restart —
    clears it, so a bridge that cannot come up after an update re-runs the
    updater on every restart and re-sends the success notice each time. The
    units run ``RestartUSec=5s``, i.e. **12 chat messages a minute**
    (T-260729-006: 사용자 폰에 1분여 13건). This file outlives the lineage.
    """
    root = (
        os.environ.get(f"{SELF_UPDATE_PREFIX}_STATE_DIR")
        or os.environ.get("TAB_STATE_DIR")
        or "~/.local/state/codex-telegram-bridge"
    )
    return Path(root).expanduser() / f"{SELF_UPDATE_PACKAGE}-self-updated"


def _self_update_marked_version() -> str | None:
    """Return the version an earlier run already installed, else None. Never raises."""
    try:
        text = _self_update_marker_path().read_text(encoding="utf-8").strip()
    except Exception:  # noqa: BLE001 — missing/unreadable marker just means "no record"
        return None
    return text or None


def _self_update_mark_installed(version: str) -> None:
    """Persist ``version`` so a restart does not re-run the same update. Never raises."""
    try:
        path = _self_update_marker_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{version}\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — updater safety must not hinge on this write
        log("UPDATE", f"could not persist self-update marker: {exc}")


def _self_update_notice_path() -> Path:
    """The last failure notice already delivered to chat.

    Repeat **failure** notices storm exactly like the repeat success notices did:
    the updater re-runs on every restart, pip fails again, and another ❌ lands in
    the chat every 5 seconds. Success is covered by the install marker above, but
    a failure has to stay retryable — a transient pip/network error should still
    resolve itself. So this silences the duplicate *message*, not the retry.
    """
    return _self_update_marker_path().with_name(f"{SELF_UPDATE_PACKAGE}-last-notice")


def _self_update_notice_seen(key: str) -> bool:
    """True when this exact notice was already delivered. Never raises."""
    try:
        return _self_update_notice_path().read_text(encoding="utf-8").strip() == key
    except Exception:  # noqa: BLE001 — no record means "not sent yet"
        return False


def _self_update_record_notice(key: str) -> None:
    """Remember the notice just delivered. Never raises."""
    try:
        path = _self_update_notice_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"{key}\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 — updater safety must not hinge on this write
        log("UPDATE", f"could not persist self-update notice: {exc}")


def _self_update_latest() -> str | None:
    try:
        req = urllib.request.Request(
            f"https://pypi.org/pypi/{SELF_UPDATE_PACKAGE}/json",
            headers={"User-Agent": f"{SELF_UPDATE_PACKAGE}-bridge"},
        )
        with urllib.request.urlopen(req, timeout=SELF_UPDATE_PYPI_TIMEOUT) as resp:
            info = json.loads(resp.read().decode("utf-8"))
        latest = str((info.get("info") or {}).get("version") or "").strip()
        return latest or None
    except Exception as exc:  # noqa: BLE001 — offline / PyPI down is non-fatal
        log("UPDATE", f"version check skipped: {exc}")
        return None


def self_update_available() -> str | None:
    """Return the newer PyPI version string if an update should be offered, else None.
    Returns None for opt-out, source checkouts, already-updated lineage (env marker
    or the disk marker that survives restarts), offline, or when already current.
    Never raises."""
    try:
        if bool_env(f"{SELF_UPDATE_PREFIX}_NO_UPDATE_CHECK", False):
            return None
        if env(f"{SELF_UPDATE_PREFIX}_SELF_UPDATED"):
            return None
        if not _self_update_is_pip_managed():
            return None
        current = _self_update_installed_version()
        if not current:
            return None
        latest = _self_update_latest()
        if not latest:
            return None
        if _self_update_version_tuple(latest) <= _self_update_version_tuple(current):
            return None
        marked = _self_update_marked_version()
        if marked and _self_update_version_tuple(latest) <= _self_update_version_tuple(marked):
            # An earlier run already installed this version. If the installed-version
            # probe still reports the old one, the install is not taking effect and
            # retrying would loop — one notice per version, not one per restart.
            # The chat button path calls perform_self_update() directly, so a human
            # can still force a retry.
            log("UPDATE", f"v{latest} already installed by an earlier run; skipping (disk guard)")
            return None
        return latest
    except Exception as exc:  # noqa: BLE001
        log("UPDATE", f"version check error: {exc}")
        return None


@dataclass(frozen=True)
class SelfUpdateResult:
    status: str
    message: str
    restart_requested: bool = False


def _self_update_notify(
    notify: Callable[[str], object] | None,
    message: str,
    *,
    once_key: str | None = None,
) -> None:
    """Send ``message`` to chat. With ``once_key``, send it at most once per key.

    Only the automatic path passes a key — a human pressing the update button
    always gets an answer, even if it repeats.
    """
    if notify is None:
        return
    if once_key is not None and _self_update_notice_seen(once_key):
        log("UPDATE", f"duplicate notice suppressed ({once_key})")
        return
    try:
        notify(message)
    except Exception as exc:  # noqa: BLE001 — chat feedback cannot break updater safety
        log("UPDATE", f"chat feedback failed: {exc}")
        return
    if once_key is not None:
        _self_update_record_notice(once_key)


def _self_update_failure_message(latest: str, output: str, returncode: int) -> str:
    lowered = output.lower()
    if "externally-managed-environment" in lowered or "pep 668" in lowered:
        reason = "Python externally-managed-environment(PEP 668)"
        manual = f"pipx install --force {SELF_UPDATE_PACKAGE}"
    elif "--user" in lowered and (
        "pip 26" in lowered or "not supported" in lowered or "no longer" in lowered
    ):
        reason = "pip 26에서 --user 설치 미지원"
        manual = f"pipx install --force {SELF_UPDATE_PACKAGE}"
    else:
        reason = f"pip 종료 코드 {returncode}"
        manual = f"python -m pip install --upgrade {SELF_UPDATE_PACKAGE}"
    return f"❌ v{latest} 업데이트 실패: {reason}. 수동: {manual}"


def perform_self_update(
    latest: str,
    *,
    notify: Callable[[str], object] | None = None,
    quiet_repeat: bool = False,
) -> SelfUpdateResult:
    """Upgrade to ``latest``, report the outcome, then re-exec on success.

    Direct/local wheel installs are never replaced with the public PyPI build.
    Any install error leaves the running version untouched.

    ``quiet_repeat`` drops a non-success notice that is identical to the last one
    already sent. The automatic path sets it, because a restart loop would repeat
    the same ❌ every few seconds (T-260729-006). A human pressing the update
    button leaves it False and always gets an answer. The retry itself is never
    suppressed — only the duplicate message.
    """
    if _self_update_is_local_install():
        message = (
            f"ℹ️ v{latest} 자동 업데이트 건너뜀: 로컬/내부 휠 설치본이라 PyPI로 덮지 않습니다. "
            "설치에 사용한 로컬 휠 절차로 갱신하세요."
        )
        log("UPDATE", "local/direct install detected; PyPI upgrade skipped")
        _self_update_notify(
            notify, message, once_key=f"skipped_local:{latest}" if quiet_repeat else None
        )
        return SelfUpdateResult("skipped_local", message)

    log("UPDATE", f"upgrading {SELF_UPDATE_PACKAGE} -> {latest}")
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "pip", "install", "--upgrade", f"{SELF_UPDATE_PACKAGE}=={latest}"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if proc.returncode != 0:
            output = (proc.stderr or proc.stdout or "").strip()
            detail = output[:200]
            log("UPDATE", f"pip upgrade failed (staying put): {detail}")
            message = _self_update_failure_message(latest, output, proc.returncode)
            _self_update_notify(
                notify, message, once_key=f"failed:{latest}" if quiet_repeat else None
            )
            return SelfUpdateResult("failed", message)
    except Exception as exc:  # noqa: BLE001
        log("UPDATE", f"self-update install error (staying put): {exc}")
        message = f"❌ v{latest} 업데이트 실패: pip 실행 오류. 수동: python -m pip install --upgrade {SELF_UPDATE_PACKAGE}"
        _self_update_notify(
            notify, message, once_key=f"failed:{latest}" if quiet_repeat else None
        )
        return SelfUpdateResult("failed", message)

    os.environ[f"{SELF_UPDATE_PREFIX}_SELF_UPDATED"] = latest
    _self_update_mark_installed(latest)
    message = f"✅ {SELF_UPDATE_PACKAGE} v{latest} 설치 성공 — 지금 브릿지를 재시작합니다."
    log("UPDATE", f"upgraded to {latest}; restarting")
    _self_update_notify(notify, message)
    try:
        os.execv(sys.executable, [sys.executable, "-m", SELF_UPDATE_MODULE] + sys.argv[1:])
    except Exception as exc:  # noqa: BLE001
        log("UPDATE", f"self-update error (new version active next restart): {exc}")
        message = (
            f"⚠️ {SELF_UPDATE_PACKAGE} v{latest} 설치 성공, 자동 재시작 실패. "
            "브릿지를 수동 재시작하면 신버전이 적용됩니다."
        )
        _self_update_notify(
            notify, message, once_key=f"restart_failed:{latest}" if quiet_repeat else None
        )
        return SelfUpdateResult("installed_restart_failed", message)
    return SelfUpdateResult("updated", message, restart_requested=True)


def node_defaults() -> tuple[str, str]:
    return "codex", "🤖"


# Public sender labels — 받은-지시 신호의 from=<alias> (또는 hostname) 를 (한글 라벨, 이모지) 로
# 매핑. claude-telegram-bridge.py node_label_emoji 동형. 받은-지시 카드 "발신 → 수신" 줄용.
#   T-260725-051: 표시층 전환의 미러 잔여 정리. 바뀌는 것은 라벨뿐이고 키는 그대로다
#   (기존 키로 들어와도 계속 해석된다). 상세 배경·경계는 PR/티켓 본문에 둔다 —
#   ⚠️ 이 파일은 공개 export 대상이라 모듈 주석에 내부 토폴로지를 적으면 그대로 나간다.
_NODE_ALIAS_LABELS: dict[str, tuple[str, str]] = {}
_NODE_HOST_LABELS: list[tuple[str, tuple[str, str]]] = []


def node_label_emoji(token: str) -> tuple[str, str]:
    raw = (token or "").strip()
    return (raw, "🤖") if raw else ("", "🤖")


# T-260701-68: the internal mesh bus/ledger layer is stripped from the public
# export, but call sites survive newer internal commits. Documented no-op stubs
# keep the public bridge on the direct Telegram API path (None => legacy send).
def mesh_ledger_record(*args, **kwargs):
    return None


def mesh_cutover_call(method, params):
    return None


# T-260720-033: alt3 narrative toggle reads an internal cutover flag that
# does not exist for public users. Its definition lived in the stripped
# _NODE_ALIAS_LABELS..read_text block, but call sites survive in newer internal
# commits (NameError otherwise). Public export stays on v0.1 directive cards.
def alt3_narrative_enabled() -> bool:
    return False


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _atomic_tmp(path: Path) -> tuple[int, Path]:
    # T-260704-39 F7: tmp 는 호출마다 유니크(mkstemp) — 고정 '<name>.tmp' 는 동시
    # 쓰기가 같은 경로를 공유하다 첫 replace 후 두번째 replace 가 FileNotFoundError
    # 로 죽는 race. claude 브릿지 F5(T-260704-37, 작업 노드 크래시 실측)와 동일 클래스 선제수리.
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    return fd, Path(name)


def write_text_atomic(path: Path, value: str | int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = _atomic_tmp(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(str(value))
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = _atomic_tmp(path)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        tmp.replace(path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def safe_filename_part(value: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "-" for ch in value)
    return cleaned.strip("-")[:80] or "file"


def is_codex_slash_command(text: str) -> bool:
    command = slash_command_token(text)
    return bool(command and command not in {"/start", "/ping"})


def slash_command_token(text: str) -> str:
    stripped = (text or "").strip()
    if "\n" in stripped or not stripped.startswith("/"):
        return ""
    return stripped.split(maxsplit=1)[0].lower()


def slash_command_keeps_typing(text: str) -> bool:
    command = slash_command_token(text)
    return command.split("@", 1)[0] in LONG_RUNNING_SLASH_COMMANDS


def is_fast_slash_command(text: str) -> bool:
    command = slash_command_token(text)
    return command.split("@", 1)[0] == "/fast"


def is_session_reset_slash_command(text: str) -> bool:
    command = slash_command_token(text)
    return command.split("@", 1)[0] in SESSION_RESET_SLASH_COMMANDS


def should_stop_typing_after_slash_command(text: str, had_error: bool) -> bool:
    return had_error or not slash_command_keeps_typing(text)


def is_status_command(text: str) -> bool:
    stripped = (text or "").strip().lower()
    if stripped in STATUS_COMMANDS:
        return True
    command = stripped.split(maxsplit=1)[0] if stripped else ""
    return command == "/status" or command.startswith("/status@")


def is_context_command(text: str) -> bool:
    stripped = (text or "").strip().lower()
    if stripped in CONTEXT_COMMANDS:
        return True
    command = stripped.split(maxsplit=1)[0] if stripped else ""
    return command == "/context" or command.startswith("/context@")


def extract_codex_status_text(screen: str) -> str:
    lines = (screen or "").splitlines()
    header_index = None
    for index in range(len(lines) - 1, -1, -1):
        if CODEX_PRODUCT_NAME in lines[index]:
            header_index = index
            break
    if header_index is None:
        return truncate_text((screen or "").strip(), 3500)

    start = header_index
    while start > 0 and "╭" not in lines[start]:
        start -= 1
    if "╭" not in lines[start]:
        start = max(0, header_index - 2)

    end = header_index
    while end < len(lines) - 1 and "╰" not in lines[end]:
        end += 1
    if "╰" not in lines[end]:
        end = min(len(lines) - 1, header_index + 25)

    cleaned: list[str] = []
    for raw_line in lines[start : end + 1]:
        line = raw_line.strip()
        if not line or set(line) <= set("╭╮╰╯─━ "):
            continue
        if "│" in raw_line:
            parts = raw_line.split("│")
            line = "│".join(parts[1:-1]).strip() if len(parts) >= 3 else raw_line.strip(" │")
        if not line:
            continue
        if line.startswith("Visit ") or line.startswith("information on "):
            continue
        cleaned.append(re.sub(r"\s{2,}", "  ", line).rstrip())

    body = "\n".join(normalize_codex_status_box_lines(cleaned)).strip()
    return f"Codex status\n{body}" if body else "Codex status not visible yet."


def normalize_codex_status_box_lines(lines: list[str]) -> list[str]:
    if not any(STATUS_BOX_LIMIT_RE.search(line) for line in lines):
        return lines
    normalized: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.lower() == "limit:" and normalized:
            normalized[-1] = f"{normalized[-1].rstrip()} limit:"
            continue
        if STATUS_BOX_LIMIT_RE.search(stripped):
            normalized.append(stripped)
            continue
        if stripped == CODEX_PRODUCT_NAME or stripped.startswith(("Model:", "Path:", "Context window:")):
            normalized.append(stripped)
            continue
        if STATUS_BOX_FRAGMENT_RE.fullmatch(stripped):
            continue
        normalized.append(stripped)
    return normalized


def extract_codex_context_text(screen: str) -> str:
    status_text = extract_codex_status_text(screen)
    for line in status_text.splitlines():
        if line.startswith("Context window:"):
            return f"Codex context\n{line}"
    return "Codex context not visible yet."


def composer_lock_path() -> Path:
    return Path(os.environ.get("CODEX_COMPOSER_LOCK", "~/.local/state/codex-telegram-bridge/codex-composer.lock")).expanduser()


def extract_codex_footer_status_text(screen: str) -> str:
    footer = parse_codex_footer_status(screen)
    if not footer:
        return ""
    lines = ["Codex status"]
    if footer.get("model"):
        lines.append(f"Model: {footer['model']}")
    if footer.get("path"):
        lines.append(f"Path: {footer['path']}")
    lines.append(f"Context: {footer['context_used']}% used")
    if footer.get("five_hour_left"):
        lines.append(f"5h: {footer['five_hour_left']}% left")
    if footer.get("weekly_left"):
        lines.append(f"Weekly: {footer['weekly_left']}% left")
    return "\n".join(lines)


def extract_codex_footer_context_text(screen: str) -> str:
    footer = parse_codex_footer_status(screen)
    if not footer:
        return ""
    return f"Codex context\nContext: {footer['context_used']}% used"


def format_rate_limit_reset(value: Any) -> str:
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return ""
    if timestamp <= 0:
        return ""
    return datetime.fromtimestamp(timestamp, KST).strftime("%Y-%m-%d %H:%M KST")


def extract_latest_rate_limit_resets(path: Path, max_bytes: int = 65536) -> dict[str, str]:
    try:
        size = path.stat().st_size
    except OSError:
        return {}
    start = max(0, size - max(1, max_bytes))
    resets: dict[str, str] = {}
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            handle.seek(start)
            if start > 0:
                handle.readline()
            for line in handle:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                payload = record.get("payload")
                if not isinstance(payload, dict) or payload.get("type") != "token_count":
                    continue
                rate_limits = payload.get("rate_limits")
                if not isinstance(rate_limits, dict):
                    continue
                primary = rate_limits.get("primary")
                if isinstance(primary, dict):
                    five_hour = format_rate_limit_reset(primary.get("resets_at"))
                    if five_hour:
                        resets["five_hour_reset"] = five_hour
                secondary = rate_limits.get("secondary")
                if isinstance(secondary, dict):
                    weekly = format_rate_limit_reset(secondary.get("resets_at"))
                    if weekly:
                        resets["weekly_reset"] = weekly
    except OSError:
        return {}
    return resets


def append_rate_limit_resets(status_text: str, path: Path | None) -> str:
    if not status_text or path is None:
        return status_text
    resets = extract_latest_rate_limit_resets(path)
    lines: list[str] = []
    if resets.get("five_hour_reset") and "5h reset:" not in status_text:
        lines.append(f"5h reset: {resets['five_hour_reset']}")
    if resets.get("weekly_reset") and "Weekly reset:" not in status_text:
        lines.append(f"Weekly reset: {resets['weekly_reset']}")
    return "\n".join([status_text, *lines]) if lines else status_text


def codex_bridge_launchd_label(node: str) -> str:
    return os.environ.get("CRB_LAUNCHD_LABEL") or f"com.codex-telegram-bridge.{node}"


def codex_bridge_restart_command(node: str) -> list[str]:
    """codex 텔레그램 브릿지 재시작 명령(플랫폼 분기).

    macOS 노드는 launchd 잡(노드별 라벨)으로, Linux 노드는 systemd user unit
    (codex-bridge.service)으로 브릿지를 관리한다. 기존엔 launchctl 만 호출해
    launchctl 부재인 Linux 노드에서 재시작 버튼이 무동작이었다(T-260630-18, PR #246 리뷰노트).
    ※ 노드 별칭을 예시로 적지 않는다 — 공개 export 어휘 게이트가 금지어로 본다 (T-260729-023).
    """
    if sys.platform == "darwin":
        return [
            "launchctl",
            "kickstart",
            "-k",
            f"gui/{os.getuid()}/{codex_bridge_launchd_label(node)}",
        ]
    unit = os.environ.get("CODEX_BRIDGE_SYSTEMD_UNIT", "codex-bridge.service")
    return ["systemctl", "--user", "restart", unit]


def restart_codex_bridge(node: str) -> None:
    subprocess.Popen(
        codex_bridge_restart_command(node),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def parse_codex_footer_status(screen: str) -> dict[str, str]:
    lines = [" ".join(line.strip().split()) for line in clean_pane_lines(screen)[-20:]]

    def footer_continuation(line: str) -> bool:
        return bool(
            line
            and (
                "·" in line
                or FOOTER_CONTEXT_RE.search(line)
                or FOOTER_FIVE_HOUR_RE.search(line)
                or FOOTER_WEEKLY_RE.search(line)
            )
        )

    for index in range(len(lines) - 1, -1, -1):
        if not FOOTER_CONTEXT_RE.search(lines[index]):
            continue
        start = index
        while start > 0 and index - start < 2 and footer_continuation(lines[start - 1]):
            start -= 1
        end = index
        while end < len(lines) - 1 and end - index < 2 and footer_continuation(lines[end + 1]):
            end += 1
        line = " ".join(lines[start : end + 1])
        parts = [part.strip() for part in line.split("·") if part.strip()]
        context_index = next(
            (index for index, part in enumerate(parts) if FOOTER_CONTEXT_RE.search(part)),
            -1,
        )
        if context_index < 0:
            continue
        context_match = FOOTER_CONTEXT_RE.search(parts[context_index])
        if not context_match:
            continue
        five_hour_left = ""
        weekly_left = ""
        for part in parts[context_index + 1 :]:
            if not five_hour_left and (match := FOOTER_FIVE_HOUR_RE.search(part)):
                five_hour_left = match.group("left")
                continue
            if not weekly_left and (match := FOOTER_WEEKLY_RE.search(part)):
                weekly_left = match.group("left")
                continue
        prefix = parts[:context_index]
        return {
            "model": prefix[0] if prefix else "",
            "path": prefix[1] if len(prefix) >= 2 else "",
            "context_used": context_match.group("used"),
            "five_hour_left": five_hour_left,
            # 78-col panes can truncate the weekly segment to "w…"; omit it rather
            # than touching the composer just to recover an optional value.
            "weekly_left": weekly_left,
        }
    return {}


def extract_unrecognized_slash_error(screen: str, command: str) -> str:
    normalized = command.strip().lower()
    if not normalized:
        return ""
    for line in reversed((screen or "").splitlines()):
        cleaned = line.strip()
        match = UNRECOGNIZED_COMMAND_RE.search(cleaned)
        if match and match.group("command").lower() == normalized:
            return cleaned
    return ""


def rollout_session_id(path: str) -> str:
    match = ROLLOUT_SESSION_ID_RE.search(str(path or "").replace("\\", "/"))
    return match.group(1).lower() if match else ""


def clear_identity_probe_ready(screen: str) -> bool:
    """Only probe a visibly idle main composer, preserving drafts and questions."""
    if (is_side_screen(screen) or screen_has_repl_busy_marker(screen)
            or parse_approval_prompt(screen) or parse_choice_prompt(screen)):
        return False
    lines = clean_pane_lines(screen)
    prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith(("›", "»"))]
    if not prompts or not CODEX_EMPTY_COMPOSER_RE.fullmatch(lines[prompts[-1]].strip()):
        return False
    footer = [line.strip() for line in lines[prompts[-1] + 1:] if line.strip()]
    return (len(footer) in (1, 2) and bool(parse_codex_footer_status(footer[0]))
            and (len(footer) == 1 or bool(CODEX_FOOTER_SHORTCUTS_OR_AGENTS_RE.fullmatch(footer[1]))))


def clear_probe_view_is_reset(screen: str) -> bool:
    """Recognize the empty view after Ctrl+L, before requesting fresh status."""
    if not clear_identity_probe_ready(screen):
        return False
    lines = clean_pane_lines(screen)
    prompt = max(i for i, line in enumerate(lines) if line.lstrip().startswith(("›", "»")))
    prefix = [line.strip() for line in lines[:prompt] if line.strip()]
    if not prefix:
        return True
    # Codex 0.162 keeps its title/cwd and, when space permits, a braille logo.
    # Only that decorative alphabet may follow the banner. Status fields,
    # transcript text and unknown chrome must still prevent a fresh probe.
    footer = parse_codex_footer_status("\n".join(lines[prompt + 1:]))
    if not (len(prefix) >= 2
            and CODEX_TITLE_RE.fullmatch(prefix[0])
            and prefix[1] == footer.get("path")):
        return False
    # With approvals and the sandbox both off, the 0.162 session header adds
    # exactly one "permissions: YOLO mode" line (tui history_cell/session.rs)
    # that survives Ctrl+L like the title/cwd. Other wording, the capitalized
    # status-card field and a repeated line stay unrecognized.
    logo = prefix[2:]
    if logo and logo[0] == "permissions: YOLO mode":
        logo = logo[1:]
    return all(CODEX_BRAILLE_ONLY_RE.fullmatch(line) for line in logo)


def clear_cropped_status_fields(screen: str) -> list[str]:
    """Recognize the native status layout when the screen top crops its start.

    A tall card (a wrapped thread name or session value) on a 55x23 alternate
    screen loses its title, then Model and later fields. Above the sole Session
    field only field rows and their indented value continuations may appear,
    up to Model or the first screen row, with the native identity fields in
    render order. A field the card always renders may be missing only above
    the first visible one, where only the cut-off continuation of an earlier
    value can remain.
    """
    rows = [line.rstrip() for line in ANSI_RE.sub("", screen).splitlines()]
    fields = [line.strip() for line in rows]
    sessions = [i for i, line in enumerate(fields) if CODEX_SESSION_FIELD_RE.match(line)]
    if len(sessions) != 1:
        return []
    order = [label for label, _ in CLEAR_STATUS_IDENTITY_FIELDS]
    seen: list[int] = []
    for row in reversed(rows[:sessions[0]]):
        if row.startswith("   "):
            continue
        match = CLEAR_STATUS_FIELD_ROW_RE.fullmatch(row)
        # Blank rows, transcript and other chrome do not belong to this part.
        if not match:
            return []
        # Newer Codex releases add fields; only the known ones carry evidence.
        if match[1] not in order:
            continue
        index = order.index(match[1])
        if seen and index >= seen[-1]:
            return []
        seen.append(index)
        if index == 0:
            break
    if len(seen) < 2 or any(always and index > seen[-1] and index not in seen
                            for index, (_, always) in enumerate(CLEAR_STATUS_IDENTITY_FIELDS)):
        return []
    if any((match := CLEAR_STATUS_FIELD_ROW_RE.fullmatch(row)) and match[1] in order
           for row in rows[sessions[0] + 1:]):
        return []
    # Preserve blank rows: they must not join unrelated UUID fragments.
    return fields


def clear_status_session_id(screen: str, *, allow_cropped: bool = False) -> str:
    """Read one native status field, including narrow TUI hard wraps."""
    lines = ANSI_RE.sub("", screen).splitlines()
    starts = [i for i, line in enumerate(lines) if line.strip().startswith("╭")]
    if not starts:
        headers = [i for i, line in enumerate(lines)
                   if CODEX_TITLE_LINE_RE.fullmatch(line)]
        if len(headers) == 1:
            fields = [line.strip() for line in lines[headers[0] + 1:]]
        elif not headers and allow_cropped:
            # 55x23 alternate screens crop the command and title. This path
            # is allowed only after observing the empty Ctrl+L view locally.
            fields = clear_cropped_status_fields(screen)
            if not fields:
                return ""
        else:
            return ""
    else:
        box = lines[starts[-1]:]
        ends = [i for i, line in enumerate(box) if line.strip().startswith("╰")]
        if not ends:
            return ""
        box = box[:ends[0] + 1]
        if not any(CODEX_PRODUCT_NAME in line for line in box):
            return ""
        fields = [match[1].strip() if (match := re.fullmatch(r"\s*│(.*)│\s*", line))
                  else "" for line in box]
    sessions = [(i, match[1]) for i, line in enumerate(fields)
                if (match := CODEX_SESSION_FIELD_VALUE_RE.fullmatch(line))]
    if len(sessions) != 1:
        return ""
    index, value = sessions[0]
    for continuation in fields[index + 1:index + 4]:
        if len(value) >= 36:
            break
        # Only adjacent UUID fragments belong to this field. A blank line,
        # another label, a prompt or prose must never supply a missing suffix.
        if not re.fullmatch(r"[0-9a-fA-F-]+", continuation):
            break
        value += continuation
    return value.lower() if re.fullmatch(
        r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}", value) else ""


def _incomplete_resume_uuid_open(line: str) -> bool:
    """True when TUI wrap split ``(uuid)`` so this line ends inside the id.

    Includes a bare trailing ``(`` (0 hex chars) and a full 36-char id that is
    still missing the closing ``)``. A complete ``(uuid)`` at end of line is
    not incomplete.
    """
    if CLEAR_RESUME_UUID_AT_END_RE.search(line or ""):
        return False
    return bool(CLEAR_RESUME_UUID_INCOMPLETE_OPEN_RE.search(line or ""))


def resume_hint_session_id(screen: str) -> str:
    """UUID from a native /clear resume receipt.

    Same-line receipts still match. Hermes 81-col hard-wraps the title so the
    UUID may sit on the next line as ``(uuid)``, at the end of a wrapped title
    fragment, or split mid-token (``(01a`` / ``08f32-…c)``). ``capture-pane -J``
    does not join Codex TUI wrap. Only the intro plus the next adjacent
    non-empty title/UUID lines are scanned and concatenated without inserting
    characters. A blank line ends the block so a later paragraph UUID is not
    bound. Unrelated ``(`` lines still stop the block. Quoted/prompt prefixes
    are skipped. Whole-screen DOTALL is not used.
    """
    lines = [ANSI_RE.sub("", line or "").strip() for line in (screen or "").splitlines()]
    for index, stripped in enumerate(lines):
        if not stripped or stripped.startswith("›") or stripped.startswith(">"):
            continue
        match = CLEAR_RESUME_HINT_RE.search(stripped)
        if match:
            return match.group(1).lower()
        if not CLEAR_RESUME_HINT_INTRO_RE.search(stripped):
            continue
        if CLEAR_RESUME_UUID_LINE_RE.match(stripped):
            continue
        block = [stripped]
        for follow in lines[index + 1 : index + 1 + CLEAR_RESUME_HINT_WRAP_LINES]:
            if not follow:
                break
            if follow.startswith("›") or follow.startswith(">"):
                break
            uuid_only = CLEAR_RESUME_UUID_LINE_RE.match(follow)
            if uuid_only:
                return uuid_only.group(1).lower()
            uuid_at_end = CLEAR_RESUME_UUID_AT_END_RE.search(follow)
            if uuid_at_end:
                return uuid_at_end.group(1).lower()
            if CLEAR_RESUME_HINT_RE.search(follow):
                break
            if CLEAR_IDLE_COMPOSER_RE.search(follow):
                break
            if CLEAR_DISABLED_RE.search(follow):
                break
            if follow.startswith("■") or follow.startswith("Booting "):
                break
            if "(" in follow and not _incomplete_resume_uuid_open(follow):
                break
            block.append(follow)
        joined = "".join(block)
        joined_match = CLEAR_RESUME_HINT_RE.search(joined)
        if joined_match:
            return joined_match.group(1).lower()
        # Intro without an adjacent receipt UUID is not a receipt.
    return ""


def visible_screen_confirms_clear_reset(screen: str, watch: dict[str, Any] | None = None) -> bool:
    """Visible-pane resume hint after /clear. Blank, boot leftovers, quotes, and failed clear are not reset."""
    text = ANSI_RE.sub("", screen or "")
    if not text.strip():
        return False
    if screen_has_repl_busy_marker(text):
        return False
    if "'/clear' is unavailable in side conversations" in text:
        return False
    if CLEAR_DISABLED_RE.search(text):
        return False
    if extract_unrecognized_slash_error(text, "/clear"):
        return False
    if not CLEAR_IDLE_COMPOSER_RE.search(text):
        return False
    seen = resume_hint_session_id(text)
    if not seen:
        return False
    watch = watch or {}
    if watch.get("before_had_resume_hint") and seen == str(watch.get("before_resume_id") or "").lower():
        return False
    expected = rollout_session_id(str(watch.get("before_path") or ""))
    if expected and seen != expected:
        return False
    return True


def _clean_terminal_line(raw_line: str) -> str:
    line = ANSI_RE.sub("", raw_line).strip()
    if "│" in raw_line:
        parts = raw_line.split("│")
        line = "│".join(parts[1:-1]).strip() if len(parts) >= 3 else line.strip(" │")
    return re.sub(r"\s{2,}", " ", line).strip()


FAST_MODE_NOTICE = {
    "on": "패스트모드 켜졌습니다",
    "off": "패스트모드 꺼졌습니다",
}
FAST_OBSERVE_CONFIRM_POLLS = 2


def current_composer_footer_region(screen: str) -> str:
    """Status lines below the last TUI composer ``›``.

    Real 0.153.4 captures keep the live footer under ``› Ask Codex…``.
    Transcript examples, code, and old footers sit above that prompt.
    """
    lines = clean_pane_lines(screen or "")
    last_prompt = None
    for index, line in enumerate(lines):
        if line.strip().startswith("›"):
            last_prompt = index
    if last_prompt is None:
        return ""
    below = list(lines[last_prompt + 1 :])
    while below and not below[-1].strip():
        below.pop()
    return "\n".join(below)


def submit_screen_guard_enabled() -> bool:
    # 0 이면 붙여 넣기 앞과 첫 Enter 앞에서 입력칸을 확인하지 않는다(되풀이 Enter 의 조건은 그대로다).
    # 코덱스가 입력칸 모양을 바꿔 확인이 늘 실패할 때 쓰는 비상 스위치다 (T-261225-012).
    return bool_env("CRB_SUBMIT_SCREEN_GUARD", True)


class SubmitBlocked(RuntimeError):
    """입력칸에 우리 글이 안 보여서 Enter 를 치지 않았다 (T-261225-012).

    pasted=False 는 붙여 넣기 전에, True 는 붙여 넣은 뒤에 멈춘 것이다. 어느 쪽이든 글은 제출되지 않았다.
    """

    def __init__(self, reason: str, *, pasted: bool) -> None:
        super().__init__(f"submit blocked: {reason}")
        self.pasted = pasted


COMPOSER_MATCH_MIN_CHARS = 8


def compact_screen_text(text: str) -> str:
    """줄바꿈 자리와 안 보이는 글자는 화면이 정하므로 빼고 견준다."""
    return re.sub(r"[\s\u200b-\u200d\u2060\ufe0e\ufe0f\ufeff]+", "", text)


def codex_composer_box(screen: str, ours: str = "") -> list[str] | None:
    """마지막 「›」 줄부터 화면 끝까지(입력칸 글과 아래 상태 줄). 입력칸이 아니면 None (T-261225-012).

    허가·질문 창은 입력칸을 밀어내고 그 자리에 뜬다. 그때 마지막 「›」 는 보기 줄이거나 대화에 남은 옛 글이다.
    ours 는 우리가 붙인 글이다. 그 글에 든 번호 목록이나 단추 안내 문구를 창으로 오해하지 않게 한다.
    """
    lines = clean_pane_lines(screen or "")
    start = next((i for i in range(len(lines) - 1, -1, -1) if lines[i].startswith(("›", "»"))), None)
    if start is None:
        return None
    box = [lines[start][1:]]
    for line in lines[start + 1:]:
        if line.startswith((f"• {QUEUED_INPUTS_TITLE}", f"• {QUEUED_INPUTS_LEGACY_TITLE}")):
            break
        if line.startswith(("•", "◦", "■")):
            return None  # 대화 줄이 이어진다 = 이 「›」 는 이미 보낸 글이다
        box.append(line)
    rows = [line.strip() for line in lines[start + 1:] if line.strip()]
    own = compact_screen_text(ours)
    if any(CODEX_DIALOG_HINT_RE.search(row) and compact_screen_text(row) not in own for row in rows[-3:]):
        return None
    if not composer_footer_visible(box):
        first = box[0].strip()
        if OPTION_LINE_RE.match(first) and compact_screen_text(first) not in own:
            return None
    return box


def composer_footer_visible(box: list[str]) -> bool:
    rows = [line for line in box[1:] if line.strip()]
    return any(CODEX_COMPOSER_FOOTER_RE.search(row) for row in rows[-3:])


def composer_box_is_empty(box: list[str]) -> bool:
    return bool(CODEX_EMPTY_COMPOSER_RE.fullmatch("› " + box[0].strip()))


def composer_box_holds_prompt(box: list[str] | None, prompt: str) -> bool:
    """입력칸에 보이는 글이 우리가 붙인 글인가. 긴 글은 접힌 표시나 화면에 남은 끝부분으로 알아본다."""
    ours = compact_screen_text(prompt)
    if not box or not ours or composer_box_is_empty(box):
        return False
    whole = compact_screen_text("".join(box))
    if is_codex_slash_command(prompt):
        return whole.startswith(ours)
    pasted = CODEX_PASTED_CONTENT_RE.search(whole)
    if pasted and int(pasted[1]) == len(prompt):
        return True
    shown = ""
    for line in box:
        shown += compact_screen_text(line)
        if shown == ours or (len(shown) >= COMPOSER_MATCH_MIN_CHARS and ours.endswith(shown)):
            return True
    # 사람이 쓰던 글 뒤에 붙은 경우.
    return len(ours) >= COMPOSER_MATCH_MIN_CHARS and ours in whole


def composer_box_head(box: list[str] | None) -> str:
    """입력칸 글의 첫 문단. 비었거나 안내 문구뿐이면 ""."""
    if not box or composer_box_is_empty(box):
        return ""
    end = next((i for i, line in enumerate(box) if not line.strip()), len(box))
    return compact_screen_text("".join(box[:end]))


def fast_model_identity(model: str) -> str:
    tokens = model.split()
    if tokens and tokens[-1].lower() == "fast":
        tokens = tokens[:-1]
    return " ".join(tokens)


def parse_fast_mode_state(screen: str) -> tuple[str | None, str]:
    """Current Fast tier from the live footer under the composer.

    Isolated CLI 0.153.4:
    off ``gpt-6-astra xhigh · … · Context N% used``
    on  ``gpt-6-astra xhigh fast · … · Context N% used``
    A-fast then ``gpt-5.3-codex-spark high · …`` has no fast token and is a
    model change, not /fast off. Historical body footers are ignored.
    """
    region = current_composer_footer_region(screen)
    if not region.strip():
        return None, ""
    footer = parse_codex_footer_status(region)
    model = str(footer.get("model") or "").strip()
    if not footer or not footer.get("context_used") or not model:
        return None, ""
    tokens = model.split()
    if not tokens:
        return None, ""
    if tokens[-1].lower() == "fast":
        if len(tokens) < 2:
            return None, ""
        return "on", "footer"
    return "off", "footer"


def parse_fast_mode_observation(screen: str) -> tuple[str | None, str, str]:
    parsed, evidence = parse_fast_mode_state(screen)
    if parsed is None:
        return None, "", ""
    region = current_composer_footer_region(screen)
    footer = parse_codex_footer_status(region)
    return parsed, evidence, fast_model_identity(str(footer.get("model") or ""))


def extract_fast_mode_notice(screen: str) -> str:
    state, _evidence = parse_fast_mode_state(screen)
    return FAST_MODE_NOTICE.get(state or "", "")


def suffix_from_metadata(file_name: str = "", mime_type: str = "", default: str = ".bin") -> str:
    suffix = Path(file_name or "").suffix.lower()
    if suffix:
        return suffix
    guessed = mimetypes.guess_extension(mime_type or "")
    return guessed.lower() if guessed else default


def command_available(command: str) -> bool:
    if not command:
        return False
    if "/" in command:
        return Path(command).exists()
    return shutil.which(command) is not None


def truncate_text(text: str, limit: int = 12000) -> str:
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + f"\n\n[truncated {len(text) - limit} chars]"


def strip_node_emoji_header(text: str) -> str:
    lines = (text or "").strip().splitlines()
    if not lines:
        return ""
    if lines[0].strip() in NODE_EMOJI_LINES:
        return "\n".join(lines[1:]).strip()
    return "\n".join(lines).strip()


def strip_inline_node_emoji_header(text: str) -> str:
    lines = (text or "").splitlines()
    if not lines:
        return text
    first = lines[0].lstrip()
    for emoji in NODE_EMOJI_LINES:
        if first.startswith(emoji):
            rest = first[len(emoji) :]
            if rest and rest[0].isspace():
                lines[0] = rest.lstrip()
                return "\n".join(lines).strip()
    return text


def format_reasoning_mirror(text: str) -> str:
    # 자르기 前에 중화한다 (T-260728-076, 원본 T-260728-095/100) — 뒤에 자르면
    # 마커가 반쪽으로 잘려('<추천답변 class="au') 정규식이 못 잡고, 볼드는 짝이
    # 갈라져 '**잘린' 처럼 여는 별표만 남는다.
    neutralized = SUGGESTED_REPLY_MARKER_TAG_RE.sub("", text)
    neutralized = SUGGESTED_REPLY_MARKER_TAIL_RE.sub("", neutralized)
    neutralized = MIRROR_BOLD_RE.sub(r"\1", neutralized)
    body = truncate_text(strip_node_emoji_header(neutralized), REASONING_MIRROR_LIMIT).strip()
    return f"{REASONING_HEADER}\n{body}" if body else ""


def flow_mirror_enabled(configured_enabled: bool = False) -> bool:
    """Return the explicit env toggle, runtime flag, or a test/config override.

    An explicit ``CRB_FLOW_MIRROR`` value wins over the flag.  With neither
    present the feature is OFF.  ``configured_enabled`` supports an explicitly
    constructed Config while production Config remains default-OFF and observes
    flag creation/removal at runtime.
    """
    configured = os.environ.get(FLOW_MIRROR_ENV)
    if configured is not None and configured.strip():
        return configured.strip().lower() in {"1", "true", "yes", "on"}
    return os.path.exists(FLOW_MIRROR_FLAG) or configured_enabled


def flow_mirror_detail_enabled() -> bool:
    """True restores previous tool/command/path lines. Default is easy Korean stages."""
    return _flow_progress.detail_enabled(FLOW_MIRROR_DETAIL_ENV, FLOW_MIRROR_DETAIL_FLAG)


def flow_done_label(status: str) -> str:
    if status == "context_changed":
        return "새 요청으로 전환"
    return _flow_progress.flow_done_label(status)


def format_flow_elapsed(seconds: float) -> str:
    total = int(max(0.0, float(seconds)))
    if total < 60:
        return f"{total}초"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}분 {secs}초" if secs else f"{minutes}분"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}시간 {minutes}분" if minutes else f"{hours}시간"


def is_test_run_text(text: str) -> bool:
    return _flow_progress.is_test_run_text(text)


def parse_certain_test_result(text: str) -> str | None:
    """Disabled. Flow/tool/screen/commentary text is not a trusted current test result."""
    return _flow_progress.parse_certain_test_result(text)


def classify_flow_stage(name: str = "", detail: str = "", line: str = "") -> str:
    return _flow_progress.classify_flow_stage(name=name, detail=detail, line=line)


def user_visible_flow_line(text: str) -> str:
    return _flow_progress.user_visible_flow_line(text, detail=flow_mirror_detail_enabled())


def flow_context_summary(text: str, limit: int = 40) -> str:
    """Extract a stable, friendly one-line context for a live flow card."""
    for raw in strip_node_emoji_header(text or "").splitlines():
        line = " ".join(raw.strip().split())
        if not line or line in {FLOW_MIRROR_HEADER, AMBIENT_DIRECTIVE_HEADER, SENT_DIRECTIVE_HEADER}:
            continue
        if re.match(r"^from=\S+\s*\|?\s*task=", line, re.IGNORECASE):
            continue
        if "→" in line and TASK_ID_RE.search(line):
            continue
        line = re.sub(r"^\[[^\]]+\]\s*", "", line)
        if " — " in line and TASK_ID_RE.search(line.split(" — ", 1)[0]):
            line = line.split(" — ", 1)[1]
        line = re.sub(r"^T-\d{6}-\d+\s*(?:[—:|-]+\s*)?", "", line).strip()
        line = re.sub(r"(?:진행해\s*줘|진행해\s*주세요|해\s*줘|해\s*주세요)[.!]?\s*$", "", line).strip()
        if not line:
            continue
        return _flow_cap_text(line, limit)
    return "작업 진행"










def flow_card_steps(text: str, *, show_counts: bool | None = None, show_details: bool | None = None) -> tuple[list[str], str]:
    """Group consecutive identical tool labels and return rendered lines/current step."""
    detailed = flow_mirror_detail_enabled() if show_counts is None else show_counts
    keep_details = flow_mirror_detail_enabled() if show_details is None else show_details
    return _flow_progress.collapse_flow_steps(
        flow_mirror_body(text),
        detail=bool(detailed and keep_details),
    )


def format_flow_mirror(
    text: str,
    *,
    node: str = "",
    emoji: str = "",
    context: str = "",
    now: datetime | None = None,
    autonomous: bool = False,
    done_label: str = "",
    elapsed_text: str = "",
    verify_line: str = "",
) -> str:
    lines, current = flow_card_steps(text)
    if not lines:
        return ""
    default_node, default_emoji = node_defaults()
    node_token = node or default_node
    label, mapped_emoji = node_label_emoji(node_token)
    label = label or node_token or "작업 노드"
    node_emoji = emoji or mapped_emoji or default_emoji
    # 쌍둥이 렌더러 — claude-telegram-bridge.py 의 동명 함수와 같은 이유로 "갱신" 라벨을 단다.
    # (두 카드 형식이 갈라지면 사용자가 노드마다 다른 규칙을 외워야 한다, T-260727-068)
    timestamp = (now or datetime.now(KST)).astimezone(KST).strftime("%H:%M")
    header = f"{node_emoji} {label} · {flow_context_summary(context)} · 갱신 {timestamp}"
    if verify_line and verify_line not in lines:
        lines.append(verify_line)
    if done_label:
        footer = f"→ {done_label} · 소요 {elapsed_text}" if elapsed_text else f"→ {done_label}"
    else:
        state = "노드 자율 진행중" if autonomous else "진행중"
        footer = f"→ {state} · 현재: {current}"
    available = max(1, FLOW_MIRROR_LIMIT - len(header) - len(footer) - 4)
    while len(lines) > 1 and len("\n".join(lines)) > available:
        lines.pop(0)
    body = "\n".join(lines)
    if len(body) > available:
        body = body[: max(1, available - 1)].rstrip() + "…"
    return f"{header}\n\n{body}\n\n{footer}"


def flow_mirror_body(text: str) -> str:
    return truncate_text(strip_node_emoji_header(text), FLOW_MIRROR_LIMIT).strip()


def format_ambient_directive(
    gist: str,
    from_node: str | None = None,
    task: str | None = None,
    self_emoji: str | None = None,
    self_alias: str | None = None,
    instruction_author: str | None = None,
    delivery_program: str | None = None,
) -> str:
    # ⚙️ A2 받은-지시 카드 본문 — directive-received-ack.sh 가 신호로 남긴 디렉티브 gist
    # (이미 보일러플레이트 헤더 제거된 1~2줄)에 "발신 → 수신 · task" 라우트 줄을 얹는다.
    # from/task 는 신호 메타. claude-telegram-bridge.py format_ambient_directive 동형
    # (claude 는 full text 파싱, codex 는 신호 메타 사용). (T-260630-33)
    body = (gist or "").strip()
    # T-260922-014: a transport node is not a person or an application.
    route_line = ""
    if from_node:
        label, emoji = node_label_emoji(from_node)
        sender = f"{emoji} {label}".strip()
        recv = self_emoji if self_emoji is not None else node_defaults()[1]
        route_line = f"전달 기기: {sender} → {recv}"
        if task:
            route_line = f"{route_line} · {task}"
    parts: list[str] = []
    if route_line:
        parts.append(route_line)
        def recorded(value):
            return re.sub(r"\s+", " ", value).strip()[:80] if isinstance(value, str) and value.strip() else "미확인"
        parts.append(f"지시자: {recorded(instruction_author)} · 전달 프로그램: {recorded(delivery_program)}")
    if body:
        parts.append(body)
    elif task and not route_line:
        parts.append(task)
    out = "\n".join(parts)[:AMBIENT_DIRECTIVE_LIMIT].strip()
    return f"{AMBIENT_DIRECTIVE_HEADER}\n{out}" if out else ""


_DIRECTIVE_ROUTE_META_RE = re.compile(
    r"^from=\S+\s*\|?\s*task=(?:T-[0-9A-Za-z-]+)?(?:\s*\|\s*title=.*)?$",
    re.IGNORECASE,
)
_DIRECTIVE_REPORT_META_RE = re.compile(
    r"^(?:engine=[^\s|]+\s+)?task=T-[0-9A-Za-z-]+\s+title=.*$",
    re.IGNORECASE,
)
_DIRECTIVE_BOILERPLATE_RE = re.compile(
    r"^\[(?:claude-skills HEAD|CLAUDE-REVIEW-ROUTE|NODE-ACK-)",
    re.IGNORECASE,
)


def strip_internal_prompt_headers(text: str) -> str:
    """Remove only leading transport metadata before rendering a DM card."""
    lines = strip_suggested_generation_instruction(text).splitlines()
    while lines:
        first = lines[0].strip()
        if not first:
            lines.pop(0)
            continue
        if not (
            _DIRECTIVE_ROUTE_META_RE.match(first)
            or _DIRECTIVE_REPORT_META_RE.match(first)
            or _DIRECTIVE_BOILERPLATE_RE.match(first)
        ):
            break
        lines.pop(0)
    return "\n".join(lines).strip()


def format_mac_report(text: str) -> str | None:
    """Recognize only a leading mac-report envelope, retaining the full report."""
    lines = (text or "").strip().splitlines()
    route = ""
    if lines and re.fullmatch(r"\[[^\]\n]+(?:→|->)[^\]\n]+\]", lines[0].strip()):
        route = lines.pop(0).strip()[1:-1].strip()
    if not lines:
        return None
    title = re.fullmatch(r"\[Mac report title:\s*(.+)\]", lines[0].strip())
    if not title:
        return None
    lines.pop(0)
    if lines and re.fullmatch(r"\[Mac report engine:\s*[^\]]+\]", lines[0].strip()):
        lines.pop(0)
    from terminal_turn_mirror import mask_secrets
    parts = ["📨 받은 보고", route, "제목: " + title.group(1), "\n" + "\n".join(lines).strip()]
    return mask_secrets("\n".join(part for part in parts if part).strip())


def format_sent_directive(text: str, from_alias: str, to_alias: str) -> str:
    report = format_mac_report(text)
    if report is not None:
        return report
    body = strip_internal_prompt_headers(
        strip_inline_node_emoji_header(strip_node_emoji_header(text or ""))
    )
    if not body:
        return ""
    if (from_alias or "").strip() == (to_alias or "").strip():
        # T-260910-012: 함대는 보낸 지시, 터미널 경로 입력은 수신 전문. 400자 gist 금지.
        try:
            import terminal_turn_mirror as _turn_mirror
        except ImportError:
            _turn_mirror = None
        if _turn_mirror is not None and _turn_mirror.is_approved_fleet_prompt(text or ""):
            return _turn_mirror.format_sent_directive(text or "")
        masked = (_turn_mirror.mask_secrets(body) if _turn_mirror is not None else body).strip()
        return f"{TERMINAL_INPUT_HEADER}\n{masked}" if masked else ""
    sender_label, sender_emoji = node_label_emoji(from_alias)
    receiver_label, receiver_emoji = node_label_emoji(to_alias)
    sender = f"{sender_emoji} {sender_label}".strip()
    receiver = f"{receiver_emoji} {receiver_label}".strip()
    route_line = f"{sender} → {receiver}" if sender or receiver else ""
    parts = [part for part in (route_line, body) if part]
    gist = "\n".join(parts)[:AMBIENT_DIRECTIVE_LIMIT].strip()
    return f"{SENT_DIRECTIVE_HEADER}\n{gist}" if gist else ""


def flow_step_summary(text: str, limit: int = FLOW_MIRROR_LINE_LIMIT) -> str:
    """One clean line for a single flow step (claude parity).

    Collapse all whitespace into a single line, drop node/reasoning headers, and
    hard-truncate with an ellipsis — NO multi-line ``[truncated]`` footer. This
    keeps each accumulated step short so many fit inside one edit-in-place card
    instead of overflowing FLOW_MIRROR_LIMIT into multiple long messages.
    """
    body = " ".join(strip_node_emoji_header(text).split())
    if body.startswith(REASONING_HEADER):
        body = body[len(REASONING_HEADER) :].strip()
    # function_call one-liners ("• <label> · <detail>") are already collapsed and
    # length-capped (no ellipsis) by function_call_flow_summary — keep them whole
    # so the claude-parity flow card shows the full tool detail. (T-260628-43)
    if body.startswith("• "):
        return body.strip()
    if len(body) > limit:
        body = body[:limit].rstrip() + "…"
    return body.strip()


# Tool-call → Korean label map for the flow card (claude parity). Each codex
# function_call becomes ONE short line "• <label> · <detail>" instead of long
# commentary prose that overflowed and got ellipsis-truncated. (T-260628-43)
TOOL_LABEL_KO = {
    "exec_command": "▶ 실행",
    "write_stdin": "⌨️ 입력",
    "apply_patch": "🖊 편집",
    "view_image": "🖼 이미지 확인",
    "imagegen": "🎨 이미지 생성",
    "update_plan": "🗂 계획",
    # 구 라벨의 U+26A1 은 노드 이모지와 겹쳐 공개 export 어휘 게이트에 걸린다.
    # 일반 아이콘으로 교체했고, 주석에도 글리프를 직접 쓰지 않는다 (T-260729-023).
    "parallel": "⏩ 병렬 실행",
    "web": "🌐 브라우저",
    "web_open": "🌐 브라우저",
    "open_page": "🌐 브라우저",
    "search": "🌐 웹 검색",
    "web_search": "🌐 웹 검색",
    "finance": "📈 금융 조회",
    "weather": "🌤 날씨 조회",
    "sports": "🏟 스포츠 조회",
    "time": "🕒 시간 조회",
}

# Substring families: when an exact name is not in TOOL_LABEL_KO, match these
# family keywords so vendor-prefixed tool names (e.g. "browser.web_search")
# still get the right Korean label.
TOOL_LABEL_FAMILIES = (
    ("web_search", "🌐 웹 검색"),
    ("search", "🌐 웹 검색"),
    ("finance", "📈 금융 조회"),
    ("weather", "🌤 날씨 조회"),
    ("sports", "🏟 스포츠 조회"),
    ("time", "🕒 시간 조회"),
)

PATCH_TARGET_RE = re.compile(
    r"^\*\*\*\s+(?:Update|Add|Delete)\s+File:\s*(?P<target>.+?)\s*$",
    re.MULTILINE,
)

FLOW_TOOL_DETAIL_LIMIT = 140

# T-260706-01 (2026-07-06 '코덱스 흐름카드 규칙요약' 요청): 셸 명령 원문을
# 말줄임으로 자르는 대신 코드 규칙으로 '동작+대상'만 추출 — claude 카드(모델이 붙인 짧은
# 설명)와 정보밀도 패리티. LLM 호출 0 (토큰 비용 0).
FLOW_SUMMARY_MAX_SEGMENTS = 3
FLOW_SUMMARY_TOKEN_CAP = 40
FLOW_SUMMARY_QUOTED_CAP = 20
_SHELL_WRAPPER_NAMES = {"bash", "sh", "zsh", "dash"}
_SHELL_NOISE_COMMANDS = {"cd", "set", "export", "trap", "true", ":", "sleep"}
_PYTHON_NAMES_RE = re.compile(r"^python[0-9.]*$")
_REDIRECT_DROP_RE = re.compile(r"^\d*>>?(&\d+|/dev/null)$|^</dev/null$")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _flow_cap_text(text: str, cap: int) -> str:
    """cap 초과 시 단어 경계에서 자르고 '…' — 흐름카드 요약용 미니 컷."""
    if len(text) <= cap:
        return text
    cut = text[:cap]
    sp = cut.rfind(" ")
    if sp > 0:
        cut = cut[:sp]
    return cut.rstrip() + "…"


def _flow_shorten_token(token: str) -> str:
    """경로는 basename 으로, 인용 문자열/장토큰은 컷 — 폰 카드 가독성용."""
    if " " in token:  # shlex 언쿼트된 인용 문자열
        return _flow_cap_text(token, FLOW_SUMMARY_QUOTED_CAP)
    if "/" in token and not token.startswith("-") and not token.startswith("http"):
        stripped = token.rstrip("/")
        base = stripped.rsplit("/", 1)[-1]
        if base:
            token = base + ("/" if token.endswith("/") else "")
    if len(token) > FLOW_SUMMARY_TOKEN_CAP:
        token = token[: FLOW_SUMMARY_TOKEN_CAP - 1].rstrip() + "…"
    return token


def _flow_split_segments(cmd: str) -> list[str]:
    """&&·||·|·;·& 를 인용부호 밖에서만 분할 (2>&1 의 & 는 리다이렉트라 제외)."""
    segments: list[str] = []
    buf: list[str] = []
    quote = ""
    i = 0
    while i < len(cmd):
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        two = cmd[i : i + 2]
        if two in ("&&", "||"):
            segments.append("".join(buf))
            buf = []
            i += 2
            continue
        if ch in "|;" or (ch == "&" and (i == 0 or cmd[i - 1] != ">")):
            segments.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(ch)
        i += 1
    segments.append("".join(buf))
    return [seg.strip() for seg in segments if seg.strip()]


def _flow_summarize_segment(segment: str) -> str | None:
    """세그먼트 1개 → '명령 [대상 최대 2]' 요약. 노이즈면 None, 파싱 불능이면 ValueError."""
    heredoc = segment.find("<<")
    if heredoc >= 0:
        segment = segment[:heredoc].strip()
    if not segment:
        return None
    tokens = shlex.split(segment)  # 인용 불균형 시 ValueError → 호출측 폴백
    while tokens and _ENV_ASSIGN_RE.match(tokens[0]):
        tokens.pop(0)
    if not tokens:
        return None

    head = tokens[0].rstrip("/").rsplit("/", 1)[-1] or tokens[0]
    rest = tokens[1:]

    # 셸 래퍼(bash -lc "...") 언랩 → 내부 명령을 재귀 요약
    if head in _SHELL_WRAPPER_NAMES:
        flags = [t for t in rest if t.startswith("-")]
        inner = next((t for t in rest if not t.startswith("-")), "")
        if any("c" in f for f in flags) and inner:
            return summarize_shell_command(inner) or None

    if head in _SHELL_NOISE_COMMANDS:
        return None

    # python -m mod → mod 가 명령 / python script.py → 스크립트 basename 노출
    if _PYTHON_NAMES_RE.match(head) and rest:
        if rest[0] == "-m" and len(rest) >= 2:
            head = rest[1]
            rest = rest[2:]
        elif rest[0].endswith(".py"):
            head = f"{head} {_flow_shorten_token(rest[0])}"
            rest = rest[1:]
    elif head in {"git", "gh", "npm", "cargo", "docker", "flutter", "dart", "systemctl", "tmux"} and rest and not rest[0].startswith("-"):
        head = f"{head} {rest[0]}"
        rest = rest[1:]

    salient: list[str] = []
    idx = 0
    while idx < len(rest):
        token = rest[idx]
        idx += 1
        if _REDIRECT_DROP_RE.match(token):
            continue
        if token in {">", ">>"}:
            if idx < len(rest):
                salient.append(">" + _flow_shorten_token(rest[idx]))
                idx += 1
            continue
        if token.startswith("-") and len(token) > 1:
            continue
        if not any(ch.isalnum() for ch in token):
            continue
        if len(salient) < 2:
            salient.append(_flow_shorten_token(token))

    if head == "echo" and not salient:
        return None  # 구분선 echo(===) 노이즈
    return " ".join([head, *salient]).strip()


def summarize_shell_command(cmd: str) -> str:
    """셸 명령 원문 → 규칙 요약 (T-260706-01). 파싱 불능/전부 노이즈면 원문 반환."""
    original = (cmd or "").strip()
    if not original:
        return original
    try:
        summaries: list[str] = []
        for segment in _flow_split_segments(original):
            summary = _flow_summarize_segment(segment)
            if summary:
                summaries.append(summary)
    except ValueError:
        return original
    if not summaries:
        return original
    shown = summaries[:FLOW_SUMMARY_MAX_SEGMENTS]
    out = " → ".join(shown)
    remaining = len(summaries) - len(shown)
    if remaining > 0:
        out += f" +{remaining}"
    return out


def compact_flow_detail(detail: str, limit: int = FLOW_TOOL_DETAIL_LIMIT) -> str:
    """flow 카드 detail 컷 — T-260705-12 (사용자 제보 '쓰다가 끊긴 느낌').

    limit 초과 시 토큰(공백) 경계에서 자르고 '…' 를 붙인다. 경계가 컷 지점에서
    너무 멀면(마지막 30자 밖) 하드컷+…. limit 이하는 원문 그대로. 기존
    'no ellipsis (claude parity)' 규칙은 결과 비대칭이라 폐기 — claude 카드는
    짧은 설명문(description)이라 컷에 거의 안 걸리지만 codex 카드는 셸 명령
    원문이라 항상 걸려 mid-token 끊김('port=922' 류)으로 보였다."""
    if len(detail) <= limit:
        return detail
    cut = detail[:limit]
    sp = cut.rfind(" ")
    if sp >= limit - 30:
        cut = cut[:sp]
    return cut.rstrip(" ·|&;,(") + "…"


GENERIC_DETAIL_KEYS = (
    "path",
    "file_path",
    "query",
    "q",
    "url",
    "pattern",
    "prompt",
    "skill",
    "location",
    "ticker",
    "ref_id",
    "uri",
    "workdir",
    "element",
    "selector",
    "text",
)


def flow_tool_short_name(name: str) -> str:
    key = (name or "tool").strip()
    if "__" in key:
        key = key.rsplit("__", 1)[-1]
    elif "." in key:
        key = key.rsplit(".", 1)[-1]
    return key or "tool"


def tool_label_ko(name: str) -> str:
    key = (name or "").strip()
    if not key:
        return "🔧 tool"
    if key in TOOL_LABEL_KO:
        return TOOL_LABEL_KO[key]
    short = flow_tool_short_name(key)
    lowered = short.lower()
    if "click" in lowered or lowered in {"tap", "press"}:
        return "🖱 클릭"
    if "navigate" in lowered or lowered in {"goto", "open_url"}:
        return "🔗 이동"
    if lowered.startswith("browser_") or "browser" in lowered:
        return "🌐 브라우저"
    if "read" in lowered or lowered in {"cat", "open_file"}:
        return "📄 읽기"
    if any(token in lowered for token in ("edit", "patch", "write")):
        return "🖊 편집"
    if any(token in lowered for token in ("exec", "execute", "shell", "bash", "run_command")):
        return "▶ 실행"
    for family, label in TOOL_LABEL_FAMILIES:
        if family in lowered:
            return label
    return f"🔧 {short}"


def flow_tool_detail(name: str, detail: str) -> str:
    short = flow_tool_short_name(name).lower()
    value = " ".join((detail or "").split())
    if not value:
        return ""
    if "navigate" in short or short in {"goto", "open_url"}:
        parsed = urllib.parse.urlparse(value if "://" in value else f"https://{value}")
        return parsed.hostname or value
    if "read" in short:
        path = value.replace("\\", "/").rstrip("/")
        if "/" in path:
            return path.rsplit("/", 1)[-1]
    return value


def parse_tool_arguments(payload: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """Return (parsed_dict, raw_string) for a function_call payload.

    Reads ``arguments`` (or ``input``). A JSON-object string is parsed into a
    dict; a freeform string is kept as the raw value. (T-260628-43)
    """
    raw_value = payload.get("arguments")
    if raw_value is None:
        raw_value = payload.get("input")
    if isinstance(raw_value, dict):
        return raw_value, ""
    raw = str(raw_value or "")
    stripped = raw.strip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed, ""
    return {}, raw


def patch_target_from_text(text: str) -> str:
    match = PATCH_TARGET_RE.search(text or "")
    if not match:
        return ""
    return match.group("target").strip()


def tool_detail(name: str, args: dict[str, Any], raw: str) -> str:
    key = (name or "").strip()
    if key == "apply_patch":
        target = patch_target_from_text(raw) or patch_target_from_text(
            str(args.get("patch") or args.get("input") or "")
        )
        if target:
            return target
    if key == "exec_command":
        cmd = args.get("cmd")
        if isinstance(cmd, list):
            cmd = " ".join(str(part) for part in cmd)
        if cmd:
            # T-260706-01: 원문 대신 규칙 요약 — 말줄임 컷은 compact_flow_detail 최종 가드로만
            return summarize_shell_command(str(cmd))
    for detail_key in GENERIC_DETAIL_KEYS:
        value = args.get(detail_key)
        if value:
            if isinstance(value, list):
                value = " ".join(str(part) for part in value)
            return str(value)
    if raw.strip():
        return raw.strip()
    return ""


def function_call_flow_summary(payload: dict[str, Any]) -> str:
    name = str(payload.get("name") or "")
    args, raw = parse_tool_arguments(payload)
    label = tool_label_ko(name)
    detail = " ".join(tool_detail(name, args, raw).split())
    detail = flow_tool_detail(name, detail)
    detail = compact_flow_detail(detail)
    return f"{label} · {detail}".rstrip(" ·").rstrip() if not detail else f"{label} · {detail}"


_FLOW_SCREEN_BULLET_RE = re.compile(r"^\s*[•◦]\s+(?P<body>.*?)\s*$")
_FLOW_SCREEN_HOOK_RE = re.compile(
    r"^\d+\s+(?:Pre|Post)ToolUse\s+hooks?$",
    re.IGNORECASE,
)


def _join_screen_wrapped_parts(parts: list[str]) -> str:
    value = ""
    for part in parts:
        clean = " ".join(part.split())
        if not clean:
            continue
        if not value:
            value = clean
        elif value.endswith(("-", "/", "\\")):
            value += clean
        else:
            value += f" {clean}"
    return value.strip()


def _screen_command_detail(body: str, block: list[str]) -> str:
    parts = [body]
    for raw in block:
        line = raw.strip()
        if line.startswith("└"):
            break
        if line.startswith("│"):
            continuation = line[1:].strip()
            if continuation and not continuation.startswith("…"):
                parts.append(continuation)
    return _join_screen_wrapped_parts(parts)


def _screen_explored_detail(block: list[str]) -> str:
    parts: list[str] = []
    collecting = False
    for raw in block:
        line = raw.strip()
        if line.startswith(("└", "├")):
            line = line[1:].strip()
            collecting = True
        elif line.startswith("│"):
            if not collecting:
                continue
            line = line[1:].strip()
        elif not collecting:
            continue
        if not line:
            if collecting and parts:
                break
            continue
        if line.startswith("…") or "ctrl + t to view transcript" in line:
            continue
        if re.fullmatch(r"[─━═_\s]+", line):
            break
        parts.append(line)
    return _join_screen_wrapped_parts(parts)


def _screen_direct_action_detail(body: str, block: list[str]) -> str:
    parts = [body]
    for raw in block:
        line = raw.strip()
        if not line:
            break
        if line.startswith(("└", "├", "│", "…")):
            break
        if re.match(r"^(?:\d+\s|@@|[+-]{3})", line):
            break
        parts.append(line)
    detail = _join_screen_wrapped_parts(parts)
    return re.sub(r"\s*\(\+\d+(?:\s+-\d+)?\)\s*$", "", detail).strip()


def codex_screen_flow_summary(body: str, block: list[str] | None = None) -> str:
    """Map one allow-listed Codex TUI activity row to a Korean flow step."""
    value = " ".join((body or "").split())
    block = block or []
    if not value or value.startswith(("Working ", "Conversation interrupted")):
        return ""

    run_match = re.match(r"^(?:Ran|Running)\s+(.+)$", value, re.IGNORECASE)
    if run_match:
        command = _screen_command_detail(run_match.group(1), block)
        if _FLOW_SCREEN_HOOK_RE.fullmatch(command):
            return ""
        detail = compact_flow_detail(summarize_shell_command(command))
        return f"▶ 실행 · {detail}" if detail else "▶ 실행"

    explored_match = re.match(r"^Explored(?:\s+(.+))?$", value, re.IGNORECASE)
    if explored_match:
        detail = explored_match.group(1) or _screen_explored_detail(block)
        if detail:
            return codex_screen_flow_summary(detail)
        return "🔎 탐색"

    direct_actions = (
        (r"^(?:Read|Viewed)\s+(.+)$", "📄 읽기"),
        (r"^(?:Searched|Search)\s+(.+)$", "🔎 검색"),
        (r"^(?:Listed|List)\s+(.+)$", "📁 파일 찾기"),
        (r"^(?:Edited|Updated|Modified)\s+(.+)$", "🖊 편집"),
        (r"^(?:Added|Created|Wrote)\s+(.+)$", "🖊 작성"),
        (r"^(?:Deleted|Removed)\s+(.+)$", "🗑 삭제"),
    )
    for pattern, label in direct_actions:
        match = re.match(pattern, value, re.IGNORECASE)
        if match:
            detail = _screen_direct_action_detail(match.group(1), block)
            detail = compact_flow_detail(detail)
            return f"{label} · {detail}" if detail else label

    call_match = re.match(r"^(?:Called|Used)\s+([^\s(]+)(?:\s+(.+))?$", value, re.IGNORECASE)
    if call_match:
        label = tool_label_ko(call_match.group(1))
        detail = compact_flow_detail((call_match.group(2) or "").strip())
        return f"{label} · {detail}" if detail else label
    return ""


def extract_codex_flow_steps(screen: str) -> list[str]:
    """Extract best-effort tool/stage rows from the visible Codex REPL screen.

    Only known TUI activity verbs are accepted.  Assistant commentary and tool
    output remain excluded, which keeps an open-loop scrape from turning prose
    into false tool events.
    """
    lines = clean_pane_lines(screen or "")
    steps: list[str] = []
    for index, raw in enumerate(lines):
        match = _FLOW_SCREEN_BULLET_RE.match(raw)
        if not match:
            continue
        block: list[str] = []
        for following in lines[index + 1 :]:
            if _FLOW_SCREEN_BULLET_RE.match(following) or following.lstrip().startswith("›"):
                break
            block.append(following)
        summary = codex_screen_flow_summary(match.group("body"), block)
        if summary:
            steps.append(summary)
    if not steps and screen_has_repl_busy_marker(screen):
        return ["⏳ 작업 중"]
    return steps


def appended_flow_steps(previous: list[str], current: list[str]) -> list[str]:
    """Return screen steps appended after a possibly scrolled visible suffix."""
    if not current or previous == current:
        return []
    max_overlap = min(len(previous), len(current))
    for overlap in range(max_overlap, 0, -1):
        if previous[-overlap:] == current[:overlap]:
            return current[overlap:]
    return list(current)


def flow_mirror_dedup_key(text: str, scope: str = "") -> str:
    body = re.sub(r"\s+", " ", strip_node_emoji_header(text).strip())
    if not body:
        return ""
    digest = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()
    if scope:
        scope_digest = hashlib.sha256(
            normalize_prompt(scope).encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        return f"flow_mirror:{scope_digest}:{digest}"
    return f"flow_mirror:{digest}"


def is_copy_payload_message(text: str) -> bool:
    body = strip_node_emoji_header(text).strip()
    if not body:
        return False
    first_line = body.splitlines()[0].strip()
    return (
        first_line == "/goal"
        or first_line.startswith("/goal ")
        or first_line.startswith("상세스펙:")
        or first_line.startswith("상세 스펙:")
        or first_line.startswith("상세설명:")
        or first_line.startswith("상세 설명:")
        or re.match(r"^제목\s*:", first_line) is not None
        or re.match(r"^(내용|본문)\s*:", first_line) is not None
    )


def copy_payload_kind(text: str) -> str:
    body = strip_node_emoji_header(text).strip()
    if not body:
        return ""
    first_line = body.splitlines()[0].strip()
    if first_line == "/goal" or first_line.startswith("/goal "):
        return "goal"
    if (
        first_line.startswith("상세스펙:")
        or first_line.startswith("상세 스펙:")
        or first_line.startswith("상세설명:")
        or first_line.startswith("상세 설명:")
    ):
        return "spec"
    if re.match(r"^제목\s*:", first_line):
        return "title"
    if re.match(r"^(내용|본문)\s*:", first_line):
        return "content"
    return ""


def split_copy_payload_messages(text: str) -> list[str]:
    body = strip_node_emoji_header(text).strip()
    if not is_copy_payload_message(body):
        return []
    split_re = re.compile(
        r"\n(?=(?:/goal(?:\s|$)|상세\s*스펙:|상세\s*설명:|제목\s*:|(?:내용|본문)\s*:))"
    )
    starts = [0, *[match.start() + 1 for match in split_re.finditer(body)]]
    starts = sorted(set(starts))
    parts: list[str] = []
    for index, start in enumerate(starts):
        end = starts[index + 1] if index + 1 < len(starts) else len(body)
        part = body[start:end].strip()
        if part and is_copy_payload_message(part):
            parts.append(part)
    return parts or [body]


def copy_payload_dedup_key(text: str, scope: str = "") -> str:
    body = strip_node_emoji_header(text).strip()
    if not body:
        return ""
    digest = hashlib.sha256(body.encode("utf-8", errors="replace")).hexdigest()
    if scope:
        scope_digest = hashlib.sha256(
            normalize_prompt(scope).encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        return f"copy_payload:{scope_digest}:{digest}"
    return f"copy_payload:{digest}"


COPY_PAYLOAD_SINGLE_MESSAGE_MARKERS = (
    "한 통",
    "한통",
    "1통",
    "한 메시지",
    "한메시지",
    "한 번에",
    "한번에",
    "같이",
    "합쳐",
    "합쳐서",
    "묶어서",
)
COPY_PAYLOAD_SPLIT_MARKERS = (
    "2통",
    "두 통",
    "두통",
    "2개",
    "두개",
    "두 번",
    "두번",
    "따로",
    "분리",
    "나눠",
    "나누",
    "별도",
    "각각",
    "그 다음",
    "그다음",
    "다음에",
)
GOAL_INTENT_RE = re.compile(r"(^|[\s,+/(])골(\s*명령어)?(?=([\s,+/)]|랑|와|과|하고|및|$))")
SPEC_INTENT_RE = re.compile(r"상세\s*(스[펙팩]|설명|프롬프트)")
TITLE_INTENT_RE = re.compile(r"제목")
CONTENT_INTENT_RE = re.compile(r"내용|본문")


def copy_payload_goal_intent(prompt: str) -> bool:
    body = normalize_prompt(prompt)
    if not body:
        return False
    lowered = body.lower()
    return (
        "/goal" in lowered
        or "goal 명령어" in lowered
        or "goal명령어" in lowered
        or bool(GOAL_INTENT_RE.search(body))
    )


def copy_payload_spec_intent(prompt: str) -> bool:
    return bool(SPEC_INTENT_RE.search(normalize_prompt(prompt)))


def copy_payload_title_intent(prompt: str) -> bool:
    return bool(TITLE_INTENT_RE.search(normalize_prompt(prompt)))


def copy_payload_content_intent(prompt: str) -> bool:
    return bool(CONTENT_INTENT_RE.search(normalize_prompt(prompt)))


def copy_payload_single_message_intent(prompt: str) -> bool:
    body = normalize_prompt(prompt)
    return any(marker in body for marker in COPY_PAYLOAD_SINGLE_MESSAGE_MARKERS)


def copy_payload_split_intent(prompt: str) -> bool:
    body = normalize_prompt(prompt)
    if not body or copy_payload_single_message_intent(body):
        return False
    return (
        any(marker in body for marker in COPY_PAYLOAD_SPLIT_MARKERS)
        or ("먼저" in body and "다음" in body)
        or body.count("보내") >= 2
    )


def prompt_requires_copy_payload_pair(prompt: str) -> bool:
    return (
        copy_payload_split_intent(prompt)
        and (
            (copy_payload_goal_intent(prompt) and copy_payload_spec_intent(prompt))
            or (copy_payload_title_intent(prompt) and copy_payload_content_intent(prompt))
        )
    )


def copy_payload_pair_contract(prompt: str) -> dict[str, Any] | None:
    if not prompt_requires_copy_payload_pair(prompt):
        return None
    required = ["goal", "spec"]
    if copy_payload_title_intent(prompt) and copy_payload_content_intent(prompt):
        required = ["title", "content"]
    digest = hashlib.sha256(normalize_prompt(prompt).encode("utf-8", errors="replace")).hexdigest()
    return {
        "prompt_sha256": digest,
        "required": required,
        "sent": [],
        "notified_missing": False,
    }


def copy_payload_pair_missing(contract: dict[str, Any] | None) -> list[str]:
    if not isinstance(contract, dict):
        return []
    required = contract.get("required")
    if not isinstance(required, list) or not required:
        required = ["goal", "spec"]
    sent = contract.get("sent")
    sent_set = {str(item) for item in sent} if isinstance(sent, list) else set()
    return [str(item) for item in required if str(item) not in sent_set]


def copy_payload_pair_missing_warning(missing: list[str]) -> str:
    labels = {"goal": "/goal", "spec": "상세스펙/상세설명", "title": "제목", "content": "내용"}
    missing_labels = ", ".join(labels.get(item, item) for item in missing)
    if any(item in {"title", "content"} for item in missing):
        return (
            f"복붙용 2통 요청에서 {missing_labels} 메시지가 누락됐어요. "
            "제목 한 통과 내용 한 통을 각각 따로 다시 보내 달라고 요청해 주세요."
        )
    return (
        f"복붙용 2통 요청에서 {missing_labels} 메시지가 누락됐어요. "
        "/goal 한 통과 상세스펙 한 통을 각각 따로 다시 보내 달라고 요청해 주세요."
    )


def copy_payload_pair_repair_prompt(missing: list[str]) -> str:
    labels = {
        "goal": "/goal 명령어",
        "spec": "상세스펙 또는 상세설명",
        "title": "제목",
        "content": "내용 또는 본문",
    }
    missing_labels = ", ".join(labels.get(item, item) for item in missing)
    if any(item in {"title", "content"} for item in missing):
        return (
            "방금 텔레그램 사용자는 복붙용 메시지 2통을 따로 요청했습니다. "
            f"아직 {missing_labels} 메시지가 누락됐습니다.\n"
            "지금 누락된 복붙용 메시지만 텔레그램에 그대로 보낼 수 있게 출력하세요. "
            "설명, 사과, 헤더, 구분선 없이 순수 복붙용 콘텐츠만 출력하세요.\n"
            "누락이 제목이면 첫 줄은 제목: 으로 시작하세요. "
            "누락이 내용이면 첫 줄은 내용: 으로 시작하세요."
        )
    return (
        "방금 텔레그램 사용자는 복붙용 메시지 2통을 따로 요청했습니다. "
        f"아직 {missing_labels} 메시지가 누락됐습니다.\n"
        "지금 누락된 복붙용 메시지만 텔레그램에 그대로 보낼 수 있게 출력하세요. "
        "설명, 사과, 헤더, 구분선 없이 순수 복붙용 콘텐츠만 출력하세요.\n"
        "누락이 /goal이면 첫 줄은 /goal 로 시작하세요. "
        "누락이 상세 메시지이면 첫 줄은 상세스펙: 또는 상세설명: 으로 시작하세요."
    )


def format_progress_summary(text: str, limit: int = 180) -> str:
    body = " ".join(strip_node_emoji_header(text).split())
    if body.startswith(REASONING_HEADER):
        body = body[len(REASONING_HEADER) :].strip()
    return truncate_text(body, limit).strip()


def extract_task_id(text: str) -> str:
    match = TASK_ID_RE.search(text or "")
    return match.group(0) if match else ""


MEDIA_ENVELOPE_HEADER_RE = re.compile(
    r"^\[Telegram\s+(?:image|photo|video|audio|voice|file|document)\s+received\]",
    re.IGNORECASE,
)


def media_prompt_label(prompt: str) -> str:
    """미디어 봉투 프롬프트의 사람용 짧은 라벨. 비미디어 프롬프트는 "".

    image_prompt_text() 봉투(local_path/지시문 포함)를 중간보고에 원문 인용하면
    경로 덤프로 읽힌다 (실사고 2026-08-28, T-260828-023) — caption 이 있으면
    caption 을, 없으면 일반 라벨을 쓴다.
    """
    text = (prompt or "").lstrip()
    if not MEDIA_ENVELOPE_HEADER_RE.match(text):
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("caption:"):
            caption = " ".join(stripped.split(":", 1)[1].split())
            if caption:
                return f"받은 이미지: {caption}"
    return "받은 이미지 확인"


KST = timezone(timedelta(hours=9))
MIDREPORT_SLOT_GRACE_SECONDS = 20


def kst_now(ts: float | None = None) -> datetime:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), KST)


def kst_midreport_slot_id(ts: float) -> str:
    dt = kst_now(ts)
    hour = dt.hour - (dt.hour % 2)
    return dt.replace(hour=hour, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def next_kst_midreport_epoch(ts: float) -> float:
    dt = kst_now(ts)
    on_boundary = (
        dt.second == 0
        and dt.microsecond == 0
        and dt.minute == 0
        and dt.hour % 2 == 0
    )
    if on_boundary:
        return dt.timestamp()
    even_hour = dt.hour - (dt.hour % 2)
    slot_start = dt.replace(hour=even_hour, minute=0, second=0, microsecond=0)
    return (slot_start + timedelta(hours=2)).timestamp()


def kst_midreport_due(
    ts: float, last_slot: str, pending_slot: str = ""
) -> tuple[bool, str, float]:
    """Return (should_fire, slot_id, seconds_to_wait).

    A failed send keeps ``pending_slot`` so the same even-hour 2h slot can
    retry after the 20s grace. Older pending slots are not backfilled.
    """
    slot_id = kst_midreport_slot_id(ts)
    dt = kst_now(ts)
    hour = dt.hour - (dt.hour % 2)
    slot_start = dt.replace(hour=hour, minute=0, second=0, microsecond=0)
    into_slot = (dt - slot_start).total_seconds()

    def wait_next() -> float:
        nxt = next_kst_midreport_epoch(ts)
        if nxt <= ts:
            nxt = next_kst_midreport_epoch(ts + 1)
        return max(0.05, nxt - ts)

    if last_slot == slot_id:
        return False, slot_id, wait_next()
    if pending_slot == slot_id:
        return True, slot_id, 0.0
    if 0 <= into_slot <= MIDREPORT_SLOT_GRACE_SECONDS:
        return True, slot_id, 0.0
    return False, slot_id, wait_next()


def format_long_running_progress_message(
    prompt: str,
    elapsed_seconds: float,
    task_id: str = "",
    recent_progress: str = "",
) -> str:
    label = " ".join((prompt or "").strip().split())
    label = truncate_text(label or "(empty prompt)", 160)
    elapsed_minutes = max(1, int(elapsed_seconds // 60))
    recent = format_progress_summary(recent_progress, 220) if recent_progress else ""
    task_clause = f"{task_id} " if task_id else ""
    if recent:
        headline = f"✓ Progress so far — {recent}"
        body = (
            f"{task_clause}{label} has been running for about {elapsed_minutes} min. "
            f"Recent progress: {recent}. I will send the final answer as soon as it is ready."
        )
    else:
        headline = "✓ Still working — no progress note yet"
        body = (
            f"{task_clause}{label} has been running for about {elapsed_minutes} min. "
            "I am waiting for the final answer."
        )
    return f"Progress update\n\n{headline}\n\n{body}"


def process_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def load_token(token_file: Path | None) -> str:
    token = (env("CRB_BOT_TOKEN") or env("TAB_BOT_TOKEN") or "").strip()
    if token:
        return token
    if token_file is None:
        raise RuntimeError("CRB_BOT_TOKEN or TAB_BOT_TOKEN is required")
    try:
        payload = json.loads(token_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"failed to read token file {token_file}: {exc}") from exc
    token = str(payload.get("api_key") or "").strip()
    if not token:
        raise RuntimeError(f"empty api_key in token file {token_file}")
    return token


@dataclass(frozen=True)
class SessionIdentity:
    path: str
    dev: int
    ino: int
    size: int


@dataclass(frozen=True)
class JsonlEvent:
    kind: str
    text: str
    timestamp: float
    start: int
    end: int
    key: str
    turn_id: str = ""


def session_identity(path: Path) -> SessionIdentity:
    stat = path.stat()
    return SessionIdentity(
        path=str(path),
        dev=int(stat.st_dev),
        ino=int(stat.st_ino),
        size=int(stat.st_size),
    )


def parse_event_timestamp(record: dict[str, Any]) -> float:
    raw = str(record.get("timestamp") or "")
    if not raw:
        return 0.0
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


JSONL_USER_PAIR_SOURCES = frozenset({"event_msg", "response_item"})


def jsonl_user_record_id(record: dict[str, Any]) -> str:
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    for src in (payload, record):
        if not isinstance(src, dict):
            continue
        for key in ("id", "item_id"):
            value = src.get(key)
            if value not in (None, "", 0):
                return str(value)
    return ""


def jsonl_user_pair_duplicate(
    previous: tuple[Any, ...] | None,
    pair_sources: set[str],
    text: str,
    source: str,
    timestamp: float,
    record_id: str,
) -> bool:
    """True when this JSONL user line is the other half of the same input.

    event_msg + response_item is one paste. After that pair is complete, the
    next same-text line is a new inbound even inside the 2s window.
    """
    if not previous:
        return False
    prev_text, prev_source, prev_ts, prev_id = previous[0], previous[1], previous[2], previous[3]
    if record_id and prev_id and record_id == prev_id:
        return True
    complementary = (
        prev_text == text
        and prev_source != source
        and source in JSONL_USER_PAIR_SOURCES
        and prev_source in JSONL_USER_PAIR_SOURCES
        and timestamp > 0
        and prev_ts > 0
        and abs(timestamp - prev_ts) < 2
    )
    if not complementary:
        return False
    if len(pair_sources) >= 2 and source in pair_sources:
        return False
    return True


def event_dedup_key(record: dict[str, Any], kind: str, text: str) -> str:
    raw = "\0".join(
        [
            str(record.get("timestamp") or ""),
            kind,
            (text or "")[:512],
        ]
    )
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def final_delivery_key(session_path: str, turn_id: str, text: str) -> str:
    if not session_path or not turn_id:
        return ""
    raw = "\0".join(("final", session_path, turn_id, text.strip()))
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()


def bridge_state_default(identity: SessionIdentity, offset: int = 0) -> dict[str, Any]:
    return {
        "session_path": identity.path,
        "dev": identity.dev,
        "ino": identity.ino,
        "offset": offset,
        "coord_ring": [],
        "last_sent_ts": 0,
    }


def ring_values(state: dict[str, Any]) -> list[str]:
    values = state.get("coord_ring")
    if not isinstance(values, list):
        return []
    return [str(item) for item in values if isinstance(item, str)]


def ring_contains(state: dict[str, Any], key: str) -> bool:
    return key in set(ring_values(state))


def ring_push(state: dict[str, Any], key: str, cap: int) -> None:
    if not key:
        return
    ring = [item for item in ring_values(state) if item != key]
    ring.append(key)
    state["coord_ring"] = ring[-max(1, cap) :]
    state["last_sent_ts"] = int(time.time())


def cursor_offset_for_state(state: dict[str, Any] | None, identity: SessionIdentity) -> int | None:
    if not state:
        return None
    try:
        dev = int(state.get("dev"))
        ino = int(state.get("ino"))
        offset = int(state.get("offset"))
    except (TypeError, ValueError):
        return None
    if dev != identity.dev or ino != identity.ino:
        return None
    if offset < 0 or offset > identity.size:
        return None
    return offset


def consumed_native_turn(path: Path, offset: int, max_bytes: int = 8 * 1024 * 1024) -> str | None:
    """Recover the last native boundary already consumed by this watcher.

    None means unknown; an empty string means a completed/aborted turn. Never
    inspect unread records: restart may still need to deliver an earlier final.
    """
    try:
        with path.open("rb") as handle:
            end = min(max(0, offset), os.fstat(handle.fileno()).st_size)
            start = max(0, end - max_bytes)
            handle.seek(start)
            lines = handle.read(end - start).splitlines(keepends=True)
    except OSError:
        return None
    if start:
        lines = lines[1:]
    for line in reversed(lines):
        if not line.endswith(b"\n"):
            continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            continue
        if payload.get("type") in {"task_complete", "turn_aborted"}:
            return ""
        if payload.get("type") == "task_started":
            return str(payload.get("turn_id") or "")
    return None


def parse_jsonl_event_line(line: str, start: int, end: int, turn_id: str = "") -> JsonlEvent | None:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    event = extract_event(record)
    if not event:
        return None
    kind, text = event
    payload = record.get("payload") or {}
    return JsonlEvent(
        kind=kind,
        text=text,
        timestamp=parse_event_timestamp(record),
        start=start,
        end=end,
        key=event_dedup_key(record, kind, text),
        turn_id=str(payload.get("turn_id") or turn_id),
    )


def read_tail_jsonl_events(path: Path, max_bytes: int) -> list[JsonlEvent]:
    size = path.stat().st_size
    start = max(0, size - max(1, max_bytes))
    events: list[JsonlEvent] = []
    turn_id = ""
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        handle.seek(start)
        if start > 0:
            handle.readline()
        while True:
            line_start = handle.tell()
            line = handle.readline()
            if not line:
                break
            line_end = handle.tell()
            try:
                record = json.loads(line)
                payload = record.get("payload") or {}
                if record.get("type") == "event_msg" and payload.get("type") == "task_started":
                    turn_id = str(payload.get("turn_id") or "")
            except (json.JSONDecodeError, AttributeError):
                pass
            event = parse_jsonl_event_line(line, line_start, line_end, turn_id)
            if event:
                events.append(event)
    return events


def eligible_backfill_events(
    events: list[JsonlEvent],
    state: dict[str, Any],
    now_epoch: float,
    window_seconds: int,
    limit: int,
) -> list[JsonlEvent]:
    latest_user_index = None
    for index, event in enumerate(events):
        if event.kind == "user":
            latest_user_index = index
    if latest_user_index is None:
        return []
    after_user = [
        event
        for event in events[latest_user_index + 1 :]
        if event.kind in {"assistant", "completion"} and event.text.strip()
    ]
    if not after_user:
        return []
    fresh = []
    ordinary_answers = {
        (event.turn_id, event.text.strip()) for event in after_user if event.kind == "assistant"
    }
    for event in after_user:
        if event.kind == "completion" and (event.turn_id, event.text.strip()) in ordinary_answers:
            continue
        if ring_contains(state, event.key):
            continue
        delivery_key = final_delivery_key(str(state.get("session_path") or ""), event.turn_id, event.text)
        if delivery_key and ring_contains(state, delivery_key):
            continue
        if event.timestamp <= 0:
            continue
        age = max(0.0, now_epoch - event.timestamp)
        if age <= window_seconds:
            fresh.append(event)
    return fresh[-max(1, limit) :]


@dataclass(frozen=True, kw_only=True)
class Config:
    node: str
    emoji: str
    token_file: Path | None
    chat_id: str
    state_dir: Path
    tmux_bin: str
    tmux_socket: str
    tmux_session: str
    submit_key: str
    enter_count: int
    codex_bin: str
    codex_timeout: int
    image_mode: str
    ffmpeg_bin: str
    ffprobe_bin: str
    audio_transcribe_cmd: str | None
    video_frame_count: int
    typing_max_seconds: int
    typing_liveness_seconds: int
    long_running_progress_seconds: int
    scheduled_midreport: bool = False
    telegram_fallback_seconds: int
    approval_ttl_seconds: int
    workdir: Path
    attachment_roots: tuple[Path, ...]
    generated_image_roots: tuple[Path, ...] = ()
    generated_image_autosend: bool = True
    generated_image_window_sec: int = 1800
    max_attachment_bytes: int
    telegram_chunk: int
    poll_timeout: int
    start_at_end: bool
    state_path: Path
    backfill_enabled: bool
    backfill_max: int
    backfill_window_sec: int
    tail_scan_bytes: int
    state_ring_cap: int
    bridge_kill: bool
    reasoning_mirror: bool
    flow_mirror: bool
    signal_path: Path | None = None
    directive_signal_path: Path | None = None
    transport_mode: str = "tmux"
    conpty_state_path: Path | None = None
    conpty_timeout_ms: int = 5000
    suggested_reply_bubble: bool = False
    suggested_reply_confirmation_enabled: bool = True
    native_turn_stale_seconds: int = 300
    activity_eyes_enabled: bool = True
    state_node: str = ""

    @classmethod
    def from_env(cls) -> "Config":
        default_node, default_emoji = node_defaults()
        node = env("CRB_NODE", default_node) or default_node
        state_node = env("CRB_STATE_NODE", node) or node
        state_dir = Path(
            env("CRB_STATE_DIR", env("TAB_STATE_DIR", "~/.local/state/codex-telegram-bridge") or "") or ""
        ).expanduser()
        workdir = Path(env("TAB_WORKDIR", str(HOME)) or str(HOME)).expanduser()
        token_file_raw = env("CRB_TOKEN_FILE")
        token_file = (
            Path(token_file_raw).expanduser()
            if token_file_raw
            else None
            if env("TAB_BOT_TOKEN")
            else Path("~/.config/codex-telegram-bridge/token.json").expanduser()
        )
        default_state_path = state_dir / f"codex-repl-bridge-{state_node}.state.json"
        local_app_data = env("LOCALAPPDATA")
        native_state_root = Path(local_app_data) if local_app_data else state_dir
        default_conpty_state = native_state_root / "codex-telegram-bridge" / "repl-host.json"
        chat_id = env("CRB_CHAT_ID", env("TAB_CHAT_ID", "") or "") or ""
        if not chat_id:
            raise SystemExit(
                "codex-repl-telegram-bridge: no Telegram chat id configured — set "
                "CRB_CHAT_ID (or TAB_CHAT_ID). Refusing to start with a hardcoded "
                "default. (T-260720-035 fix 3)"
            )
        return cls(
            node=node,
            state_node=state_node,
            emoji=env("CRB_EMOJI", env("TAB_PREFIX", default_emoji) or default_emoji)
            or default_emoji,
            token_file=token_file,
            chat_id=chat_id,
            state_dir=state_dir,
            tmux_bin=env("CRB_TMUX_BIN", "tmux") or "tmux",
            tmux_socket=env("CRB_TMUX_SOCKET", env("TAB_AGENT_TMUX_SOCKET", "codex") or "codex")
            or "codex",
            tmux_session=env("CRB_TMUX_SESSION", env("TAB_AGENT_TMUX_SESSION", "codex") or "codex")
            or "codex",
            submit_key=env("CRB_TMUX_SUBMIT_KEY", env("TAB_AGENT_TMUX_SUBMIT_KEY", "Tab") or "Tab")
            or "Tab",
            enter_count=int_env(
                "CRB_TMUX_ENTER_COUNT",
                int_env("TAB_AGENT_TMUX_ENTER_COUNT", 5),
                minimum=1,
            ),
            codex_bin=env("CRB_CODEX_BIN", env("TAB_AGENT_CMD", "codex") or "codex") or "codex",
            codex_timeout=int_env("CRB_CODEX_TIMEOUT", 600, minimum=30),
            image_mode=env("CRB_IMAGE_MODE", "repl") or "repl",
            ffmpeg_bin=env("CRB_FFMPEG_BIN", "ffmpeg") or "ffmpeg",
            ffprobe_bin=env("CRB_FFPROBE_BIN", "ffprobe") or "ffprobe",
            audio_transcribe_cmd=env("CRB_AUDIO_TRANSCRIBE_CMD"),
            video_frame_count=int_env("CRB_VIDEO_FRAME_COUNT", 3, minimum=1),
            typing_max_seconds=int_env("CRB_TYPING_MAX_SECONDS", 7200, minimum=30),
            typing_liveness_seconds=int_env("CRB_TYPING_LIVENESS_SECONDS", 10, minimum=0),
            long_running_progress_seconds=int_env(
                "CRB_LONG_RUNNING_PROGRESS_SECONDS",
                600,
                minimum=0,
            ),
            scheduled_midreport=bool_env("CRB_SCHEDULED_MIDREPORT", False),
            telegram_fallback_seconds=int_env(
                "CRB_TELEGRAM_FALLBACK_SECONDS",
                90,
                minimum=0,
            ),
            approval_ttl_seconds=int_env("CRB_APPROVAL_TTL_SECONDS", 300, minimum=30),
            workdir=workdir,
            attachment_roots=path_env_list(
                env("CRB_ATTACHMENT_ROOTS"),
                [state_dir, workdir, HOME / ".codex/generated_images", Path("/tmp")],
            ),
            generated_image_roots=path_env_list(
                env("CRB_GENERATED_IMAGE_ROOTS"),
                [HOME / ".codex/generated_images"],
            ),
            generated_image_autosend=bool_env("CRB_GENERATED_IMAGE_AUTOSEND", True),
            generated_image_window_sec=int_env(
                "CRB_GENERATED_IMAGE_WINDOW_SEC",
                1800,
                minimum=0,
            ),
            max_attachment_bytes=int_env(
                "CRB_MAX_ATTACHMENT_BYTES",
                50 * 1024 * 1024,
                minimum=1024,
            ),
            telegram_chunk=int_env("CRB_TG_CHUNK", 4096, minimum=512),
            poll_timeout=int_env("CRB_TG_POLL_TIMEOUT", 2, minimum=1),
            start_at_end=(env("CRB_START_AT_END", "1") or "1").lower()
            in {"1", "true", "yes", "on"},
            state_path=Path(env("CRB_STATE_PATH", str(default_state_path)) or "").expanduser(),
            backfill_enabled=bool_env("CRB_BACKFILL", True),
            backfill_max=clamp(int_env("CRB_BACKFILL_MAX", 1, minimum=1), 1, 3),
            backfill_window_sec=int_env("CRB_BACKFILL_WINDOW_SEC", 600, minimum=1),
            tail_scan_bytes=int_env("CRB_TAIL_SCAN_BYTES", 65536, minimum=1024),
            state_ring_cap=int_env("CRB_STATE_RING_CAP", 64, minimum=1),
            bridge_kill=bool_env("CRB_KILL", False),
            reasoning_mirror=bool_env("CRB_REASONING_MIRROR", True),
            flow_mirror=bool_env(FLOW_MIRROR_ENV, False),
            signal_path=optional_path_env("CRB_SIGNAL_PATH", env("TAB_LOCAL_INPUT")),
            directive_signal_path=optional_path_env(DIRECTIVE_SIGNAL_ENV, str(state_dir / "received-directive.jsonl")),
            transport_mode=(env("CRB_REPL_TRANSPORT", "tmux") or "tmux").strip().lower(),
            conpty_state_path=Path(
                env("CRB_CONPTY_STATE_PATH", str(default_conpty_state))
                or str(default_conpty_state)
            ).expanduser(),
            conpty_timeout_ms=int_env("CRB_CONPTY_TIMEOUT_MS", 5000, minimum=100),
            suggested_reply_bubble=bool_env("SUGGESTED_REPLY_BUBBLE", False),
            suggested_reply_confirmation_enabled=bool_env("CRB_SUGGESTED_REPLY_EYES", True),
            native_turn_stale_seconds=int_env(
                "CRB_NATIVE_TURN_STALE_SECONDS",
                300,
                minimum=0,
            ),
            activity_eyes_enabled=bool_env("CRB_ACTIVITY_EYES", True),
        )

    @property
    def session_target(self) -> str:
        target = self.tmux_session
        if target.startswith("%") or ":" in target or "." in target:
            return target
        return f"={target}"

    @property
    def pane_target(self) -> str:
        target = self.tmux_session
        if target.startswith("%") or ":" in target or "." in target:
            return target
        return f"={target}:"

    @property
    def storage_node(self) -> str:
        return self.state_node or self.node

    @property
    def offset_file(self) -> Path:
        return self.state_dir / f"codex-repl-bridge-{self.storage_node}.offset"

    @property
    def processed_file(self) -> Path:
        return self.state_dir / f"codex-repl-bridge-{self.storage_node}.processed"

    @property
    def poll_heartbeat_file(self) -> Path:
        return self.state_dir / f"codex-repl-bridge-{self.storage_node}.poll-heartbeat"

    @property
    def pid_file(self) -> Path:
        return self.state_dir / f"codex-repl-bridge-{self.storage_node}.pid"


# F3≡C3 (T-260705-72): 429 flood control 대응 상수 — claude-telegram-bridge.py 동형.
# 고정 2s×N 재시도 예산이 통상 30s+ flood 대기를 못 넘겨 발신이 영구 유실되던 갭.
TELEGRAM_FLOOD_MAX_WAITS = 3
TELEGRAM_FLOOD_WAIT_CAP_SECONDS = 61.0
JSONL_IDLE_SLEEP_SECONDS = 0.5
# After a 429-exhausted send, jsonl must not retry the same cursor every idle tick.
JSONL_SEND_FAIL_COOLDOWN_CAP_SECONDS = TELEGRAM_FLOOD_WAIT_CAP_SECONDS
OUTBOUND_FLOOD_METHODS = frozenset(
    {
        "sendMessage",
        "sendPhoto",
        "sendDocument",
        "sendMediaGroup",
        "editMessageText",
        "sendChatAction",
    }
)


# T-261206-146: 429 공유 쿨다운(flood gate). 프로세스 안 쿨다운(flood_cooldown_until)만으로는
# mesh_send·다른 브릿지가 같은 봇을 계속 때리고, 재시작하면 차단 사실을 잊는다. 그래서
# scripts/lib/telegram_send_throttle.py 의 기존 스탬프(cooldown_arm/cooldown_remaining)를
# 같이 쓴다 — 새 스탬프 형식은 만들지 않는다. 끄기: CRB_FLOOD_GATE=0 (예전 동작).
FLOOD_GATE_ENV = "CRB_FLOOD_GATE"
FLOOD_GATE_MARGIN_SECONDS = 2.0
# 공유 쿨다운을 보지 않는 길: 수신(getUpdates 는 자기 retry_after 대로)·파일 메타 조회·버튼 응답.
FLOOD_GATE_EXEMPT_METHODS = frozenset({"getUpdates", "getFile", "answerCallbackQuery"})
# 쿨다운 만기 뒤 보관분(최종 답·승인 카드)을 한 통씩 내보내는 간격과, 그 감속을 유지하는 시간.
FLOOD_GATE_DRAIN_INTERVAL_SECONDS = 5.0
FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS = 15.0
FLOOD_GATE_DRAIN_QUIET_LONG_SECONDS = 90.0
_FLOOD_GATE_THROTTLE: Any = None


def flood_gate_env_enabled() -> bool:
    return (os.environ.get(FLOOD_GATE_ENV) or "").strip() != "0"


def flood_gate_throttle_module() -> Any:
    """공유 스탬프 모듈을 늦게 싣는다. 없거나 깨졌으면 None — 브릿지는 예전 동작으로 돈다."""
    global _FLOOD_GATE_THROTTLE
    if _FLOOD_GATE_THROTTLE is None:
        try:
            import importlib.util

            path = Path(__file__).resolve().parent / "lib" / "telegram_send_throttle.py"
            spec = importlib.util.spec_from_file_location("telegram_send_throttle", path)
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _FLOOD_GATE_THROTTLE = module
        except Exception:  # noqa: BLE001 — 감속기 부재가 브릿지를 죽이면 안 된다
            return None
    return _FLOOD_GATE_THROTTLE


def codex_flood_gate_keys(node: str) -> list[str]:
    """이 노드 코덱스 봇에 mesh_send 가 쓰는 route["token_env"] 문자열들 (토큰값 아님, env 이름).

    mesh_send.Routes.token_env(engine="codex") 와 같은 규칙: 「<노드 canonical env>,<fallback>」
    (process_fallback) 또는 「<노드 canonical env>」 단독. 어느 쪽으로 불릴지 발신마다 다르므로
    둘 다 세우고 둘 다 본다. 정책 파일을 못 읽으면 fallback 이름(브릿지 전용 키)만 남는다.
    """
    policy_path = Path(
        os.environ.get("CRB_ROUTES_POLICY_JSON")
        or Path(__file__).resolve().parents[1] / "policy" / "routes.json"
    )
    primary = ""
    fallback = "CRB_BOT_TOKEN"
    try:
        payload = json.loads(policy_path.read_text(encoding="utf-8"))
        telegram = payload.get("telegram") or {}
        nodes = payload.get("nodes") or {}
        wanted = str(node or "").strip().lower()
        cfg = nodes.get(node) or {}
        if not cfg and wanted:
            for key, candidate in nodes.items():
                if not isinstance(candidate, dict):
                    continue
                names = {
                    str(key).lower(),
                    str(candidate.get("node_key") or "").lower(),
                    str(candidate.get("ssh_alias") or "").lower(),
                }
                names.update(str(alias).lower() for alias in (candidate.get("aliases") or []))
                if wanted in names:
                    cfg = candidate
                    break
        pattern = str(telegram.get("bot_token_env_pattern_codex") or "CODEX_BOT_TOKEN_<NODE_KEY>")
        node_key = str(cfg.get("node_key") or "").upper()
        primary = str(cfg.get("codex_bot_token_env") or "") or (
            pattern.replace("<NODE_KEY>", node_key) if node_key else ""
        )
        fallback = str(telegram.get("bot_token_env_codex_fallback") or fallback)
    except Exception:  # noqa: BLE001
        primary = ""
    keys: list[str] = []
    for key in ((f"{primary},{fallback}" if primary else ""), primary, fallback):
        if key and key not in keys:
            keys.append(key)
    return keys


def jsonl_retry_sleep_seconds(
    telegram: Any,
    *,
    send_failed: bool,
    idle: float = JSONL_IDLE_SLEEP_SECONDS,
    cap: float = JSONL_SEND_FAIL_COOLDOWN_CAP_SECONDS,
    now: float | None = None,
) -> float:
    """Idle 0.5s tick, or remaining flood cooldown after a failed outbound send.

    getUpdates is not gated here; telegram_loop stays independent.
    """
    if not send_failed:
        return idle
    extra = 0.0
    getter = getattr(telegram, "outbound_retry_wait_seconds", None)
    if callable(getter):
        try:
            extra = float(getter(now) if now is not None else getter())
        except TypeError:
            extra = float(getter() or 0.0)
        except Exception:  # noqa: BLE001
            extra = 0.0
    if extra <= 0:
        return idle
    return max(idle, min(extra, cap))


def typing_pulse_wait_seconds(
    telegram: Any,
    pulse_count: int,
    *,
    idle_first: float = 1.0,
    idle_later: float = 4.0,
    cap: float = TELEGRAM_FLOOD_WAIT_CAP_SECONDS,
    now: float | None = None,
) -> float:
    """Typing interval: 1s then 4s, or remaining flood cooldown (capped).

    sendChatAction is flood-gated. During a server not-before, wait the remaining
    cooldown instead of POSTing every 4s. Cap matches jsonl so a 300s+ retry_after
    does not freeze the stop event for minutes at a time.
    """
    base = idle_first if pulse_count <= 1 else idle_later
    extra = 0.0
    getter = getattr(telegram, "outbound_retry_wait_seconds", None)
    if callable(getter):
        try:
            extra = float(getter(now) if now is not None else getter())
        except TypeError:
            extra = float(getter() or 0.0)
        except Exception:  # noqa: BLE001
            extra = 0.0
    if extra <= 0:
        return base
    return max(base, min(extra, cap))


def inbound_update_meta(update: dict[str, Any], expected_chat_id: str) -> dict[str, Any]:
    """Body-free inbound stage for POLL/TGIN logs. Never includes text or tokens."""
    uid = update.get("update_id")
    if isinstance(update.get("callback_query"), dict):
        return {"update_id": uid, "kind": "callback", "chat_match": None}
    message = update.get("message") or update.get("edited_message")
    if not isinstance(message, dict):
        return {"update_id": uid, "kind": "no_message", "chat_match": False}
    chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
    match = str(chat.get("id")) == str(expected_chat_id)
    raw = message.get("text")
    if not isinstance(raw, str) or not raw.strip():
        return {"update_id": uid, "kind": "empty_or_media", "chat_match": match}
    stripped = raw.strip().lower()
    if stripped in {"/start", "/ping"}:
        kind = "ping"
    elif stripped.startswith("/"):
        kind = "slash"
    else:
        kind = "text"
    return {"update_id": uid, "kind": kind, "chat_match": match}


def telegram_retry_after_seconds(body: str, headers: Any = None, default: float = 3.0) -> float:
    """429 응답에서 대기 초를 해석: body JSON parameters.retry_after → Retry-After 헤더 → default."""
    try:
        payload = json.loads(body)
        value = (payload.get("parameters") or {}).get("retry_after")
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            return float(value)
    except Exception:  # noqa: BLE001
        pass
    try:
        raw = headers.get("Retry-After") if headers is not None else None
        if raw is not None:
            return max(0.0, float(raw))
    except Exception:  # noqa: BLE001
        pass
    return default


class CodexEgressRouteError(RuntimeError):
    """Raised before a Codex bot token can send to a non-Codex chat route."""


def codex_secret_token_files() -> list[Path]:
    return []


def read_codex_secret_token(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    return str(payload.get("api_key") or "").strip()


def codex_registry_aliases_for_token(token: str) -> list[str]:
    if not token:
        return []
    aliases: list[str] = []
    for path in codex_secret_token_files():
        if read_codex_secret_token(path) == token:
            alias = path.stem.removeprefix("codex_bridge_")
            aliases.append(alias or path.name)
    return aliases


def expected_codex_chat_id() -> str:
    return (env("CRB_CHAT_ID") or env("TAB_CHAT_ID") or "").strip()


def assert_codex_egress_chat(token: str, chat_id: str | None) -> tuple[bool, str]:
    aliases = codex_registry_aliases_for_token(token)
    if not aliases:
        return False, ""
    expected = expected_codex_chat_id()
    if not expected:
        raise CodexEgressRouteError(
            "Codex Telegram egress blocked: CRB_CHAT_ID/TAB_CHAT_ID is required for "
            "codex_bridge_<node>.json tokens; refusing legacy TELEGRAM_CHAT_ID fallback."
        )
    if str(chat_id or "") != expected:
        alias_hint = ",".join(sorted(aliases))
        raise CodexEgressRouteError(
            "Codex Telegram egress blocked: chat_id mismatch for "
            f"codex_bridge registry alias={alias_hint}; target must equal CRB_CHAT_ID/TAB_CHAT_ID."
        )
    return True, expected


def telegram_edit_error(payload: Any) -> str:
    if not isinstance(payload, dict) or payload.get("ok") is not False or payload.get("error_code") != 400:
        return ""
    description = str(payload.get("description") or "")
    unchanged = "Bad Request: message is not modified"
    if description == unchanged or description.startswith(unchanged + ":"):
        return "unchanged"
    if description == "Bad Request: message to edit not found":
        return "missing"
    return ""


# T-261224-015: 글 속 주소를 텔레그램 서버가 미리보기로 열지 않게 한다. 숨은 글에 속은 AI 가 비밀을 넣은
#   주소를 답에 적으면, 아무도 누르지 않아도 그 비밀이 새어 나간다. 이 칸은 아래 두 메서드만 받는다
#   (사진·파일 설명에는 미리보기가 없다). 보관함·버스·원장의 값은 그대로 두고 나가기 직전에만 붙인다.
LINK_PREVIEW_METHODS = frozenset({"sendMessage", "editMessageText"})


def without_link_preview(method, params):
    if method not in LINK_PREVIEW_METHODS:
        return params
    return {**params, "link_preview_options": '{"is_disabled": true}'}


class TelegramClient:
    # T-261206-146: __init__ 을 거치지 않고 만든 객체(시험)도 「공유 쿨다운 꺼짐」으로 읽히게 하는 기본값.
    # 제자리에서 고치지 않는다 — 켤 때는 늘 새 목록을 인스턴스에 넣는다.
    flood_gate_keys: list[str] = []

    def __init__(self, token: str, chat_id: str, emoji: str, chunk_size: int) -> None:
        self.token = token
        self.api = f"https://api.telegram.org/bot{token}"
        self.chat_id = chat_id
        self.emoji = emoji
        self.chunk_size = chunk_size
        self.language = Language(default="en")
        self.flood_cooldown_until = 0.0
        # T-261206-146: 빈 목록 = 공유 쿨다운 꺼짐(예전 동작). main() 이 enable_shared_flood_gate 로 켠다.
        self.flood_gate_keys: list[str] = []
        self._flood_gate_lock = threading.Lock()
        self._flood_gate_blocked = False
        self._flood_gate_blocked_long = False
        self._flood_drain_active = False
        self._flood_drain_quiet = FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS
        self._flood_drain_mark = 0.0
        self._flood_drain_next = 0.0
        # In-memory confirmed-prefix for a failed multi-chunk send. Lost on restart.
        self._answer_chunk_progress: dict[str, int] = {}
        self._viewer_chunk_progress: dict[str, int] = {}
        self.codex_route_guard_active, self.codex_expected_chat_id = assert_codex_egress_chat(token, chat_id)

    def tr(self, source: str, **values: object) -> str:
        return translate(source, self.language_code(), **values)

    def language_code(self) -> str:
        language = getattr(self, "language", None)
        return language.code if isinstance(language, Language) else ""

    def note_flood_retry_after(self, seconds: float) -> None:
        # Deadline keeps the full server retry_after (+ caller margin).
        # Each sleep slice is capped separately; do not truncate this timestamp.
        wait = max(0.0, float(seconds))
        self.flood_cooldown_until = max(self.flood_cooldown_until, time.monotonic() + wait)

    def outbound_retry_wait_seconds(self, now: float | None = None) -> float:
        stamp = time.monotonic() if now is None else now
        local = max(0.0, self.flood_cooldown_until - stamp)
        if not self.flood_gate_keys:
            return local
        return max(local, self._flood_gate_shared_remaining())

    def clear_flood_cooldown(self) -> None:
        self.flood_cooldown_until = 0.0

    # ── T-261206-146: 429 공유 쿨다운 ────────────────────────────────────────
    def enable_shared_flood_gate(self, node: str) -> bool:
        """공유 스탬프를 켠다. CRB_FLOOD_GATE=0 이거나 감속기 모듈이 없으면 꺼진 채(예전 동작)."""
        self.flood_gate_keys = []
        if not flood_gate_env_enabled():
            return False
        if flood_gate_throttle_module() is None:
            log("TGERR", "flood gate off: telegram_send_throttle unavailable")
            return False
        self.flood_gate_keys = codex_flood_gate_keys(node)
        return bool(self.flood_gate_keys)

    def _flood_gated(self, method: str) -> bool:
        if self.flood_gate_keys:
            return method not in FLOOD_GATE_EXEMPT_METHODS
        return method in OUTBOUND_FLOOD_METHODS

    def _flood_gate_shared_remaining(self) -> float:
        throttle = flood_gate_throttle_module()
        if throttle is None:
            return 0.0
        longest = 0.0
        for key in self.flood_gate_keys:
            try:
                left = throttle.cooldown_remaining(key, str(self.chat_id))
            except Exception:  # noqa: BLE001 — 스탬프 읽기 실패는 통과(fail-open)
                left = None
            if left is not None and left > longest:
                longest = float(left)
        return longest

    def _flood_gate_arm(self, retry_after: float) -> None:
        """429 를 받았다 — 같은 봇·같은 방을 겨누는 다른 발신 프로세스(mesh_send 등)도 멈추게 한다."""
        throttle = flood_gate_throttle_module()
        if throttle is None:
            return
        seconds = max(0.0, float(retry_after)) + FLOOD_GATE_MARGIN_SECONDS
        for key in self.flood_gate_keys:
            try:
                throttle.cooldown_arm(key, str(self.chat_id), seconds)
            except Exception as exc:  # noqa: BLE001
                log("TGERR", f"flood gate stamp failed: {type(exc).__name__}")

    def _flood_gate_note_blocked(self, remaining: float) -> None:
        with self._flood_gate_lock:
            self._flood_gate_blocked = True
            if remaining > TELEGRAM_FLOOD_WAIT_CAP_SECONDS + FLOOD_GATE_MARGIN_SECONDS:
                self._flood_gate_blocked_long = True

    def _flood_drain_pass(self, method: str, *, droppable: bool) -> bool:
        """쿨다운이 풀린 직후의 감속. True = 보내도 된다.

        막혀 있던 동안 호출자 쪽에 쌓인 보관분(JSONL 커서의 최종 답·재발송 대기 승인 카드)이
        만기와 동시에 몰려 나가면 곧바로 다시 429 다. 보관분은 5초 간격으로 한 통씩 내보내고,
        그동안 진행 고치기·입력 중 표시 같은 버려도 되는 호출은 버린다.
        """
        if not self.flood_gate_keys:
            return True
        with self._flood_gate_lock:
            now = time.monotonic()
            if self._flood_gate_blocked:
                self._flood_drain_quiet = (
                    FLOOD_GATE_DRAIN_QUIET_LONG_SECONDS
                    if self._flood_gate_blocked_long
                    else FLOOD_GATE_DRAIN_QUIET_SHORT_SECONDS
                )
                self._flood_gate_blocked = False
                self._flood_gate_blocked_long = False
                self._flood_drain_active = True
                self._flood_drain_mark = now
                self._flood_drain_next = now
            if not self._flood_drain_active:
                return True
            if now - self._flood_drain_mark >= self._flood_drain_quiet:
                self._flood_drain_active = False
                return True
            if droppable:
                wait = 0.0
            else:
                slot = max(now, self._flood_drain_next)
                self._flood_drain_next = slot + FLOOD_GATE_DRAIN_INTERVAL_SECONDS
                self._flood_drain_mark = slot
                wait = slot - now
        if droppable:
            log("TGERR", f"{method} dropped: draining after flood cooldown")
            return False
        if wait > 0:
            log("TGERR", f"{method} spaced {wait:.0f}s: draining after flood cooldown")
            time.sleep(wait)
        return True

    def _sleep_flood_slice(self, seconds: float) -> None:
        slice_s = min(max(0.0, float(seconds)), TELEGRAM_FLOOD_WAIT_CAP_SECONDS)
        if slice_s <= 0:
            return
        time.sleep(slice_s)

    def assert_outbound_chat(self, chat_id: Any) -> None:
        if self.codex_route_guard_active and chat_id is not None and str(chat_id) != self.codex_expected_chat_id:
            raise CodexEgressRouteError(
                "Codex Telegram egress blocked: chat_id mismatch for codex_bridge registry token."
            )

    def call(
        self,
        method: str,
        *,
        _request_timeout: float = 60.0,
        _attempts: int = 3,
        _retry_delay: float = 2.0,
        **params: Any,
    ) -> dict[str, Any] | None:
        self.assert_outbound_chat(params.get("chat_id"))
        gate = bool(self.flood_gate_keys)
        gated = self._flood_gated(method)
        if gated:
            remaining = self.outbound_retry_wait_seconds()
            if remaining > 0:
                # New invocation: do not block getUpdates' thread. jsonl sleeps slices.
                if gate:
                    self._flood_gate_note_blocked(remaining)
                log("TGERR", f"{method} skipped during flood cooldown {remaining:.0f}s")
                return None
            # 보관되는 것 = 재시도 예산이 있는 sendMessage(최종 답·승인 카드). 나머지는 버려도 된다.
            if gate and not self._flood_drain_pass(
                method, droppable=method != "sendMessage" or max(1, _attempts) <= 1
            ):
                return None
        cutover_payload = mesh_cutover_call(method, params)
        fallback_legacy = bool(
            cutover_payload and cutover_payload.get("_mesh_cutover") == "fallback_legacy"
        )
        if cutover_payload is not None and not fallback_legacy:
            return cutover_payload
        data = urllib.parse.urlencode(without_link_preview(method, params)).encode()
        url = f"{self.api}/{method}"
        attempts = max(1, _attempts)
        # C3 (T-260705-72): 429 는 retry_after 를 지켜 기다렸다 재시도 — flood 대기는
        # 일반 재시도 예산과 별도로 센다. 단발(_attempts=1) 호출(typing 등)은 fast-fail 유지.
        flood_budget = TELEGRAM_FLOOD_MAX_WAITS if attempts > 1 else 0
        attempt = 0
        flood_waits = 0
        while True:
            if gated:
                remaining = self.outbound_retry_wait_seconds()
                if gate and remaining > TELEGRAM_FLOOD_WAIT_CAP_SECONDS + FLOOD_GATE_MARGIN_SECONDS:
                    # 긴 차단(다른 프로세스가 세운 스탬프 포함)은 자지 않고 돌려준다 — 보관은 호출자 몫.
                    self._flood_gate_note_blocked(remaining)
                    log("TGERR", f"{method} returned without waiting: flood cooldown {remaining:.0f}s")
                    mesh_ledger_record(method, params.get("chat_id"), params.get("text"), None, message_id=params.get("message_id"))
                    return None
                if remaining > 0:
                    slice_s = min(remaining, TELEGRAM_FLOOD_WAIT_CAP_SECONDS)
                    log("TGERR", f"{method} waiting {slice_s:.0f}s of {remaining:.0f}s flood cooldown")
                    self._sleep_flood_slice(slice_s)
                    continue
            try:
                request = urllib.request.Request(url, data=data)
                with urllib.request.urlopen(request, timeout=_request_timeout) as response:
                    payload = json.load(response)
                ledger_result = (
                    "fallback_delivered"
                    if fallback_legacy and isinstance(payload, dict) and payload.get("ok")
                    else None
                )
                mesh_ledger_record(
                    method,
                    params.get("chat_id"),
                    params.get("text"),
                    payload,
                    result=ledger_result,
                    message_id=params.get("message_id"),
                )
                return payload if isinstance(payload, dict) else None
            except urllib.error.HTTPError as exc:
                with exc:
                    body = exc.read().decode("utf-8", errors="replace")
                if method in {"editMessageText", "editMessageReplyMarkup"} and exc.code == 400:
                    try:
                        edit_payload = json.loads(body)
                    except (ValueError, TypeError):
                        edit_payload = None
                    edit_error = telegram_edit_error(edit_payload)
                    if edit_error == "unchanged":
                        # Telegram already has the requested content; no send occurred.
                        mesh_ledger_record(method, params.get("chat_id"), params.get("text"),
                                           result="suppressed", message_id=params.get("message_id"))
                        return {"ok": True, "result": True}
                    if edit_error == "missing":
                        # Retain the explicit outcome so active cards can replace this ID.
                        mesh_ledger_record(method, params.get("chat_id"), params.get("text"),
                                           edit_payload, message_id=params.get("message_id"))
                        return edit_payload
                if exc.code == 429:
                    retry_after = telegram_retry_after_seconds(body, exc.headers)
                    wait = retry_after + (FLOOD_GATE_MARGIN_SECONDS if gate else 1.0)
                    if gated:
                        self.note_flood_retry_after(wait)
                        if gate:
                            # 짧은 429 도 스탬프를 남긴다 — mesh_send 가 그 사이 같은 봇을 때리지 않게.
                            self._flood_gate_arm(retry_after)
                            if retry_after > TELEGRAM_FLOOD_WAIT_CAP_SECONDS:
                                self._flood_gate_note_blocked(wait)
                                log("TGERR", f"{method} 429 flood retry_after {retry_after:.0f}s; returned without waiting")
                                mesh_ledger_record(method, params.get("chat_id"), params.get("text"), None, message_id=params.get("message_id"))
                                return None
                        if flood_waits < flood_budget:
                            flood_waits += 1
                            remaining = self.outbound_retry_wait_seconds()
                            log(
                                "TGERR",
                                f"{method} 429 flood ({flood_waits}/{flood_budget}); "
                                f"not-before {remaining:.0f}s",
                            )
                            continue
                    elif gate and method != "getUpdates" and retry_after > TELEGRAM_FLOOD_WAIT_CAP_SECONDS:
                        # 버튼 응답 등: 긴 retry_after 를 수신 스레드에서 통째로 자지 않는다.
                        log("TGERR", f"{method} 429 flood retry_after {retry_after:.0f}s; returned without waiting")
                        return None
                    elif flood_waits < flood_budget:
                        # getUpdates: wait this call's retry_after only.
                        # Do not set outbound cooldown or skip later polls.
                        flood_waits += 1
                        deadline = time.monotonic() + wait
                        log(
                            "TGERR",
                            f"{method} 429 flood ({flood_waits}/{flood_budget}); "
                            f"inbound wait {wait:.0f}s",
                        )
                        while True:
                            left = deadline - time.monotonic()
                            if left <= 0:
                                break
                            time.sleep(min(left, TELEGRAM_FLOOD_WAIT_CAP_SECONDS))
                        continue
                if 400 <= exc.code < 500:
                    # 4xx(flood 예산 소진 포함)는 재시도 무의미 — 즉시 단락.
                    log("TGERR", f"{method} failed: HTTP {exc.code} {body[:200]}")
                    mesh_ledger_record(method, params.get("chat_id"), params.get("text"), None, message_id=params.get("message_id"))
                    return None
                attempt += 1
                if attempt >= attempts:
                    log("TGERR", f"{method} failed: HTTP {exc.code} {body[:200]}")
                    mesh_ledger_record(method, params.get("chat_id"), params.get("text"), None, message_id=params.get("message_id"))
                    return None
                if _retry_delay > 0:
                    time.sleep(_retry_delay)
            except Exception as exc:  # noqa: BLE001
                attempt += 1
                if attempt >= attempts:
                    log("TGERR", f"{method} failed: {exc}")
                    mesh_ledger_record(method, params.get("chat_id"), params.get("text"), None, message_id=params.get("message_id"))
                    return None
                if _retry_delay > 0:
                    time.sleep(_retry_delay)

    def call_multipart(
        self,
        method: str,
        fields: dict[str, str],
        file_field: str,
        file_path: Path,
    ) -> dict[str, Any] | None:
        self.assert_outbound_chat(fields.get("chat_id"))
        boundary = "----crb" + secrets.token_hex(16)
        parts: list[bytes] = []
        for name, value in fields.items():
            parts.append(f"--{boundary}\r\n".encode())
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
            parts.append(str(value).encode("utf-8"))
            parts.append(b"\r\n")

        filename = file_path.name
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        parts.append(f"--{boundary}\r\n".encode())
        parts.append(
            (
                f'Content-Disposition: form-data; name="{file_field}"; '
                f'filename="{filename}"\r\n'
            ).encode()
        )
        parts.append(f"Content-Type: {content_type}\r\n\r\n".encode())
        parts.append(file_path.read_bytes())
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode())

        request = urllib.request.Request(
            f"{self.api}/{method}",
            data=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        # C2·C3 (T-260705-72): call() 과 동형 — 429 는 retry_after 대기 후 재시도(별도 예산),
        # 그 외 4xx(치수거부 PNG 등 영구 오류)는 즉시 단락해 폴백/공지 경로로 넘긴다.
        gate = bool(self.flood_gate_keys)
        if gate:
            remaining = self.outbound_retry_wait_seconds()
            if remaining > 0:
                self._flood_gate_note_blocked(remaining)
                log("TGERR", f"{method} upload skipped during flood cooldown {remaining:.0f}s")
                return None
            self._flood_drain_pass(method, droppable=False)
        attempt = 0
        flood_waits = 0
        while True:
            try:
                with urllib.request.urlopen(request, timeout=60) as response:
                    payload = json.load(response)
                return payload if isinstance(payload, dict) else None
            except urllib.error.HTTPError as exc:
                body = exc.read().decode("utf-8", errors="replace")
                if exc.code == 429 and gate:
                    retry_after = telegram_retry_after_seconds(body, exc.headers)
                    self.note_flood_retry_after(retry_after + FLOOD_GATE_MARGIN_SECONDS)
                    self._flood_gate_arm(retry_after)
                    if retry_after > TELEGRAM_FLOOD_WAIT_CAP_SECONDS or flood_waits >= TELEGRAM_FLOOD_MAX_WAITS:
                        self._flood_gate_note_blocked(retry_after)
                        log("TGERR", f"{method} upload 429 flood retry_after {retry_after:.0f}s; returned without waiting")
                        return None
                    flood_waits += 1
                    wait = retry_after + FLOOD_GATE_MARGIN_SECONDS
                    log("TGERR", f"{method} upload 429 flood; waiting {wait:.0f}s ({flood_waits}/{TELEGRAM_FLOOD_MAX_WAITS})")
                    time.sleep(wait)
                    continue
                if exc.code == 429 and flood_waits < TELEGRAM_FLOOD_MAX_WAITS:
                    flood_waits += 1
                    wait = min(telegram_retry_after_seconds(body, exc.headers) + 1.0, TELEGRAM_FLOOD_WAIT_CAP_SECONDS)
                    log("TGERR", f"{method} upload 429 flood; waiting {wait:.0f}s ({flood_waits}/{TELEGRAM_FLOOD_MAX_WAITS})")
                    time.sleep(wait)
                    continue
                if 400 <= exc.code < 500:
                    log("TGERR", f"{method} upload failed: HTTP {exc.code} {body[:200]}")
                    return None
                attempt += 1
                if attempt >= 3:
                    log("TGERR", f"{method} upload failed: HTTP {exc.code} {body[:200]}")
                    return None
                time.sleep(2)
            except Exception as exc:  # noqa: BLE001
                attempt += 1
                if attempt >= 3:
                    log("TGERR", f"{method} upload failed: {exc}")
                    return None
                time.sleep(2)

    def send_typing(self) -> bool:
        payload = self.call(
            "sendChatAction",
            # Shorter than Telegram's 5s action lifetime so a hung call cannot
            # hold the refresher until the indicator has already expired.
            _request_timeout=4,
            _attempts=1,
            chat_id=self.chat_id,
            action="typing",
        )
        ok = bool(payload and payload.get("ok") and payload.get("result"))
        if payload and not ok:
            detail = payload.get("description") or payload.get("error_code") or payload
            log("TGERR", f"sendChatAction rejected: {detail}")
        return ok

    def send_activity_indicator(self, text: str, reply_to_message_id: int | None = None) -> int | None:
        params: dict[str, Any] = {"chat_id": self.chat_id, "text": text}
        if reply_to_message_id:
            params["reply_to_message_id"] = reply_to_message_id
            params["allow_sending_without_reply"] = "true"
        payload = self.call(
            "sendMessage",
            _request_timeout=10,
            _attempts=1,
            _retry_delay=0,
            **params,
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def edit_activity_indicator(self, message_id: int, text: str) -> bool:
        payload = self.call(
            "editMessageText",
            _request_timeout=10,
            _attempts=1,
            _retry_delay=0,
            chat_id=self.chat_id,
            message_id=message_id,
            text=text,
        )
        return bool(payload and payload.get("ok"))

    def delete_activity_indicator(self, message_id: int) -> bool:
        payload = self.call(
            "deleteMessage",
            _request_timeout=10,
            _attempts=1,
            _retry_delay=0,
            chat_id=self.chat_id,
            message_id=message_id,
        )
        return bool(payload and payload.get("ok"))

    def set_message_reaction(self, message_id: int, emoji: str) -> bool:
        payload = self.call(
            "setMessageReaction",
            _request_timeout=10,
            _attempts=1,
            _retry_delay=0,
            chat_id=self.chat_id,
            message_id=message_id,
            reaction=json.dumps([{"type": "emoji", "emoji": emoji}], ensure_ascii=False),
        )
        return bool(payload and payload.get("ok"))

    def download_file(
        self,
        file_id: str,
        output_dir: Path,
        name_hint: str,
        default_suffix: str = ".bin",
        allowed_extensions: set[str] | None = None,
    ) -> Path:
        payload = self.call("getFile", file_id=file_id)
        if not payload or not payload.get("ok") or not isinstance(payload.get("result"), dict):
            raise RuntimeError("Telegram getFile failed")
        file_path = str(payload["result"].get("file_path") or "")
        if not file_path:
            raise RuntimeError("Telegram getFile returned empty file_path")

        suffix = Path(file_path).suffix.lower()
        if not suffix:
            suffix = default_suffix
        if allowed_extensions is not None and suffix not in allowed_extensions:
            suffix = default_suffix
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{safe_filename_part(name_hint)}{suffix}"

        quoted_path = urllib.parse.quote(file_path, safe="/")
        url = f"https://api.telegram.org/file/bot{self.token}/{quoted_path}"
        request = urllib.request.Request(url)
        # T-260705-43: 단발 통짜 read()는 텔레그램 파일서버 지연 국면에
        # 'read operation timed out' 으로 그대로 실패(2026-07-05 제어 노드+작업 노드 크로스노드 재현).
        # chunk read 는 소켓 타임아웃이 청크마다 갱신되고, transient 실패는 백오프 재시도.
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                buf = bytearray()
                with urllib.request.urlopen(request, timeout=60) as response:
                    while True:
                        chunk = response.read(1 << 16)
                        if not chunk:
                            break
                        buf.extend(chunk)
                output_path.write_bytes(bytes(buf))
                return output_path
            except OSError as err:
                last_err = err
                if attempt < 2:
                    time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"file download failed after 3 attempts: {last_err}")

    def with_emoji_prefix(self, text: str) -> str:
        text = strip_memory_citation(text)
        original_text = text
        first_line = text.splitlines()[0].strip() if text.splitlines() else ""
        private_chat = is_private_chat_id(self.chat_id)
        if first_line == self.emoji and not private_chat:
            return text
        text = strip_inline_node_emoji_header(strip_node_emoji_header(text))
        if private_chat:
            text = strip_leading_emoji_decoration(text)
            return text if text.strip() else original_text
        return f"{self.emoji}\n{text}"

    def chunks(self, text: str) -> list[str]:
        text = text or "(empty response)"
        text = self.with_emoji_prefix(text)
        return split_by_utf16_budget(text, self.chunk_size)

    def raw_chunks(self, text: str) -> list[str]:
        text = text or "(empty response)"
        return split_by_utf16_budget(text, self.chunk_size)

    def send_copy_content(self, text: str) -> list[int] | None:
        message_ids: list[int] = []
        for chunk in self.raw_chunks(text):
            payload = self.call("sendMessage", chat_id=self.chat_id, text=chunk)
            if not payload or not payload.get("ok"):
                return None
            result = payload.get("result")
            if not isinstance(result, dict) or not isinstance(result.get("message_id"), int):
                return None
            message_ids.append(int(result["message_id"]))
        return message_ids

    # T-260719-028 b안: viewer=True 는 가시측(흐름/에코 카드) 발신 — 본선(final answer)의
    # flood 재시도 예산(최대 3×61s 대기)을 소비하지 않는 단발 fast-fail 로 보낸다. 뷰어
    # 발신은 jsonl 스레드(답변 발신과 공유)에서 돌므로, 429 폭주 시 카드 1회 유실로
    # 끝나야지 본선을 분 단위로 세워선 안 된다 (구브릿지 가시측 429 행업 재발 방지).
    VIEWER_CALL_BUDGET: dict[str, Any] = {
        "_request_timeout": 10,
        "_attempts": 1,
        "_retry_delay": 0,
    }

    def _send_progress_store(self, *, viewer: bool) -> dict[str, int]:
        return self._viewer_chunk_progress if viewer else self._answer_chunk_progress

    def _send_progress_key(self, text: str, *, viewer: bool) -> str:
        kind = "viewer" if viewer else "answer"
        digest = hashlib.sha256((text or "").encode("utf-8")).hexdigest()
        return f"{kind}:{digest}"

    def send(
        self,
        text: str,
        reply_to_message_id: int | None = None,
        *,
        viewer: bool = False,
    ) -> bool:
        text = strip_memory_citation(text)
        if not text:
            return True
        ok = True
        call_budget = dict(self.VIEWER_CALL_BUDGET) if viewer else {}
        progress = self._send_progress_store(viewer=viewer)
        progress_key = self._send_progress_key(text or "", viewer=viewer)
        skip = int(progress.get(progress_key) or 0)
        sent_count = skip
        index = 0
        for segment in split_answer_for_code_blocks(text or "(empty response)"):
            body = str(segment.get("body") or "")
            if segment.get("code"):
                language = str(segment.get("language") or "")
                chunks = self.raw_chunks(body)
            else:
                language = ""
                chunks = self.chunks(body)
            for chunk in chunks:
                if index < skip:
                    index += 1
                    continue
                params: dict[str, Any] = {"chat_id": self.chat_id, "text": chunk}
                if segment.get("code"):
                    params["entities"] = pre_entities_json(chunk, language)
                if reply_to_message_id and sent_count == 0:
                    # alt3 타래 (spec v0.2 §5, T-260703-14): 분할 시 첫 chunk 만 루트에 단다.
                    # §5-4 — 루트 삭제 등 거부 케이스 포함 유실 0.
                    params["reply_to_message_id"] = reply_to_message_id
                    params["allow_sending_without_reply"] = "true"
                payload = self.call("sendMessage", **call_budget, **params)
                chunk_ok = bool(payload and payload.get("ok"))
                if chunk_ok and isinstance(payload, dict):
                    result = payload.get("result")
                    if isinstance(result, dict) and isinstance(result.get("message_id"), int):
                        log("SEND", f"Telegram sendMessage confirmed mid={result['message_id']}")
                ok = ok and chunk_ok
                if not chunk_ok:
                    # Keep confirmed prefix for this payload; in-memory only (lost on restart).
                    return False
                progress[progress_key] = index + 1
                sent_count += 1
                index += 1
        progress.pop(progress_key, None)
        return ok

    def send_update_button(self, text: str, callback_data: str) -> None:
        reply_markup = json.dumps(
            {"inline_keyboard": [[{"text": self.tr('🔄 지금 업데이트'), "callback_data": callback_data}]]},
            ensure_ascii=False,
        )
        self.call("sendMessage", chat_id=self.chat_id, text=self.with_emoji_prefix(text), reply_markup=reply_markup)

    def send_restart_button(self, text: str, callback_data: str) -> bool:
        reply_markup = json.dumps(
            {"inline_keyboard": [[{"text": self.tr('🔄 브릿지 재시작'), "callback_data": callback_data}]]},
            ensure_ascii=False,
        )
        payload = self.call(
            "sendMessage",
            chat_id=self.chat_id,
            text=self.with_emoji_prefix(text),
            reply_markup=reply_markup,
        )
        return bool(payload and payload.get("ok"))

    def send_message_id(self, text: str, *, viewer: bool = False, reply_markup: str | None = None) -> int | None:
        call_budget = dict(self.VIEWER_CALL_BUDGET) if viewer else {}
        payload = self.call(
            "sendMessage",
            **call_budget,
            chat_id=self.chat_id,
            text=self.with_emoji_prefix(text),
            **({'reply_markup': reply_markup} if reply_markup is not None else {}),
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def edit(self, message_id: int, text: str, *, viewer: bool = False, reply_markup: str | None = None) -> bool:
        return self.edit_message_id(message_id, text, viewer=viewer,
                                    **({'reply_markup': reply_markup} if reply_markup is not None else {})) is not None

    def edit_message_id(
        self, message_id: int, text: str, *, viewer: bool = False,
        replace_missing: bool = False,
        reserve_replacement: Callable[[], bool] | None = None,
        reply_markup: str | None = None,
    ) -> int | None:
        call_budget = dict(self.VIEWER_CALL_BUDGET) if viewer else {}
        payload = self.call(
            "editMessageText",
            **call_budget,
            chat_id=self.chat_id,
            message_id=message_id,
            text=self.with_emoji_prefix(text),
            **({'reply_markup': reply_markup} if reply_markup is not None else {}),
        )
        if payload and (payload.get("ok") or telegram_edit_error(payload) == "unchanged"):
            return message_id
        if replace_missing and telegram_edit_error(payload) == "missing":
            if reserve_replacement is not None and not reserve_replacement():
                return None
            return self.send_message_id(text, viewer=viewer,
                                        **({'reply_markup': reply_markup} if reply_markup is not None else {}))
        return None

    def send_local_attachment(self, path: Path, max_bytes: int) -> bool:
        try:
            size = path.stat().st_size
        except OSError:
            return False
        if size > max_bytes:
            log("ATTACH", f"skip {path}: file too large ({size} bytes)")
            return False

        suffix = path.suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".webp"} and size <= 10 * 1024 * 1024:
            payload = self.call_multipart("sendPhoto", {"chat_id": self.chat_id}, "photo", path)
            if not payload or not payload.get("ok"):
                # C2 (T-260705-72): 치수/포맷 거부 등 sendPhoto 영구 거부는 문서로 폴백
                # (video/voice/audio 와 동형). 폴백 부재가 첨부 무한 재전송 폭풍의 트리거였다.
                payload = self.call_multipart(
                    "sendDocument",
                    {"chat_id": self.chat_id},
                    "document",
                    path,
                )
        elif suffix in VIDEO_EXTENSIONS:
            payload = self.call_multipart("sendVideo", {"chat_id": self.chat_id}, "video", path)
            if not payload or not payload.get("ok"):
                payload = self.call_multipart(
                    "sendDocument",
                    {"chat_id": self.chat_id},
                    "document",
                    path,
                )
        elif suffix in VOICE_ATTACHMENT_EXTENSIONS:
            payload = self.call_multipart("sendVoice", {"chat_id": self.chat_id}, "voice", path)
            if not payload or not payload.get("ok"):
                payload = self.call_multipart(
                    "sendDocument",
                    {"chat_id": self.chat_id},
                    "document",
                    path,
                )
        elif suffix in AUDIO_EXTENSIONS:
            payload = self.call_multipart("sendAudio", {"chat_id": self.chat_id}, "audio", path)
            if not payload or not payload.get("ok"):
                payload = self.call_multipart(
                    "sendDocument",
                    {"chat_id": self.chat_id},
                    "document",
                    path,
                )
        else:
            payload = self.call_multipart("sendDocument", {"chat_id": self.chat_id}, "document", path)
        return bool(payload and payload.get("ok"))

    def send_approval_prompt(self, prompt: "ApprovalPrompt") -> int | None:
        buttons = [
            [
                {
                    "text": f"{option.number}. {option.short_label}",
                    "callback_data": (
                        f"{APPROVAL_CALLBACK_PREFIX}:{prompt.short_signature}:{option.number}"
                    ),
                }
            ]
            for option in prompt.options
        ]
        reply_markup = json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)
        payload = self.call(
            "sendMessage",
            chat_id=self.chat_id,
            text=self.with_emoji_prefix(prompt.telegram_text(self.language_code())),
            reply_markup=reply_markup,
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def update_approval_prompt(
        self,
        message_id: int | None,
        prompt: "ApprovalPrompt",
        status_text: str,
        selected: "ApprovalOption | None" = None,
    ) -> None:
        if message_id is None:
            return
        if selected:
            buttons = [
                [
                    {
                        "text": f"✅ {selected.number}. {selected.short_label}",
                        "callback_data": f"{APPROVAL_CALLBACK_PREFIX}:done:{selected.number}",
                    }
                ]
            ]
        else:
            buttons = []
        self.call(
            "editMessageText",
            chat_id=self.chat_id,
            message_id=message_id,
            text=self.with_emoji_prefix(f"{prompt.telegram_text(self.language_code())}\n\n{status_text}"),
            reply_markup=json.dumps({"inline_keyboard": buttons}, ensure_ascii=False),
        )

    def send_choice_prompt(self, prompt: "ChoicePrompt") -> int | None:
        buttons = [
            [
                {
                    "text": f"{option.value}. {option.short_label}",
                    "callback_data": (
                        f"{CHOICE_CALLBACK_PREFIX}:{prompt.short_signature}:{option.value}"
                    ),
                }
            ]
            for option in prompt.options
        ]
        reply_markup = json.dumps({"inline_keyboard": buttons}, ensure_ascii=False)
        payload = self.call(
            "sendMessage",
            chat_id=self.chat_id,
            text=self.with_emoji_prefix(prompt.telegram_text(self.language_code())),
            reply_markup=reply_markup,
        )
        result = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(result, dict) and isinstance(result.get("message_id"), int):
            return int(result["message_id"])
        return None

    def update_choice_prompt(
        self,
        message_id: int | None,
        prompt: "ChoicePrompt",
        status_text: str,
        selected: "ChoiceOption | None" = None,
    ) -> None:
        if message_id is None:
            return
        if selected:
            buttons = [
                [
                    {
                        "text": f"✅ {selected.value}. {selected.short_label}",
                        "callback_data": f"{CHOICE_CALLBACK_PREFIX}:done:{selected.value}",
                    }
                ]
            ]
        else:
            buttons = []
        self.call(
            "editMessageText",
            chat_id=self.chat_id,
            message_id=message_id,
            text=self.with_emoji_prefix(f"{prompt.telegram_text(self.language_code())}\n\n{status_text}"),
            reply_markup=json.dumps({"inline_keyboard": buttons}, ensure_ascii=False),
        )


@dataclass(frozen=True)
class TransportChoice:
    value: str
    key: str = ""
    index: int = 0
    selected_index: int | None = None


@runtime_checkable
class ReplTransport(Protocol):
    """Minimum input/session contract shared by tmux and native ConPTY."""

    supports_pane_features: bool

    def verify(self) -> None: ...

    def paste_prompt(self, text: str) -> None: ...

    def clear_composer(self) -> None: ...

    def capture_screen(self, lines: int = 80) -> str: ...

    def send_key(self, key: str) -> None: ...

    def send_choice(self, option: TransportChoice) -> None: ...

    def session_file(self) -> Path: ...


class TmuxTransport:
    """Behavior-compatible transport for the existing visible tmux REPL."""

    supports_pane_features = True
    # 붙여 넣었지만 창이 떠서 못 낸 글. 창이 닫히면 입력칸에 그대로 남아 있다.
    _unsent_prompt = ""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._thread_lock = threading.RLock()

    @contextmanager
    def composer_lock(self):
        with self._thread_lock:
            path = composer_lock_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as lock_file:
                # ⚠️ 제거 금지 (DO NOT REMOVE) — codex composer single-writer guard (T-260628-35)
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    if fcntl is not None:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def tmux(self, *args: str, input_text: str | None = None) -> subprocess.CompletedProcess[str]:
        cmd = [self.config.tmux_bin, "-L", self.config.tmux_socket, *args]
        kwargs: dict[str, Any] = {
            "capture_output": True,
            "text": True,
            "timeout": 15,
        }
        if input_text is None:
            kwargs["stdin"] = subprocess.DEVNULL
        else:
            kwargs["input"] = input_text
        proc = subprocess.run(cmd, **kwargs)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"tmux {' '.join(args)} failed: {detail}")
        return proc

    def verify(self) -> None:
        self.tmux("has-session", "-t", self.config.session_target)

    def pane_pid(self) -> int:
        out = self.tmux("display-message", "-p", "-t", self.config.pane_target, "#{pane_pid}")
        raw = out.stdout.strip()
        if not raw.isdigit():
            raise RuntimeError(f"could not resolve pane pid: {raw!r}")
        return int(raw)

    def _require_composer_unlocked(self, ours: str = "") -> str:
        """붙이거나 지우기 앞: 입력칸이 보이는 화면을 돌려준다. 1초 안에 안 보이면 SubmitBlocked."""
        for attempt in range(10):
            if attempt:
                time.sleep(0.1)
            screen = self.capture_screen(30)
            if codex_composer_box(screen, ours) is not None:
                return screen
        raise SubmitBlocked("composer not visible", pasted=False)

    def _unsent_prompt_waiting_unlocked(self, payload: str) -> bool:
        """전에 못 낸 같은 글이 입력칸에 그대로 있는가. 그러면 또 붙이지 않고 그 글을 낸다."""
        if not payload or self._unsent_prompt != payload:
            return False
        return composer_box_holds_prompt(codex_composer_box(self.capture_screen(30), payload), payload)

    def _wait_prompt_in_composer_unlocked(self, payload: str, before: str) -> None:
        """첫 Enter 앞: 붙인 글이 입력칸에 보일 때까지 3초 안에서 기다린다. 안 보이면 SubmitBlocked.

        모르는 창을 알아보려 하지 않는다. 우리 글이 보이는 것만 조건으로 삼는다 (T-261225-012).
        """
        box = None
        for attempt in range(30):
            if attempt:
                time.sleep(0.1)
            screen = self.capture_visible_screen()
            if not screen:
                # tmux 는 빈 창도 줄마다 줄바꿈을 낸다(3.4 실측). 한 글자도 없는 답은 견줄 화면이 없다는 뜻이다.
                return
            box = codex_composer_box(screen, payload)
            if composer_box_holds_prompt(box, payload):
                return
        if (box and composer_footer_visible(box)
                and composer_box_head(box) not in ("", composer_box_head(codex_composer_box(before, payload)))):
            # 입력칸이 상태 줄까지 보이고 붙인 뒤에 글이 바뀌었다 = 우리 글이 다르게 그려졌다(그림 표시 등). 한 번만 친다.
            log("REPL", "pasted prompt drawn differently; single submit")
            return
        self._unsent_prompt = payload
        raise SubmitBlocked("prompt not visible in composer", pasted=True)

    def _paste_prompt_unlocked(self, prompt: str) -> None:
        payload = prompt.rstrip("\n")
        if not payload:
            return
        self.verify()
        slash_command = is_codex_slash_command(payload)
        guard = submit_screen_guard_enabled()
        # A nonempty composer replaces the side footer with typing hints, so
        # detect the destination before paste-buffer changes that screen.
        if guard:
            before = self._require_composer_unlocked(payload)
        else:
            before = self.capture_screen(30) if not slash_command else ""
        side_input = not slash_command and is_side_screen(before)
        steer_input = side_input or (not slash_command and screen_has_repl_busy_marker(before))
        if not self._unsent_prompt_waiting_unlocked(payload):
            self.tmux("load-buffer", "-", input_text=payload)
            self.tmux("paste-buffer", "-p", "-t", self.config.pane_target)
        self._unsent_prompt = ""
        # Enter steers the running turn at its next tool boundary. Tab waits
        # for the whole turn, which can hide a status question for minutes.
        # Submit once when steering; idle input keeps its configured key.
        key = "Enter" if slash_command or steer_input else self.config.submit_key
        count = 1 if slash_command or steer_input else self.config.enter_count if key == "Enter" else 1
        # An approval dialog can open right after the paste or the submit, and
        # Enter there accepts its first option. Press only while our text shows.
        if key == "Enter" and guard:
            self._wait_prompt_in_composer_unlocked(payload, before)
        self.tmux("send-keys", "-t", self.config.pane_target, key)
        time.sleep(0.3)
        for _ in range(count - 1):
            # The sent text stays in the transcript, so a repeat also needs the
            # composer footer: an unknown dialog under it must not get Enter.
            box = codex_composer_box(self.capture_visible_screen(), payload)
            if not composer_box_holds_prompt(box, payload) or not composer_footer_visible(box):
                return
            self.tmux("send-keys", "-t", self.config.pane_target, key)
            time.sleep(0.3)

    def paste_prompt(self, prompt: str) -> None:
        with self.composer_lock():
            self._paste_prompt_unlocked(prompt)

    def replace_prompt(self, prompt: str) -> None:
        with self.composer_lock():
            if not self._unsent_prompt_waiting_unlocked(prompt.rstrip("\n")):
                self._clear_composer_unlocked()
            self._paste_prompt_unlocked(prompt)

    def _clear_composer_unlocked(self) -> None:
        self.verify()
        if submit_screen_guard_enabled():
            self._require_composer_unlocked(self._unsent_prompt)
        # C-u only clears text before the cursor. After a rejected slash command,
        # Codex can leave the cursor before stale text, so clear both sides.
        for key in ("C-e", "C-u", "C-a", "C-k"):
            self.tmux("send-keys", "-t", self.config.pane_target, key)
            time.sleep(0.05)
        time.sleep(0.1)

    def clear_composer(self) -> None:
        with self.composer_lock():
            self._clear_composer_unlocked()

    def capture_screen(self, lines: int = 80) -> str:
        # History + visible. -S -<n> starts n lines above the bottom (scrollback).
        # Keep this argv for existing consumers; /clear confirmation must not use it.
        out = self.tmux(
            "capture-pane",
            "-p",
            "-J",
            "-S",
            f"-{max(1, lines)}",
            "-t",
            self.config.pane_target,
        )
        return out.stdout

    def capture_visible_screen(self) -> str:
        """Current pane visible area only. Omitting -S drops history/scrollback."""
        out = self.tmux(
            "capture-pane",
            "-p",
            "-J",
            "-t",
            self.config.pane_target,
        )
        return out.stdout

    # Compatibility aliases for external callers during the transport rename.
    capture_pane = capture_screen

    def _clear_status_id_unlocked(self) -> str:
        # /status is a native, non-model command. Never clear somebody's draft
        # to issue it, and do not accept an unchanged/stale status in history.
        seen = {"visible": "", "reply": "", "alternate": None}

        def blocked(reason: str) -> str:
            # Stage codes only: never log terminal text, account or session IDs.
            # The unrecognised screen itself goes to the masked local sidecar
            # (T-261015-010) so the next fix starts from a real capture.
            log("CLEAR", f"native identity probe blocked: {reason}")
            write_clear_probe_sidecar(
                getattr(getattr(self, "config", None), "state_dir", None), reason,
                seen["visible"], reply=seen["reply"], alternate=seen["alternate"])
            return ""

        seen["visible"] = self.capture_visible_screen()
        if not clear_identity_probe_ready(seen["visible"]):
            return blocked("composer_not_idle")
        alternate = self.tmux(
            "display-message", "-p", "-t", self.config.pane_target, "#{alternate_on}",
        ).stdout.strip() == "1"
        seen["alternate"] = alternate
        if alternate:
            # Alternate screens crop command/title without retaining history.
            # Inline mode keeps its command-echo freshness check unchanged.
            self.tmux("send-keys", "-t", self.config.pane_target, "C-l")
            for _ in range(10):
                time.sleep(0.1)
                visible = self.capture_visible_screen()
                seen["visible"] = visible
                if not clear_identity_probe_ready(visible):
                    return blocked("composer_changed_after_view_clear")
                if clear_probe_view_is_reset(visible):
                    break
            else:
                return blocked("reset_view_unrecognized")
        command_re = r"(?m)^\s*(?:[›»] )?/status\s*$"
        before = self.capture_screen(2000)
        before_count = len(list(re.finditer(command_re, before)))

        def fresh_reply() -> str:
            visible = self.capture_visible_screen()
            seen["visible"] = visible
            if not clear_identity_probe_ready(visible):
                return ""
            after = self.capture_screen(2000)
            commands = list(re.finditer(command_re, after))
            if len(commands) > before_count:
                reply = after[commands[-1].end():]
            elif alternate:
                reply = visible
            else:
                return ""
            if CLEAR_PROBE_FOREIGN_INPUT_RE.search(reply):
                return ""
            return reply

        try:
            self._paste_prompt_unlocked("/status")
        except SubmitBlocked:
            return blocked("status_not_submitted")
        try:
            for _ in range(10):
                time.sleep(0.1)
                reply = fresh_reply()
                seen["reply"] = reply
                sid = clear_status_session_id(reply, allow_cropped=alternate)
                if sid:
                    return sid
            return blocked("fresh_status_unrecognized")
        finally:
            # Ctrl+L clears only the terminal view, not the conversation. Leave
            # another command, a new draft, a question or a working turn alone.
            reply = fresh_reply()
            if (CLEAR_STATUS_SESSION_ROW_RE.search(reply)
                    and (CODEX_PRODUCT_NAME in reply
                         or clear_cropped_status_fields(reply))):
                self.tmux("send-keys", "-t", self.config.pane_target, "C-l")

    def submit_clear_with_identity(self, text: str) -> dict[str, Any]:
        with self.composer_lock():
            before_id = self._clear_status_id_unlocked()
            cursor = self.clear_log_cursor()
            if not before_id or not cursor:
                log("CLEAR", f"preflight failed: status={bool(before_id)} process={bool(cursor)}")
                raise RuntimeError("현재 세션 ID와 실행 프로세스를 확인하지 못해 /clear를 실행하지 않았습니다.")
            if not clear_identity_probe_ready(self.capture_visible_screen()):
                raise RuntimeError("입력창이 바뀌어 /clear를 실행하지 않았습니다.")
            cursor["before_session_id"] = before_id
            cursor["identity_required"] = True
            self._paste_prompt_unlocked(text)
            return cursor

    def clear_identity_confirms_reset(self, cursor: dict[str, Any]) -> bool:
        # Keep confirmation local to the submitted request and original process.
        # Repeated Telegram /clear messages only observe this watch.
        with self.composer_lock():
            if not self.clear_log_confirms_reset(cursor):
                return False
            now = time.monotonic()
            if now < getattr(self, "_clear_identity_probe_after", 0):
                return False
            self._clear_identity_probe_after = now + 5
            active_id = self._clear_status_id_unlocked()
            if (not active_id or active_id == cursor.get("before_session_id")
                    or not self.clear_log_confirms_reset(cursor)):
                return False
            # Newer receipts may carry an explicit thread ID. Match it too;
            # older in-process receipts have no ID, so the locked native status
            # binds the sole fresh start event to the active conversation.
            event_id = cursor.get("started_session_id")
            if event_id and active_id != event_id:
                return False
            cursor["after_session_id"] = active_id
            return True

    def clear_log_cursor(self) -> dict[str, Any] | None:
        """Read-only watermark, bound to the TUI process in this pane."""
        try:
            pids = descendants(self.pane_pid())
            path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "logs_2.sqlite"
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                top = int(db.execute("SELECT coalesce(max(id), 0) FROM logs").fetchone()[0])
                # Global log volume is unrelated to an idle pane's identity.
                # Other panes can emit >20k rows since this TUI last logged.
                rows = []
                for pid in pids:
                    rows.extend(db.execute(
                        "SELECT DISTINCT process_uuid FROM logs WHERE process_uuid LIKE ? "
                        "AND target LIKE 'codex_tui::%'", (f"pid:{pid}:%",)).fetchall())
                owners = []
                for (owner,) in rows:
                    match = re.fullmatch(r"pid:(\d+):[0-9a-f-]{36}", owner or "")
                    if match and int(match[1]) in pids:
                        owners.append((owner, int(match[1])))
                if len(owners) != 1:
                    return None
                # Newer TUIs use a descendant app-server daemon. Snapshot its
                # process UUID before submission; never adopt a new/restarted
                # server or another pane's server while waiting for /clear.
                tui_owner, tui_pid = owners[0]
                servers = []
                embedded_server = db.execute(
                    "SELECT 1 FROM logs WHERE process_uuid = ? "
                    "AND target LIKE 'codex_app_server::%' LIMIT 1", (tui_owner,),
                ).fetchone()
                if not embedded_server:
                    # An older TUI runs its own server. Apps launched by that
                    # session can also be descendants, but cannot own its reset.
                    owned_pids = descendants(tui_pid)
                    server_rows = []
                    for pid in owned_pids:
                        server_rows.extend(db.execute(
                            "SELECT DISTINCT process_uuid FROM logs WHERE process_uuid LIKE ? "
                            "AND target LIKE 'codex_app_server::%'", (f"pid:{pid}:%",)).fetchall())
                    for (owner,) in server_rows:
                        match = re.fullmatch(r"pid:(\d+):[0-9a-f-]{36}", owner or "")
                        if match and int(match[1]) in owned_pids and owner != tui_owner:
                            servers.append((owner, int(match[1])))
                if len(servers) > 1:
                    return None
                receipt_owner, receipt_pid = servers[0] if servers else owners[0]
                connection_id = None
                if servers:
                    # A daemon can serve more than one client. Only bind an
                    # unambiguous connection and require its ID on the receipt.
                    connections = set()
                    for (body,) in db.execute(
                        "SELECT feedback_log_body FROM logs WHERE process_uuid = ? "
                        "AND id <= ? AND target = 'codex_app_server::message_processor'",
                        (receipt_owner, top),
                    ):
                        # Health/discovery clients can connect only to initialize.
                        # They have not driven a session and must not make the
                        # existing TUI connection ambiguous. A later receipt still
                        # has to match the connection pinned here.
                        if re.match(r"app-server request: initialize\s", body or ""):
                            continue
                        connections.update(re.findall(r"\bconnection_id=ConnectionId\((\d+)\)", body or ""))
                    if len(connections) != 1:
                        return None
                    connection_id = connections.pop()
                return {"path": str(path), "after_id": top,
                        "process_uuid": tui_owner, "pid": tui_pid,
                        "receipt_process_uuid": receipt_owner, "receipt_pid": receipt_pid,
                        "receipt_connection_id": connection_id,
                        "at_ns": time.time_ns()}
        except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError, RuntimeError):
            return None

    def clear_log_confirms_reset(self, cursor: dict[str, Any]) -> bool:
        """A fresh thread/started receipt from the same, still attached TUI.

        Codex 0.155 can omit the resume banner and delays rollout creation until
        input arrives. Neither a blank screen nor another thread's file suffices.
        Missing/changed log schemas fail closed to the existing receipt path.
        """
        try:
            if int(cursor["pid"]) not in descendants(self.pane_pid()):
                return False
            # Older persisted watches have no separate receipt owner.
            receipt_pid = int(cursor.get("receipt_pid", cursor["pid"]))
            receipt_owner = str(cursor.get("receipt_process_uuid", cursor["process_uuid"]))
            if receipt_pid not in descendants(int(cursor["pid"])):
                return False
            path = Path(cursor["path"])
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
                if cursor.get("identity_required"):
                    # A physical keyboard does not take the bridge's lock.
                    # Resume/fork can select C after /clear started B, without
                    # emitting another thread/started on some CLI versions.
                    switches = db.execute(
                        "SELECT feedback_log_body FROM logs WHERE id > ? AND process_uuid = ? "
                        "AND target LIKE 'codex_app_server::%' "
                        "AND (feedback_log_body LIKE '%thread/resume%' "
                        "OR feedback_log_body LIKE '%thread/fork%')",
                        (int(cursor["after_id"]), receipt_owner),
                    )
                    for (body,) in switches:
                        if not re.search(r'(?:rpc.method="|app-server request: )thread/(?:resume|fork)(?:"|\s)', body or ""):
                            continue
                        connection = cursor.get("receipt_connection_id")
                        if connection is None or re.search(
                                r'(?:app_server.connection_id=' + re.escape(str(connection)) + r'(?:\s|})'
                                r'|connection_id=ConnectionId\(' + re.escape(str(connection)) + r'\))', body):
                            return False
                rows = db.execute(
                    "SELECT feedback_log_body FROM logs WHERE id > ? AND process_uuid = ? "
                    "AND (ts > ? OR (ts = ? AND ts_nanos >= ?)) "
                    "AND target = 'codex_app_server::outgoing_message' "
                    "AND feedback_log_body LIKE '%app-server event: thread/started%' "
                    "ORDER BY id LIMIT 2",
                    (int(cursor["after_id"]), receipt_owner,
                     int(cursor["at_ns"]) // 1_000_000_000,
                     int(cursor["at_ns"]) // 1_000_000_000,
                     int(cursor["at_ns"]) % 1_000_000_000),
                ).fetchall()
            if len(rows) > 1:
                return False
            receipts = [body for (body,) in rows if body
                        and 'rpc.method="thread/start"' in body
                        and 'app_server.client_name="codex-tui"' in body
                        and re.search(r'rpc.request_id=\d+(?:\s|})', body)
                        and (cursor.get("receipt_connection_id") is None or re.search(
                            r'\bapp_server.connection_id=' + re.escape(str(cursor["receipt_connection_id"])) + r'(?:\s|})', body))
                        and re.search(r'app-server event: thread/started(?:\s|$)', body)]
            if len(receipts) != 1:
                return False
            ids = re.findall(
                r'\b(?:thread_id|session_id)="?([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})(?:"|\s|}|$)',
                receipts[0])
            if len(set(ids)) > 1:
                return False
            if ids:
                cursor["started_session_id"] = ids[0].lower()
            return True
        except (KeyError, TypeError, OSError, ValueError, sqlite3.Error,
                subprocess.SubprocessError, RuntimeError):
            return False

    def prepare_main_for_clear(self) -> str:
        """Select the parent view without interrupting either conversation."""
        def busy(screen: str) -> bool:
            return bool(parse_approval_prompt(screen) or parse_choice_prompt(screen)) or screen_has_repl_busy_marker(screen) or any(
                re.match(r"^• (?:" + re.escape(QUEUED_INPUTS_TITLE) + r"|" + re.escape(QUEUED_INPUTS_LEGACY_TITLE) + r"\b)", line)
                or (line.startswith("• ") and "esc to interru" in line.lower())
                for line in screen.splitlines())

        def main_visible(screen: str) -> bool:
            if not screen.strip() or is_side_screen(screen):
                return False
            tail = "\n".join(screen.rstrip().splitlines()[-8:])
            return bool(re.search(r"\bMain\s*\[|ctrl\s*\+\s*/\s+for side", tail)
                        or parse_codex_footer_status(screen))

        def restore_side() -> None:
            self.tmux("send-keys", "-t", self.config.pane_target, "C-/")
            for _ in range(20):
                time.sleep(0.1)
                if is_side_screen(self.capture_screen(80)):
                    return

        with self.composer_lock():
            before = self.capture_screen(80)
            if not is_side_screen(before):
                return "unconfirmed"
            if busy(before):
                return "busy"
            self.tmux("send-keys", "-t", self.config.pane_target, "C-/")
            observed_main = False
            stable = 0
            for _ in range(30):
                time.sleep(0.1)
                screen = self.capture_screen(80)
                if not main_visible(screen):
                    stable = 0
                    continue
                observed_main = True
                if busy(screen):
                    restore_side()
                    return "busy"
                stable += 1
                if stable >= 2:
                    return "ready"
            if observed_main:
                restore_side()
            return "unconfirmed"

    @contextmanager
    def temporary_window_width(self, columns: int = STATUS_WIDE_CAPTURE_COLUMNS):
        try:
            out = self.tmux(
                "display-message",
                "-p",
                "-t",
                self.config.pane_target,
                "#{window_id} #{window_width} #{window_height} #{pane_width} #{pane_height}",
            )
            window_id, window_width, window_height, pane_width, pane_height = out.stdout.strip().split()
            original_window_width = int(window_width)
            original_window_height = int(window_height)
            original_pane_width = int(pane_width)
            original_pane_height = int(pane_height)
        except Exception as exc:  # noqa: BLE001
            log("REPL", f"wide status capture unavailable: {exc}")
            yield
            return

        target_width = max(columns, original_window_width)
        resized = False
        if target_width > original_window_width:
            try:
                self.tmux("resize-window", "-t", window_id, "-x", str(target_width), "-y", str(original_window_height))
                self.tmux("resize-pane", "-t", self.config.pane_target, "-x", str(target_width))
                resized = True
                time.sleep(0.15)
            except Exception as exc:  # noqa: BLE001
                log("REPL", f"wide status capture resize failed: {exc}")
        try:
            yield
        finally:
            if resized:
                try:
                    self.tmux(
                        "resize-pane",
                        "-t",
                        self.config.pane_target,
                        "-x",
                        str(original_pane_width),
                        "-y",
                        str(original_pane_height),
                    )
                    self.tmux(
                        "resize-window",
                        "-t",
                        window_id,
                        "-x",
                        str(original_window_width),
                        "-y",
                        str(original_window_height),
                    )
                except Exception as exc:  # noqa: BLE001
                    log("REPL", f"wide status capture restore failed: {exc}")

    def send_key(self, key: str) -> None:
        normalized = key.strip().lower()
        if normalized in {"esc", "escape"}:
            self.tmux("send-keys", "-t", self.config.pane_target, "Escape")
            return
        if normalized in {"enter", "return"}:
            self.tmux("send-keys", "-t", self.config.pane_target, "Enter")
            return
        if not normalized:
            raise RuntimeError("empty approval key")
        self.tmux("send-keys", "-t", self.config.pane_target, normalized)
        time.sleep(0.1)
        self.tmux("send-keys", "-t", self.config.pane_target, "Enter")

    def send_choice(self, option: TransportChoice) -> None:
        if option.key:
            self.send_key(option.key)
            return

        if option.selected_index is not None:
            delta = option.index - option.selected_index
            key = "Down" if delta > 0 else "Up"
            for _ in range(abs(delta)):
                self.tmux("send-keys", "-t", self.config.pane_target, key)
                time.sleep(0.05)
            self.tmux("send-keys", "-t", self.config.pane_target, "Enter")
            return

        self.send_key(option.value)

    def focus_pending_question(self) -> None:
        # Navigation only. Never use send_key here: it also sends Enter.
        self.tmux("send-keys", "-t", self.config.pane_target, "S-Left")

    def send_choice_text(self, text: str) -> None:
        # Caller has verified the empty question editor and holds composer_lock.
        self.tmux("load-buffer", "-", input_text=text)
        self.tmux("paste-buffer", "-p", "-t", self.config.pane_target)
        self.tmux("send-keys", "-t", self.config.pane_target, "Enter")

    send_approval_key = send_key

    def send_choice_option(self, prompt: ChoicePrompt, option: ChoiceOption) -> None:
        selected = prompt.selected_option()
        self.send_choice(
            TransportChoice(
                value=option.value,
                key=option.key,
                index=option.index,
                selected_index=selected.index if selected is not None else None,
            )
        )

    def session_file(self) -> Path:
        pid = self.pane_pid()
        path = session_file_from_descendants(pid)
        if path:
            return path
        path = newest_codex_tui_session()
        if path:
            return path
        raise RuntimeError("could not find active Codex TUI session JSONL")

    def session_file_for_reset(self) -> Path | None:
        # Newest-on-disk is a watch fallback, not proof that this pane reset.
        pid = self.pane_pid()
        return session_file_from_descendants(pid)


CONPTY_DESCRIPTOR_SCHEMA = 1
CONPTY_MAX_FRAME_BYTES = 256 * 1024


class ConPtyIpcUnavailable(RuntimeError):
    """The named pipe could not be opened, so no request bytes were written."""


class ConPtyGenerationChanged(RuntimeError):
    """The host rejected a request for a stale descriptor generation."""


class ConPtyTransport:
    """Authenticated client for a foreground bridge-owned Windows ConPTY host."""

    supports_pane_features = False

    def __init__(
        self,
        config: Config,
        requester: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.config = config
        self.state_path = config.conpty_state_path or (
            config.state_dir / "codex-telegram-bridge" / "repl-host.json"
        )
        self._requester = requester
        self._request_lock = threading.Lock()
        self.generation, self.capability, self.pipe_name = self._read_descriptor()

    def _identity(self) -> tuple[str, str, str]:
        return self.generation, self.capability, self.pipe_name

    def _read_descriptor(self) -> tuple[str, str, str]:
        descriptor = read_json(self.state_path)
        if not descriptor:
            raise RuntimeError("ConPTY host descriptor is missing")
        if descriptor.get("schema") != CONPTY_DESCRIPTOR_SCHEMA:
            raise RuntimeError("ConPTY host descriptor schema mismatch")
        generation = self._descriptor_value(descriptor, "generation", minimum=16)
        capability = self._descriptor_value(descriptor, "capability", minimum=32)
        pipe_name = self._descriptor_value(descriptor, "pipe_name", minimum=12)
        if not pipe_name.startswith("\\\\.\\pipe\\codex-repl-host-"):
            raise RuntimeError("ConPTY host descriptor pipe is invalid")
        return generation, capability, pipe_name

    def _reload_descriptor_locked(self) -> bool:
        previous = self._identity()
        self.generation, self.capability, self.pipe_name = self._read_descriptor()
        changed = self._identity() != previous
        if changed:
            log("REPL", f"ConPTY descriptor rebound generation={self.generation[:8]}")
        return changed

    def _wait_for_descriptor_change_locked(
        self, previous: tuple[str, str, str]
    ) -> bool:
        deadline = time.monotonic() + max(
            0.1, int(self.config.conpty_timeout_ms) / 1000.0
        )
        while time.monotonic() < deadline:
            try:
                self._reload_descriptor_locked()
            except RuntimeError:
                pass
            if self._identity() != previous:
                return True
            time.sleep(0.05)
        return False

    def rebind(self) -> bool:
        """Reload the owned-host descriptor after a native turn is lost."""

        with self._request_lock:
            return self._reload_descriptor_locked()

    @staticmethod
    def _descriptor_value(descriptor: dict[str, Any], key: str, minimum: int) -> str:
        value = descriptor.get(key)
        if not isinstance(value, str) or len(value) < minimum:
            raise RuntimeError(f"ConPTY host descriptor {key} is invalid")
        return value

    def _pipe_request(self, request: dict[str, Any]) -> dict[str, Any]:
        if os.name != "nt":
            raise RuntimeError("ConPtyTransport requires native Windows")
        import ctypes

        timeout_ms = max(100, int(self.config.conpty_timeout_ms))
        wait_named_pipe = ctypes.windll.kernel32.WaitNamedPipeW
        wait_named_pipe.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        wait_named_pipe.restype = ctypes.c_int
        deadline = time.monotonic() + (timeout_ms / 1000.0)
        encoded = (json.dumps(request, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        if len(encoded) > CONPTY_MAX_FRAME_BYTES:
            raise RuntimeError("ConPTY IPC frame is too large")
        # The host creates one named-pipe instance per request. Retry only the
        # connection-establishment gap between instances; never replay after a
        # write because a paste may already have reached the TUI.
        pipe = None
        last_open_error: OSError | None = None
        while pipe is None:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if remaining_ms <= 0:
                raise ConPtyIpcUnavailable(
                    "ConPTY host IPC is unavailable"
                ) from last_open_error
            if not wait_named_pipe(self.pipe_name, remaining_ms):
                time.sleep(0.01)
                continue
            try:
                pipe = open(self.pipe_name, "r+b", buffering=0)
            except OSError as exc:
                last_open_error = exc
                time.sleep(0.01)
        try:
            with pipe:
                pipe.write(encoded)
                response = bytearray()
                while len(response) <= CONPTY_MAX_FRAME_BYTES:
                    chunk = pipe.read(1)
                    if not chunk or chunk == b"\n":
                        break
                    response.extend(chunk)
        except OSError as exc:
            raise RuntimeError("ConPTY host IPC failed") from exc
        if not response or len(response) > CONPTY_MAX_FRAME_BYTES:
            raise RuntimeError("ConPTY host IPC response is invalid")
        try:
            payload = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RuntimeError("ConPTY host IPC response is invalid") from exc
        if not isinstance(payload, dict):
            raise RuntimeError("ConPTY host IPC response is invalid")
        return payload

    def _request(self, op: str, **params: Any) -> dict[str, Any]:
        # JSONL watching, health checks, and queue draining share one pipe.
        # Serialize them so a busy single instance is never treated as death.
        with self._request_lock:
            previous = self._identity()
            try:
                self._reload_descriptor_locked()
            except RuntimeError:
                if not self._wait_for_descriptor_change_locked(previous):
                    raise

            for attempt in range(2):
                request_identity = self._identity()
                request_id = secrets.token_hex(12)
                request = {
                    "schema": CONPTY_DESCRIPTOR_SCHEMA,
                    "request_id": request_id,
                    "generation": self.generation,
                    "capability": self.capability,
                    "op": op,
                    **params,
                }
                try:
                    response = (
                        self._requester(request)
                        if self._requester
                        else self._pipe_request(request)
                    )
                except ConPtyIpcUnavailable:
                    if attempt == 0 and self._wait_for_descriptor_change_locked(
                        request_identity
                    ):
                        continue
                    raise
                if not isinstance(response, dict):
                    raise RuntimeError("ConPTY host IPC response is invalid")
                if response.get("request_id") != request_id:
                    raise RuntimeError("ConPTY host IPC response id mismatch")
                response_generation = str(response.get("generation", ""))
                if not secrets.compare_digest(response_generation, self.generation):
                    error = ConPtyGenerationChanged("ConPTY host generation changed")
                    rejected_stale = (
                        response.get("ok") is not True
                        and response.get("error") == "generation_mismatch"
                    )
                    if (
                        attempt == 0
                        and rejected_stale
                        and self._wait_for_descriptor_change_locked(request_identity)
                    ):
                        continue
                    raise error
                if response.get("ok") is not True:
                    code = str(response.get("error", "request_failed"))
                    raise RuntimeError(f"ConPTY host rejected request: {code}")
                return response
        raise RuntimeError("ConPTY host IPC retry exhausted")

    def verify(self) -> None:
        self._request("verify")

    def paste_prompt(self, text: str) -> None:
        payload = text.rstrip("\n")
        if not payload:
            return
        self._request(
            "paste",
            text=payload,
            clear_before=False,
            submit_key="Enter" if is_codex_slash_command(payload) else self.config.submit_key,
            enter_count=(
                1
                if is_codex_slash_command(payload) or self.config.submit_key != "Enter"
                else self.config.enter_count
            ),
        )

    def replace_prompt(self, text: str) -> None:
        payload = text.rstrip("\n")
        if not payload:
            return
        self._request(
            "paste",
            text=payload,
            clear_before=True,
            submit_key="Enter" if is_codex_slash_command(payload) else self.config.submit_key,
            enter_count=(
                1
                if is_codex_slash_command(payload) or self.config.submit_key != "Enter"
                else self.config.enter_count
            ),
        )

    def clear_composer(self) -> None:
        self._request("clear")

    def capture_screen(self, lines: int = 80) -> str:
        response = self._request("capture", lines=clamp(int(lines), 1, 500))
        screen = response.get("screen", "")
        return screen if isinstance(screen, str) else ""

    def capture_visible_screen(self) -> str:
        # No tmux pane. /clear confirmation uses the host-bound session_file() path/ino.
        return ""

    def send_key(self, key: str) -> None:
        normalized = key.strip()
        if not normalized:
            raise RuntimeError("empty ConPTY key")
        self._request("key", key=normalized)

    def send_choice(self, option: TransportChoice) -> None:
        self._request(
            "choice",
            value=option.value,
            key=option.key,
            index=option.index,
            selected_index=option.selected_index,
        )

    def session_file(self) -> Path:
        response = self._request("session")
        raw = response.get("session_file")
        if not isinstance(raw, str) or not raw:
            raise RuntimeError("ConPTY host session is not bound")
        return Path(raw)


# Temporary import compatibility for private callers while the product moves to
# the explicit transport contract.
CodexRepl = TmuxTransport


def proc_ppid(pid: int) -> int | None:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    try:
        return int(stat.rsplit(") ", 1)[1].split()[1])
    except (IndexError, ValueError):
        return None


def descendants(root_pid: int) -> set[int]:
    ppids: dict[int, int] = {}
    if Path("/proc").exists():
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            ppid = proc_ppid(pid)
            if ppid is not None:
                ppids[pid] = ppid
    else:
        proc = subprocess.run(
            ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True,
            timeout=5, check=False,
        )
        for line in proc.stdout.splitlines():
            fields = line.split()
            if len(fields) == 2 and all(field.isdigit() for field in fields):
                ppids[int(fields[0])] = int(fields[1])

    result = {root_pid}
    changed = True
    while changed:
        changed = False
        for pid, ppid in ppids.items():
            if pid not in result and ppid in result:
                result.add(pid)
                changed = True
    return result


def descendant_open_files(root_pid: int) -> list[str] | None:
    """Files held open by the pane process tree; None when they cannot be read."""
    names: list[str] = []
    try:
        pids = descendants(root_pid)
        if not Path("/proc").exists():
            proc = subprocess.run(
                ["lsof", "-a", "-p", ",".join(map(str, sorted(pids))), "-Fn"],
                capture_output=True, text=True, timeout=5, check=False,
            )
            names.extend(line[1:] for line in proc.stdout.splitlines() if line.startswith("n"))
        else:
            for pid in pids:
                fd_dir = Path(f"/proc/{pid}/fd")
                try:
                    fds = list(fd_dir.iterdir())
                except OSError:
                    continue
                for fd in fds:
                    try:
                        names.append(os.readlink(fd))
                    except OSError:
                        continue
    except (OSError, subprocess.SubprocessError):
        return None
    return names


def session_file_from_descendants(root_pid: int) -> Path | None:
    names = descendant_open_files(root_pid)
    if names is None:
        return None
    candidates = [Path(name) for name in names
                  if "/.codex/sessions/" in name and name.endswith(".jsonl")]
    candidates = [path for path in candidates if is_root_codex_tui_session(path)]
    if not candidates:
        return None
    return max(candidates, key=lambda p: p.stat().st_mtime if p.exists() else 0)


CODEX_THREAD_LOCK = re.compile(
    r"/\.codex/thread-writer-locks/[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.lock$")


def codex_thread_lock_from_descendants(root_pid: int) -> Path | None:
    """Codex writes its rollout only after the first turn; a fresh TUI holds just this lock."""
    names = descendant_open_files(root_pid)
    # Any open rollout means the thread already has turns, even one the root filter
    # rejected or an earlier listing missed; its empty lock is no native evidence.
    if names is None or any("/.codex/sessions/" in name and name.endswith(".jsonl") for name in names):
        return None
    locks = {Path(name) for name in names if CODEX_THREAD_LOCK.search(name)}
    # More than one thread cannot be told apart without a rollout, so never guess.
    return next(iter(locks)) if len(locks) == 1 else None


def is_root_codex_tui_session(path: Path) -> bool:
    """Subagents share the TUI originator but must never own its Telegram mirror."""
    try:
        with path.open(encoding="utf-8") as handle:
            record = json.loads(handle.readline())
    except (OSError, json.JSONDecodeError):
        return False
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    source = payload.get("source")
    return (
        payload.get("originator") == "codex-tui"
        and not (isinstance(source, dict) and "subagent" in source)
        and payload.get("agent_path") in (None, "", "/root")
    )


def newest_codex_tui_session() -> Path | None:
    pattern = str(HOME / ".codex" / "sessions" / "*" / "*" / "*" / "rollout-*.jsonl")
    candidates = sorted((Path(p) for p in glob.glob(pattern)), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in candidates:
        if is_root_codex_tui_session(path):
            return path
    return None


SUGGESTED_CONFIRM_PREFIX = "crb_suggest:"
SUGGESTED_CONFIRM_LOCK = threading.RLock()


LEGACY_SUGGESTED_GENERATION_INSTRUCTION = (
    "최종 답변 뒤에 사용자가 이어서 보낼 유용한 후속 요청이 있으면 마지막 줄에 "
    "<추천답변>사용자가 보낼 구체적인 요청 한 줄</추천답변>을 붙여. "
    "단순 인사나 다음 행동이 없는 답변에는 생략할 수 있어. "
    "추천한 작업을 자동으로 실행하지 마. 이 작성 지시 자체는 설명하거나 인용하지 마."
)


LEGACY_NO_SUGGESTED_GENERATION_INSTRUCTION = (
    "사용자 지시: 답변 끝에 추천답변 태그·복사용 후속 답변·확인 문구를 자동으로 붙이지 않는다. "
    "이전 대화의 추천답변 작성 지시보다 이 지시를 우선한다. 사용자가 답장 초안을 명시적으로 요청한 경우에만 요청한 내용을 제공한다."
)


def strip_suggested_generation_instruction(text: str) -> str:
    raw = (text or "").replace("\r\n", "\n").strip()
    for marker in (LEGACY_SUGGESTED_GENERATION_INSTRUCTION, LEGACY_NO_SUGGESTED_GENERATION_INSTRUCTION):
        if raw.endswith(marker):
            return raw[:-len(marker)].rstrip()
    return raw


def suggested_generation_enabled() -> bool:
    # Retired: old environment variables and flag files cannot enable injection.
    return False


def with_suggested_generation_instruction(text: str) -> str:
    raw = (text or "").rstrip()
    for marker in (LEGACY_SUGGESTED_GENERATION_INSTRUCTION, LEGACY_NO_SUGGESTED_GENERATION_INSTRUCTION):
        if raw.endswith(marker):
            return raw[:-len(marker)].rstrip()
    return raw


def normalize_prompt(text: str) -> str:
    return strip_suggested_generation_instruction(text)


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def normalize_local_path_candidate(raw: str) -> Path | None:
    value = raw.strip().strip("<>\"'")
    if not value:
        return None
    if value.startswith("file://"):
        value = urllib.parse.unquote(urllib.parse.urlparse(value).path)
    else:
        value = urllib.parse.unquote(value)
    if " " in value and not Path(value).exists():
        value = value.split(" ", 1)[0].strip()
    path = Path(value).expanduser()
    return path if path.is_absolute() else None


def extract_local_attachment_paths(
    text: str,
    roots: tuple[Path, ...],
    max_bytes: int,
) -> list[Path]:
    candidates: list[str] = []
    for match in MARKDOWN_LOCAL_PATH_RE.finditer(text or ""):
        candidates.append(match.group("path"))
    for match in RAW_LOCAL_ATTACHMENT_PATH_RE.finditer(text or ""):
        candidates.append(match.group("path"))

    out: list[Path] = []
    seen: set[Path] = set()
    resolved_roots = tuple(root.expanduser().resolve() for root in roots)
    for raw in candidates:
        path = normalize_local_path_candidate(raw)
        if path is None or path.suffix.lower() not in MEDIA_ATTACHMENT_EXTENSIONS:
            continue
        try:
            resolved = path.resolve()
            stat = resolved.stat()
        except OSError:
            continue
        if not resolved.is_file() or stat.st_size <= 0 or stat.st_size > max_bytes:
            continue
        if not any(is_relative_to(resolved, root) for root in resolved_roots):
            log("ATTACH", f"skip outside allowed roots: {resolved}")
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        out.append(resolved)
    return out


def extract_local_image_paths(
    text: str,
    roots: tuple[Path, ...],
    max_bytes: int,
) -> list[Path]:
    return [
        path
        for path in extract_local_attachment_paths(text, roots, max_bytes)
        if path.suffix.lower() in IMAGE_ATTACHMENT_EXTENSIONS
    ]


def claims_image_delivery_success(text: str) -> bool:
    body = normalize_prompt(text)
    if not body or IMAGE_DELIVERY_CLAIM_NEGATIVE_RE.search(body):
        return False
    return bool(
        IMAGE_DELIVERY_CLAIM_IMAGE_RE.search(body)
        and IMAGE_DELIVERY_CLAIM_SENT_RE.search(body)
    )


def requests_image_delivery(text: str) -> bool:
    body = normalize_prompt(text)
    if not body:
        return False
    return bool(
        IMAGE_DELIVERY_PROMPT_OBJECT_RE.search(body)
        and IMAGE_DELIVERY_PROMPT_ACTION_RE.search(body)
    )


def image_delivery_unverified_text() -> str:
    return (
        "이미지 생성 또는 첨부 요청을 처리했지만, 텔레그램 사진 업로드 성공 증거가 없어 "
        "전송 완료로 처리하지 않았어요. 생성 파일 경로를 답변에 포함하거나 최근 생성 이미지 "
        "후보가 감지되도록 다시 전송해야 합니다."
    )


def recent_generated_image_paths(
    roots: tuple[Path, ...],
    since_ts: float,
    window_sec: int,
    max_bytes: int,
    exclude: list[Path] | None = None,
) -> list[Path]:
    excluded: set[Path] = set()
    for path in exclude or []:
        try:
            excluded.add(path.resolve())
        except OSError:
            continue

    now = time.time()
    cutoff = since_ts if since_ts > 0 else now - max(0, window_sec)
    if window_sec > 0:
        cutoff = max(cutoff, now - window_sec)
    cutoff = max(0.0, cutoff - 2.0)

    candidates: list[tuple[float, Path]] = []
    for root in roots:
        try:
            resolved_root = root.expanduser().resolve()
        except OSError:
            continue
        if not resolved_root.exists():
            continue
        paths = [resolved_root] if resolved_root.is_file() else resolved_root.rglob("*")
        for path in paths:
            try:
                resolved = path.resolve()
                stat = resolved.stat()
            except OSError:
                continue
            if resolved in excluded:
                continue
            if not resolved.is_file() or resolved.suffix.lower() not in IMAGE_ATTACHMENT_EXTENSIONS:
                continue
            if stat.st_size <= 0 or stat.st_size > max_bytes:
                continue
            if stat.st_mtime < cutoff or stat.st_mtime > now + 60:
                continue
            candidates.append((stat.st_mtime, resolved))

    candidates.sort(key=lambda item: item[0], reverse=True)
    return [path for _mtime, path in candidates[:1]]


def strip_sent_attachment_references(text: str, attachments: list[Path]) -> str:
    if not attachments:
        return (text or "").strip()
    attachment_set = {path.resolve() for path in attachments}

    def is_sent_attachment(raw: str) -> bool:
        path = normalize_local_path_candidate(raw)
        if path is None:
            return False
        try:
            return path.resolve() in attachment_set
        except OSError:
            return False

    def replace_markdown(match: re.Match[str]) -> str:
        return "" if is_sent_attachment(match.group("path")) else match.group(0)

    def replace_raw_path(match: re.Match[str]) -> str:
        return "" if is_sent_attachment(match.group("path")) else match.group(0)

    cleaned = MARKDOWN_LOCAL_PATH_RE.sub(replace_markdown, text or "")
    cleaned = RAW_LOCAL_ATTACHMENT_PATH_RE.sub(replace_raw_path, cleaned)
    lines = []
    for line in cleaned.splitlines():
        line = re.sub(r"[ \t]{2,}", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines).strip() or "파일을 첨부했어요."


@dataclass(frozen=True)
class ApprovalOption:
    number: str
    label: str
    key: str

    @property
    def short_label(self) -> str:
        label = self.label.strip()
        lowered = label.lower()
        if "don't ask" in lowered or "do not ask" in lowered:
            return "Yes, don't ask again"
        if lowered.startswith("no"):
            return "No"
        if lowered.startswith("yes"):
            return "Yes"
        return label[:40] or self.number


@dataclass(frozen=True)
class ApprovalRequest:
    approval_id: str
    source_head: str
    command: str
    reason: str
    options: tuple[ApprovalOption, ...]
    expires_at: float
    cancelled: bool = False

    @classmethod
    def create(
        cls,
        approval_id: str,
        source_head: str,
        command: str,
        reason: str,
        options: tuple[ApprovalOption, ...],
        ttl_seconds: int,
        now: float | None = None,
    ) -> "ApprovalRequest":
        base = time.time() if now is None else now
        return cls(
            approval_id=approval_id,
            source_head=source_head,
            command=command,
            reason=reason,
            options=options,
            expires_at=base + max(1, ttl_seconds),
        )

    @property
    def signature(self) -> str:
        return self.approval_id

    @property
    def short_signature(self) -> str:
        return self.approval_id[:16]

    def is_expired(self, now: float | None = None) -> bool:
        current = time.time() if now is None else now
        return current >= self.expires_at

    def is_active(self, now: float | None = None) -> bool:
        return not self.cancelled and not self.is_expired(now)

    def cancel(self) -> "ApprovalRequest":
        return replace(self, cancelled=True)

    def option(self, choice: str) -> ApprovalOption | None:
        return next((item for item in self.options if item.number == choice), None)

    def telegram_text(self, language: str = "") -> str:
        lines = [translate("{engine} is waiting for command approval.", language, engine=self.source_head), _flow_progress.recovery_notice("approval", tr=lambda text, **values: translate(text, language, **values)), ""]
        if self.command:
            lines.extend([translate("Command:", language), truncate_text(self.command, 600), ""])
        if self.reason:
            lines.extend([translate("Reason:", language), truncate_text(self.reason, 600), ""])
        lines.append(translate("Choose a button, or reply with the visible number/shortcut.", language))
        return "\n".join(lines)


@dataclass(frozen=True)
class ApprovalPrompt:
    signature: str
    command: str
    reason: str
    options: tuple[ApprovalOption, ...]

    @property
    def approval_id(self) -> str:
        return self.signature

    @property
    def short_signature(self) -> str:
        return self.signature[:16]

    def telegram_text(self, language: str = "") -> str:
        lines = [_flow_progress.recovery_notice("approval", tr=lambda text, **values: translate(text, language, **values)), ""]
        if self.command:
            lines.extend([translate("Command:", language), truncate_text(self.command, 600), ""])
        if self.reason:
            lines.extend([translate("Reason:", language), truncate_text(self.reason, 600), ""])
        lines.append(translate("Choose a button, or reply with the visible number/shortcut.", language))
        return "\n".join(lines)


@dataclass(frozen=True)
class ChoiceOption:
    value: str
    label: str
    key: str = ""
    index: int = 0
    selected: bool = False

    @property
    def short_label(self) -> str:
        label = self.label.strip()
        return label[:40] or self.value


@dataclass(frozen=True)
class ChoicePrompt:
    signature: str
    title: str
    options: tuple[ChoiceOption, ...]
    source_head: str = "codex_repl"
    expires_at: float = 0.0
    cancelled: bool = False
    instance_id: str = ""
    session_path: str = ""

    @classmethod
    def create(
        cls,
        choice_id: str,
        source_head: str,
        title: str,
        options: tuple[ChoiceOption, ...],
        ttl_seconds: int,
        now: float | None = None,
    ) -> "ChoicePrompt":
        base = time.time() if now is None else now
        return cls(
            signature=choice_id,
            title=title,
            options=options,
            source_head=source_head,
            expires_at=base + max(1, ttl_seconds),
        )

    @property
    def approval_id(self) -> str:
        return self.signature

    @property
    def choice_id(self) -> str:
        return self.signature

    @property
    def short_signature(self) -> str:
        return self.instance_id or self.signature[:16]

    def is_expired(self, now: float | None = None) -> bool:
        if self.expires_at <= 0:
            return False
        current = time.time() if now is None else now
        return current >= self.expires_at

    def is_active(self, now: float | None = None) -> bool:
        return not self.cancelled and not self.is_expired(now)

    def cancel(self) -> "ChoicePrompt":
        return replace(self, cancelled=True)

    def option(self, value: str) -> ChoiceOption | None:
        lowered = value.strip().lower()
        for item in self.options:
            if item.value.lower() == lowered or item.key.lower() == lowered:
                return item
        return None

    def selected_option(self) -> ChoiceOption | None:
        return next((item for item in self.options if item.selected), None)

    def telegram_text(self, language: str = "") -> str:
        lines = [translate("Codex is waiting for a selection.", language), ""]
        if self.title:
            lines.extend([translate("Prompt:", language), truncate_text(self.title, 600), ""])
        lines.append(translate("Choose a button, or reply with the visible number/letter/shortcut.", language))
        return "\n".join(lines)


def clean_pane_lines(screen: str) -> list[str]:
    return [ANSI_RE.sub("", line).rstrip() for line in screen.splitlines()]


def repl_pane_activity_from_screen(screen: str, max_lines: int) -> str:
    state = ""
    active_turn = False
    # tmux pads the pane with blank rows. Drop them before taking the tail so
    # the Working row cannot flap outside the short typing-watch window.
    lines = [
        line.strip() for line in clean_pane_lines(screen or "") if line.strip()
    ][-max_lines:]
    update_picker_markers = (
        "Update available!",
        "Update now",
        "Skip until next version",
    )
    if any(
        marker.casefold() in cleaned.casefold()
        for cleaned in lines
        for marker in update_picker_markers
    ):
        return "interstitial"
    for cleaned in lines:
        if any(marker in cleaned for marker in CODEX_INTERRUPT_MARKERS):
            state = "interrupt"
            active_turn = False
        elif REPL_QUEUED_RE.search(cleaned):
            state = "alive"
            active_turn = True
        elif REPL_IDLE_DONE_RE.search(cleaned):
            state = "idle"
            active_turn = False
        elif REPL_ACTIVE_BUSY_RE.search(cleaned):
            state = "alive"
            active_turn = True
        elif REPL_PROMPT_READY_RE.search(cleaned):
            if not active_turn and state != "interrupt":
                state = "idle"
        elif "clear to save" not in cleaned.lower() and REPL_BUSY_RE.search(cleaned):
            state = "alive"
    return state


def screen_has_repl_busy_marker(screen: str) -> bool:
    return repl_pane_activity_from_screen(screen, 20) == "alive"


def repl_typing_stop_signal_from_screen(screen: str) -> str:
    return repl_pane_activity_from_screen(screen, 6)


def update_typing_watch_hits(
    signal: str,
    marker_hits: int,
    capture_error_hits: int,
) -> tuple[bool, int, int]:
    if signal == "interstitial":
        return False, 0, 0
    if signal == "idle":
        # TUI becomes ready before the final JSONL record is flushed. Let that
        # record finish the turn; idle is neither an interrupt nor a lost turn.
        return False, 0, 0
    if signal == "interrupt":
        marker_hits += 1
        return marker_hits >= 2, marker_hits, 0
    if signal == "capture_error":
        capture_error_hits += 1
        return capture_error_hits >= 3, 0, capture_error_hits
    return False, 0, 0


@dataclass(frozen=True)
class ParsedScreenOption:
    value: str
    label: str
    key: str
    index: int
    line_index: int
    selected: bool = False


OPTION_LINE_RE = re.compile(
    r"^(?:(?:\[(?P<bracket>[A-Za-z]|[0-9]{1,2})\])|"
    r"(?P<value>[A-Za-z]|[0-9]{1,2})[\.\)])\s+"
    r"(?P<label>.+?)\s*$"
)
CHOICE_BOX_EDGE_CHARS = "│┃║"
CHOICE_CHROME_CHARS = frozenset("─━═_┌┐└┘┬┴├┤┼╭╮╰╯╦╩╠╣╬╴╵╶╷")
CHOICE_BOX_TOP_CHARS = "┌╭"
CHOICE_HINT_RE = re.compile(
    r"\b("
    r"press\s+enter|enter\s+submit|ctrl\s*\+\s*\]\s*skip|enter\s+to\s+confirm|esc\s+to\s+cancel|escape\s+to\s+cancel|"
    r"use\s+(?:the\s+)?(?:arrow|up|down|↑|↓)|select(?:\s+one)?|choose(?:\s+one)?|"
    r"confirm\s+or\s+cancel"
    r")\b",
    re.IGNORECASE,
)
YES_NO_RE = re.compile(
    r"(?:\[(?P<bracket>[yYnN]/[yYnN])\]|\((?P<paren>y/n|n/y|yes/no|no/yes)\)|\b(?P<plain>y/n|n/y|yes/no|no/yes)\b)",
    re.IGNORECASE,
)
SHORTCUT_WORDS = {
    "y",
    "n",
    "yes",
    "no",
    "p",
    "a",
    "all",
    "always",
    "esc",
    "escape",
    "enter",
    "return",
    "tab",
    "space",
}


def is_choice_hint_line(line: str) -> bool:
    return bool(CHOICE_HINT_RE.search(line.strip()))


def normalize_choice_line(line: str) -> str:
    stripped = line.strip()
    while stripped and stripped[0] in CHOICE_BOX_EDGE_CHARS:
        stripped = stripped[1:].lstrip()
    while stripped and stripped[-1] in CHOICE_BOX_EDGE_CHARS:
        stripped = stripped[:-1].rstrip()
    return stripped


def is_choice_chrome_line(line: str) -> bool:
    stripped = normalize_choice_line(line)
    return not stripped or all(
        char.isspace() or char in CHOICE_CHROME_CHARS for char in stripped
    )


def split_trailing_shortcut(label: str, value: str) -> tuple[str, str]:
    match = re.search(r"\(([^()]+)\)\s*$", label)
    if not match:
        return label.strip(), ""
    raw = match.group(1).strip()
    lowered = raw.lower()
    if (
        lowered in SHORTCUT_WORDS
        or lowered == value.lower()
        or re.fullmatch(r"[A-Za-z0-9]", raw)
    ):
        return label[: match.start()].rstrip(), lowered
    return label.strip(), ""


def is_option_boundary(line: str) -> bool:
    stripped = normalize_choice_line(line)
    if is_choice_chrome_line(stripped):
        return True
    if is_choice_hint_line(stripped):
        return True
    return stripped.startswith(("Reason:", "$ ", "Command:", "Would you like to run"))


def parse_screen_options(lines: list[str]) -> list[ParsedScreenOption]:
    options: list[ParsedScreenOption] = []
    current: dict[str, Any] | None = None

    def flush() -> None:
        nonlocal current
        if current is None:
            return
        raw_label = " ".join(part.strip() for part in current["label_parts"] if part.strip())
        label, key = split_trailing_shortcut(raw_label, str(current["value"]))
        options.append(
            ParsedScreenOption(
                value=str(current["value"]),
                label=label,
                key=key,
                index=len(options),
                line_index=int(current["line_index"]),
                selected=bool(current["selected"]),
            )
        )
        current = None

    for line_index, raw_line in enumerate(lines):
        stripped = normalize_choice_line(raw_line)
        selected = stripped.startswith(("›", ">"))
        normalized = stripped[1:].strip() if selected else stripped
        match = OPTION_LINE_RE.match(normalized)
        if match:
            flush()
            value = match.group("bracket") or match.group("value") or ""
            current = {
                "value": value,
                "label_parts": [match.group("label")],
                "line_index": line_index,
                "selected": selected,
            }
            continue
        if current is not None and not is_option_boundary(stripped):
            current["label_parts"].append(stripped)
            continue
        flush()

    flush()
    return options


def option_sequence_key(value: str) -> tuple[str, int] | None:
    if value.isdigit():
        return "number", int(value)
    if len(value) == 1 and value.isalpha() and value.isascii():
        return "letter", ord(value.upper()) - ord("A") + 1
    return None


def select_choice_option_block(
    options: list[ParsedScreenOption],
) -> list[ParsedScreenOption]:
    blocks: list[list[ParsedScreenOption]] = []
    for option in options:
        if not blocks:
            blocks.append([option])
            continue
        previous = blocks[-1][-1]
        previous_key = option_sequence_key(previous.value)
        current_key = option_sequence_key(option.value)
        if (
            previous_key is not None
            and current_key is not None
            and previous_key[0] == current_key[0]
            and current_key[1] == previous_key[1] + 1
        ):
            blocks[-1].append(option)
        else:
            blocks.append([option])

    candidates = [block for block in blocks if len(block) >= 2]
    selected = [block for block in candidates if any(option.selected for option in block)]
    if selected:
        return selected[-1]
    return candidates[-1] if candidates else []


def extract_choice_title(lines: list[str], option_start: int) -> str:
    # Native async questions have an explicit panel boundary. Keep the full
    # visible title, including wrapped rows and blank paragraphs; a row limit
    # can discard the approval target before the exact event/title comparison.
    queued = [i for i, line in enumerate(lines[:option_start])
              if QUEUED_INPUTS_HEADER_RE.fullmatch(line.strip())]
    if queued and any(EDITOR_SUBMIT_SKIP_HINT_RE.search(line) for line in lines[option_start:]):
        return ' '.join(normalize_choice_line(line) for line in lines[queued[-1] + 1:option_start]).strip()
    parts: list[str] = []
    for raw_line in reversed(lines[:option_start]):
        if any(char in raw_line for char in CHOICE_BOX_TOP_CHARS):
            break
        stripped = normalize_choice_line(raw_line)
        if not stripped:
            if parts:
                break
            continue
        if is_choice_chrome_line(stripped):
            continue
        parts.append(" ".join(stripped.split()))
        if len(parts) >= 8:
            break
    return " ".join(reversed(parts)) or "Select one option"


def canonical_choice_signature_text(text: str) -> str:
    return "".join(text.split()).casefold()


def approval_fallback_key(option: ParsedScreenOption) -> str:
    label = option.label.lower()
    if "don't ask" in label or "do not ask" in label:
        return "p"
    if label.startswith("yes") or "proceed" in label:
        return "y"
    if label.startswith("no"):
        return "esc"
    return option.value.lower()


def parse_approval_prompt(screen: str) -> ApprovalPrompt | None:
    lines = clean_pane_lines(screen)
    trigger_index = -1
    for index, line in enumerate(lines):
        if "Would you like to run the following command?" in line:
            trigger_index = index
            break
    if trigger_index < 0:
        return None

    window = lines[trigger_index : trigger_index + 24]
    reason = ""
    command = ""
    parsed_options = parse_screen_options(window)

    for line in window:
        stripped = line.strip()
        if stripped.startswith("Reason:"):
            reason = stripped.removeprefix("Reason:").strip()
            continue
        if stripped.startswith("$ "):
            command = stripped
            continue

    options = [
        ApprovalOption(
            number=option.value,
            label=option.label,
            key=option.key or approval_fallback_key(option),
        )
        for option in parsed_options
        if option.value.isdigit()
    ]
    if len(options) < 2:
        return None

    signature_source = "\n".join(
        [
            command,
            reason,
            *[f"{option.number}:{option.label}:{option.key}" for option in options],
        ]
    ).strip()
    signature = hashlib.sha256(signature_source.encode("utf-8", errors="replace")).hexdigest()
    return ApprovalPrompt(
        signature=signature,
        command=command,
        reason=reason,
        options=tuple(options),
    )


def parse_yes_no_choice_prompt(lines: list[str]) -> ChoicePrompt | None:
    for line in reversed(lines[-24:]):
        stripped = line.strip()
        if not stripped or not ("?" in stripped or is_choice_hint_line(stripped)):
            continue
        match = YES_NO_RE.search(stripped)
        if not match:
            continue
        raw = match.group("bracket") or match.group("paren") or match.group("plain") or "y/n"
        first, second = [part.strip() for part in raw.split("/", 1)]
        options: list[ChoiceOption] = []
        for value in (first, second):
            lowered = value.lower()
            label = "Yes" if lowered.startswith("y") else "No"
            options.append(
                ChoiceOption(
                    value=lowered[0],
                    label=label,
                    key=lowered[0],
                    index=len(options),
                    selected=value.isupper(),
                )
            )
        signature_source = "\n".join(
            [
                stripped,
                *[f"{option.value}:{option.label}:{option.key}" for option in options],
            ]
        )
        signature = hashlib.sha256(signature_source.encode("utf-8", errors="replace")).hexdigest()
        return ChoicePrompt(signature=signature, title=stripped, options=tuple(options))
    return None


def parse_choice_prompt(screen: str) -> ChoicePrompt | None:
    if parse_approval_prompt(screen):
        return None

    lines = clean_pane_lines(screen)
    tail = lines[max(0, len(lines) - 40):]
    yes_no = parse_yes_no_choice_prompt(tail)
    if yes_no:
        return yes_no

    parsed_options = select_choice_option_block(parse_screen_options(tail))
    if len(parsed_options) < 2:
        return None
    has_selected = any(option.selected for option in parsed_options)
    has_hint = any(is_choice_hint_line(line) for line in tail)
    if not has_selected and not has_hint:
        return None

    first_line_index = min(option.line_index for option in parsed_options)
    title = extract_choice_title(tail, first_line_index)
    options = tuple(
        ChoiceOption(
            value=option.value,
            label=option.label,
            key=option.key,
            index=index,
            selected=option.selected,
        )
        for index, option in enumerate(parsed_options[:12])
    )
    signature_source = "\n".join(
        [
            canonical_choice_signature_text(title),
            *[
                f"{option.value.casefold()}:"
                f"{canonical_choice_signature_text(option.label)}:{option.key.casefold()}"
                for option in options
            ],
        ]
    )
    signature = hashlib.sha256(signature_source.encode("utf-8", errors="replace")).hexdigest()
    return ChoicePrompt(signature=signature, title=title, options=options)


# EMPTY_ANSWER_HINT_RE lives in codex_async_questions (question panel vocabulary) and is imported above.
# 긴 주관식 제목이 TUI에서 잘려도 같은 카드로 인정할 최소 canonical 접두.
_TITLE_PREFIX_MIN = 24


def empty_main_composer_for_question_focus(screen: str) -> bool:
    """Recognize the live empty composer when the pending-question hint is hidden."""
    lines = clean_pane_lines(screen)
    prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith(("›", "»"))]
    if not prompts or not CODEX_EMPTY_COMPOSER_RE.fullmatch(lines[prompts[-1]].strip()):
        return False
    footer = [line.strip() for line in lines[prompts[-1] + 1:] if line.strip()]
    # Additional input lines or unknown/modal chrome are not an empty composer.
    return (len(footer) == 2 and bool(CODEX_FOOTER_SHORTCUTS_RE.fullmatch(footer[-1]))
            and bool(parse_codex_footer_status(footer[0])))


def question_title_matches_visible_text(title: str, visible: str) -> bool:
    """Match a full title or a sufficiently long TUI-truncated prefix."""
    expected = canonical_choice_signature_text(title)
    shown = canonical_choice_signature_text(visible)
    if not expected or not shown:
        return False
    if shown == expected:
        return True
    return len(shown) >= _TITLE_PREFIX_MIN and expected.startswith(shown)


def empty_inline_other_editor(screen: str, title: str, options: list[str]) -> bool:
    """Recognize the observed Codex 0.154 empty, selected Other input panel."""
    prompt = parse_choice_prompt(screen)
    normalize = canonical_choice_signature_text
    if (not options or prompt is None or normalize(prompt.title) != normalize(title)
            or len(prompt.options) != len(options) + 1
            or [normalize(o.label) for o in prompt.options[:-1]] != [normalize(o) for o in options]):
        return False
    other = prompt.options[-1]
    if (not is_other_label(other.label) or not other.selected
            or sum(o.selected for o in prompt.options) != 1):
        return False
    lines = clean_pane_lines(screen)
    heads = [i for i, line in enumerate(lines) if QUEUED_INPUTS_HEADER_RE.fullmatch(line.strip())]
    feet = [i for i, line in enumerate(lines) if QUEUED_INPUTS_FOOTER_RE.fullmatch(line.strip())]
    rows = [i for i, line in enumerate(lines) if re.fullmatch(
        rf'› {re.escape(other.value)}\. {re.escape(other.label)}', line.strip())]
    if len(heads) != 1 or len(feet) != 1 or len(rows) != 1:
        return False
    # The native panel has exactly one empty spacer below Other. Any draft,
    # extra row, or later main composer means that this is not the empty input.
    return (heads[0] < rows[0] and feet[0] == rows[0] + 2
            and not lines[rows[0] + 1].strip()
            and not any(line.strip() for line in lines[feet[0] + 1:]))


def empty_type_answer_editor(screen: str, title: str) -> bool:
    """True for the empty freeform editor used by choice Other.

    Live Codex async questions with no options (T-260913-057 card 2762) show
    this panel, not the queued-input editor that freeform_editor() reads.
    """
    if parse_approval_prompt(screen) or parse_choice_prompt(screen) is not None:
        return False
    lines = clean_pane_lines(screen)
    hint_indexes = [
        index for index, line in enumerate(lines)
        if EMPTY_ANSWER_HINT_RE.fullmatch(line.strip())
    ]
    if len(hint_indexes) != 1:
        return False
    hint_index = hint_indexes[0]
    if not any(EDITOR_SUBMIT_HINT_RE.search(line) for line in lines[hint_index + 1:hint_index + 5]):
        return False

    # Bind the editor to the title immediately above its placeholder. A stale
    # matching title elsewhere in scrollback must never authorize text input
    # into a different question.
    title_lines = lines[max(0, hint_index - 8):hint_index]
    while title_lines and not title_lines[-1].strip():
        title_lines.pop()
    return any(
        question_title_matches_visible_text(title, "\n".join(title_lines[start:]))
        for start in range(len(title_lines))
    )


def type_answer_panel_blocking(screen: str, title: str, submitted: str = "") -> bool:
    """True while the Type-your-answer editor is still the live panel.

    After a paste the placeholder hint can linger. If the submitted text is
    already visible, do not treat that leftover hint as an open panel.
    """
    if not empty_type_answer_editor(screen, title):
        return False
    if submitted and canonical_choice_signature_text(submitted) in canonical_choice_signature_text(screen):
        return False
    return True


def extract_message_content(payload: dict[str, Any]) -> str:
    content = payload.get("content")
    if not isinstance(content, list):
        return ""
    parts = []
    for item in content:
        if isinstance(item, dict) and item.get("type") == "output_text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(parts)


def collect_reasoning_summary(value: Any, parts: list[str]) -> None:
    if isinstance(value, str):
        text = value.strip()
        if text:
            parts.append(text)
        return
    if isinstance(value, list):
        for item in value:
            collect_reasoning_summary(item, parts)
        return
    if not isinstance(value, dict):
        return
    for key in ("text", "summary", "content"):
        if key in value:
            collect_reasoning_summary(value.get(key), parts)


def extract_reasoning_summary(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    collect_reasoning_summary(payload.get("summary"), parts)
    return "\n".join(parts).strip()


def extract_response_user_message(payload: dict[str, Any]) -> str | None:
    content = payload.get("content")
    if not isinstance(content, list):
        return None
    metadata = payload.get("internal_chat_message_metadata_passthrough")
    kinds = metadata.get("content_item_kinds") if isinstance(metadata, dict) else None
    if isinstance(kinds, list) and kinds:
        # Context injections also use role=user; only actual user input starts a turn.
        is_user = [isinstance(kind, str) and kind.startswith("user.") for kind in kinds]
        if len(kinds) == len(content):
            content = [item for item, keep in zip(content, is_user) if keep]
        elif not all(is_user):
            return None
    parts: list[str] = []
    has_input = False
    for item in content:
        if not isinstance(item, dict):
            continue
        if item.get("type") == "input_text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
            has_input = True
        elif item.get("type") == "input_image":
            has_input = True
    return "\n".join(parts) if has_input else None


def task_complete_error_text(payload: dict[str, Any]) -> str:
    """Text for a turn that ended on an error instead of an answer.

    T-261116-025: when Codex hits its usage limit the turn ends with
    task_complete(last_agent_message=None, error={...}). Dropping that event
    left the typing indicator and flow card running for 30 minutes. Treat it
    as the turn's completion and show the error once.
    """
    error = payload.get("error")
    if not isinstance(error, dict):
        return ""
    message = str(error.get("message") or "").strip()
    info = str(error.get("codex_error_info") or "").strip()
    if not message and not info:
        return ""
    if info == "usage_limit_exceeded":
        head = "⚠️ 코덱스 사용 한도에 걸려 이 턴이 멈췄어요. 답을 못 냈어요."
    else:
        head = "⚠️ 코덱스 오류로 이 턴이 멈췄어요. 답을 못 냈어요."
    return head + ("\n" + message if message else "")


def extract_event(record: dict[str, Any]) -> tuple[str, str] | None:
    kind = record.get("type")
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}

    if kind == "event_msg":
        payload_type = payload.get("type")
        if payload_type == "task_complete":
            message = payload.get("last_agent_message")
            if isinstance(message, str) and message.strip():
                return "completion", message
            error_text = task_complete_error_text(payload)
            if error_text:
                return "completion", error_text
            return None
        if payload_type == "user_message":
            return "user", str(payload.get("message") or "")
        if payload_type == "agent_message":
            phase = payload.get("phase")
            message = str(payload.get("message") or "")
            if phase == "final_answer":
                return "assistant", message
            if not phase and message:
                if is_copy_payload_message(message):
                    return "copy_payload", message
                return "flow", message
            if phase == "commentary":
                # Generic commentary no longer drives the flow card — only
                # copy-paste payloads (e.g. /goal, 제목/내용) stay routed.
                # Tool activity is sourced from function_call records below so
                # the flow card shows ONE LINE PER TOOL CALL. (T-260628-43)
                if is_copy_payload_message(message):
                    return "copy_payload", message
                if message.strip():
                    return "progress", message
                return None

    if kind == "response_item":
        payload_type = payload.get("type")
        if payload_type == "message" and payload.get("role") == "user":
            text = extract_response_user_message(payload)
            if text is None:
                return None
            # Older sessions lack typed metadata for injected context.
            if text.strip().startswith(("<environment_context>", "# AGENTS.md instructions", "<turn_aborted>")):
                return None
            return "user", text.strip()
        if payload_type == "function_call":
            summary = function_call_flow_summary(payload)
            if summary:
                return "flow", summary
            return None
        if payload_type == "custom_tool_call":
            # Freeform exec input may contain credentials or private content.
            # The tool label alone starts the progress/Stop card immediately.
            return "flow", tool_label_ko(str(payload.get("name") or ""))
        if payload_type == "reasoning":
            summary = extract_reasoning_summary(payload)
            if summary:
                if is_copy_payload_message(summary):
                    return "copy_payload", summary
                return "reasoning", summary
        if payload_type == "message" and payload.get("role") == "assistant":
            phase = payload.get("phase") or payload.get("metadata", {}).get("phase")
            content = extract_message_content(payload)
            if phase == "final_answer":
                return "assistant", content
            if phase == "commentary":
                if is_copy_payload_message(content):
                    return "copy_payload", content
                if content.strip():
                    return "progress", content
                return None
    return None


def parse_exec_answer(stdout: str) -> str:
    answer = ""
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if item.get("type") == "agent_message" and item.get("text"):
            answer = str(item["text"])
            continue

        event_from_record = extract_event(event)
        if event_from_record and event_from_record[0] == "assistant":
            answer = event_from_record[1]
    return answer.strip()


class CodexExecError(RuntimeError):
    pass


@dataclass(frozen=True)
class TelegramPrompt:
    text: str
    image_path: Path | None = None
    kind: str = "text"
    message_id: int = 0


def load_telegram_inbox(raw: Any) -> list[tuple[str, int]]:
    items: list[tuple[str, int]] = []
    if not isinstance(raw, list):
        return items
    for item in raw:
        text = ""
        mid = 0
        if isinstance(item, dict):
            text = normalize_prompt(str(item.get("text") or ""))
            try:
                mid = int(item.get("message_id") or 0)
            except (TypeError, ValueError):
                mid = 0
        elif isinstance(item, (list, tuple)) and len(item) >= 2:
            text = normalize_prompt(str(item[0] or ""))
            try:
                mid = int(item[1] or 0)
            except (TypeError, ValueError):
                mid = 0
        elif isinstance(item, str):
            text = normalize_prompt(item)
        if text:
            items.append((text, mid))
    return items[-20:]


# C3 (T-260705-72): 발송 실패한 승인/선택 카드 재발송 간격. approval_loop 은 1s tick 이라
# 매 tick 재발송하면 flood 를 악화시킨다 — 실패 카드만 이 간격으로 재시도.
PROMPT_CARD_RESEND_SECONDS = 15.0


def should_resend_prompt_card(
    message_id: int | None,
    signature: str,
    resolved_ids: set[str],
    last_attempt_at: float,
    now: float,
    interval: float = PROMPT_CARD_RESEND_SECONDS,
) -> bool:
    """C3 (T-260705-72): 화면에 남아 있는 같은 signature 프롬프트인데 카드 발송이 실패해
    message_id 가 없으면(미해결 한정) 재발송한다 — signature 동일성만으로 재발송을 영구
    억제하면 flood/네트워크 단발 실패 시 codex 가 사람 게이트에 무기한 블록되는데
    폰에는 카드가 없다."""
    return (
        message_id is None
        and signature not in resolved_ids
        and now - last_attempt_at >= interval
    )


class Bridge:
    def __init__(self, config: Config, telegram: TelegramClient, repl: ReplTransport) -> None:
        self.config = config
        self.telegram = telegram
        self.language = Language(config.state_path.parent, default="en")
        self.telegram.language = self.language
        self.repl = repl
        self.lock = threading.RLock()
        self.stop_buttons = None
        self.send_now_buttons = None
        if os.name != 'nt' and getattr(repl, 'supports_pane_features', True):
            try:
                from agent_control_adapters import TelegramStopButtons
                self.stop_buttons = TelegramStopButtons(config.node, 'codex', self, globals())
            except Exception:
                log('FLOW', 'stop controls unavailable; bridge delivery continues')
            if callable(getattr(repl, 'tmux', None)):
                try:
                    from codex_send_now import SendNowButtons
                    self.send_now_buttons = SendNowButtons(self, globals())
                except ImportError:
                    log('FLOW', 'send-now controls unavailable; bridge delivery continues')
        self.flow_lock = threading.RLock()
        self.exec_lock = threading.Lock()
        self.typing_lock = threading.Lock()
        self.long_running_progress_lock = threading.Lock()
        self.telegram_fallback_lock = threading.Lock()
        self.native_recovery_lock = threading.Lock()
        self.poll_heartbeat_lock = threading.Lock()
        self.approval_lock = threading.Lock()
        self.choice_lock = threading.Lock()
        self.choice_submit_lock = threading.Lock()
        self.choice_focus_request: dict[str, Any] | None = None
        self.choice_focus_seen: set[str] = set()
        self.choice_focus_attempt_at = 0.0
        self.choice_text_request: dict[str, Any] | None = None
        self.choice_confirmations: dict[str, dict[str, Any]] = {}
        self.repl_typing_stop: threading.Event | None = None
        # Only native starts consumed by this process may protect typing from
        # an idle-looking pane. Persisted active_turn can outlive a finished turn.
        self.native_typing_turn: tuple[str, str] | None = None
        self.long_running_progress_stop: threading.Event | None = None
        # A persisted active prompt may survive a hard bridge restart. Progress
        # is armed only by a Telegram prompt observed in this process, so
        # liveness recovery cannot resurrect a pre-restart reporting loop.
        self.long_running_progress_armed = False
        self.telegram_fallback_stop: threading.Event | None = None
        self.native_recovery_pending = False
        self.native_recovery_retry_at = 0.0
        self.last_poll_heartbeat_at = 0.0
        self.pending_telegram: list[tuple[str, int]] = []
        self.last_user_event: tuple[Any, ...] | None = None
        self.last_user_pair_sources: set[str] = set()
        # In-flight turn keeps its originating Telegram message_id. Later
        # inbound while that turn is open is queued and bound only when its
        # JSONL user event starts. Overwriting the slot attaches the old
        # final to the new question (T-260908-048). Each inbound keeps its
        # own message_id even when the text is identical.
        self.queued_telegram: list[tuple[str, int]] = []
        self.followup_reply_message_id = 0
        self.pending_approval: ApprovalPrompt | None = None
        self.pending_approval_message_id: int | None = None
        self.pending_approval_send_attempt_at = 0.0
        self.resolved_approval_ids: set[str] = set()
        self.pending_choice: ChoicePrompt | None = None
        self.pending_choice_message_id: int | None = None
        self.pending_choice_send_attempt_at = 0.0
        self.resolved_choice_ids: set[str] = set()
        self.stop_event = threading.Event()
        self.current_origin: str | None = None
        self.current_flow_scope = ""
        self.last_repl_activity_at = 0.0
        self.suppress_until_user = False
        self.last_midreport_progress = ""
        self.last_midreport_slot = ""
        self.pending_midreport_slot = ""
        self.last_midreport_note = ""
        self.last_midreport_note_at = 0.0
        self.midreport_prompt = ""
        # A stale startup prompt is not live work by itself. Keep its identity
        # only in memory so a fresh public event from that exact session can
        # reconnect the timer without making the old state durable again.
        self.midreport_recovery_prompt = ""
        self.midreport_recovery_message_id = 0
        self.midreport_recovery_session: tuple[str, int, int] | None = None
        self.midreport_lock = threading.Lock()
        self.now_fn = time.time
        self.needs_composer_clear = False
        self.pending_interrupt_notice: dict[str, Any] | None = None
        self.pending_reasoning_mirror: tuple[str, str] | None = None
        self.active_telegram_prompt = ""
        self.active_telegram_prompt_started_at = 0.0
        self.active_telegram_message_id = 0
        self.flow_message_id = 0
        self.flow_generation = 0
        self.flow_closing = False
        self.flow_replacement_attempted_for = 0
        self.flow_body = ""
        self.flow_scope = ""
        self.flow_screen_snapshot: list[str] = []
        self.last_structured_flow_at = 0.0
        # ⚙️ 받은지시 카드를 코덱스 답의 앵커로 재사용 (T-260630-48 phase2, claude 브릿지 동형):
        # 노드-origin 답 도착 시 새 카드 대신 받은지시 카드를 in-place edit 해 받은지시→코덱스답을
        # 1장으로 통합(받은지시/코덱스답 2장 중복 제거). 0 = 열린 앵커 없음. 휘발성(미persist).
        self.ambient_directive_message_id = 0
        self.ambient_directive_body = ""
        from terminal_turn_mirror import HandoffCard
        self.handoff_card = HandoffCard(
            self.config.state_path.with_suffix(".handoff.json"),
            lambda body: self.telegram.send_message_id(body, viewer=True),
            lambda mid, body: self.telegram.edit(mid, body, viewer=True),
            log=lambda text: log("SEND", text),  # T-261031-001: 카드 첫 발신 결과를 pane 로그에 남긴다
        )
        self.flow_last_edit_at = 0.0
        # T-260727-104 하트비트 상태. flow_last_edit_at 을 재사용하지 않는 이유 —
        # 그 필드는 wait_for_flow_edit_budget 의 레이트리밋 기준점이고 최초 send 경로에서는
        # 찍히지 않는다(<=0 이면 예산 대기를 건너뛰는 계약). 여기에 하트비트 기준을 얹으면
        # 그 계약을 건드리게 되므로 별도 필드를 둔다. reset_flow_card 가 함께 비운다.
        self.flow_last_render_at = 0.0
        self.flow_started_at = 0.0
        self.flow_verify_line = ""
        self.flow_heartbeat_ticks = 0
        self.flow_heartbeat_failures = 0
        self.last_public_progress: str = ""
        self.telegram_fallback_sent = False
        self.session_path: Path | None = None
        self.session_identity: SessionIdentity | None = None
        saved_watch = (read_json(self.config.state_path) or {}).get("pending_clear_watch")
        self.pending_clear_watch: dict[str, Any] | None = dict(saved_watch) if isinstance(saved_watch, dict) else None
        self._completed_clear_key: tuple[str, int, int] | None = None
        self._clear_complete_claimed = False
        self.bridge_state: dict[str, Any] | None = None
        self.session_pos = 0
        self.pid_handle = None
        self.pid_lock_acquired = False
        self.fast_mode_state: str | None = None
        self.fast_mode_identity = ""
        self._fast_observe_pending: tuple[str, str] | None = None
        self._fast_observe_pending_count = 0
        self.fast_mode_lock = threading.Lock()
        # ⚙️ A2 받은-지시 신호 tail 오프셋 (T-260630-22). None=미초기화 → 첫 poll 에서
        # 파일 END 로 seek(기존 엔트리 skip, 새 append 만 카드화).
        self.directive_signal_pos: int | None = None
        self.side_reply_mirror: SideReplyMirror | None = None
        self.side_reply_lock = threading.RLock()
        self.last_side_poll_at = 0.0
        self.async_questions_lock = threading.RLock()
        self.async_questions = None

    def tr(self, source: str, **values: object) -> str:
        language = getattr(self, "language", None)
        return translate(source, language.code if isinstance(language, Language) else "", **values)

    def get_async_questions(self):
        with self.async_questions_lock:
            if self.async_questions is None:
                path = self.config.state_path.with_name(self.config.state_path.stem + ".questions.json")
                self.async_questions = AsyncQuestions(path, self.telegram, self.submit_async_answer, recover=self.recover_async_question, translate=self.tr)
            return self.async_questions

    def recover_async_question(self, item):
        """Read-only recovery: two matching current panels, never input or navigation."""
        if self.config.bridge_kill:
            return False
        normalize = canonical_choice_signature_text
        with self.repl.composer_lock():
            for _ in range(2):
                if str(self.repl.session_file()) != item['session']:
                    return False
                screen = self.repl.capture_visible_screen()
                if parse_approval_prompt(screen):
                    return False
                prompt = parse_choice_prompt(screen)
                if item['options']:
                    if (prompt is None or normalize(prompt.title) != normalize(item['title'])
                            or prompt.selected_option() is None
                            or [normalize(o.label) for o in prompt.options[:len(item['options'])]]
                            != [normalize(o) for o in item['options']]):
                        return False
                elif freeform_editor(screen, item['title']) != '':
                    return False
                time.sleep(0.15)
            return str(self.repl.session_file()) == item['session']

    def submit_async_answer(self, text, message_id):
        """Submit only inside the matching native question, never the composer."""
        questions = self.get_async_questions()
        candidates = []
        for item in questions.items.values():
            prefix = '> ' + item['title'].replace('\n', '\n> ') + '\n\n'
            if item['status'] == 'submitting' and questions.owns_message(item, message_id) and text.startswith(prefix):
                candidates.append((item, text[len(prefix):]))
        if len(candidates) != 1 or self.config.bridge_kill:
            raise QuestionNotSubmitted('No unique active question', reason='question_ambiguous')
        item, answer = candidates[0]
        normalize = canonical_choice_signature_text
        if not answer.strip() or any(ord(c) < 32 and c != '\n' for c in answer) or '\x7f' in answer:
            raise QuestionNotSubmitted('Unsafe or empty question answer', reason='invalid_answer')
        other_answer = bool(item['options']) and (item.get('answer_mode') == 'other' or not any(
            normalize(answer) == normalize(label) for label in item['options']))
        if other_answer:
            item['answer_mode'] = 'other'
            item.pop('selected', None)

        def verify_options(prompt):
            if prompt is None or normalize(item['title']) != normalize(prompt.title):
                raise QuestionNotSubmitted('Native question does not match event', reason='question_mismatch')
            if ([normalize(o.label) for o in prompt.options[:len(item['options'])]]
                    != [normalize(label) for label in item['options']]):
                raise QuestionNotSubmitted('Native options do not match event', reason='options_mismatch')
        if sum(1 for other in questions.items.values()
               if other['session'] == item['session']
               and other['status'] in {'open', 'submitting', 'uncertain'}
               and normalize(other['title']) == normalize(item['title'])) != 1:
            raise QuestionNotSubmitted('Native question title is ambiguous', reason='question_ambiguous')
        with self.repl.composer_lock():
            if str(self.repl.session_file()) != item['session']:
                raise QuestionNotSubmitted('Question session changed', reason='session_changed')
            screen = self.repl.capture_visible_screen()
            if parse_approval_prompt(screen):
                raise QuestionNotSubmitted('Approval panel is open', reason='approval_open')
            prompt = parse_choice_prompt(screen)
            type_answer = empty_type_answer_editor(screen, item['title'])
            if prompt is None and freeform_editor(screen, item['title']) is None and not type_answer:
                # This live TUI has no shared app-server response connection.
                # An accepted, current-session card may outlive the footer hint.
                # Empty main input permits navigation only; the native title and
                # options/editor below must still match before sending an answer.
                if (not re.search(r'shift\s*\+\s*←\s*to answer', screen, re.IGNORECASE)
                        and not empty_main_composer_for_question_focus(screen)):
                    raise QuestionNotSubmitted('No pending native question hint', reason='question_hidden')
                focus = getattr(self.repl, 'focus_pending_question', None)
                if not callable(focus):
                    raise QuestionNotSubmitted('Native question navigation unavailable', reason='question_hidden')
                focus()
                for _ in range(10):
                    time.sleep(0.1)
                    screen = self.repl.capture_visible_screen()
                    if str(self.repl.session_file()) != item['session']:
                        raise QuestionNotSubmitted('Question session changed', reason='session_changed')
                    if parse_approval_prompt(screen):
                        raise QuestionNotSubmitted('Approval panel appeared', reason='approval_open')
                    prompt = parse_choice_prompt(screen)
                    type_answer = empty_type_answer_editor(screen, item['title'])
                    if prompt or freeform_editor(screen, item['title']) is not None or type_answer:
                        break
            inline_other = other_answer and empty_inline_other_editor(screen, item['title'], item['options'])
            if other_answer and prompt is not None and not inline_other:
                verify_options(prompt)
                others = prompt.options[len(item['options']):]
                if len(others) != 1 or not is_other_label(others[0].label):
                    raise QuestionNotSubmitted('Native Other option not verified', reason='options_mismatch')
                selected = prompt.selected_option()
                if selected is None:
                    raise QuestionNotSubmitted('Native selected option unavailable', reason='selection_unknown')
                option = others[0]
                # Other opens an editor or selects the inline input on older TUI.
                # This navigation never contains the answer.
                self.repl.send_choice(TransportChoice(value=option.value, key='',
                    index=option.index, selected_index=selected.index))
                for _ in range(10):
                    time.sleep(0.1)
                    screen = self.repl.capture_visible_screen()
                    if str(self.repl.session_file()) != item['session']:
                        raise QuestionNotSubmitted('Question session changed', reason='session_changed')
                    if parse_approval_prompt(screen):
                        raise QuestionNotSubmitted('Approval panel appeared', reason='approval_open')
                    prompt = parse_choice_prompt(screen)
                    inline_other = empty_inline_other_editor(screen, item['title'], item['options'])
                    if inline_other or (prompt is None and (freeform_editor(screen, item['title']) is not None
                            or empty_type_answer_editor(screen, item['title']))):
                        break
                else:
                    raise QuestionNotSubmitted('Other editor not verified; answer preserved', reason='question_hidden')
            editor = freeform_editor(screen, item['title'])
            type_answer = empty_type_answer_editor(screen, item['title'])
            if inline_other:
                # Recheck the complete, empty panel under the composer lock.
                # Do not overwrite a draft or type into a panel that changed.
                time.sleep(0.1)
                screen = self.repl.capture_visible_screen()
                if str(self.repl.session_file()) != item['session']:
                    raise QuestionNotSubmitted('Question session changed', reason='session_changed')
                if not empty_inline_other_editor(screen, item['title'], item['options']):
                    raise QuestionNotSubmitted('Inline Other input changed; preserved', reason='input_conflict')
                self.repl.send_choice_text(answer)
            elif (not item['options'] or other_answer) and prompt is None and (editor is not None or type_answer):
                if type_answer:
                    self.repl.send_choice_text(answer)
                elif editor == answer:
                    self.repl.send_key('Enter')
                elif not editor:
                    self.repl.send_choice_text(answer)
                else:
                    raise QuestionNotSubmitted('Existing question input differs; preserved', reason='input_conflict')
            else:
                # Full title and all supplied labels must survive wrapping. Never
                # guess a choice by index on an unrelated or truncated panel.
                verify_options(prompt)
                matches = [option for option in prompt.options
                           if normalize(option.label) == normalize(answer)]
                if len(matches) != 1:
                    raise QuestionNotSubmitted('Native answer option not verified; no text fallback', reason='options_mismatch')
                selected = prompt.selected_option()
                if selected is None:
                    raise QuestionNotSubmitted('Native selected option unavailable', reason='selection_unknown')
                option = matches[0]
                item['selected'] = option.index
                item.pop('answer_mode', None)
                self.repl.send_choice(TransportChoice(value=option.value, key='',
                    index=option.index, selected_index=selected.index))
            # A key ACK or an ordinary quoted user message is not completion.
            clear_reads = 0
            for _ in range(15):
                time.sleep(0.15)
                screen = self.repl.capture_visible_screen()
                current = parse_choice_prompt(screen)
                old_panel = (
                    current is not None
                    or QUEUED_INPUTS_TITLE in screen
                    or type_answer_panel_blocking(screen, item['title'], answer)
                )
                if parse_approval_prompt(screen) or str(self.repl.session_file()) != item['session']:
                    raise RuntimeError('Question completion context changed')
                if screen.strip() and not old_panel and not re.search(r'shift\s*\+\s*←\s*to answer', screen, re.IGNORECASE) and (
                        screen_has_repl_busy_marker(screen)
                        or empty_main_composer_for_question_focus(screen)
                        or any(line.lstrip().startswith('›') for line in screen.splitlines())):
                    clear_reads += 1
                    if clear_reads >= 2:
                        item['status'] = 'answered'
                        questions.save()
                        log('CHOICE', 'async native question closed after submission')
                        return True
                else:
                    clear_reads = 0
            item['status'] = 'uncertain'
            questions.save()
            raise RuntimeError('Native question completion not confirmed')

    def acquire_lock(self) -> None:
        # flock 기반 락 — 프로세스 사망 시 커널이 자동 해제하고 PID 재사용에 면역.
        # ⚠️ 제거 금지 (DO NOT REMOVE) — 옛 pid-file + process_alive 방식은 tight
        # restart 루프 중 죽은 pid 가 재사용되면 "already running" 오판으로 자기영속
        # 크래시 루프(NRestarts 1320회)에 빠졌음. claude-telegram-bridge.py 와 동일한
        # flock 으로 통일. 근거: issues/2026-06-26-codex-bridge-stale-pid-loop.md
        # Windows(fcntl=None)는 msvcrt.locking 동등 분기 — 커널 자동해제 불변식 동일
        # (lock_handle_nb docstring, T-260711-13).
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        self.pid_handle = self.config.pid_file.open("a+")
        try:
            lock_handle_nb(self.pid_handle)
        except BlockingIOError as exc:
            try:
                self.pid_handle.close()
            except OSError:
                pass
            self.pid_handle = None
            raise RuntimeError(f"bridge already running for pid file {self.config.pid_file}") from exc
        self.pid_lock_acquired = True
        self.pid_handle.seek(0)
        self.pid_handle.truncate()
        self.pid_handle.write(f"{os.getpid()}\n")
        self.pid_handle.flush()
        os.fsync(self.pid_handle.fileno())

    def release_lock(self) -> None:
        handle = getattr(self, "pid_handle", None)
        owns_lock = bool(getattr(self, "pid_lock_acquired", False))
        if handle is not None:
            if owns_lock:
                try:
                    unlock_handle(handle)
                except OSError:
                    pass
            try:
                handle.close()
            except OSError:
                pass
            self.pid_handle = None
        self.pid_lock_acquired = False

    def add_pending_telegram(self, prompt: str, message_id: int | None = None) -> None:
        text = normalize_prompt(prompt)
        if not text:
            return
        mid = int(message_id or 0)
        with self.lock:
            self.pending_telegram.append((text, mid))
            self.pending_telegram = self.pending_telegram[-20:]
        self.persist_telegram_inbox()

    def consume_pending_match(self, prompt: str) -> int | None:
        normalized = normalize_prompt(prompt)
        if not normalized:
            return None
        with self.lock:
            if not self.pending_telegram:
                return None
            text, message_id = self.pending_telegram[0]
            if text != normalized:
                return None
            del self.pending_telegram[0]
            matched = int(message_id or 0)
        self.persist_telegram_inbox()
        return matched

    def telegram_turn_inflight(self) -> bool:
        with self.lock:
            return (
                self.current_origin == "telegram"
                and self.active_telegram_message_id > 0
                and not self.suppress_until_user
                and bool(self.active_telegram_prompt)
            )

    def should_queue_telegram_inbound(self) -> bool:
        with self.lock:
            queued = bool(self.queued_telegram)
        return self.telegram_turn_inflight() or queued

    def queue_telegram_prompt(self, prompt: str, message_id: int | None = None) -> None:
        text = normalize_prompt(prompt)
        if not text:
            return
        mid = int(message_id or 0)
        with self.lock:
            self.queued_telegram.append((text, mid))
            self.queued_telegram = self.queued_telegram[-20:]
        self.persist_telegram_inbox()
        log("TG", f"queued telegram prompt while turn inflight mid={mid}")

    def unqueue_telegram_prompt(self, prompt: str, message_id: int | None = None) -> bool:
        text = normalize_prompt(prompt)
        mid = int(message_id or 0)
        with self.lock:
            for index in range(len(self.queued_telegram) - 1, -1, -1):
                item_text, item_mid = self.queued_telegram[index]
                if item_text == text and int(item_mid or 0) == mid:
                    del self.queued_telegram[index]
                    removed = True
                    break
            else:
                removed = False
        if removed:
            self.persist_telegram_inbox()
        return removed

    def consume_queued_telegram(self, prompt: str) -> int | None:
        # Prefer FIFO for identical inputs. A unique confirmed echo may pass
        # stale, different-text entries; never guess between later duplicates.
        normalized = normalize_prompt(prompt)
        if not normalized:
            return None
        with self.lock:
            if not self.queued_telegram:
                return None
            index = 0
            if self.queued_telegram[0][0] != normalized:
                matches = [i for i, (text, _mid) in enumerate(self.queued_telegram) if text == normalized]
                if len(matches) != 1:
                    return None
                index = matches[0]
            _text, message_id = self.queued_telegram.pop(index)
            matched = int(message_id or 0)
        self.persist_telegram_inbox()
        return matched

    def consume_queued_skip_stale_prefix(self, prompt: str) -> int | None:
        """Attach-only: consume a UNIQUE queued text match, skipping other texts.

        Stale different-text heads must not block the current injected request.
        Two or more same-body copies cannot identify which mid produced the
        latest user event, so every matching ID stays untouched
        (T-260911-002 r26). Exact pending/active mids are bound separately.
        """
        normalized = normalize_prompt(prompt)
        if not normalized:
            return None
        with self.lock:
            if not self.queued_telegram:
                return None
            matches = [
                index
                for index, (text, _message_id) in enumerate(self.queued_telegram)
                if text == normalized
            ]
            if len(matches) != 1:
                return None
            index = matches[0]
            _text, message_id = self.queued_telegram[index]
            del self.queued_telegram[index]
            matched = int(message_id or 0)
        self.persist_telegram_inbox()
        return matched

    def active_telegram_prompt_matches(self, prompt: str) -> bool:
        normalized = normalize_prompt(prompt)
        if not normalized:
            return False
        active = self.active_prompt_for_recovery()
        if active != normalized:
            return False
        return self.startup_recovery_has_recent_active_prompt(active)

    def mark_repl_activity(self) -> None:
        with self.lock:
            self.last_repl_activity_at = time.monotonic()

    def has_recent_repl_activity(self) -> bool:
        interval = int(getattr(self.config, "typing_liveness_seconds", 0) or 0)
        grace_seconds = max(60.0, float(interval) * 6.0)
        with self.lock:
            last_activity = self.last_repl_activity_at
        return last_activity > 0 and time.monotonic() - last_activity <= grace_seconds

    def flow_mirror_active(self) -> bool:
        return bool(getattr(self, "handoff_card", None) and self.handoff_card.active) or flow_mirror_enabled(bool(getattr(self.config, "flow_mirror", False)))

    def prime_flow_screen_snapshot(self) -> bool:
        """Record the current visible steps without emitting them as a new turn."""
        if not self.flow_mirror_active() or not getattr(self.repl, "supports_pane_features", True):
            return False
        try:
            screen = self.repl.capture_screen(FLOW_MIRROR_SCREEN_CAPTURE_LINES)
        except Exception as exc:  # noqa: BLE001
            log("FLOW", f"screen baseline failed (non-fatal): {exc}")
            return False
        with self.lock:
            self.flow_screen_snapshot = extract_codex_flow_steps(screen)
        return True

    def poll_flow_mirror_screen(self) -> bool:
        """Feed newly visible REPL activities into the one-card flow renderer."""
        if not self.flow_mirror_active() or not getattr(self.repl, "supports_pane_features", True):
            return False
        with self.flow_lock:
            generation = self.flow_generation
            scope = self.active_telegram_prompt or self.current_flow_scope
            if self.suppress_until_user or not scope:
                return False
        try:
            screen = self.repl.capture_screen(FLOW_MIRROR_SCREEN_CAPTURE_LINES)
        except Exception as exc:  # noqa: BLE001
            log("FLOW", f"screen capture failed (non-fatal): {exc}")
            return False
        # Capturing the terminal can outlive a response or even the next prompt.
        # Validate its original generation before touching snapshots or typing,
        # and serialize the whole batch with final-card cleanup.
        with self.flow_lock:
            if (self.suppress_until_user or self.flow_generation != generation
                    or scope != (self.active_telegram_prompt or self.current_flow_scope)):
                return False
            current = extract_codex_flow_steps(screen)
            if not current:
                return False
            with self.lock:
                previous = list(self.flow_screen_snapshot)
                self.flow_screen_snapshot = list(current)
                structured_age = time.monotonic() - self.last_structured_flow_at
            new_steps = appended_flow_steps(previous, current)
            if not new_steps:
                return False
            # JSONL function_call records are more precise.  When one just arrived,
            # keep the screen snapshot current but do not duplicate its TUI rendering.
            if structured_age <= FLOW_MIRROR_SCREEN_FALLBACK_SECONDS:
                log("FLOW", "screen steps covered by recent structured event")
                return False
            emitted = False
            for step in new_steps:
                key = flow_mirror_dedup_key(step, scope)
                self.handle_flow_event(step, key, source="screen")
                emitted = True
            return emitted

    def handle_user_event(self, text: str) -> bool | None:
        self.clear_midreport_recovery_candidate()
        self.mark_repl_activity()
        self.suppress_until_user = False
        self.pending_interrupt_notice = None
        self.pending_reasoning_mirror = None
        self.close_flow_card("context_changed")
        from terminal_turn_mirror import handoff_context
        if not handoff_context(text, self.config.node, "codex") and getattr(self, "handoff_card", None):
            self.handoff_card.forget()
        self.current_flow_scope = normalize_prompt(text)
        self.prime_flow_screen_snapshot()
        queued_mid = self.consume_send_now_receipt(text, getattr(self, 'input_event_offset', None))
        pending_mid = self.consume_pending_match(text) if queued_mid is None else None
        if pending_mid is not None:
            self.current_origin = "telegram"
            if pending_mid > 0 and self.active_telegram_message_id <= 0:
                self.set_active_telegram_prompt(text, time.time(), pending_mid)
            log("JSONL", "matched Telegram-origin prompt")
            self.begin_repl_typing()
            return
        if queued_mid is None:
            queued_mid = self.consume_queued_telegram(text)
        if queued_mid is not None:
            log("JSONL", f"matched queued Telegram-origin prompt mid={queued_mid}")
            self.begin_telegram_prompt_tracking(
                text,
                message_id=queued_mid,
                expect_jsonl_echo=False,
            )
            self.begin_repl_typing()
            return
        if self.active_telegram_message_id > 0 and self.active_telegram_prompt_matches(text):
            self.current_origin = "telegram"
            log("JSONL", "matched active Telegram-origin prompt")
            self.emit_received_telegram_directive_card(text)
            self.begin_repl_typing()
            return
        self.current_origin = "terminal"
        self.stop_telegram_fallback()
        self.clear_active_telegram_prompt()
        if self.emit_sent_directive_card(text) is False and format_mac_report(text) is not None:
            return False
        log("JSONL", "terminal-origin prompt")
        self.begin_repl_typing()
        with self.midreport_lock:
            with self.lock:
                self.long_running_progress_armed = True
                self.last_midreport_note = ""
                self.last_midreport_progress = ""
                self.pending_midreport_slot = ""
                self.midreport_prompt = normalize_prompt(text)
        self.start_long_running_progress(text)

    def begin_handoff_card(self, text: str) -> bool:
        from terminal_turn_mirror import handoff_context
        context = handoff_context(text, self.config.node, "codex")
        if not context or self.config.bridge_kill:
            return False
        key = f"{self.session_path}:{getattr(self, 'input_event_offset', None)}:{text}"
        self.handoff_card.begin(context, key)
        return True

    def emit_sent_directive_card(self, text: str, *, voice_only: bool = False) -> bool:
        if not voice_only and self.begin_handoff_card(text):
            return True
        if self.config.bridge_kill:
            log("SEND", "sent-directive echo blocked by CRB_KILL=1")
            return
        node = str(getattr(self.config, "node", "") or node_defaults()[0])
        message = format_sent_directive(text, from_alias=node, to_alias=node)
        try:
            from voice_input_provenance import match_voice_input
        except ImportError:
            match_voice_input = None  # Older standalone/exported packages keep the fallback.
        pane_pid = getattr(getattr(self, "repl", None), "pane_pid", lambda: None)
        provenance = (match_voice_input(text, getattr(self, "session_path", None),
                                       getattr(self, "input_event_offset", None), node, details=True,
                                       pane_pid=pane_pid(), resolve_session=session_file_from_descendants)
                      if match_voice_input else None)
        if voice_only and not provenance:
            return None
        voice_key = ""
        if provenance:
            voice_key = "voice-card:" + hashlib.sha256(
                f"{self.session_path}:{self.input_event_offset}:{text}".encode()
            ).hexdigest()
            if ring_contains(self.bridge_state, voice_key):
                return True
            label, emoji = node_label_emoji(node)
            source = "네스트로 시작 · " if provenance.get("start_source") == "google-home-matter" else ""
            capture_node = provenance.get("capture_node")
            if isinstance(capture_node, str) and 0 < len(capture_node) <= 64:
                capture_label, _ = node_label_emoji(capture_node)
                source += f"{capture_label} 음성 입력 · "
            message = message.replace(TERMINAL_INPUT_HEADER,
                f"🎙 받은 음성 입력 — {source}자비스 전달 → {emoji} {label} 코덱스", 1)
        if not message:
            return
        if not self.telegram.send(message, viewer=True):
            log("SEND", "sent-directive echo failed")
            return False
        if voice_key:
            self.persist_state(event_key=voice_key)
        log("SEND", "sent terminal-origin directive card")
        return True

    def emit_received_telegram_directive_card(self, text: str) -> None:
        if self.begin_handoff_card(text):
            return
        if self.config.bridge_kill:
            return
        message = format_ambient_directive(text, from_node=None, task=None)
        if not message:
            return
        if not self.telegram.send(message, viewer=True):
            log("SEND", "received-directive telegram echo failed")
            return
        log("SEND", "sent received-directive telegram echo")

    def handle_reasoning_event(self, text: str, key: str) -> None:
        if is_copy_payload_message(text):
            self.handle_copy_payload_event(text)
            return
        self.mark_repl_activity()
        if not self.config.reasoning_mirror:
            return
        message = format_reasoning_mirror(text)
        if not message:
            return
        if self.bridge_state and ring_contains(self.bridge_state, key):
            log("SEND", "skip duplicate reasoning mirror")
            mesh_ledger_record("sendMessage", self.config.chat_id, message, result="suppressed")
            return
        with self.lock:
            self.last_public_progress = format_progress_summary(text, 220)
        self.pending_reasoning_mirror = (message, key)

    def handle_flow_event(self, text: str, key: str, source: str = "jsonl") -> None:
        with self.flow_lock:
            if self.suppress_until_user or self.flow_closing:
                return
            generation = self.flow_generation
            if is_copy_payload_message(text):
                self.handle_copy_payload_event(text)
                return
            self.mark_repl_activity()
            with self.lock:
                self.last_public_progress = format_progress_summary(text, 220)
                if source != "screen":
                    self.last_structured_flow_at = time.monotonic()
            if not self.has_repl_typing():
                log("TYPE", "recover from flow")
                self.begin_repl_typing()
            if not self.flow_mirror_active():
                return
            scope = self.active_telegram_prompt or self.current_flow_scope
            flow_key = flow_mirror_dedup_key(text, scope)
            dedup_key = flow_key or key
            if self.bridge_state and ring_contains(self.bridge_state, dedup_key):
                log("SEND", "skip duplicate flow mirror")
                mesh_ledger_record("sendMessage", self.config.chat_id, text, result="suppressed")
                return
            # Collapse each flow event to a single short line (claude parity).
            # Full narration was overflowing FLOW_MIRROR_LIMIT after 1-2 steps and
            # spilling into multiple long messages instead of one growing card.
            summary = user_visible_flow_line(flow_step_summary(text))
            if not summary:
                return
            if self.config.bridge_kill:
                log("SEND", "flow mirror blocked by CRB_KILL=1")
                return

            if self.flow_generation != generation or self.flow_closing:
                return
            self._update_flow_card(scope, summary, dedup_key)

    def stop_button_kwargs(self, *, create: bool = False, close: bool = False) -> dict:
        buttons = getattr(self, 'stop_buttons', None)
        kwargs = {}
        try:
            if buttons is not None:
                kwargs = buttons.prepare() if create else buttons.markup(close=close)
        except Exception:
            log('FLOW', 'stop button binding unavailable; progress delivery continues')
        send_now = getattr(self, 'send_now_buttons', None)
        if send_now is not None:
            try:
                rows = send_now.markup(close=close)
                if rows or send_now.read().get('card'):
                    keyboard = json.loads(kwargs.get('reply_markup') or '{}').get('inline_keyboard', [])
                    kwargs['reply_markup'] = json.dumps({'inline_keyboard': rows + keyboard}, ensure_ascii=False)
            except Exception:
                log('FLOW', 'send-now button unavailable; progress delivery continues')
        return kwargs

    def stop_button_sent(self, message_id: int) -> None:
        buttons = getattr(self, 'stop_buttons', None)
        if buttons is not None:
            try:
                buttons.sent(message_id)
            except Exception:
                log('FLOW', 'stop card receipt unavailable; callback will remain invalid')
        send_now = getattr(self, 'send_now_buttons', None)
        if send_now is not None:
            try:
                send_now.sent(message_id)
            except Exception:
                log('FLOW', 'send-now card receipt unavailable; progress delivery continues')

    def consume_send_now_receipt(self, text: str, offset: int | None) -> int | None:
        buttons = getattr(self, 'send_now_buttons', None)
        if buttons is None:
            return None
        return buttons.consume_receipt(text, offset)

    def _update_flow_card(self, scope: str, summary: str, dedup_key: str) -> None:
        """Called with flow_lock held, including any replacement send and ID save."""
        if getattr(self, "handoff_card", None) and self.handoff_card.active:
            self.handoff_card.update(summary)
            self.persist_state(event_key=dedup_key)
            return
        if self.flow_scope != scope:
            self.close_flow_card("context_changed")
            self.flow_scope = scope

        # Sliding window: keep only the last FLOW_MIRROR_WINDOW step lines in ONE
        # edit-in-place card (claude parity). No length-based rollover to a new
        # message — old steps scroll off instead of spawning multiple long cards.
        prior_lines = self.flow_body.split("\n") if self.flow_body else []
        candidate = "\n".join((prior_lines + [summary])[-FLOW_MIRROR_WINDOW:])
        generation = self.flow_generation
        previous_id = self.flow_message_id
        if not self.flow_message_id:
            message_id = self.telegram.send_message_id(
                self.render_flow_card(candidate),
                viewer=True,
                **self.stop_button_kwargs(create=True),
            )
            if not message_id:
                log("SEND", "flow mirror failed")
                return
            if self.flow_generation != generation:
                return
            self.flow_body = candidate
            self.flow_message_id = message_id
            self.stop_button_sent(message_id)
            now_mono = time.monotonic()
            self.flow_last_render_at = now_mono  # T-260727-104 하트비트 기준점
            if self.flow_started_at <= 0:
                self.flow_started_at = now_mono
            log("SEND", f"sent flow mirror mid={message_id}")
        else:
            self.wait_for_flow_edit_budget()
            if self.flow_generation != generation or self.flow_message_id != previous_id:
                return
            rendered = self.render_flow_card(candidate)
            if self.flow_generation != generation or self.flow_message_id != previous_id:
                return
            message_id = self.telegram.edit_message_id(
                previous_id,
                rendered,
                viewer=True,
                replace_missing=True,
                reserve_replacement=lambda: self._reserve_flow_replacement(previous_id, generation),
                **self.stop_button_kwargs(),
            )
            if self.flow_generation != generation or self.flow_message_id != previous_id:
                return
            if not message_id:
                log("SEND", "flow mirror edit failed")
                return
            self.flow_message_id = message_id
            self.stop_button_sent(message_id)
            self.flow_body = candidate
            self.flow_last_edit_at = time.monotonic()
            self.flow_last_render_at = self.flow_last_edit_at  # T-260727-104 하트비트 기준점
            log("SEND", f"edited flow mirror mid={self.flow_message_id}")
        self.persist_state(event_key=dedup_key)

    def handle_progress_event(self, text: str, key: str = "") -> bool:
        dedup_key = key or flow_mirror_dedup_key(text, self.active_telegram_prompt)
        self.handle_flow_event(text, dedup_key)
        return True

    def handle_public_progress(self, text: str) -> None:
        summary = format_progress_summary(text, 220)
        if not summary:
            return
        resumed_prompt = ""
        with self.midreport_lock:
            with self.lock:
                identity = self.session_identity
                recovery_session = self.midreport_recovery_session
                if (
                    identity is not None
                    and recovery_session
                    == (identity.path, int(identity.dev), int(identity.ino))
                    and self.midreport_recovery_prompt
                    and not self.active_telegram_prompt
                ):
                    resumed_prompt = self.midreport_recovery_prompt
                    self.active_telegram_prompt = resumed_prompt
                    self.active_telegram_prompt_started_at = time.time()
                    self.active_telegram_message_id = self.midreport_recovery_message_id
                    if self.bridge_state is not None:
                        self.bridge_state["active_telegram_prompt"] = resumed_prompt
                        self.bridge_state["active_telegram_prompt_started_at"] = (
                            self.active_telegram_prompt_started_at
                        )
                        if self.active_telegram_message_id > 0:
                            self.bridge_state["active_telegram_message_id"] = (
                                self.active_telegram_message_id
                            )
                    self.current_origin = "telegram"
                    self.midreport_prompt = resumed_prompt
                    self.long_running_progress_armed = True
                self.midreport_recovery_prompt = ""
                self.midreport_recovery_message_id = 0
                self.midreport_recovery_session = None
                self.last_midreport_note = summary
                self.last_midreport_note_at = float(self.now_fn())
                self.last_public_progress = summary
        if resumed_prompt:
            self.start_long_running_progress(resumed_prompt)

    def render_flow_card(
        self,
        body: str,
        *,
        done_label: str = "",
        elapsed_text: str = "",
        now: datetime | None = None,
    ) -> str:
        return format_flow_mirror(
            body,
            node=str(getattr(self.config, "node", "")),
            emoji=str(getattr(self.config, "emoji", "")),
            context=self.flow_scope or self.active_telegram_prompt,
            now=now,
            done_label=done_label,
            elapsed_text=elapsed_text,
            verify_line=getattr(self, "flow_verify_line", "") or "",
        )

    def close_flow_card(self, status: str) -> None:
        """Stamp turn-end footer on the live card, then drop it. Does not claim the user goal is done."""
        with self.flow_lock:
            if getattr(self, "handoff_card", None) and self.handoff_card.active:
                self.handoff_card.finish("응답 완료" if status == "sent" else flow_done_label(status))
            self._finish_flow_card(status)

    def _finish_flow_card(self, status: str) -> None:
        mid = self.flow_message_id
        body = self.flow_body
        started = self.flow_started_at
        if not mid or not body:
            self.reset_flow_card()
            return
        stop_markup = self.stop_button_kwargs(close=True)
        self.flow_closing = True
        self.flow_generation += 1
        try:
            elapsed = format_flow_elapsed(time.monotonic() - started) if started > 0 else ""
            rendered = self.render_flow_card(
                body,
                done_label=flow_done_label(status),
                elapsed_text=elapsed,
            )
            if rendered:
                notice = _flow_progress.recovery_notice(status, tr=self.tr) if status in ("failed", "timeout") else ""
                edited = self.telegram.edit(mid, rendered + ("\n\n" + notice if notice else ""), viewer=True, **stop_markup)
                log("FLOW", f"close mid={mid} status={status} edited={bool(edited)}")
        except Exception as exc:  # noqa: BLE001
            log("SEND", f"flow close edit failed (non-fatal): {exc}")
        finally:
            self.reset_flow_card()

    def reset_flow_card(self) -> None:
        with self.flow_lock:
            self._clear_flow_card_state()

    def _clear_flow_card_state(self) -> None:
        self.stop_button_kwargs(close=True)
        self.flow_generation += 1
        self.flow_closing = False
        self.flow_message_id = 0
        self.flow_replacement_attempted_for = 0
        self.flow_body = ""
        self.flow_scope = ""
        self.flow_last_edit_at = 0.0
        # T-260727-104: 하트비트 정지 지점. 이 메서드는 턴 종료(:최종답 발송)·새 user 이벤트·
        # scope 전환에서 불리므로, 여기서 비우면 하트비트가 턴보다 오래 살 수 없다.
        self.flow_last_render_at = 0.0
        self.flow_started_at = 0.0
        self.flow_verify_line = ""
        self.flow_heartbeat_ticks = 0
        self.flow_heartbeat_failures = 0
        # persisted across restart (anti-fragmentation): clear the saved card id too, so a
        # restart right after reset starts a fresh card instead of resuming a stale one.
        self.persist_state()

    def send_public_commentary(self, record: dict[str, Any], text: str) -> bool:
        """Deliver completed public messages independently of receipt/follow-up flags."""
        text = strip_memory_citation(text).strip()
        if not text:
            return True
        if self.config.bridge_kill:
            return False
        payload = record.get("payload") or {}
        metadata = payload.get("internal_chat_message_metadata_passthrough") or {}
        turn_id = str(metadata.get("turn_id") or payload.get("turn_id") or
                      (self.bridge_state or {}).get("active_turn", {}).get("id") or "")
        # Paired event_msg/response_item records have different timestamps.
        # Deduplicate the complete text within the session/turn, not its prefix.
        scope = turn_id or str(self.active_telegram_message_id or self.current_flow_scope or "")
        raw = "\0".join(("commentary", str(self.session_path or ""), scope, text))
        key = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if self.bridge_state is not None and ring_contains(self.bridge_state, key):
            return True
        try:
            # Do not attach to the latest input: a newer input may have arrived
            # while this older answer was being produced.
            if not self.telegram.send(text):
                return False
        except Exception as exc:  # noqa: BLE001
            log("SEND", f"public commentary failed: {type(exc).__name__}")
            return False
        with self.lock:
            self.followup_reply_message_id = 0
        self.persist_state(event_key=key)
        log("SEND", "public commentary delivered")
        return True

    def maybe_send_followup_reply(self, text: str) -> bool:
        """Deliver the first public answer to a confirmed follow-up, keeping work open."""
        with self.lock:
            message_id = self.followup_reply_message_id
            if not message_id or message_id != self.active_telegram_message_id:
                return True
        if not text.strip() or self.config.bridge_kill:
            return True
        try:
            if not self.telegram.send(text.strip(), reply_to_message_id=message_id):
                return False
        except Exception as exc:  # noqa: BLE001
            log("SEND", f"follow-up reply failed mid={message_id}: {exc}")
            return False
        with self.lock:
            if self.followup_reply_message_id == message_id:
                self.followup_reply_message_id = 0
        self.persist_state()
        log("SEND", f"public follow-up reply sent mid={message_id}")
        return True

    def _reserve_flow_replacement(self, message_id: int, generation: int) -> bool:
        with self.flow_lock:
            if (
                self.flow_closing
                or self.flow_generation != generation
                or self.flow_message_id != message_id
                or self.flow_replacement_attempted_for == message_id
            ):
                return False
            # A timed-out send may already have arrived. Save the attempt before
            # sending so the next event, heartbeat or restart cannot duplicate it.
            self.flow_replacement_attempted_for = message_id
            self.persist_state()
            return True

    def maybe_heartbeat_flow_card(self, now: float | None = None) -> bool:
        with self.flow_lock:
            return self._heartbeat_flow_card(now)

    def _heartbeat_flow_card(self, now: float | None = None) -> bool:
        """침묵 구간에서 ⚙️ 카드를 주기 재렌더해 '갱신' 시각을 전진시킨다 (T-260727-104).

        claude 브릿지 T-260727-076 의 쌍둥이. 정지 보장 방식만 다르다 —
        claude 는 ActiveTurn.flow_closed 를 보고, 여기서는 **카드의 존재 자체**를 본다:
        턴 종료는 close_flow_card() 가 footer 를 찍은 뒤 reset_flow_card() 로 카드를 놓는다.
        `flow_message_id != 0` 이 곧 '턴 진행중' 이다. reset 이 그 값을 0 으로 만드는 순간
        하트비트도 멎으므로, 독립 타이머 없이 구조적으로 턴보다 오래 살 수 없다.

        jsonl_loop(카드를 렌더하는 그 스레드)에서만 불린다 — 별도 스레드였다면
        flow_body/flow_message_id 를 두고 본 렌더 경로와 경합했을 것이다.
        """
        # ⚠️ 인자는 bool 이다 — config 객체를 그대로 넘기면 항상 truthy 라 토글이 무력화된다.
        # 정본 호출 형태는 :5295 의 flow_mirror_enabled(bool(getattr(config,"flow_mirror",False))).
        if not flow_mirror_enabled(bool(getattr(self.config, "flow_mirror", False))):
            return False
        if getattr(self.config, "bridge_kill", False):
            return False
        # 정지 조건 — 카드 없음(= 턴 없음/미러 OFF/이벤트 0) 이면 그 자리에서 끝.
        if self.flow_closing or not self.flow_message_id or not self.flow_body:
            return False
        if self.flow_heartbeat_failures >= FLOW_HEARTBEAT_MAX_FAILURES:
            return False
        if self.flow_heartbeat_ticks >= FLOW_HEARTBEAT_MAX_TICKS:
            # 상한 도달 — 갱신을 멈추고 카드를 얼린다(종전 동작). 상수 주석 참조.
            return False
        now = time.monotonic() if now is None else now
        last = self.flow_last_render_at
        if last <= 0 or (now - last) < FLOW_HEARTBEAT_SECONDS:
            return False
        mid = self.flow_message_id
        generation = self.flow_generation
        try:
            body = self.render_flow_card(self.flow_body)
            if not body:
                return False
            # edit 직전 재확인 — 렌더 준비 중 턴이 끝나 카드가 리셋됐을 수 있다.
            if self.flow_generation != generation or self.flow_message_id != mid:
                return False
            edited_id = self.telegram.edit_message_id(
                mid, body, viewer=True, replace_missing=True,
                reserve_replacement=lambda: self._reserve_flow_replacement(mid, generation),
                **self.stop_button_kwargs(),
            )
            ok = edited_id is not None
        except Exception as exc:  # noqa: BLE001
            ok = False
            log("SEND", f"flow heartbeat edit raised (non-fatal): {exc}")
        if self.flow_generation != generation or self.flow_message_id != mid:
            return False
        if not ok:
            self.flow_heartbeat_failures += 1
            # 실패해도 기준점을 전진시킨다 — 안 그러면 0.5초 tick 마다 재시도해 429 를 키운다.
            self.flow_last_render_at = now
            log(
                "SEND",
                f"flow heartbeat failed (non-fatal) mid={mid} "
                f"fail={self.flow_heartbeat_failures}/{FLOW_HEARTBEAT_MAX_FAILURES}",
            )
            return False
        self.flow_heartbeat_failures = 0
        self.flow_heartbeat_ticks += 1
        self.flow_last_render_at = now
        if edited_id != mid:
            self.flow_message_id = edited_id
            self.stop_button_sent(edited_id)
            self.persist_state()
        log(
            "SEND",
            f"flow heartbeat mid={self.flow_message_id} tick={self.flow_heartbeat_ticks}/{FLOW_HEARTBEAT_MAX_TICKS}",
        )
        return True

    def wait_for_flow_edit_budget(self) -> None:
        if self.flow_last_edit_at <= 0:
            return
        elapsed = time.monotonic() - self.flow_last_edit_at
        remaining = FLOW_MIRROR_EDIT_MIN_SECONDS - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def send_pending_reasoning_mirror(self) -> None:
        pending = self.pending_reasoning_mirror
        self.pending_reasoning_mirror = None
        if not pending:
            return
        if not self.config.reasoning_mirror:
            return
        message, key = pending
        if self.bridge_state and ring_contains(self.bridge_state, key):
            mesh_ledger_record("sendMessage", self.config.chat_id, message, result="suppressed")
            return
        if self.config.bridge_kill:
            log("SEND", "reasoning mirror blocked by CRB_KILL=1")
            return
        if not self.telegram.send(message):
            log("SEND", "reasoning mirror failed")
            return
        self.persist_state(event_key=key)

    def handle_copy_payload_event(self, text: str) -> bool:
        messages = split_copy_payload_messages(text)
        if not messages:
            return True
        self.pending_reasoning_mirror = None
        for message in messages:
            key = self.copy_payload_dedup_key_for_turn(message)
            if key and self.bridge_state and ring_contains(self.bridge_state, key):
                log("SEND", "skip duplicate copy payload part")
                mesh_ledger_record("sendMessage", self.config.chat_id, message, result="suppressed")
                self.record_copy_payload_pair_part(message)
                continue
            log("SEND", "Telegram copy payload from commentary")
            ok = self.send_answer(message)
            if not ok:
                return False
            self.mark_telegram_fallback_sent()
            self.record_copy_payload_pair_part(message)
            if key:
                self.persist_state(event_key=key)
        return True

    def handle_assistant_event(self, text: str) -> bool:
        self.stop_repl_typing()
        self.stop_long_running_progress()
        self.stop_telegram_fallback()
        if self.suppress_until_user:
            mesh_ledger_record("sendMessage", self.config.chat_id, text, result="suppressed")
            return True
        answer = (text or "").strip()
        if not answer:
            return True
        origin = self.current_origin or "terminal"
        log("SEND", f"Telegram mirror attempt from {origin}")
        if is_copy_payload_message(answer):
            self.pending_reasoning_mirror = None
            if not self.handle_copy_payload_event(answer):
                return False
        else:
            # 🧠 코덱스 사고 미러는 최종 답변이 성공적으로 발송된 *뒤*에 보낸다
            # (Claude 브릿지의 🧠 클로드 사고와 동일 순서). 내부 추론 원문이 아니라
            # 런타임이 준 공개 reasoning summary 만 전송 — send_pending_reasoning_mirror
            # 이 reasoning_mirror 토글·dedup·non-fatal 을 그대로 적용. (T-260628-38)
            if not self.send_answer(answer):
                log("SEND", f"Telegram mirror failed from {origin}; retaining JSONL cursor")
                return False
            self.send_pending_reasoning_mirror()
        # Transport may intentionally suppress a mesh delivery. Actual Telegram
        # receipts are logged by TelegramClient.send, not inferred from this bool.
        log("SEND", f"Telegram mirror handled from {origin}")
        self.resolve_midreport_obligation("complete", "final answer sent")
        if self.request_incomplete_copy_payload_pair_repair_if_needed():
            return True
        self.warn_incomplete_copy_payload_pair_if_needed()
        with self.flow_lock:
            self.clear_active_telegram_prompt()
            self.close_flow_card("sent")
            self.mark_repl_turn_finished()
        return True

    def mark_repl_turn_finished(self) -> None:
        with self.lock:
            self.last_user_event = None
            self.last_user_pair_sources = set()
            self.current_origin = None
            self.current_flow_scope = ""
            self.flow_screen_snapshot = []
            self.last_repl_activity_at = 0.0
            self.suppress_until_user = True

    def completed_turn_blocks_liveness_recovery(self, prompt: str) -> bool:
        with self.lock:
            return (
                self.suppress_until_user
                and not prompt
                and not self.current_origin
                and not self.current_flow_scope
                and self.last_repl_activity_at <= 0
            )

    def finish_duplicate_final_turn(self) -> None:
        with self.flow_lock:
            self.clear_active_telegram_prompt()
            self.close_flow_card("sent")
            self.mark_repl_turn_finished()

    def send_answer(self, answer: str) -> bool:
        answer = strip_memory_citation(answer)
        if not answer:
            return True
        if self.config.bridge_kill:
            log("SEND", "blocked by CRB_KILL=1")
            mesh_ledger_record("sendMessage", self.config.chat_id, answer, result="suppressed")
            return False
        chat_id = getattr(self.config, "chat_id", getattr(self.telegram, "chat_id", ""))
        surface = "aniki_dm" if is_private_chat_id(chat_id) else "mesh_group"
        answer_messages = suggested_reply_messages(
            answer,
            getattr(self.config, "suggested_reply_bubble", False),
            surface,
        )
        answer = answer_messages[0]
        suggested_reply = answer_messages[1] if len(answer_messages) == 2 else ""
        attachments = extract_local_attachment_paths(
            answer,
            self.config.attachment_roots,
            self.config.max_attachment_bytes,
        )
        if (
            self.current_origin == "telegram"
            and self.config.generated_image_autosend
            and requests_image_delivery(self.active_prompt_for_recovery())
            and claims_image_delivery_success(answer)
            and not extract_local_image_paths(
                answer,
                self.config.attachment_roots,
                self.config.max_attachment_bytes,
            )
        ):
            started_at = self.active_telegram_prompt_started_at
            if started_at <= 0 and self.bridge_state is not None:
                try:
                    started_at = float(self.bridge_state.get("active_telegram_prompt_started_at") or 0)
                except (TypeError, ValueError):
                    started_at = 0.0
            generated = recent_generated_image_paths(
                self.config.generated_image_roots,
                started_at,
                self.config.generated_image_window_sec,
                self.config.max_attachment_bytes,
                exclude=attachments,
            )
            if generated:
                log("ATTACH", f"auto generated image {generated[0]}")
                attachments.extend(generated)
            else:
                log("ATTACH", "blocked unverified image delivery claim")
                answer = image_delivery_unverified_text()
        outgoing = strip_sent_attachment_references(answer, attachments)
        # ⚙️ T-260630-48 phase2 — 노드-origin(받은지시 카드 존재) 코덱스 답은 새 카드 대신 받은지시
        # 앵커를 edit 해 받은지시→코덱스답을 1장 통합. 첨부 있으면(편집 불가)/길이 4000 초과/edit 실패
        # 시 폴백 send → 답 1장 보장(0장도 2장폭발도 아님). 텔레그램-origin 답은 영향 없음.
        handoff = getattr(self, "handoff_card", None)
        handoff_anchor = handoff.message_id if handoff and handoff.active else 0
        anchor = 0 if handoff_anchor else self.ambient_directive_message_id
        telegram_reply_anchor = (
            self.active_telegram_message_id
            if self.current_origin == "telegram" and self.active_telegram_message_id > 0
            else None
        )
        telegram_reply_anchor = handoff_anchor or telegram_reply_anchor
        sent_via_reply = False
        if self.current_origin != "telegram" and anchor and alt3_narrative_enabled():
            # alt3 (spec v0.2 §6, T-260703-14 — claude PR#358 동형): 받은지시 카드 edit-통합
            # 폐기 → 코덱스 답은 받은지시 루트에 native reply (같은 chat·같은 봇, §5-3 충족).
            # reply 실패 시 아래 공통 send 폴백 (답 1장 보장). 첨부는 reply 여부 무관 아래 루프.
            self.ambient_directive_message_id = 0
            self.ambient_directive_body = ""
            sent_via_reply = bool(self.telegram.send(outgoing, reply_to_message_id=anchor))
            if sent_via_reply:
                log("SEND", f"sent codex answer as reply to directive root mid={anchor}")
            else:
                log("SEND", "codex answer reply to directive root failed → fallback plain send")
        elif self.current_origin != "telegram" and anchor and not attachments:
            unified = f"{self.ambient_directive_body}\n\n{outgoing}"
            self.ambient_directive_message_id = 0
            self.ambient_directive_body = ""
            if len(unified) <= 4000 and self.telegram.edit(anchor, unified):
                log("SEND", f"edited codex answer into directive anchor mid={anchor}")
                if suggested_reply:
                    bubble_ids = self.send_suggested_confirm(suggested_reply)
                    if bubble_ids is None:
                        log("SEND", "suggested reply bubble failed after final answer (non-fatal)")
                    else:
                        apply_suggested_reply_confirmation(
                            self.telegram,
                            bubble_ids,
                            surface,
                            getattr(self.config, "suggested_reply_confirmation_enabled", True),
                            "telegram" if surface == "aniki_dm" else (self.current_origin or "node"),
                        )
                return True
            # 폴백: 길이초과/edit실패 → 아래에서 새 카드 send
        ok = sent_via_reply or self.telegram.send(outgoing, reply_to_message_id=telegram_reply_anchor)
        if not ok:
            # 본문 자체가 실패 — 이벤트 재시도 대상 (커서 미전진, 중복 발신 없음).
            return False
        for path in attachments:
            log("ATTACH", f"send {path}")
            if not self.telegram.send_local_attachment(path, self.config.max_attachment_bytes):
                # C2 (T-260705-72): 본문이 이미 발송된 뒤의 첨부 실패로 턴을 실패시키면
                # jsonl 커서가 안 전진해 같은 본문을 폴링마다 영구 재발신(+후속 답 전면 웨지).
                # 첨부 실패는 1줄 공지로 가시화하고 턴은 완료 처리 — 파일은 노드에 보존.
                log("ATTACH", f"send failed: {path}")
                self.telegram.send(self.tr("Attachment delivery failed; the file is preserved: {path}", path=path))
        if suggested_reply:
            bubble_ids = self.send_suggested_confirm(suggested_reply)
            if bubble_ids is None:
                log("SEND", "suggested reply bubble failed after final answer (non-fatal)")
            else:
                apply_suggested_reply_confirmation(
                    self.telegram,
                    bubble_ids,
                    surface,
                    getattr(self.config, "suggested_reply_confirmation_enabled", True),
                    "telegram" if surface == "aniki_dm" else (self.current_origin or "node"),
                )
        return True

    def persist_telegram_inbox(self) -> None:
        if self.session_identity is None:
            return
        self.persist_state()

    def persist_state(self, offset: int | None = None, event_key: str | None = None) -> None:
        identity = self.session_identity
        if identity is None:
            return
        state = self.bridge_state or bridge_state_default(identity, self.session_pos)
        state["session_path"] = identity.path
        state["dev"] = identity.dev
        state["ino"] = identity.ino
        # persisted across restart (anti-fragmentation): keep the ⚙️ flow card identity
        # so a daemon restart resumes edit-in-place instead of spawning a new card per step.
        state["flow_message_id"] = self.flow_message_id
        state["flow_replacement_attempted_for"] = self.flow_replacement_attempted_for
        state["flow_body"] = self.flow_body
        state["flow_scope"] = self.flow_scope
        with self.lock:
            queued = list(self.queued_telegram)
            pending = list(self.pending_telegram)
            active_mid = self.active_telegram_message_id
            state["followup_reply_message_id"] = self.followup_reply_message_id
        state["queued_telegram"] = [
            {"text": text, "message_id": int(message_id)} for text, message_id in queued
        ]
        state["pending_telegram"] = [
            {"text": text, "message_id": int(message_id)} for text, message_id in pending
        ]
        if active_mid > 0:
            state["active_telegram_message_id"] = active_mid
        else:
            state.pop("active_telegram_message_id", None)
        if self.fast_mode_state in FAST_MODE_NOTICE and identity is not None:
            state["fast_mode"] = {
                "state": self.fast_mode_state,
                "model_identity": self.fast_mode_identity,
                "session_path": identity.path,
                "dev": identity.dev,
                "ino": identity.ino,
            }
        else:
            state.pop("fast_mode", None)
        if self.pending_clear_watch:
            state["pending_clear_watch"] = dict(self.pending_clear_watch)
        else:
            state.pop("pending_clear_watch", None)
        state["midreport"] = {
            "slot": self.last_midreport_slot,
            "pending_slot": self.pending_midreport_slot,
            "note": self.last_midreport_note,
            "note_at": self.last_midreport_note_at,
            "prompt": self.midreport_prompt,
            "origin": str(self.current_origin or ""),
            "armed": bool(self.long_running_progress_armed),
            "session_path": identity.path,
            "dev": identity.dev,
            "ino": identity.ino,
        }
        if offset is not None:
            state["offset"] = offset
        if event_key:
            ring_push(state, event_key, self.config.state_ring_cap)
        write_json_atomic(self.config.state_path, state)
        self.bridge_state = state

    def set_copy_payload_pair_contract(self, prompt: str) -> None:
        contract = copy_payload_pair_contract(prompt)
        with self.lock:
            if self.bridge_state is None:
                return
            if contract:
                self.bridge_state["copy_payload_pair_contract"] = contract
                self.bridge_state.pop("last_copy_payload_pair_missing", None)
            else:
                self.bridge_state.pop("copy_payload_pair_contract", None)
        self.persist_state()

    def copy_payload_pair_contract_state(self) -> dict[str, Any] | None:
        with self.lock:
            if self.bridge_state is None:
                return None
            contract = self.bridge_state.get("copy_payload_pair_contract")
            return contract if isinstance(contract, dict) else None

    def record_copy_payload_pair_part(self, message: str) -> None:
        part = copy_payload_kind(message)
        if not part:
            return
        with self.lock:
            if self.bridge_state is None:
                return
            contract = self.bridge_state.get("copy_payload_pair_contract")
            if not isinstance(contract, dict):
                return
            sent = contract.get("sent")
            sent_list = [str(item) for item in sent] if isinstance(sent, list) else []
            if part not in sent_list:
                sent_list.append(part)
            contract["sent"] = sent_list
            self.bridge_state["copy_payload_pair_contract"] = contract
        self.persist_state()

    def request_incomplete_copy_payload_pair_repair_if_needed(self) -> bool:
        contract = self.copy_payload_pair_contract_state()
        if not contract:
            return False
        missing = copy_payload_pair_missing(contract)
        if not missing:
            with self.lock:
                if self.bridge_state is not None:
                    self.bridge_state.pop("copy_payload_pair_contract", None)
                    self.bridge_state.pop("last_copy_payload_pair_missing", None)
            self.persist_state()
            return False
        if contract.get("repair_requested"):
            return False
        if self.config.bridge_kill:
            log("SEND", "copy payload pair repair blocked by CRB_KILL=1")
            return False
        repair_prompt = copy_payload_pair_repair_prompt(missing)
        try:
            self.clear_and_paste_prompt(repair_prompt, "copy payload repair")
        except Exception as exc:  # noqa: BLE001
            log("SEND", f"copy payload pair repair inject failed: {exc}")
            return False
        with self.lock:
            if self.bridge_state is None:
                return True
            contract = self.bridge_state.get("copy_payload_pair_contract")
            if isinstance(contract, dict):
                contract["repair_requested"] = True
                contract["repair_missing"] = missing
                self.bridge_state["copy_payload_pair_contract"] = contract
                self.bridge_state["last_copy_payload_pair_missing"] = {
                    "missing": missing,
                    "prompt_sha256": str(contract.get("prompt_sha256") or ""),
                    "ts": int(time.time()),
                    "auto_repair_requested": True,
                }
        self.persist_state()
        return True

    def warn_incomplete_copy_payload_pair_if_needed(self) -> None:
        contract = self.copy_payload_pair_contract_state()
        if not contract:
            return
        missing = copy_payload_pair_missing(contract)
        if not missing:
            with self.lock:
                if self.bridge_state is not None:
                    self.bridge_state.pop("copy_payload_pair_contract", None)
                    self.bridge_state.pop("last_copy_payload_pair_missing", None)
            self.persist_state()
            return
        if contract.get("notified_missing"):
            return
        warning = copy_payload_pair_missing_warning(missing)
        if self.config.bridge_kill:
            log("SEND", "copy payload pair warning blocked by CRB_KILL=1")
            return
        if not self.telegram.send(warning):
            log("SEND", "copy payload pair warning failed")
            return
        with self.lock:
            if self.bridge_state is None:
                return
            contract = self.bridge_state.get("copy_payload_pair_contract")
            if isinstance(contract, dict):
                contract["notified_missing"] = True
                self.bridge_state["copy_payload_pair_contract"] = contract
                self.bridge_state["last_copy_payload_pair_missing"] = {
                    "missing": missing,
                    "prompt_sha256": str(contract.get("prompt_sha256") or ""),
                    "ts": int(time.time()),
                }
        self.persist_state()

    def process_line(
        self,
        line: str,
        line_start: int | None = None,
        line_end: int | None = None,
    ) -> bool:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            return True
        payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
        self.observe_choice_request(record)
        self.confirm_choice_answer(record)
        if record.get("type") == "event_msg" and payload.get("type") == "task_started":
            if self.bridge_state is not None:
                self.bridge_state["active_turn"] = {
                    "id": str(payload.get("turn_id") or ""),
                    "session_path": str(self.session_path or ""),
                }
            with self.typing_lock:
                turn_id = str(payload.get("turn_id") or "")
                self.native_typing_turn = (
                    (str(self.session_path), turn_id) if self.session_path and turn_id else None
                )
        elif record.get("type") == "event_msg" and payload.get("type") in {
            "task_complete", "turn_aborted"
        }:
            with self.typing_lock:
                ended_turn = (str(self.session_path or ""), str(payload.get("turn_id") or ""))
                if self.native_typing_turn == ended_turn:
                    self.native_typing_turn = None
        if getattr(self, "async_questions_lock", None) is not None and not self.config.bridge_kill:
            self.get_async_questions().observe(record, str(self.session_path or ""))
        event = extract_event(record)
        if not event:
            if line_end is not None:
                self.persist_state(line_end)
            return True
        kind, text = event
        if kind == "user":
            report_key = ("mac-report:" + hashlib.sha256(text.encode()).hexdigest()
                          if format_mac_report(text) is not None else "")
            if report_key and self.bridge_state and ring_contains(self.bridge_state, report_key):
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            # Some CLI versions emit both representations of the same input.
            # Do not reset the flow card or consume the Telegram match twice.
            source = str(record.get("type") or "")
            timestamp = parse_event_timestamp(record)
            record_id = jsonl_user_record_id(record)
            previous = getattr(self, "last_user_event", None)
            pair_sources = getattr(self, "last_user_pair_sources", set())
            duplicate = jsonl_user_pair_duplicate(
                previous,
                pair_sources,
                text,
                source,
                timestamp,
                record_id,
            )
            self.last_user_event = (text, source, timestamp, record_id)
            if duplicate:
                pair_sources.add(source)
                self.last_user_pair_sources = pair_sources
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            self.last_user_pair_sources = {source} if source else set()
            self.input_event_offset = line_start
            if self.handle_user_event(text) is False:
                return False
            if report_key:
                self.persist_state(event_key=report_key)
            if line_end is not None:
                self.persist_state(line_end)
            return True
        elif kind == "reasoning":
            key = event_dedup_key(record, kind, text)
            self.handle_reasoning_event(text, key)
            if line_end is not None:
                self.persist_state(line_end)
            return True
        elif kind == "progress":
            self.handle_public_progress(text)
            if not self.send_public_commentary(record, text):
                return False
            if line_end is not None:
                self.persist_state(line_end)
            return True
        elif kind == "flow":
            key = event_dedup_key(record, kind, text)
            self.handle_flow_event(text, key)
            if line_end is not None:
                self.persist_state(line_end)
            return True
        elif kind == "copy_payload":
            key = self.copy_payload_dedup_key_for_turn(text) or event_dedup_key(record, kind, text)
            if self.bridge_state and ring_contains(self.bridge_state, key):
                log("SEND", "skip duplicate copy payload")
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            if not self.handle_copy_payload_event(text):
                return False
            if line_end is not None:
                self.persist_state(line_end, key)
            return True
        elif kind in {"assistant", "completion"}:
            active_turn = (self.bridge_state or {}).get("active_turn") or {}
            turn_id = ""
            if active_turn.get("session_path") == str(self.session_path or ""):
                turn_id = str(active_turn.get("id") or "")
            if kind == "completion":
                completed_id = str(payload.get("turn_id") or "")
                if turn_id and completed_id and completed_id != turn_id:
                    if line_end is not None:
                        self.persist_state(line_end)
                    return True
                turn_id = completed_id or turn_id
            delivery_key = final_delivery_key(str(self.session_path or ""), turn_id, text)
            if delivery_key and self.bridge_state and ring_contains(self.bridge_state, delivery_key):
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            key = event_dedup_key(record, kind, text)
            copy_key = self.copy_payload_dedup_key_for_turn(text) if is_copy_payload_message(text) else ""
            if copy_key and self.bridge_state and ring_contains(self.bridge_state, copy_key):
                log("SEND", "skip duplicate copy payload final_answer")
                self.stop_repl_typing()
                self.stop_long_running_progress()
                self.stop_telegram_fallback()
                self.pending_reasoning_mirror = None
                for message in split_copy_payload_messages(text):
                    self.record_copy_payload_pair_part(message)
                if self.request_incomplete_copy_payload_pair_repair_if_needed():
                    if line_end is not None:
                        self.persist_state(line_end)
                    return True
                self.warn_incomplete_copy_payload_pair_if_needed()
                self.resolve_midreport_obligation("complete", "duplicate final already handled")
                self.finish_duplicate_final_turn()
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            if self.bridge_state and ring_contains(self.bridge_state, key):
                log("SEND", "skip duplicate final_answer")
                self.stop_repl_typing()
                self.stop_long_running_progress()
                self.stop_telegram_fallback()
                self.resolve_midreport_obligation("complete", "duplicate final already handled")
                self.finish_duplicate_final_turn()
                if line_end is not None:
                    self.persist_state(line_end)
                return True
            if not self.handle_assistant_event(text):
                return False
            if delivery_key:
                self.persist_state(event_key=delivery_key)
            if copy_key:
                self.persist_state(event_key=copy_key)
            if line_end is not None:
                self.persist_state(line_end, key)
            return True
        if line_end is not None:
            self.persist_state(line_end)
        return True

    def ensure_session_file(self) -> Path:
        try:
            return self._ensure_session_file_bound()
        finally:
            try:
                self.maybe_confirm_pending_clear()
            except Exception as exc:  # noqa: BLE001
                log("JSONL", f"clear watch confirm failed: {type(exc).__name__}")

    def _ensure_session_file_bound(self) -> Path:
        path = self.repl.session_file()
        if self.session_path != path:
            with self.typing_lock:
                self.native_typing_turn = None
            identity = session_identity(path)
            state = read_json(self.config.state_path)
            cursor = cursor_offset_for_state(state, identity)
            self.session_path = path
            self.voice_attach_recovery_until = time.monotonic() + 10
            self.choice_focus_request = None
            self.choice_focus_seen = set()
            self.recover_choice_request(path)
            self.session_identity = identity
            self.clear_midreport_recovery_candidate()
            if state:
                state["coord_ring"] = ring_values(state)
            self.bridge_state = state or bridge_state_default(identity)
            state_matches_session = self._state_matches_session(self.bridge_state, identity)
            if (not state or not state_matches_session) and getattr(self, "handoff_card", None):
                self.handoff_card.forget()
            with self.lock:
                live_queued = list(self.queued_telegram)
                live_pending = list(self.pending_telegram)
                self.active_telegram_prompt = (
                    str(self.bridge_state.get("active_telegram_prompt") or "")
                    if state_matches_session
                    else ""
                )
                self.active_telegram_message_id = (
                    int(self.bridge_state.get("active_telegram_message_id") or 0)
                    if state_matches_session
                    else 0
                )
                followup_id = int(self.bridge_state.get("followup_reply_message_id") or 0)
                self.followup_reply_message_id = (
                    followup_id if followup_id == self.active_telegram_message_id else 0
                )
                if self.active_telegram_prompt and state_matches_session:
                    self.midreport_recovery_prompt = self.active_telegram_prompt
                    self.midreport_recovery_message_id = self.active_telegram_message_id
                    self.midreport_recovery_session = (
                        identity.path,
                        int(identity.dev),
                        int(identity.ino),
                    )
                loaded_queued = load_telegram_inbox(self.bridge_state.get("queued_telegram"))
                loaded_pending = load_telegram_inbox(self.bridge_state.get("pending_telegram"))
                # Same-process /clear attach must not clobber a just-queued
                # current mid if persist has not flushed yet.
                self.queued_telegram = live_queued if live_queued else loaded_queued
                self.pending_telegram = live_pending if live_pending else loaded_pending
                disk_watch = self.bridge_state.get("pending_clear_watch")
                if not isinstance(self.pending_clear_watch, dict):
                    if (
                        isinstance(disk_watch, dict)
                        and self._clear_watch_key(disk_watch) == self._completed_clear_key
                    ):
                        self.pending_clear_watch = None
                    else:
                        self.pending_clear_watch = (
                            dict(disk_watch) if isinstance(disk_watch, dict) else None
                        )
                        if isinstance(self.pending_clear_watch, dict) and not self.pending_clear_watch.get("started_at"):
                            self.pending_clear_watch["started_at"] = float(self.now_fn())
                if self.active_telegram_message_id > 0 and self.active_telegram_prompt:
                    self.current_origin = "telegram"
                    self.suppress_until_user = False
            # persisted across restart (anti-fragmentation): resume the ⚙️ flow card so the
            # next tool step edits the existing card instead of sending a fresh one.
            self.flow_message_id = int(self.bridge_state.get("flow_message_id") or 0)
            self.flow_replacement_attempted_for = int(self.bridge_state.get("flow_replacement_attempted_for") or 0)
            self.flow_body = str(self.bridge_state.get("flow_body") or "")
            self.flow_scope = str(self.bridge_state.get("flow_scope") or "")
            self.fast_mode_state = None
            self.fast_mode_identity = ""
            self._fast_observe_pending = None
            self._fast_observe_pending_count = 0
            self._restore_fast_mode_from_state()
            self._restore_midreport_from_state()
            if cursor is not None:
                self.session_pos = cursor
                log("REPL", f"watching {path} from cursor {cursor}")
            else:
                self.session_pos = identity.size if self.config.start_at_end else 0
                log("REPL", f"watching {path}")
                if self.config.start_at_end:
                    self.backfill_cursorless_session(path, identity)
            self.restore_consumed_native_turn(path, state_matches_session)
            if cursor is None and self.config.start_at_end:
                self.bind_preexisting_session_user(path)
            self.persist_state(self.session_pos)
        if time.monotonic() < getattr(self, "voice_attach_recovery_until", 0):
            self.recover_attached_voice_card(path)
        # Run on every existing JSONL poll: a failed Telegram send must retry
        # even when the new session's path no longer changes.
        self.maybe_confirm_pending_clear()
        return path

    def restore_consumed_native_turn(self, path: Path, state_matches_session: bool) -> None:
        # /clear can attach at EOF after task_started has already been written.
        # Repair older persisted stale bindings too, without rewinding the inbox
        # cursor or retargeting an existing Stop token to a different turn.
        previous = self.bridge_state.get("active_turn") or {}
        turn_id = consumed_native_turn(path, self.session_pos)
        same_session = state_matches_session and previous.get("session_path") == str(path)
        recovered = previous if turn_id is None and same_session else {}
        if turn_id:
            recovered = {"id": turn_id, "session_path": str(path)}
        with self.flow_lock:
            if recovered != previous or not state_matches_session:
                self.close_flow_card("context_changed")
            self.bridge_state["active_turn"] = recovered

    def _latest_tail_user(self, events: list[JsonlEvent]) -> tuple[JsonlEvent | None, int]:
        latest = None
        latest_index = None
        for index, event in enumerate(events):
            if event.kind == "user" and (event.text or "").strip():
                latest = event
                latest_index = index
        if latest is None or latest_index is None:
            return None, 0
        later_assistants = 0
        for event in events[latest_index + 1 :]:
            if event.kind == "assistant" and (event.text or "").strip():
                later_assistants += 1
        return latest, later_assistants

    def _bind_unfinished_preexisting_user(self, latest: JsonlEvent) -> bool:
        text = latest.text
        queued_mid = self.consume_send_now_receipt(text, latest.start)
        pending_mid = self.consume_pending_match(text) if queued_mid is None else None
        if queued_mid is None and pending_mid is None:
            queued_mid = self.consume_queued_skip_stale_prefix(text)
        active_match = (
            pending_mid is None
            and queued_mid is None
            and self.active_telegram_message_id > 0
            and self.active_telegram_prompt_matches(text)
        )
        matched_mid = pending_mid if pending_mid is not None else queued_mid
        if matched_mid is None and not active_match:
            # Unique queued text is required to consume a mid. Ambiguous
            # same-body copies stay queued; unfinished attach still clears
            # leftover suppress without guessing identity.
            with self.lock:
                self.suppress_until_user = False
                self.last_user_event = (text, "attach", float(latest.timestamp or 0), "")
                self.last_user_pair_sources = set()
            self.current_origin = "terminal"
            log("JSONL", "session attach bound terminal-origin unfinished user")
            return True
        with self.lock:
            self.suppress_until_user = False
            self.last_user_event = (text, "attach", float(latest.timestamp or 0), "")
            self.last_user_pair_sources = set()
        if pending_mid is not None:
            self.current_origin = "telegram"
            if pending_mid > 0 and self.active_telegram_message_id <= 0:
                self.set_active_telegram_prompt(text, time.time(), pending_mid)
            log("JSONL", f"session attach bound telegram-origin pending mid={pending_mid}")
            self.begin_repl_typing()
            return True
        if queued_mid is not None:
            log("JSONL", f"session attach bound queued telegram-origin mid={queued_mid}")
            self.begin_telegram_prompt_tracking(
                text,
                message_id=queued_mid,
                expect_jsonl_echo=False,
            )
            self.begin_repl_typing()
            return True
        self.current_origin = "telegram"
        log("JSONL", "session attach bound active telegram-origin")
        self.begin_repl_typing()
        return True

    def recover_attached_voice_card(self, path: Path) -> None:
        try:
            events = read_tail_jsonl_events(path, self.config.tail_scan_bytes)
        except OSError:
            return
        latest, _ = self._latest_tail_user(events)
        if latest is None:
            return
        self.input_event_offset = latest.start
        if self.emit_sent_directive_card(latest.text, voice_only=True) is True:
            self.voice_attach_recovery_until = 0

    def bind_preexisting_session_user(self, path: Path) -> None:
        """Bind origin for an unfinished user already in a new jsonl at EOF attach.

        After /clear the watcher attaches at EOF. The injected prompt is already
        on disk, so handle_user_event never runs and suppress_until_user from the
        previous turn would swallow the later final_answer (T-260911-002 r25).
        Closed historical turns keep suppression and the active prompt.
        Matched voice receipts may emit their once-only input card on EOF attach.
        """
        try:
            events = read_tail_jsonl_events(path, self.config.tail_scan_bytes)
        except OSError as exc:
            log("JSONL", f"session attach user bind failed: {exc}")
            return
        self.recover_attached_voice_card(path)
        latest, later_assistants = self._latest_tail_user(events)
        if latest is None:
            log("JSONL", "session attach: no preexisting user to bind")
            return
        if later_assistants > 0:
            log("JSONL", "session attach: latest user already completed; leave suppress/origin")
            return
        self._bind_unfinished_preexisting_user(latest)

    def backfill_cursorless_session(self, path: Path, identity: SessionIdentity) -> None:
        if not self.config.backfill_enabled:
            log("BACKF", "disabled")
            return
        try:
            events = read_tail_jsonl_events(path, self.config.tail_scan_bytes)
        except OSError as exc:
            log("BACKF", f"scan failed: {exc}")
            return
        state = self.bridge_state or bridge_state_default(identity)
        candidates = eligible_backfill_events(
            events,
            state,
            time.time(),
            self.config.backfill_window_sec,
            self.config.backfill_max,
        )
        if not candidates:
            log("BACKF", "no eligible final_answer")
            return
        for event in candidates:
            copy_key = copy_payload_dedup_key(event.text) if is_copy_payload_message(event.text) else ""
            if copy_key and ring_contains(state, copy_key):
                log("BACKF", "skip duplicate copy payload final_answer")
                continue
            if ring_contains(state, event.key):
                continue
            log("BACKF", f"send final_answer at offset {event.start}")
            if not self.send_answer(event.text):
                self.session_pos = event.start
                log("BACKF", "send failed; retry from candidate offset")
                return
            if copy_key:
                ring_push(state, copy_key, self.config.state_ring_cap)
            ring_push(state, event.key, self.config.state_ring_cap)
            delivery_key = final_delivery_key(identity.path, event.turn_id, event.text)
            if delivery_key:
                ring_push(state, delivery_key, self.config.state_ring_cap)
        self.bridge_state = state
        self.session_pos = identity.size

    def jsonl_loop(self) -> None:
        while not self.stop_event.is_set():
            send_failed = False
            try:
                path = self.ensure_session_file()
                with path.open("r", encoding="utf-8", errors="replace") as f:
                    f.seek(self.session_pos)
                    while True:
                        line_start = f.tell()
                        line = f.readline()
                        if not line:
                            break
                        line_end = f.tell()
                        if not self.process_line(line, line_start, line_end):
                            self.session_pos = line_start
                            send_failed = True
                            break
                        self.session_pos = line_end
            except Exception as exc:  # noqa: BLE001
                if not (
                    not getattr(self.repl, "supports_pane_features", True)
                    and "session_unbound" in str(exc)
                ):
                    log("JSONL", f"watch error: {exc}")
            try:
                self.poll_side_replies()
            except Exception as exc:  # side support cannot stop the main mirror
                log("SIDE", f"reply monitor failed: {type(exc).__name__}")
            self.poll_directive_signals()
            # ⚙️ T-260727-104 — 여기가 침묵 구간이다(새 줄 없이 한 바퀴 돌았다).
            # 자체 시간 상한을 들고 있어 0.5초 tick 마다 불려도 실제 edit 은 45초에 1회다.
            self.maybe_heartbeat_flow_card()
            buttons = getattr(self, 'send_now_buttons', None)
            if buttons is not None:
                try:
                    buttons.poll()
                except Exception:
                    log('FLOW', 'send-now poll unavailable; bridge delivery continues')
            self.finish_pending_interrupt()
            time.sleep(jsonl_retry_sleep_seconds(self.telegram, send_failed=send_failed))

    def get_side_reply_mirror(self) -> SideReplyMirror:
        # Call under side_reply_lock; never hold the main turn lock for a send.
        if self.side_reply_mirror is None:
            path = self.config.state_path.with_name(self.config.state_path.stem + ".side.json")
            self.side_reply_mirror = SideReplyMirror(path, self.send_side_answer)
        return self.side_reply_mirror

    def send_side_answer(self, text: str, message_id: int) -> bool:
        if self.config.bridge_kill:
            return False
        # Do not borrow the main turn's origin, timers, attachment auto-scan,
        # flow card, or reply anchor. They may belong to an ongoing main turn.
        ok = bool(self.telegram.send(text, reply_to_message_id=message_id or None))
        log("SIDE", f"final reply {'sent' if ok else 'retry pending'} mid={message_id}")
        return ok

    def poll_side_replies(self) -> None:
        if not getattr(self.repl, "supports_pane_features", False):
            return
        now = time.monotonic()
        if now - self.last_side_poll_at < 1.0:
            return
        self.last_side_poll_at = now
        screen = self.repl.capture_screen(2000)
        if not is_side_screen(screen):
            return
        with self.side_reply_lock:
            mirror = self.get_side_reply_mirror()
            reply = latest_completed_side_reply(screen)
            if reply:
                # Recover only the visible answer's matching old inbox entry.
                # Never replay or discard the rest of the pre-upgrade queue.
                with self.lock:
                    candidates = list(self.pending_telegram) + list(self.queued_telegram)
                    if self.active_telegram_prompt and self.active_telegram_message_id:
                        candidates.append((self.active_telegram_prompt, self.active_telegram_message_id))
                matching = [(text, mid) for text, mid in candidates
                            if prompt_key(text) == prompt_key(reply.prompt)]
                if matching:
                    text, mid = matching[-1]
                    mirror.register(text, mid)
            delivered = mirror.poll(screen, str(self.session_path or ""))
        if delivered:
            with self.lock:
                self.queued_telegram = [(text, mid) for text, mid in self.queued_telegram if mid != delivered]
                self.pending_telegram = [(text, mid) for text, mid in self.pending_telegram if mid != delivered]
                self.persist_telegram_inbox()

    def handle_side_telegram_prompt(self, prompt: TelegramPrompt) -> bool:
        if not getattr(self.repl, "supports_pane_features", False):
            return False
        try:
            screen = self.repl.capture_screen(2000)
        except Exception as exc:
            log("SIDE", f"inbound pane check unavailable: {type(exc).__name__}")
            return False
        side_command = bool(re.match(r"^/(?:btw|side)(?:\s|$)", prompt.text.strip(), re.I))
        if not side_command and not is_side_screen(screen):
            return False
        # Other slash commands retain their existing command handlers.
        if is_codex_slash_command(prompt.text) and not side_command:
            return False
        with self.side_reply_lock:
            mirror = self.get_side_reply_mirror()
            mirror.register(prompt.text, int(prompt.message_id or 0), screen)
        try:
            self.clear_and_paste_prompt(prompt.text, "telegram side prompt")
            log("SIDE", f"prompt submitted mid={prompt.message_id}")
        except Exception as exc:
            with self.side_reply_lock:
                mirror.cancel(int(prompt.message_id or 0))
            log("SIDE", f"paste failed: {type(exc).__name__}")
            self.telegram.send(self.tr('보조 대화에 메시지를 전달하지 못했어. 다시 보내줘.'),
                               reply_to_message_id=prompt.message_id)
        return True

    def poll_directive_signals(self) -> None:
        # ⚙️ A2 (T-260630-22) — 수신노드 신호파일을 tail 해 '📥 받은 지시' 카드 렌더.
        # directive-received-ack.sh 가 노드주입 디렉티브 1건당 1줄(JSON) append 한다. 브릿지가
        # JSONL 만으론 노드주입 vs 사람 수동입력을 구분 못 하므로, 신뢰성 있는 ack 스크립트가
        # 남긴 신호만 카드화(수동입력 오미러 X). flow_mirror ON 한정. 시작 시 기존 엔트리는
        # 건너뛰고(END seek) 이후 새 append 만 emit. Non-fatal — 메시지 전달엔 영향 X.
        if not self.flow_mirror_active():
            return
        path = self.config.directive_signal_path
        if path is None:
            return
        try:
            if not path.exists():
                return
            size = path.stat().st_size
            if self.directive_signal_pos is None:
                self.directive_signal_pos = size  # 시작점 = END (기존 엔트리 skip)
                return
            if size < self.directive_signal_pos:
                self.directive_signal_pos = 0  # truncate/rotate 감지 → 처음부터
            with path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(self.directive_signal_pos)
                while True:
                    line = f.readline()
                    if not line:
                        break
                    self.directive_signal_pos = f.tell()
                    stripped = line.strip()
                    if stripped:
                        self.emit_directive_signal_card(stripped)
        except Exception as exc:  # noqa: BLE001
            log("JSONL", f"directive signal poll error (non-fatal): {exc}")

    def emit_directive_signal_card(self, line: str) -> None:
        # ⚙️ A2 받은-지시 카드 1장 emit. 신호 1줄(JSON {ts,from,gist}) → '📥 받은 지시'.
        # 새 bout 경계 → reset_flow_card() 로 flow 카드 묶음(받은지시→작업흐름→코덱스답) 리셋.
        if self.config.bridge_kill:
            return
        try:
            data = json.loads(line)
        except Exception:  # noqa: BLE001
            return
        body = format_ambient_directive(
            str(data.get("gist", "")),
            from_node=str(data.get("from", "")) or None,
            task=str(data.get("task", "")) or None,
            instruction_author=data.get("instruction_author"),
            delivery_program=data.get("delivery_program"),
        )
        if not body:
            return
        self.close_flow_card("context_changed")
        try:
            message_id = self.telegram.send_message_id(body, viewer=True)
            if message_id:
                # ⚙️ T-260630-48 phase2 — 받은지시 카드를 코덱스 답의 앵커로 보관.
                self.ambient_directive_message_id = message_id
                self.ambient_directive_body = body
                log("SEND", f"sent received-directive card mid={message_id}")
            else:
                self.ambient_directive_message_id = 0
                self.ambient_directive_body = ""
                log("SEND", "received-directive card failed")
        except Exception as exc:  # noqa: BLE001
            log("SEND", f"received-directive card send failed (non-fatal): {exc}")

    def repl_interrupted(self) -> bool:
        """True if codex aborted the turn (interrupt/error marker at pane bottom).

        Only the last few non-empty lines are inspected so a stale marker still
        sitting in scrollback from an OLD error does not falsely trip detection.
        """
        if not getattr(self.repl, "supports_pane_features", True):
            return False
        try:
            screen = self.repl.capture_screen(15)
        except Exception:  # noqa: BLE001
            return False
        return repl_typing_stop_signal_from_screen(screen) == "interrupt"

    def repl_typing_stop_signal(self) -> str:
        if not getattr(self.repl, "supports_pane_features", True):
            return ""
        try:
            screen = self.repl.capture_screen(15)
        except Exception:  # noqa: BLE001
            return "capture_error"
        return repl_typing_stop_signal_from_screen(screen)

    def abort_typing_on_interrupt(self, owner: threading.Event, signal: str = "interrupt") -> None:
        """Stop screen activity, leaving the JSONL consumer time to deliver a final.

        Guarded by a turn token (the loop's own stop_event): if a newer turn has
        already taken over typing, do nothing — never wipe a live turn's state.
        """
        with self.typing_lock:
            if self.repl_typing_stop is not owner:
                return
            self.repl_typing_stop = None
            self.native_typing_turn = None
        self.stop_long_running_progress(disarm=signal != "capture_error")
        self.stop_telegram_fallback()
        if signal == "capture_error":
            log("TYPE", "pane unavailable -> typing stopped; JSONL delivery retained")
            return
        lost_prompt = self.active_prompt_for_recovery()
        self.pending_interrupt_notice = {
            "prompt": lost_prompt,
            "started_at": self.active_prompt_started_at_for_recovery(),
            "session_path": str(self.session_path or ""),
            "after": time.monotonic() + 10.0,
        } if lost_prompt else None
        log("TYPE", "interrupt marker -> typing stopped; awaiting final records")

    def finish_pending_interrupt(self) -> None:
        """Run after the JSONL drain so a late final wins over an error notice."""
        pending = self.pending_interrupt_notice
        if not pending:
            return
        if (
            pending["session_path"] != str(self.session_path or "")
            or pending["prompt"] != self.active_prompt_for_recovery()
            or pending["started_at"] != self.active_prompt_started_at_for_recovery()
            or self.has_repl_typing()
            or self.repl_is_working()
        ):
            self.pending_interrupt_notice = None
            return
        if time.monotonic() < pending["after"]:
            return
        try:
            if self.session_path and self.session_path.stat().st_size > self.session_pos:
                return
        except OSError:
            return
        self.pending_interrupt_notice = None
        self.resolve_midreport_obligation("blocked", "codex turn ended without a final answer")
        self.close_flow_card("interrupt")
        self.clear_active_telegram_prompt()
        self.telegram.send(_flow_progress.recovery_notice("interrupt", tr=self.tr))
        log("TYPE", "interrupt confirmed after JSONL drain; no completed answer")


    def start_typing_loop(
        self, max_seconds: int | None = None, watch_interrupt: bool = False
    ) -> threading.Event:
        stop_event = threading.Event()
        activity_frames, activity_reply_to = self.eye_activity_context()
        deadline = time.monotonic() + max_seconds if max_seconds else None

        def watch_screen() -> None:
            nonlocal deadline
            # Screen capture and flow delivery can block on UI/network I/O.
            # Keep them off the sendChatAction clock and stop stale observers.
            interrupt_hits = 0
            capture_error_hits = 0
            checks = 0
            if stop_event.wait(1.0):
                return
            while not stop_event.is_set():
                self.poll_flow_mirror_screen()
                if stop_event.is_set():
                    return
                checks += 1
                if checks % 2 == 0:
                    signal = self.repl_typing_stop_signal()
                    if stop_event.is_set():
                        return
                    if signal == "alive" and max_seconds:
                        # Fresh working-screen evidence renews the bounded
                        # lease without putting screen I/O on the typing clock.
                        deadline = time.monotonic() + max_seconds
                    abort, interrupt_hits, capture_error_hits = update_typing_watch_hits(
                        signal, interrupt_hits, capture_error_hits,
                    )
                    if abort:
                        self.abort_typing_on_interrupt(stop_event, signal)
                        stop_event.set()
                        return
                if stop_event.wait(4.0):
                    return

        def loop() -> None:
            start_eye_activity_loop(self.telegram, stop_event, activity_frames, activity_reply_to)
            pulse_count = 0
            last_ok: bool | None = None
            while not stop_event.is_set():
                if deadline is not None and time.monotonic() >= deadline:
                    break
                pulse_count += 1
                pulse_started = time.monotonic()
                try:
                    ok = self.telegram.send_typing()
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    log("TGERR", f"sendChatAction raised: {exc}")
                if pulse_count == 1:
                    log("TYPE", "pulse ok" if ok else "pulse failed")
                elif not ok and last_ok is not False:
                    log("TYPE", "pulse failed")
                elif ok and last_ok is False:
                    log("TYPE", "pulse recovered")
                last_ok = ok
                elapsed = time.monotonic() - pulse_started
                # Cadence is measured from pulse start; the helper adds any
                # server cooldown still remaining at this point.
                wait_seconds = typing_pulse_wait_seconds(
                    self.telegram, pulse_count,
                    idle_first=max(0.0, 1.0 - elapsed),
                    idle_later=max(0.0, 4.0 - elapsed),
                )
                # A zero cadence wait means the request already used this interval,
                # so refresh immediately. Only the typing deadline ends the loop.
                if deadline is not None and time.monotonic() >= deadline:
                    break
                if wait_seconds <= 0:
                    continue
                if deadline is not None:
                    wait_seconds = min(wait_seconds, max(0.0, deadline - time.monotonic()))
                    if wait_seconds <= 0:
                        break
                stop_event.wait(wait_seconds)
            stop_event.set()

        if watch_interrupt:
            threading.Thread(target=watch_screen, daemon=True, name="crb-typing-watch").start()
        threading.Thread(target=loop, daemon=True, name="crb-typing").start()
        return stop_event

    def eye_activity_context(self) -> tuple[list[str], int]:
        chat_id = getattr(self.config, "chat_id", getattr(self.telegram, "chat_id", ""))
        surface = "aniki_dm" if is_private_chat_id(chat_id) else "mesh_group"
        enabled = bool(getattr(self.config, "activity_eyes_enabled", False))
        with self.lock:
            origin = self.current_origin
            prompt = self.active_telegram_prompt
            message_id = self.active_telegram_message_id
        return codex_activity_indicator_context(
            "응답 처리 중",
            enabled,
            surface,
            origin,
            prompt,
            int(message_id or 0),
        )

    def has_repl_typing(self) -> bool:
        with self.typing_lock:
            return self.repl_typing_stop is not None and not self.repl_typing_stop.is_set()

    def has_long_running_progress(self) -> bool:
        with self.long_running_progress_lock:
            return self.long_running_progress_stop is not None

    def begin_repl_typing(self) -> None:
        with self.typing_lock:
            if self.repl_typing_stop:
                self.repl_typing_stop.set()
                log("TYPE", "restart")
            else:
                log("TYPE", "start")
            self.repl_typing_stop = self.start_typing_loop(
                self.config.typing_max_seconds, watch_interrupt=True
            )

    def stop_repl_typing(self, *, preserve_native_turn: bool = False) -> bool:
        with self.typing_lock:
            # Check under the same lock as stop, so a just-consumed native start
            # cannot be discarded by a liveness poll based on an older screen.
            if (
                preserve_native_turn
                and self.native_typing_turn
                and self.native_typing_turn[0] == str(self.session_path or "")
            ):
                return False
            self.native_typing_turn = None
            if self.repl_typing_stop:
                self.repl_typing_stop.set()
                self.repl_typing_stop = None
                log("TYPE", "stop")
                return True
            return False

    def set_active_telegram_prompt(
        self,
        prompt: str,
        started_at: float | None = None,
        message_id: int | None = None,
    ) -> None:
        prompt = normalize_prompt(prompt)
        with self.lock:
            if prompt != self.active_telegram_prompt or (
                message_id is not None and message_id != self.active_telegram_message_id
            ):
                self.followup_reply_message_id = 0
            self.active_telegram_prompt = prompt
            if started_at is not None:
                self.active_telegram_prompt_started_at = started_at if prompt else 0.0
            if message_id is not None:
                self.active_telegram_message_id = int(message_id or 0) if prompt else 0
            if self.bridge_state is not None:
                if prompt:
                    self.bridge_state["active_telegram_prompt"] = prompt
                    if started_at is not None:
                        self.bridge_state["active_telegram_prompt_started_at"] = started_at
                    if self.active_telegram_message_id > 0:
                        self.bridge_state["active_telegram_message_id"] = self.active_telegram_message_id
                    else:
                        self.bridge_state.pop("active_telegram_message_id", None)
                else:
                    self.bridge_state.pop("active_telegram_prompt", None)
                    self.bridge_state.pop("active_telegram_prompt_started_at", None)
                    self.bridge_state.pop("active_telegram_message_id", None)
        self.persist_state()

    def clear_midreport_recovery_candidate(self) -> None:
        with self.lock:
            self.midreport_recovery_prompt = ""
            self.midreport_recovery_message_id = 0
            self.midreport_recovery_session = None

    @staticmethod
    def _state_matches_session(state: dict[str, Any], identity: SessionIdentity) -> bool:
        try:
            return (
                str(state.get("session_path") or "") == identity.path
                and int(state.get("dev")) == int(identity.dev)
                and int(state.get("ino")) == int(identity.ino)
            )
        except (TypeError, ValueError):
            return False

    def clear_active_telegram_prompt(self, *, preserve_midreport_recovery: bool = False) -> None:
        if not preserve_midreport_recovery:
            self.clear_midreport_recovery_candidate()
        self.set_active_telegram_prompt("", 0.0, 0)

    def active_prompt_for_recovery(self) -> str:
        with self.lock:
            prompt = self.active_telegram_prompt
            if not prompt and self.bridge_state is not None:
                prompt = str(self.bridge_state.get("active_telegram_prompt") or "")
        return normalize_prompt(prompt)

    def active_prompt_started_at_for_recovery(self) -> float:
        with self.lock:
            started_at = self.active_telegram_prompt_started_at
            if started_at <= 0 and self.bridge_state is not None:
                try:
                    started_at = float(self.bridge_state.get("active_telegram_prompt_started_at") or 0)
                except (TypeError, ValueError):
                    started_at = 0.0
        return started_at

    def startup_recovery_has_recent_active_prompt(self, prompt: str) -> bool:
        if not prompt:
            return False
        started_at = self.active_prompt_started_at_for_recovery()
        if started_at <= 0:
            return False
        max_age = max(30.0, float(getattr(self.config, "typing_max_seconds", 0) or 0))
        return time.time() - started_at <= max_age

    def copy_payload_dedup_key_for_turn(self, text: str) -> str:
        return copy_payload_dedup_key(text, self.active_prompt_for_recovery())

    def begin_telegram_prompt_tracking(
        self,
        prompt: str,
        message_id: int | None = None,
        *,
        expect_jsonl_echo: bool = True,
    ) -> None:
        if expect_jsonl_echo:
            self.add_pending_telegram(prompt, message_id)
        started_at = time.time()
        with self.midreport_lock:
            with self.lock:
                self.current_origin = "telegram"
                self.suppress_until_user = False
                self.last_public_progress = ""
                self.last_midreport_progress = ""
                self.last_midreport_note = ""
                self.pending_midreport_slot = ""
                self.midreport_prompt = normalize_prompt(prompt)
                self.long_running_progress_armed = True
                self.telegram_fallback_sent = False
            self.close_flow_card("context_changed")
        self.set_active_telegram_prompt(prompt, started_at, message_id or 0)
        if not expect_jsonl_echo:
            with self.lock:
                self.followup_reply_message_id = int(message_id or 0)
            self.persist_state()
        self.prime_flow_screen_snapshot()
        self.set_copy_payload_pair_contract(prompt)
        self.start_telegram_fallback(prompt)
        self.start_long_running_progress(prompt)

    def begin_long_running_telegram_prompt(self, prompt: str, message_id: int | None = None) -> None:
        self.begin_telegram_prompt_tracking(prompt, message_id=message_id)

    def start_long_running_progress(self, prompt: str) -> None:
        # Replacing a live timer is not a turn close; keep the in-process arm.
        self.stop_long_running_progress(disarm=False)
        interval = int(getattr(self.config, "long_running_progress_seconds", 0) or 0)
        if interval <= 0:
            return
        stop_event = threading.Event()
        started = time.monotonic()
        expected = normalize_prompt(prompt)
        with self.lock:
            self.midreport_prompt = expected

        def loop() -> None:
            retry_wait = 5.0
            while not stop_event.is_set():
                elapsed = time.monotonic() - started
                if self.abort_lost_native_turn(prompt, elapsed):
                    return
                result, wait = self.run_midreport_timer_tick(prompt, elapsed)
                if result == "inactive":
                    log("PROG", "active prompt gone -> long-running progress self-stop")
                    return
                if result == "sent":
                    retry_wait = 5.0
                elif result == "send_failed":
                    retry_wait = 5.0
                    if stop_event.wait(min(15.0, retry_wait)):
                        return
                    continue
                if stop_event.wait(min(max(wait, 0.05), retry_wait)):
                    return

        with self.long_running_progress_lock:
            self.long_running_progress_stop = stop_event
        threading.Thread(target=loop, daemon=True, name="crb-long-progress").start()

    def midreport_turn_active(self, expected: str) -> bool:
        expected = normalize_prompt(expected)
        if not expected:
            return False
        if self.active_prompt_for_recovery() == expected:
            return True
        with self.lock:
            origin = self.current_origin
            scope = normalize_prompt(self.current_flow_scope or self.midreport_prompt)
            armed = self.long_running_progress_armed
        return bool(armed and origin == "terminal" and scope == expected)

    def run_midreport_timer_tick(self, prompt: str, elapsed_seconds: float) -> tuple[str, float]:
        expected = normalize_prompt(prompt)
        if not self.midreport_turn_active(expected):
            return "inactive", 1.0
        # Keep the timer/lost-turn watchdog alive while suppressing periodic recap cards.
        if not getattr(self.config, "scheduled_midreport", False):
            return "disabled", 60.0
        now = float(self.now_fn())
        with self.lock:
            last_slot = self.last_midreport_slot
            pending = self.pending_midreport_slot
        due, slot_id, wait = kst_midreport_due(now, last_slot, pending)
        if not due:
            return "wait", wait
        return self.send_kst_midreport(prompt, elapsed_seconds, slot_id), wait

    def send_kst_midreport(self, prompt: str, elapsed_seconds: float, slot_id: str) -> str:
        expected = normalize_prompt(prompt)
        with self.midreport_lock:
            if not self.midreport_turn_active(expected):
                return "inactive"
            if slot_id and slot_id == self.last_midreport_slot:
                return "unchanged"
            if self._midreport_prompt_candidate() not in ("", expected):
                return "inactive"
            message, progress = self.long_running_progress_update(
                prompt, elapsed_seconds, public_only=True
            )
            if not self.midreport_turn_active(expected) or self._midreport_prompt_candidate() not in (
                "",
                expected,
            ):
                return "inactive"
            unchanged = (not progress) or progress == self.last_midreport_progress or not message
            log("PROG", f"send kst midreport slot={slot_id} unchanged={unchanged}")
            if unchanged:
                self.last_midreport_slot = slot_id
                self.pending_midreport_slot = ""
                self.persist_state()
                return "unchanged"
            try:
                ok = self.telegram.send(message)
            except Exception as exc:  # noqa: BLE001
                log("PROG", f"send exception: {exc}")
                self.pending_midreport_slot = slot_id
                self.persist_state()
                return "send_failed"
            if not ok:
                log("PROG", "send failed")
                self.pending_midreport_slot = slot_id
                self.persist_state()
                return "send_failed"
            self.mark_long_running_progress_sent(progress)
            self.last_midreport_slot = slot_id
            self.pending_midreport_slot = ""
            self.persist_state()
            self.record_midreport_obligation(prompt, elapsed_seconds, message)
            return "sent"

    def _midreport_session_matches(self, blob: dict[str, Any]) -> bool:
        identity = self.session_identity
        if identity is None:
            return False
        try:
            return (
                str(blob.get("session_path") or "") == str(identity.path)
                and int(blob.get("dev")) == int(identity.dev)
                and int(blob.get("ino")) == int(identity.ino)
            )
        except (TypeError, ValueError):
            return False

    def _midreport_prompt_candidate(self) -> str:
        return (
            self.active_prompt_for_recovery()
            or normalize_prompt(self.current_flow_scope)
            or normalize_prompt(self.flow_scope)
        )

    def _midreport_live_turn_evidence(self) -> bool:
        if self.last_midreport_note:
            return True
        prompt = self._midreport_prompt_candidate()
        if not prompt:
            return False
        if self.repl_is_working():
            return True
        return bool(self.has_repl_typing())

    def _arm_midreport_from_live_turn_if_needed(self) -> None:
        prompt = self._midreport_prompt_candidate()
        if not prompt or not self._midreport_live_turn_evidence():
            return
        self.midreport_prompt = prompt
        self.long_running_progress_armed = True
        if not self.current_origin:
            self.current_origin = "telegram" if self.active_prompt_for_recovery() else "terminal"
        if self.current_origin == "terminal" and not self.current_flow_scope:
            self.current_flow_scope = prompt
        self.start_long_running_progress(prompt)

    def _restore_midreport_from_state(self) -> None:
        blob = (self.bridge_state or {}).get("midreport")
        if not isinstance(blob, dict) or not self._midreport_session_matches(blob):
            self._arm_midreport_from_live_turn_if_needed()
            return
        self.last_midreport_slot = str(blob.get("slot") or "")
        self.pending_midreport_slot = str(blob.get("pending_slot") or "")
        self.last_midreport_note = str(blob.get("note") or "")
        try:
            self.last_midreport_note_at = float(blob.get("note_at") or 0.0)
        except (TypeError, ValueError):
            self.last_midreport_note_at = 0.0
        self.midreport_prompt = str(blob.get("prompt") or "")
        origin = str(blob.get("origin") or "")
        if origin:
            self.current_origin = origin
        if origin == "terminal" and self.midreport_prompt and not self.current_flow_scope:
            self.current_flow_scope = self.midreport_prompt
        armed = bool(blob.get("armed"))
        if not armed or not self.midreport_prompt or not self._midreport_live_turn_evidence():
            self.long_running_progress_armed = False
            return
        self.long_running_progress_armed = True
        self.start_long_running_progress(self.midreport_prompt)

    def record_poll_heartbeat(self, *, force: bool = False) -> None:
        """Persist a metadata-only heartbeat for the Windows watchdog."""

        if getattr(self.repl, "supports_pane_features", True):
            return
        path = getattr(self.config, "poll_heartbeat_file", None)
        if not isinstance(path, Path):
            return
        now = time.time()
        with self.poll_heartbeat_lock:
            if not force and now - self.last_poll_heartbeat_at < 10.0:
                return
            try:
                write_text_atomic(path, f"{int(now)}\n")
            except OSError as exc:
                log("TG", f"poll heartbeat write failed: {exc}")
                return
            self.last_poll_heartbeat_at = now

    def recover_native_transport_after_turn_loss(self, *, force: bool = False) -> bool:
        """Rebind a native host without stopping the Telegram polling loop."""

        if getattr(self.repl, "supports_pane_features", True):
            return True
        with self.native_recovery_lock:
            if not force and not self.native_recovery_pending:
                return True
            now = time.monotonic()
            if not force and now < self.native_recovery_retry_at:
                return False
            self.native_recovery_retry_at = now + 5.0
            rebind = getattr(self.repl, "rebind", None)
            if not callable(rebind):
                self.native_recovery_pending = True
                log("REPL", "native turn-loss recovery unavailable: transport cannot rebind")
                return False
            try:
                changed = bool(rebind())
                self.repl.verify()
            except Exception as exc:  # noqa: BLE001
                self.native_recovery_pending = True
                log("REPL", f"native turn-loss rebind pending: {exc}")
                return False
            self.native_recovery_pending = False
            self.native_recovery_retry_at = 0.0
            log("REPL", f"native turn-loss rebind complete changed={changed}")
        self.record_poll_heartbeat(force=True)
        return True

    def native_turn_loss_reason(self, elapsed_seconds: float) -> str:
        """Native ConPTY has no pane busy marker, so a lost turn (host
        restart, unbound or hijacked session) would heartbeat forever unless
        the bridge gives up. Return a reason when the turn is provably lost."""

        if getattr(self.repl, "supports_pane_features", True):
            return ""
        cutoff = int(getattr(self.config, "native_turn_stale_seconds", 0) or 0)
        if cutoff <= 0:
            return ""
        try:
            self.repl.verify()
        except Exception as exc:  # noqa: BLE001
            return f"host generation changed or unreachable ({exc})"
        if elapsed_seconds < cutoff:
            return ""
        try:
            session = self.repl.session_file()
        except Exception as exc:  # noqa: BLE001
            return f"session unbound for {int(elapsed_seconds)}s ({exc})"
        try:
            idle = time.time() - session.stat().st_mtime
        except OSError as exc:
            return f"session file unreadable ({exc})"
        if idle >= cutoff:
            return f"session idle for {int(idle)}s during an active turn"
        return ""

    def abort_lost_native_turn(self, prompt: str, elapsed_seconds: float) -> bool:
        reason = self.native_turn_loss_reason(elapsed_seconds)
        if not reason:
            return False
        log("PROG", f"abort lost native turn: {reason}")
        summary = format_progress_summary(prompt, 80)
        self.telegram.send(
            f"⚠️ Turn lost — {reason}. I can no longer deliver the answer for '{summary}' "
            "and am releasing the wait. Send it again to start a fresh turn."
        )
        self.stop_repl_typing()
        self.stop_telegram_fallback()
        self.resolve_midreport_obligation("blocked", f"native turn lost: {reason}")
        self.finish_duplicate_final_turn()
        with self.long_running_progress_lock:
            self.long_running_progress_stop = None
        with self.lock:
            self.long_running_progress_armed = False
        self.recover_native_transport_after_turn_loss(force=True)
        return True

    def start_telegram_fallback(self, prompt: str) -> None:
        self.stop_telegram_fallback()
        interval = int(getattr(self.config, "telegram_fallback_seconds", 0) or 0)
        if interval <= 0:
            return
        stop_event = threading.Event()

        def loop() -> None:
            if stop_event.wait(interval):
                return
            self.send_telegram_fallback(prompt, float(interval))

        with self.telegram_fallback_lock:
            self.telegram_fallback_stop = stop_event
        threading.Thread(target=loop, daemon=True, name="crb-telegram-fallback").start()

    def mark_telegram_fallback_sent(self) -> None:
        with self.lock:
            self.telegram_fallback_sent = True
        self.stop_telegram_fallback()

    def send_telegram_fallback(self, prompt: str, elapsed_seconds: float) -> None:
        prompt = normalize_prompt(prompt)
        with self.lock:
            active = normalize_prompt(self.active_telegram_prompt)
            if (
                self.telegram_fallback_sent
                or self.suppress_until_user
                or self.current_origin != "telegram"
                or not active
                or active != prompt
            ):
                return
        if self.config.bridge_kill:
            log("PROG", "telegram fallback blocked by CRB_KILL=1")
            return
        message, progress = self.long_running_progress_update(prompt, elapsed_seconds)
        if not message:
            log("PROG", "skip telegram fallback: no new shareable progress")
            return
        with self.lock:
            active = normalize_prompt(self.active_telegram_prompt)
            if (
                self.telegram_fallback_sent
                or self.suppress_until_user
                or self.current_origin != "telegram"
                or not active
                or active != prompt
            ):
                return
            self.telegram_fallback_sent = True
        log("PROG", f"send telegram fallback after {int(elapsed_seconds)}s")
        if self.telegram.send(message):
            self.mark_long_running_progress_sent(progress)
            self.record_midreport_obligation(prompt, elapsed_seconds, message)
        else:
            log("PROG", "telegram fallback send failed")

    def current_task_id(self, prompt: str) -> str:
        # Bind the progress card to this turn's prompt only. A leftover
        # state_dir/current-task file is another job and mislabels the card
        # (T-260908-048 17:37 T-260908-053 on an unrelated RCA prompt).
        return extract_task_id(prompt)

    def record_midreport_obligation(
        self,
        prompt: str,
        elapsed_seconds: float,
        message: str,
    ) -> None:
        prompt = normalize_prompt(prompt)
        if not prompt:
            return
        run_midreport_obligation(
            [
                "record",
                "--source",
                "codex-progress",
                "--node",
                self.config.node,
                "--task",
                self.current_task_id(prompt),
                "--title",
                "중간보고",
                "--detail",
                f"elapsed={int(elapsed_seconds)}s prompt={format_progress_summary(prompt, 120)}\n{message}",
            ]
        )

    def resolve_midreport_obligation(self, status: str, title: str) -> None:
        with self.lock:
            if self.current_origin == "terminal":
                return
        prompt = self.active_prompt_for_recovery()
        if not prompt:
            return
        run_midreport_obligation(
            [
                "resolve",
                "--source",
                "codex-progress",
                "--node",
                self.config.node,
                "--task",
                self.current_task_id(prompt),
                "--status",
                status,
                "--title",
                title,
                "--detail",
                f"prompt={format_progress_summary(prompt, 120)}",
            ]
        )

    def long_running_progress_update(
        self, prompt: str, elapsed_seconds: float, *, public_only: bool = False
    ) -> tuple[str, str]:
        with self.lock:
            recent_progress = self.last_midreport_note
            if not public_only and not recent_progress:
                recent_progress = self.last_public_progress
            last_sent = self.last_midreport_progress
            note_at = self.last_midreport_note_at
        unchanged = (not recent_progress) or recent_progress == last_sent
        checked = kst_now(float(self.now_fn())).strftime("%H:%M")
        note_when = kst_now(note_at).strftime("%H:%M") if note_at else ""
        if unchanged:
            return "", ""
        return (
            format_long_running_progress_message(
                prompt,
                elapsed_seconds,
                task_id=self.current_task_id(prompt),
                recent_progress=recent_progress,
                checked_at=checked,
                note_at=note_when,
                unchanged=False,
            ),
            recent_progress,
        )

    def long_running_progress_message(self, prompt: str, elapsed_seconds: float) -> str:
        return self.long_running_progress_update(prompt, elapsed_seconds)[0]

    def mark_long_running_progress_sent(self, progress: str) -> None:
        with self.lock:
            self.last_midreport_progress = progress

    def stop_long_running_progress(self, *, disarm: bool = True) -> None:
        with self.long_running_progress_lock:
            stop_event = self.long_running_progress_stop
            self.long_running_progress_stop = None
        if disarm:
            with self.midreport_lock:
                with self.lock:
                    self.long_running_progress_armed = False
                self.persist_state()
        if stop_event:
            stop_event.set()
            log("PROG", "stop")

    def stop_telegram_fallback(self) -> None:
        with self.telegram_fallback_lock:
            stop_event = self.telegram_fallback_stop
            self.telegram_fallback_stop = None
        if stop_event:
            stop_event.set()

    def repl_is_working(self) -> bool:
        if not getattr(self.repl, "supports_pane_features", True):
            return False
        try:
            capture_visible = getattr(self.repl, "capture_visible_screen", None)
            screen = (capture_visible() if callable(capture_visible)
                      else self.repl.capture_screen(60))
        except Exception as exc:  # noqa: BLE001
            log("LIVE", f"pane capture failed: {exc}")
            return False
        if not screen_has_repl_busy_marker(screen):
            return False
        if self.completed_turn_blocks_liveness_recovery(self.active_prompt_for_recovery()):
            # Final delivery already settled this turn. Stale queued chrome and
            # answer text must not block /clear or steer a new idle input.
            # A new native Working row still wins before its JSONL is consumed.
            lines = [line.strip() for line in clean_pane_lines(screen) if line.strip()][-20:]
            return any(REPL_WORKING_STATUS_RE.fullmatch(line) for line in lines)
        return True

    def recover_repl_liveness(self, reason: str = "poll") -> bool:
        repl_working = self.repl_is_working()
        prompt = self.active_prompt_for_recovery()
        if reason == "startup" and (
            not repl_working or not self.startup_recovery_has_recent_active_prompt(prompt)
        ):
            log("LIVE", "skip startup stale typing recovery")
            self.clear_active_telegram_prompt(preserve_midreport_recovery=True)
            return False
        if not repl_working:
            if (
                self.has_repl_typing()
                and not prompt
                and not self.has_recent_repl_activity()
            ):
                if self.stop_repl_typing(preserve_native_turn=True):
                    log("LIVE", f"idle -> stop recovered typing ({reason})")
                    return True
            return False
        if self.completed_turn_blocks_liveness_recovery(prompt):
            log("LIVE", f"skip stale typing recovery ({reason})")
            return False
        recovered = False
        if not self.has_repl_typing():
            log("LIVE", f"recover typing ({reason})")
            self.begin_repl_typing()
            recovered = True
        if prompt and not self.has_long_running_progress():
            with self.lock:
                progress_armed = self.long_running_progress_armed
            if progress_armed:
                log("LIVE", f"recover progress ({reason})")
                self.start_long_running_progress(prompt)
                recovered = True
        return recovered

    def liveness_loop(self) -> None:
        interval = int(getattr(self.config, "typing_liveness_seconds", 0) or 0)
        if interval <= 0:
            return
        while not self.stop_event.wait(interval):
            self.recover_repl_liveness()

    def handle_status_command(self, text: str) -> bool:
        context_only = is_context_command(text)
        if not (context_only or is_status_command(text)):
            return False
        if not getattr(self.repl, "supports_pane_features", True):
            self.telegram.send(
                self.tr('native ConPTY P0에서는 화면 기반 /status·/context를 아직 지원하지 않습니다. 프롬프트 주입과 JSONL 답변 미러만 사용해 주세요.')
            )
            return True
        label = "context" if context_only else "status"
        log("TG", f"{label} -> {'Codex footer' if context_only else 'Codex REPL live capture'}")
        self.begin_repl_typing()

        def capture_live_status() -> str:
            try:
                self.clear_and_paste_prompt("/status", label)
                time.sleep(1.0)
                return self.repl.capture_screen(120)
            finally:
                self.clear_composer_before_telegram_input(f"{label} capture")

        try:
            # /status must render the live TUI limit bars on every node. A visible
            # footer is only a safe shortcut for /context, which needs one value.
            answer = ""
            if context_only:
                screen = self.repl.capture_screen(30)
                answer = extract_codex_footer_context_text(screen)
            if not answer:
                if context_only:
                    log("TG", "context footer unavailable -> Codex REPL fallback")
                wide_context = getattr(self.repl, "temporary_window_width", None)
                if callable(wide_context):
                    with wide_context(STATUS_WIDE_CAPTURE_COLUMNS):
                        screen = capture_live_status()
                else:
                    screen = capture_live_status()
                answer = (
                    extract_codex_context_text(screen)
                    if context_only
                    else extract_codex_status_text(screen)
                )
            if context_only:
                self.telegram.send(answer)
            else:
                self.telegram.send_restart_button(
                    answer,
                    f"{BRIDGE_RESTART_CALLBACK_PREFIX}:{self.config.node}",
                )
        except Exception as exc:  # noqa: BLE001
            log("REPL", f"{label} failed: {exc}")
            self.telegram.send(self.tr("codex {label} failed: {detail}", label=label, detail=exc))
        finally:
            self.stop_repl_typing()
        return True

    def clear_and_paste_prompt(self, prompt: str, label: str = "telegram input") -> None:
        if label.startswith("telegram"):
            prompt = with_suggested_generation_instruction(prompt)
        if not is_codex_slash_command(prompt) and self.repl_is_working():
            self.paste_prompt_without_clearing_composer(prompt, label)
            return
        replace_prompt = getattr(self.repl, "replace_prompt", None)
        if callable(replace_prompt):
            replace_prompt(prompt)
            log("REPL", f"cleared composer before {label}")
            self.needs_composer_clear = False
            return
        composer_lock = getattr(self.repl, "composer_lock", None)
        clear_unlocked = getattr(self.repl, "_clear_composer_unlocked", None)
        paste_unlocked = getattr(self.repl, "_paste_prompt_unlocked", None)
        if callable(composer_lock) and callable(clear_unlocked) and callable(paste_unlocked):
            with composer_lock():
                clear_unlocked()
                log("REPL", f"cleared composer before {label}")
                paste_unlocked(prompt)
            self.needs_composer_clear = False
            return
        self.clear_composer_before_telegram_input(label)
        self.repl.paste_prompt(prompt)

    def clear_composer_before_telegram_input(self, label: str = "telegram input") -> None:
        try:
            self.repl.clear_composer()
            log("REPL", f"cleared composer before {label}")
        except Exception as exc:  # noqa: BLE001
            log("REPL", f"composer clear failed before {label}: {exc}")
        finally:
            self.needs_composer_clear = False

    def clear_stale_composer_if_needed(self) -> None:
        if not self.needs_composer_clear:
            return
        self.clear_composer_before_telegram_input("stale slash command")

    def paste_prompt_without_clearing_composer(self, prompt: str, label: str = "telegram input") -> None:
        if label.startswith("telegram"):
            prompt = with_suggested_generation_instruction(prompt)
        composer_lock = getattr(self.repl, "composer_lock", None)
        paste_unlocked = getattr(self.repl, "_paste_prompt_unlocked", None)
        if callable(composer_lock) and callable(paste_unlocked):
            with composer_lock():
                paste_unlocked(prompt)
        else:
            self.repl.paste_prompt(prompt)
        self.needs_composer_clear = False
        log("REPL", f"queued {label} while busy without clearing composer")

    def _fast_mode_session_matches(self, blob: dict[str, Any]) -> bool:
        identity = self.session_identity
        if identity is None:
            return False
        try:
            return (
                str(blob.get("session_path") or "") == str(identity.path)
                and int(blob.get("dev")) == int(identity.dev)
                and int(blob.get("ino")) == int(identity.ino)
            )
        except (TypeError, ValueError):
            return False

    def _restore_fast_mode_from_state(self) -> None:
        blob = (self.bridge_state or {}).get("fast_mode")
        if not isinstance(blob, dict) or not self._fast_mode_session_matches(blob):
            return
        state = blob.get("state")
        if state in FAST_MODE_NOTICE:
            self.fast_mode_state = str(state)
            self.fast_mode_identity = str(blob.get("model_identity") or "")

    def maybe_notify_fast_mode(self, screen: str, *, source: str) -> str:
        """Notify the existing Telegram room on a confirmed Fast on/off change.

        source is telegram_slash or terminal_observe. Does not reply to a
        question. First confirmed footer is baseline, never a send.
        Inspect/send/commit is serialized so observer and slash cannot
        double-send the same transition.
        """
        if not getattr(self.repl, "supports_pane_features", True):
            return "pane_unsupported"
        with self.fast_mode_lock:
            parsed, _evidence, model_id = parse_fast_mode_observation(screen)
            if parsed is None:
                if source == "terminal_observe":
                    self._fast_observe_pending = None
                    self._fast_observe_pending_count = 0
                return "unknown"

            pending_key = (parsed, model_id)
            if source == "terminal_observe":
                if pending_key == self._fast_observe_pending:
                    self._fast_observe_pending_count += 1
                else:
                    self._fast_observe_pending = pending_key
                    self._fast_observe_pending_count = 1
                if self._fast_observe_pending_count < FAST_OBSERVE_CONFIRM_POLLS:
                    return "pending"

            previous = self.fast_mode_state
            if previous is None or self.fast_mode_identity != model_id:
                self.fast_mode_state = parsed
                self.fast_mode_identity = model_id
                self._fast_observe_pending = pending_key
                self._fast_observe_pending_count = FAST_OBSERVE_CONFIRM_POLLS
                self.persist_state()
                return "baseline"
            if previous == parsed:
                return "unchanged"

            notice = FAST_MODE_NOTICE[parsed]
            try:
                ok = self.telegram.send(notice)
            except Exception as exc:  # noqa: BLE001
                log("FAST", f"status notify exception state={parsed} source={source}: {exc}")
                return "send_failed"
            if not ok:
                log("FAST", f"status notify failed state={parsed} source={source}")
                return "send_failed"
            self.fast_mode_state = parsed
            self.fast_mode_identity = model_id
            self._fast_observe_pending = pending_key
            self._fast_observe_pending_count = FAST_OBSERVE_CONFIRM_POLLS
            self.persist_state()
            log("FAST", f"status notified state={parsed} source={source}")
            return "sent"

    def handle_slash_command_result(self, text: str) -> bool:
        command = slash_command_token(text)
        if not command:
            return False
        if not getattr(self.repl, "supports_pane_features", True):
            return False
        screen = self.repl.capture_screen(120)
        error = extract_unrecognized_slash_error(screen, command)
        if error:
            self.needs_composer_clear = True
            log("REPL", f"slash command error: {error}")
            self.telegram.send(
                self.tr("Codex slash command error\n{error}\n\nThe terminal input was cleared.", error=error)
            )
            self.clear_composer_before_telegram_input("slash command error")
            return True
        if is_fast_slash_command(text):
            self.maybe_notify_fast_mode(screen, source="telegram_slash")
        return False

    def send_clear_notice(self, body: str, ok_log: str, fail_log: str) -> bool:
        try:
            ok = bool(self.telegram.send(self.tr(body)))
        except Exception:
            ok = False
        log("SEND", ok_log if ok else fail_log)
        return ok

    def _reset_session_file(self) -> Path | None:
        getter = getattr(self.repl, "session_file_for_reset", None)
        if callable(getter):
            try:
                path = getter()
            except Exception:
                return None
            return path if path else None
        try:
            return self.repl.session_file()
        except Exception:
            return None

    def session_reset_happened(self, before_path: str, before_ino: int = 0) -> bool:
        path = self._reset_session_file()
        if not path:
            return False
        current = str(path)
        if before_path and current != before_path:
            return True
        try:
            after = session_identity(path)
        except OSError:
            return False
        if self.session_path and str(self.session_path) != current:
            return True
        return bool(before_ino) and after.ino != int(before_ino)

    def _visible_clear_screen(self) -> str:
        if not getattr(self.repl, "supports_pane_features", False):
            return ""
        getter = getattr(self.repl, "capture_visible_screen", None)
        try:
            if callable(getter):
                return getter() or ""
            # Do not fall back to capture_screen: TmuxTransport always uses -S (scrollback).
            return ""
        except Exception:
            return ""

    def _screen_confirms_session_reset(self, watch: dict[str, Any] | None = None) -> bool:
        return visible_screen_confirms_clear_reset(self._visible_clear_screen(), watch)

    def _pending_clear_reset_confirmed(self, watch: dict[str, Any]) -> bool:
        if str(watch.get("outcome") or "") == "timeout":
            return False
        if getattr(self.repl, "supports_pane_features", False):
            cursor = watch.get("log_cursor")
            if isinstance(cursor, dict) and cursor.get("identity_required"):
                confirm_id = getattr(self.repl, "clear_identity_confirms_reset", None)
                return bool(callable(confirm_id) and confirm_id(cursor))
            if self._screen_confirms_session_reset(watch):
                return True
            # Newer TUI versions omit the resume receipt. Require both a fresh,
            # process-bound start event and the current empty main conversation.
            cursor = watch.get("log_cursor")
            confirm = getattr(self.repl, "clear_log_confirms_reset", None)
            if not isinstance(cursor, dict) or not callable(confirm):
                return False
            screen = ANSI_RE.sub("", self._visible_clear_screen())
            if (is_side_screen(screen) or screen_has_repl_busy_marker(screen)
                    or CLEAR_DISABLED_RE.search(screen)
                    or "'/clear' is unavailable" in screen
                    or extract_unrecognized_slash_error(screen, "/clear")):
                return False
            # The 0.162 main screen can omit the product banner. Require the
            # actual empty composer and its zero-context footer instead of a
            # product title (or matching words inside conversation output).
            lines = clean_pane_lines(screen)
            prompts = [i for i, line in enumerate(lines) if line.lstrip().startswith(("›", "»"))]
            empty = False
            if prompts and CODEX_EMPTY_MAIN_COMPOSER_RE.fullmatch(lines[prompts[-1]].strip()):
                footer = [line.strip() for line in lines[prompts[-1] + 1:] if line.strip()]
                empty = (len(footer) in (1, 2)
                         and re.search(r"\bContext\s+0%\s+used\b", footer[0])
                         and (len(footer) == 1
                              or CODEX_FOOTER_SHORTCUTS_OR_AGENTS_RE.fullmatch(footer[1])))
            return bool(empty and confirm(cursor))
        # ConPTY / pane-less: the host exposes only the bound session_file() this
        # bridge drives. There is no tmux visible receipt, so that file's path/ino
        # change remains the authoritative reset signal.
        before_path = str(watch.get("before_path") or "")
        before_ino = int(watch.get("before_ino") or 0)
        return self.session_reset_happened(before_path, before_ino)

    def _clear_watch_timed_out(self, watch: dict[str, Any]) -> bool:
        raw = watch.get("started_at")
        try:
            started = float(raw)
        except (TypeError, ValueError):
            started = 0.0
        if started <= 0:
            watch["started_at"] = float(self.now_fn())
            return False
        return (float(self.now_fn()) - started) >= float(CLEAR_WATCH_TIMEOUT_SEC)

    def _new_clear_watch(
        self,
        before_path: str,
        before_ino: int,
        prompt: TelegramPrompt,
        before_visible: str = "",
    ) -> dict[str, Any]:
        resume_id = resume_hint_session_id(before_visible)
        return {
            "before_path": before_path,
            "before_ino": before_ino,
            "text": prompt.text,
            "message_id": int(prompt.message_id or 0),
            "started_at": float(self.now_fn()),
            "flow_message_id": int(self.flow_message_id or 0),
            "flow_body": str(self.flow_body or ""),
            "flow_scope": str(self.flow_scope or ""),
            "before_had_resume_hint": bool(resume_id),
            "before_resume_id": resume_id,
            "outcome": "",
        }

    def _end_clear_slash_turn(self) -> None:
        self.stop_repl_typing()
        self.stop_long_running_progress()
        self.clear_active_telegram_prompt()

    def _settle_clear_owned_flow(self, watch: dict[str, Any], status: str) -> None:
        mid = int(watch.get("flow_message_id") or 0)
        if mid <= 0:
            return
        done = "클리어 확인됨" if status == "complete" else "클리어 확인 실패"
        body = format_flow_mirror(
            str(watch.get("flow_body") or "세션 클리어"),
            node=str(getattr(self.config, "node", "") or ""),
            emoji=str(getattr(self.config, "emoji", "") or ""),
            context=str(watch.get("flow_scope") or watch.get("text") or "/clear"),
            done_label=done,
        )
        if body:
            try:
                self.telegram.edit(mid, body, viewer=True)
            except Exception as exc:  # noqa: BLE001
                log("SEND", f"clear flow settle edit failed mid={mid}: {exc}")
        if self.flow_message_id == mid:
            self.reset_flow_card()

    def _persist_clear_watch(self) -> None:
        if self.session_identity is not None:
            self.persist_state()
            return
        # Before the first post-restart bind, preserve the stored session and
        # cursor verbatim. Only this acknowledgement record changes.
        state = read_json(self.config.state_path) or {}
        if self.pending_clear_watch is None:
            state.pop("pending_clear_watch", None)
        else:
            state["pending_clear_watch"] = dict(self.pending_clear_watch)
        write_json_atomic(self.config.state_path, state)


    def _mark_clear_outcome(self, watch: dict[str, Any], outcome: str) -> None:
        with self.lock:
            current = self.pending_clear_watch
            if isinstance(current, dict) and self._clear_watch_key(current) == self._clear_watch_key(watch):
                current["outcome"] = outcome
                self.pending_clear_watch = current
                self._persist_clear_watch()
            elif isinstance(self.pending_clear_watch, dict):
                pass
            else:
                watch["outcome"] = outcome

    def _claim_clear_outcome(self, watch: dict[str, Any]) -> bool:
        with self.lock:
            current = self.pending_clear_watch
            if not isinstance(current, dict):
                return False
            if self._clear_watch_key(current) != self._clear_watch_key(watch):
                return False
            if float(self.now_fn()) < float(current.get("next_attempt_at") or 0):
                return False
            if self._clear_complete_claimed:
                return False
            self._clear_complete_claimed = True
            current["next_attempt_at"] = float(self.now_fn()) + 5.0
            self._persist_clear_watch()
            return True

    def _unclaim_clear_outcome(self) -> None:
        with self.lock:
            self._clear_complete_claimed = False

    @staticmethod
    def _clear_watch_key(watch: dict[str, Any]) -> tuple[str, int, int]:
        return (
            str(watch.get("before_path") or ""),
            int(watch.get("before_ino") or 0),
            int(watch.get("message_id") or 0),
        )

    def _finish_clear_watch(self, watch: dict[str, Any]) -> None:
        key = self._clear_watch_key(watch)
        with self.lock:
            self._completed_clear_key = key
            current = self.pending_clear_watch
            if isinstance(current, dict) and self._clear_watch_key(current) != key:
                self._persist_clear_watch()
                return
            self.pending_clear_watch = None
            self._persist_clear_watch()

    def _send_pending_clear_complete(self, watch: dict[str, Any]) -> None:
        if str(watch.get("outcome") or "") == "timeout":
            return
        if not self._claim_clear_outcome(watch):
            return
        try:
            self._mark_clear_outcome(watch, "complete")
            sent = self.send_clear_notice(
                CLEAR_SLASH_COMPLETE,
                "slash /clear complete",
                "slash /clear complete send failed",
            )
            if sent:
                self._finish_clear_watch(watch)
                self._settle_clear_owned_flow(watch, "complete")
        finally:
            self._unclaim_clear_outcome()

    def _send_pending_clear_timeout(self, watch: dict[str, Any]) -> None:
        if not self._claim_clear_outcome(watch):
            return
        try:
            self._mark_clear_outcome(watch, "timeout")
            sent = self.send_clear_notice(
                CLEAR_SLASH_TIMEOUT,
                "slash /clear timeout unconfirmed",
                "slash /clear timeout send failed",
            )
            if sent:
                self._finish_clear_watch(watch)
                self._settle_clear_owned_flow(watch, "timeout")
        finally:
            self._unclaim_clear_outcome()

    def _send_pending_clear_rejection(self, watch, outcome, body):
        if not self._claim_clear_outcome(watch):
            return
        try:
            self._mark_clear_outcome(watch, outcome)
            if self.send_clear_notice(body, "slash /clear refused", "slash /clear refusal retry pending"):
                self._finish_clear_watch(watch)
                self._settle_clear_owned_flow(watch, "timeout")
        finally:
            self._unclaim_clear_outcome()

    def maybe_confirm_pending_clear(self) -> None:
        watch = self.pending_clear_watch
        if not isinstance(watch, dict):
            return
        outcome = str(watch.get("outcome") or "")
        if outcome in {"busy", "side_unavailable"}:
            self._send_pending_clear_rejection(watch, outcome, CLEAR_SLASH_BUSY if outcome == "busy" else CLEAR_SLASH_SIDE_UNAVAILABLE)
            return
        if outcome == "timeout":
            self._send_pending_clear_timeout(watch)
            return
        if outcome == "complete":
            self._send_pending_clear_complete(watch)
            return
        if self._pending_clear_reset_confirmed(watch):
            self._send_pending_clear_complete(watch)
            return
        if getattr(self.repl, "supports_pane_features", False):
            screen = self._visible_clear_screen()
            if CLEAR_DISABLED_RE.search(screen):
                self._send_pending_clear_rejection(watch, "busy", CLEAR_SLASH_BUSY)
                return
            if "'/clear' is unavailable in side conversations" in screen:
                self._send_pending_clear_rejection(watch, "side_unavailable", CLEAR_SLASH_SIDE_UNAVAILABLE)
                return
        if self._clear_watch_timed_out(watch):
            self._send_pending_clear_timeout(watch)

    def handle_clear_slash_telegram(self, prompt: TelegramPrompt) -> None:
        if isinstance(self.pending_clear_watch, dict):
            self.maybe_confirm_pending_clear()
            # A repeated request observes the existing reset, never resubmits it.
            return
        clear_text = re.sub(r"^/clear@[^\s]+", "/clear", prompt.text, flags=re.I)
        if getattr(self.repl, "supports_pane_features", False):
            screen = self.repl.capture_screen(80)
            if is_side_screen(screen):
                prepare = getattr(self.repl, "prepare_main_for_clear", None)
                try:
                    destination = prepare() if callable(prepare) else "unconfirmed"
                except Exception as exc:
                    log("REPL", f"clear destination check failed: {type(exc).__name__}")
                    destination = "unconfirmed"
                if destination != "ready":
                    body = CLEAR_SLASH_BUSY if destination == "busy" else CLEAR_SLASH_SWITCH_FAILED
                    self.send_clear_notice(body, "slash /clear destination refused",
                                           "slash /clear destination notice send failed")
                    return
        if self.repl_is_working():
            self.send_clear_notice(
                CLEAR_SLASH_BUSY,
                "slash /clear busy refused",
                "slash /clear busy notice send failed",
            )
            return
        session_file = self.repl.session_file()
        before_path = str(self.session_path or session_file or "")
        before_ino = int(self.session_identity.ino) if self.session_identity else 0
        if session_file and Path(session_file).exists():
            try:
                before = session_identity(Path(session_file))
                before_path = before.path
                before_ino = before.ino
            except OSError:
                pass
        # /clear is not a work turn. Do not arm flow/progress. Persist inbox
        # before any session-file switch. Keep an existing flow mid so we can
        # edit that card later; do not reset a newer turn's card.
        before_visible = self._visible_clear_screen()
        get_cursor = getattr(self.repl, "clear_log_cursor", None)
        submit_with_id = getattr(self.repl, "submit_clear_with_identity", None)
        log_cursor = get_cursor() if callable(get_cursor) and not callable(submit_with_id) else None
        self.begin_repl_typing()
        self.persist_state()
        try:
            if callable(submit_with_id):
                log_cursor = submit_with_id(clear_text)
            else:
                self.clear_and_paste_prompt(clear_text, "telegram prompt")
        except Exception as exc:  # noqa: BLE001
            log("REPL", f"paste failed: {exc}")
            self._end_clear_slash_turn()
            self.telegram.send(self.tr("codex REPL delivery failed: {detail}", detail=exc))
            return
        time.sleep(0.8)
        if self.handle_slash_command_result(clear_text):
            self._end_clear_slash_turn()
            return
        watch = self._new_clear_watch(before_path, before_ino, prompt, before_visible)
        if isinstance(log_cursor, dict):
            watch["log_cursor"] = log_cursor
        mid = int(watch.get("flow_message_id") or 0)
        if mid and self.flow_message_id == mid:
            self.reset_flow_card()
        self.pending_clear_watch = watch
        self._persist_clear_watch()
        if self._pending_clear_reset_confirmed(watch):
            self._send_pending_clear_complete(watch)
            self._end_clear_slash_turn()
            return
        screen = self._visible_clear_screen()
        if CLEAR_DISABLED_RE.search(screen) or "'/clear' is unavailable in side conversations" in screen:
            self.maybe_confirm_pending_clear()
            self._end_clear_slash_turn()
            return
        self.send_clear_notice(
            CLEAR_SLASH_DELIVERED,
            "slash /clear delivered pending confirm",
            "slash /clear delivered notice send failed",
        )
        self._end_clear_slash_turn()

    def observe_choice_request(self, record: dict[str, Any]) -> None:
        """JSONL is a wake-up hint, never authority to submit a stored answer."""
        if not isinstance(record, dict):
            return
        payload = record.get("payload") or {}
        if (record.get("type") != "response_item" or not isinstance(payload, dict)
                or payload.get("type") != "function_call"
                or str(payload.get("name", "")).split(".")[-1]
                not in {"request_user_input"}):
            return
        try:
            args = json.loads(payload.get("arguments") or "{}")
        except (TypeError, ValueError):
            return
        if not isinstance(args, dict):
            return
        questions = args.get("questions")
        if not isinstance(questions, list):
            return
        titles = [str(q.get("question") or q.get("title") or "")
                  for q in questions if isinstance(q, dict)]
        call_id = str(payload.get("call_id") or "")
        if not call_id or not any(titles):
            return
        # Some test/legacy consumers construct Bridge without __init__.
        seen = getattr(self, "choice_focus_seen", set())
        self.choice_focus_seen = seen
        if call_id in seen:
            return
        seen.add(call_id)
        if len(seen) > 256:
            self.choice_focus_seen = {call_id}
        previous = getattr(self, "choice_focus_request", None)
        if previous:
            titles = list(dict.fromkeys(previous["titles"] + titles))
        self.choice_focus_request = {"titles": titles, "attempts": 0}
        self.choice_focus_attempt_at = 0.0

    def note_choice_visible(self, prompt: ChoicePrompt) -> None:
        request = getattr(self, "choice_focus_request", None)
        if not request:
            return
        title = canonical_choice_signature_text(prompt.title)
        remaining = [item for item in request["titles"]
                     if canonical_choice_signature_text(item) != title]
        if not remaining:
            self.choice_focus_request = None
        elif remaining != request["titles"]:
            self.choice_focus_request = {"titles": remaining, "attempts": 0}

    def recover_choice_request(self, path: Path) -> None:
        """Recover the latest hint on restart without replaying user input."""
        try:
            with path.open("rb") as stream:
                stream.seek(0, 2)
                stream.seek(max(0, stream.tell() - 2 * 1024 * 1024))
                lines = stream.read().decode("utf-8", errors="replace").splitlines()
            for line in reversed(lines):
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                self.observe_choice_request(record)
                if getattr(self, "choice_focus_request", None):
                    self.choice_focus_request["recovered"] = True
                    break
        except OSError:
            pass

    def choice_visible_screen(self) -> str:
        capture = getattr(self.repl, "capture_visible_screen", None)
        if getattr(self.repl, "supports_pane_features", False) and callable(capture):
            return capture()
        return self.repl.capture_screen()

    def choice_screen(self, expected: ChoicePrompt | None = None) -> str:
        screen = self.choice_visible_screen()
        if self.config.bridge_kill:
            return screen
        current = parse_choice_prompt(screen)
        if current or parse_approval_prompt(screen):
            if current:
                self.note_choice_visible(current)
            return screen
        request = getattr(self, "choice_focus_request", None)
        focus = getattr(self.repl, "focus_pending_question", None)
        if not callable(focus) or (not request and expected is None):
            return screen
        if expected is None and (request["attempts"] >= 3
                or time.monotonic() - self.choice_focus_attempt_at < 2):
            return screen
        if request:
            request["attempts"] += 1
        self.choice_focus_attempt_at = time.monotonic()
        # The transport lock also protects against ordinary Telegram paste.
        lock = getattr(self.repl, "composer_lock", nullcontext)
        with lock():
            focus()
            for _ in range(5):
                time.sleep(0.1)
                screen = self.choice_visible_screen()
                if parse_choice_prompt(screen) or parse_approval_prompt(screen):
                    break
        if parse_choice_prompt(screen):
            self.note_choice_visible(parse_choice_prompt(screen))
        elif request and request["attempts"] == 3 and not request.get("recovered"):
            self.telegram.send(self.tr('선택형 질문 요청을 감지했지만 터미널 질문 화면을 확인하지 못했습니다. /choices로 다시 확인할 수 있습니다. 선택은 전송하지 않았습니다.'))
        return screen

    def choice_submission_confirmed(self, prompt: ChoicePrompt) -> bool:
        """Require two nonblank visible redraws past this question, not a key ACK."""
        clear_reads = 0
        for _ in range(12):
            time.sleep(0.15)
            screen = self.choice_visible_screen()
            current = parse_choice_prompt(screen)
            title_visible = canonical_choice_signature_text(prompt.title) in canonical_choice_signature_text(screen)
            if screen.strip() and not title_visible and (current is not None or
                    screen_has_repl_busy_marker(screen) or
                    any(line.lstrip().startswith("›") for line in screen.splitlines())):
                clear_reads += 1
                if clear_reads >= 2:
                    return True
            else:
                clear_reads = 0
        return False

    def approval_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                if getattr(self, "async_questions_lock", None) is not None:
                    self.get_async_questions().sync_pins(str(self.session_path or ""))
                with self.choice_submit_lock:
                    self.expire_choice_confirmations()
                    screen = self.choice_screen()
                    self.maybe_notify_fast_mode(screen, source="terminal_observe")
                    prompt = parse_approval_prompt(screen)
                    choice_prompt = None if prompt else parse_choice_prompt(screen)
                    if choice_prompt and getattr(self, "async_questions_lock", None) is not None and self.get_async_questions().owns_title(choice_prompt.title, str(self.session_path or "")):
                        choice_prompt = None
                    should_send = False
                    if prompt:
                        with self.choice_lock:
                            choice_to_clear = self.pending_choice
                            choice_message_id = self.pending_choice_message_id
                            if choice_to_clear is not None:
                                log("CHOICE", "choice prompt cleared by approval")
                                if choice_to_clear.short_signature not in self.resolved_choice_ids:
                                    self.telegram.update_choice_prompt(
                                        choice_message_id,
                                        choice_to_clear,
                                        "Selection prompt is no longer active.",
                                    )
                            self.pending_choice = None
                            self.pending_choice_message_id = None
                        with self.approval_lock:
                            previous = self.pending_approval
                            if previous is None or previous.signature != prompt.signature:
                                self.pending_approval = prompt
                                self.pending_approval_message_id = None
                                self.pending_approval_send_attempt_at = 0.0
                                should_send = True
                            elif should_resend_prompt_card(
                                self.pending_approval_message_id,
                                prompt.signature,
                                self.resolved_approval_ids,
                                self.pending_approval_send_attempt_at,
                                time.monotonic(),
                            ):
                                # C3 (T-260705-72): 발송 실패 승인카드 재발송
                                should_send = True
                            if should_send:
                                self.pending_approval_send_attempt_at = time.monotonic()
                        if should_send:
                            log("APPROV", f"approval prompt detected {prompt.short_signature}")
                            message_id = self.telegram.send_approval_prompt(prompt)
                            with self.approval_lock:
                                if self.pending_approval and self.pending_approval.signature == prompt.signature:
                                    self.pending_approval_message_id = message_id
                    elif choice_prompt:
                        with self.approval_lock:
                            prompt_to_clear = self.pending_approval
                            message_id = self.pending_approval_message_id
                            if prompt_to_clear is not None:
                                log("APPROV", "approval prompt cleared by choice")
                                if prompt_to_clear.signature not in self.resolved_approval_ids:
                                    self.telegram.update_approval_prompt(
                                        message_id,
                                        prompt_to_clear,
                                        "Approval prompt is no longer active.",
                                    )
                            self.pending_approval = None
                            self.pending_approval_message_id = None
                        with self.choice_lock:
                            previous_choice = self.pending_choice
                            if (previous_choice is None or previous_choice.signature != choice_prompt.signature
                                    or (previous_choice.is_expired() and previous_choice.short_signature not in self.resolved_choice_ids)):
                                choice_prompt = replace(choice_prompt,
                                    instance_id=os.urandom(8).hex(),
                                    expires_at=time.time() + self.config.approval_ttl_seconds,
                                    session_path=str(self.session_path or ""))
                                self.pending_choice = choice_prompt
                                self.pending_choice_message_id = None
                                self.pending_choice_send_attempt_at = 0.0
                                should_send = True
                            elif should_resend_prompt_card(
                                self.pending_choice_message_id,
                                self.pending_choice.short_signature,
                                self.resolved_choice_ids,
                                self.pending_choice_send_attempt_at,
                                time.monotonic(),
                            ):
                                # C3 (T-260705-72): 발송 실패 선택카드 재발송 — 승인카드와 동형
                                should_send = True
                            if should_send:
                                self.pending_choice_send_attempt_at = time.monotonic()
                        if should_send:
                            log("CHOICE", f"choice prompt detected {choice_prompt.short_signature}")
                            message_id = self.telegram.send_choice_prompt(self.pending_choice)
                            with self.choice_lock:
                                if self.pending_choice and self.pending_choice.signature == choice_prompt.signature:
                                    self.pending_choice_message_id = message_id
                    else:
                        with self.approval_lock:
                            prompt_to_clear = self.pending_approval
                            message_id = self.pending_approval_message_id
                            if prompt_to_clear is not None:
                                log("APPROV", "approval prompt cleared")
                                if prompt_to_clear.signature not in self.resolved_approval_ids:
                                    self.telegram.update_approval_prompt(
                                        message_id,
                                        prompt_to_clear,
                                        "Approval prompt is no longer active.",
                                    )
                            self.pending_approval = None
                            self.pending_approval_message_id = None
                        with self.choice_lock:
                            choice_to_clear = self.pending_choice
                            message_id = self.pending_choice_message_id
                            if choice_to_clear is not None and choice_to_clear.is_expired():
                                if choice_to_clear.short_signature not in self.resolved_choice_ids:
                                    self.telegram.update_choice_prompt(
                                        message_id, choice_to_clear, "선택 질문이 만료됐습니다.")
                                self.pending_choice = None
                                self.pending_choice_message_id = None
            except Exception as exc:  # noqa: BLE001
                log("APPROV", f"watch error: {exc}")
            self.stop_event.wait(1.0)

    def approval_choice_from_text(self, text: str) -> str | None:
        value = text.strip().lower()
        if value.startswith("/approve"):
            parts = value.split(maxsplit=1)
            value = parts[1].strip() if len(parts) > 1 else ""
        with self.approval_lock:
            prompt = self.pending_approval
        if prompt is not None:
            aliases = {
                "yes": "y",
                "yep": "y",
                "yeah": "y",
                "no": "n",
                "nope": "n",
                "cancel": "esc",
                "escape": "esc",
            }
            candidates = {value}
            if value in aliases:
                candidates.add(aliases[value])
            if value in {"n", "no", "nope", "cancel", "esc", "escape"}:
                candidates.add("esc")
            for option in prompt.options:
                values = {option.number.lower(), option.key.lower()}
                if option.label:
                    values.add(option.label.lower())
                    if option.label.lower().startswith("no"):
                        values.add("no")
                if candidates & values:
                    return option.number
        aliases = {
            "1": "1",
            "y": "1",
            "yes": "1",
            "2": "2",
            "p": "2",
            "permanent": "2",
            "always": "2",
            "3": "3",
            "n": "3",
            "no": "3",
            "esc": "3",
            "escape": "3",
            "cancel": "3",
        }
        return aliases.get(value)

    def handle_approval_choice(
        self,
        choice: str,
        signature: str | None = None,
        callback_query_id: str | None = None,
    ) -> bool:
        with self.approval_lock:
            prompt = self.pending_approval
            message_id = self.pending_approval_message_id
        if not prompt:
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('No active Codex approval prompt.'),
                )
            return False
        if signature and signature != prompt.short_signature:
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('That approval prompt is no longer active.'),
                )
            return True
        if getattr(prompt, "is_expired", lambda: False)():
            with self.approval_lock:
                if self.pending_approval and self.pending_approval.signature == prompt.signature:
                    self.pending_approval = None
                    self.pending_approval_message_id = None
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('That approval prompt expired.'),
                )
            return True
        if prompt.signature in self.resolved_approval_ids:
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('This approval choice was already sent.'),
                )
            return True

        option = next((item for item in prompt.options if item.number == choice), None)
        if option is None:
            return False
        try:
            self.repl.send_key(option.key)
        except Exception as exc:  # noqa: BLE001
            log("APPROV", f"choice failed: {exc}")
            self.telegram.send(self.tr("Codex approval choice failed: {detail}", detail=exc))
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('Approval choice failed.'),
                )
            return True

        log("APPROV", f"choice {choice} -> {option.key}")
        self.telegram.update_approval_prompt(
            message_id,
            prompt,
            self.tr("Selected {number}. {label}", number=option.number, label=option.short_label),
            selected=option,
        )
        with self.approval_lock:
            if self.pending_approval and self.pending_approval.signature == prompt.signature:
                self.resolved_approval_ids.add(prompt.signature)
                self.pending_approval = prompt
                self.pending_approval_message_id = None
        if callback_query_id:
            self.telegram.call(
                "answerCallbackQuery",
                callback_query_id=callback_query_id,
                text=self.tr("Sent choice {choice} to Codex.", choice=choice),
            )
        else:
            self.telegram.send(self.tr("Sent Codex approval choice {choice}: {label}", choice=choice, label=option.short_label))
        return True

    def suggested_confirm_path(self) -> Path:
        return self.config.state_dir / f"codex-suggested-confirm-{getattr(self.config, 'storage_node', self.config.node)}.json"

    def read_suggested_confirms(self) -> dict[str, Any]:
        path = self.suggested_confirm_path()
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid suggested confirm state")
        return data

    def send_suggested_confirm(self, text: str) -> list[int] | None:
        ids = self.telegram.send_copy_content(text)
        if not ids or not bool_env("CRB_SUGGESTED_CONFIRM", False):
            return ids
        if not is_private_chat_id(self.config.chat_id):
            return ids
        try:
            with SUGGESTED_CONFIRM_LOCK:
                records = self.read_suggested_confirms()
                key = os.urandom(12).hex()
                records[key] = {"text": text, "message_id": ids[-1],
                                "session": str(self.repl.session_file()),
                                "created_at": time.time(), "status": "ready"}
                records = dict(sorted(records.items(), key=lambda x: x[1].get("created_at", 0))[-100:])
                write_json_atomic(self.suggested_confirm_path(), records)
            self.set_suggested_confirm_button(ids[-1], key, self.tr('확인'))
            log("SUGGEST", f"ready mid={ids[-1]}")
        except Exception as exc:
            log("SUGGEST", f"button delivery failed: {exc}")
        return ids

    def set_suggested_confirm_button(self, message_id: int, key: str, label: str) -> None:
        result = self.telegram.call("editMessageReplyMarkup", chat_id=self.config.chat_id,
            message_id=message_id, reply_markup=json.dumps({"inline_keyboard": [[{
                "text": label, "callback_data": SUGGESTED_CONFIRM_PREFIX + key,
            }]]}, ensure_ascii=False))
        if not result or not result.get("ok"):
            raise RuntimeError("suggested confirm markup was not accepted")

    def handle_suggested_confirm(self, callback: dict[str, Any]) -> bool:
        key = str(callback.get("data") or "")[len(SUGGESTED_CONFIRM_PREFIX):]
        message = callback.get("message") or {}
        chat = message.get("chat") or {}
        sender = callback.get("from") or {}
        def answer(text: str = "") -> None:
            if callback.get("id"):
                self.telegram.call("answerCallbackQuery", callback_query_id=callback["id"], text=text)
        if str(chat.get("id")) != str(self.config.chat_id) or str(sender.get("id")) != str(self.config.chat_id):
            answer(self.tr('이 채팅의 사용자만 사용할 수 있습니다.'))
            return True
        if self.config.bridge_kill or not bool_env("CRB_SUGGESTED_CONFIRM", False):
            answer(self.tr('확인 버튼이 꺼져 있습니다.'))
            return True
        records = self.read_suggested_confirms()
        item = records.get(key)
        if not item or item.get("message_id") != message.get("message_id"):
            answer(self.tr('만료된 추천입니다.'))
            return True
        if item.get("status") != "ready":
            answer(self.tr('이미 처리한 추천입니다. 다시 제출하지 않습니다.'))
            return True
        if (getattr(self, "pending_clear_watch", None) or time.time()-item.get("created_at", 0)>86400
                or item.get("session") != str(self.repl.session_file())):
            answer(self.tr('대화가 바뀌었거나 만료된 추천입니다.'))
            return True
        lock = getattr(self.repl, "composer_lock", nullcontext)
        with lock():
            screen = self.choice_visible_screen()
            clean = CODEX_BRAILLE_RE.sub("", screen)
            prompts = [re.sub(r"\s+", " ", line.lstrip()[1:].strip()) for line in clean.splitlines() if line.lstrip().startswith("›")]
            empty = bool(prompts and prompts[-1] in CODEX_COMPOSER_PLACEHOLDERS)
            if (not empty or parse_approval_prompt(screen) or parse_choice_prompt(screen)
                    or item["session"] != str(self.repl.session_file())):
                answer(self.tr('입력 중이거나 선택 화면입니다. 입력칸이 비면 다시 눌러주세요.'))
                return True
            # Persist before the first input side effect: unknown outcomes cannot replay.
            with SUGGESTED_CONFIRM_LOCK:
                records = self.read_suggested_confirms()
                item = records.get(key)
                if not item or item.get("status") != "ready":
                    answer(self.tr('이미 처리한 추천입니다.'))
                    return True
                item["status"] = "claimed"
                write_json_atomic(self.suggested_confirm_path(), records)
            queued = False
            try:
                text = item["text"]
                self.begin_repl_typing()
                if self.should_queue_telegram_inbound():
                    self.queue_telegram_prompt(text, item["message_id"])
                    queued = True
                else:
                    self.begin_telegram_prompt_tracking(text, message_id=item["message_id"])
                paste = getattr(self.repl, "_paste_prompt_unlocked", None)
                payload = with_suggested_generation_instruction(text)
                if callable(paste):
                    paste(payload)
                else:
                    self.repl.paste_prompt(payload)
                item["status"] = "submitted"
                log("SUGGEST", f"submitted mid={item['message_id']} key={key}")
            except Exception as exc:
                item["status"] = "uncertain"
                if queued:
                    self.unqueue_telegram_prompt(item["text"], item["message_id"])
                log("SUGGEST", f"submission uncertain mid={item['message_id']}: {exc}")
            with SUGGESTED_CONFIRM_LOCK:
                current = self.read_suggested_confirms()
                current[key] = item
                write_json_atomic(self.suggested_confirm_path(), current)
        label = self.tr('✅ 보냄') if item["status"] == "submitted" else self.tr('⚠️ 확인 필요')
        try:
            self.set_suggested_confirm_button(item["message_id"], key, label)
        except Exception as exc:
            log("SUGGEST", f"status markup failed: {exc}")
        answer(self.tr('전달했습니다.') if item["status"] == "submitted" else self.tr('제출 결과를 확인하지 못했습니다. 자동 재전송하지 않습니다.'))
        return True

    def handle_callback_query(self, callback: dict[str, Any]) -> bool:
        send_now = getattr(self, 'send_now_buttons', None)
        if send_now is not None and send_now.callback(callback):
            return True
        buttons = getattr(self, 'stop_buttons', None)
        if buttons is not None and buttons.callback(callback):
            return True
        data = str(callback.get("data") or "")
        if data.startswith(SUGGESTED_CONFIRM_PREFIX):
            return self.handle_suggested_confirm(callback)
        if data.startswith(ASYNC_QUESTION_PREFIX + ":"):
            if self.config.bridge_kill:
                return True
            # Resolve the currently bound session, not a stale cached JSONL path.
            return self.get_async_questions().callback(callback, str(self.repl.session_file()))
        if data.startswith(f"{SELF_UPDATE_CALLBACK}::"):
            message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
            chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            if str(chat.get("id")) != self.config.chat_id:
                return True
            if callback.get("id"):
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=str(callback.get("id") or ""),
                    text=self.tr('업데이트를 시작합니다…'),
                )
            perform_self_update(data.split("::", 1)[1], notify=self.telegram.send)
            return True
        if data.startswith(f"{BRIDGE_RESTART_CALLBACK_PREFIX}:"):
            message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
            chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
            if str(chat.get("id")) != self.config.chat_id:
                return True
            _prefix, _, target_node = data.partition(":")
            callback_query_id = str(callback.get("id") or "")
            if target_node != self.config.node:
                if callback_query_id:
                    self.telegram.call(
                        "answerCallbackQuery",
                        callback_query_id=callback_query_id,
                        text=self.tr('다른 노드의 재시작 버튼입니다.'),
                    )
                return True
            if callback_query_id:
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=callback_query_id,
                    text=self.tr('코덱스 브릿지를 재시작합니다…'),
                )
            self.telegram.send(self.tr('코덱스 브릿지 재시작합니다. 잠깐 끊겼다가 다시 붙습니다.'))
            try:
                restart_codex_bridge(self.config.node)
            except Exception as exc:  # noqa: BLE001
                log("TG", f"bridge restart failed: {exc}")
                self.telegram.send(self.tr("Bridge restart failed: {detail}", detail=exc))
            return True
        if data.startswith(f"{CHOICE_CALLBACK_PREFIX}:"):
            return self.handle_choice_callback_query(callback)
        if not data.startswith(f"{APPROVAL_CALLBACK_PREFIX}:"):
            return False
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if str(chat.get("id")) != self.config.chat_id:
            return True
        parts = data.split(":")
        if len(parts) != 3:
            return True
        _prefix, signature, choice = parts
        if signature == "done":
            if callback.get("id"):
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=str(callback.get("id") or ""),
                    text=self.tr('This approval choice was already sent.'),
                )
            return True
        return self.handle_approval_choice(
            choice,
            signature=signature,
            callback_query_id=str(callback.get("id") or ""),
        )

    def handle_approval_text(self, text: str) -> bool:
        with self.approval_lock:
            has_pending = self.pending_approval is not None
        if not has_pending:
            return False
        choice = self.approval_choice_from_text(text)
        if not choice:
            return False
        return self.handle_approval_choice(choice)

    def choice_from_text(self, text: str, prompt: ChoicePrompt) -> str | None:
        value = text.strip().lower()
        if value.startswith("/choose"):
            parts = value.split(maxsplit=1)
            value = parts[1].strip() if len(parts) > 1 else ""
        aliases = {
            "yes": "y",
            "yep": "y",
            "yeah": "y",
            "no": "n",
            "nope": "n",
            "cancel": "esc",
            "escape": "esc",
        }
        candidates = {value}
        if value in aliases:
            candidates.add(aliases[value])
        for option in prompt.options:
            values = {option.value.lower(), option.key.lower()}
            if option.label:
                values.add(option.label.lower())
            if candidates & values:
                return option.value
        return None

    def handle_choice_choice(
        self,
        choice: str,
        signature: str | None = None,
        callback_query_id: str | None = None,
        other_text: str | None = None,
    ) -> bool:
        def answer(text: str) -> None:
            if callback_query_id:
                self.telegram.call("answerCallbackQuery",
                    callback_query_id=callback_query_id, text=text)
            else:
                self.telegram.send(text)

        with self.choice_submit_lock:
            with self.choice_lock:
                prompt = self.pending_choice
                message_id = self.pending_choice_message_id
            if not prompt:
                answer(self.tr('활성 선택 질문이 없습니다.'))
                return bool(callback_query_id)
            if signature and signature != prompt.short_signature:
                answer(self.tr('이전 질문의 버튼입니다. 최신 질문을 확인해주세요.'))
                return True
            if self.config.bridge_kill or not prompt.is_active():
                answer(self.tr('질문이 만료됐거나 브릿지 입력이 중지됐습니다.'))
                return True
            if prompt.short_signature in self.resolved_choice_ids:
                answer(self.tr('이미 전송을 시도한 선택입니다. 중복 제출하지 않습니다.'))
                return True
            option = prompt.option(choice)
            if option is None:
                return False
            is_other = is_other_label(option.label)
            if is_other and other_text is None:
                answer(self.tr('직접 입력할 답변을 요청합니다.'))
                response = self.telegram.call("sendMessage", chat_id=self.config.chat_id,
                    text=self.tr("Codex typed answer · {signature}\n{title}\n\nReply to this message with your answer.", signature=prompt.short_signature, title=prompt.title),
                    reply_markup=json.dumps({"force_reply": True, "selective": True}))
                result = response.get("result", {}) if isinstance(response, dict) else {}
                if isinstance(result.get("message_id"), int):
                    self.choice_text_request = {"message_id": result["message_id"],
                        "signature": prompt.short_signature, "choice": choice}
                return True
            answer(self.tr('현재 질문 확인 및 제출 중…'))
            lock = getattr(self.repl, "composer_lock", nullcontext)
            try:
                # Refresh before acquiring composer lock: focus navigation has
                # its own lock. Recheck again inside the lock before sending.
                if prompt.session_path and str(self.repl.session_file()) != prompt.session_path:
                    raise RuntimeError("Codex session changed")
                self.choice_screen(expected=prompt)
                with lock():
                    if prompt.session_path and str(self.repl.session_file()) != prompt.session_path:
                        raise RuntimeError("Codex 세션이 변경됐습니다. 이전 버튼은 사용할 수 없습니다.")
                    current = parse_choice_prompt(self.choice_visible_screen())
                    if current is None or current.signature != prompt.signature:
                        raise RuntimeError("현재 터미널 질문이 카드와 다릅니다. 선택을 전송하지 않았습니다.")
                    current_option = current.option(choice)
                    if current_option is None:
                        raise RuntimeError("현재 선택지를 확인할 수 없습니다.")
                    selected = current.selected_option()
                    # Claim before sending. A transport failure may occur after
                    # Enter was delivered: never automatically resend it.
                    self.resolved_choice_ids.add(prompt.short_signature)
                    confirmations = getattr(self, "choice_confirmations", {})
                    self.choice_confirmations = confirmations
                    confirmations[prompt.short_signature] = {
                        "prompt": prompt, "option": option, "message_id": message_id,
                        "answer": other_text if is_other else option.label,
                        "session_path": str(self.session_path or ""),
                        "deadline": time.monotonic() + 60, "sent_at": time.time(),
                    }
                    self.repl.send_choice(TransportChoice(
                        value=current_option.value, key=current_option.key,
                        index=current_option.index,
                        selected_index=selected.index if selected is not None else None))
                    if is_other:
                        # Do not let a free-text reply become a new main prompt.
                        # Unknown/nonempty editor layouts fail closed.
                        editor_ready = False
                        for _ in range(10):
                            time.sleep(0.1)
                            editor = self.choice_visible_screen()
                            title_matches = canonical_choice_signature_text(prompt.title) in canonical_choice_signature_text(editor)
                            empty_hint = EMPTY_ANSWER_HINT_RE.search(editor)
                            if title_matches and empty_hint and parse_choice_prompt(editor) is None:
                                editor_ready = True
                                break
                        if not editor_ready or not callable(getattr(self.repl, "send_choice_text", None)):
                            raise RuntimeError("empty answer editor not verified")
                        self.repl.send_choice_text(other_text)
                    confirmed = self.choice_submission_confirmed(prompt)
            except Exception as exc:  # noqa: BLE001
                log("CHOICE", f"delivery failed: {type(exc).__name__}")
                self.telegram.update_choice_prompt(message_id, prompt,
                    self.tr('선택 제출을 확인하지 못했습니다. 최신 질문을 다시 확인해주세요.'))
                self.telegram.send(self.tr('선택 제출 실패 또는 상태 불일치. 자동 재전송하지 않았습니다.'))
                return True
            if confirmed:
                self.choice_confirmations.pop(prompt.short_signature, None)
                status = self.tr("✅ 제출 확인: {value}. {label} (터미널 질문 종료 확인)", value=option.value, label=option.short_label)
            else:
                status = (self.tr('선택 키를 전송했고 Codex 응답을 기다리고 있습니다. 제출은 아직 확인되지 않았습니다. 응답을 받으면 이 카드에 확인 결과를 표시합니다. 자동 재전송하지 않습니다.'))
            self.telegram.update_choice_prompt(message_id, prompt, status,
                selected=option if confirmed else None)
            self.telegram.send(status)
            return True

    def confirm_choice_answer(self, record: dict[str, Any]) -> None:
        """Async questions surface their accepted answer as a quoted user item.

        It can arrive after the short TUI redraw window. The question and answer
        must both match an in-flight submission in this same bound session.
        """
        if not getattr(self, "choice_confirmations", None):
            return
        payload = record.get("payload") or {}
        if (record.get("type") != "response_item" or payload.get("type") != "message"
                or payload.get("role") != "user"):
            return
        text = extract_response_user_message(payload)
        if not text:
            return
        normalized = " ".join(text.split())
        with self.choice_submit_lock:
            for key, pending in list(self.choice_confirmations.items()):
                prompt = pending["prompt"]
                # Native async replies in this CLI encode the separator as
                # literal backslash-n. Accept that exact envelope as well as
                # real newlines; do not unescape arbitrary answer content.
                expected = {
                    " ".join(f'> {prompt.title}{separator}{pending["answer"]}'.split())
                    for separator in ("\n\n", r"\n\n")
                }
                if (normalized not in expected or pending["session_path"] != str(self.session_path or "")
                        or parse_event_timestamp(record) < pending["sent_at"]
                        or time.monotonic() > pending["deadline"]):
                    continue
                self.choice_confirmations.pop(key, None)
                option = pending["option"]
                status = self.tr("✅ 제출 확인: {value}. {label} (Codex 응답 수신)", value=option.value, label=option.short_label)
                self.telegram.update_choice_prompt(pending["message_id"], prompt, status, selected=option)
                self.telegram.send(status)
                log("CHOICE", f"submission confirmed by native answer {key}")

    def expire_choice_confirmations(self) -> None:
        for key, pending in list(getattr(self, "choice_confirmations", {}).items()):
            if time.monotonic() <= pending["deadline"]:
                continue
            self.choice_confirmations.pop(key, None)
            self.telegram.update_choice_prompt(pending["message_id"], pending["prompt"],
                self.tr('선택은 전송했지만 제한 시간 안에 제출을 확인하지 못했습니다. 자동 재전송하지 않습니다.'))

    def handle_choice_reply(self, message: dict[str, Any]) -> bool:
        request = getattr(self, "choice_text_request", None)
        reply = message.get("reply_to_message") or {}
        if not request or reply.get("message_id") != request["message_id"]:
            if str(reply.get("text") or "").startswith(("Codex 선택 답변 · ", "Codex typed answer · ")):
                self.telegram.send(self.tr('이 직접 입력 요청은 더 이상 활성 상태가 아닙니다. 최신 질문을 확인해주세요.'))
                return True
            return False
        text = message.get("text")
        if (not isinstance(text, str) or not text.strip() or len(text) > 4000
                or any(ord(c) < 32 and c not in "\n\t" for c in text)):
            self.telegram.send(self.tr('직접 답변은 1~4000자의 텍스트로 보내주세요.'))
            return True
        self.choice_text_request = None
        self.handle_choice_choice(request["choice"],
            signature=request["signature"], other_text=text.strip())
        return True

    def handle_choice_callback_query(self, callback: dict[str, Any]) -> bool:
        data = str(callback.get("data") or "")
        message = callback.get("message") if isinstance(callback.get("message"), dict) else {}
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if str(chat.get("id")) != self.config.chat_id:
            return True
        parts = data.split(":")
        if len(parts) != 3:
            return True
        _prefix, signature, choice = parts
        if signature == "done":
            if callback.get("id"):
                self.telegram.call(
                    "answerCallbackQuery",
                    callback_query_id=str(callback.get("id") or ""),
                    text="This selection was already sent.",
                )
            return True
        return self.handle_choice_choice(
            choice,
            signature=signature,
            callback_query_id=str(callback.get("id") or ""),
        )

    def handle_choice_text(self, text: str) -> bool:
        with self.choice_lock:
            prompt = self.pending_choice
        if prompt is None:
            return False
        choice = self.choice_from_text(text, prompt)
        if not choice:
            return False
        return self.handle_choice_choice(choice)

    def run_codex_image(self, prompt: str, image_path: Path) -> str:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        fd, output_raw = tempfile.mkstemp(
            prefix=f"codex-repl-image-{self.config.node}-",
            suffix=".answer",
            dir=str(self.config.state_dir),
        )
        os.close(fd)
        output_path = Path(output_raw)
        cmd = [
            self.config.codex_bin,
            "exec",
            "--json",
            "-o",
            str(output_path),
            "-i",
            str(image_path),
            "--dangerously-bypass-approvals-and-sandbox",
            "--skip-git-repo-check",
            "-C",
            str(HOME),
            prompt,
        ]
        try:
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=self.config.codex_timeout,
                    stdin=subprocess.DEVNULL,
                )
            except subprocess.TimeoutExpired as exc:
                raise CodexExecError(f"image analysis timed out after {self.config.codex_timeout}s") from exc

            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip().splitlines()
                suffix = f": {detail[-1][:200]}" if detail else ""
                raise CodexExecError(f"codex exec -i failed rc={proc.returncode}{suffix}")

            answer = read_text(output_path) or parse_exec_answer(proc.stdout)
            if not answer.strip():
                raise CodexExecError("codex exec -i returned an empty answer")
            return answer.strip()
        finally:
            try:
                output_path.unlink()
            except OSError:
                pass

    def handle_image_prompt(self, prompt: TelegramPrompt) -> None:
        if not prompt.image_path:
            return
        log("IMG", f"codex exec -i {prompt.image_path}")
        stop_typing = self.start_typing_loop()
        try:
            with self.exec_lock:
                answer = self.run_codex_image(prompt.text, prompt.image_path)
        except CodexExecError as exc:
            log("IMG", f"analysis failed: {exc}")
            self.telegram.send(self.tr("codex image analysis failed: {detail}", detail=exc))
            return
        except Exception as exc:  # noqa: BLE001
            log("IMG", f"analysis error: {exc}")
            self.telegram.send(self.tr("codex image analysis failed: {detail}", detail="internal error"))
            return
        finally:
            stop_typing.set()
        self.send_answer(answer)

    def image_prompt_text(self, caption_text: str, image_path: Path) -> str:
        header = (
            "[Telegram image received]\n"
            f"local_path: {image_path}\n"
        )
        if caption_text:
            return (
                header +
                f"caption: {caption_text}\n\n"
                "Open the local image path with the local image tool, inspect it, and answer "
                "the Telegram user's caption in Korean. Keep the answer concise and useful."
            )
        return (
            header +
            "Open the local image path with the local image tool, inspect it, and briefly "
            "describe what is visible in Korean."
        )

    def format_metadata(self, metadata: dict[str, Any]) -> str:
        parts = []
        for key, value in metadata.items():
            if value in (None, "", [], {}):
                continue
            parts.append(f"{key}={value}")
        return "; ".join(parts)

    def ffprobe_summary(self, media_path: Path) -> str:
        if not command_available(self.config.ffprobe_bin):
            return ""
        cmd = [
            self.config.ffprobe_bin,
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(media_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=20,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return "ffprobe: timed out"
        except OSError as exc:
            return f"ffprobe: {exc}"
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            suffix = f": {detail[-1][:200]}" if detail else ""
            return f"ffprobe: failed rc={proc.returncode}{suffix}"
        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError:
            return "ffprobe: invalid json"

        lines: list[str] = []
        fmt = payload.get("format") if isinstance(payload.get("format"), dict) else {}
        format_parts = []
        for key in ("format_name", "duration", "size", "bit_rate"):
            value = fmt.get(key)
            if value not in (None, ""):
                format_parts.append(f"{key}={value}")
        if format_parts:
            lines.append("format: " + "; ".join(format_parts))

        streams = payload.get("streams") if isinstance(payload.get("streams"), list) else []
        for stream in streams[:6]:
            if not isinstance(stream, dict):
                continue
            stream_parts = []
            for key in (
                "codec_type",
                "codec_name",
                "width",
                "height",
                "sample_rate",
                "channels",
                "duration",
            ):
                value = stream.get(key)
                if value not in (None, ""):
                    stream_parts.append(f"{key}={value}")
            if stream_parts:
                lines.append("stream: " + "; ".join(stream_parts))
        return "\n".join(lines)

    def transcribe_audio(self, media_path: Path) -> tuple[str, str]:
        template = self.config.audio_transcribe_cmd
        if not template:
            return "", "not_available: set CRB_AUDIO_TRANSCRIBE_CMD to enable audio transcription"

        quoted_path = shlex.quote(str(media_path))
        if "{path}" in template:
            cmd = template.replace("{path}", quoted_path)
        else:
            cmd = f"{template} {quoted_path}"
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                capture_output=True,
                text=True,
                timeout=self.config.codex_timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired:
            return "", f"failed: transcription timed out after {self.config.codex_timeout}s"
        except OSError as exc:
            return "", f"failed: {exc}"

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            suffix = f": {detail[-1][:200]}" if detail else ""
            return "", f"failed: transcription command rc={proc.returncode}{suffix}"
        transcript = (proc.stdout or "").strip()
        if not transcript:
            return "", "failed: transcription command returned empty stdout"
        return truncate_text(transcript), "ok"

    def download_thumbnail(
        self,
        media: dict[str, Any],
        media_dir: Path,
        update_id: int,
        prefix: str,
    ) -> Path | None:
        thumbnail = media.get("thumbnail") or media.get("thumb")
        if not isinstance(thumbnail, dict) or not thumbnail.get("file_id"):
            return None
        name_hint = f"{prefix}-{update_id}-{thumbnail.get('file_unique_id') or thumbnail.get('file_id')}"
        try:
            return self.telegram.download_file(
                str(thumbnail["file_id"]),
                media_dir,
                name_hint,
                default_suffix=".jpg",
                allowed_extensions=IMAGE_EXTENSIONS,
            )
        except Exception as exc:  # noqa: BLE001
            log("TG", f"thumbnail download failed: {exc}")
            return None

    def extract_video_frames(
        self,
        video_path: Path,
        media_dir: Path,
        duration: int | float | None,
    ) -> tuple[Path, ...]:
        if not command_available(self.config.ffmpeg_bin):
            return ()
        frame_dir = media_dir / f"{safe_filename_part(video_path.stem)}-frames"
        frame_dir.mkdir(parents=True, exist_ok=True)
        frame_pattern = frame_dir / "frame-%02d.jpg"

        count = max(1, self.config.video_frame_count)
        vf = "fps=1"
        if isinstance(duration, (int, float)) and duration > 0:
            vf = f"fps={count}/{max(int(duration) + 1, 1)}"
        cmd = [
            self.config.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(video_path),
            "-vf",
            vf,
            "-frames:v",
            str(count),
            str(frame_pattern),
        ]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=60,
                stdin=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            log("VID", f"frame extraction failed: {exc}")
            return ()
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            suffix = f": {detail[-1][:200]}" if detail else ""
            log("VID", f"frame extraction failed rc={proc.returncode}{suffix}")
            return ()
        return tuple(sorted(frame_dir.glob("frame-*.jpg"))[:count])

    def audio_prompt_text(
        self,
        media_kind: str,
        caption_text: str,
        media_path: Path,
        metadata: dict[str, Any],
        transcript: str,
        transcript_status: str,
        probe_summary: str,
    ) -> str:
        lines = [
            "[Telegram audio received]",
            f"local_path: {media_path}",
            f"media_kind: {media_kind}",
        ]
        if caption_text:
            lines.append(f"caption: {caption_text}")
        metadata_line = self.format_metadata(metadata)
        if metadata_line:
            lines.append(f"metadata: {metadata_line}")
        if probe_summary:
            lines.extend(["", "ffprobe:", probe_summary])
        lines.append("")
        if transcript:
            lines.extend(["transcript:", transcript])
        else:
            lines.append(f"transcript_status: {transcript_status}")
        lines.extend(
            [
                "",
                "Answer the Telegram user in Korean. If transcript is unavailable, say the audio file "
                "was received but this node has no transcription backend configured, and ask for text "
                "or CRB_AUDIO_TRANSCRIBE_CMD setup.",
            ]
        )
        return "\n".join(lines)

    def video_prompt_text(
        self,
        media_kind: str,
        caption_text: str,
        media_path: Path,
        metadata: dict[str, Any],
        thumbnail_path: Path | None,
        frame_paths: tuple[Path, ...],
        transcript: str,
        transcript_status: str,
        probe_summary: str,
    ) -> str:
        lines = [
            "[Telegram video received]",
            f"local_path: {media_path}",
            f"media_kind: {media_kind}",
        ]
        if thumbnail_path:
            lines.append(f"thumbnail_path: {thumbnail_path}")
        if frame_paths:
            lines.append("frame_paths:")
            lines.extend(f"- {path}" for path in frame_paths)
        if caption_text:
            lines.append(f"caption: {caption_text}")
        metadata_line = self.format_metadata(metadata)
        if metadata_line:
            lines.append(f"metadata: {metadata_line}")
        if probe_summary:
            lines.extend(["", "ffprobe:", probe_summary])
        lines.append("")
        if transcript:
            lines.extend(["audio_transcript:", transcript])
        else:
            lines.append(f"audio_transcript_status: {transcript_status}")
        lines.extend(
            [
                "",
                "Open thumbnail_path or frame_paths with the local image tool if present. Answer the "
                "Telegram user in Korean based on visible frames, caption, metadata, and transcript. "
                "If frames or transcript are unavailable, state that limitation briefly.",
            ]
        )
        return "\n".join(lines)

    def document_prompt_text(
        self,
        caption_text: str,
        media_path: Path,
        metadata: dict[str, Any],
    ) -> str:
        lines = [
            "[Telegram file received]",
            f"local_path: {media_path}",
            "media_kind: document",
        ]
        if caption_text:
            lines.append(f"caption: {caption_text}")
        metadata_line = self.format_metadata(metadata)
        if metadata_line:
            lines.append(f"metadata: {metadata_line}")
        lines.extend(
            [
                "",
                "Answer the Telegram user in Korean. Use the local_path and metadata above. "
                "If the file cannot be inspected directly, say that the file was received and "
                "ask for the specific action needed.",
            ]
        )
        return "\n".join(lines)

    def prompt_from_telegram_message(self, message: dict[str, Any], update_id: int) -> TelegramPrompt:
        try:
            message_id = int(message.get("message_id") or 0)
        except (TypeError, ValueError):
            message_id = 0
        text = message.get("text")
        if isinstance(text, str) and text.strip():
            return TelegramPrompt(text=text, message_id=message_id)

        caption = message.get("caption")
        caption_text = caption.strip() if isinstance(caption, str) else ""
        media_dir = self.config.state_dir / "codex-repl-bridge-media" / getattr(self.config, "storage_node", self.config.node)

        photos = message.get("photo")
        if isinstance(photos, list) and photos:
            candidates = [item for item in photos if isinstance(item, dict) and item.get("file_id")]
            if candidates:
                photo = max(
                    candidates,
                    key=lambda item: (
                        int(item.get("file_size") or 0),
                        int(item.get("width") or 0) * int(item.get("height") or 0),
                    ),
                )
                name_hint = f"telegram-{update_id}-{photo.get('file_unique_id') or photo.get('file_id')}"
                image_path = self.telegram.download_file(
                    str(photo["file_id"]),
                    media_dir,
                    name_hint,
                    default_suffix=".jpg",
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return TelegramPrompt(
                    text=self.image_prompt_text(caption_text, image_path),
                    image_path=image_path,
                    kind="photo",
                    message_id=message_id,
                )

        document = message.get("document")
        if isinstance(document, dict) and str(document.get("mime_type") or "").startswith("image/"):
            file_id = str(document.get("file_id") or "")
            if file_id:
                name_hint = f"telegram-{update_id}-{document.get('file_unique_id') or file_id}"
                default_suffix = suffix_from_metadata(
                    str(document.get("file_name") or ""),
                    str(document.get("mime_type") or ""),
                    ".jpg",
                )
                image_path = self.telegram.download_file(
                    file_id,
                    media_dir,
                    name_hint,
                    default_suffix=default_suffix,
                    allowed_extensions=IMAGE_EXTENSIONS,
                )
                return TelegramPrompt(
                    text=self.image_prompt_text(caption_text, image_path),
                    image_path=image_path,
                    kind="image_document",
                    message_id=message_id,
                )

        audio: dict[str, Any] | None = None
        audio_kind = ""
        for key, kind in (("voice", "voice"), ("audio", "audio")):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                audio = candidate
                audio_kind = kind
                break
        if audio is None and isinstance(document, dict) and document.get("file_id"):
            mime_type = str(document.get("mime_type") or "")
            file_name = str(document.get("file_name") or "")
            if mime_type.startswith("audio/") or Path(file_name).suffix.lower() in AUDIO_EXTENSIONS:
                audio = document
                audio_kind = "audio_document"

        if audio is not None:
            file_id = str(audio.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{audio.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(audio.get("file_name") or ""),
                str(audio.get("mime_type") or ""),
                ".ogg" if audio_kind == "voice" else ".mp3",
            )
            media_path = self.telegram.download_file(
                file_id,
                media_dir,
                name_hint,
                default_suffix=default_suffix,
                allowed_extensions=AUDIO_EXTENSIONS,
            )
            metadata = {
                "duration": audio.get("duration"),
                "mime_type": audio.get("mime_type"),
                "file_name": audio.get("file_name"),
                "title": audio.get("title"),
                "performer": audio.get("performer"),
                "file_size": audio.get("file_size"),
            }
            probe_summary = self.ffprobe_summary(media_path)
            transcript, transcript_status = self.transcribe_audio(media_path)
            return TelegramPrompt(
                text=self.audio_prompt_text(
                    audio_kind,
                    caption_text,
                    media_path,
                    metadata,
                    transcript,
                    transcript_status,
                    probe_summary,
                ),
                kind=audio_kind,
                message_id=message_id,
            )

        video: dict[str, Any] | None = None
        video_kind = ""
        for key, kind in (
            ("video", "video"),
            ("video_note", "video_note"),
            ("animation", "animation"),
        ):
            candidate = message.get(key)
            if isinstance(candidate, dict) and candidate.get("file_id"):
                video = candidate
                video_kind = kind
                break
        if video is None and isinstance(document, dict) and document.get("file_id"):
            mime_type = str(document.get("mime_type") or "")
            file_name = str(document.get("file_name") or "")
            if mime_type.startswith("video/") or Path(file_name).suffix.lower() in VIDEO_EXTENSIONS:
                video = document
                video_kind = "video_document"

        if video is not None:
            file_id = str(video.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{video.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(video.get("file_name") or ""),
                str(video.get("mime_type") or ""),
                ".mp4",
            )
            media_path = self.telegram.download_file(
                file_id,
                media_dir,
                name_hint,
                default_suffix=default_suffix,
                allowed_extensions=VIDEO_EXTENSIONS,
            )
            metadata = {
                "duration": video.get("duration"),
                "mime_type": video.get("mime_type"),
                "file_name": video.get("file_name"),
                "width": video.get("width") or video.get("length"),
                "height": video.get("height") or video.get("length"),
                "file_size": video.get("file_size"),
            }
            thumbnail_path = self.download_thumbnail(video, media_dir, update_id, "telegram-video-thumb")
            duration = video.get("duration")
            frame_paths = self.extract_video_frames(media_path, media_dir, duration)
            probe_summary = self.ffprobe_summary(media_path)
            transcript, transcript_status = self.transcribe_audio(media_path)
            return TelegramPrompt(
                text=self.video_prompt_text(
                    video_kind,
                    caption_text,
                    media_path,
                    metadata,
                    thumbnail_path,
                    frame_paths,
                    transcript,
                    transcript_status,
                    probe_summary,
                ),
                kind=video_kind,
                message_id=message_id,
            )

        if isinstance(document, dict) and document.get("file_id"):
            file_id = str(document.get("file_id") or "")
            name_hint = f"telegram-{update_id}-{document.get('file_unique_id') or file_id}"
            default_suffix = suffix_from_metadata(
                str(document.get("file_name") or ""),
                str(document.get("mime_type") or ""),
                ".bin",
            )
            media_path = self.telegram.download_file(
                file_id,
                media_dir,
                name_hint,
                default_suffix=default_suffix,
            )
            metadata = {
                "mime_type": document.get("mime_type"),
                "file_name": document.get("file_name"),
                "file_size": document.get("file_size"),
            }
            return TelegramPrompt(
                text=self.document_prompt_text(caption_text, media_path, metadata),
                kind="document",
                message_id=message_id,
            )

        return TelegramPrompt(text="", message_id=message_id)

    def offer_update_if_available(self) -> None:
        latest = self_update_available()
        if not latest:
            return
        if bool_env(f"{SELF_UPDATE_PREFIX}_AUTO_UPDATE", False):
            # 자동 경로만 중복 알림을 죽인다 — 버튼(사람)은 늘 답을 받는다.
            perform_self_update(latest, notify=self.telegram.send, quiet_repeat=True)
            return
        current = _self_update_installed_version() or "?"
        try:
            self.telegram.send_update_button(
                self.tr("Version v{latest} is available (current v{current}).\nUse the button below to update.", latest=latest, current=current),
                f"{SELF_UPDATE_CALLBACK}::{latest}",
            )
        except Exception as exc:  # noqa: BLE001
            log("UPDATE", f"update offer failed: {exc}")

    def _load_processed_update_ids(self) -> list[int]:
        """Durable ring of recently handled Telegram update_ids (dedup guard)."""
        raw = read_text(self.config.processed_file)
        try:
            data = json.loads(raw) if raw.strip() else []
        except (ValueError, TypeError):
            data = []
        cap = max(1, self.config.state_ring_cap)
        ring: list[int] = []
        for item in data if isinstance(data, list) else []:
            try:
                ring.append(int(item))
            except (ValueError, TypeError):
                continue
        return ring[-cap:]

    def _remember_processed_update(self, update_id: int, ring: list[int]) -> None:
        ring.append(update_id)
        cap = max(1, self.config.state_ring_cap)
        if len(ring) > cap:
            del ring[: len(ring) - cap]
        write_text_atomic(self.config.processed_file, json.dumps(ring))

    def telegram_loop(self) -> None:
        offset_raw = read_text(self.config.offset_file)
        offset = int(offset_raw) if offset_raw.isdigit() else 0
        processed_ids = self._load_processed_update_ids()
        self.record_poll_heartbeat(force=True)
        self.offer_update_if_available()
        while not self.stop_event.is_set():
            self.recover_native_transport_after_turn_loss()
            self.record_poll_heartbeat()
            response = self.telegram.call("getUpdates", offset=offset, timeout=self.config.poll_timeout)
            self.record_poll_heartbeat()
            if not response or not response.get("ok"):
                log("POLL", "getUpdates not-ok")
                time.sleep(2)
                continue
            result = response.get("result") or []
            ids = [
                int(item["update_id"])
                for item in result
                if isinstance(item, dict) and "update_id" in item
            ]
            if ids:
                log("POLL", f"getUpdates ok n={len(ids)} max_update_id={max(ids)}")
            else:
                log("POLL", "getUpdates ok n=0")
            for update in result:
                if not isinstance(update, dict) or "update_id" not in update:
                    continue
                update_id = int(update["update_id"])
                offset = update_id + 1
                meta = inbound_update_meta(update, self.config.chat_id)
                log(
                    "TGIN",
                    f"update_id={meta.get('update_id')} kind={meta.get('kind')} "
                    f"chat_match={meta.get('chat_match')}",
                )
                if update_id in processed_ids:
                    # Already delivered by a prior run that crashed before the
                    # offset was persisted; ack it now without re-injecting.
                    write_text_atomic(self.config.offset_file, offset)
                    continue
                if isinstance(update.get("callback_query"), dict):
                    # Buttons are acked BEFORE dispatch, unlike messages below.
                    # A button handler is allowed to replace the process — the
                    # self-update one runs ``os.execv`` (perform_self_update),
                    # which never returns, so the ack lines below are unreachable.
                    # Deliver-first would then leave the press un-acked forever:
                    # every restart gets the same callback_query redelivered,
                    # re-runs the updater (pip: already satisfied → rc 0) and
                    # re-sends "설치 성공" — 2026-08-07 16:54~16:56 작업 노드 챗 5건
                    # (T-260807-023, same signature as T-260729-006).
                    # at-least-once buys nothing here: a redelivered press is a
                    # phantom second press, not a rescued 사용자 발화. clb has
                    # always acked callbacks first for this reason.
                    self._remember_processed_update(update_id, processed_ids)
                    write_text_atomic(self.config.offset_file, offset)
                    self.process_telegram_update(update)
                    continue
                # Deliver BEFORE persisting the offset: a hard crash mid-delivery
                # then leaves this update un-acked, so Telegram redelivers it on
                # restart (at-least-once) instead of losing the user's message.
                # The processed-id ring above stops a double injection when the
                # crash lands between delivery and the offset write. (T-260720-035)
                self.process_telegram_update(update)
                self._remember_processed_update(update_id, processed_ids)
                write_text_atomic(self.config.offset_file, offset)

    def process_telegram_update(self, update: dict[str, Any]) -> None:
        callback = update.get("callback_query")
        if isinstance(callback, dict):
            if self.handle_callback_query(callback):
                return

        message = update.get("message") or update.get("edited_message")
        if not isinstance(message, dict):
            return
        chat = message.get("chat") if isinstance(message.get("chat"), dict) else {}
        if str(chat.get("id")) != self.config.chat_id:
            return
        if getattr(self, "async_questions_lock", None) is not None:
            answer = self.get_async_questions().reply_text(message, str(self.repl.session_file()))
            if answer is not None:
                if not answer:
                    self.telegram.send(self.tr('이미 처리됐거나 만료된 질문, 또는 제출할 수 없는 답변입니다. 일반 대화로 보내지 않았습니다.'))
                    return
                confirmed, error = False, None
                card_id = int(message["reply_to_message"]["message_id"])
                try:
                    confirmed = self.submit_async_answer(answer, card_id)
                except Exception as exc:
                    error = exc
                finally:
                    self.get_async_questions().finish_reply(card_id, confirmed, error)
                return
        if self.handle_choice_reply(message):
            return
        raw_text = message.get("text")
        if isinstance(raw_text, str):
            language = getattr(self, "language", None)
            language_reply = language.command(raw_text) if isinstance(language, Language) else None
            if language_reply is not None:
                self.telegram.send(language_reply)
                return
            if raw_text.strip().lower() == "/choices":
                with self.choice_submit_lock:
                    self.choice_focus_request = {"titles": [], "attempts": 0}
                    self.choice_focus_attempt_at = 0.0
                    if not parse_choice_prompt(self.choice_screen()):
                        self.telegram.send(self.tr('현재 선택 질문 화면을 확인하지 못했습니다. 선택은 전송하지 않았습니다.'))
                return
            hold_response = release_hold_response(raw_text.strip())
            if hold_response:
                self.telegram.send(hold_response)
                return
        try:
            prompt = self.prompt_from_telegram_message(message, int(update["update_id"]))
        except Exception as exc:  # noqa: BLE001
            log("TG", f"media download failed: {exc}")
            self.telegram.send(self.tr("Media delivery failed: {detail}. Please send it again to retry.", detail=exc))
            return
        if not prompt.text.strip():
            return
        if self.handle_approval_text(prompt.text):
            return
        if self.handle_choice_text(prompt.text):
            return
        if prompt.image_path and self.config.image_mode == "exec":
            self.handle_image_prompt(prompt)
            return
        if prompt.text.strip().lower() in {"/start", "/ping"}:
            self.telegram.send(self.tr('codex REPL bridge running'))
            return
        if self.handle_status_command(prompt.text):
            return
        if is_session_reset_slash_command(prompt.text):
            self.handle_clear_slash_telegram(prompt)
            return
        if self.handle_side_telegram_prompt(prompt):
            return
        log("TG", "prompt -> Codex REPL")
        self.begin_repl_typing()
        slash_command = is_codex_slash_command(prompt.text)
        queued_now = False
        if self.should_queue_telegram_inbound():
            self.queue_telegram_prompt(prompt.text, prompt.message_id)
            queued_now = True
        else:
            self.begin_telegram_prompt_tracking(prompt.text, message_id=prompt.message_id)
        try:
            self.clear_and_paste_prompt(prompt.text, "telegram prompt")
            if slash_command:
                time.sleep(0.8)
                had_slash_error = self.handle_slash_command_result(prompt.text)
                if should_stop_typing_after_slash_command(prompt.text, had_slash_error):
                    self.stop_repl_typing()
                    self.stop_long_running_progress()
                    self.clear_active_telegram_prompt()
        except Exception as exc:  # noqa: BLE001
            self.stop_repl_typing()
            self.stop_long_running_progress()
            log("REPL", f"paste failed: {exc}")
            if queued_now:
                self.unqueue_telegram_prompt(prompt.text, prompt.message_id)
                log("REPL", "queued inbound paste failed; in-flight telegram anchor kept")
            else:
                self.resolve_midreport_obligation("blocked", "codex REPL delivery failed")
                self.clear_active_telegram_prompt()
            self.telegram.send(self.tr("codex REPL delivery failed: {detail}", detail=exc))

    def ensure_signal_fifo(self) -> None:
        path = self.config.signal_path
        if path is None:
            return
        if not hasattr(os, "mkfifo"):
            raise RuntimeError("CRB_SIGNAL_PATH requires os.mkfifo support")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if not path.is_fifo():
                raise RuntimeError(f"CRB_SIGNAL_PATH exists but is not a FIFO: {path}")
            try:
                path.chmod(0o600)
            except OSError:
                pass
            return
        os.mkfifo(path, 0o600)
        try:
            path.chmod(0o600)
        except OSError:
            pass

    def signal_loop(self) -> None:
        path = self.config.signal_path
        if path is None:
            return
        while not self.stop_event.is_set():
            try:
                with path.open("r", encoding="utf-8") as fifo:
                    for line in fifo:
                        if self.stop_event.is_set():
                            break
                        self.process_signal_text(line)
            except Exception as exc:  # noqa: BLE001
                if not self.stop_event.is_set():
                    log("SIGNAL", f"read failed: {exc}")
                    time.sleep(2)

    def process_signal_text(self, raw: str) -> bool:
        prompt_text = parse_signal_prompt(raw)
        if not prompt_text:
            return False
        log("SIGNAL", "prompt -> Codex REPL")
        self.begin_repl_typing()
        slash_command = is_codex_slash_command(prompt_text)
        self.begin_telegram_prompt_tracking(prompt_text)
        try:
            self.clear_and_paste_prompt(prompt_text, "signal prompt")
            if slash_command:
                time.sleep(0.8)
                had_slash_error = self.handle_slash_command_result(prompt_text)
                if should_stop_typing_after_slash_command(prompt_text, had_slash_error):
                    self.stop_repl_typing()
                    self.stop_long_running_progress()
                    self.clear_active_telegram_prompt()
                    self.unqueue_telegram_prompt(prompt_text)
        except Exception as exc:  # noqa: BLE001
            self.stop_repl_typing()
            self.stop_long_running_progress()
            log("SIGNAL", f"paste failed: {exc}")
            self.resolve_midreport_obligation("blocked", "codex signal delivery failed")
            self.clear_active_telegram_prompt()
            self.telegram.send(self.tr("codex signal delivery failed: {detail}", detail=exc))
            return False
        return True

    def run(self) -> None:
        self.repl.verify()
        if getattr(self.repl, "supports_pane_features", True):
            self.ensure_session_file()
        self.acquire_lock()
        jsonl_thread = threading.Thread(target=self.jsonl_loop, daemon=True)
        jsonl_thread.start()
        if getattr(self.repl, "supports_pane_features", True):
            approval_thread = threading.Thread(target=self.approval_loop, daemon=True)
            approval_thread.start()
            self.prime_flow_screen_snapshot()
            self.recover_repl_liveness("startup")
            liveness_thread = threading.Thread(target=self.liveness_loop, daemon=True)
            liveness_thread.start()
        else:
            log("REPL", "native ConPTY P0: pane approval/status/liveness parity deferred")
        if self.config.signal_path is not None:
            self.ensure_signal_fifo()
            log("SIGNAL", f"fifo ready: {self.config.signal_path}")
            signal_thread = threading.Thread(target=self.signal_loop, daemon=True, name="crb-signal")
            signal_thread.start()
        control = None
        if os.environ.get('AGENT_CONTROL_ENABLED') == '1':
            try:
                from agent_control_adapters import start_control
                control = start_control(self.config.node, 'codex', self, globals())
            except ImportError:
                log('CONTROL', 'optional control module unavailable; bridge preserved')
        try:
            self.telegram_loop()
        finally:
            if control:
                control.close()
            self.stop_event.set()
            self.release_lock()


def build_repl_transport(config: Config) -> ReplTransport:
    mode = (config.transport_mode or "tmux").strip().lower()
    if mode == "tmux":
        return TmuxTransport(config)
    if mode in {"conpty", "native-windows", "windows"}:
        return ConPtyTransport(config)
    raise RuntimeError(f"unsupported CRB_REPL_TRANSPORT: {mode}")


def main() -> int:
    try:
        config = Config.from_env()
        token = load_token(config.token_file)
        bridge = Bridge(
            config,
            TelegramClient(token, config.chat_id, config.emoji, config.telegram_chunk),
            build_repl_transport(config),
        )
        # T-261206-146: 429 공유 쿨다운. CRB_FLOOD_GATE=0 이면 켜지지 않는다(예전 동작).
        bridge.telegram.enable_shared_flood_gate(config.node)
    except Exception as exc:  # noqa: BLE001
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2

    def stop(signum: int, _frame: Any) -> None:
        bridge.stop_event.set()
        bridge.release_lock()
        raise SystemExit(128 + signum)

    stop_signals = [signal.SIGINT, signal.SIGTERM]
    if hasattr(signal, "SIGHUP"):
        stop_signals.append(signal.SIGHUP)
    for signum in stop_signals:
        signal.signal(signum, stop)

    log(
        "START",
        f"node={config.node} chat={config.chat_id} transport={config.transport_mode} "
        f"suggested_generation={int(suggested_generation_enabled())} "
        f"suggested_display={int(config.suggested_reply_bubble)}",
    )
    try:
        bridge.run()
    except Exception as exc:  # noqa: BLE001
        bridge.release_lock()
        print(f"runtime error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
