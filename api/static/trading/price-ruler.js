/* 가격 자: 지금 가격이 살 가격·산 가격·팔 가격·손절가 사이 어디인지 한 줄로 보여 줍니다. trading.css 가 필요합니다.
 *
 * ButlerPriceRuler.render(element, { current, buy, entry, target, stop }, { currency: 'USD' })
 *   - 없는 값은 null/생략. 산 가격(entry)이 있으면 보유 중, 없으면 기다림입니다.
 *   - 같은 element 에 다시 부르면 새 값으로 다시 그리고, 폭이 바뀌면 스스로 다시 그립니다.
 *   - chart-theme.js 를 먼저 불러와야 합니다(가격·비율 형식).
 */
(function () {
    'use strict';
    // 앞에 있을수록 이름표 자리를 먼저 차지합니다.
    const PRIORITY = [['current', '지금'], ['target', '팔 가격'], ['stop', '손절'], ['entry', '산 가격'], ['buy', '살 가격']];
    const TEXT_ORDER = ['stop', 'buy', 'entry', 'current', 'target'];
    const NAMES = Object.fromEntries(PRIORITY);
    const MIN_GAP = 60, HALF = 32;
    const saved = new WeakMap();

    const has = v => typeof v === 'number' && isFinite(v);

    function node(tag, className, parent, text) {
        const e = document.createElement(tag);
        e.className = className;
        if (text !== undefined) e.textContent = text;
        if (parent) parent.appendChild(e);
        return e;
    }

    function sentence(values, money) {
        const pct = window.ButlerChart.pct;
        return TEXT_ORDER.filter(k => has(values[k])).map(k => {
            let text = NAMES[k] + ' ' + money(values[k]);
            // 손절 폭은 산 가격에서, 팔 가격·살 가격까지 남은 폭은 지금 가격에서 잽니다.
            const base = k === 'stop' ? values.entry : (k === 'target' || k === 'buy' ? values.current : null);
            if (has(base) && base) text += ' (' + pct((values[k] / base - 1) * 100) + ')';
            return text;
        }).join(', ');
    }

    function draw(element) {
        const state = saved.get(element);
        const values = state.values;
        const money = v => window.ButlerChart.money(v, state.currency);
        const width = element.clientWidth || 280;
        state.width = element.clientWidth;

        const plot = node('div', 'tr-ruler-plot', null);
        const text = node('div', 'tr-ruler-text', null, sentence(values, money));
        const shown = PRIORITY.filter(([k]) => has(values[k]));
        const numbers = shown.map(([k]) => values[k]);
        const low = Math.min(...numbers), high = Math.max(...numbers);
        const x = v => high === low ? width / 2 : 8 + (width - 16) * (v - low) / (high - low);

        node('div', 'tr-ruler-line', plot);
        if (has(values.entry) && has(values.current)) {
            const a = x(values.entry), b = x(values.current);
            const span = node('div', 'tr-ruler-span ' + (values.current >= values.entry ? 'is-up' : 'is-down'), plot);
            span.style.left = Math.min(a, b) + 'px';
            span.style.width = Math.abs(a - b) + 'px';
        }
        const placed = [];
        shown.forEach(([k, name]) => {
            const at = x(values[k]);
            node('div', k === 'current' ? 'tr-ruler-now' : 'tr-ruler-tick', plot).style.left = at + 'px';
            const center = Math.max(HALF, Math.min(width - HALF, at));
            if (placed.some(p => Math.abs(p - center) < MIN_GAP)) return;
            placed.push(center);
            const label = node('div', 'tr-ruler-label', plot, name);
            node('b', '', label, money(values[k]));
            label.style.left = center + 'px';
        });

        element.setAttribute('role', 'img');
        element.setAttribute('aria-label', text.textContent);
        element.replaceChildren(plot, text);
    }

    window.ButlerPriceRuler = {
        render(element, values, options) {
            let state = saved.get(element);
            if (!state) {
                state = {};
                saved.set(element, state);
                if (window.ResizeObserver) {
                    new ResizeObserver(() => { if (element.clientWidth !== state.width) draw(element); }).observe(element);
                }
            }
            state.values = values;
            state.currency = (options && options.currency) || 'USD';
            draw(element);
        }
    };
})();
