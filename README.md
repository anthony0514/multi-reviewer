# multi-reviewer

이미지 폴더의 YOLO 라벨을 여러 명이 브라우저로 같이 고치는 웹 도구.
서버 한 대에서 켜두면 각자 접속해서 박스를 그리고 고칩니다. 누가 무엇을 고쳤는지는 logs 에 남습니다.

## 폴더 구조

서버는 항상 이 저장소 안의 `images\` 와 `logs\` 를 씁니다.

```
multi-reviewer\
  images\<상위폴더>\<하위폴더>\사진.jpg          라벨링할 사진 (subcam\ 같은 안쪽 폴더도 포함)
  images\<상위폴더>\<하위폴더>\사진.txt          그 사진의 YOLO 라벨 (모든 사람 박스를 합친 파일 하나)
  images\<상위폴더>\<하위폴더>\classes.txt       그 폴더 YOLO 번호의 클래스 순서
  images\<상위폴더>\<하위폴더>\frames.csv        (있으면) 사진별 거리 표시에 씀
  logs\<상위폴더>\<하위폴더>\edits.jsonl         편집 기록 (폴더마다 1파일, 한 줄 = 한 번 편집)
```

예:

```
images\GT_main_c1\090023_078_c1\090022_986_35.45m.jpg
images\GT_main_c1\090023_078_c1\090022_986_35.45m.txt
images\GT_main_c1\090023_078_c1\subcam\090023_078_c1.jpg
logs\GT_main_c1\090023_078_c1\edits.jsonl
```

- `_` 나 `.` 으로 시작하는 폴더는 목록에서 숨깁니다. 상위 폴더에 있는 파일(marks.csv 등)은 무시합니다.
- `sensor\` 폴더는 사진 폴더로 보지 않습니다.
- `images\`, `logs\` 안의 내용은 git 에 올라가지 않습니다 (`.gitignore`).

## 설치 (처음 한 번)

필요한 것: Windows, Python 3.9 이상 (python.org 설치본, 설치할 때 "Add python.exe to PATH" 체크), git.
PowerShell 에서는 앞에 `.\` 를 꼭 붙입니다 (cmd 에서도 그대로 됩니다).

```bat
git clone https://github.com/anthony0514/multi-reviewer.git
cd multi-reviewer
.\init.bat
```

`init.bat` 은 `.venv` 를 만들고, 접속 비밀번호를 물어서 `%USERPROFILE%\.c1_review\password.txt` 에 저장합니다.
비밀번호를 바꾸려면 `.\init.bat /password` (바꾸면 모두 다시 로그인).

## 실행

1. 사진 폴더를 `images\<상위폴더>\` 아래에 넣습니다. (예: `images\GT_main_c1\090023_078_c1\...`)
2. `.\run.bat`
3. 다른 PC 에서 `http://서버IP:8765/` 로 접속합니다.

- 처음 실행할 때 Windows 방화벽이 물어보면 "허용" 을 눌러야 다른 PC 가 접속할 수 있습니다.
- `run.bat` 창을 닫으면 서버가 꺼집니다.
- 포트 / 주소 (기본 8765, 0.0.0.0): PowerShell 은 `$env:PORT=9000`, cmd 는 `set PORT=9000` 한 뒤 `.\run.bat` (주소는 `HOST`).
- 도메인 이름으로 접속하면 허용해야 합니다: `.\run.bat --allow-host review.회사.com`
  (또는 `%USERPROFILE%\.c1_review\allow_hosts.txt` 에 한 줄씩). IP 주소, 점 없는 서버 이름, `*.ts.net` 은 그냥 됩니다.

## 사용법

1. 이름 + 비밀번호로 로그인 (30일 유지). 이름은 편집 기록과 박스에 표시됩니다.
2. 상위 폴더 선택. 왼쪽에 하위 폴더 목록 (라벨 수, 지금 작업 중인 사람 ●).
3. 위쪽 띠에서 사진 선택 (main 거리, subcam, 박스 수 표시). 고치면 바로 저장됩니다.

| 조작 | 하는 일 |
|---|---|
| 왼쪽 드래그 | 박스 그리기 (선택된 클래스) |
| 1 ~ 9, 0 (1→0 빠르게 = 10) | 클래스 고르기. 박스 위에 마우스를 두고 누르면 그 박스 클래스를 바꿈 |
| 우클릭 | 박스 지우기 |
| 휠 / 우클릭 드래그 | 확대·축소 / 이동 |
| F, 더블클릭 | 화면 맞춤 |
| A D, ← → | 이전 / 다음 사진 |
| W S, ↑ ↓ | 이전 / 다음 폴더 |
| Backspace, Ctrl+Z | 내가 방금 한 편집 되돌리기 |
| H | 단축키 도움말 |
| 🧾 기록 | 이 폴더의 편집 기록 |
| 📁 폴더 | 다른 상위 폴더로 |

- 누구나 모든 박스를 고치고 지울 수 있습니다. 박스 옆 이름은 그 박스를 그린 사람입니다
  (이 도구 이전에 있던 박스는 이름 없이 보입니다). 내가 아닌 사람 박스는 점선.
- 다른 사람이 고친 내용은 3초 안에 화면에 반영됩니다.
- 두 사람이 같은 사진을 거의 동시에 고치면 늦은 쪽 저장이 막히고, 그 사진을 최신 내용으로 다시 불러옵니다.

## 라벨 / 기록 형식

- `사진.txt`: YOLO (`클래스번호 cx cy w h`, 0~1). 박스가 모두 지워지면 txt 도 지웁니다.
- `classes.txt`: 그 폴더의 클래스 순서. 이미 있으면 그 순서를 그대로 씁니다. 없으면 `src\classes.json` 순서로 만듭니다.
  새 클래스가 생기면 맨 뒤에 붙입니다 (기존 번호는 안 바뀜).
- `src\classes.json`: 화면에 보이는 클래스 (id, 한글 이름, 색). id 는 라벨링 시작 뒤에 바꾸지 마세요.
- `edits.jsonl` 한 줄 예:

```json
{"t": "2026-12-01 19:35:06", "who": "안재현", "img": "subcam/090023_078_c1.jpg", "action": "edit",
 "added": 1, "removed": 1, "before": [["rutting", 0.6, 0.6, 0.2, 0.2, "김나혜"]],
 "after": [["pothole", 0.6, 0.6, 0.2, 0.2, "안재현"]]}
```

  `before` / `after` 는 `[클래스, cx, cy, w, h, 그린 사람]`. action 은 add / delete / edit.

## 보안

- 모든 접속에 로그인 필요. 비밀번호 5번 틀리면 15분 잠김, 전체 실패가 많으면 로그인 잠시 닫힘.
- 요청 수 / 크기 / 동시 연결 수 제한, CSRF 헤더 검사, Host 헤더 허용 목록.
- 브라우저는 `images\` 안의 목록에 있는 사진만 읽고 쓸 수 있습니다 (경로 조작 차단).
- 로그인 정보는 `%USERPROFILE%\.c1_review\sessions.json` (비밀번호 자체는 저장 안 함).
