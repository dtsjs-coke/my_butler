"""
PDF 텍스트 추출 워커 — **독립 실행 스크립트** (설계 4-3, ADR-0015 결정 2).

    python -I core/card_pdf_worker.py <pdf 경로> <최대 페이지> <최대 글자>

부모(core/card_docs.py)가 자식 프로세스로 실행한다. 악성·손상 PDF 가 파서를 무한 루프나 메모리 폭주로 몰아도
부모(Flask·Discord 봇이 있는 프로세스)는 타임아웃·자원 제한으로 이 프로세스만 끊는다.

- `-I`(격리 모드)로 실행되므로 프로젝트 모듈을 import 할 수 없다 → 표준 라이브러리 + pypdf 만 쓴다.
- 결과는 stdout 에 JSON 한 줄(ASCII 만 — 콘솔 인코딩에 영향받지 않게):
    {"ok": true, "page_count": N, "pages": ["...", ...], "truncated": false}
    {"ok": false, "error": "encrypted" | "invalid_pdf" | "too_many_pages"}
- 문서 내용이 로그에 섞이지 않도록 stderr 에는 예외 **종류**(type(e).__name__)만 쓴다.
"""
import json
import os
import sys

if os.name == "posix":           # Linux/Termux 전용 자원 제한 — 부모의 preexec_fn 대신 워커가 스스로 건다(스레드 교착 방지)
    try:
        import resource
        resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)   # 주소공간 768MB
        resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
    except (ImportError, ValueError, OSError):
        pass


def _emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=True))
    sys.stdout.flush()


def main(argv):
    if len(argv) != 4:
        _emit({"ok": False, "error": "invalid_pdf"})
        return 2
    path, max_pages, max_chars = argv[1], int(argv[2]), int(argv[3])
    try:
        from pypdf import PdfReader
        reader = PdfReader(path)
        if reader.is_encrypted:
            # 사용자에게 PDF 비밀번호를 묻지 않는다(비밀번호를 받는 경로를 늘리지 않음) — 빈 비밀번호만 시도
            try:
                ok = reader.decrypt("")
            except Exception:  # noqa: BLE001
                ok = 0
            if not ok:
                _emit({"ok": False, "error": "encrypted"})
                return 0
        page_count = len(reader.pages)
        if page_count > max_pages:
            _emit({"ok": False, "error": "too_many_pages"})
            return 0
        pages, total, truncated = [], 0, False
        for page in reader.pages:
            try:
                text = page.extract_text() or ""
            except Exception as e:  # noqa: BLE001  한 페이지가 깨져도 나머지는 추출한다
                sys.stderr.write(type(e).__name__ + "\n")
                text = ""
            if total + len(text) > max_chars:
                text = text[: max(0, max_chars - total)]
                truncated = True
            pages.append(text)
            total += len(text)
            if truncated:
                pages.extend([""] * (page_count - len(pages)))   # 페이지 번호가 어긋나지 않게 빈 페이지로 채움
                break
        _emit({"ok": True, "page_count": page_count, "pages": pages, "truncated": truncated})
        return 0
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(type(e).__name__ + "\n")
        _emit({"ok": False, "error": "invalid_pdf"})
        return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
