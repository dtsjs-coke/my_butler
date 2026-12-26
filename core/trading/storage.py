"""파일 저장과 읽기 (설계 12.5장).

- JSON : 임시 파일 → fsync → os.replace. 쓰는 도중 꺼져도 옛 내용이나 새 내용 중 하나가 온전히 남습니다.
- JSONL: 한 줄에 하나씩 뒤에 붙이기만 합니다. 마지막 줄만 깨졌으면 사본을 남기고 그 줄만 버립니다.
         중간이 깨졌으면 고치지 않고 CorruptFileError 로 알립니다.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import tempfile


class CorruptFileError(Exception):
    """파일이 깨져 믿고 쓸 수 없음. 문장에 파일 이름이 있으므로 로그에만 씁니다."""


def _no_constant(name: str):
    raise ValueError(f"허용하지 않는 숫자: {name}")


def _keep_copy(path: str) -> str:
    """깨진 파일의 사본을 남깁니다. 같은 파일을 여러 번 읽어도 사본은 하나입니다(수정 시각을 이름에 씀)."""
    copy_path = f"{path}.corrupt-{os.stat(path).st_mtime_ns}"
    if not os.path.exists(copy_path):
        shutil.copy2(path, copy_path)
    return copy_path


def write_json(path: str, data: object) -> None:
    """원자적으로 저장합니다. 실패하면 예외이고 기존 파일은 그대로입니다."""
    text = json.dumps(data, ensure_ascii=False, allow_nan=False, indent=1)
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def read_json(path: str) -> dict | None:
    """파일이 없으면 None. 깨졌으면 사본을 남기고 CorruptFileError (기본값으로 덮지 않습니다)."""
    try:
        with open(path, "rb") as f:
            data = json.loads(f.read(), parse_constant=_no_constant)
        if not isinstance(data, dict):
            raise ValueError("묶음({}) 모양이 아님")
        return data
    except FileNotFoundError:
        return None
    except ValueError:
        copy_path = _keep_copy(path)
        raise CorruptFileError(f"{os.path.basename(path)} 파일이 깨져 읽을 수 없습니다. "
                               f"사본: {os.path.basename(copy_path)}") from None


def append_jsonl(path: str, record: dict, sync: bool = False) -> None:
    """한 줄을 뒤에 붙입니다. sync=True 면 디스크에 실제로 써질 때까지 기다립니다(실거래 장부용).

    저장 공간이 모자라 일부만 써졌으면 쓴 만큼 되돌리고 예외를 냅니다.
    """
    line = json.dumps(record, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8") + b"\n"
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a+b", buffering=0) as f:
        end = f.seek(0, os.SEEK_END)
        if end > 0:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                raise CorruptFileError(f"{os.path.basename(path)} 의 마지막 줄이 끝까지 써지지 않았습니다. "
                                       "먼저 read_jsonl 로 읽어 정리해야 합니다.")
        try:
            if f.write(line) != len(line):
                raise OSError(errno.ENOSPC, "끝까지 쓰지 못했습니다")
            if sync:
                os.fsync(f.fileno())
        except OSError:
            f.truncate(end)
            raise


def _parse_line(line: bytes) -> dict | None:
    try:
        record = json.loads(line, parse_constant=_no_constant)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def read_jsonl(path: str) -> tuple[list[dict], bool]:
    """(기록 목록, 마지막 줄을 버렸는지). 파일이 없으면 ([], False).

    마지막 줄만 깨졌으면 사본을 남기고 파일에서도 그 줄을 지웁니다(다음 기록이 이어 붙어 중간이 깨지지 않게).
    """
    try:
        with open(path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        return [], False
    if not raw:
        return [], False

    ended = raw.endswith(b"\n")
    lines = (raw[:-1] if ended else raw).split(b"\n")
    records = []
    for number, line in enumerate(lines, start=1):
        record = _parse_line(line)
        if record is not None:
            records.append(record)
        elif number < len(lines):
            _keep_copy(path)
            raise CorruptFileError(f"{os.path.basename(path)} 의 {number}번째 줄이 깨져 있어 읽기를 멈췄습니다.")

    dropped = len(records) < len(lines)
    if dropped:
        _keep_copy(path)
    if dropped or not ended:
        good = lines[:-1] if dropped else lines
        with open(path, "r+b") as f:
            f.seek(len(b"\n".join(good)))
            if good:
                f.write(b"\n")
            f.truncate()
            f.flush()
            os.fsync(f.fileno())
    return records, dropped
