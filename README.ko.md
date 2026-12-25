# Codex Telegram Bridge

[English](README.md) · [한국어](README.ko.md) · [Web guide · 웹 설명서](https://product.kangdaejong.com/codex-telegram-bridge/) · [Web verification](docs/feature-map.md)

> **보안 업데이트 (0.9.25):** 0.9.24 이하에서는 아무도 답하지 않은 Codex 허가 창을 브릿지가 대신 허락할 수 있었습니다. `pipx upgrade codex-telegram-bridge`(pip로 설치했으면 `pip install -U codex-telegram-bridge`)로 업데이트한 뒤 브릿지를 다시 켜세요. WSL 없이 윈도에서 바로 쓰는 Codex는 아직 고쳐지지 않았습니다.

> **합친 판이 나왔어요:** 텔레그램·슬랙·디스코드와 여러 AI를 한 프로그램에서 쓰는 [통합 브릿지](https://github.com/ssamssae/unified-bridge)를 공개했어요. 이 브릿지는 그대로 쓸 수 있어요.

컴퓨터에서 실행 중인 Codex CLI를 텔레그램으로 조작하는 브릿지입니다.
휴대폰에서 질문·이미지·영상·음성·파일을 보내고, 같은 Codex 대화의 답변을
텔레그램으로 받습니다. Codex 전용이며 별도 AI 대화를 만들지 않습니다.

## 빠른 시작

Python 3.10 이상과 로그인된 Codex CLI가 필요합니다. macOS·Linux·WSL에서
실행 중인 터미널과 연결하려면 `tmux`도 설치되어 있어야 합니다.

1. 브릿지를 설치합니다.

   ```bash
   pipx install codex-telegram-bridge
   ```

2. 텔레그램의 공식 [@BotFather](https://t.me/BotFather)에서 `/newbot`을
   보내 개인 봇을 만듭니다. 받은 토큰은 비밀번호처럼 보관하고, 다음 단계의
   **로컬 터미널 설정 화면에만** 입력하세요. 봇 채팅이나 저장소에 올리지 마세요.

3. 첫 번째 터미널에서 Codex를 실행합니다.

   ```bash
   tmux -L codex new -s codex
   codex
   ```

4. 두 번째 터미널에서 설정을 시작합니다.

   ```bash
   codex-telegram-bridge setup --language ko
   ```

   설정 안내에 따라 토큰을 입력하고, 새 봇과의 채팅에서 `/start`를 보내세요.
   설정 도구가 허용할 채팅을 확인하고 백그라운드 서비스를 설치합니다.
   설정 도구의 터미널 안내는 영어이며 `--language ko`는 브릿지의 텔레그램
   안내 언어를 지정합니다.

5. `codex-telegram-bridge doctor`로 설정을 점검한 뒤 봇에 `/ping`을 보냅니다.
   이어서 짧은 질문을 보내 컴퓨터의 같은 Codex 창으로 전달되는지, 최종 답변이
   텔레그램으로 돌아오는지 확인합니다.

### 제작자와 똑같이 쓰기 (한 줄 설치)

```bash
pipx install codex-telegram-bridge && codex-telegram-bridge setup --like-author --language ko
```

사람 손이 필요한 일은 둘뿐입니다. BotFather에서 봇을 만들어 토큰을 받는 것과, 그 봇에 `/start`를 보내는 것.
나머지는 자동입니다. 설정 파일과 아래 스위치 2개(기존 설정 파일은 먼저 백업), 상시 서비스와 워치독,
tmux 세션 `codex`/`codex`와 그 안의 Codex 실행, 그리고 폰→터미널→폰·터미널→폰 두 방향을 실제로
한 번씩 돌려 보는 자가 점검까지 합니다. macOS·Linux·WSL에서 `tmux`와 REPL 모드로 동작합니다.
대화식 설정 도구도 첫 질문으로 `Use the author's setup (recommended)? [Y/n]`을 묻고 기본값은 예입니다.

| 스위치 | 하는 일 |
| --- | --- |
| `CRB_FLOW_MIRROR=1` | 작업 흐름 카드와 그 카드의 중지·바로 보내기 버튼. 폰에서 보낸 질문과 터미널에서 친 질문 모두 |
| `CRB_TELEGRAM_FALLBACK_SECONDS=0` | 폰 질문이 오래 걸릴 때 따로 보내던 진행 안내를 끕니다. 흐름 카드가 이미 진행을 보여 줍니다 |

Codex 훅은 설치하지 않습니다. 브릿지는 Codex 자체 세션 기록을 읽습니다.

그다음부터는 어느 터미널에서든 `codex-tg`를 치면 브릿지가 보는 바로 그 Codex 세션에 붙습니다.
세션이 없으면 먼저 만듭니다. 폰과 터미널이 같은 세션을 씁니다. 따로 연 Codex 창은 폰과 연결되지 않으며,
`codex-telegram-bridge doctor`가 그런 창을 보면 경고합니다.
`setup --like-author --dry-run`은 아무것도 바꾸지 않고 할 일만 보여 줍니다.

### Windows

네이티브 Windows에서는 `tmux` 없이 텍스트 전용 `exec` 모드를 쓸 수 있습니다.

```powershell
codex-telegram-bridge setup --mode exec --language ko
```

실행 중인 터미널 대화와 미디어를 함께 쓰려면 WSL과 `tmux`를 사용하세요.
설치 명령과 확인 방법은 [Windows 상세 안내](README.md#windows-quickstart-5-min)에 있습니다.

## 언어 변경

연결한 텔레그램 봇에서 다음 명령을 보냅니다.

| 명령 | 동작 |
| --- | --- |
| `/language` | 현재 언어와 변경 방법 표시 |
| `/language ko` | 한국어 안내 사용 |
| `/language en` | 영어 안내 사용 |

언어 선택은 브릿지가 재시작되어도 유지됩니다. 새 설치의 기본값은 영어입니다.
수동 설정에서는 `TAB_LANGUAGE=ko`를 사용할 수 있고, `CRB_LANGUAGE`가 함께
있으면 그 값이 우선합니다. 채팅에서 저장한 선택이 환경설정의 기본값보다 우선합니다.
지원하지 않는 언어를 명령으로 입력하면 기존 선택을 유지하고 사용법을 안내합니다.

번역하는 항목은 브릿지가 작성하는 연결 안내, 승인·선택 카드 안내, 질문 복구
버튼과 제출 상태 등입니다. **사용자의 질문, Codex 답변, 코드, 실제 질문·선택지,
외부 도구의 오류 내용은 원문 그대로 유지합니다.** 언어 선택이 Codex의 모델이나
답변 언어를 바꾸지는 않습니다. 별도 번역 서비스·API 키·번역 요금은 없습니다.

## 자주 쓰는 기능

| 기능 | 사용 방법 |
| --- | --- |
| 연결 확인 | `/ping` |
| Codex 상태 확인 | `repl` 모드에서 `/status` |
| 선택 질문 복구 | `repl` 모드에서 `/choices` |
| 승인·선택 답변 | 현재 질문 카드의 버튼 선택 |
| 직접 답변 | 카드가 직접 입력을 요청한 경우 해당 메시지에 답장 |
| 이미지·음성·파일 | `repl` 모드에서 봇으로 전송 |

질문 카드에서 지원하지 않는 자유 답변이나 만료된 질문에 대한 답장을 보내도
일반 Codex 입력으로 자동 전환하지 않습니다. 제출 여부가 불명확할 때도
답변을 자동 재전송하지 않습니다. 화면 안내에 따라 최신 질문을 확인하세요.

## 문제 해결과 상세 문서

- 연결이 안 되면 `codex-telegram-bridge doctor`를 실행하고, `repl` 모드에서는
  설정한 `tmux` 세션에 Codex가 실행 중인지 확인하세요.
- 언어가 바뀌지 않으면 `/language`로 저장된 선택을 확인한 뒤 다시 선택하세요.
  저장에 실패하면 기존 언어를 유지하고 실패 안내를 보냅니다.
- [언어 설정·검증 경로](docs/i18n.md)
- [전체 설정 항목](README.md#configuration)
- [미디어 지원](README.md#repl-mode-media-support)
- [설치·서비스 관리](README.md#setup-commands)
- [영문 전체 문서](README.md)

추가 언어는 저장소의 `bridge_i18n.py` 번역표와 검사를 확장해 제공할 수 있습니다.
이 문서는 한국어 시작 안내이며 고급 운영·진행 보고와 전체 기술 문서는 영어 문서를 참고하세요.
