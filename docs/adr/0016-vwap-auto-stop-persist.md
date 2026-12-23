# ADR-0016: VWAP 봇 자동정지는 영속한다 — 재시작해도 사용자가 다시 켜기 전까지 켜지지 않는다

- **날짜**: 2026-12-03
- **상태**: Accepted (2026-12-03 사용자 승인, 구현·QA 완료, 커밋·S9 배포)
- **대상**: `my_butler` VWAP 자동매매 REAL·VIRTUAL_1~3 봇의 실행 상태 영속화와 서버 기동 시 자동 복구(`restore_active_bots`). 섀도우(VIRTUAL_SHADOW)는 대상이 아니다.
- **선행 문서**: [ADR-0008](0008-vwap-session-boundary.md)(세션 기준 손실한도), [ADR-0009](0009-vwap-start-wait-stop-loss.md), [ADR-0010](0010-vwap-real-untrusted-candles.md)
- **관련 파일**
  - `core/vwap/config_manager.py`: `RUN_STATE_MODES`, `run_state_keys`, `ALL_RUN_STATE_KEYS`, 기본값 `<mode>_auto_stop`, `set_run_state`, `save_config(preserve_run_state=)`, `_read_config_file`
  - `core/vwap/bot.py`: `_persist_auto_stop`, `auto_stop_note`, `restore_stop_note`, 손실한도 패닉 분기에서 청산 전 호출
  - `core/vwap/shadow.py`: `ShadowBot._persist_auto_stop` 무동작 재정의
  - `api/vwap_api.py`: `restore_active_bots`, `api_control`(START/STOP), `api_config` POST 저장
  - `scripts/test_vwap_auto_stop_persist.py`: 신규
- **관련 커밋**: `82a7610`
- **번호 메모**: 0012는 VWAP 4단계(전략 재연구) 예약, 0015는 카드 관리가 사용 중이라 0016을 쓴다.

---

## 배경 / 문제

2026-11-20 21:37 S9 운영에서 REAL 봇이 당일 손실 한도를 넘어 패닉 청산 후 스스로 정지했다(로그: "Panic Sell & Stop" → "청산 처리 결과: filled" → "루프 스레드가 완전히 종료(세대 1)"). 그런데 `data/vwap_config.json`의 `real_is_running`은 **true로 남아 있었다.** `restore_active_bots()`는 블루프린트를 로드할 때 이 값이 true면 `real_bot.start()`를 호출한다. 그래서 다음 `pm2 restart butler` 때 **손실 한도로 멈췄던 실매매가 사용자 의사와 무관하게 다시 켜질 뻔했다.** 오케스트레이터가 배포 전에 발견해 수동으로 false로 내렸다.

이 재개는 단순히 "다시 켜진다"에서 끝나지 않는다. `start()`는 `daily_baseline_asset`를 0으로 초기화하고, 첫 주기에 **현재 자산이 새 기준 자산**이 된다. 즉 재시작은 손실률을 0%로 되돌려 **같은 세션 안에서도 손실 한도를 사실상 초기화한다.** 자동 복구를 허용하면 손실 한도라는 최후의 안전장치가 재시작 한 번으로 무력화된다.

### 근본 원인

플래그를 쓰는 곳이 `api_control`(사용자 START → true, 사용자 STOP → false) 두 곳뿐이었다. 봇 스레드가 스스로 정지하는 경로는 메모리의 `self.running`만 False로 바꾸고 파일은 건드리지 않았다.

부수 원인(경쟁 조건): `api_control`과 `api_config` POST는 모두 `load_config()` 결과 **전체**를 수정해 `save_config()`로 통째로 저장한다. 봇 스레드가 자동정지 상태를 기록하더라도, 그 직전에 설정을 읽어 둔 요청이 뒤이어 저장하면 오래된 `is_running=true`로 되돌릴 수 있다(lost update). `_write_json_atomic`의 락은 쓰기 한 번만 보호하고, 읽기-수정-쓰기 전체를 보호하지 않는다.

