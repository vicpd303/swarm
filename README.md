# 스웜

Claude Code, Codex, Antigravity(agy), Grok Build를 이미 쓰는 구독으로 함께 돌리는 Mac 앱. 할 일을 채팅으로 적으면 계획을 세워 모델들에게 나눠 맡기고, 테스트와 교차 리뷰를 거쳐 하나로 합친다.

- API 키를 쓰지 않는다. 환경변수에 API 키가 있어도 에이전트에게 넘기지 않는다.
- 작업은 git worktree에서 따로 하고 결과는 `swarm/<실행 ID>/integration` 브랜치에 모은다. 원래 브랜치는 바꾸지 않는다.
- 화면은 이 컴퓨터(127.0.0.1)에서만 열린다.

## 설치

필요한 것: macOS 12 이상, Python 3.9 이상, git, Xcode 명령줄 도구(빌드용, `xcode-select --install`), 쓰려는 CLI와 각 구독.

```sh
./build.sh install
```

`/Applications/Swarm.app`을 열면 Swift(AppKit+WKWebView) 기본 창으로 열린다. CLI 로그인은 왼쪽 위 "구독"에서 확인한다.

앱 없이 실행하기(개발용):

```sh
python3 swarm_ui.py ~/code/my-app
```


## Windows

Windows용 실행 파일은 [Swarm.exe 바로 다운로드](https://github.com/vicpd303/swarm/releases/latest/download/Swarm.exe)에서 받는다. 릴리스 목록은 [Releases](https://github.com/vicpd303/swarm/releases/latest)에 있다.

## 쓰는 법

1. 폴더 버튼으로 커밋이 하나 이상 있는 git 저장소를 추가한다.
2. 할 일을 적는다. 정찰과 계획이 끝나면 계획 카드가 나온다.
3. 카드의 "편집 사항 있어?"에 말하거나 직접 눌러 담당 모델, 명령, 검토 사항을 고친다. 테스트와 준비 명령은 저장소를 보고 채워진다.
4. 실행을 누른다. 끝나면 변경 내용을 보고 직접 병합한다.

## 역할별 모델 순서

앞 모델이 실패하면(한도 소진 포함) 다음으로 넘어간다. `swarm.py` 위쪽에서 바꾼다.

| 역할 | 순서 |
|---|---|
| 정찰 | Grok, Neon, Helium |
| 계획 | Opus, Astra, Neon |
| 구현 | 계획의 담당(Astra 약 70%, Opus 약 30%), 실패하면 Astra, Opus, Carbon |
| 리뷰 | Opus, 그다음 Neon과 Astra 함께, 그다음 Sol. 코드를 쓴 회사의 모델은 제외 |
| 수정 | 1차는 작성자, 그다음 Orchestrator, Opus |

## 서비스 연결

왼쪽 위 "플러그인"에서 Notion, Linear, Sentry 계정을 연결한다. GitHub는 `gh auth login`을 쓴다.

- 읽기: Claude가 읽어서 참고 자료로 적고 모든 모델에게 넘긴다.
- 쓰기: 모델은 제안만 한다. 사용자가 내용을 보고 실행을 눌러야 나간다.
- 토큰은 `~/.swarm-accounts.json`(본인만 읽기)에 저장되고 해당 서비스로만 보낸다.

## 파일

| 파일 | 하는 일 |
|---|---|
| `swarm.py` | 계획, 구현, 테스트, 리뷰, 병합. 단독 실행 가능(`python3 swarm.py doctor`) |
| `swarm_ui.py` | 로컬 서버 |
| `swarm_ui.html` | 화면 |
| `accounts.py` | 서비스 로그인(OAuth)과 MCP 호출 |
| `quota.py` | 구독별 남은 사용량 기록과 모델 순서 조정 |
| `selfcheck.py` | 관리자 채팅이 Swarm을 고칠 때 쓰는 자체 검사 |
| `mac/` | Swift 앱 소스(`Swarm.swift`), 앱 정보, 아이콘, 예전 실행 스크립트(`swarm`, 번들에는 안 들어감) |

프로젝트 목록은 `~/.swarm-ui.json`, 실행 기록은 각 저장소 옆 `<저장소>-swarm/`에 남는다.

## 확인된 범위

실제 CLI로는 정찰과 계획까지 확인했다. 구현부터 병합까지와 서비스 로그인은 모의 CLI와 모의 서버로만 시험했다.
