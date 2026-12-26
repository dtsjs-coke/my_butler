"""가상 계좌 저장소 (설계 9.1·12.5장, ADR-0021). 계좌 하나 = 폴더 하나.

  account.json  설정(rev 포함)          run.json     켜짐·멈춤 표시. 설정과 파일을 나눠 서로 덮지 못하게 합니다(ADR-0016)
  ledger.jsonl  장부(정본)              state.json   장부에서 다시 만들 수 있는 보조 기록 + 실행기의 이어 하기 정보("hub")
  equity.jsonl  자산 곡선               hold.json    "그냥 보유했다면"의 기준 가격        audit.jsonl  설정 변경 기록

규칙
- 돈과 주식은 장부에 적는 데 성공한 뒤에만 메모리의 상태를 바꿉니다. 켤 때 장부와 상태가 다르면 장부를 따릅니다.
- 잠금 순서: admin_lock(개수 상한) → lock(계좌) → 장부 파일 락. 이 파일은 네트워크를 쓰지 않습니다.
- 한 프로세스에 저장소 하나(core.trading.status.get_store)를 함께 씁니다. 읽은 값은 메모리에 두고 다시 읽지 않습니다.
- 파일 이름은 ID(가상은 PAPER_ID) 전체 일치를 통과한 번호로만 만듭니다.
- 실제 계좌(live_orders.RealStore)도 이 클래스를 물려받아 같은 규칙을 씁니다. 다른 점은 클래스 맨 위의 값과 _loaded, follow 뿐입니다.
"""
from __future__ import annotations

import logging
import math
import os
import re
import secrets
import shutil
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace

from core.trading import ledger, storage
from core.trading.config_schema import FieldError, validate_config
from core.trading.ledger import LedgerError, LedgerState
from core.trading.models import AccountConfig, AccountState, money, state_from_dict, state_to_dict

logger = logging.getLogger("vwap_bot")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DEFAULT_ROOT = os.path.join(PROJECT_ROOT, "data", "trade_accounts")

PAPER_ID = re.compile(r"p_[0-9a-f]{8}")
_TRASH_NAME = re.compile(r"p_[0-9a-f]{8}-([0-9]{10})(-[0-9]+)?")
MAX_ACCOUNTS, MAX_RUNNING, MAX_ARCHIVED = 10, 5, 20
CASH_RANGE = {"US": (100, 1_000_000), "KR": (100_000, 1_000_000_000)}
MIN_MOVE = {"US": 0.01, "KR": 1}                    # 한 번에 넣거나 뺄 수 있는 가장 작은 금액
TRASH_KEEP_SEC, MAX_TRASH = 30 * 86_400, 30
LOCKED = "계좌 파일이 깨져 읽을 수 없습니다. 더 망가지지 않게 잠가 두었습니다. 백업에서 되돌리거나 이 계좌를 지울 수 있습니다."


class AccountError(Exception):
    """str(e) 는 사용자에게 보여 줄 문장(파일 이름·예외 이름은 로그에만). fields 는 틀린 칸 목록(FieldError).

    code: NOT_FOUND | INVALID | LIMIT_REACHED | RUNNING(켜져 있어 할 수 없음) | STOPPED(꺼져 있어 할 수 없음)
          | AUTO_STOPPED | REV_CONFLICT | BUSY | CORRUPT(파일이 깨짐) | SAVE_FAILED
    """

    def __init__(self, code: str, message: str, fields=()):
        super().__init__(message)
        self.code, self.fields = code, list(fields)

    def again(self) -> "AccountError":
        """같은 내용의 새 예외. 기억해 둔 예외 하나를 되풀이해 던지면 추적 기록이 계속 쌓여 메모리가 늡니다."""
        return AccountError(self.code, str(self), self.fields)


@dataclass(frozen=True)
class AccountMeta:
    id: str
    kind: str
    name: str
    market: str
    archived: bool
    created_at: int
    rev: int
    running: bool
    error: str | None = None        # 설정을 읽을 수 없을 때의 까닭


@dataclass(frozen=True)
class RunState:
    running: bool = False
    buy_paused: bool = False
    sell_now: tuple[str, ...] = ()
    stop_when_flat: bool = False
    auto_stop: dict | None = None   # {"code", "text", "at"}

    def to_dict(self) -> dict:
        return {**asdict(self), "sell_now": list(self.sell_now)}