### 봇이 멈추거나 멈춘 것처럼 보이는 경로 전수 조사 (수정 전 → 수정 후)

`self.running = False`를 쓰는 곳은 `__init__`, `stop()`, 손실한도 패닉 분기 세 곳뿐이다(`core/vwap/bot.py`). 섀도우는 `shadow.py`에서 `bot.running`을 직접 다룬다.

| # | 경로 | 대상 | 메모리 `running` | 영속 `<mode>_is_running` (수정 전) | 수정 후 | 재시작 시 |
|---|---|---|---|---|---|---|
| 1 | 당일 손실한도 패닉(청산 성공) | REAL, VIRTUAL_1~3 | False | **true 그대로 (버그)** | false + `_auto_stop` 기록, **청산 주문 전에** 저장 | 켜지지 않음, 사유 표시 |
| 2 | 당일 손실한도 패닉(청산 3회 실패, CRITICAL) | REAL | False | **true 그대로 (버그)** | 1과 같음 | 켜지지 않음 |
| 3 | 사용자 STOP(`/api/control`) | 전체 | False | false | false + 기록 삭제(두 키만 원자 저장) | 켜지지 않음 |
| 4 | 사용자 START | 전체 | True | true | true + 기록 삭제 | 자동 복구 |
| 5 | 주기 예외(LOOP_ERROR), 시세·잔고 조회 실패(DATA_UNAVAILABLE), 신뢰 불가 캔들(ADR-0010) | 전체/REAL | True 유지(다음 주기 재시도) | true | 변경 없음 | 자동 복구 (정지가 아니므로 의도된 동작) |
| 6 | 거래 시작 시각 대기(ADR-0009), 세션 경계(ADR-0008) | 전체 | True 유지(대기) | true | 변경 없음 | 자동 복구 (의도) |
| 7 | 프로세스 종료(pm2 restart, 크래시, 재부팅) | 전체 | (프로세스 소멸) | 마지막 값 | 변경 없음 | 사용자가 켜 둔 봇은 자동 복구 (의도) |
| 8 | 섀도우 자체 손실한도 정지 | VIRTUAL_SHADOW | False(러너가 세션 단위 휴지) | 파일에 키 없음 | 파일에 쓰지 않음(재정의로 무동작) | 해당 없음(REAL 훅 전용) |
| 9 | 루프 스레드가 루프 밖 예외로 죽음(예: `_load_tracked`가 손상된 `last_qty` 값으로 `float()` 실패) | REAL | **True로 남음(좀비)** | true | 변경 없음 | 다시 시작 → 같은 원인이면 다시 죽음. 매매는 하지 않음. **남은 위험**(아래) |

## 결정

### D1. 자동정지 = 사용자가 다시 켜기 전까지 재시작해도 켜지지 않는다 (대안 (a)+(b) 둘 다)
- **(a) 쓰기**: 봇이 스스로 정지를 결정하면 `_persist_auto_stop(reason_code, text)`가 `VwapConfigManager.set_run_state(mode, False, auto_stop={"reason_code","text","at"})`를 호출한다. 패닉 분기에서는 **PANIC 이벤트 직후, 청산 주문 전에** 저장한다. 청산 도중 프로세스가 죽어도 재시작 때 다시 켜지지 않는다.
- **(b) 복구 거부**: `restore_active_bots()`는 `<mode>_auto_stop` 기록이 있으면 `is_running`이 true여도 켜지 않는다. 정상이라면 (a)가 두 값을 한 번의 원자적 쓰기로 함께 바꾸므로 어긋날 일이 없다. (b)는 수동 편집, 예전 코드 경로, 아직 모르는 lost update처럼 **두 값이 어긋난 경우의 안전장치**다.
- 자동정지 기록은 사용자가 대시보드에서 **START 또는 STOP을 누를 때만** 지운다. 이 조작은 "사유를 확인했다"는 뜻으로 본다.

