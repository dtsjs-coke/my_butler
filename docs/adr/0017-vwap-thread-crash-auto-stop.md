# ADR-0017: VWAP 루프 스레드가 비정상 종료되면 자동정지로 처리한다 — RUNNING으로 보이는 좀비를 남기지 않는다

- **날짜**: 2026-12-23 (코드 초안 2026-12-07)
- **상태**: Accepted (2026-12-23 사용자 지시로 마무리)
- **대상**: `my_butler` VWAP 자동매매 REAL·VIRTUAL_1~3 봇의 루프 스레드. 섀도우(VIRTUAL_SHADOW)는 자체 스레드가 없어 대상이 아니다.
- **선행 문서**: [ADR-0016](0016-vwap-auto-stop-persist.md)(자동정지 영속화). 이 문서는 0016 전수 조사 표의 9행과 "남은 위험" 첫 항목을 해결한다.
- **관련 파일**
  - `core/vwap/bot.py`: `THREAD_CRASH_REASON`, `_run_loop` 바깥 `try`, `_on_thread_crash`, `_mark_thread_dead_locked`, `_emit_thread_dead`, `_restore_overwritten_crash_record_locked`, `get_status`
  - `api/templates/vwap_dashboard.html`: 사유 코드 `THREAD_CRASH` 표시 한 줄
  - `scripts/test_vwap_thread_crash.py`: 신규
- **관련 커밋**: `59444aa`

---

## 배경 / 문제

`_run_loop`는 주기(`_loop_step`)에서 난 `Exception`만 잡고 다음 주기에 재시도했다. 그 밖에서 예외가 나면 스레드가 끝나는데 `running`은 True로 남았다. 예외가 날 수 있는 곳은 REAL 추적 주문 복원(`_load_tracked`), `finally`의 `_log_trade_file_warnings`, 대기 루프 등이다. 실제로 재현되는 예는 `data/vwap_tracked_orders_real.json`의 `last_qty`에 숫자가 아닌 값이 있어 `float()`가 실패하는 경우다.

그 결과는 세 가지였다.

1. 매매도 손절도 하지 않는데 대시보드와 상태 API에는 RUNNING으로 보인다. 보유 주식이 있으면 사용자는 손절이 지켜 준다고 오해한다.
2. START를 다시 눌러도 "이미 실행 중"으로 거부된다. STOP을 먼저 눌러야 한다.
3. `<mode>_is_running=true`가 파일에 남아, 서버를 재시작하면 원인 확인 없이 다시 켜진다.

## 결정

### D1. 루프 밖 예외 = 자동정지
- `_run_loop` 본체를 바깥 `try/except BaseException`으로 감싼다. 주기 예외를 다음 주기에 재시도하는 안쪽 동작은 그대로다.
- 예외가 나면 죽어 가는 스레드가 `_on_thread_crash`를 부른다. ADR-0016 규칙대로 `_persist_auto_stop("THREAD_CRASH", …)` → `running=False` → 정지 사유 설정 순서로 처리하고, 락을 푼 뒤 `BOT_STOP`(level error, 사유 `THREAD_CRASH`) 이벤트를 보낸다. REAL은 기본 설정에서 Discord 알림이 간다.
- **청산이나 주문 취소는 하지 않는다.** 상태를 믿을 수 없는 시점에 시장가 주문을 내는 것이 더 위험하고, 매매 판단은 이 결정의 범위가 아니다.
- 자동 재기동도 하지 않는다. 다시 켜는 것은 ADR-0016과 같이 사용자가 결정한다.

### D2. 현재 세대일 때만 처리한다
- `self._lock` 안에서 `_is_current_generation(gen)`을 확인한다. 이미 STOP했거나 STOP 후 다시 START해 세대가 바뀌었으면 로그만 남긴다. 이전 세대의 늦은 예외가 새 세대의 상태를 덮어쓰지 않는다.

### D3. 상태 조회(`get_status`)를 보조 안전장치로 쓴다
- `running`이 True인데 `self.thread`가 살아 있지 않으면 같은 처리를 한다. D1의 처리까지 실패한 경우와, `start()` 안에서 스레드 생성 자체가 실패한 경우(`can't start new thread`)를 잡는다.
- `start()`가 같은 락 안에서 스레드를 만들고 시작하므로, 막 시작하는 스레드를 죽은 것으로 오인하지 않는다. `thread`가 None이면(섀도우, 테스트의 직접 호출) 대상이 아니다.

### D4. START API의 늦은 저장이 기록을 덮어쓰면 한 번 되살린다
- 2026-12-23 검토에서 찾은 경쟁 조건이다. `api_control`은 `start()`가 끝난 **뒤에** `set_run_state(mode, True, auto_stop=None)`을 저장한다. 스레드가 시작하자마자 죽으면(위의 `last_qty` 손상이 바로 이 경우다) 자동정지 기록이 먼저 저장되고, 곧이어 "가동 중, 기록 없음"으로 덮일 수 있다. 그러면 재시작할 때 봇이 다시 켜진다. 테스트로 재현했다.
- 봇은 스레드 사망 문구를 메모리(`_crash_stop_text`)에 들고 있다가, 정지 상태의 `get_status`에서 파일이 "가동 중 + 기록 없음"이면 **한 번만** 다시 기록한다. `start()`는 이 문구를 지우므로 사용자의 재가동을 방해하지 않는다. 대시보드는 START 직후 상태를 바로 조회하고 이후 2초마다 조회하므로, 화면이 열려 있으면 곧 복원된다.

## 검토 결과 (2026-12-23)

