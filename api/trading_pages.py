"""새 주식 화면 (설계 12.1장). 백테스트, 가상 계좌, 실거래, 도움말. 로그인하지 않았으면 로그인 화면으로 보냅니다."""
from flask import Blueprint, render_template

from api.auth import page_login_required

trading_pages_bp = Blueprint("trading_pages", __name__)


@trading_pages_bp.route("/vwap/lab")
@page_login_required
def lab_page():
    return render_template("trading_lab.html")


@trading_pages_bp.route("/vwap/paper")
@page_login_required
def paper_page():
    return render_template("trading_paper.html")


@trading_pages_bp.route("/vwap/real")
@page_login_required
def real_page():
    return render_template("trading_real.html")


@trading_pages_bp.route("/vwap/help")
@page_login_required
def help_page():
    return render_template("trading_help.html")