### D2. 실행 상태는 전용 함수로만, 두 키만 원자적으로 쓴다
- `set_run_state(mode, running, auto_stop)`는 `_config_write_lock`(기존 RLock) 안에서 **파일 원본 JSON**을 읽고 `<mode>_is_running`과 `<mode>_auto_stop` 두 키만 바꿔 `_write_json_atomic`으로 쓴다. 이는 `update_admin_password_hash`(ADR-0011 D10)와 같은 방식이다. `load_config()` 결과를 통째로 저장하지 않으므로 `.env` 값이 파일에 섞이지 않고, 다른 봇의 상태나 설정도 건드리지 않는다.
- 파일이 없으면 기존 `api_control`과 같이 기본값으로 새로 만든다. 파일이 손상됐으면 **아무것도 쓰지 않고 False**를 반환한다(예전 경로는 기본값으로 덮어써 설정을 잃을 수 있었다). 손상 파일은 `load_config`가 기본값(`is_running=false`)으로 읽으므로 재시작해도 켜지지 않는다.
- 허용 모드는 `REAL`, `VIRTUAL_1~3`뿐이다. 섀도우, 레거시 `VIRTUAL`, 그 밖의 값은 거부한다.
- `api_control`의 START/STOP도 이 함수로 바꾼다.
- `api_config` POST(설정 저장)는 `save_config(..., preserve_run_state=True)`로 저장한다. 같은 락 안에서 파일의 실행 상태 키를 다시 읽어 덮어쓰므로, 오래된 사본이 자동정지를 되돌리지 않는다. 설정 저장은 원래 실행 상태를 바꾸는 기능이 아니다(허용 키 목록에도 없다).
- 경쟁 검토: 봇 스레드의 쓰기는 `_step_lock`을 잡은 상태에서 짧은 파일 I/O 한 번이다. Flask 쪽 쓰기와는 `_config_write_lock`으로 직렬화된다. 락 순서는 항상 `_step_lock` → `_config_write_lock` 한 방향이고, 설정 락을 잡은 쪽이 `_step_lock`을 기다리는 경로가 없으므로 교착은 없다.

### D3. 저장 실패해도 정지는 진행하고 사람을 부른다
- `set_run_state`가 실패하면 봇은 그대로 정지한다. 로그에 CRITICAL을 남기고, `CRITICAL` 이벤트(reason = 정지 사유 코드)를 보낸다. REAL은 Discord가 기본 ON이다. 문구는 "재시작 시 자동 재개될 수 있음, 대시보드 확인 필요"다.

### D4. 재시작 후에도 "왜 꺼져 있는지" 보이게 (과설계 없이)
- 정지 순간에는 기존처럼 PANIC·BOT_STOP 이벤트, REAL Discord 알림, 대시보드 정지 사유(`_stop_note`)가 그대로 나간다.
- 재시작 후 `restore_active_bots()`는 기록이 있는 봇에 `restore_stop_note()`로 `자동 정지됨(시각): 사유 — 사유를 확인한 뒤 START 를 눌러야 다시 가동됩니다.`를 설정한다. 대시보드의 기존 `reason_text` 표시를 그대로 쓰므로 화면 코드는 바꾸지 않는다. 재시작 시점에 Discord 알림은 새로 보내지 않는다(정지 당시 이미 보냈다).

### 자동 복구돼야 하는 정지와의 구분 기준
- **봇이 판단해 스스로 `running=False`로 만든 정지**는 영속한다(현재는 손실한도 패닉 1곳). 이런 정지는 사람이 확인해야 할 사건이다.
- **주기 단위 보류·대기·재시도**(표 5·6)는 정지가 아니다. 메모리의 `running`이 True로 남고 파일도 바꾸지 않는다. 프로세스 재시작으로 잠깐 꺼진 경우(표 7)도 사용자 의사(켜 둠)를 존중해 자동 복구한다.
- 앞으로 자동정지 경로를 추가하면 `self.running = False` 직전에 반드시 `_persist_auto_stop(code, text)`를 호출한다.

