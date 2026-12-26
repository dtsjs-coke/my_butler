"""공개 '판단 원리' 페이지 (설계 11장, ADR-0023).

로그인 없이 열립니다. 고정된 틀 하나만 그리며 설정·시세·세션을 읽지 않고, 틀에 값을 넘기지 않습니다.
이 모듈은 Flask 만 import 합니다. 예시 자료는 scripts/build_principles_data.py 가 미리 만든 파일입니다.
"""
from flask import Blueprint, render_template

principles_bp = Blueprint("principles", __name__)


@principles_bp.route("/principles")
def principles_page():
    return render_template("principles.html")
