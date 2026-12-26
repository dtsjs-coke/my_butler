# 자동 백업 설정·복구 안내

매일 새벽 4시(한국 시각)에 S9 가 데이터를 압축·암호화해서 내 Google Drive 의 `Butler 백업` 폴더에 올립니다.
S9 는 **올리기만** 할 수 있고 Drive 의 파일을 읽거나 지우지 못합니다.

> "(확인 필요)" 표시는 실제 계정 화면으로 확인하지 못한 문구입니다. 화면의 말이 조금 달라도 같은 뜻의 메뉴를 고르면 됩니다.

## 먼저 알아둘 것: 암호를 S9 밖에도 보관하세요

백업 파일은 `BACKUP_PASSPHRASE` 로만 풀 수 있습니다. S9 가 고장 나면 S9 의 `.env` 도 함께 사라집니다.
**암호를 잃으면 백업은 아무도, 어떤 방법으로도 복구할 수 없습니다.** 비밀번호 관리자나 종이에 꼭 적어 두세요.

## 설정 순서

### 1. 암호와 토큰 만들기 (PC)

```
python scripts/backup_setup.py
```

화면에 나온 값을 안전한 곳에 복사해 둡니다. 한 번만 보여 줍니다.

### 2. Apps Script 붙여넣기 (Google)

1. https://script.google.com 에서 **새 프로젝트**를 만듭니다. (확인 필요)
2. `Code.gs` 내용을 지우고 `docs/backup/apps_script/Code.gs` 를 통째로 붙여넣습니다.
3. **프로젝트 설정 → "appsscript.json 매니페스트 파일을 편집기에 표시"** 를 켭니다. (확인 필요)
4. 편집기의 `appsscript.json` 을 `docs/backup/apps_script/appsscript.json` 내용으로 바꿉니다.
5. **프로젝트 설정 → 스크립트 속성**에서 속성 `BACKUP_TOKEN` 을 추가하고 값에 1번의 토큰을 넣습니다. (확인 필요)
6. 처음 사용하는 계정은 Google Cloud 의 Drive API 사용 설정을 요구할 수 있습니다. 안내가 나오면 켭니다. (확인 필요)

### 3. 배포하고 주소 복사 (Google)

1. 오른쪽 위 **배포 → 새 배포 → 유형: 웹 앱**. (확인 필요)
2. 실행 사용자: **나**, 액세스 권한: **모든 사용자**. (확인 필요)
   - 주소를 아는 사람이 접속할 수는 있지만 토큰이 맞아야만 저장되고, 읽는 기능은 없습니다.
3. 권한 승인 화면에서 내 계정을 고릅니다. "확인되지 않은 앱" 경고가 나오면 **고급 → 이동**을 누릅니다. (확인 필요)
4. `https://script.google.com/macros/s/.../exec` 로 끝나는 **웹 앱 URL** 을 복사합니다.
   - 회사·학교 계정의 `/a/macros/...` 형태 주소는 지원하지 않습니다.

`Code.gs` 를 고친 뒤에는 **배포 관리 → 수정 → 새 버전**으로 다시 배포해야 반영됩니다. (확인 필요)

### 4. S9 설정

`~/dev_pjt/my_butler/.env` 에 세 줄을 넣고 저장합니다.

```
BACKUP_PASSPHRASE=(1번의 암호)
BACKUP_UPLOAD_TOKEN=(1번의 토큰)
BACKUP_UPLOAD_URL=(3번에서 복사한 주소)
```

그다음 butler 를 재시작합니다. **실거래를 켜 두었으면 장이 닫혀 있을 때 재시작하세요.** 재시작하는 동안에는 손절도 멈춥니다.

```
pm2 restart butler
```

### 5. "지금 백업" 시험

PC 나 휴대폰 브라우저에서 Butler 대시보드에 관리자로 로그인하고 **홈** 화면 아래쪽의 **백업** 줄에서 **지금 백업**을 누릅니다.
"설정 필요"라고 나오면 4번의 `.env` 세 줄과 재시작을 다시 확인합니다.

- 1~2분 뒤 "마지막 성공" 시각이 바뀌고 Drive 에 `Butler 백업/butler_날짜_시각.bkp` 가 보이면 성공입니다.
- "최근 실패" 문구가 나오면 그 내용을 확인합니다. `unauthorized` 는 토큰이 서로 다른 경우입니다.
- 처음 성공하면 Discord 상태 채널에 한 번 알림이 옵니다.