## 근거
- 실매매 안전이 우선이다. 손실 한도 정지 뒤 재개 여부는 사람이 결정해야 하며, 재시작은 기준 자산도 초기화하므로 자동 재개는 손실 한도를 우회한다.
- (a)만으로도 정상 경로는 막히지만, 원인이 "두 저장소(메모리·파일)가 어긋남"이었으므로 복구 쪽에도 독립된 확인 (b)를 둔다. 비용은 조건 한 줄이다.
- 두 키만 바꾸는 원자 쓰기는 이미 검증된 패턴(ADR-0011 D10)이다. 새 파일이나 새 저장소를 만들지 않는다.

## 결과
- 신규 테스트 `scripts/test_vwap_auto_stop_persist.py` 30/30 통과(네트워크 소켓 차단, 임시 DATA_DIR, 운영 data/ 해시 동일). 영속화를 런타임에서 끈 상태로 같은 테스트를 돌리면 22/30이다. "패닉 후 restore → REAL 재가동"이 FAIL로 나와 버그가 재현된다.
- 회귀: auth_boundary 255, login_priority_and_mode 25, vwap_reliability 69, transparency 69, untrusted_candles 69, session 57, logging 29, notify_channel 13, notify_retry 28, stage3 39, stage3_hooks 53, stage3_plugin 44, stage3_replay 120, stage3_shadow 118. 모두 통과.
- 운영 파일 호환: 기존 `vwap_config.json`에는 `_auto_stop` 키가 없다. 기본값 None으로 읽히므로 마이그레이션은 없다. 첫 START/STOP 또는 자동정지 때 키가 생긴다.
- 동작 변화: 이제 `/api/config` GET 응답에 `<mode>_auto_stop`이 함께 나간다(사유 문자열·시각뿐이며 민감정보는 없다).

## 남은 위험 / 범위 밖
- 표 9(루프 밖 예외로 스레드가 죽는 좀비 상태)는 이번 범위가 아니다. 매매는 하지 않지만 화면에는 RUNNING으로 보인다. 별도 과제로 남긴다.
- 운영 파일에 이미 `real_is_running=true`가 남은 "수정 전 자동정지"는 기록(`_auto_stop`)이 없으므로 (b)로 막을 수 없다. 2026-11-20 건은 오케스트레이터가 수동으로 false로 내렸다. 배포 전에 S9 `data/vwap_config.json`의 `*_is_running`이 의도한 값인지 확인해야 한다.
- 로컬(Windows)에서 `api.vwap_api`를 import하면 지금처럼 `restore_active_bots()`가 실행된다(Obsidian 가이드 10장의 기존 주의 사항과 같다).

## 기각한 대안
- **(a)만**: 정상 경로는 충분하지만, 파일과 메모리가 어긋나는 다른 원인(수동 편집, lost update)에 방어선이 없다.
- **(b)만(마지막 정지 사유만 저장, 플래그는 그대로)**: `is_running`이 실제와 다르게 남는다. 대시보드·문서·다른 코드가 플래그를 "켜져 있음"으로 오해할 수 있고, 사유 기록이 lost update로 사라지면 복구를 그대로 허용한다.
- **자동정지 시 `api_control`처럼 `load_config()` 전체를 저장**: `.env` 비밀값이 파일에 섞이고, 손상 파일이면 기본값으로 덮어쓴다. 다른 봇 상태의 lost update도 그대로 남는다.
- **`restore_active_bots`에서 REAL 자동 복구를 아예 없앤다**: 프로세스 재시작(pm2, 재부팅)마다 사용자가 직접 켜야 한다. 24시간 운영 의도와 맞지 않는다. 자동정지만 구분하면 충분하다.
- **재시작 시 Discord로 "자동정지 상태라 복구 안 함" 알림**: 정지 시점에 이미 알렸고, 재시작이 잦으면 알림이 반복된다. 화면 사유 표시로 충분하다(과설계 회피).

> **후속(2026-12-23)**: 위 전수 조사 표 9행(루프 스레드 사망 좀비)의 남은 위험은 [ADR-0017](0017-vwap-thread-crash-auto-stop.md)이 해결한다.
