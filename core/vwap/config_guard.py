"""VWAP 매매 설정의 허용 범위 — 저장(API)·시작·봇 루프가 함께 쓰는 단 하나의 기준 (ADR-0018).

- check_value(key, value)      : 값 하나를 검사하고 저장할 형태로 바꿔 돌려줍니다. 틀리면 ConfigValueError(쉬운 한글 문구).
- find_problems(config, mode)  : 저장된 설정 중 그 봇이 쓰는 값들을 모두 검사해 문제 문구 목록을 돌려줍니다. 빈 목록 = 정상.
- fallback_config(config, mode): 되돌아갈 정상 설정이 없을 때, 틀린 값만 안전한 기본값으로 바꾼 사본(보유 주식 보호용).

키 이름은 "<모드 접두사>_<항목>" (예: real_x_percent, virtual_2_ticker) 이고, 범위는 접두사와 무관하게 항목으로만 정해집니다.
"""
import math
import re

from core.vwap.session import US_OPEN_KST_DST, infer_market

# load_config 가 설정 파일을 읽지 못해 기본값을 돌려줄 때 붙이는 표시(값 = 오류 이름). 파일에는 저장하지 않습니다.
LOAD_ERROR_KEY = "_load_error"

# 봇·리플레이·화면이 모두 지원하는 봉 주기 (bar_source.SUPPORTED_INTERVALS 와 같아야 함 — 테스트가 확인)
INTERVALS = ("1m", "5m", "15m")
MARKETS = ("US", "KR")

# 항목 -> (최소, 최대, 정수 여부, 화면 이름, 단위)
NUMBER_RULES = {
    "n_percent": (0, 20, False, "매수 이격률(N%)", "%"),
    "m_percent": (0, 20, False, "매도 이격률(M%)", "%"),
    "x_percent": (0.1, 20, False, "손절 비율(X%)", "%"),
    "k_percent": (0.1, 100, False, "투자 비중(K%)", "%"),
    "max_daily_loss_limit": (0.1, 20, False, "일 최대 손실한도", "%"),
    "initial_balance": (0, 10_000_000_000, False, "기준 자본금(원금)", ""),
    "adx_period": (2, 200, True, "ADX 기간", ""),
    "rsi_period": (2, 200, True, "RSI 기간", ""),
    "adx_threshold": (0, 100, False, "ADX 기준값", ""),
    "rsi_threshold": (0, 100, False, "RSI 기준값", ""),
    "vwap_band_sigma": (0.1, 5, False, "Dev Band 배수(시그마)", ""),
}
TEXT_LABELS = {
    "ticker": "종목 코드", "market": "시장 구분", "interval": "봉 주기",
    "reset_time": "VWAP 리셋 시각", "start_time": "거래 시작 시각",
}
GUARDED_ITEMS = (*TEXT_LABELS, *NUMBER_RULES)

# 봇이 없으면 돌 수 없는 항목. 나머지는 설정에 없으면 봇이 기본값을 쓰므로 '있을 때만' 검사합니다.
_REQUIRED = ("ticker", "market", "interval", "reset_time", "n_percent", "m_percent", "x_percent", "k_percent",
             "initial_balance")

# 긴 접두사부터 비교 (virtual_1_ 이 virtual_ 로 잘못 잘리지 않게)
_PREFIX_LABELS = (("virtual_1_", "가상 봇 1 "), ("virtual_2_", "가상 봇 2 "), ("virtual_3_", "가상 봇 3 "),
                  ("virtual_shadow_", "섀도우 "), ("virtual_", "가상 봇 "), ("real_", "실거래 "))

# 미국(AAPL, BRK.B, BF-B)·국내(005930) 종목 코드. 봉 파일 이름에도 들어가므로 경로 문자는 허용하지 않습니다.
_TICKER_RE = re.compile(r"[A-Z0-9]{1,10}(?:[.\-][A-Z0-9]{1,4})?")
_HHMM_RE = re.compile(r"([01]?[0-9]|2[0-3]):([0-5]?[0-9])")

# 손절·손실한도를 계속 지키기 위한 최소한의 값. 매수는 막힌 상태에서만 쓰입니다.
# initial_balance 0 = 실거래에서 '계좌 전체 기준'으로 손실한도를 계산(기존 의미)
_FALLBACK = {"interval": "1m", "reset_time": US_OPEN_KST_DST, "start_time": "",
             "n_percent": 1.0, "m_percent": 1.0, "x_percent": 2.0, "k_percent": 10.0,
             "max_daily_loss_limit": 5.0, "initial_balance": 0.0, "adx_period": 14, "rsi_period": 14,
             "adx_threshold": 25.0, "rsi_threshold": 30.0, "vwap_band_sigma": 2.0}


class ConfigValueError(ValueError):
    """설정 값이 허용 범위·형식을 벗어남. str(e) 는 사용자에게 그대로 보여 줄 한글 문구."""


def split_key(key: str) -> tuple:
    """설정 키 -> (화면용 봇 이름, 항목). 예) real_x_percent -> ("실거래 ", "x_percent")"""
    for prefix, label in _PREFIX_LABELS:
        if key.startswith(prefix):
            return label, key[len(prefix):]
    return "", key


def is_guarded(key: str) -> bool:
    return split_key(key)[1] in GUARDED_ITEMS