**처음 한 번은 아래 복구 방법까지 해 보고 파일이 열리는지 확인하세요.**

## 복구 방법 (PC)

### PC 준비

복구 스크립트는 `cryptography`, `requests` 가 설치된 파이썬이 필요합니다.
이 PC 에서는 `C:\Users\user\butler_pjt\venv312\Scripts\python.exe` 를 씁니다.
패키지가 없다는 오류가 나면 같은 파이썬으로 설치합니다.

```
C:\Users\user\butler_pjt\venv312\Scripts\python.exe -m pip install cryptography requests
```

### 백업 풀기

1. Drive 의 `Butler 백업` 폴더에서 원하는 `.bkp` 파일을 내려받습니다.
2. 저장소의 `my_butler` 폴더에서 실행합니다. 두 번째 값은 **새로 만들 빈 폴더**입니다.

```
C:\Users\user\butler_pjt\venv312\Scripts\python.exe scripts\restore_backup.py C:\Downloads\butler_20260101_040000.bkp C:\butler_restore
```

3. 암호를 입력하면 새 폴더 안에 `data/`, `core/agent_state/` 가 풀립니다.
   매매 계좌(가상, 실거래)는 모두 꺼진 채로 풀리고, 몇 개를 껐는지 화면에 알려 줍니다.

### S9 에 옮기기 (순서대로)

0. **멈추기 전에 확인**: 실거래 화면에서 **봇 끄기**를 누르고, 토스 앱에 미체결 주문이 없는지 봅니다.
1. **butler 멈춤**: `pm2 stop butler`
2. **지금 S9 파일 따로 보관**:
   `cd ~/dev_pjt/my_butler && cp -r data ~/butler_data_before_restore && cp -r core/agent_state ~/butler_agent_state_before_restore`
3. **필요한 파일만 옮깁니다.** 운영 폴더를 통째로 덮어쓰지 않습니다.
   - `trade_accounts/real` 은 백업한 때의 거래 장부입니다. 그 뒤에 사고판 것이 빠져 있으므로 S9 의 장부를 읽을 수 없을 때만 옮깁니다.
4. **켜짐으로 남은 계좌가 없는지 확인**: `grep -l '"running": true' data/trade_accounts/*/run.json` 에 아무것도 나오지 않아야 합니다.
5. **시작**: `pm2 start butler`
6. **토스 앱에서 보유 주식과 미체결 주문을 확인**합니다. 확인한 뒤에 화면에서 계좌를 다시 켭니다.

## 이상한 백업이나 알림이 보이면

모르는 백업 파일이 Drive 에 있거나 `daily_limit` 알림이 오면 `BACKUP_TOKEN` 을 새로 만듭니다
(Apps Script 의 스크립트 속성과 S9 `.env` 의 `BACKUP_UPLOAD_TOKEN` 을 같은 새 값으로 바꾸고 butler 재시작).
휴지통으로 옮겨진 백업은 Drive **휴지통에서 30일 안에** 되살릴 수 있습니다.

## 백업에 들어가지 않는 것

- `.env` (API 키와 비밀번호), `data/vwap_secret.key` 등 비밀 키
- 뉴스 캐시(`news.json`), 받아 둔 시세(`trade_cache`, 예전 것은 `replay_cache`), 지운 가상 계좌(`trash`), 임시 파일

새 기기로 옮길 때는 `.env` 를 다시 만들어야 하고, 토스 연결 키는 비밀 키가 없어 풀 수 없으므로 주식 화면의 도움말에서 다시 넣어야 합니다.

## 동작 요약

- 매일 04:00 1회. butler 를 04:00 뒤에 켰는데 그날 04:00 이후 성공 기록이 없으면 시작 10분 뒤 실행.
- 파일 이름의 시각은 Apps Script 가 한국 시각으로 정합니다. 하루 업로드는 10개까지입니다.
- 실패하면 10분 간격으로 모두 3번 시도하고, 그래도 실패하면 상태 채널에 하루 1번 알림.
- Drive 에는 최근 30일 파일을 모두 남깁니다. 그보다 오래된 것은 최근 30개와 달마다 첫 백업(최근 12개월)만 남기고 휴지통으로 옮깁니다.
- 백업 파일이 20MB 를 넘으면 저장한 백테스트 결과를 빼고 다시 만들고, Butler 첫 화면의 백업 줄에 뺐다고 적습니다. 그래도 넘으면 올리지 않고 실패로 알립니다.
