# 내 차 관리 탭(`/car`) — 설계 문서

- **작성일**: 2026-11-27
- **작성**: senior-dev (멀티에이전트 오케스트레이터)
- **상태**: 운영 중 — 1차(차량·관리 기록·휴지통·알림)와 2차(예약) 모두 구현·S9 배포·push 완료 (2026-12-05 기준)
- **대상 프로젝트**: `C:\Users\user\butler_pjt\dev_pjt\my_butler`
- **관련 ADR**: [ADR-0013](adr/0013-car-manager-trash-reauth-alerts.md) (휴지통 데이터 모델 · 차량 삭제 재인증 경로 · 알림 방식), [ADR-0011](adr/0011-butler-auth-boundary.md) (인증 경계 — 이 기능이 재사용), [ADR-0014](adr/0014-car-plans-separate-array.md) (예약(미래 일정) 데이터 모델 · 완료 처리 · 주행거리 기준값)
- **2차 확장 (2026-12-01)**: 예약(미래 일정) 기능 — **10장**. 구현·배포 완료(커밋 `f296ba6`). 10장과 1~9장이 다르면 10장이 우선이며, 바뀐 기존 절에는 "(→ 10장)" 표시를 해 두었습니다.
- **범위 밖**: 2단계(비용 통계·차트), 사진 업로드, 주유 기록(카테고리만 나중에 추가할 수 있게 구조를 잡아 둠)

## 새 세션용 빠른 안내 (먼저 읽기)

처음 이 기능을 맡는 세션은 이 절만 읽고 시작한 뒤, 필요한 장만 찾아 읽으십시오. 아래 1~10장은 구현 당시의 설계 명세입니다(10장이 1~9장보다 우선).

**무엇인가**: butler 웹(Flask) 사이드바의 "내 차" 탭. 차량별로 정비·관리 기록(날짜·주행거리·비용)을 남기고, 다음 예정(날짜/주행거리 간격)을 계산하고, km 없이 미래 예약을 잡고, 기한이 다가오면 디스코드 '자동차점검' 채널로 알린다. 로그인 필수(차량번호는 개인정보).

**파일 지도**
| 역할 | 파일 |
|---|---|
| 도메인 로직·저장(락·원자적 쓰기·`.bak`) | `core/car_manager.py` (`now_kst()`는 카드 기능도 사용 — 이름·동작 변경 금지) |
| 디스코드 알림 루프 | `core/car_alerts.py` (채널 `config/constants.py`의 `CAR_CHANNEL_ID`) |
| 라우트(Blueprint `car_bp`) | `api/car_api.py` — `/car`, `/api/cars…`, `/api/car_records…`, `/api/car_plans…` |
| 차량 삭제 재인증 | `api/reauth.py` (`verify_admin_password`는 카드 기능도 사용) |
| 화면 | `api/templates/car.html` (사용자 입력은 `textContent`로만 — 같은 출처에 VWAP 실거래 화면) |
| 데이터(운영) | S9의 `data/cars.json`, `data/car_alert_state.json` — git에 없고 `sync_s9.py` 제외 목록에 있음 |
| 결정 기록 | ADR-0013(휴지통·재인증·알림), ADR-0014(예약 = 별도 `plans` 배열) |
| 사용자용 요약 | Obsidian `01.개발_PJT\01. Butler PJT\07. 내 차 관리\` |

**테스트** (네트워크 차단 하네스 포함, 실제 Toss/Discord에 닿지 않음 — 7장):
`PYTHONUTF8=1 ../../venv312/Scripts/python.exe test_car_manager.py` (315건) ·
`PYTHONUTF8=1 ../../venv312/Scripts/python.exe scripts/test_car_api.py` (213건). 2026-12-03 기준 전부 통과.

**배포 시 주의**
- 실제 기록은 S9에서만 입력·보관된다. 로컬 `data/`를 S9로 보내지 말 것(제외 목록 유지).
- 같은 저장소에서 다른 세션(카드 관리 등)이 미커밋 작업 중일 수 있다 → 그때는 작업 폴더 전체가 아니라 **커밋된 HEAD만** 보낸다(`git archive HEAD` → `sync_s9.transfer_with_retry`, 원격 삭제 없음). 배포 전 상대 세션에 알린다.
- `pm2 restart butler` 전에 VWAP 봇 실행 플래그(`*_is_running`)가 모두 false인지 확인(재시작 시 실매매 자동 재개 위험, ADR-0016). S9 명령은 timeout/nice로 가볍게.
- ADR 번호: 0012는 VWAP 4단계용 예약, 0015는 카드. 새 ADR은 마지막 번호 다음을 쓴다.

**이력**: 1차 `8a1fc87`(2026-11-27) → 2차 예약 `f296ba6`(12-01) → 경미 수정 `8693cbe`(12-03: 완료 취소한 기록을 복원하면 예약을 다시 완료 처리, 지난 예약 날짜 화면 검사를 서버 규칙과 동일하게). 모두 S9 배포·GitHub push 완료.

**남은 후보(미착수)**: 비용 통계·차트, 사진 업로드, 주유 기록(카테고리 추가만 하면 되게 구조는 있음) — 9장·10-9 참고.

---

이 문서는 junior-dev(백엔드)와 ui-dev(화면)가 **서로 기다리지 않고 병렬로** 작업할 수 있도록 데이터 스키마와 API 계약을 확정한 것입니다. 필드명·엔드포인트·응답 형태·`reason` 코드는 양쪽이 지켜야 하는 약속이며, 바꿔야 할 이유가 생기면 먼저 오케스트레이터에게 알리십시오.

> ADR 번호 메모: 0012 는 ADR-0007~0011 에 "VWAP 4단계(전략 재연구) ADR" 용으로 이미 예약돼 있습니다(5개 문서에 명시). 0011 때처럼 번호를 다시 고치는 일을 막으려고 이 기능은 **0013** 을 씁니다.

---

## 0. 먼저 읽어야 할 경고 (구현 전 필독)

### 0-1. 구현 1순위: `sync_s9.py` 제외 목록 등록

`dev_pjt/sync_manager/sync_s9.py` 의 `BASE_EXCLUDES` 에 아래 6개 항목을 **다른 어떤 코드보다 먼저** 추가합니다. `data/liquor_purchases.json` 줄 바로 아래에 넣으십시오. 원자적 쓰기용 임시 파일(`.tmp`)까지 넣는 것은 VWAP 파일들(`data/vwap_trades_*.json.tmp`)과 같은 관례입니다.

```python
"data/cars.json", "data/cars.json.tmp", "data/cars.bak.json", "data/cars.bak.json.tmp",
"data/car_alert_state.json", "data/car_alert_state.json.tmp",
```

**왜 필요한가 (현재 코드 기준으로 다시 확인한 내용)**

| 위험 | 지금 상태 | 제외 목록이 없으면 |
|---|---|---|
| 원격 정리(`cleanup_remote_orphans`)가 S9 파일을 지움 | 2026-10 에 `REMOTE_DELETE_PROTECT`(`"data"` 폴더 전체 보호)가 추가돼 **이중으로 막혀 있음** | 보호 목록이 나중에 바뀌면 다시 지워질 수 있음. 제외 목록이 1차 방어선 |
| **tar 전송이 로컬 파일로 S9 파일을 덮어씀** | 제외 목록에 없으면 막을 장치가 없음 | 로컬 Windows 에서 기능을 테스트하느라 생긴 `data/cars.json`(가짜 차량 1대)이 sync 한 번에 S9 의 실제 기록을 **통째로 덮어씀**. `.gitignore` 첫 줄이 `*.json` 이라 git 백업도 없음 |

즉 지금 가장 현실적인 위험은 "삭제"가 아니라 **"덮어쓰기"** 입니다. 제외 목록에 넣으면 두 가지가 다 막힙니다.

### 0-2. 실제 데이터 입력은 S9(운영)에서 한다

0-1 의 결과로 `data/cars.json` 은 git 으로도 sync 로도 전달되지 않습니다. 로컬 Windows 에서 입력한 차량·기록은 **기능 테스트용**이며 S9 에 도달하지 않습니다. 실제 차량 등록은 배포 후 터널 URL 로 S9 대시보드에 접속해서 합니다(사용자 안내 항목).

### 0-3. 차량번호는 개인정보 → 페이지·조회 API 전부 로그인 필요

주류(`/liquor`)는 조회가 공개지만, 이 기능은 **페이지와 모든 API 가 admin 세션 필요**입니다. ADR-0011 D3 의 "앞으로 추가되는 페이지의 기본값 = 비공개" 원칙 그대로입니다. 디스코드 알림 메시지에도 차량번호는 넣지 않습니다(별명만).

### 0-4. 저장형 XSS — 같은 출처에 VWAP 실거래 화면이 있다

이 페이지에서 스크립트가 실행되면 admin 쿠키로 실거래 API 를 부를 수 있습니다(ADR-0011 D5 배경과 같음). 그래서:

- **화면**: 사용자 입력값(별명·차종·차량번호·장소·메모)은 **`textContent` / `createElement` 로만** 넣습니다. `innerHTML`·`insertAdjacentHTML`·템플릿 문자열로 HTML 을 만들 때 데이터 값을 섞지 마십시오. `onclick="...${id}..."` 처럼 속성 문자열에 값을 넣는 것도 금지 — `addEventListener` 를 쓰십시오. `base.html` 의 `openModal(title, bodyHtml)` 은 `bodyHtml` 을 `innerHTML` 로 넣으므로 **고정된 HTML 만** 넘기고, 값은 모달을 연 뒤 `textContent` 로 채웁니다.
- **서버**: 타입·길이·범위를 엄격히 검사하고 제어문자를 거부합니다(3-4). 이 페이지는 관리자만 쓰기 때문에 정산처럼 `<`·`>` 를 거부하지는 않습니다(메모에 "오일 <5W-30>" 같은 글을 쓸 수 있어야 함). 대신 화면 쪽 `textContent` 원칙이 **필수**입니다.

### 0-5. 테스트가 실제 Toss/Discord 에 닿을 수 있다

`VwapConfigManager.load_config()` 는 호출할 때마다 `.env` 를 `override=True` 로 다시 읽습니다. 차량 삭제 재인증(4-6)이 이 함수를 부르므로, 테스트에서 막지 않으면 로컬 `.env` 의 Toss 자격증명이 환경변수로 살아나고 VWAP 경로가 실제 Toss API 를 부를 수 있습니다. 테스트 설계는 7장의 **네트워크 차단 하네스**를 전제로 합니다.

---

## 1. 전체 구조

| 파일 | 역할 | 담당 |
|---|---|---|
| `dev_pjt/sync_manager/sync_s9.py` (수정) | 제외 목록 6개 항목 (0-1) | junior-dev |
| `core/car_manager.py` (신규) | 로드/저장(원자적 쓰기·락·.bak), 검증, 예정 계산, 휴지통·영구삭제, 카테고리 목록 — **순수 로직, Flask/Discord import 금지** | junior-dev |
| `api/reauth.py` (신규) | 차량 삭제용 비밀번호 재확인. `/vwap/login` 과 **같은 `login_throttle` 인스턴스**를 씀 (4-6) | junior-dev |
| `api/car_api.py` (신규) | Flask Blueprint. 라우트만, 로직은 `car_manager` 에 위임 | junior-dev |
| `api/flask_app.py` (수정) | `car_bp` 등록 1~2줄 | junior-dev |
| `core/car_alerts.py` (신규) | 디스코드 알림 루프(`discord.ext.tasks`) + 알림 상태 파일 | junior-dev |
| `config/constants.py` (수정) | `CAR_CHANNEL_ID` 1줄 | junior-dev |
| `butler_pro.py` (수정) | `on_ready()` 에서 `start_car_alerts(client)` 1줄 | junior-dev |
| `api/templates/base.html` (수정) | 사이드바 메뉴 1개 | ui-dev |
| `api/templates/car.html` (신규) | 화면 전체 | ui-dev |
| `test_car_manager.py` (신규, 루트) | 순수 로직 테스트 | junior-dev |
| `scripts/test_car_api.py` (신규) | 라우트·인증·재인증 시도 제한·알림 루프 테스트(네트워크 차단) | junior-dev |
| `data/cars.json`, `data/cars.bak.json`, `data/car_alert_state.json` | 데이터 (코드가 없으면 자동 생성) | — |

`api/vwap_api.py` 는 **수정하지 않습니다**(4-6 참고 — `login_throttle` 과 `admin_required` 를 import 해서 쓰기만 함). VWAP 파일을 건드리지 않으므로 Obsidian VWAP 가이드 갱신 대상도 아닙니다.

라우트를 `flask_app.py` 에 직접 넣지 않고 Blueprint 로 분리하는 이유: `flask_app.py` 가 이미 700줄을 넘었고, 이 기능은 라우트가 9개라 한 파일에 모으면 리뷰·테스트 범위가 흐려집니다. VWAP 이 이미 Blueprint 패턴(`vwap_bp`)을 씁니다.

---

## 2. 데이터 스키마 — `data/cars.json`

### 2-1. 파일 형태

차량과 기록을 **두 개의 평평한 배열**로 둡니다(기록을 차량 안에 중첩하지 않음). 휴지통 복원·영구삭제·차량별 필터가 모두 단순해집니다.

```json
{
  "version": 1,
  "cars": [
    {
      "id": "c81f0a2d93b4",
      "nickname": "아반떼",
      "model": "아반떼 CN7",
      "model_year": 2022,
      "plate": "12가3456",
      "odometer_km": 48200,
      "odometer_updated_at": "2026-11-20",
      "created_at": "2026-11-27 10:02:11",
      "updated_at": "2026-11-27 10:02:11",
      "deleted_at": null
    }
  ],
  "records": [
    {
      "id": "5e0b7c11aa90",
      "car_id": "c81f0a2d93b4",
      "date": "2026-11-20",
      "category": "engine_oil",
      "odometer_km": 48200,
      "cost_krw": 89000,
      "place": "블루핸즈 동탄점",
      "memo": "0W-20 합성유\n에어필터 같이 교체",
      "next_interval_km": 10000,
      "next_interval_months": 12,
      "schedule_closed_at": null,
      "created_at": "2026-11-27 10:05:40",
      "updated_at": "2026-11-27 10:05:40",
      "deleted_at": null
    }
  ]
}
```

`version` 은 지금 항상 `1`. 읽을 때 없으면 `1` 로 간주합니다.

> **(→ 10장)** 2차 확장에서 최상위에 세 번째 배열 `plans`(예약)가 추가되고, 기록에 서버 관리 필드 `base_odometer_km`·`from_plan_id` 가 추가됩니다. 모두 "없으면 빈 배열/`null`" 로 읽으므로 기존 파일은 손대지 않고 그대로 읽힙니다. `version` 은 `1` 유지(10-2-4).

### 2-2. 차량 필드

| 필드 | 타입 | 필수 | 규칙 |
|---|---|---|---|
| `id` | string | 서버 | `uuid.uuid4().hex[:12]` (주류 2-3 과 같은 이유로 시간 기반 금지) |
| `nickname` | string | **O** | 앞뒤 공백 제거 후 1~30자 |
| `model` | string | X | 차종. 0~50자, 기본 `""` |
| `model_year` | int \| null | X | 연식. 1950 ~ (올해+1) |
| `plate` | string | X | 차량번호. 0~20자, 기본 `""`. **개인정보** (0-3) |
| `odometer_km` | int \| null | X | 현재 주행거리. 0 ~ 2,000,000 |
| `odometer_updated_at` | string \| null | 서버 | `YYYY-MM-DD`. `odometer_km` 이 바뀔 때마다 서버가 오늘 날짜로 기록 |
| `created_at` / `updated_at` | string | 서버 | `YYYY-MM-DD HH:MM:SS` (기존 파일들과 같은 형식) |
| `deleted_at` | string \| null | 서버 | 휴지통으로 보낸 시각. `null` 이면 활성 |

### 2-3. 관리 기록 필드

| 필드 | 타입 | 필수 | 규칙 |
|---|---|---|---|
| `id` | string | 서버 | 차량과 같은 방식 |
| `car_id` | string | 서버 | URL 경로에서 정함. 수정(PUT)으로 바꿀 수 없음 |
| `date` | string | **O** | `YYYY-MM-DD`, 실제 존재하는 날짜. 1990-01-01 ~ **오늘+1일** (미래 기록 금지 — 미래 일정은 '다음 예정'으로 표현. +1일은 시간대 여유) |
| `category` | string | **O** | 3-1 카테고리 `id` 중 하나 (`hidden` 인 것은 새로 쓸 수 없음) |
| `odometer_km` | int \| null | X | 당시 주행거리. 0 ~ 2,000,000 |
| `cost_krw` | int \| null | X | 비용(원). 0 ~ 100,000,000. 0 허용(무상 점검 등) |
| `place` | string | X | 0~50자, 기본 `""` |
| `memo` | string | X | 0~1000자, 줄바꿈 허용, 기본 `""` |
| `next_interval_km` | int \| null | X | 다음 예정까지 주행거리 간격. 1 ~ 200,000. **(→ 10-5 로 변경)** 기록 `odometer_km` 이 비어 있으면 차량 현재 주행거리를 `base_odometer_km` 로 저장해 기준점으로 씀. 차량 주행거리도 없을 때만 400 `requires_odometer` |
| `base_odometer_km` | int \| null | 서버 | **(2차 추가, 10-5)** 주행거리 간격의 기준점 대용값. 클라이언트가 보내도 무시 |
| `from_plan_id` | string \| null | 서버 | **(2차 추가, 10-4)** 예약을 완료 처리해서 생긴 기록이면 그 예약 id |
| `next_interval_months` | int \| null | X | 다음 예정까지 개월 간격. 1 ~ 120 |
| `schedule_closed_at` | string \| null | 서버 | 사용자가 "예정 끝내기"(구 완료/해제)를 누른 시각 (3-3) |
| `created_at` / `updated_at` / `deleted_at` | | 서버 | 차량과 같음 |

**규칙 (주류와 동일 원칙)**

- 문자열 선택 필드는 값이 없어도 키를 빼지 않고 `""`, 숫자 선택 필드는 `null`. `0` 과 `null` 은 다른 의미입니다(`cost_krw: 0` = 무료, `null` = 미입력).
- **저장하지 않는 값(파생값)**: 다음 예정일·예정 주행거리·남은 일수/거리·상태(`ok`/`upcoming`/`overdue`)·영구삭제 예정일(`purge_at`). 전부 응답 시점에 서버가 계산합니다(3-2). 저장하면 기록을 고쳤을 때 어긋납니다.

### 2-4. 현재 주행거리 자동 갱신

- 기록을 **추가하거나 수정**할 때, 그 기록의 `odometer_km` 이 차량의 `odometer_km` 보다 크면(또는 차량 값이 `null` 이면) 차량 값을 그 값으로 올리고 `odometer_updated_at` 을 오늘로 바꿉니다. 같은 락 안에서 한 번에 저장합니다.
- **자동으로 내리지는 않습니다.** 기록을 지우거나 주행거리를 작게 고쳐도 차량 주행거리는 그대로입니다(실제 주행거리는 줄지 않으므로). 오타로 너무 크게 들어갔으면 사용자가 차량 편집에서 직접 고칩니다 — 직접 편집은 값을 내리는 것도 허용합니다.

### 2-5. 저장 규칙 — 원자적 쓰기 + 락 + `.bak` + 손상 파일 보호 (필수)

```python
_LOCK = threading.RLock()   # Flask(threaded=True) 스레드와 알림 루프(asyncio.to_thread)가 함께 씀

