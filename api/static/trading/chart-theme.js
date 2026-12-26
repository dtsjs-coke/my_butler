/* 주식 화면 공용: 숫자 형식, lightweight-charts 색·옵션, 테마 전환 알림. trading.css 의 색 변수를 읽습니다.
 *
 * ButlerChart.money(1234.5)          "$1,234.50"   money(1234, 'KRW') "1,234원"   값이 없으면 "–"
 *                                    10만 달러부터는 센트를 빼고, 1달러 미만은 소수 4자리까지 보입니다.
 * ButlerChart.pct(1.236)             "+1.24%"      (부호 필수, 빼기는 −). pct(v, 1) 은 소수 1자리
 * ButlerChart.number(12345.6)        "12,345.6"
 * ButlerChart.colors()               지금 테마의 색 { up, down, upMark, downMark, line1, line2, line3, hold, fg, muted, border, grid }
 * ButlerChart.options(extra)         createChart 에 넘길 옵션(출처 표시 켬, 끌기·확대 끔)
 * ButlerChart.candleOptions()        CandlestickSeries 옵션
 * ButlerChart.onThemeChange(fn)      테마가 바뀌면 fn 을 부릅니다. 돌려받은 함수를 부르면 그만둡니다.
 *                                    차트는 색을 다시 적용하거나 새로 그려야 합니다.
 */
(function () {
    'use strict';
    const has = v => typeof v === 'number' && isFinite(v);
    const fixed = (v, digits) => Math.abs(v).toLocaleString('en-US', { minimumFractionDigits: digits, maximumFractionDigits: digits });
    const signOf = (v, shown) => v < 0 && /[1-9]/.test(shown) ? '−' : '';

    function money(v, currency) {
        if (!has(v)) return '–';
        if (currency === 'KRW') { const s = fixed(v, 0); return signOf(v, s) + s + '원'; }
        const size = Math.abs(v);
        const s = size >= 100000 ? fixed(v, 0) : size >= 1 ? fixed(v, 2)
            : size.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 4 });
        return signOf(v, s) + '$' + s;
    }
    function pct(v, digits) {
        if (!has(v)) return '–';
        const s = fixed(v, digits === undefined ? 2 : digits);
        const nonzero = /[1-9]/.test(s);
        return (nonzero ? (v < 0 ? '−' : '+') : '') + s + '%';
    }
    function number(v, digits) {
        if (!has(v)) return '–';
        const s = Math.abs(v).toLocaleString('en-US', { maximumFractionDigits: digits === undefined ? 2 : digits });
        return signOf(v, s) + s;
    }

    function colors() {
        const style = getComputedStyle(document.documentElement);
        const get = name => style.getPropertyValue('--tr-' + name).trim();
        return {
            up: get('up'), down: get('down'), upMark: get('up-mark'), downMark: get('down-mark'),
            line1: get('line1'), line2: get('line2'), line3: get('line3'), hold: get('hold'),
            fg: get('fg'), muted: get('muted'), border: get('border'), grid: get('grid')
        };
    }

    function options(extra) {
        const c = colors();
        return Object.assign({
            layout: { background: { type: 'solid', color: 'transparent' }, textColor: c.muted, fontSize: 12, attributionLogo: true },
            grid: { vertLines: { color: c.grid }, horzLines: { color: c.grid } },
            rightPriceScale: { borderColor: c.border, minimumWidth: 64, entireTextOnly: true },
            timeScale: { borderColor: c.border },
            handleScroll: false,
            handleScale: false
        }, extra || {});
    }

    function candleOptions() {
        const c = colors();
        return {
            upColor: c.upMark, downColor: c.downMark, borderUpColor: c.upMark, borderDownColor: c.downMark,
            wickUpColor: c.upMark, wickDownColor: c.downMark, priceLineVisible: false, lastValueVisible: false
        };
    }

    function onThemeChange(fn) {
        let dark = document.documentElement.classList.contains('dark');
        const observer = new MutationObserver(() => {
            const now = document.documentElement.classList.contains('dark');
            if (now !== dark) { dark = now; fn(); }
        });
        observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class'] });
        return () => observer.disconnect();
    }

    window.ButlerChart = { money, pct, number, colors, options, candleOptions, onThemeChange };
})();