| 항목 | 판단 |
|---|---|
| 락 순서·교착 | 문제없음. 순서는 `_step_lock` → `self._lock` → `_config_write_lock` 한 방향이다. 예외 처리는 `_step_lock`을 푼 뒤 실행되고, 설정 락을 잡은 채 봇 락을 기다리는 경로는 없다. `_persist_auto_stop`과 `_emit`은 `self._lock`을 다시 잡지 않는다. |
| 세대 오탐 | 문제없음(D2). 테스트 3·4번. |
| `get_status`가 락 안에서 파일 쓰기 | 허용. 사망을 처음 발견했을 때와 기록이 덮였을 때 각각 한 번뿐이다. 정지 상태의 `get_status`는 원래 락 안에서 설정·거래기록 파일을 읽는다. |
| 이벤트 중복 | 문제없음. 락 안에서 `running`을 True→False로 바꾼 쪽만 보낸다. D4의 복원은 이벤트를 보내지 않는다(저장에 실패할 때만 CRITICAL 1회). |
| start/stop 경쟁 | 봇 내부는 문제없음. API의 늦은 저장은 결함으로 확인해 D4로 보완했다. |
| `shadow.py` | 같은 문제 없음. 자체 스레드가 없고, 훅의 `Exception`은 내부에서 처리된다. REAL이 멈추면 섀도우도 함께 쉰다. |

## 근거
- 돈이 걸린 화면에서 "가동 중"은 손절이 작동한다는 뜻으로 읽힌다. 죽은 봇은 정지로 보여야 한다.
- 이미 검증된 ADR-0016의 저장·복구 거부·사유 표시를 그대로 쓰므로 새 저장소나 감시 스레드가 필요 없다.

## 결과
- `scripts/test_vwap_thread_crash.py` 36/36 통과(기존 29 + D4 6 + 스레드 생성 실패 1). D4를 넣기 전에는 34/36으로 결함이 재현됐다.
- 회귀(2026-12-23 23:07~23:10 실행): auto_stop_persist 30, logging 29, notify_channel 13, notify_retry 28, reliability 69, session 57, stage3 39, stage3_hooks 53, stage3_plugin 44, stage3_replay 120, stage3_shadow 118, untrusted_candles 69, auth_boundary 255, login_priority_and_mode 25. 모두 통과.
- `test_vwap_transparency.py`는 **66/69**였다. 이번 변경과 무관한 기존 테스트의 시각 의존이다. 테스트는 세션 날짜를 22:30 고정으로 계산하지만 봇은 미국 표준시 기간에 23:30을 쓰므로, 겨울철 22:30~23:30에 실행하면 일 손실한도 항목 3건이 실패한다. 수정 전 커밋(`74837ac`)의 코드도 같은 시각에 같은 3건이 실패했고, 날짜 계산만 봇과 맞춰 실행하면 현재 코드로 69/69다. 테스트 파일은 고치지 않았다.
- `test_vwap_bot.py`, `test_vwap_playground.py`, `test_vwap_virtual_lab.py`는 실제 API를 부를 수 있어 실행하지 않았다.
- 설정 파일 형식은 바뀌지 않으므로 마이그레이션은 없다.

## 남은 위험 / 범위 밖
- **정지한 동안 손절 보호가 없다.** 보유 주식과 토스에 접수된 미체결 주문은 그대로 남고, 미체결 주문은 체결될 수도 있다. 예전 좀비 상태도 같았지만 이제는 화면과 알림으로 알 수 있다. 사용자가 직접 확인해야 한다.
- D4는 상태 조회가 있어야 작동한다. 덮어쓰기가 일어난 뒤 아무도 상태를 조회하지 않은 채 서버가 재시작되면 봇이 다시 켜질 수 있다. 근본 해결은 실행 상태 저장을 `start()`의 락 안으로 옮기고 `api_control`의 사후 저장을 없애는 것이다. `api/vwap_api.py`는 이번 수정 범위 밖이라 후속 과제로 남긴다. → [ADR-0018](0018-vwap-config-guard-and-session-revocation.md) D2에서 저장을 `start()`보다 먼저 하도록 바꿔 해결했다. D4는 보조 장치로 남는다.
- 스레드가 예외 없이 멈춰 있는 경우(예: 응답 없는 네트워크 호출)는 `is_alive()`가 True라 감지하지 못한다. 대시보드의 마지막 갱신 시각으로 확인한다.
- 원인이 파일 손상이면 START해도 같은 사유로 다시 멈춘다. 파일을 자동으로 고치지는 않는다.
- 이미 자동정지된 봇에 STOP을 누르면 `stop()`이 False를 돌려주므로 기록은 지워지지 않는다. ADR-0016의 "START 또는 STOP으로 지운다"와 달리 실제로는 START로만 지워진다. 안전한 쪽이라 바꾸지 않는다.

## 기각한 대안
- **스레드 자동 재기동**: 원인이 그대로면 반복해서 죽는다. `start()`가 손실 기준 자산을 초기화하므로 손실 한도도 약해진다(ADR-0016과 같은 이유).
- **사망 시 자동 청산**: 추적 주문이나 보유 상태를 믿을 수 없는 시점의 시장가 주문은 중복 매도나 의도하지 않은 손실 확정을 부를 수 있다.
- **별도 감시(watchdog) 스레드**: 감시 대상이 하나 더 늘어난다. 예외 처리와 상태 조회로 충분하다.
- **`_load_tracked`만 손상에 견디게 수정**: 알려진 원인 하나만 막는다. 손상을 조용히 무시하면 추적하던 주문의 기준 수량을 잃은 채 매매가 계속된다.
- **`api_control`에서 `start()`보다 먼저 저장**: 패닉 청산 중에 START가 들어오면 `start()`는 거부되지만 방금 남긴 자동정지 기록은 이미 지워진다.