def _save(data):
    # 호출자는 반드시 _LOCK 을 잡은 상태
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(CARS_FILE):
        shutil.copyfile(CARS_FILE, BAK_FILE + ".tmp")     # 직전 1세대 백업
        os.replace(BAK_FILE + ".tmp", BAK_FILE)
    tmp = CARS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
    os.replace(tmp, CARS_FILE)
```

- **모든 변경은 `with _LOCK: 읽기 → 바꾸기 → 저장` 한 덩어리**로 합니다. 읽기와 저장 사이에 락을 풀면 동시 요청이 서로의 변경을 덮어씁니다.
- `.bak` 은 매 저장 직전 1세대만 둡니다(백업도 임시 파일 → `os.replace` 로 원자적 교체).
- **손상 파일 보호 (주류와 다름, 의도된 것)**: 주류의 `load_purchases()` 는 파일이 깨지면 빈 리스트를 돌려주는데, 그 상태에서 저장이 한 번 일어나면 **깨진 파일이 빈 데이터로 덮어써져 복구 기회가 사라집니다**. 이 기능은 다음처럼 합니다.
  - 파일이 **없으면**: 빈 데이터 `{"version":1,"cars":[],"records":[]}` 로 간주(최초 배포 정상 동작).
  - 파일이 **있는데 JSON 파싱 실패 / 최상위가 dict 아님 / `cars`·`records` 가 리스트 아님**: `CarStoreCorrupt` 예외. API 는 `503 store_corrupt`, 알림 루프는 그 회차를 건너뜀. **절대 덮어쓰지 않음.** 로그에 "data/cars.json 손상 — cars.bak.json 확인" 을 남김.
  - 배열 안의 개별 항목이 dict 가 아니거나 `id` 가 없으면: 그 항목만 건너뛰고 읽되, **저장 시에는 원본 항목을 그대로 보존**합니다(모르는 값을 조용히 지우지 않음). 구현이 부담스러우면 이 경우도 `CarStoreCorrupt` 로 처리해도 됩니다(더 안전한 쪽).
- 개수 상한: 차량 20대(휴지통 포함), 기록 전체 5,000건(휴지통 포함). 넘으면 `409 too_many`. 디스크 고갈 방지용이며 실사용에는 걸리지 않는 값입니다.

---

## 3. 도메인 규칙

### 3-1. 카테고리 — 코드 상수 목록 (주유 추가가 쉬운 구조)

`core/car_manager.py` 상단에 둡니다. **저장값은 영문 `id`**, 화면 표시는 `label`. 라벨을 바꿔도 기존 기록이 깨지지 않습니다.

```python
CATEGORIES = [
    # supersede: 같은 차의 같은 카테고리 새 기록이 생기면 옛 기록의 '다음 예정'을 자동 종료할지 (3-3)
    {"id": "inspection",    "label": "정기점검",  "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "engine_oil",    "label": "엔진오일",  "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "parts",         "label": "부품교체",  "supersede": False, "schedulable": True,  "hidden": False},
    {"id": "tire",          "label": "타이어",    "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "wash",          "label": "세차",      "supersede": True,  "schedulable": True,  "hidden": False},
    {"id": "insurance_tax", "label": "보험·세금", "supersede": False, "schedulable": True,  "hidden": False},
    {"id": "etc",           "label": "기타",      "supersede": False, "schedulable": True,  "hidden": False},
]
```

- `parts`·`insurance_tax`·`etc` 가 `supersede: False` 인 이유: 한 카테고리 안에 서로 다른 항목이 섞입니다(와이퍼 12개월 vs 브레이크패드 4만km, 보험 1년 vs 자동차세 6개월). 새 기록이 옛 예정을 자동으로 끝내면 안 됩니다.
- **나중에 주유 추가**: `{"id": "fuel", "label": "주유", "supersede": False, "schedulable": False, "hidden": False}` 한 줄을 넣으면 됩니다. `schedulable: False` 면 서버가 `next_interval_*` 를 거부(400)하고 화면은 그 입력칸을 숨깁니다. 주유량(L) 같은 전용 필드가 필요해지면 그때 선택 필드로 추가하고 `version` 을 올립니다.
- **한 번 쓴 `id` 는 지우지 않습니다.** 더 안 쓰려면 `hidden: True`(새 기록 금지, 기존 기록 표시 유지). 저장된 `category` 가 목록에 없으면(수동 편집 등) 화면은 라벨 대신 `id` 를 그대로 보여 주고 오류를 내지 않습니다.
- 화면은 카테고리 목록을 하드코딩하지 않고 `GET /api/cars` 응답의 `categories` 를 씁니다.

### 3-2. 다음 예정 계산 (서버가 계산해 응답에 실어 줌)

기록 하나에 `next_interval_km` 또는 `next_interval_months` 가 있으면 그 기록은 '예정'을 하나 가집니다.

| 값 | 계산 |
|---|---|
| `due_date` | `next_interval_months` 가 있으면 `add_months(date, N)` — 말일 보정(1/31 + 1개월 = 2/28 또는 2/29). 표준 라이브러리 `calendar.monthrange` 로 구현(`dateutil` 은 requirements 에 없음) |
| `due_km` | `next_interval_km` 가 있으면 `(record.odometer_km, 없으면 record.base_odometer_km) + N` **(→ 10-5)** |
| `remaining_days` | `(due_date - 오늘).days` |
| `remaining_km` | `due_km - car.odometer_km` (차량 주행거리가 `null` 이면 `null`) |

**상태 판정** (기준값은 `car_manager.py` 상수: `UPCOMING_KM = 500`, `UPCOMING_DAYS = 7`)

- `overdue` (기한 경과): `remaining_days < 0` **또는** `remaining_km <= 0`
- `upcoming` (임박): `0 <= remaining_days <= 7` **또는** `0 < remaining_km <= 500`
- `ok`: 둘 다 아님
- `unknown`: 주행거리 간격만 있는데 `remaining_km` 이 `null` (차량 주행거리 미입력)
- 날짜와 주행거리가 둘 다 있으면 **더 급한 쪽**(overdue > upcoming > ok)을 씁니다. "1년 또는 1만km 중 먼저 오는 것"이라는 정비 관행과 같습니다.

**주행거리 기준 예정의 한계 (화면·알림에 반드시 드러낼 것)**: `remaining_km` 은 차량의 `odometer_km` 이 갱신될 때만 움직입니다. 사용자가 주행거리를 몇 달 안 고치면 실제로는 넘었는데 `ok` 로 남습니다. 그래서:
- 응답에 `odometer_updated_at` 을 함께 내려 주고, 화면은 주행거리 옆에 "(11월 20일 기준)" 을 표시합니다.
- 30일 넘게 갱신되지 않았으면 화면에 "주행거리를 갱신하세요" 안내(경고색은 아님), 알림 메시지에도 "주행거리 기록 기준일: YYYY-MM-DD" 를 붙입니다.
- 주행거리 갱신 동선을 짧게 합니다: 차량 카드에 "주행거리 갱신" 입력칸 + 저장 버튼(= `PUT /api/cars/<id>` 에 `odometer_km` 만 보냄).

### 3-3. 예정이 '끝나는' 경우 (활성/비활성)

예정은 아래 중 하나라도 해당하면 **비활성**(화면의 "다가오는 예정"과 알림에서 빠짐)입니다.

1. 기록이 휴지통에 있음, 또는 그 차량이 휴지통에 있음
2. `schedule_closed_at` 이 있음 — 사용자가 "예정 끝내기"(구 "완료/해제")를 누름 (`PUT /api/car_records/<id>` 에 `"schedule_closed": true`)
3. **대체됨(superseded)**: 카테고리가 `supersede: True` 이고, 같은 차량·같은 카테고리의 **활성 기록** 중 이 기록보다 나중 것이 있음. "나중" 비교 키는 `(date, odometer_km 또는 -1, created_at)`. 나중 기록에 예정이 없어도 대체합니다(엔진오일을 갈았으면 옛 예정은 끝난 것).

응답의 `schedule.active` / `schedule.inactive_reason`(`"superseded" | "closed" | null`)로 내려 줍니다. 휴지통 항목은 애초에 활성 목록에 없으므로 이 필드를 쓰지 않습니다.

### 3-4. 입력 검증 공통 규칙

- 요청 본문은 **`Content-Type: application/json` + JSON 객체**만 받습니다. 아니면 `400 invalid_body`. (폼 POST 를 받지 않으므로 CSRF 표면이 더 줄어듭니다 — ADR-0011 D6 의 `SameSite=Lax` 에 더해.)
- 본문 상한 **16KB**. 정산(ADR-0011 M1)처럼 `Content-Length` 가 있으면 읽기 전에, chunked 면 상한+1바이트까지만 읽고 넘으면 `413 too_large`. `NaN`/`Infinity`/`1e999` 는 거부(`400 invalid_body`), 깊은 중첩의 `RecursionError` 도 `400 invalid_body`.
  - 구현 메모: `flask_app.py` 의 `_read_settlement_json()` 과 같은 로직이 필요합니다. 정산 코드를 지금 리팩터링하지 말고, `api/car_api.py` 안에 상한만 파라미터로 받는 `_read_json_body(limit)` 를 따로 두십시오(정산은 손대지 않음).
- 숫자 필드는 **JSON 정수만** 받습니다. `true`/`false`(파이썬에서 `bool` 은 `int` 의 하위 타입이므로 반드시 따로 거부), 문자열 `"48200"`, 소수 `1.5` 는 전부 거부. 화면은 `Number(input.value)` 로 보내고 빈칸은 `null` 로 보냅니다.
- 문자열 필드: `str` 아니면 거부, 앞뒤 공백 제거 후 길이 검사. 제어문자(`\x00`~`\x1f`, `\x7f`) 거부 — 단 `memo` 는 `\n` 허용(`\r\n` → `\n` 정규화 후 검사), `\t` 는 공백 1칸으로 바꿔 저장.
- 알 수 없는 키는 조용히 무시합니다. 서버 관리 필드(`id`, `car_id`, `created_at`, `updated_at`, `deleted_at`, `odometer_updated_at`, `schedule_closed_at`)가 요청에 들어와도 무시합니다(덮어쓰기 금지).
- 검증 실패 응답은 하나의 형식으로 통일합니다:
  ```json
  { "status": "failed", "reason": "invalid_field", "field": "memo", "detail": "too_long" }
  ```
  `detail` 값: `required` | `type` | `range` | `too_long` | `invalid_chars` | `invalid_date` | `future_date` | `unknown_category` | `requires_odometer` | `not_schedulable` | **`past_date`** | **`too_far`** (굵은 두 개는 예약 전용, 10-3-2). 첫 번째로 걸린 필드 하나만 알려 줍니다.
- 경로의 id(`<car_id>`, `<record_id>`)는 `^[0-9a-f]{12}$` 가 아니면 조회 없이 `404 not_found`.

### 3-5. 휴지통

**결정: 차량·기록 모두 `deleted_at` 소프트 삭제 → 30일 후 자동 영구삭제, 그 전에는 복원 가능.** 비교·근거는 ADR-0013 결정 1·2.

| 동작 | 기록 | 차량 |
|---|---|---|
| 휴지통으로 | 비밀번호 **불필요**. 즉시 처리 + 화면에 "되돌리기" 토스트 | 확인 모달 + **비밀번호 재입력 필수** (4-6) |
| 복원 | 비밀번호 불필요 | 비밀번호 불필요 (되살리는 건 파괴적이지 않음) |
| 영구삭제 | `deleted_at` 으로부터 30일 경과 시 자동 | 같음. **그 차량의 모든 기록도 함께 영구삭제** |
| 수동 즉시 영구삭제 | **v1 에서는 제공하지 않음** | 같음 |

세부 규칙:

- `TRASH_DAYS = 30` (상수). `purge_at = deleted_at + 30일` 은 응답에서 계산해 내려 줍니다.
- 차량을 휴지통에 보내도 그 차량 기록들의 `deleted_at` 은 **건드리지 않습니다**. 차량이 휴지통에 있으면 기록은 자동으로 숨겨지고(활성 목록·알림에서 빠짐), 차량을 복원하면 차량 삭제 전 상태 그대로 돌아옵니다(그 전에 개별로 휴지통에 넣었던 기록은 계속 휴지통).
- 휴지통에 있는 차량의 기록을 개별 복원하려 하면 `409 car_deleted`(차량을 먼저 복원).
- 휴지통에 있는 항목은 수정(PUT) 불가 → `409 deleted`. 휴지통에 있는 차량에는 기록 추가 불가 → `409 car_deleted`.
- **영구삭제 실행 시점**: (a) 알림 루프가 매 회차 `purge_expired(now)` 호출, (b) 모든 쓰기 요청이 저장 직전 같은 락 안에서 함께 정리. GET 은 파일을 쓰지 않습니다 — 대신 기한이 지났는데 아직 안 지워진 항목은 **응답에서 뺍니다**(사용자 눈에는 이미 지워진 것과 같음).
- 영구삭제가 일어나면 로그 1줄(`[Car] 휴지통 영구삭제: 차량 N, 기록 M`). 내용(별명·차량번호)은 로그에 남기지 않습니다.
- 사용자에게 안내할 점: 30일이 지나면 되돌릴 수 없고, git 백업도 없습니다. 남는 것은 `cars.bak.json`(직전 저장 1세대)뿐입니다.

### 3-6. 차량 삭제 재인증

- 차량 삭제(휴지통행)는 **화면 내 모달**(브라우저 `confirm()` 금지) + 비밀번호 입력 → `POST /api/cars/<id>/delete {"password": "..."}`.
- 서버는 `api/reauth.py` 의 `verify_admin_password(password)` 로 확인합니다. 이 함수는 `/vwap/login` 과 **같은** `api.vwap_api.login_throttle` 인스턴스로 `acquire` → `VwapCrypto.verify_password` → `report` 를 합니다. 그래서 삭제 모달에서 틀린 횟수와 로그인 화면에서 틀린 횟수가 **한 예산을 공유**합니다(우회 대입 경로 없음). 상세는 4-6, 근거는 ADR-0013 결정 3.

---

## 4. API 계약

### 4-0. 공통

- **인증**: 페이지 `/car` 는 `@page_login_required`(세션 없으면 `302 /vwap/?next=%2Fcar`). 모든 `/api/cars*`·`/api/car_records*` 는 `api.vwap_api.admin_required`(세션 쿠키 `vwap_session` 또는 `Authorization: Bearer`), 실패 시 `401 {"status":"failed","reason":"unauthorized"}`. **API 토큰(`X-Butler-Token`)으로는 접근 불가** — 기계 클라이언트가 차량 정보를 읽을 이유가 없습니다.
- **응답 형태**: 기존 규약 그대로. 성공 `{"status":"success", ...}`, 실패 `{"status":"failed","reason":"...", ...}` + HTTP 코드.
- **화면 쪽 fetch**: `base.html` 의 `butlerFetch()` 를 씁니다(401 이면 로그인 화면으로 이동). 페이지 첫 로드의 `GET /api/cars` 는 페이지 자체가 로그인 필요라 401 이 거의 없지만, 세션 만료(24시간) 시 기본 동작(로그인 이동)이면 됩니다.
- 쓰기 응답에는 **변경된 객체 전체**를 돌려줍니다. 화면은 쓰기 후 목록 전체를 다시 불러와도 되고(가장 단순, 데이터가 작음), 돌려받은 객체로 부분 갱신해도 됩니다. 단 예정 상태(`schedule`)는 다른 기록에도 영향을 주므로(대체 규칙 3-3) **기록 추가·수정·삭제·복원 후에는 `GET /api/cars` 를 다시 부르는 것을 권장**합니다.

#### reason 코드 전체 목록

| HTTP | reason | 의미 / 추가 필드 |
|---|---|---|
| 400 | `invalid_body` | JSON 객체가 아님, Content-Type 이 JSON 아님, NaN/Infinity, 너무 깊은 중첩 |
| 400 | `invalid_field` | `field`, `detail` 동반 (3-4) |
| 401 | `unauthorized` | 세션 없음/만료 (`admin_required`) |
| 403 | `invalid_password` | 차량 삭제 재인증 실패. **401 이 아님** — `butlerFetch` 가 401 을 받으면 로그인 화면으로 이동해 버리므로, "세션 만료"와 "비밀번호 틀림"을 코드로 구분 |
| 404 | `not_found` | id 형식 오류 포함, 영구삭제된 항목 포함 |
| 409 | `deleted` | 휴지통 항목을 수정하려 함 |
| 409 | `car_deleted` | 휴지통 차량에 기록 추가 / 그 차량의 기록 복원 |
| 409 | `already_deleted` | 이미 휴지통에 있는 항목을 다시 삭제 |
| 409 | `not_deleted` | 휴지통에 없는 항목을 복원 |
| 409 | `too_many` | 개수 상한 (2-5, 예약은 10-2-3) |
| 409 | `completed` | **(2차)** 이미 완료 처리된 예약을 수정·삭제·다시 완료하려 함 (10-4) |
| 409 | `not_completed` | **(2차)** 완료되지 않은 예약을 완료 취소(reopen)하려 함 (10-4) |
| 413 | `too_large` | 본문 16KB 초과 |
| 429 | `too_many_attempts` | 재인증 시도 제한. `retry_after`(정수 초) + 헤더 `Retry-After` — `/vwap/login` 과 같은 형식 |
| 500 | `save_failed` | 디스크 쓰기 실패 (예외 메시지는 응답에 넣지 않고 로그로만) |
| 503 | `store_corrupt` | `data/cars.json` 손상 (2-5). 쓰기 전부 거부 |

### 4-1. `GET /car` — 페이지

```
@page_login_required
render_template('car.html')       # 템플릿에 데이터·토큰을 넣지 않는다(ADR-0011 D1)
```

### 4-2. `GET /api/cars` — 전체 조회 (화면이 쓰는 유일한 조회)

쿼리 파라미터 없음. 데이터가 작으므로(차량 몇 대, 기록 수백 건) 활성·휴지통·카테고리·기준값을 한 번에 내려 줍니다.

```json
{
  "status": "success",
  "categories": [
    {"id": "inspection", "label": "정기점검", "supersede": true, "schedulable": true, "hidden": false}
  ],
  "settings": { "upcoming_km": 500, "upcoming_days": 7, "trash_days": 30, "odometer_stale_days": 30 },
  "today": "2026-11-27",
  "cars": [
    {
      "id": "c81f0a2d93b4",
      "nickname": "아반떼",
      "model": "아반떼 CN7",
      "model_year": 2022,
      "plate": "12가3456",
      "odometer_km": 48200,
      "odometer_updated_at": "2026-11-20",
      "odometer_stale": false,
      "created_at": "2026-11-27 10:02:11",
      "updated_at": "2026-11-27 10:02:11",
      "records": [
        {
          "id": "5e0b7c11aa90",
          "car_id": "c81f0a2d93b4",
          "date": "2026-11-20",
          "category": "engine_oil",
          "odometer_km": 48200,
          "cost_krw": 89000,
          "place": "블루핸즈 동탄점",
          "memo": "0W-20 합성유\n에어필터 같이 교체",
          "next_interval_km": 10000,
          "next_interval_months": 12,
          "schedule_closed_at": null,
          "created_at": "2026-11-27 10:05:40",
          "updated_at": "2026-11-27 10:05:40",
          "schedule": {
            "due_date": "2027-11-20",
            "due_km": 58200,
            "remaining_days": 358,
            "remaining_km": 10000,
            "status": "ok",
            "active": true,
            "inactive_reason": null
          }
        }
      ]
    }
  ],
  "trash": {
    "cars": [
      {
        "id": "a0b1c2d3e4f5", "nickname": "예전 차", "model": "", "model_year": null, "plate": "",
        "odometer_km": null, "odometer_updated_at": null,
        "created_at": "2026-10-01 09:00:00", "updated_at": "2026-11-26 08:00:00",
        "deleted_at": "2026-11-26 08:00:00", "purge_at": "2026-12-26 08:00:00", "record_count": 12
      }
    ],
    "records": [
      {
        "id": "9f8e7d6c5b4a", "car_id": "c81f0a2d93b4", "car_nickname": "아반떼",
        "date": "2026-11-01", "category": "wash", "odometer_km": null, "cost_krw": 15000,
        "place": "", "memo": "", "next_interval_km": null, "next_interval_months": null,
        "schedule_closed_at": null,
        "created_at": "2026-11-01 12:00:00", "updated_at": "2026-11-27 10:30:00",
        "deleted_at": "2026-11-27 10:30:00", "purge_at": "2026-12-27 10:30:00"
      }
    ]
  }
}
```

- `cars` 는 활성 차량만, `created_at` 오름차순(등록 순). 각 차량의 `records` 는 활성 기록만, `date` 내림차순 → 같으면 `created_at` 내림차순.
- `schedule` 은 예정 간격이 없는 기록이면 `null`.
- `trash.records` 는 **개별로** 휴지통에 들어간 기록 중 차량이 활성인 것만(차량째 휴지통에 간 기록은 `trash.cars[].record_count` 로만 보임). `deleted_at` 내림차순.
- `odometer_stale` = `odometer_updated_at` 이 30일보다 오래됨(또는 `odometer_km` 은 있는데 `odometer_updated_at` 이 `null`).
- 기한이 지났지만 아직 영구삭제되지 않은 휴지통 항목은 응답에서 뺍니다(3-5).

### 4-3. 차량

**`POST /api/cars`** — 추가

```json
{ "nickname": "아반떼", "model": "아반떼 CN7", "model_year": 2022, "plate": "12가3456", "odometer_km": 48200 }
```
→ `200 {"status":"success","car":{...저장된 차량 전체...}}`. `odometer_km` 이 있으면 `odometer_updated_at` = 오늘.

**`PUT /api/cars/<car_id>`** — 부분 수정. 보낸 키만 바뀌고, 선택 필드를 비우려면 `null`(숫자) 또는 `""`(문자열)을 보냅니다. `nickname` 을 보냈다면 비울 수 없습니다.

```json
{ "odometer_km": 49100 }
```
→ `200 {"status":"success","car":{...}}`. `odometer_km` 이 **실제로 바뀐 경우에만** `odometer_updated_at` = 오늘. 휴지통 차량이면 `409 deleted`.

**`POST /api/cars/<car_id>/delete`** — 휴지통으로 (재인증)

```json
{ "password": "••••••••" }
```
처리 순서 (이 순서를 지킬 것):
1. `admin_required` (세션 확인) → 실패 `401`
2. 본문 읽기 → 실패 `400`/`413`
3. **`verify_admin_password(password)`** (4-6) → 시도 제한 `429` / 틀림 `403 invalid_password`
4. 차량 조회 → 없음 `404` / 이미 휴지통 `409 already_deleted`
5. `deleted_at` = 지금 → 저장

비밀번호 검사를 차량 조회보다 먼저 하는 이유: 어떤 요청이든 시도 예산을 똑같이 소비하게 해서 경로별 차이를 없애기 위함입니다.

→ `200 {"status":"success","car_id":"c81f0a2d93b4","deleted_at":"2026-11-27 11:00:00","purge_at":"2026-12-27 11:00:00"}`

**`POST /api/cars/<car_id>/restore`** — 복원 (본문 없음 또는 `{}`)
→ `200 {"status":"success","car":{...}}` / 휴지통에 없음 `409 not_deleted` / 영구삭제됨 `404`.

### 4-4. 관리 기록

**`POST /api/cars/<car_id>/records`** — 추가

```json
{
  "date": "2026-11-20",
  "category": "engine_oil",
  "odometer_km": 48200,
  "cost_krw": 89000,
  "place": "블루핸즈 동탄점",
  "memo": "0W-20 합성유",
  "next_interval_km": 10000,
  "next_interval_months": 12
}
```
→ `200`:
```json
{ "status": "success", "record": { ...저장된 기록 + schedule... }, "car": { ...차량... }, "odometer_updated": true }
```
`odometer_updated` 는 2-4 의 자동 갱신이 일어났는지. 화면은 true 면 "현재 주행거리를 48,200km 로 갱신했습니다" 를 짧게 보여 줍니다.

**`PUT /api/car_records/<record_id>`** — 부분 수정. 규칙은 차량 PUT 과 같고, 추가로:
- `"schedule_closed": true` → `schedule_closed_at` = 지금, `false` → `null`. (bool 아니면 `invalid_field`/`type`)
- `odometer_km` 을 바꾸면 2-4 자동 갱신 규칙 적용(올라가기만 함).
- ~~수정 결과 `next_interval_km` 이 있는데 `odometer_km` 이 `null` 이 되면 `400 invalid_field / next_interval_km / requires_odometer`.~~ **(→ 10-5 로 변경)** 기록·차량 주행거리가 **둘 다** 없을 때만 400.
→ `200 {"status":"success","record":{...},"car":{...},"odometer_updated":false}`

**`DELETE /api/car_records/<record_id>`** — 휴지통으로. 본문 없음, 비밀번호 없음.
→ `200 {"status":"success","record_id":"5e0b7c11aa90","deleted_at":"...","purge_at":"..."}` / 이미 휴지통 `409 already_deleted`.

**`POST /api/car_records/<record_id>/restore`** — 복원.
→ `200 {"status":"success","record":{...}}` / 차량이 휴지통 `409 car_deleted` / 휴지통에 없음 `409 not_deleted`.

> `DELETE` 메서드로 본문 없이 보내므로 Content-Type 검사(3-4)는 본문을 받는 POST/PUT 에만 적용합니다. `restore` 와 `DELETE` 는 본문을 읽지 않습니다. 이 두 동작은 되돌릴 수 있고 `SameSite=Lax` 로 다른 사이트에서는 쿠키가 실리지 않으므로 충분합니다.

### 4-5. 라우트 요약

| 메서드 | 경로 | 인증 | 비고 |
|---|---|---|---|
| GET | `/car` | `page_login_required` | 페이지 |
| GET | `/api/cars` | `admin_required` | 전체 조회 |
| POST | `/api/cars` | `admin_required` | 차량 추가 |
| PUT | `/api/cars/<car_id>` | `admin_required` | 차량 수정·주행거리 갱신 |
| POST | `/api/cars/<car_id>/delete` | `admin_required` + **재인증** | 차량 휴지통 |
| POST | `/api/cars/<car_id>/restore` | `admin_required` | 차량 복원 |
| POST | `/api/cars/<car_id>/records` | `admin_required` | 기록 추가 |
| PUT | `/api/car_records/<record_id>` | `admin_required` | 기록 수정·예정 완료 |
| DELETE | `/api/car_records/<record_id>` | `admin_required` | 기록 휴지통 |
| POST | `/api/car_records/<record_id>/restore` | `admin_required` | 기록 복원 |
| POST | `/api/cars/<car_id>/plans` | `admin_required` | **(2차)** 예약 추가 (10-3) |
| PUT | `/api/car_plans/<plan_id>` | `admin_required` | **(2차)** 예약 수정 |
| DELETE | `/api/car_plans/<plan_id>` | `admin_required` | **(2차)** 예약 휴지통 |
| POST | `/api/car_plans/<plan_id>/restore` | `admin_required` | **(2차)** 예약 복원 |
| POST | `/api/car_plans/<plan_id>/complete` | `admin_required` | **(2차)** 완료 처리 = 기록 생성 (10-4) |
| POST | `/api/car_plans/<plan_id>/reopen` | `admin_required` | **(2차)** 완료 취소 (10-4) |

### 4-6. 재인증 구현 — `api/reauth.py`

```python
"""차량 삭제 등 '되돌리기 어려운 동작' 직전의 비밀번호 재확인 (ADR-0013 결정 3).

/vwap/login 과 같은 시도 제한 인스턴스(api.vwap_api.login_throttle)를 같은 키·같은 예외 규칙으로 쓴다.
별도 인스턴스를 만들면 시도 예산이 둘로 늘어나 로그인 제한을 우회하는 대입 경로가 된다.
"""
from flask import request
from api import auth as butler_auth
from api import login_throttle as login_throttle_mod
from core.vwap.config_manager import VwapConfigManager
from core.vwap.crypto import VwapCrypto


def verify_admin_password(password):
    """Returns ("ok", 0) | ("invalid", 0) | ("throttled", retry_after_sec)."""
    from api import vwap_api  # 호출 시점에 모듈 속성을 읽는다(테스트가 고정 시계 인스턴스로 바꿔 끼움)
    throttle = vwap_api.login_throttle
    key = login_throttle_mod.client_key(request.headers, request.remote_addr)
    allowed, retry_after, ticket = throttle.acquire(key, exempt_global=butler_auth.is_direct_local_request())
    if not allowed:
        return "throttled", retry_after
    ok = False
    try:
        stored = VwapConfigManager.load_config().get("admin_password_hash") or ""
        ok, _needs_rehash = VwapCrypto.verify_password(password, stored)
    finally:
        throttle.report(key, ticket, ok)
    return ("ok" if ok else "invalid"), 0
```

반드시 지킬 것:
- `from api.vwap_api import login_throttle` 처럼 **이름을 복사해 import 하지 마십시오.** 테스트가 `vwap_api.login_throttle` 을 바꿔 끼우면 복사한 이름은 옛 객체를 가리킵니다. 위처럼 호출할 때마다 모듈 속성으로 읽습니다.
- `vwap_login()` 코드는 바꾸지 않습니다(인증 핵심 경로 회귀 위험). 같은 흐름이 두 군데 있게 되지만 15줄 남짓이고, 테스트로 두 경로가 예산을 공유함을 확인합니다(T-A7).
- 해시 자동 마이그레이션(`needs_rehash`)은 하지 않습니다 — 그건 로그인 경로가 담당합니다.
- 비밀번호는 로그·응답 어디에도 남기지 않습니다. 실패 로그는 `throttle.report()` 가 이미 `butler_auth` 로거에 남깁니다(키·횟수만).
- 성공하면 `report(success=True)` 가 그 키의 실패 기록을 지웁니다(로그인 성공과 같은 효과). 이건 의도된 동작입니다 — 올바른 비밀번호를 아는 사람이기 때문입니다.

---

## 5. 디스코드 알림 — `core/car_alerts.py`

### 5-1. 방식 결정: 프로세스 내부 `discord.ext.tasks` 루프 (로컬 `/send` 아님)

| 후보 | 판단 |
|---|---|
| **`tasks.loop` + `client.get_channel()` (채택)** | 뉴스(`news_loop`)·구독(`SubscriptionManager.notification_loop`)·배터리 가드가 모두 이 방식. 알림 루프는 Discord 클라이언트와 같은 프로세스에서 돌기 때문에 HTTP 를 거칠 이유가 없음 |
| 로컬 `/send` (127.0.0.1:5000, 토큰) | 다른 프로세스(`butler_agent`, `tunnel_manager`)용 통로. 같은 프로세스에서 쓰면 토큰 설정·Flask 기동 순서에 의존하게 됨(최근 커밋 `9728a58` 이 "재시작 직후 Flask 가 아직 안 떠서 connection refused" 문제를 재시도로 막은 사례) |

### 5-2. 채널 설정

`config/constants.py` 에 추가 (`CLI_CHANNEL_ID` 와 같은 패턴 — 환경변수 우선, 없으면 기본값):

```python
# 자동차 점검 알림 채널(디스코드 '자동차점검'). 0 이면 알림 끔. 채널 ID 는 비밀값이 아니라 기본값을 코드에 둔다.
CAR_CHANNEL_ID = _env_int_safe("CAR_CHANNEL_ID", 1575546490452058163)
```

- 기본값을 두는 이유: S9 `.env` 를 따로 고치지 않아도 배포만으로 동작. 채널 ID 는 봇이 그 서버에 있어야만 쓸 수 있어 노출돼도 위험이 없음(`CLI_CHANNEL_ID`·`DISCORD_ADMIN_USER_ID` 도 같은 판단으로 기본값이 있음).
- `CAR_CHANNEL_ID=0` 이면 `start_car_alerts()` 가 "알림 꺼짐" 로그 1줄을 남기고 루프를 시작하지 않습니다. **다른 채널로 대체 전송하지 않습니다**(VWAP 은 상태 채널로 대체하지만, 여기서는 0 을 '끔' 의 뜻으로 씀).
- 단, 루프를 안 켜면 휴지통 자동 영구삭제(3-5 (a))도 루프에서는 안 돌지만, 쓰기 요청마다 정리(3-5 (b))가 있으므로 문제 없습니다.

### 5-3. 루프 구조

```python
LOOP_MINUTES = 60          # 1시간마다. 날짜 기준은 하루 단위로만 바뀌고, 주행거리 기준은 사용자가 고칠 때만 바뀌므로 충분
SEND_HOUR_START = 9        # 09:00 ~ 21:00 (S9 로컬 시각 = Android 시간대, KST) 에만 전송
SEND_HOUR_END = 21
OVERDUE_REMIND_DAYS = 7    # 기한 경과 상태가 계속되면 7일마다 1번 다시 알림. 0 이면 재알림 없음

@tasks.loop(minutes=LOOP_MINUTES)
async def car_alert_loop(client):
    await client.wait_until_ready()
    try:
        await _cycle(client, datetime.now())
    except Exception as e:                       # 루프는 절대 죽지 않게 (battery_guard 와 같음)
        _log(f"예상하지 못한 오류: {type(e).__name__}")

def start_car_alerts(client):                    # butler_pro.py on_ready() 의 `if not _tasks_started:` 블록 안에서 호출
    if not CAR_CHANNEL_ID:
        _log("자동차 점검 알림 꺼짐 (CAR_CHANNEL_ID=0)"); return
    if not car_alert_loop.is_running():
        car_alert_loop.start(client)
```

`_cycle(client, now)` 순서:

1. `await asyncio.to_thread(car_manager.purge_expired, now)` — 휴지통 정리(파일 I/O 는 이벤트 루프 밖에서, GEMINI.md 규칙).
2. `now.hour` 가 9~20 이 아니면 여기서 끝(밤에는 보내지 않음, 다음 회차에 보냄).
3. `items = await asyncio.to_thread(car_manager.collect_alert_items, now.date())` — 활성 예정 중 상태가 `upcoming`/`overdue` 인 것. `CarStoreCorrupt` 면 로그 남기고 끝.
4. `state = load_alert_state()`; `to_send = select_alerts(items, state, today)` — **순수 함수**(5-4).
5. 보낼 게 없으면 상태 정리(5-4 의 정리 규칙)만 하고 끝.
6. `channel = client.get_channel(CAR_CHANNEL_ID)`. `None` 이면 "채널을 찾을 수 없음" 로그(같은 문제가 계속되면 1번만 — battery_guard 의 `_report_issue` 방식) 후 **상태를 바꾸지 않고** 끝(다음 회차 재시도).
7. `build_alert_messages(to_send)` 로 만든 임베드를 전송: `await channel.send(embed=e, allowed_mentions=discord.AllowedMentions.none())`. **별명·메모에 `@everyone` 같은 글이 있어도 멘션이 울리지 않게** `allowed_mentions` 를 반드시 넣습니다.
8. 전송에 **성공한** 항목만 상태에 기록 → `save_alert_state()` (원자적 쓰기).

CPU 부담: 1시간에 한 번, 수 KB JSON 1개를 읽고 수십 건 계산. VWAP 봇과 CPU 를 나눠 써도 무시할 수준입니다.

### 5-4. 중복 방지 — `data/car_alert_state.json`

```json
{
  "version": 1,
  "sent": {
    "5e0b7c11aa90|2027-11-20|58200": { "level": "upcoming", "sent_on": "2027-11-13" }
  }
}
```

- **키 = `record_id|due_date|due_km`** (없는 값은 빈칸, 예: `5e0b...|2027-11-20|`). 사용자가 기록의 날짜·주행거리·간격을 고쳐 예정이 바뀌면 키가 바뀌어 **새 예정으로 다시 알림**이 시작됩니다. 별도의 "알림 상태 초기화" 코드가 필요 없습니다.
- `select_alerts` 규칙 (레벨 순서 `upcoming < overdue`):
  - 저장된 기록이 없음 → 보냄
  - 현재 레벨이 저장된 레벨보다 높음 (`upcoming` → `overdue`) → 보냄
  - 같은 `overdue` 이고 `sent_on` 으로부터 `OVERDUE_REMIND_DAYS` 일 이상 지남 → 보냄 (재알림)
  - 그 외 → 보내지 않음
- **정리**: 이번 회차의 활성 예정(상태 무관)에 없는 키는 지웁니다(기록 삭제·예정 완료·대체됨). 단, 손상(`CarStoreCorrupt`)으로 목록을 못 읽은 회차에는 정리하지 않습니다.
- 알림 상태는 사용자 데이터와 **별도 파일**입니다. 사라져도 각 예정이 최대 1번 다시 알림될 뿐이라 `.bak` 을 두지 않습니다. 파일이 깨졌으면 빈 상태로 시작합니다(사용자 데이터와 다른 정책 — 잃어도 되는 파생 상태이므로).
- 사용자 데이터 파일과 나눈 이유: 루프가 매일 `cars.json` 을 다시 쓰면 `.bak`(직전 1세대)이 알림 기록용 저장으로 계속 밀려나 실수 복구용 백업 구실을 못 합니다. → `cars.json` 은 **사용자 동작으로만** 바뀝니다(영구삭제 정리 포함).

### 5-5. 메시지 형식

한 회차에 보낼 항목을 **임베드 1개로 묶어** 보냅니다(첫 배포 때 이미 지난 예정 여러 개가 한꺼번에 와도 메시지 폭주가 없게). 필드 25개·6,000자 제한을 넘으면 여러 임베드로 나눕니다.

```
🚗 자동차 점검 알림
──────────────
🔴 [기한 경과] 아반떼 · 엔진오일
   예정일 2027-11-20 (3일 지남) · 예정 58,200km (현재 58,650km, 450km 초과)
🟡 [임박] 아반떼 · 정기점검
   예정일 2027-12-01 (4일 남음)
   ※ 주행거리 기록 기준일 2027-09-30 — 갱신하면 정확해집니다
```

- 들어가는 값: 차량 `nickname`, 카테고리 `label`, 예정일/남은 일수, 예정 km/현재 km/남은(초과) km, (오래됐으면) 주행거리 기준일. **차량번호·메모·장소·비용은 넣지 않습니다**(0-3).
- 임베드 제목에 대시보드 링크는 넣지 않습니다(터널 URL 이 바뀌고, 채널에 URL 을 남길 이유가 없음).

---

## 6. 화면 설계 (ui-dev 대상)

### 6-1. 사이드바

`api/templates/base.html` 의 `/liquor` 링크(현재 145~148행) **바로 아래, `/vwap` 링크 위**에 기존 `<a>` 블록 클래스를 그대로 복사해 추가합니다.

- `href="/car"`, 아이콘 `data-lucide="car"`, 라벨 **내 차**

### 6-2. 페이지 골격

`car.html` 은 `{% extends 'base.html' %}` + `{% block page_title %}내 차{% endblock %}` + `{% block content %}`. 카드 스타일은 `liquor.html`/`settlement.html` 것을 재사용합니다. 휴대폰(S9 등)에서 자주 볼 화면이라 **모바일 1열 우선**으로 만드십시오.

```
1) 차량 선택 탭       — 차량이 2대 이상이면 별명 탭. [+ 차량 추가] 버튼
   (차량 0대)         — 빈 화면 안내 "등록된 차량이 없습니다" + [차량 추가] 버튼만