def _shown(value) -> str:
    text = str(value)
    return text if len(text) <= 30 else text[:30] + "…"


def _check_number(name: str, item: str, value):
    lo, hi, integer, _label, unit = NUMBER_RULES[item]
    allowed = f"{lo:,}~{hi:,}{unit}{' 정수' if integer else ''}"
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ConfigValueError(f"{name}: 숫자가 아닙니다. {allowed} 사이로 입력해 주세요. (입력값: {_shown(value)})") from None
    # NaN 은 어떤 비교도 거짓이므로 isfinite 로 먼저 거릅니다
    if not math.isfinite(number) or not lo <= number <= hi or (integer and not number.is_integer()):
        raise ConfigValueError(f"{name}: {allowed} 사이여야 합니다. (입력값: {_shown(value)})")
    return int(number) if integer else number


def _check_text(name: str, item: str, text: str):
    if item == "market":
        if text.upper() not in MARKETS:
            raise ConfigValueError(f"{name}: US(미국) 또는 KR(한국)만 쓸 수 있습니다. (입력값: {_shown(text)})")
        return text.upper()
    if item == "interval":
        if text not in INTERVALS:
            raise ConfigValueError(f"{name}: {', '.join(INTERVALS)} 중 하나여야 합니다. (입력값: {_shown(text)})")
        return text
    if item == "ticker":
        if not _TICKER_RE.fullmatch(text.upper()):
            raise ConfigValueError(f"{name}: AAPL, BRK.B, 005930 같은 형식이어야 합니다. (입력값: {_shown(text)})")
        return text.upper()
    m = _HHMM_RE.fullmatch(text)   # reset_time, start_time
    if not m:
        raise ConfigValueError(f"{name}: 22:30 처럼 시:분(00:00~23:59)으로 입력해 주세요. (입력값: {_shown(text)})")
    return f"{int(m.group(1)):02d}:{int(m.group(2)):02d}"


def check_value(key: str, value):
    """값 하나를 검사해 저장할 형태(float/int/정리된 문자열)로 돌려줍니다. 틀리면 ConfigValueError."""
    who, item = split_key(key)
    name = who + (NUMBER_RULES[item][3] if item in NUMBER_RULES else TEXT_LABELS[item])
    if value is None or (isinstance(value, str) and not value.strip()):
        if item == "start_time":
            return ""
        raise ConfigValueError(f"{name}: 값이 비어 있습니다.")
    if item in NUMBER_RULES:
        return _check_number(name, item, value)
    if not isinstance(value, str):
        raise ConfigValueError(f"{name}: 글자로 입력해 주세요. (입력값: {_shown(value)})")
    return _check_text(name, item, value.strip())


def safe_number(value, default=0.0) -> float:
    """화면 표시용 숫자 변환. 숫자가 아니거나 NaN·inf 면 default (응답이 깨지지 않게)."""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


def _is_unclean(item: str, value) -> bool:
    """검사는 정리한 값으로 통과해도 봇은 원본을 쓰므로, 공백·소문자가 섞인 글자 값은 문제입니다."""
    if item not in TEXT_LABELS or not isinstance(value, str):
        return False
    return value != value.strip() or (item in ("ticker", "market") and value != value.upper())


def _bad_items(config: dict, prefix: str) -> dict:
    """{항목: 문제 문구}"""
    bad = {}
    for item in GUARDED_ITEMS:
        key = f"{prefix}_{item}"
        if key not in config and item not in _REQUIRED:
            continue
        try:
            cleaned = check_value(key, config.get(key))
        except ConfigValueError as e:
            bad[item] = str(e)
            continue
        if _is_unclean(item, config.get(key)):
            who = split_key(key)[0]
            bad[item] = (f"{who}{TEXT_LABELS[item]}: 공백이나 소문자가 섞여 있습니다. "
                         f"'{cleaned}' 로 다시 저장해 주세요. (입력값: '{_shown(config.get(key))}')")
    return bad


def find_problems(config: dict, mode: str) -> list:
    """mode(REAL, VIRTUAL_1 ...) 봇이 쓰는 설정의 문제 문구 목록. 빈 목록이면 정상."""
    if config.get(LOAD_ERROR_KEY):
        return ["설정 파일(vwap_config.json)을 읽지 못했습니다. 파일 내용이 손상되지 않았는지 확인해 주세요."]
    return list(_bad_items(config, mode.lower()).values())


def fallback_config(config: dict, mode: str):
    """틀린 항목만 안전한 기본값으로 바꾼 사본. 종목을 알 수 없으면(종목 오류·파일 읽기 실패) None."""
    prefix = mode.lower()
    if config.get(LOAD_ERROR_KEY):
        return None
    bad = _bad_items(config, prefix)
    fixed = dict(config)
    for item in list(bad):   # 공백·소문자만 문제인 값은 정리해서 그대로 씀 (손절이 멈추지 않게)
        key = f"{prefix}_{item}"
        if _is_unclean(item, config.get(key)):
            try:
                fixed[key] = check_value(key, config.get(key))
                del bad[item]
            except ConfigValueError:
                pass
    if "ticker" in bad:
        return None
    for item in bad:
        fixed[f"{prefix}_{item}"] = infer_market(fixed[f"{prefix}_ticker"]) if item == "market" else _FALLBACK[item]
    return fixed