@dataclass
class Book:
    """계좌의 돈. 계좌 락을 잡고 씁니다.

    missed: 장부에는 있는데 state 에는 아직 없는 체결의 ref. 장부에 적은 직후 꺼지면 생깁니다. 실행기가 같은 봉을 다시 계산해
    맞춰 보고(정상), 맞지 않으면 settle() 로 장부를 따릅니다.
    """
    ledger: LedgerState
    state: AccountState
    memo: dict = field(default_factory=dict)        # 실행기의 이어 하기 정보
    hold: dict | None = None                        # {"at", "symbols", "prices", "splits"}
    missed: list[str] = field(default_factory=list)
    planned: dict | None = None                     # 아직 확정되지 않은 지금 판단의 주문들(없으면 state.pending)
    notes: list[str] = field(default_factory=list)  # 읽을 때 생긴 일. 실행기가 사건 목록에 적습니다

    def view(self) -> AccountState:
        """화면과 성적에 쓰는 상태. 장부보다 뒤처져 있으면 장부를 따른 사본."""
        return follow_ledger(self.state, self.ledger) if self.missed else self.state

    def orders(self) -> dict:
        return self.state.pending if self.planned is None else self.planned

    def settle(self) -> None:
        if self.missed:
            self.state, self.missed, self.planned = self.view(), [], None
            self.memo["force"] = True


def equity_of(state: AccountState) -> float:
    """평가액. 가진 주식은 마지막으로 본 가격(last_price)으로 셉니다. 성적의 '지금 가격'도 이 값입니다."""
    return state.cash + sum(pos.qty * pos.last_price for pos in state.positions.values())


def _same_position(a, b) -> bool:
    return a is not None and a.entry_ts == b.entry_ts and abs(a.qty - b.qty) < 1e-6 and a.method_id == b.method_id


def _matches(state: AccountState, book: LedgerState) -> bool:
    return (abs(state.cash - book.cash) < 0.01 and set(state.positions) == set(book.positions)
            and all(_same_position(state.positions[s], pos) for s, pos in book.positions.items()))


def follow_ledger(state: AccountState, book: LedgerState) -> AccountState:
    """현금·보유·마지막으로 판 기록을 장부대로 고친 사본. 장부와 같은 보유의 부가정보(최고가, 손절가 등)는 살립니다."""
    new = state.copy()
    new.cash, new.ledger_seq = book.cash, book.seq
    changed = {s for s in set(state.positions) | set(book.positions)
               if s not in book.positions or not _same_position(state.positions.get(s), book.positions[s])}
    new.positions = {s: replace(pos) if s in changed else new.positions[s] for s, pos in book.positions.items()}
    new.last_exit = {s: state.last_exit[s] if s in state.last_exit and state.last_exit[s].ts == last.ts else last
                     for s, last in book.last_exit.items()}
    new.pending = {k: o for k, o in state.pending.items() if o.symbol not in changed}
    return new


@contextmanager
def _saving(text: str, tag: str = "[가상 계좌]"):
    """파일에 쓰지 못한 것을 사용자가 알아들을 수 있는 AccountError 로 바꿉니다."""
    try:
        yield
    except (OSError, storage.CorruptFileError) as e:
        logger.error(f"{tag} {text} {type(e).__name__}: {e}")
        raise AccountError("SAVE_FAILED", f"{text} 저장 공간을 확인한 뒤 다시 해 주세요.") from None