2) 차량 요약 카드     — 별명 · 차종/연식 · 차량번호 · 현재 주행거리 "(11월 20일 기준)"
                        [주행거리 갱신] 입력칸+저장 · [편집] · [삭제]
                        odometer_stale 이면 "주행거리를 갱신하세요" 작은 안내
3) 다가오는 예정      — schedule.active 인 것만, 급한 순(overdue → upcoming → ok → unknown,
                        같은 상태면 remaining_days 오름차순). 배지 색: overdue 빨강, upcoming 주황, ok 회색
                        각 항목에 [예정 끝내기] 버튼 (schedule_closed: true)
4) 관리 기록 목록     — 카테고리 필터, 날짜 내림차순. 행에: 날짜 · 카테고리 · 주행거리 · 비용 · 장소
                        메모는 펼쳐 보기(줄바꿈 유지: CSS white-space: pre-wrap + textContent)
                        [수정] · [삭제]  (삭제는 확인 없이 즉시 → 되돌리기 토스트)
                        예정이 대체됨/해제됨이면 "예정 종료됨" 작은 회색 표시
5) [+ 기록 추가]      — 6-3
6) 휴지통 (접힘)      — trash.cars / trash.records. 각 항목에 "N일 후 영구 삭제" + [복원]
```

### 6-3. 기록 추가/수정 폼

- 날짜(기본 오늘, `max` = 오늘), 종류(`categories` 중 `hidden: false`), 당시 주행거리, 비용, 장소, 메모(textarea), 다음 예정: 주행거리 간격(km) / 개월 간격.
- 선택한 카테고리가 `schedulable: false` 면 다음 예정 칸 숨김.
- ~~주행거리 간격을 입력했는데 당시 주행거리가 비어 있으면 **화면에서 먼저** "주행거리 간격을 쓰려면 당시 주행거리가 필요합니다" (서버도 400 으로 막음).~~ **(→ 10-7-5 로 변경)** 당시 주행거리와 차량 현재 주행거리가 **둘 다** 비어 있을 때만 막음.
- 엔진오일처럼 간격이 거의 고정인 항목은 **같은 차의 같은 카테고리 직전 기록의 간격 값을 기본값으로 미리 채워** 주면 편합니다(선택 구현, 서버 변경 없음).
- 서버 `invalid_field` 응답의 `field` 로 해당 입력칸 옆에 메시지를 표시합니다. `detail` → 한글 문구 대응표를 화면 코드에 둡니다.
- 저장 성공 후 `odometer_updated: true` 면 "현재 주행거리를 N km 로 갱신했습니다" 토스트.

### 6-4. 차량 삭제 모달 (재인증)

- 브라우저 `confirm()`/`prompt()` 금지. `openModal()` 에는 **고정 HTML** 만 넘기고, 차량 별명은 모달을 연 뒤 `textContent` 로 넣습니다(0-4).
- 안내 문구: "「{별명}」과 관리 기록 {N}건을 휴지통으로 옮깁니다. 30일 안에는 복원할 수 있고, 그 뒤에는 영구 삭제됩니다. 계속하려면 비밀번호를 입력하세요."
- `<input type="password" autocomplete="current-password">`, Enter 로 제출, 빈칸이면 버튼 비활성, 요청 중 버튼 비활성(중복 제출 방지 — 중복 제출은 시도 횟수를 2번 소비함).
- 응답 처리:
  - `200` → 모달 닫기, 목록 새로고침, "휴지통으로 옮겼습니다 [되돌리기]" 토스트(`/restore` 호출)
  - `403 invalid_password` → 입력칸 아래 "비밀번호가 틀렸습니다". 남은 횟수는 표시하지 않음(서버도 알려 주지 않음, ADR-0011 D9)
  - `429 too_many_attempts` → "시도가 너무 많습니다. {retry_after}초 후 다시 시도하세요" + 버튼을 그 시간 동안 비활성(카운트다운). 이 잠금은 **로그인 화면과 공유**된다는 것을 짧게 안내: "(로그인 시도 제한과 같이 적용됩니다)"
  - `401` → `butlerFetch` 가 로그인 화면으로 이동(세션 만료)
- 비밀번호 값은 요청 후 즉시 입력칸에서 지우고, 변수·로컬 저장소에 남기지 않습니다.

### 6-5. 기록 삭제 / 복원

- 삭제 버튼 → 확인 없이 `DELETE` → 목록 새로고침 → 토스트 "휴지통으로 옮겼습니다 [되돌리기]" (5초 정도). 되돌리기 = `POST .../restore`.
- 휴지통 패널의 복원 버튼도 같은 API.
- `409 car_deleted` → "차량이 휴지통에 있습니다. 차량을 먼저 복원하세요."

### 6-6. 렌더링 규칙 (필수 재확인)

- 데이터 값을 DOM 에 넣는 방법은 **`textContent`, `value`, `createElement`** 뿐입니다. `escapeHtml()` 이 있지만 이 페이지에서는 필요 없게 만드는 것이 목표입니다.
- 이벤트는 `addEventListener` 로 붙이고, id 는 `dataset` 이 아니라 클로저로 넘기는 것을 권장합니다.
- 숫자 표시는 `toLocaleString('ko-KR')`. 날짜는 서버 문자열 그대로(`YYYY-MM-DD`) 쓰거나 간단히 변환 — `new Date('2026-11-20')` 는 UTC 로 해석돼 하루 어긋날 수 있으니 날짜 계산은 화면에서 하지 말고 서버의 `remaining_days` 를 쓰십시오.

### 6-7. 병렬 작업용 더미 데이터

백엔드가 끝나기 전에는 4-2 응답 예시를 그대로 JS 상수로 두고 작업하십시오. 상태별 배지를 확인하려면 `schedule.status` 를 `overdue`/`upcoming`/`ok`/`unknown` 으로 바꾼 사본을 몇 개 만들면 됩니다. 완성 후 더미 데이터는 지웁니다.

---

## 7. 테스트

프로젝트 규칙대로 pytest 가 아닌 **직접 실행하는 독립 스크립트**입니다. 둘 다 운영 `data/` 를 건드리지 않아야 하며, 시작·끝의 `data/` 해시가 같은지 확인합니다(`scripts/test_auth_boundary.py` A12 와 같은 방식).

### 7-1. 네트워크 차단 하네스 (두 스크립트 공통, 모든 import 이전에 설치)

`scripts/test_auth_boundary.py` 1~160행 패턴을 그대로 따릅니다.

1. `requests.sessions.Session.request` 를 차단 함수로 교체 + 호출 횟수 기록 (마지막에 0건이어야 통과).
2. `socket.socket.connect` / `socket.create_connection` 도 감싸서 **루프백(127.0.0.1, ::1) 이외 주소는 예외 + 기록** (aiohttp·discord.py 처럼 requests 를 안 쓰는 경로까지 막기 위함).
3. `core.vwap.config_manager.load_dotenv` 를 no-op 으로 (0-5). 그 뒤 `os.environ` 에서 `TOSS_CLIENT_ID`, `TOSS_CLIENT_SECRET`, `TOSS_ACCOUNT_SEQ`, `VWAP_ADMIN_PASSWORD`, `DISCORD_TOKEN` 을 제거.
4. VWAP 하네스(`test_vwap_reliability` import)로 VWAP 설정 DATA_DIR 을 임시 폴더로 — 재인증 테스트용 admin 해시는 임시 설정 파일에 `VwapCrypto.hash_password("테스트비번")` 으로 써 둠.
5. `car_manager.CARS_FILE`/`BAK_FILE`/`DATA_DIR`, `car_alerts.STATE_FILE` 을 임시 폴더로.
6. Discord 는 실제 클라이언트를 만들지 않고 `get_channel()` / `send()` 를 기록만 하는 가짜 객체로.
7. 시각은 `now`/`today` 를 인자로 넘겨 고정(실제 시계에 의존하지 않음).

### 7-2. `test_car_manager.py` (루트, 순수 로직)

| ID | 시나리오 |
|---|---|
| T-C1 | 파일 없음 → 빈 데이터. 차량 추가 후 파일 생성, `.tmp` 잔존 없음 |
| T-C2 | 두 번째 저장부터 `cars.bak.json` 이 직전 내용과 같음 |
| T-C3 | **손상 파일**(`{` 한 글자, `[]`, `{"cars": 1}`) → `CarStoreCorrupt`, 쓰기 시도 후에도 원본 바이트 그대로 |
| T-C4 | 검증: nickname 빈칸/31자, model_year 1949·올해+2, `true`·`"48200"`·`1.5`·`-1` 주행거리, memo 1001자, 제어문자, memo 줄바꿈 허용, `\r\n` 정규화, 미래 날짜(+2일), 2026-02-30, 없는 카테고리, hidden 카테고리, `next_interval_km` 인데 odometer 없음 → 각 `field`/`detail` 확인 |
| T-C5 | 서버 관리 필드(`id`, `created_at`, `deleted_at`, `car_id`)를 요청에 넣어도 무시 |
| T-C6 | `add_months`: 1/31+1=2/28(평년)·2/29(윤년), 12/15+1=다음해 1/15, +120개월 |
| T-C7 | 상태 판정 경계: remaining_days 8/7/0/-1, remaining_km 501/500/1/0/-1, 둘 다 있을 때 급한 쪽, 차량 odometer null → `unknown` |
| T-C8 | 대체 규칙: 엔진오일 2건 → 옛 것 `superseded`; 같은 날짜면 odometer 큰 쪽이 나중; 부품교체 2건 → 둘 다 활성; 나중 기록을 휴지통에 넣으면 옛 예정 다시 활성 |
| T-C9 | `schedule_closed` true/false 토글 |
| T-C10 | 주행거리 자동 갱신: 큰 값 → 갱신+`odometer_updated_at`=오늘, 작은 값 → 그대로, 차량 null → 갱신, 기록 삭제해도 내려가지 않음, 차량 직접 편집은 내려감 |
| T-C11 | 휴지통: 기록 삭제/복원, 이미 삭제 `already_deleted`, 미삭제 복원 `not_deleted`, 휴지통 항목 수정 `deleted` |
| T-C12 | 차량 휴지통: 기록이 활성 목록·알림 대상에서 빠짐, 개별 기록 복원 `car_deleted`, 차량 복원 시 원래대로(개별 삭제했던 기록은 휴지통 유지), 휴지통 차량에 기록 추가 `car_deleted` |
| T-C13 | 영구삭제: 29일 23시간 → 남음, 30일 → 삭제. 차량 영구삭제 시 그 기록 전부(개별 휴지통 포함) 삭제. GET 용 조회 함수는 기한 지난 항목을 빼되 파일은 안 씀 |
| T-C14 | 개수 상한 → `too_many` |
| T-C15 | 동시성: 스레드 20개가 동시에 기록 추가 → 20건 모두 저장, JSON 정상 |
| T-C16 | 알 수 없는 카테고리 id 가 저장돼 있어도 조회·예정 계산이 죽지 않음 |

### 7-3. `scripts/test_car_api.py` (Flask test_client + 알림 루프)

| ID | 시나리오 |
|---|---|
| T-A1 | 미로그인: `GET /car` → 302 `/vwap/?next=%2Fcar`. 모든 `/api/cars*`·`/api/car_records*` → 401. **`X-Butler-Token` 만 있으면 401**(토큰 접근 불가) |
| T-A2 | 로그인 후 CRUD 왕복, 응답 형태가 4장 예시의 키와 일치(키 집합 비교) |
| T-A3 | 본문: Content-Type 이 form → 400 `invalid_body`, 16KB 초과(Content-Length 와 chunked 둘 다) → 413, `NaN` → 400, 깊이 5000 중첩 → 400 |
| T-A4 | 잘못된 id 형식(`../x`, 대문자, 13자) → 404 |
| T-A5 | 차량 삭제: 올바른 비밀번호 → 200·휴지통, 틀림 → **403** `invalid_password`(401 아님), 비밀번호 키 없음/숫자 → 403 |
| T-A6 | 차량 삭제 시도 제한: 고정 시계 `LoginThrottle` 로 교체 → 5번 틀리면 6번째는 올바른 비밀번호여도 429 + `retry_after` + `Retry-After` 헤더, 900초 후 다시 허용 |
| T-A7 | **예산 공유**: 삭제 API 로 5번 틀림 → `POST /vwap/login` 이 올바른 비밀번호로도 429. 반대로 로그인 5번 실패 → 삭제 API 429. (`Cf-Connecting-IP` 같은 값 사용) |
| T-A8 | 비밀번호 값이 응답·`butler_auth` 로그(캡처)·임시 data 파일 어디에도 없음 |
| T-A9 | `store_corrupt`: 임시 `cars.json` 을 깨뜨리면 GET/POST 모두 503, 파일 그대로 |
| T-A10 | 페이지 HTML 에 `BUTLER_API_TOKEN` 값 0건(A9 와 같은 방식) |
| T-N1 | `select_alerts`: 처음 → 보냄, 같은 upcoming 재실행 → 안 보냄, upcoming→overdue → 보냄, overdue 6일 후 → 안 보냄, 7일 후 → 보냄, `OVERDUE_REMIND_DAYS=0` → 재알림 없음 |
| T-N2 | 예정 변경(간격 수정) → 새 키 → 다시 보냄. 예정 종료·기록 삭제 → 상태 키 정리 |
| T-N3 | `_cycle`: 08:59 → 영구삭제만 하고 전송 안 함, 09:00 → 전송. 가짜 채널 `None` → 상태 미기록(다음 회차에 보냄). `send()` 예외 → 상태 미기록, 루프 계속 |
| T-N4 | 전송 인자에 `allowed_mentions` 가 `AllowedMentions.none()` 이고, 별명이 `@everyone` 이어도 그대로 문자열로만 들어감. 메시지에 차량번호·메모 없음 |
| T-N5 | 30개 항목 → 임베드 여러 개로 나뉘고 각 임베드가 Discord 제한(필드 25, 6,000자) 이하 |
| T-N6 | `CAR_CHANNEL_ID=0` → `start_car_alerts` 가 루프를 시작하지 않음 |
| T-N7 | 알림 상태 파일 손상 → 빈 상태로 시작(예외 없음) |
| T-S1 | `sync_s9.matches_exclude()` 가 `data/cars.json`, `data/cars.bak.json`, `data/car_alert_state.json` 을 모두 제외로 판정, `get_local_files()` 결과에 없음 |
| T-Z | 마지막: 네트워크 호출 0건, 운영 `data/` 해시 전후 동일 |

**회귀**: 구현 후 `scripts/test_auth_boundary.py`, `scripts/test_login_priority_and_mode.py`, `test_liquor_manager.py` 도 다시 돌려 기존 인증·로그인 제한이 바뀌지 않았는지 확인합니다.

---

## 8. 구현 순서와 작업 분할

### 8-1. junior-dev (백엔드) — 이 순서대로, 단계마다 테스트 확인

1. **`sync_s9.py` 제외 목록 6개 항목 (0-1)** + T-S1 — 가장 먼저
2. `core/car_manager.py`: 카테고리 상수, 로드/저장(2-5), 검증(3-4), 차량·기록 CRUD, 주행거리 자동 갱신(2-4) → T-C1~C5, C10, C14~C16
3. `core/car_manager.py`: 예정 계산·대체 규칙(3-2, 3-3), 휴지통·영구삭제(3-5), `list_for_api(now)` → T-C6~C9, C11~C13
4. `api/reauth.py` + `api/car_api.py`(Blueprint) + `flask_app.py` 등록 → T-A1~A10
5. `core/car_alerts.py` + `config/constants.py` `CAR_CHANNEL_ID` + `butler_pro.py` `start_car_alerts(client)` 1줄 → T-N1~N7
6. 문서: ADR-0011 하단에 정정 메모 P6 추가("`/car`·`/api/cars*` 비공개(admin 세션), 차량 삭제 재인증은 `/vwap/login` 과 시도 제한 공유 — ADR-0013"), `docs/OPERATING_GUIDE.md` 에 `CAR_CHANNEL_ID`(선택)·데이터 파일 3개·손상 시 복구(`cars.bak.json`) 추가, ADR-0013 상태를 Accepted 로 바꾸고 관련 커밋 기입
7. 회귀 테스트 3종 (7-3 하단)

### 8-2. ui-dev (화면) — 1~3 은 백엔드와 동시에 시작 가능

1. `base.html` 사이드바 메뉴 (6-1)
2. `car.html` 골격 + 더미 데이터(6-7)로 요약 카드·다가오는 예정·기록 목록 렌더 (`textContent` 원칙 6-6)
3. 기록 추가/수정 폼(6-3), 휴지통 패널, 되돌리기 토스트(6-5)
4. 차량 추가/편집/주행거리 갱신, 차량 삭제 재인증 모달(6-4) — 403/429/401 분기
5. 백엔드 4단계 완료 후 실제 API 연결, 더미 데이터 제거

### 8-3. senior-dev 리뷰 포인트 (구현 후)

- `reauth.py` 가 `vwap_api.login_throttle` 을 **호출 시점에** 읽는지, T-A7 이 통과하는지
- 모든 변경이 락 안의 읽기-수정-저장 한 덩어리인지, 손상 파일을 덮어쓰는 경로가 없는지
- `car.html` 에 데이터가 `innerHTML`/속성 문자열로 들어가는 곳이 없는지 (`grep innerHTML` 결과의 각 줄 확인)
- 알림의 `allowed_mentions`, 차량번호 미포함

### 8-4. 배포 절차 (코드 완성 후, 사용자가 수행)

1. `python dev_pjt/sync_manager/sync_s9.py` 로 S9 전송 (0-1 제외 목록이 들어간 sync_s9 로)
2. S9 에서 `pm2 restart butler`
3. 터널 URL 로 접속 → 로그인 → `/car` 에서 차량 등록·기록 입력 (0-2)
4. 디스코드 '자동차점검' 채널에 봇 권한(메시지 보내기·임베드 링크)이 있는지 확인. 없으면 PM2 로그에 "채널을 찾을 수 없음"이 남음
5. 확인: 미로그인 `/car` → 로그인 화면, 예정이 임박한 테스트 기록 1건으로 다음 정각(09~21시)에 알림이 오는지

---

## 9. 명시적으로 하지 않기로 한 것

- **비용 통계·차트(2단계)** — 범위 밖. 비용·날짜·카테고리가 이미 저장되므로 나중에 `GET /api/cars` 응답만으로 화면에서 계산할 수 있습니다(주류 7장 방식).
- **사진 업로드** — 요구사항에서 제외.
- **휴지통 수동 즉시 영구삭제 / 휴지통 비우기** — 비밀번호 재인증이 필요한 두 번째 파괴 경로가 생깁니다. 30일 자동 삭제로 충분하다고 보고 v1 에서 뺐습니다.
- **차량 '비활성(판매함)' 상태** — 삭제와 다른 개념이라 휴지통으로 대신하지 않습니다. 필요해지면 `archived_at` 선택 필드로 추가합니다.
- **SQLite** — 차량 몇 대·기록 수백 건, 1인 사용. 기존 flat JSON 패턴으로 충분합니다.
- **알림 기준값 화면 설정** — 500km/7일/09~21시/7일 재알림은 코드 상수입니다. 바꿀 일이 잦으면 그때 설정 파일로 뺍니다.
- **API 토큰(기계) 접근** — 차량 정보를 읽을 기계 클라이언트가 없습니다.

---

## 10. 2차 확장 — 예약(미래 일정) (2026-12-01 설계, 구현·배포 완료 `f296ba6`)

### 10-0. 왜 바꾸나 / 무엇을 바꾸나

사용자 원문: *"현재 과거기록만 작성하는데, 예약하고싶어도 km를 적어야되는점이 불합리야, 미래일정도 등록하기 적합하게 해줘"*

지금은 (1) 기록 날짜가 오늘+1일까지만 허용되고, (2) 앞으로의 일은 기록의 "다음 예정 간격"으로만 표현되며, (3) 주행거리 간격을 쓰려면 그 기록에 당시 주행거리를 반드시 적어야 합니다. 2차 확장은 세 가지를 합니다.

| # | 내용 | 절 |
|---|---|---|
| A | **예약(plan)** — 날짜·종류만 필수, 미래 날짜 허용, 주행거리 불필요. 휴지통 규칙은 기록과 동일 | 10-2, 10-3 |
| B | **완료 처리** — 예약 → 실제 기록 전환(되돌리기 가능) | 10-4 |
| C | **주행거리 간격 기준값** — 기록 주행거리가 비면 차량 현재 주행거리를 기준으로 저장 | 10-5 |
| D | **예약 알림** — 7일 이내 / 전날 / 당일 / 지남(7일마다 재알림), 목표 주행거리가 있으면 500km 기준도 | 10-6 |
| E | **화면** — 차량 상세 맨 위 "다가오는 일정", 추가 버튼을 "기록 / 예약" 두 개로 | 10-7 |

**바꾸지 않는 것**: 기록의 날짜 상한(오늘+1일), 기존 "다음 예정"(기록 기반 주기) 계산·대체 규칙·알림 규칙, 휴지통 30일, 인증·재인증, 저장 방식(원자적 쓰기·락·`.bak`·손상 보호), sync 제외 목록(같은 `data/cars.json` 파일이라 추가 항목 없음).

### 10-1. 핵심 결정 요약 (근거·기각안은 ADR-0014)

1. **예약은 `records` 와 분리된 최상위 배열 `plans` 에 둔다.** (`records[].kind` 필드 방식 기각) — 기존 기록 경로(대체 규칙·주행거리 자동 갱신·목록·개수 상한·앞으로의 비용 통계)가 예약을 **구조적으로** 볼 수 없게 해서 필터 누락 회귀를 원천 차단. 옛 코드로 되돌려도 `plans` 는 무시되고 파일에 그대로 보존됨.
2. **완료 처리 = 새 기록 생성 + 예약에 완료 표시(`completed_at`, `completed_record_id`)** — 같은 객체의 종류를 바꾸지 않음. 되돌리기(`reopen`)는 생성된 기록을 휴지통으로 보내고 완료 표시를 지움(둘 다 30일 안에 복구 가능).
3. **주행거리 간격 기준값은 별도 필드 `base_odometer_km`** — 기록의 `odometer_km`(실측값)를 지어내 채우지 않음. 대체 규칙의 정렬 키·주행거리 자동 갱신에 영향 0.
4. **API 는 예약 전용 엔드포인트** (`/api/cars/<car_id>/plans`, `/api/car_plans/<plan_id>…`) — 기록 API 와 같은 경로 모양·같은 응답 규약·같은 인증.
5. **알림은 기존 루프·상태 파일을 그대로 쓰고 레벨만 확장** (`upcoming < d1 < today < overdue`). 예약 키는 `plan:` 접두사로 구분.

### 10-2. 데이터 스키마 추가

#### 10-2-1. 파일 형태 (추가분만)

```json
{
  "version": 1,
  "cars": [ ... 변경 없음 ... ],
  "records": [
    {
      "id": "5e0b7c11aa90", "car_id": "c81f0a2d93b4", "date": "2026-12-15", "category": "engine_oil",
      "odometer_km": null, "cost_krw": 89000, "place": "", "memo": "",
      "next_interval_km": 10000, "next_interval_months": 12,
      "base_odometer_km": 48200,
      "from_plan_id": "7a1c2e3f4b5d",
      "schedule_closed_at": null, "created_at": "...", "updated_at": "...", "deleted_at": null
    }
  ],
  "plans": [
    {
      "id": "7a1c2e3f4b5d",
      "car_id": "c81f0a2d93b4",
      "date": "2026-12-15",
      "category": "inspection",
      "target_odometer_km": null,
      "expected_cost_krw": 150000,
      "place": "블루핸즈 동탄점",
      "memo": "오전 10시 예약",
      "completed_at": null,
      "completed_record_id": null,
      "created_at": "2026-12-01 10:00:00",
      "updated_at": "2026-12-01 10:00:00",
      "deleted_at": null
    }
  ]
}
```

#### 10-2-2. 예약 필드

| 필드 | 타입 | 필수 | 규칙 |
|---|---|---|---|
| `id` | string | 서버 | `new_id()` (차량·기록과 같음) |
| `car_id` | string | 서버 | URL 경로에서 정함. PUT 으로 못 바꿈 |
| `date` | string | **O** | `YYYY-MM-DD`, 실제 존재하는 날짜. **오늘−1일 ~ `add_months(오늘, 36)`**(3년). 아래 10-3-2 |
| `category` | string | **O** | 기록과 같은 규칙(3-1 의 `id`, `hidden` 이면 새로 못 씀). `schedulable` 은 예약과 무관 |
| `target_odometer_km` | int \| null | X | 목표 주행거리(절대값, "이 km 쯤에 하기"). 0 ~ 2,000,000. **입력 안 해도 됨** |
| `expected_cost_krw` | int \| null | X | 예상 비용(원). 0 ~ 100,000,000 |
| `place` | string | X | 0~50자, 기본 `""` |
| `memo` | string | X | 0~1000자, 줄바꿈 허용, 기본 `""` (시각은 여기에 적음 — 10-9) |
| `completed_at` | string \| null | 서버 | 완료 처리 시각. `null` 이면 미완료 |
| `completed_record_id` | string \| null | 서버 | 완료 처리로 생긴 기록 id |
| `created_at` / `updated_at` / `deleted_at` | | 서버 | 기록과 같음 |

필드 이름이 기록과 다른 이유: 기록의 `odometer_km`·`cost_krw` 는 "실제로 그랬다"는 사실이고, 예약의 값은 "목표·예상"입니다. 이름을 다르게 해 두면 나중에 통계·화면 코드가 둘을 섞어 쓰는 실수를 막습니다.

#### 10-2-3. 기록 필드 추가 (서버 관리, 요청에 들어와도 무시)

| 필드 | 의미 | 없을 때 |
|---|---|---|
| `base_odometer_km` | 주행거리 간격의 기준점 대용값 (10-5) | `null` 로 읽음 |
| `from_plan_id` | 이 기록을 만든 예약 id (10-4) | `null` 로 읽음 |

서버 관리 필드 목록(3-4 "무시" 대상)에 `base_odometer_km`, `from_plan_id`, `completed_at`, `completed_record_id` 를 추가합니다.

개수 상한: **`MAX_PLANS = 1000`**(휴지통·완료 포함). 넘으면 `409 too_many`.

#### 10-2-4. 하위 호환 규칙 (필수 — 운영 `data/cars.json` 은 손대지 않음)

| 상황 | 처리 |
|---|---|
| 파일에 `plans` 키가 없음 (지금 운영 파일 전부) | `_load()` 에서 `data.setdefault("plans", [])`. **마이그레이션 스크립트 없음.** 다음 저장 때 `"plans": []` 가 자연히 써짐 |
| `plans` 가 있는데 리스트가 아님 / 항목이 dict 가 아니거나 `id`(str) 없음 | `cars`·`records` 와 같이 `CarStoreCorrupt` (덮어쓰지 않음) |
| 기존 기록에 `base_odometer_km`·`from_plan_id` 없음 | 읽을 때 `.get()` 으로 `None`. 파일을 일괄 수정하지 않음 |
| `version` | **`1` 유지.** 지금 어떤 코드도 `version` 으로 분기하지 않고, 이번 변경은 전부 "없으면 빈 값"인 추가분이라 옛 리더·새 리더가 같은 파일을 안전하게 읽음. (`version` 은 기존 필드의 **의미**가 바뀔 때 올림) |
| **옛 코드로 되돌림**(롤백) | 옛 `_load`/`_save` 는 dict 전체를 그대로 쓰므로 `plans` 와 새 기록 필드가 **보존됨**(옛 코드는 무시). 단 옛 코드에서 `base_odometer_km` 로만 기준점이 있는 기록은 주행거리 예정이 `unknown` 으로 보이고, 그 기록을 옛 화면에서 수정하면 `requires_odometer` 로 막힘 — 데이터 손실은 없음 |
| 알림 상태 파일 `data/car_alert_state.json` | 기존 키(`record_id|due_date|due_km`)·레벨 이름(`upcoming`/`overdue`) 그대로 유효. 예약 키는 새 접두사라 충돌 없음 |

### 10-3. 예약 등록·수정·삭제

#### 10-3-1. 함수 (core/car_manager.py)

`validate_plan(payload, now, partial, existing=None)`, `add_plan(car_id, payload, now)`, `update_plan(plan_id, payload, now)`, `delete_plan(plan_id, now)`, `restore_plan(plan_id, now)`, `complete_plan(plan_id, payload, now)`, `reopen_plan(plan_id, now)`. 모두 기존과 같이 `_mutate(now, op)` (락 안 읽기→정리→변경→저장) 한 덩어리입니다. 문자열·정수 검증은 기존 `_int_field`/`_str_field` 를 그대로 재사용합니다.

#### 10-3-2. 검증 규칙

- `date`
  - 형식·실존·타입 검사는 기록과 동일(`type` / `invalid_date`).
  - `d < 오늘 − 1일` → `past_date` ("지난 일은 '기록'으로 남기세요"). −1일은 기록의 +1일과 같은 시간대 여유.
  - `d > add_months(오늘, 36)` → `too_far`.
  - **수정(PUT)에서 보낸 `date` 가 저장된 값과 같으면 범위 검사를 건너뜀.** 화면은 수정 시 폼 전체를 다시 보내므로, 이미 날짜가 지난 예약의 메모만 고쳐도 `past_date` 로 막히면 안 됩니다(기존 `hidden` 카테고리의 `same_as_stored` 처리와 같은 방식).
- `category`: 기록과 같음(`unknown_category`, `same_as_stored` 허용).
- `target_odometer_km` 0~2,000,000, `expected_cost_krw` 0~100,000,000(0 허용): JSON 정수만.
- `place`·`memo`: 기록과 같음.
- 예약에는 `next_interval_*`·`odometer_km`·`cost_krw` 키가 없습니다. 보내도 무시(알 수 없는 키 규칙).

#### 10-3-3. 휴지통 (3-5 와 동일 규칙)

| 동작 | 규칙 |
|---|---|
| 삭제 `DELETE /api/car_plans/<id>` | 비밀번호 없음, 즉시 `deleted_at` + 화면 "되돌리기" 토스트. 이미 휴지통 `409 already_deleted`, 차량 휴지통 `409 car_deleted`, **완료된 예약 `409 completed`** |
| 복원 `POST …/restore` | 휴지통에 없음 `409 not_deleted`, 차량 휴지통 `409 car_deleted` |
| 수정 `PUT` | 휴지통 `409 deleted`, 차량 휴지통 `409 car_deleted`, 완료됨 `409 completed` |
| 차량 휴지통 | 예약의 `deleted_at` 은 건드리지 않음 → 자동으로 숨김, 차량 복원 시 그대로 돌아옴 |
| 영구삭제 (`_purge`) | ① `deleted_at` + 30일 경과 ② 차량이 영구삭제됐거나 `car_id` 차량이 없음(고아) ③ **완료된 예약은 `completed_at` + 30일 경과 시** 삭제(완료 사실은 기록이 이미 갖고 있고, 그때까지만 되돌리기 가능) |

`_purge(data, now)` 는 내부적으로 `(차량, 기록, 예약)` 3개 수를 세고 로그를 `[Car] 휴지통 영구삭제: 차량 N, 기록 M, 예약 K` 로 남깁니다. **`purge_expired()` 의 반환값은 기존 `(차량 수, 기록 수)` 2-튜플을 유지**합니다(기존 테스트 T-C13 이 이 형태를 검사함). 단 저장 조건은 "셋 중 하나라도 > 0" 입니다.

#### 10-3-4. 예약 상태 (응답 시점 계산, 저장 안 함)

`remaining_days = (date − 오늘).days`, `remaining_km = target_odometer_km − car.odometer_km` (둘 중 하나라도 `null` 이면 `null`).

`judge_plan_status(remaining_days, remaining_km)` — 위에서부터 먼저 맞는 것:

| status | 조건 | 화면 배지 예 |
|---|---|---|
| `overdue` | `remaining_days < 0` **또는** `remaining_km <= 0` | `3일 지남` / `목표 km 도달` (빨강) |
| `today` | `remaining_days == 0` | `D-DAY` (주황 진함) |
| `d1` | `remaining_days == 1` | `D-1` (주황) |
| `upcoming` | `2 <= remaining_days <= 7` **또는** `0 < remaining_km <= 500` | `D-5` (주황 옅음) |
| `ok` | 그 외 | `D-23` (회색) |

기준값은 기존 상수 `UPCOMING_DAYS = 7`, `UPCOMING_KM = 500` 을 그대로 씁니다. 날짜는 필수이므로 `unknown` 은 없습니다.

### 10-4. 완료 처리 / 완료 취소

#### 10-4-1. 완료 `POST /api/car_plans/<plan_id>/complete`

요청 본문 = **기록 추가(4-4) 본문과 같은 형태**. 키가 없으면 아래 기본값을 씁니다(화면은 폼으로 전부 채워 보내는 것을 권장).

| 키 | 없을 때 기본값 | 검증 |
|---|---|---|
| `date` | 오늘 | **기록 규칙 그대로**(미래 불가, 오늘+1일까지) |
| `category` | 예약의 `category` | 기록 규칙 (완료 시 종류를 바꿔도 됨) |
| `odometer_km` | `null` | 기록 규칙 (선택) |
| `cost_krw` | `null` (예상 비용을 자동으로 옮기지 않음 — 실제 비용은 사용자가 확인해 넣음. 화면이 예상 비용을 미리 채워 줌) | 기록 규칙 |
| `place` / `memo` | 예약의 값 | 기록 규칙 |
| `next_interval_km` / `next_interval_months` | `null` | 기록 규칙 + 10-5 |

처리 (한 번의 `_mutate` 안에서, 순서대로):

1. 예약 조회 → 없음 `404` / 휴지통 `409 deleted` / 이미 완료 `409 completed`
2. 차량 휴지통 → `409 car_deleted`
3. 기본값을 채운 본문으로 `validate_record(..., partial=False)` → 실패 시 `400 invalid_field`(필드명은 기록 기준: `date`, `odometer_km` …)
4. 기록 개수 상한 → `409 too_many`
5. 새 기록 생성 (`from_plan_id = plan.id`), 10-5 기준값 적용, `_raise_odometer` (기존 기록 추가와 **완전히 같은** 경로 — 대체 규칙·주행거리 자동 갱신이 정상 기록처럼 작동)
6. 예약에 `completed_at = 지금`, `completed_record_id = 새 기록 id`, `updated_at = 지금`
7. 저장

구현 메모: 5번은 `add_record` 의 `op` 안쪽을 `_insert_record(data, car, cleaned, now, from_plan_id=None)` 같은 내부 함수로 빼서 `add_record` 와 `complete_plan` 이 같이 쓰게 하십시오. 두 경로가 갈라지면 대체·자동 갱신 규칙이 어긋납니다.

응답 `200`:
```json
{
  "status": "success",
  "record": { "...기록 + schedule...": "", "from_plan_id": "7a1c2e3f4b5d" },
  "plan": { "...예약...": "", "completed_at": "2026-12-15 18:20:00", "completed_record_id": "5e0b7c11aa90" },
  "car": { "...차량...": "" },
  "odometer_updated": true
}
```

#### 10-4-2. 완료 취소 `POST /api/car_plans/<plan_id>/reopen` (본문 없음)

화면의 "기록으로 옮겼습니다 [되돌리기]" 토스트가 부릅니다.

1. 예약 조회 → 없음(30일 지나 영구삭제 포함) `404` / 완료 아님 `409 not_completed` / 휴지통 `409 deleted`
2. 차량 휴지통 → `409 car_deleted`
3. `completed_record_id` 기록이 있고 휴지통이 아니면 → 그 기록을 **휴지통으로**(`deleted_at = 지금`). 이미 휴지통이거나 없으면 그대로 둠
4. 예약의 `completed_at`, `completed_record_id` → `null`
5. 저장

응답 `200 {"status":"success","plan":{...},"trashed_record_id":"5e0b7c11aa90" | null}`

- 기록을 바로 지우지 않고 휴지통으로 보내는 이유: 완료 후 사용자가 그 기록을 고쳤을 수 있습니다. 되돌리기도 되돌릴 수 있어야 합니다.
- 주행거리 자동 갱신(`_raise_odometer`)으로 올라간 차량 주행거리는 **내리지 않습니다**(2-4 와 같은 원칙).
- 완료된 예약은 어디에도 목록으로 보이지 않습니다(기록이 그 역할). v1 의 되돌리기 수단은 **토스트뿐**입니다. 기록 카드에 "예약에서 완료됨" 표시는 `from_plan_id` 로 할 수 있으나 그 카드에서의 완료 취소 버튼은 범위 밖(10-9).
- 완료로 생긴 기록을 사용자가 기록 목록에서 직접 삭제해도 예약은 **완료 상태 유지**(다시 나타나지 않음). 예약을 되살리고 싶으면 토스트 되돌리기만 씀.
- reopen 으로 휴지통에 간 기록을 `POST /api/car_records/<id>/restore` 로 복원할 때, 그 기록의 `from_plan_id` 예약이 존재하고 휴지통이 아니며 미완료이면 같은 저장에서 예약을 다시 완료로 표시합니다(`completed_at`=지금, `completed_record_id`=그 기록). 예약이 휴지통이거나 이미 다른 기록으로 완료됐거나 없으면 기록만 복원합니다. 응답 모양은 그대로이고, 화면은 복원 뒤 목록을 다시 조회하므로 예약이 사라진 모습이 바로 반영됩니다.

### 10-5. 주행거리 간격 기준값 (`base_odometer_km`)

**규칙** — 기록을 추가·수정·완료 처리할 때, **락 안에서**(차량 값을 봐야 하므로) 병합된 결과에 적용:

| 병합 결과 | `base_odometer_km` |
|---|---|
| `next_interval_km` 가 `null` | `null` 로 지움 |
| 기록 `odometer_km` 가 있음 | `null` 로 지움 (실측값이 우선) |
| `next_interval_km` 있음 + 기록 `odometer_km` 없음 + **이미 저장된 `base_odometer_km` 가 있음** | **그대로 유지** |
| `next_interval_km` 있음 + 기록 `odometer_km` 없음 + 저장된 값 없음 | 차량 현재 `odometer_km` 로 채움 |
| 위 경우인데 차량 `odometer_km` 도 `null` | `400 invalid_field / next_interval_km / requires_odometer` |

- "이미 있으면 유지"가 핵심입니다. 화면은 수정 때 폼 전체를 다시 보내므로, "요청에 `next_interval_km` 가 있으면 다시 채움"으로 구현하면 **메모만 고쳐도 기준점이 현재 주행거리로 밀려 예정 km 가 뒤로 미뤄집니다.**
- 기존 `validate_record` 끝의 `requires_odometer` 교차 검사는 **삭제**하고, 위 규칙을 `_apply_base_odometer(rec, car)` 로 `add_record`·`update_record`·`complete_plan` 의 `op` 안에서 호출합니다(검증 함수는 락 밖에서 돌아 차량 값을 모름). `op` 안에서 `CarError` 를 내면 저장되지 않으므로 안전합니다.
- `compute_schedule`: `odo = record.odometer_km if not None else record.base_odometer_km`.
- **바뀌지 않는 것**: 대체 규칙 정렬 키 `_order_key` 는 여전히 기록 `odometer_km` 만 봄(지어낸 값이 순서를 바꾸지 않음). `_raise_odometer` 도 기록 `odometer_km` 만 봄(기준값은 차량 값 그 자체라 올릴 일이 없음).
- 응답의 `schedule` 에 `"due_km_basis": "record" | "car" | null` 추가 (`null` = 주행거리 간격 없음). 화면은 `"car"` 면 "(기준: 입력 당시 차량 주행거리 48,200km)" 를 표시.
- 한계(화면 안내 문구로 드러냄): 과거 날짜 기록에 간격을 넣으면 "그날의 주행거리"가 아니라 "입력하는 지금의 차량 주행거리"가 기준이 됩니다. 정확히 하려면 당시 주행거리를 적으면 됩니다. 차량 주행거리가 오래됐으면(`odometer_stale`) 기준점도 그만큼 부정확합니다.

### 10-6. 알림 (core/car_alerts.py 확장)

#### 10-6-1. 수집

`car_manager.collect_active_plans(today)` 추가 — 활성 차량의 예약 중 **휴지통 아님 + 미완료** 전부(상태 무관). 항목 형태는 `collect_active_schedules` 와 맞춥니다.

```python
{
  "kind": "plan", "plan_id": "...", "car_id": "...", "nickname": "아반떼",
  "category": "inspection", "label": "정기점검",
  "due_date": "2026-12-15", "due_km": None,          # due_km = target_odometer_km
  "remaining_days": 14, "remaining_km": None,
  "status": "ok",                                     # 10-3-4 의 judge_plan_status
  "car_odometer_km": 48200, "odometer_updated_at": "2026-11-20", "odometer_stale": False,
  "key": "plan:7a1c2e3f4b5d|2026-12-15|"
}
```

기존 `collect_active_schedules` 항목에는 `"kind": "schedule"` 만 추가합니다(키·나머지 그대로).

`_cycle` 3단계는 `schedules = 기존 + collect_active_plans(today)` 로 합칩니다. 둘 다 같은 `try/except CarStoreCorrupt` 안에서 부르고, 손상이면 정리 없이 끝(기존 규칙).

#### 10-6-2. 레벨과 중복 방지

```python
_LEVEL = {"upcoming": 1, "d1": 2, "today": 3, "overdue": 4}
```

- `select_alerts` 로직은 **바꾸지 않습니다**(처음 → 보냄, 레벨 상승 → 보냄, `overdue` 지속 → 7일마다). 기존 예정은 `upcoming`/`overdue` 만 내므로 1→4 의 순서 관계가 그대로라 동작이 같습니다. 상태 파일에는 레벨 **이름**이 저장되므로 기존 파일과 호환됩니다.
- 결과적으로 예약 하나는 **7일 이내(또는 목표 500km 이내) → 전날 → 당일 → 지남 → 지남 7일마다** 순으로 단계마다 1번씩 울립니다. 단계를 건너뛰어 들어오면(예: 내일 날짜로 오늘 등록) 현재 단계 1번만 울립니다.
- "당일" 알림은 09:00 이후 첫 회차(1시간 주기)에 갑니다(기존 전송 시간 창).
- **키** = `plan:<plan_id>|<date>|<target_odometer_km 또는 빈칸>`. 예약 날짜·목표 km 를 고치면 키가 바뀌어 단계가 처음부터 다시 시작됩니다. 완료·삭제되면 활성 목록에서 빠져 기존 `prune_state` 가 키를 지웁니다.
- 기존 기록 예정 키(`record_id|…`)는 **형식을 바꾸지 않습니다**(바꾸면 운영 중인 상태가 무효가 되어 활성 예정이 한 번씩 다시 울림).
- 회차 정렬(`_sort_key`)은 레벨 높은 순이므로 `overdue → today → d1 → upcoming` 순으로 표시됩니다.

#### 10-6-3. 메시지

예약 항목의 필드 제목만 다르게(`_field_for` 가 `kind` 로 분기), 본문은 `_item_lines` 재사용(`예정일 … (N일 남음/오늘/N일 지남)`, 목표 km 가 있으면 `예정 …km (현재 …)`):

| status | 필드 제목 |
|---|---|
| `upcoming` | `📅 [예약 임박] 아반떼 · 정기점검` |
| `d1` | `📅 [예약 내일] …` |
| `today` | `📅 [예약 오늘] …` |
| `overdue` | `🔴 [예약 지남] …` + 본문 끝에 `완료했다면 대시보드에서 '완료' 처리하세요` |

- 기존 원칙 유지: 차량번호·메모·**장소**·비용 미포함, `allowed_mentions=AllowedMentions.none()`. (장소를 넣을지는 사용자 확인 항목 — 결과 보고 참조. 기본은 미포함.)
- 임베드 색: 회차에 `overdue` 가 있으면 빨강, 아니면 주황(기존 그대로).

### 10-7. 화면 (api/templates/car.html)

#### 10-7-1. 배치 (차량 상세, 위에서부터)

```
1) 차량 요약 카드               — 기존
2) 다가오는 일정 (신규)         — car.plans 날짜 오름차순(서버가 정렬해 줌). 0건이면
                                  "예약한 일정이 없습니다. '+ 예약'으로 정비·검사 일정을 등록하세요."
