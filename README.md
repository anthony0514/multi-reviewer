# multi-reviewer

서브카메라(c1) / Main 카메라 이미지를 보면서 불량 박스를 라벨링하는 웹 도구.
서버 한 대에서 켜두면 여러 명이 브라우저로 접속해 동시에 작업합니다.

## 구성

| 경로 | 내용 |
|---|---|
| `init.sh` | 처음 한 번: 가상환경 + 패키지 설치 |
| `run.sh` | 서버 실행 스크립트 |
| `requirements.txt` | PPT 기능용 패키지 (본체는 표준 라이브러리만) |
| `src/c1_review.py` | 도구 본체 (Python 표준 라이브러리만 사용) |
| `src/classes.json` | 라벨 클래스 목록 (여기서 수정) |
| `src/make_ppt.py` | 불량 PPT 만들기 (`pip install python-pptx` 필요) |
| `docs/사용법_도구.txt` | 화면 사용법, 단축키 |

필요한 것: Python 3.9 이상.

## 설치

```bash
git clone https://github.com/anthony0514/multi-reviewer.git
cd multi-reviewer
./init.sh          # .venv 만들고 requirements.txt 설치 (PPT 기능용)
```

`run.sh` 는 `.venv` 가 있으면 그 파이썬을 씁니다.

## 처음 한 번: 접속 비밀번호

```bash
mkdir -p ~/.c1_review
printf '%s' '비밀번호' > ~/.c1_review/password.txt
chmod 600 ~/.c1_review/password.txt
```

비밀번호 파일이 없으면 `run.sh` 가 실행되지 않습니다. (코드 안의 기본값 `123` 을 쓰지 않도록)

## 실행

```bash
./run.sh /경로/이미지폴더
```

이미지폴더 안에 날짜 폴더들이 있으면 됩니다.

```
이미지폴더/
  20261122/  subcam/  maincam/  stereo/  gps.zip  georeference.zip
  20261123/  ...
```

- `subcam` 이 있는 폴더만 날짜 폴더로 보입니다. `_` 나 `.` 으로 시작하는 폴더는 숨깁니다.
- 결과는 각 날짜 폴더 안 `<날짜>_불량/` 에 저장됩니다 (`GT_main_c1`, `special_defects`, `labels`).
- 결과를 다른 곳에 모으기: `./run.sh /경로/이미지폴더 --out-base /결과경로` (→ `/결과경로/20261122`)
- 날짜 폴더 하나만 바로 열기: `./run.sh /경로/이미지폴더/20261122`
- 포트 / 주소: `PORT=9000 HOST=127.0.0.1 ./run.sh ...` (기본 8765, 0.0.0.0)
- 계속 켜두기: `nohup ./run.sh /경로/이미지폴더 > review.log 2>&1 &` 또는 tmux

## 접속

브라우저에서 `http://서버IP:8765/`

1. 이름 + 비밀번호 (30일 유지)
2. 작업할 날짜 폴더 선택. 옆에 "열려 있음 · 작업 중: 누구" 가 보입니다.
   처음 여는 날짜는 GPS / 이미지 목록을 읽느라 몇 분 걸릴 수 있습니다 (다음부터 캐시).
3. 위쪽 `📅 날짜` 버튼으로 다른 날짜로 바꿉니다. 새로고침(F5) 하면 보던 날짜로 돌아갑니다.

도메인 이름으로 접속하면 그 이름을 허용해야 합니다:
`./run.sh /경로/이미지폴더 --allow-host review.회사.com` (또는 `~/.c1_review/allow_hosts.txt` 에 한 줄씩).
IP 주소, 점 없는 서버 이름, `*.ts.net` 은 설정 없이 됩니다.

## 여러 명 작업

- 각자 라벨은 `labels/labels_<이름>.json` 에 따로 저장되고, 박스에 "클래스 · 이름" 이 표시됩니다.
- 내 박스는 실선, 다른 사람 박스는 점선. 다른 사람 변경은 3초 안에 보입니다.
- 서로 다른 날짜를 동시에 작업해도 섞이지 않습니다.
- 박스를 그리면 Space 없이 GT 폴더에 자동 저장됩니다.
- 내 박스 위에 마우스를 두고 숫자키를 누르면 그 박스 클래스가 바뀝니다.
- Main 화면: 휠 확대, 우클릭 드래그 이동, `F` 또는 더블클릭으로 화면 맞춤.

## 보안

- 비밀번호 5번 틀리면 15분 잠김, 전체 실패가 많으면 로그인 잠시 닫힘.
- 요청 수 / 크기 / 동시 연결 수 제한, CSRF 헤더 검사, Host 헤더 허용 목록.
- 로그인 정보는 `~/.c1_review/sessions.json` (비밀번호 자체는 저장 안 함).

## 기존 라벨 옮기기

`labels_*.json` 을 그 날짜 결과 폴더의 `labels/` 에 넣으면 이어서 작업됩니다.
예: `이미지폴더/20261122/20261122_불량/labels/labels_안재현.json`