def _is_amount(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _flat(value: object, path: str = "") -> dict:
    """설정을 {"methods.vwap_reversion.on": True} 모양으로. 변경 기록에 씁니다."""
    if isinstance(value, dict):
        out: dict = {}
        for key, item in value.items():
            out.update(_flat(item, f"{path}.{key}" if path else str(key)))
        return out
    return {path: value}


class _Account:
    def __init__(self):
        self.lock = threading.RLock()
        self.file_lock = threading.Lock()
        self.raw: dict | None = None
        self.cfg: AccountConfig | None = None
        self.error: AccountError | None = None      # 설정을 쓸 수 없는 까닭
        self.run: RunState | None = None
        self.run_broken = False
        self.book: Book | None = None
        self.locked: AccountError | None = None     # 장부를 읽을 수 없는 까닭. 다시 켤 때까지 파일을 또 읽지 않습니다


class AccountStore:
    ID, KIND = PAPER_ID, "paper"         # 다룰 계좌 번호와 종류
    LOCKED, NAMELESS = LOCKED, "이름을 읽을 수 없는 계좌"
    TAG = "[가상 계좌]"                  # 로그 머리말
    SYNC = False                        # 장부를 디스크에 실제로 써질 때까지 기다릴지(실거래)

    def __init__(self, root: str = DEFAULT_ROOT, now=time.time):
        self.root = root
        self._now = now
        self.admin_lock = threading.RLock()
        self._table_lock = threading.Lock()
        self._table: dict[str, _Account] | None = None

    # ---------------------------------------------------------------- 찾기
    def _accounts(self) -> dict[str, _Account]:
        with self._table_lock:
            if self._table is None:
                try:
                    names = sorted(os.listdir(self.root))
                except FileNotFoundError:
                    names = []
                self._table = {n: _Account() for n in names
                               if self.ID.fullmatch(n) and os.path.isfile(os.path.join(self.root, n, "account.json"))}
            return self._table

    def _get(self, aid: object) -> _Account:
        found = self._accounts().get(aid) if isinstance(aid, str) and self.ID.fullmatch(aid) else None
        if found is None:
            raise AccountError("NOT_FOUND", "계좌를 찾을 수 없습니다.")
        return found

    def _path(self, aid: str, name: str) -> str:
        if not self.ID.fullmatch(aid):
            raise AccountError("NOT_FOUND", "계좌를 찾을 수 없습니다.")
        return os.path.join(self.root, aid, name)

    def lock(self, aid: str) -> threading.RLock:
        """계좌 락. 실행기와 API 가 함께 씁니다. 잡은 채 네트워크를 부르지 않습니다."""
        return self._get(aid).lock

    def ids(self) -> list[str]:
        return list(self._accounts())

    # ---------------------------------------------------------------- 설정
    def _load_config(self, aid: str) -> _Account:
        acc = self._get(aid)
        with acc.lock:
            if acc.cfg is None and acc.error is None:
                try:
                    acc.raw = storage.read_json(self._path(aid, "account.json"))
                    if acc.raw is None:
                        raise storage.CorruptFileError("account.json 이 없습니다.")
                    acc.cfg, errors = validate_config(acc.raw)
                    if errors:
                        acc.error = AccountError("INVALID", "저장된 설정에 틀린 값이 있습니다.", errors)
                    elif acc.cfg.id != aid:
                        acc.cfg = None
                        raise storage.CorruptFileError("account.json 의 번호가 폴더 이름과 다릅니다.")
                except storage.CorruptFileError as e:
                    logger.error(f"{self.TAG} {aid} 설정을 읽지 못했습니다. {e}")
                    acc.error = AccountError("CORRUPT", self.LOCKED)
            return acc

    def get_config(self, aid: str) -> AccountConfig:
        acc = self._load_config(aid)
        if acc.cfg is None:
            raise acc.error.again()
        return acc.cfg

    def raw_config(self, aid: str) -> dict:
        """검사를 통과하지 못한 설정까지 그대로(읽을 수 없으면 {}). 고칠 화면과, 산 종목을 지키는 데 씁니다."""
        return dict(self._load_config(aid).raw or {})

    def meta(self, aid: str) -> AccountMeta:
        acc = self._load_config(aid)
        cfg, raw = acc.cfg, acc.raw or {}
        running = self.run_state(aid).running
        if cfg is not None:
            return AccountMeta(aid, cfg.kind, cfg.name, cfg.market, cfg.archived, cfg.created_at, cfg.rev, running)
        name = raw.get("name")
        return AccountMeta(aid, self.KIND, name[:30] if isinstance(name, str) and name.strip() else self.NAMELESS,
                           raw["market"] if raw.get("market") in ("US", "KR") else "US", raw.get("archived") is True,
                           raw["created_at"] if isinstance(raw.get("created_at"), int) else 0,
                           raw["rev"] if isinstance(raw.get("rev"), int) else 0, running, str(acc.error))

    def list(self, include_archived: bool = False) -> list[AccountMeta]:
        out = []
        for aid in self.ids():
            try:
                meta = self.meta(aid)
            except AccountError:                    # 그사이 지워짐
                continue
            if include_archived or not meta.archived:
                out.append(meta)
        return sorted(out, key=lambda m: (m.created_at, m.id))

    def _write_config(self, aid: str, acc: _Account, raw: dict) -> AccountConfig:
        cfg, errors = validate_config(raw)
        if errors:
            raise AccountError("INVALID", "설정을 확인해 주세요.", errors)
        clean = cfg.to_dict()
        storage.write_json(self._path(aid, "account.json"), clean)
        acc.raw, acc.cfg, acc.error = clean, cfg, None
        return cfg

    def save_config(self, aid: str, raw: object, base_rev: int, actor: str) -> AccountConfig:
        """켜진 채로 바꿔도 되며 다음 판단부터 적용됩니다. 번호·시장·만든 때·보관 여부는 여기서 바꿀 수 없습니다."""
        acc = self._load_config(aid)
        with acc.lock:
            if acc.raw is None:
                raise acc.error.again()
            old = acc.raw
            if old.get("archived") is True:
                raise AccountError("INVALID", "보관한 계좌의 설정은 바꿀 수 없습니다. 먼저 다시 꺼내 주세요.")
            if not isinstance(base_rev, int) or isinstance(base_rev, bool) or base_rev != old.get("rev"):
                raise AccountError("REV_CONFLICT", "다른 창에서 먼저 저장했습니다. 새로 고친 뒤 다시 바꿔 주세요.")
            if not isinstance(raw, dict):
                raise AccountError("INVALID", "설정을 확인해 주세요.", [FieldError("", "설정의 모양이 올바르지 않습니다.")])
            if raw.get("market", old.get("market")) != old.get("market"):
                raise AccountError("INVALID", "설정을 확인해 주세요.", [FieldError("market", "시장은 바꿀 수 없습니다.")])
            fixed = {key: old.get(key) for key in ("schema", "id", "kind", "market", "created_at", "archived")}
            with _saving("설정을 저장하지 못해 바꾸지 않았습니다.", self.TAG):
                cfg = self._write_config(aid, acc, {**raw, **fixed, "rev": old["rev"] + 1})
            before, after = _flat(old), _flat(acc.raw)
            changes = [{"path": k, "old": before.get(k), "new": after.get(k)} for k in dict.fromkeys([*before, *after])
                       if k != "rev" and before.get(k) != after.get(k)]
            self._audit(aid, actor, cfg.rev, changes)
            return cfg

    def _audit(self, aid: str, actor: str, rev: int, changes: list[dict]) -> None:
        try:
            storage.append_jsonl(self._path(aid, "audit.jsonl"),
                                 {"ts": int(self._now()), "actor": str(actor)[:60], "rev": rev, "changes": changes})
        except (OSError, ValueError, storage.CorruptFileError) as e:
            logger.warning(f"{self.TAG} 설정 변경 기록을 남기지 못했습니다({type(e).__name__})")

    # ---------------------------------------------------------------- 실행 상태
    def run_state(self, aid: str) -> RunState:
        acc = self._get(aid)
        with acc.lock:
            if acc.run is None:
                acc.run, acc.run_broken = self._read_run(aid)
            return acc.run

    def _read_run(self, aid: str) -> tuple[RunState, bool]:
        try:
            raw = storage.read_json(self._path(aid, "run.json"))
            if raw is None:
                return RunState(), False
            sell_now, stop = raw["sell_now"], raw["auto_stop"]
            flags = [raw[k] for k in ("running", "buy_paused", "stop_when_flat")]
            if (not all(isinstance(v, bool) for v in flags) or not isinstance(sell_now, list)
                    or not all(isinstance(s, str) for s in sell_now) or not (stop is None or isinstance(stop, dict))):
                raise ValueError("모양이 다름")
            return RunState(flags[0], flags[1], tuple(sell_now), flags[2], stop), False
        except (storage.CorruptFileError, KeyError, TypeError, ValueError) as e:
            logger.error(f"{self.TAG} run.json 을 읽지 못해 켜지 않습니다({type(e).__name__})")
            return RunState(auto_stop={"code": "CORRUPT", "text": "켜짐 표시 파일이 깨져 켜지 않았습니다.",
                                       "at": int(self._now())}), True

    def set_run_state(self, aid: str, **changes) -> bool:
        """이 파일만 원자적으로 저장합니다. 저장하지 못하면 False 이고 메모리의 값도 그대로입니다."""
        acc = self._get(aid)
        with acc.lock:
            new = replace(self.run_state(aid), **changes)
            new = replace(new, sell_now=tuple(sorted(set(new.sell_now))))
            if acc.run_broken and not {"running", "auto_stop"} <= set(changes):
                return False                        # 깨진 파일은 사용자가 켜거나 끌 때만 새로 씁니다
            try:
                storage.write_json(self._path(aid, "run.json"), new.to_dict())
            except (OSError, ValueError, TypeError) as e:
                logger.error(f"{self.TAG} 실행 상태를 저장하지 못했습니다({type(e).__name__})")
                return False
            acc.run, acc.run_broken = new, False
            return True

    def start(self, aid: str, acknowledge: bool = False) -> None:
        """켜짐으로 저장합니다. acknowledge=True: 자동으로 멈춘 까닭을 확인했으니 기록을 지우고 켭니다."""
        with self.admin_lock, self.lock(aid):
            cfg, run = self.get_config(aid), self.run_state(aid)
            if cfg.archived:
                raise AccountError("INVALID", "보관한 계좌는 켤 수 없습니다. 먼저 다시 꺼내 주세요.")
            if run.auto_stop and not acknowledge:
                raise AccountError("AUTO_STOPPED", "자동으로 멈춘 계좌입니다. 까닭을 확인한 뒤 다시 켜 주세요. "
                                                   + str(run.auto_stop.get("text") or ""))
            if run.running and not run.auto_stop:
                return
            if sum(self.run_state(other).running for other in self.ids() if other != aid) >= MAX_RUNNING:
                raise AccountError("LIMIT_REACHED", f"가상 계좌는 동시에 {MAX_RUNNING}개까지 켤 수 있습니다. 다른 계좌를 먼저 꺼 주세요.")
            acc = self._get(aid)
            if run.auto_stop or acc.locked:
                acc.book = acc.locked = None        # 멈춘 까닭이 메모리의 값일 수도 있으니 파일에서 다시 읽습니다
            self.book(aid)                          # 장부를 읽을 수 없으면 여기서 멈춥니다
            if not self.set_run_state(aid, running=True, auto_stop=None):
                raise AccountError("SAVE_FAILED", "켜짐을 저장하지 못했습니다. 저장 공간을 확인해 주세요.")

    def _need_stopped(self, aid: str) -> None:
        if self.run_state(aid).running:
            raise AccountError("RUNNING", "켜져 있는 계좌입니다. 먼저 꺼 주세요.")

    # ---------------------------------------------------------------- 만들기·복사·보관·삭제
    def _check_cash(self, market: object, cash: object) -> list[FieldError]:
        if not isinstance(market, str) or market not in CASH_RANGE:
            return []                               # 시장이 틀렸다는 것은 설정 검사가 알립니다
        low, high = CASH_RANGE[market]
        if _is_amount(cash) and low <= cash <= high:
            return []
        return [FieldError("cash", f"시작 금액: {money(market, low)}부터 {money(market, high)} 사이여야 합니다.")]

    def create(self, cfg_raw: object, cash: float) -> AccountMeta:
        """꺼진 상태로 만듭니다. 번호·종류·만든 때·저장 번호는 서버가 정합니다."""
        with self.admin_lock:
            if sum(not m.archived for m in self.list(True)) >= MAX_ACCOUNTS:
                raise AccountError("LIMIT_REACHED", f"가상 계좌는 {MAX_ACCOUNTS}개까지 만들 수 있습니다(보관한 계좌 제외).")
            table = self._accounts()
            aid = next(i for i in iter(lambda: "p_" + secrets.token_hex(4), None)
                       if i not in table and not os.path.exists(os.path.join(self.root, i)))
            ts = int(self._now())
            raw = cfg_raw
            if isinstance(raw, dict):
                raw = {k: v for k, v in raw.items() if k != "real_limits"}
                raw.update(id=aid, kind="paper", created_at=ts, archived=False, rev=1)
            cfg, errors = validate_config(raw)
            errors = errors + self._check_cash(raw.get("market") if isinstance(raw, dict) else None, cash)
            if errors:
                raise AccountError("INVALID", "입력을 확인해 주세요.", errors)

            folder, acc = os.path.join(self.root, aid), _Account()
            cash = round(float(cash), 6)
            try:
                os.makedirs(folder)
                state, _line = ledger.record(self._path(aid, "ledger.jsonl"), LedgerState(),
                                             {"ts": ts, "type": "open", "cash": cash})
                acc.book = Book(state, AccountState(cash, ledger_seq=state.seq))
                acc.run = RunState()
                storage.write_json(self._path(aid, "run.json"), acc.run.to_dict())
                self._add_point(aid, ts, cash, cash, None)
                self._write_config(aid, acc, cfg.to_dict())         # 이 파일이 있어야 계좌로 셉니다
            except OSError as e:
                logger.error(f"[가상 계좌] 새 계좌를 저장하지 못했습니다. {type(e).__name__}: {e}")
                shutil.rmtree(folder, ignore_errors=True)
                raise AccountError("SAVE_FAILED", "계좌를 저장하지 못했습니다. 저장 공간을 확인한 뒤 다시 해 주세요.") from None
            with self._table_lock:
                self._table = {**self._table, aid: acc}
            return self.meta(aid)

    def copy(self, aid: str, name: str) -> AccountMeta:
        """설정만 복사합니다. 시작 금액은 원래 계좌를 시작한(또는 처음부터 다시 한) 금액과 같습니다."""
        raw = {**self.get_config(aid).to_dict(), "name": name}
        starts = [e["cash"] for e in self.read_events(aid) if e["type"] in ("open", "reset")]
        return self.create(raw, starts[-1])

    def archive(self, aid: str, on: bool) -> AccountMeta:
        with self.admin_lock, self.lock(aid):
            cfg = self.get_config(aid)
            if cfg.archived != bool(on):
                self._need_stopped(aid)
                same = sum(m.archived == bool(on) for m in self.list(True))
                if on and same >= MAX_ARCHIVED:
                    raise AccountError("LIMIT_REACHED", f"보관은 {MAX_ARCHIVED}개까지 할 수 있습니다. 오래된 계좌를 지워 주세요.")
                if not on and same >= MAX_ACCOUNTS:
                    raise AccountError("LIMIT_REACHED", f"가상 계좌는 {MAX_ACCOUNTS}개까지 둘 수 있습니다. 다른 계좌를 먼저 보관해 주세요.")
                with _saving("보관 상태를 바꾸지 못했습니다."):
                    self._write_config(aid, self._get(aid), {**cfg.to_dict(), "archived": bool(on), "rev": cfg.rev + 1})
            return self.meta(aid)

    def delete(self, aid: str, confirm_name: str) -> None:
        """trash/ 로 옮깁니다. 완전히 지우는 것은 purge_trash 입니다."""
        with self.admin_lock, self.lock(aid):
            self._need_stopped(aid)
            meta = self.meta(aid)
            if not isinstance(confirm_name, str) or confirm_name.strip() != meta.name:
                raise AccountError("INVALID", "계좌 이름이 다릅니다.",
                                   [FieldError("confirm_name", "지울 계좌의 이름을 똑같이 적어 주세요.")])
            trash = os.path.join(self.root, "trash")
            base = os.path.join(trash, f"{aid}-{int(self._now()):010d}")
            with _saving("계좌를 지우지 못했습니다."), self._get(aid).file_lock:
                os.makedirs(trash, exist_ok=True)
                os.replace(os.path.join(self.root, aid), base)
            with self._table_lock:
                self._table = {k: v for k, v in self._table.items() if k != aid}
            self.purge_trash()

    def purge_trash(self) -> int:
        """지운 지 30일이 지났거나 최근 30개에 들지 않는 계좌를 완전히 지웁니다. 이름의 모양이 다른 것은 건드리지 않습니다."""
        trash, count = os.path.join(self.root, "trash"), 0
        try:
            found = [m for m in map(_TRASH_NAME.fullmatch, os.listdir(trash)) if m]
        except OSError:
            return 0
        found.sort(key=lambda m: int(m.group(1)), reverse=True)         # 최근에 지운 것부터
        for i, m in enumerate(found):
            if i >= MAX_TRASH or self._now() - int(m.group(1)) > TRASH_KEEP_SEC:
                shutil.rmtree(os.path.join(trash, m.group()), ignore_errors=True)
                count += 1
        return count

    # ---------------------------------------------------------------- 장부와 상태
    def book(self, aid: str) -> Book:
        """계좌의 돈. 처음 한 번만 파일에서 읽고, 장부의 사건 목록은 붙들어 두지 않습니다."""
        acc = self._get(aid)
        with acc.lock:
            if acc.locked is not None:
                raise acc.locked.again()
            if acc.book is None:
                try:
                    acc.book = self._load_book(aid, acc)
                except (storage.CorruptFileError, LedgerError, OSError) as e:
                    logger.error(f"{self.TAG} {aid} 장부를 읽을 수 없어 잠갔습니다. {type(e).__name__}: {e}")
                    acc.locked = AccountError("CORRUPT", self.LOCKED)
                    raise acc.locked.again() from None
            return acc.book

    def _loaded(self, aid: str, events: list[dict]) -> None:
        """장부를 파일에서 읽었을 때 한 번. 실제 계좌가 주문마다 이미 적은 수량을 셉니다."""

    @staticmethod
    def follow(state: AccountState, book: LedgerState) -> AccountState:
        return follow_ledger(state, book)

    def _load_book(self, aid: str, acc: _Account) -> Book:
        with acc.file_lock:
            money_state, events, dropped = ledger.load(self._path(aid, "ledger.jsonl"))
        self._loaded(aid, events)
        if not money_state.opened:
            raise LedgerError("장부가 비어 있습니다.")
        notes = ["장부의 마지막 줄이 끝까지 적히지 않아 그 줄을 버렸습니다. 사본을 남겼습니다."] if dropped else []
        try:
            raw = storage.read_json(self._path(aid, "state.json"))
            memo = raw.pop("hub") if raw is not None else {}
            state = state_from_dict(raw) if raw is not None else None
            if not isinstance(memo, dict):
                raise ValueError("이어 하기 정보의 모양이 다름")
        except (storage.CorruptFileError, ValueError, KeyError):
            state, memo = None, {}
            notes.append("상태 파일이 깨져 장부에서 다시 만들었습니다. 걸려 있던 주문은 취소된 것으로 봅니다.")
        try:
            hold = storage.read_json(self._path(aid, "hold.json"))
        except storage.CorruptFileError:
            hold = None
            notes.append("'그냥 보유했다면'의 기준 파일이 깨져 지금부터 다시 셉니다.")
        started = next(e["ts"] for e in reversed(events) if e["type"] in ("open", "reset"))
        if hold is not None and not hold.get("at", 0) >= started:
            hold = None                             # '처음부터 다시' 앞의 기준

        later = [] if state is None else [e for e in events if e["seq"] > state.ledger_seq]
        if state is None or any(e["type"] == "reset" for e in later):
            state, memo = AccountState(money_state.cash), {}
            return Book(money_state, self.follow(state, money_state), memo, hold, notes=notes)
        book = Book(money_state, state, memo, hold, notes=notes)
        if later and all(e["type"] in ("buy", "sell") for e in later):
            before = ledger.replay(e for e in events if e["seq"] <= state.ledger_seq)
            if _matches(state, before):
                book.missed = [e["ref"] for e in later]
                return book
        if later or state.ledger_seq != money_state.seq or not _matches(state, money_state):
            moved = sum(e["amount"] * (1 if e["type"] == "deposit" else -1) for e in later
                        if e["type"] in ("deposit", "withdraw"))
            book.state = self.follow(state, money_state)
            if state.day:
                book.state.day_start_equity = round(state.day_start_equity + moved, 6)
            memo["force"] = True
        return book

    def record(self, aid: str, event: dict) -> dict | None:
        """장부에 적습니다. 이미 있는 ref 면 None. 실패하면 예외이고 아무것도 바뀌지 않습니다. 상태는 부르는 쪽이 고칩니다."""
        acc = self._get(aid)
        with acc.lock:
            book = self.book(aid)
            with acc.file_lock:
                book.ledger, line = ledger.record(self._path(aid, "ledger.jsonl"), book.ledger, event, self.SYNC)
            return line

    def save_state(self, aid: str) -> None:
        book = self.book(aid)
        storage.write_json(self._path(aid, "state.json"), {**state_to_dict(book.state), "hub": book.memo})

    def save_hold(self, aid: str) -> None:
        storage.write_json(self._path(aid, "hold.json"), self.book(aid).hold)

    def _add_point(self, aid: str, ts: int, equity: float, invested: float, hold_pct: float | None) -> None:
        storage.append_jsonl(self._path(aid, "equity.jsonl"), {
            "ts": int(ts), "equity": round(equity, 6), "invested": round(invested, 6),
            "hold_pct": None if hold_pct is None else round(hold_pct, 4)})

    def add_equity(self, aid: str, ts: int, hold_pct: float | None) -> None:
        acc = self._get(aid)
        with acc.lock:
            book = self.book(aid)
            with acc.file_lock:
                self._add_point(aid, ts, equity_of(book.view()), book.ledger.invested, hold_pct)

    def read_events(self, aid: str) -> list[dict]:
        """장부 전체. 화면이 열 때만 부릅니다."""
        return self._read_lines(aid, "ledger.jsonl")

    def read_equity(self, aid: str) -> list[dict]:
        return self._read_lines(aid, "equity.jsonl")

    def _read_lines(self, aid: str, name: str) -> list[dict]:
        acc = self._get(aid)
        try:
            with acc.file_lock:
                return storage.read_jsonl(self._path(aid, name))[0]
        except storage.CorruptFileError as e:
            logger.error(f"{self.TAG} {aid} 기록을 읽지 못했습니다. {e}")
            raise AccountError("CORRUPT", self.LOCKED) from None

    # ---------------------------------------------------------------- 돈
    def _move(self, aid: str, kind: str, amount: object) -> dict:
        with self.lock(aid):
            cfg = self.get_config(aid)
            low, high = MIN_MOVE[cfg.market], CASH_RANGE[cfg.market][1]
            if cfg.archived:
                raise AccountError("INVALID", "보관한 계좌의 돈은 바꿀 수 없습니다. 먼저 다시 꺼내 주세요.")
            if not _is_amount(amount) or not low <= amount <= high:
                raise AccountError("INVALID", "금액을 확인해 주세요.",
                                   [FieldError("amount", f"금액: {money(cfg.market, low)}부터 {money(cfg.market, high)} 사이여야 합니다.")])
            amount = round(float(amount), 6)
            book = self.book(aid)
            book.settle()
            if kind == "withdraw":
                free = book.state.cash - sum(o.budget for o in book.orders().values() if o.side == "BUY")
                if amount > free + 1e-6:
                    text = f"뺄 수 있는 돈은 {money(cfg.market, max(free, 0.0))}입니다. 걸린 매수 주문에 잡아 둔 돈은 뺄 수 없습니다."
                    raise AccountError("INVALID", text, [FieldError("amount", text)])
            return self._transfer(aid, kind, amount)

    def _transfer(self, aid: str, kind: str, amount: float) -> dict:
        """확인이 끝난 입출금을 장부에 적고 상태에 반영합니다."""
        with self.lock(aid):
            book = self.book(aid)
            with _saving("돈을 옮기지 못했습니다. 바뀐 것은 없습니다.", self.TAG):
                self.record(aid, {"ts": int(self._now()), "type": kind, "amount": amount})
            state = book.state.copy()
            state.cash, state.ledger_seq = book.ledger.cash, book.ledger.seq
            if state.day:           # 넣고 뺀 돈이 오늘의 이익이나 손실로 보이지 않게
                state.day_start_equity = round(state.day_start_equity + (amount if kind == "deposit" else -amount), 6)
            book.state = state
            self._save_quietly(aid)
            return {"cash": state.cash, "invested": book.ledger.invested, "equity": equity_of(state)}

    def _save_quietly(self, aid: str) -> None:
        """장부에는 이미 적혔으므로 실패로 알리지 않습니다(다시 누르면 두 번 적힘). 다음에 켤 때 장부에서 되살아납니다."""
        try:
            self.save_state(aid)
        except (OSError, ValueError) as e:
            logger.error(f"{self.TAG} 상태를 저장하지 못했습니다. 장부에는 적었습니다({type(e).__name__})")

    def deposit(self, aid: str, amount: float) -> dict:
        return self._move(aid, "deposit", amount)

    def withdraw(self, aid: str, amount: float) -> dict:
        """쓰지 않는 현금 안에서만 뺄 수 있습니다."""
        return self._move(aid, "withdraw", amount)

    def reset(self, aid: str, cash: float) -> AccountMeta:
        """처음부터 다시. 장부의 옛 기록은 남고 성적과 곡선은 여기부터 새로 셉니다."""
        with self.lock(aid):
            self._need_stopped(aid)
            cfg = self.get_config(aid)
            errors = self._check_cash(cfg.market, cash)
            if cfg.archived:
                raise AccountError("INVALID", "보관한 계좌입니다. 먼저 다시 꺼내 주세요.")
            if errors:
                raise AccountError("INVALID", "입력을 확인해 주세요.", errors)
            ts, cash, book = int(self._now()), round(float(cash), 6), self.book(aid)
            with _saving("처음부터 다시 시작하지 못했습니다. 바뀐 것은 없습니다."):
                self.record(aid, {"ts": ts, "type": "reset", "cash": cash})
            book.state, book.memo, book.hold = AccountState(cash, ledger_seq=book.ledger.seq), {}, None
            book.missed, book.planned = [], None
            self._save_quietly(aid)
            try:
                os.remove(self._path(aid, "hold.json"))
            except FileNotFoundError:
                pass
            except OSError as e:
                logger.error(f"{self.TAG} 옛 비교 기준을 지우지 못했습니다({type(e).__name__})")
            self.set_run_state(aid, buy_paused=False, sell_now=(), stop_when_flat=False)
            try:
                self.add_equity(aid, ts, None)
            except (OSError, storage.CorruptFileError) as e:        # 곡선의 첫 점이 빠질 뿐입니다
                logger.error(f"{self.TAG} {aid} 자산 기록을 남기지 못했습니다({type(e).__name__})")
            return self.meta(aid)
