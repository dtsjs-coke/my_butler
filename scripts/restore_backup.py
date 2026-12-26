"""
.bkp 백업을 암호로 풀어 새 폴더에 복원합니다(PC 에서 실행). 운영 폴더는 덮어쓰지 않습니다.

실행:  python scripts/restore_backup.py <백업파일.bkp> <새 폴더>
암호는 실행하면 물어봅니다(화면에 보이지 않음).
"""
import getpass
import io
import json
import os
import re
import sys
import tarfile
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from core.backup_service import BACKUP_DIRS, BackupError, decrypt_bytes  # noqa: E402


def _is_safe_member(member):
    name = member.name
    if not member.isfile() or "\\" in name or ":" in name or name.startswith("/"):
        return False
    if any(part in ("", ".", "..") for part in name.split("/")):
        return False
    return any(name.startswith(top + "/") for top in BACKUP_DIRS)


def _check_destination(destination):
    target = os.path.realpath(destination)
    for top in BACKUP_DIRS:
        live = os.path.realpath(os.path.join(PROJECT_ROOT, *top.split("/")))
        if os.path.normcase(target) == os.path.normcase(live) \
                or os.path.normcase(target).startswith(os.path.normcase(live) + os.sep):
            raise BackupError("운영 데이터 폴더에는 풀 수 없습니다. 다른 새 폴더를 지정해 주세요.")
    if os.path.exists(target) and (not os.path.isdir(target) or os.listdir(target)):
        raise BackupError("비어 있는 새 폴더를 지정해 주세요. 기존 파일은 덮어쓰지 않습니다.")
    return target


def _switch_off(value, changed):
    """모든 *_is_running 을 false 로. 켜져 있던 이름은 changed 에 담습니다."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key.endswith("is_running"):
                if item is not False:
                    value[key] = False
                    changed.append(key)
            else:
                _switch_off(item, changed)
    elif isinstance(value, list):
        for item in value:
            _switch_off(item, changed)


def stop_bots_in_restored_config(target):
    """복원한 vwap_config.json 의 가동 표시를 끄고, 화면에 알릴 문구를 돌려줍니다(파일이 없으면 None)."""
    path = os.path.join(target, "data", "vwap_config.json")
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            config = json.load(f)
    except (OSError, ValueError, RecursionError):
        return "주의: vwap_config.json 을 읽지 못해 가동 표시를 끄지 못했습니다. 이 파일은 옮기지 마세요."
    changed = []
    _switch_off(config, changed)
    if not changed:
        return "vwap_config.json 의 봇 가동 표시(*_is_running)는 모두 꺼져 있습니다."
    with open(path, "w", encoding="utf-8") as f:
        json.dump(config, f, ensure_ascii=False, indent=4)
    return f"vwap_config.json 의 봇 가동 표시를 false 로 바꿨습니다: {', '.join(changed)}"


def stop_accounts_in_restored_data(target):
    """복원한 매매 계좌(trade_accounts/*/run.json)를 모두 끄고 자동 정지로 둡니다. 알릴 문구(계좌가 없으면 None).

    읽을 수 없는 표시 파일도 꺼진 것으로 새로 씁니다. 백업 뒤의 거래가 빠져 있으므로 사용자가 확인하고 켜야 합니다.
    """
    root = os.path.join(target, "data", "trade_accounts")
    if not os.path.isdir(root):
        return None
    count = 0
    for name in sorted(os.listdir(root)):
        if not os.path.isfile(os.path.join(root, name, "account.json")):
            continue
        run = {"running": False, "buy_paused": False, "sell_now": [], "stop_when_flat": False,
               "auto_stop": {"code": "RESTORED", "text": "백업에서 복원한 계좌입니다. 잔고와 거래 기록을 확인한 뒤 켜 주세요.",
                             "at": int(time.time())}}
        with open(os.path.join(root, name, "run.json"), "w", encoding="utf-8") as f:
            json.dump(run, f, ensure_ascii=False)
        count += 1
    return f"매매 계좌 {count}개를 모두 꺼 두었습니다. 화면에서 확인한 뒤 켜 주세요." if count else None


def restore(backup_path, destination, passphrase):
    """복원한 파일 수. 문제가 있으면 BackupError 이며 아무 것도 쓰지 않습니다.

    복원한 vwap_config.json 의 봇 가동 표시와 매매 계좌는 모두 끕니다.
    """
    target = _check_destination(destination)
    with open(backup_path, "rb") as f:
        plain = decrypt_bytes(f.read(), passphrase)
    try:
        with tarfile.open(fileobj=io.BytesIO(plain), mode="r:gz") as tar:
            members = tar.getmembers()
            if not all(_is_safe_member(m) for m in members):
                raise BackupError("압축 안에 허용되지 않은 경로가 있어 풀지 않았습니다.")
            for member in members:
                path = os.path.join(target, *member.name.split("/"))
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "xb") as out:
                    out.write(tar.extractfile(member).read())
    except (tarfile.TarError, EOFError):
        raise BackupError("압축 내용을 읽지 못했습니다.") from None
    for notice in (stop_bots_in_restored_config(target), stop_accounts_in_restored_data(target)):
        if notice:
            print(notice)
    return len(members)


def main(argv=None):
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2:
        print(__doc__)
        return 2
    passphrase = getpass.getpass("백업 암호: ").strip()
    try:
        count = restore(args[0], args[1], passphrase)
    except (BackupError, OSError) as e:
        print(f"복원 실패: {e}")
        return 1
    print(f"복원 완료: {count}개 파일 → {os.path.abspath(args[1])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
