"""백테스트 결과 저장 (설계 10.4장). 파일 하나에 결과 하나, 최대 50개·1개 2MB.

    save(kind, name, input, output) -> rid      list_results()      get(rid)      rename(rid, name)      delete(rid)

깨진 파일은 목록에서 빼고 broken 에 번호를 알려 줍니다(지우지 않습니다).
"""
from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time

from core.trading import storage
from core.trading.config_schema import _has_control

KINDS = ("dca", "swing", "grid", "manual", "method")
MAX_RESULTS = 50
MAX_BYTES = 2 * 1024 * 1024
MAX_NAME = 30
RID_RE = re.compile(r"r_[0-9a-f]{12}")

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
DEFAULT_DIR = os.path.join(PROJECT_ROOT, "data", "trade_accounts", "results")


class ResultError(Exception):
    """code: NOT_FOUND | LIMIT_REACHED | INVALID. str(e) 는 사용자에게 보여 줄 문장."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def check_name(value: object) -> str:
    name = value.strip() if isinstance(value, str) else ""
    if not 1 <= len(name) <= MAX_NAME:
        raise ResultError("INVALID", f"이름: 1~{MAX_NAME}자로 적어 주세요.")
    if _has_control(name):
        raise ResultError("INVALID", "이름: 줄바꿈이나 보이지 않는 글자는 쓸 수 없습니다.")
    return name


def _check_size(record: dict) -> None:
    try:
        size = len(json.dumps(record, ensure_ascii=False, allow_nan=False, indent=1).encode("utf-8"))
    except (TypeError, ValueError):
        raise ResultError("INVALID", "저장할 수 없는 값이 섞여 있습니다.") from None
    if size > MAX_BYTES:
        raise ResultError("INVALID", "결과가 너무 커서 저장할 수 없습니다. 기간을 줄여 다시 계산해 주세요.")


class ResultStore:
    def __init__(self, folder: str = DEFAULT_DIR):
        self.folder = folder
        self._lock = threading.Lock()
        self._seen: dict[str, tuple[tuple[int, int], dict]] = {}     # 번호 → (파일 시각·크기, 목록 줄)

    def _path(self, rid: object) -> str:
        if not isinstance(rid, str) or not RID_RE.fullmatch(rid):
            raise ResultError("NOT_FOUND", "저장한 결과를 찾을 수 없습니다.")
        return os.path.join(self.folder, rid + ".json")

    def _ids(self) -> list[str]:
        try:
            names = os.listdir(self.folder)
        except FileNotFoundError:
            return []
        return [n[:-5] for n in names if n.endswith(".json") and RID_RE.fullmatch(n[:-5])]

    def _read(self, rid: str) -> dict:
        path = self._path(rid)
        try:
            if os.path.getsize(path) > MAX_BYTES * 2:
                raise ResultError("INVALID", "저장한 결과 파일이 깨져 읽을 수 없습니다.")
            record = storage.read_json(path)
        except FileNotFoundError:
            record = None
        except storage.CorruptFileError as e:
            raise ResultError("INVALID", str(e)) from None
        if record is None:
            raise ResultError("NOT_FOUND", "저장한 결과를 찾을 수 없습니다.")
        if not (record.get("id") == rid and record.get("kind") in KINDS and isinstance(record.get("name"), str)
                and isinstance(record.get("created_at"), int) and isinstance(record.get("input"), dict)
                and isinstance(record.get("output"), dict)):
            raise ResultError("INVALID", "저장한 결과 파일의 모양이 올바르지 않습니다.")
        return record

    def save(self, kind: str, name: str, input: dict, output: dict) -> str:
        if kind not in KINDS:
            raise ResultError("INVALID", "알 수 없는 결과 종류입니다.")
        if not isinstance(input, dict) or not isinstance(output, dict):
            raise ResultError("INVALID", "저장할 결과의 모양이 올바르지 않습니다.")
        name = check_name(name)
        with self._lock:
            ids = self._ids()
            if len(ids) >= MAX_RESULTS:
                raise ResultError("LIMIT_REACHED", f"저장한 결과가 {MAX_RESULTS}개입니다. 필요 없는 것을 지워 주세요.")
            rid = "r_" + secrets.token_hex(6)
            record = {"id": rid, "kind": kind, "name": name, "created_at": int(time.time()), "input": input,
                      "output": output}
            _check_size(record)
            storage.write_json(self._path(rid), record)
        return rid

    def list_results(self) -> dict:
        """{"items": [{id, kind, name, created_at, headline}] 최신순, "broken": [번호], "notes": [문장]}"""
        items, broken = [], []
        for rid in self._ids():
            try:
                stat = os.stat(self._path(rid))
                stamp = (stat.st_mtime_ns, stat.st_size)
                known = self._seen.get(rid)
                if known is None or known[0] != stamp:
                    record = self._read(rid)
                    row = {k: record[k] for k in ("id", "kind", "name", "created_at")}
                    row["headline"] = str(record["output"].get("headline", ""))
                    known = self._seen[rid] = (stamp, row)
                items.append(dict(known[1]))
            except FileNotFoundError:
                continue
            except ResultError:
                broken.append(rid)
        items.sort(key=lambda r: (-r["created_at"], r["id"]))
        notes = [f"깨진 결과 파일 {len(broken)}개는 목록에서 뺐습니다."] if broken else []
        return {"items": items, "broken": sorted(broken), "notes": notes}

    def get(self, rid: str) -> dict:
        return self._read(rid)

    def rename(self, rid: str, name: str) -> None:
        name = check_name(name)
        with self._lock:
            record = self._read(rid)
            record["name"] = name
            _check_size(record)
            storage.write_json(self._path(rid), record)

    def delete(self, rid: str) -> None:
        with self._lock:
            try:
                os.remove(self._path(rid))
            except FileNotFoundError:
                raise ResultError("NOT_FOUND", "저장한 결과를 찾을 수 없습니다.") from None
            self._seen.pop(rid, None)


_store = ResultStore()
save = _store.save
list_results = _store.list_results
get = _store.get
rename = _store.rename
delete = _store.delete