3) 정비 주기 예정 (기존 '다가오는 예정' — 제목만 변경, 동작 그대로)
4) 관리 기록 목록 (기존)        — 상단 버튼 [+ 기록] [+ 예약] 두 개 (기존 '+ 기록 추가' 대체)
5) 휴지통 (접힘)                — trash.plans 추가
```

"요약 카드 아래 맨 위"에 두는 이유: 예약은 사용자가 직접 날짜를 잡은 일이라 주기 예정보다 확실하고 급합니다.

#### 10-7-2. 일정 카드

- 배지: `remaining_days` 로 글자를 만듭니다(브라우저에서 날짜 계산 금지 — 6-6). `>0` → `D-N`, `0` → `D-DAY`, `<0` → `N일 지남`. `status === "overdue"` 인데 `remaining_days >= 0` 이면(목표 km 도달) `목표 km 도달`. 색은 10-3-4 표.
- 본문: 종류 라벨 · 날짜 · (있으면) 장소 · 예상 비용 · 목표 km(+ `remaining_km` 으로 "N km 남음/초과") · 메모(접어서, `pre-wrap` + `textContent`).
- 버튼: **[완료]** (10-7-4) · [수정] · [삭제](확인 없이 휴지통 → "휴지통으로 옮겼습니다 [되돌리기]" 토스트 = `restore`).

#### 10-7-3. 예약 추가/수정 폼 — 별도 모달 `plan-modal`, 입력 id 접두사 `pf-`

기록 폼(`rf-*`)에 모드를 섞지 말고 따로 만드십시오(필드·검증이 달라 조건문이 얽힘).

- 날짜(필수, `min` = `data.today`, `max` = `data.plan_date_max`, 기본값 빈칸), 종류(필수), 목표 주행거리(선택, 안내 "비워 둬도 됩니다"), 예상 비용, 장소, 메모.
- 수정 모드에서 이미 지난 예약이면 `min` 을 그 예약 날짜로 낮춰 폼이 막히지 않게(서버도 같은 값은 통과 — 10-3-2).
- 서버 `detail` 한글 문구 추가: `past_date` → "오늘 이전 날짜는 예약할 수 없습니다. 지난 일은 '기록'으로 남기세요.", `too_far` → "3년 이내 날짜만 예약할 수 있습니다."
- 저장 성공 → `load()` 후 토스트 "예약을 추가했습니다 / 수정했습니다".

#### 10-7-4. 완료 처리 — 기존 기록 모달 재사용 (`completing` 모드)

- [완료] → 기록 모달(`record-modal`)을 열되 제목 "예약 완료 → 기록으로", 미리 채움: 날짜 = `data.today`(`max` 는 기존대로 오늘), 종류·장소·메모 = 예약 값, 비용 = 예약의 `expected_cost_krw`(사용자가 실제 금액으로 고침), 당시 주행거리·다음 예정 간격 = 빈칸(기존 "직전 기록 간격 미리 채우기"는 그대로 작동해도 됨).
- 제출 → `POST /api/car_plans/<id>/complete` (기록 추가 대신). 오류 표시는 기존 `showServerError('rf', r)` 그대로(필드명이 기록과 같음). `409 completed` → "이미 완료된 예약입니다" 후 `load()`.
- 성공 → 모달 닫기, `load()`, 토스트 **"기록으로 옮겼습니다 [되돌리기]"** → 되돌리기 = `POST …/reopen` → `load()` + "완료를 취소했습니다". `odometer_updated` 토스트는 기존과 같음.

#### 10-7-5. 기록 폼 변경 (10-5 반영)

- 주행거리 간격 클라이언트 검사: **당시 주행거리 빈칸 AND 차량 `odometer_km === null`** 일 때만 오류. 문구 변경: `requires_odometer` → "주행거리 간격을 쓰려면 당시 주행거리나 차량 현재 주행거리가 필요합니다."
- 당시 주행거리가 빈칸이고 간격을 넣었으면 입력칸 아래 회색 안내: "비워 두면 차량 현재 주행거리(48,200km)를 기준으로 계산합니다."
- 정비 주기 예정 카드: `schedule.due_km_basis === "car"` 면 "(기준: 입력 당시 차량 주행거리 N km)" 한 줄. `N` 은 `rec.base_odometer_km`.

#### 10-7-6. 기타

- 기록 카드: `from_plan_id` 가 있으면 작은 회색 태그 "예약에서 완료" (선택 구현).
- 휴지통: `trash.plans` 항목 = "[예약] 날짜 · 종류 · 차량 별명 · N일 후 영구 삭제 [복원]". `409 car_deleted` 문구는 기록과 같음.
- 차량 삭제 모달 문구: "「{별명}」과 관리 기록 {N}건, 예약 {M}건을 휴지통으로 옮깁니다 …" (`M` = 그 차량 `plans.length`).
- XSS 규칙(0-4, 6-6) 동일: 예약의 장소·메모도 `textContent` 만.
- 정비 주기 예정 카드에 "[예약으로 잡기]" 버튼(예정 `due_date`·종류로 예약 폼 미리 채움)은 **선택 구현** — 서버 변경 없음.

### 10-8. API 계약 (예약)

인증·본문 규칙·응답 규약은 4-0 과 완전히 같습니다(`admin_required`, JSON 객체만, 16KB, id 형식 `^[0-9a-f]{12}$` 아니면 404). 라우트는 `api/car_api.py` 의 같은 Blueprint 에 추가합니다.

#### 10-8-1. `GET /api/cars` 응답 추가분

```json
{
  "status": "success",
  "settings": { "upcoming_km": 500, "upcoming_days": 7, "trash_days": 30, "odometer_stale_days": 30,
                "plan_max_months": 36 },
  "today": "2026-12-01",
  "plan_date_max": "2029-12-01",
  "cars": [
    {
      "id": "c81f0a2d93b4", "...": "기존 차량 필드",
      "records": [
        { "...": "기존 기록 필드", "base_odometer_km": 48200, "from_plan_id": null,
          "schedule": { "...": "기존", "due_km_basis": "car" } }
      ],
      "plans": [
        {
          "id": "7a1c2e3f4b5d", "car_id": "c81f0a2d93b4", "date": "2026-12-15", "category": "inspection",
          "target_odometer_km": null, "expected_cost_krw": 150000,
          "place": "블루핸즈 동탄점", "memo": "오전 10시 예약",
          "completed_at": null, "completed_record_id": null,
          "created_at": "2026-12-01 10:00:00", "updated_at": "2026-12-01 10:00:00",
          "remaining_days": 14, "remaining_km": null, "status": "ok"
        }
      ]
    }
  ],
  "trash": {
    "cars":    [ { "...": "기존", "plan_count": 2 } ],
    "records": [ { "...": "기존", "base_odometer_km": null, "from_plan_id": null } ],
    "plans":   [ { "...": "예약 필드", "car_nickname": "아반떼", "deleted_at": "...", "purge_at": "..." } ]
  }
}
```

- `cars[].plans`: 휴지통 아님 + **미완료**만, `date` 오름차순 → `created_at` 오름차순.
- `trash.plans`: 개별로 휴지통에 간 예약 중 차량이 활성인 것, `deleted_at` 내림차순. 기한 지난 항목 제외(기존 규칙). 완료된 예약은 휴지통에 들어갈 수 없으므로 여기 없음.
- `trash.cars[].plan_count`: 그 차량의 휴지통 아닌 미완료 예약 수.

#### 10-8-2. 쓰기 엔드포인트

| 메서드·경로 | 본문 | 성공 응답 | 실패 reason |
|---|---|---|---|
| `POST /api/cars/<car_id>/plans` | 10-2-2 필드 | `{"plan":{…공개 예약…}}` | `invalid_field`, `not_found`, `car_deleted`, `too_many` + 공통 |
| `PUT /api/car_plans/<plan_id>` | 보낸 키만(부분 수정, 4-3 과 같은 규칙) | `{"plan":{…}}` | `invalid_field`, `not_found`, `deleted`, `car_deleted`, `completed` |
| `DELETE /api/car_plans/<plan_id>` | 없음 | `{"plan_id":"…","deleted_at":"…","purge_at":"…"}` | `not_found`, `already_deleted`, `car_deleted`, `completed` |
| `POST /api/car_plans/<plan_id>/restore` | 없음 | `{"plan":{…}}` | `not_found`, `not_deleted`, `car_deleted` |
| `POST /api/car_plans/<plan_id>/complete` | 기록 본문(10-4-1) | `{"record","plan","car","odometer_updated"}` | `invalid_field`(기록 필드명), `not_found`, `deleted`, `completed`, `car_deleted`, `too_many` |
| `POST /api/car_plans/<plan_id>/reopen` | 없음 | `{"plan":{…},"trashed_record_id":"…"\|null}` | `not_found`, `not_completed`, `deleted`, `car_deleted` |

공통 실패(모든 행): `401 unauthorized`, `400 invalid_body`, `413 too_large`(본문 받는 POST/PUT), `500 save_failed`, `503 store_corrupt`. 모든 성공 응답에 `"status":"success"`. 화면은 쓰기 후 `GET /api/cars` 를 다시 부릅니다(기존 권장과 같음 — 완료 처리는 기록 대체 규칙에도 영향).

`restore`·`DELETE`·`reopen` 은 본문을 읽지 않습니다(4-4 하단과 같은 근거: 되돌릴 수 있는 동작 + `SameSite=Lax`).

### 10-9. 이번에 하지 않는 것

- 예약 **시각**(시:분) 필드 — 메모에 적음. 시각 단위 알림이 필요해지면 그때 `time` 선택 필드 추가.
- 반복 예약(매년 보험 등) — 정비 주기는 기존 "다음 예정 간격"이 담당.
- 기록 카드에서의 완료 취소 버튼, 완료된 예약 목록 — 되돌리기는 토스트만.
- 예약 → 기록 일괄 완료, 캘린더 보기, 외부 캘린더 연동.
- 기존 기록 예정 알림에 전날/당일 단계 추가 — 기존 동작 유지(회귀 방지). 원하면 별도 과제.

### 10-10. 테스트 시나리오 (기존 7장 하네스 그대로: 네트워크 차단, 임시 `data/`, 고정 시각)

**`test_car_manager.py` 추가**

| ID | 시나리오 |
|---|---|
| T-P1 | **하위 호환**: `plans` 키 없는 운영 형태 파일(기록에 `base_odometer_km`/`from_plan_id` 없음) → 정상 로드, `list_for_api` 가 `plans: []`, 기존 예정 값이 변경 전과 동일. 읽기만으로 파일 바이트 불변. 쓰기 1회 후 기존 차량·기록 필드 값 그대로 + `plans: []` 추가 |
| T-P2 | `plans` 가 리스트 아님 / 항목에 `id` 없음 → `CarStoreCorrupt`, 원본 바이트 그대로 |
| T-P3 | 예약 검증: 날짜 빈칸 `required`, 오늘−2일 `past_date`, 오늘−1일 OK, 3년+1일 `too_far`, 정확히 3년 OK, 2026-02-30 `invalid_date`, 종류 없음/hidden, `target_odometer_km` `true`/`"1"`/`-1`, 메모 1001자 |
| T-P4 | 수정: 날짜가 이미 지난 예약에 같은 `date` + 메모 변경 → 성공. 다른 과거 날짜 → `past_date` |
| T-P5 | **격리**: 같은 차·같은 supersede 카테고리(엔진오일)에 미래 예약 추가 → 기존 기록 예정이 `superseded` 되지 않음, 차량 주행거리 불변(`target_odometer_km` 가 커도), 기록 목록·기록 개수 상한에 안 섞임 |
| T-P6 | 예약 상태 경계: remaining_days 8/7/2/1/0/−1 → ok/upcoming/upcoming/d1/today/overdue, 목표 km 501/500/1/0 → ok/upcoming/upcoming/overdue, 날짜 여유 + km 도달 → overdue |
| T-P7 | 휴지통: 삭제/복원, `already_deleted`, `not_deleted`, 휴지통 예약 수정 `deleted`, 차량 휴지통이면 숨김·개별 복원 `car_deleted`·차량 복원 시 그대로 |
| T-P8 | 영구삭제: 예약 30일 경과 삭제, 차량 영구삭제 시 그 예약 전부 삭제, 고아 예약 삭제, 완료 예약 `completed_at`+30일 삭제(29일 23시간은 유지). `purge_expired` 반환값은 여전히 2-튜플 |
| T-P9 | 완료: 기본값 채움(날짜=오늘, 종류·장소·메모=예약), `from_plan_id` 설정, 예약 `completed_at`/`completed_record_id`, 활성 목록에서 사라짐. 완료 기록이 엔진오일이면 옛 기록 예정을 **대체함**, `odometer_km` 이 크면 차량 주행거리 갱신. 미래 날짜 → `future_date`(예약 변화 없음). 다시 완료 → `completed`, 완료 예약 수정/삭제 → `completed` |
| T-P10 | 완료 취소: 생성 기록이 휴지통으로, 예약 다시 활성, 차량 주행거리 내려가지 않음. 생성 기록을 먼저 지운 뒤 reopen → `trashed_record_id: null` 로 성공. 미완료 reopen → `not_completed` |
| T-B1 | 기준값: 차량 48,200 · 기록 주행거리 빈칸 · 간격 10,000 → `base_odometer_km` 48,200, `due_km` 58,200, `due_km_basis` `car` |
| T-B2 | 기준값 유지: 그 뒤 차량 주행거리 49,000 으로 갱신 → 기록 메모만 수정(폼 전체 재전송 형태) → `base_odometer_km` 여전히 48,200 |
| T-B3 | 기록에 `odometer_km` 을 넣으면 `base_odometer_km` → `null`, `due_km_basis` `record`. 간격 지우면 `null` |
| T-B4 | 차량·기록 주행거리 둘 다 없음 → `requires_odometer`, 저장 안 됨 |
| T-B5 | 클라이언트가 `base_odometer_km`/`from_plan_id` 를 보내도 무시 |
| T-B6 | 대체 순서 불변: 같은 날 두 기록(하나는 기록 주행거리 있음, 하나는 base 만) → `_order_key` 결과가 변경 전과 같음 |
| (수정) T-C4 | 기존 "`next_interval_km` 인데 odometer 없음 → `requires_odometer`" 는 **차량 주행거리가 없는 차**로 바꿔야 함(지금 테스트는 `odo=1000` 차량이라 새 규칙에서는 성공함 — 의도된 사양 변경) |

**`scripts/test_car_api.py` 추가**

| ID | 시나리오 |
|---|---|
| T-PA1 | 미로그인으로 예약 6개 라우트 전부 401, `X-Butler-Token` 만 있으면 401 |
| T-PA2 | 예약 CRUD·complete·reopen 왕복, 응답 키 집합이 10-8 과 일치, 잘못된 id 형식 404, form Content-Type 400, 16KB 초과 413 |
| T-PA3 | `GET /api/cars` 에 `plan_date_max`, `settings.plan_max_months`, `cars[].plans`, `trash.plans`, `trash.cars[].plan_count` 존재 |
| T-PN1 | `select_alerts` 단계: 예약 upcoming → 보냄, 같은 날 재실행 → 안 보냄, d1 → 보냄, today → 보냄, overdue → 보냄, overdue 7일 후 재알림. **기존 T-N1 시나리오 전부 그대로 통과**(레벨 확장 회귀 확인) |
| T-PN2 | 예약 날짜 변경 → 새 키(`plan:` 접두사) → 다시 upcoming 부터. 완료/삭제 → 키 정리. 기존 `record_id|…` 키가 들어 있는 상태 파일을 그대로 읽어 기존 예정이 다시 울리지 않음 |
| T-PN3 | `_cycle`: 예약 + 기록 예정이 한 임베드에 섞여 레벨순 정렬, 예약 필드 제목 `📅 [예약 …]`, 장소·메모·차량번호 미포함, `allowed_mentions` none |
| T-Z | 마지막: 네트워크 호출 0건, 운영 `data/` 해시 전후 동일(기존) |

**회귀**: 기존 `test_car_manager.py`(T-C4 한 줄 수정 외 전부), `scripts/test_car_api.py`, `scripts/test_auth_boundary.py` 통과.

### 10-11. 작업 분할 (서로 기다리지 않게)

계약(10-2 스키마, 10-3-4 상태값, 10-8 API JSON·reason)이 이 문서로 확정됐으므로 두 작업은 **동시에 시작**합니다. 계약을 바꿔야 하면 먼저 오케스트레이터에 알립니다.

**junior-dev (백엔드) — 순서대로, 단계마다 테스트**

1. `core/car_manager.py` 하위 호환 로드(`plans` setdefault, 손상 판정 확장) + T-P1·P2 — **가장 먼저**(운영 파일 보호)
2. 기준값(10-5): `validate_record` 의 `requires_odometer` 제거 → `_apply_base_odometer` 를 `op` 안으로, `compute_schedule` 기준값·`due_km_basis`, 공개 객체에 새 필드 + T-B1~B6, T-C4 수정
3. 예약 CRUD·휴지통·`_purge` 확장·`judge_plan_status`·`list_for_api` 추가분 + T-P3~P8
4. `_insert_record` 추출 → `complete_plan`·`reopen_plan` + T-P9·P10
5. `api/car_api.py` 라우트 6개 + T-PA1~PA3
6. `collect_active_plans`, `car_alerts.py` 레벨 확장·`_field_for` 분기·`_cycle` 합치기 + T-PN1~PN3
7. 문서: `docs/OPERATING_GUIDE.md` 의 "내 차" 부분에 예약·완료 취소(30일)·알림 단계 한 단락, ADR-0014 상태를 Accepted 로 + 관련 커밋 기입
8. 회귀 테스트 전체

**ui-dev (화면) — 1~4 는 백엔드와 동시에 (10-8-1 예시를 더미 데이터로)**

1. "다가오는 일정" 섹션 + 일정 카드·D-day 배지(10-7-1, 10-7-2), 기존 섹션 제목 "정비 주기 예정"
2. `[+ 기록] [+ 예약]` 버튼, 예약 모달 `pf-*`(10-7-3), `past_date`/`too_far` 문구
3. 기록 모달 `completing` 모드 + 되돌리기 토스트(10-7-4)
4. 기록 폼 주행거리 검사 완화·기준 안내(10-7-5), 휴지통 `trash.plans`, 차량 삭제 문구(10-7-6)
5. 백엔드 5단계 후 실제 API 연결, 더미 제거

**senior-dev 리뷰 포인트 (구현 후)**

- 예약이 `_superseded_ids`·`_raise_odometer`·`records` 목록·`MAX_RECORDS` 어디에도 들어가지 않는지(T-P5)
- `_apply_base_odometer` 가 "이미 있으면 유지"를 지키는지(T-B2), 락 안에서 차량 값을 읽는지
- `complete_plan` 이 `add_record` 와 같은 `_insert_record` 를 쓰는지
- `_LEVEL` 확장 후 기존 T-N1 전부 통과, 기존 키 형식 불변
- `car.html` 신규 부분에 `innerHTML`/속성 문자열 데이터 삽입 없음

**배포(사용자 수행, 이번 단계 아님)**: 데이터 파일·sync 제외 목록 변경 없음 → 기존 8-4 절차 그대로(`sync_s9.py` → `pm2 restart butler`). 배포 직후 운영 `cars.json` 은 첫 쓰기 전까지 바이트 그대로입니다.

---

## 변경 이력

- **QA 반영 (t05)**
  - 시각 기준 통일: 알림 09~21시 창, "오늘" 판정, 30일 만료, `today`/`future_date` 판정이 모두 `car_manager.now_kst()` 한 곳을 쓴다(서버 TZ 무관 한국 시각, `Asia/Seoul`; tzdata 가 없으면 고정 UTC+9). S9(Termux)가 UTC 여도 같은 결과.
  - 차량 PUT 에서 주행거리를 명시해 보내면 값이 같아도 `odometer_updated_at` 을 오늘로 갱신(stale 해제). 기록으로 인한 자동 갱신은 기존대로 "올리기만".
  - 그 외: id 검증 `fullmatch`, 저장 시 `flush`+`fsync`, 버튼 문구 "완료/해제" -> "예정 끝내기".
- **2차 확장 설계 (t06, 2026-12-01)** — 10장 신설(예약·완료 처리·주행거리 기준값·예약 알림), ADR-0014. 기존 절 변경 표시: 2-1(파일 형태 메모), 2-3(`next_interval_km` 규칙, 새 필드 2개), 3-2(`due_km`), 3-4(`detail` 2개 추가), 4-0(reason 2개 추가), 4-4(`requires_odometer` 조건), 4-5(라우트 6개), 6-3(화면 검사 조건).
- **새 세션용 빠른 안내 추가 (2026-12-07)** — 문서 맨 앞에 현재 상태·파일 지도·테스트·배포 주의 요약. 상태 표기를 '운영 중'으로 갱신.
