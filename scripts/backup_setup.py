"""
백업용 암호와 업로드 토큰을 새로 만들어 화면에 한 번 보여 줍니다. 파일은 고치지 않습니다.

실행:  python scripts/backup_setup.py
"""
import secrets
import sys


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    passphrase = secrets.token_urlsafe(24)
    token = secrets.token_urlsafe(32)
    print("아래 값은 지금 한 번만 보여 줍니다. 다시 실행하면 다른 값이 만들어집니다.\n")
    print("1) S9 의 my_butler/.env 파일 맨 아래에 세 줄을 넣으세요:\n")
    print(f"BACKUP_PASSPHRASE={passphrase}")
    print(f"BACKUP_UPLOAD_TOKEN={token}")
    print("BACKUP_UPLOAD_URL=<Apps Script 배포 후 복사한 /exec 주소>\n")
    print("2) Apps Script 의 '스크립트 속성'에 BACKUP_TOKEN 이름으로 토큰을 넣으세요:\n")
    print(f"{token}\n")
    print("3) BACKUP_PASSPHRASE 는 S9 밖(비밀번호 관리자나 종이)에도 꼭 보관하세요. 잃으면 복구할 수 없습니다.")


if __name__ == "__main__":
    main()
