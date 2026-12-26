"""계좌 단위 다종목 매매 엔진. 설계: docs/trading_design.md, 결정 기록: docs/adr/0020, 0021

판단(engine.decide) → 체결(fills.step_account) → 장부(ledger) 순서로 흐릅니다.
판단 쪽 파일은 표준 라이브러리와 numpy 만 씁니다(네트워크, 설정 파일, 시계를 만지지 않음).
"""
