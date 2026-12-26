/* 공개 '판단 원리' 화면. 미리 만든 예시 자료(principles-data.js)를 그리기만 합니다.
 * 매매 규칙을 계산하지 않고 통신하지 않습니다. 자료의 글자는 textContent(텍스트 노드)로만 넣습니다. */
(function () {
    'use strict';
    const data = window.PRINCIPLES_DATA;
    const Chart = window.ButlerChart;
    const LW = window.LightweightCharts;
    const detail = document.getElementById('pr-detail');
    if (!data || !detail) return;

    const STATUS = { waiting: '기다림', buying: '살 가격에 주문을 걸어 둠', holding: '보유 중', blocked: '사지 않음' };
    const OPS = { '<': '보다 작음', '≤': ' 이하', '>': '보다 큼', '≥': ' 이상', '=': '과 같음' };
    const BASIC_FILTERS = ['liquidity', 'session_edges'];
    const GHOST_LABEL = '거르개가 없었다면 여기서 샀다';
    const GROUPS = [
        ['하루 안에 사고팔기', 'm', data.methods.filter(m => m.group === 'day')],
        ['며칠 이상 들고 가기', 'm', data.methods.filter(m => m.group === 'hold')],
        ['사지 않을 이유(거르개)', 'f', data.filters],
        ['파는 이유', 'g', data.guards]
    ];
    const BY_HASH = new Map();
    GROUPS.forEach(([, kind, items]) => items.forEach(item => BY_HASH.set(kind + '-' + item.id, { kind, item })));

    let view = null;          // 지금 보는 항목 { kind, item, which, variant, rule, step, ex, chart, ... }
    let playing = null;

    function h(tag, props, ...children) {
        const e = document.createElement(tag);
        for (const [k, v] of Object.entries(props || {})) {
            if (k === 'class') e.className = v;
            else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
            else e.setAttribute(k, v);
        }
        children.flat(Infinity).forEach(c => { if (c !== null && c !== undefined && c !== false) e.append(c); });
        return e;
    }
    const sentenceText = numbers => (numbers || []).map(n => data.sentences[n]).join(' ');

    function amount(v, unit) {
        if (v === null || v === undefined) return '–';
        if (unit === '$') return Chart.money(v);
        if (unit === '주') return Chart.number(v, 0) + unit;
        return Chart.number(v) + (unit || '');
    }

    // ---- 목록과 고르기 ----
    function buildMenus() {
        const nav = document.getElementById('pr-nav');
        const select = document.getElementById('pr-select');
        GROUPS.forEach(([title, kind, items]) => {
            nav.append(h('h4', null, title), ...items.map(it => h('a', { href: '#' + kind + '-' + it.id, 'data-key': kind + '-' + it.id }, it.name)));
            select.append(h('optgroup', { label: title }, items.map(it => h('option', { value: kind + '-' + it.id }, it.name))));
        });
        select.addEventListener('change', () => { location.hash = select.value; });
        document.getElementById('pr-order-list').append(...data.order.map(o => h('li', null, h('b', null, o.title), ' ', o.text)));
        const order = document.getElementById('pr-order');
        // 주소에 항목이 적혀 있으면 그 항목을 보러 온 것이므로 접어 둡니다.
        order.open = !location.hash && window.matchMedia('(min-width: 768px)').matches;
    }

    // ---- 예시 만들기(자료 합치기) ----
    function currentExample() {
        if (view.kind !== 'm') {
            return view.rule === 'off' ? ruleOff(view.item.example) : view.item.example;
        }
        const examples = view.item.examples;
        const base = examples[view.which];
        const variants = view.item.variants;
        if (view.which !== 0 || !variants || !view.variant) return base;
        const item = variants.items[variants.order.map(k => view.variant[k]).join('|')];
        if (!item || !Object.keys(item).length) return base;
        const made = { ...base, ...item, changed: true };
        made.steps = base.steps.map((s, i) => ({ ...s, ...((item.steps || [])[i] || {}) }));
        const lines = new Map((item.lines || []).map(l => [l.key, l]));
        made.lines = base.lines.map(l => lines.get(l.key) || l);
        made.reasons = base.reasons;
        return made;
    }

    // 규칙을 끈 예: 봉은 같고 체결·결과는 without 의 것. 꺼진 규칙의 선(손절가·익절 가격)은 뺍니다.
    function ruleOff(ex) {
        const fills = ex.without.fills;
        const scenes = annotate(fills).map(f => ({ i: f.i, label: f.side === 'buy' ? '샀다' : (f.stopped ? '손절했다' : '팔았다') }));
        if (fills.length && fills[fills.length - 1].side === 'buy') scenes.push({ i: ex.bars.length - 1, label: '끝까지 들고 있음' });
        return {
            ...ex, title: '이 규칙을 껐을 때', note: '같은 가격에서 이 규칙만 끄고 다시 계산한 결과입니다.',
            fills, scenes, result: ex.without.result, lines: ex.lines.filter(l => l.key !== 'stop' && l.key !== 'target')
        };
    }

    // 판 체결에는 산 가격과 손절인지를 붙입니다.
    function annotate(fills) {
        let bought = null;
        return fills.map(f => {
            if (f.side === 'buy') { bought = f.price; return { ...f }; }
            return { ...f, bought, stopped: bought !== null && f.price < bought && sentenceText(f.reason).includes('손절') };
        });
    }

    // ---- 화면 뼈대 ----
    function seg(label, options, current, onPick) {
        const box = h('div', { class: 'pr-seg', role: 'group', 'aria-label': label });
        options.forEach(([value, text]) => box.append(h('button', {
            type: 'button', 'aria-pressed': String(value === current),
            onclick: e => {
                box.querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', String(b === e.currentTarget)));
                onPick(value);
            }
        }, text)));
        return box;
    }

    function render() {
        stopPlay();
        destroyCharts();
        const { kind, item } = view;
        const head = [h('h3', null, item.name)];
        if (kind === 'm') {
            head.push(h('p', null, item.summary), h('dl', { class: 'pr-facts' },
                [['사는 때', item.how_buy], ['파는 때', item.how_sell], ['맞는 때', item.good_when], ['안 맞는 때', item.bad_when]]
                    .map(([t, d]) => [h('dt', null, t), h('dd', null, d)])));
        } else {
            head.push(h('p', null, item.text));
        }

        const controls = kind === 'm'
            ? seg('예시 고르기', [[0, '잘된 예'], [1, '안된 예']], view.which, v => { view.which = v; view.step = null; showExample(); })
            : seg('규칙 켜고 끄기', [['on', '이 규칙을 켰을 때'], ['off', '껐을 때']], view.rule, v => { view.rule = v; showExample(); });

        const body = h('div', null);
        const section = h('section', { class: 'pr-section', 'aria-label': '예시' }, h('h4', null, '예시'), controls, body);
        detail.replaceChildren(...head, section);
        view.body = body;

        if (kind === 'm') {
            detail.append(h('section', { class: 'pr-section' }, h('h4', null, '계산식'),
                h('ul', { class: 'pr-formula' }, item.formula.map(f => h('li', null, f)))), paramTable(item.params));
        }
        showExample();
    }

    function paramTable(params) {
        const value = (p, v) => p.kind === 'bool' ? (v ? '켬' : '끔') : (typeof v === 'number' ? Chart.number(v, 4) : String(v)) + (p.unit || '');
        const rows = params.map(p => h('tr', null,
            h('td', { class: 'pr-name', 'data-label': '이름' }, p.label),
            h('td', { 'data-label': '기본값' }, value(p, p.default)),
            h('td', { 'data-label': '범위' }, p.min === undefined || p.max === undefined || p.kind === 'bool' ? '' : value(p, p.min) + ' ~ ' + value(p, p.max)),
            h('td', { 'data-label': '뜻' }, p.help)));
        return h('section', { class: 'pr-section' }, h('h4', null, '설정값'),
            h('table', { class: 'pr-table' },
                h('thead', null, h('tr', null, ['이름', '기본값', '범위', '뜻'].map(t => h('th', { scope: 'col' }, t)))),
                h('tbody', null, rows)));
    }

    function variantPicker() {
        const variants = view.item.variants;
        const names = { n: '살 때 N', m: '팔 때 M', stop: '손절' };
        return h('div', null,
            h('div', { class: 'pr-small', style: 'margin-top:12px' }, '설정값 바꿔 보기 (미리 계산해 둔 값 중에서 고릅니다)'),
            h('div', { class: 'pr-variants' }, variants.order.map(k => h('div', { class: 'pr-variant' }, h('span', null, names[k]),
                seg(names[k], variants[k].map(v => [v, v + '%']), view.variant[k], v => { view.variant[k] = v; showExample(); })))));
    }

    // ---- 예시 영역 ----
    function showExample() {
        // 다시 그려도 키보드 초점이 같은 단추에 남게 자리를 기억합니다.
        const focusable = () => Array.from(view.body.querySelectorAll('button, input, summary'));
        const focused = focusable().indexOf(document.activeElement);
        stopPlay();
        destroyCharts();
        const ex = currentExample();
        view.ex = ex;
        if (view.step === null || view.step === undefined || view.step >= ex.bars.length) {
            const first = ex.scenes[0];
            view.step = first ? first.i : 0;
        }
        const hasPicker = view.kind === 'm' && view.which === 0 && view.item.variants;
        const top = [h('h4', { style: 'margin-top:14px' }, ex.changed ? '같은 날, 설정값을 바꾼 결과' : ex.title),
            h('p', { class: 'pr-muted' }, ex.changed ? '미리 계산해 둔 결과입니다. 값에 따라 손해가 나기도 합니다.' : ex.note)];
        if (hasPicker) top.push(variantPicker());
        top.push(h('p', { class: 'pr-result' }, resultLine(ex)));
        const units = ex.unit === '일봉' ? '가격 단위는 달러입니다.' : '가격 단위는 달러, 시각은 한국 시간입니다.';
        top.push(h('p', { class: 'pr-small' }, (view.kind === 'm' ? '봇의 결과는 수수료와 체결 오차를 뺀 값입니다. ' : '') + units));

        const readout = h('div', { class: 'pr-readout' });
        const key = legend(ex);
        const main = chartBox('가격 차트. 아래 시간 막대와 표로 같은 내용을 볼 수 있습니다.', false);
        const left = h('div', { class: 'pr-left' }, key.box, readout, main.box);
        let sub = null, subText = null;
        if (ex.sub) {
            sub = chartBox(ex.sub.name + ' 차트', true);
            subText = h('div', { class: 'pr-small', style: 'margin-top:8px' });
            left.append(subText, sub.box);
        }

        const range = h('input', { type: 'range', min: '0', max: String(ex.bars.length - 1), step: '1', 'aria-label': '시각 고르기' });
        range.addEventListener('input', () => { stopPlay(); setStep(+range.value); });
        const playButton = h('button', { type: 'button', class: 'pr-btn', onclick: togglePlay }, '재생');
        const chips = h('div', { class: 'pr-chips' }, ex.scenes.map(s => h('button', {
            type: 'button', class: 'pr-btn', 'data-i': String(s.i), onclick: () => { stopPlay(); setStep(s.i); }
        }, ex.bars[s.i][0] + ' ' + s.label)));
        left.append(
            h('div', { class: 'pr-scrub' },
                h('button', { type: 'button', class: 'pr-btn', 'aria-label': '앞 봉', onclick: () => { stopPlay(); setStep(view.step - 1); } }, '◀'),
                range,
                h('button', { type: 'button', class: 'pr-btn', 'aria-label': '다음 봉', onclick: () => { stopPlay(); setStep(view.step + 1); } }, '▶'),
                playButton),
            h('div', { class: 'pr-small', style: 'margin:10px 0 6px' }, '주요 장면으로 이동'),
            chips);

        const wrap = h('div', { class: 'pr-moment-wrap' });
        view.body.replaceChildren(...top, h('div', { class: 'pr-example' }, left, wrap, barTable(ex)));
        Object.assign(view, { range, playButton, chips, readout, legendValues: key.values, subText, main, sub, wrap, moment: null, hover: null });

        if (view.kind !== 'm' && view.rule === 'off') {
            wrap.append(fillList(ex));
        } else {
            view.moment = momentNodes(true);
            wrap.append(view.moment.root);
        }
        drawCharts();
        lockHeights();
        setStep(view.step);
        const again = focused >= 0 ? focusable()[focused] : null;
        if (again) again.focus({ preventScroll: true });
    }

    function resultLine(ex) {
        const p = v => Chart.pct(v, 1);
        if (view.kind === 'm') return '이 예에서 봇은 ' + p(ex.result.profit_pct) + ', 처음부터 들고 있었다면 ' + p(ex.result.hold_pct) + '.';
        const on = view.item.example.result.profit_pct, off = view.item.example.without.result.profit_pct;
        if (view.kind === 'g') return '이 규칙을 켜면 ' + p(on) + ', 끄면 ' + p(off) + '.';
        return view.rule === 'on'
            ? '봇은 사지 않았습니다. 이 규칙이 없었다면 ' + p(off) + '.'
            : '이 규칙을 끄면 봇이 사서 ' + p(off) + '. 켜면 사지 않습니다.';
    }

    function lineStyle(line, index, colors) {
        if (line.key === 'stop') return { color: colors.hold, dashed: true };
        return { color: [colors.line1, colors.line2, colors.line3][index % 3], dashed: false };
    }

    // 범례 항목마다 값 자리를 둡니다. 값은 paintValues 가 채웁니다.
    function legend(ex) {
        const colors = Chart.colors();
        const values = [];
        const items = ex.lines.map((line, n) => {
            const style = lineStyle(line, n, colors);
            const mark = h('i');
            mark.style.borderTopColor = style.color;
            if (style.dashed) mark.style.borderTopStyle = 'dashed';
            const value = h('b', { class: 'tr-num' });
            values.push(value);
            return h('span', null, mark, line.name + ' ', value);
        });
        const done = annotate(ex.fills);
        const box = h('div', { class: 'pr-legend' }, items,
            done.some(f => f.side === 'buy') ? h('span', null, '▲ 샀다') : null,
            done.some(f => f.side === 'sell' && !f.stopped) ? h('span', null, '▼ 팔았다') : null,
            done.some(f => f.stopped) ? h('span', null, '▼ 손절') : null,
            view.kind === 'f' && view.rule === 'on' ? h('span', null, '△ 거르개가 없었다면 산 곳') : null);
        return { box, values };
    }

    function barTable(ex) {
        const box = h('details', { class: 'pr-bars' }, h('summary', null, '모든 봉의 값을 표로 보기'));
        box.addEventListener('toggle', () => {
            if (!box.open || box.querySelector('table')) return;
            const heads = ['시각', '시작', '가장 높음', '가장 낮음', '끝', '거래량', ...ex.lines.map(l => l.name)];
            if (ex.sub) heads.push(ex.sub.name);
            const rows = ex.bars.map((bar, i) => {
                const cells = [bar[0], ...bar.slice(1, 5).map(v => Chart.money(v)), Chart.number(bar[5], 0),
                    ...ex.lines.map(l => Chart.money(l.values[i]))];
                if (ex.sub) cells.push(Chart.number(ex.sub.values[i]));
                return h('tr', null, cells.map((c, n) => h('td', { 'data-label': heads[n] }, c)));
            });
            box.append(h('div', { style: 'max-height:360px;overflow:auto', tabindex: '0' },
                h('table', { class: 'pr-table' }, h('thead', null, h('tr', null, heads.map(t => h('th', { scope: 'col' }, t)))), h('tbody', null, rows))));
        });
        return box;
    }

    // ---- 그 순간 ----
    // 규칙을 껐을 때는 켠 상태의 판단 대신 산 곳·판 곳을 차례로 보여 줍니다.
    function fillList(ex) {
        const rows = annotate(ex.fills).map(f => h('li', null,
            h('b', { class: 'tr-num' }, ex.bars[f.i][0] + ' · ' + (f.side === 'buy' ? '산 가격 ' : '판 가격 ') + Chart.money(f.price)),
            h('div', { class: 'pr-small' }, '까닭: ' + sentenceText(f.reason))));
        const open = ex.fills.length && ex.fills[ex.fills.length - 1].side === 'buy';
        return h('div', { class: 'pr-moment' }, h('h4', null, '산 곳과 판 곳'), h('ul', { class: 'pr-fills' }, rows),
            open ? h('p', { class: 'pr-small' }, '끝까지 팔지 않아 마지막 가격으로 계산했습니다.') : null);
    }

    function momentNodes(live) {
        const nodes = {
            when: h('div', { class: 'pr-when' }),
            done: h('div', { class: 'pr-done' }),
            sentence: h('p', live ? { class: 'pr-sentence', 'aria-live': 'polite' } : { class: 'pr-sentence' }),
            ruler: h('div'),
            list: h('ul', { class: 'pr-checks' })
        };
        const featured = view.kind === 'f' && BASIC_FILTERS.includes(view.item.id);
        const checks = h('details', null, h('summary', null, '조건 목록 (위에서부터 차례로)'), nodes.list,
            featured ? null : h('p', { class: 'pr-small' }, '거래대금과 장 시작·끝 거르개는 막았을 때만 적습니다.'));
        checks.open = view.checksOpen !== false;
        if (live) checks.addEventListener('toggle', () => { view.checksOpen = checks.open; });
        nodes.root = h('div', { class: 'pr-moment' }, nodes.when, nodes.done,
            h('div', { class: 'pr-small' }, '이 봉이 끝난 뒤의 판단'), nodes.sentence, nodes.ruler, checks);
        return nodes;
    }

    function paintMoment(nodes, i) {
        const ex = view.ex, step = ex.steps[i], bar = ex.bars[i];
        nodes.when.textContent = bar[0] + (ex.unit === '일봉' ? ' 장이 끝난 뒤' : ' 봉까지 보고 판단') + (STATUS[step.s] ? ' · ' + STATUS[step.s] : '');
        const deals = annotate(ex.fills).filter(f => f.i === i).map(f => h('div', { class: 'pr-deal' },
            h('b', { class: 'tr-num' }, f.side === 'buy' ? '샀습니다. 산 가격 ' + Chart.money(f.price)
                : '팔았습니다. 판 가격 ' + Chart.money(f.price) + (f.bought ? ' (산 가격보다 ' + Chart.pct((f.price / f.bought - 1) * 100) + ')' : '')),
            h('div', null, '까닭: ' + sentenceText(f.reason))));
        nodes.done.replaceChildren(...(deals.length ? deals : [h('div', null, '이 봉에서는 사고팔지 않았습니다.')]));
        const text = sentenceText(ex.reasons[step.r]);
        if (nodes.sentence.textContent !== text) nodes.sentence.textContent = text;
        const v = step.v || {};
        const holding = v.entry !== undefined && v.entry !== null;
        window.ButlerPriceRuler.render(nodes.ruler, holding
            ? { current: bar[4], entry: v.entry, target: v.target, stop: v.stop }
            : { current: bar[4], buy: v.buy });
        const defs = view.item.check_defs;
        let blocked = false;
        const rows = (step.c || []).map(([no, value, target, ok]) => {
            const [name, op, unit] = defs[no];
            const unknown = value === null || target === null;
            const state = unknown ? '– 해당 없음' : (ok ? '✓ 통과' : (step.s === 'holding' ? '✕ 아직' : '✕ 막힘'));
            const first = !unknown && !ok && !blocked;
            if (first) blocked = true;
            return h('li', first ? { class: 'is-first-block' } : null, h('span', null, state),
                h('span', null, name, h('small', null, '현재 ' + amount(value, unit) + ' · 기준 ' + amount(target, unit) + (OPS[op] || ''))));
        });
        if (!rows.length) rows.push(h('li', null, h('span', null, '–'), h('span', null, '이 순간에 따진 조건이 없습니다.')));
        nodes.list.replaceChildren(...rows);
    }

    // 범례의 값, 봉의 값, 보조 지표의 값. 마우스를 올린 봉 또는 고른 봉의 것입니다.
    function paintValues(i) {
        const ex = view.ex, b = ex.bars[i];
        ex.lines.forEach((l, n) => { view.legendValues[n].textContent = Chart.money(l.values[i]); });
        view.readout.textContent = [b[0], '시작 ' + Chart.money(b[1]), '높음 ' + Chart.money(b[2]), '낮음 ' + Chart.money(b[3]),
            '끝 ' + Chart.money(b[4]), '거래량 ' + Chart.number(b[5], 0)].join(' · ');
        if (view.subText) {
            view.subText.textContent = ex.sub.name + ' ' + Chart.number(ex.sub.values[i]) + '. 점선은 기준값 ' + Chart.number(ex.sub.guide) + '. ' + ex.sub.note;
        }
    }

    // 시각을 바꿔도 차트와 아래 내용이 움직이지 않게, 모든 시각 중 가장 긴 높이를 잡아 둡니다.
    function lockHeights() {
        const count = view.ex.bars.length;
        const live = view.moment;
        const parts = ['when', 'done', 'sentence', 'ruler', 'list'];
        const values = [view.legendValues.length ? view.legendValues[0].closest('.pr-legend') : null, view.readout, view.subText].filter(Boolean);
        let probe = null;
        if (live) {
            probe = momentNodes(false);
            probe.root.classList.add('pr-probe');
            probe.root.querySelector('details').open = true;
            probe.root.setAttribute('aria-hidden', 'true');
            probe.root.setAttribute('inert', '');
            view.wrap.append(probe.root);
            parts.forEach(k => { live[k].style.minHeight = ''; });
        }
        values.forEach(e => { e.style.minHeight = ''; });
        const max = Object.fromEntries(parts.map(k => [k, 0]));
        const heights = values.map(() => 0);
        for (let i = 0; i < count; i++) {
            paintValues(i);
            values.forEach((e, n) => { heights[n] = Math.max(heights[n], e.offsetHeight); });
            if (!probe) continue;
            paintMoment(probe, i);
            parts.forEach(k => { max[k] = Math.max(max[k], probe[k].offsetHeight); });
        }
        values.forEach((e, n) => { e.style.minHeight = heights[n] + 'px'; });
        if (probe) {
            probe.root.remove();
            parts.forEach(k => { live[k].style.minHeight = max[k] + 'px'; });
        }
    }

    function setStep(i) {
        const last = view.ex.bars.length - 1;
        view.step = Math.max(0, Math.min(last, i));
        view.hover = null;
        view.range.value = String(view.step);
        view.range.setAttribute('aria-valuetext', view.ex.bars[view.step][0]);
        paintValues(view.step);
        if (view.moment) paintMoment(view.moment, view.step);
        let current = null;
        view.chips.querySelectorAll('button').forEach(b => {
            const on = +b.dataset.i === view.step;
            b.setAttribute('aria-current', String(on));
            if (on && !current) current = b;
        });
        // 한 줄로 미는 장면 단추에서 고른 것이 보이게, 그 줄만 옆으로 움직입니다.
        if (current) view.chips.scrollLeft = current.offsetLeft - (view.chips.clientWidth - current.offsetWidth) / 2;
        placeOverlays();
    }

    // ---- 재생 ----
    function stopPlay() {
        if (!playing) return;
        clearInterval(playing);
        playing = null;
        if (view && view.playButton) view.playButton.textContent = '재생';
        if (view && view.moment) view.moment.sentence.setAttribute('aria-live', 'polite');
    }
    function togglePlay() {
        if (playing) { stopPlay(); return; }
        if (view.step >= view.ex.bars.length - 1) setStep(0);
        view.playButton.textContent = '멈춤';
        if (view.moment) view.moment.sentence.setAttribute('aria-live', 'off');   // 봉마다 읽지 않게
        playing = setInterval(() => {
            if (view.step >= view.ex.bars.length - 1) { stopPlay(); return; }
            setStep(view.step + 1);
        }, 450);
    }

    // ---- 차트 ----
    function chartBox(label, isSub) {
        const host = h('div', { class: 'pr-chart-host' });
        const overlay = h('div', { class: 'pr-overlay', 'aria-hidden': 'true' });
        const box = h('div', { class: 'pr-chart' + (isSub ? ' is-sub' : ''), role: 'group', 'aria-label': label }, host, overlay);
        return { box, host, overlay, chart: null, series: null, observer: null };
    }

    function destroyCharts() {
        if (!view) return;
        [view.main, view.sub].forEach(c => {
            if (!c || !c.chart) return;
            if (c.observer) c.observer.disconnect();
            c.chart.remove();
            c.chart = null;
        });
    }

    // 값이 없는 곳과 거래일이 바뀌는 곳에서는 선을 잇지 않습니다(이어진 구간마다 따로 그림).
    function addRuns(chart, values, breakAt, options) {
        let run = [];
        let firstSeries = null;
        const flush = () => {
            if (!run.length) return;
            const series = chart.addSeries(LW.LineSeries, { ...options, pointMarkersVisible: run.length === 1 });
            series.setData(run);
            firstSeries = firstSeries || series;
            run = [];
        };
        values.forEach((v, i) => {
            if (i === breakAt) flush();
            if (v === null || v === undefined) flush();
            else run.push({ time: i, value: v });
        });
        flush();
        return firstSeries;
    }

    function fillMarkers(ex, colors) {
        return annotate(ex.fills).map(f => f.side === 'buy'
            ? { time: f.i, position: 'belowBar', shape: 'arrowUp', color: colors.upMark, text: '샀다' }
            : { time: f.i, position: 'aboveBar', shape: 'arrowDown', color: colors.downMark, text: f.stopped ? '손절' : '팔았다' });
    }

    function makeChart(target, ex) {
        const label = t => (ex.bars[t] ? ex.bars[t][0] : '');
        const chart = LW.createChart(target.host, Chart.options({
            width: target.host.clientWidth,
            height: target.host.clientHeight,
            localization: { locale: 'ko-KR', timeFormatter: label },
            timeScale: { borderColor: Chart.colors().border, tickMarkFormatter: label, tickMarkMaxCharacterLength: 11, minBarSpacing: 0.5 }
        }));
        // 마우스를 올리면 값만 바꿔 보여 주고, 시각을 고르는 것은 눌렀을 때만 합니다.
        chart.subscribeCrosshairMove(p => {
            const at = p.point && typeof p.time === 'number' && ex.bars[p.time] ? p.time : null;
            if (at === view.hover) return;
            view.hover = at;
            paintValues(at === null ? view.step : at);
        });
        chart.subscribeClick(p => {
            if (typeof p.time !== 'number') return;
            stopPlay();
            setStep(p.time);
        });
        target.chart = chart;
        if (window.ResizeObserver) {
            target.observer = new ResizeObserver(() => {
                if (!target.chart) return;
                chart.resize(target.host.clientWidth, target.host.clientHeight);
                chart.timeScale().fitContent();
                requestAnimationFrame(placeOverlays);
            });
            target.observer.observe(target.host);
        }
        return chart;
    }

    function drawCharts() {
        const ex = view.ex, colors = Chart.colors();
        const nextDay = ex.bars.findIndex(b => String(b[0]).startsWith('다음 날'));
        view.dayAt = nextDay;

        const chart = makeChart(view.main, ex);
        const candles = chart.addSeries(LW.CandlestickSeries, Chart.candleOptions());
        candles.setData(ex.bars.map((b, i) => ({ time: i, open: b[1], high: b[2], low: b[3], close: b[4] })));
        ex.lines.forEach((line, n) => {
            const style = lineStyle(line, n, colors);
            addRuns(chart, line.values, nextDay, {
                color: style.color, lineWidth: 2, lineStyle: style.dashed ? LW.LineStyle.Dashed : LW.LineStyle.Solid,
                priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false
            });
        });
        LW.createSeriesMarkers(candles, fillMarkers(ex, colors));
        view.main.series = candles;
        chart.timeScale().fitContent();

        if (view.sub) {
            const small = makeChart(view.sub, ex);
            // 값이 없는 앞부분도 위 차트와 가로 위치가 맞도록, 모든 시각을 먼저 깔아 둡니다.
            small.addSeries(LW.LineSeries, { priceLineVisible: false, lastValueVisible: false }).setData(ex.bars.map((b, i) => ({ time: i })));
            // 기준값 선이 항상 보이도록 세로 범위에 기준값을 넣습니다.
            const withGuide = original => {
                const info = original();
                if (info && info.priceRange) {
                    info.priceRange.minValue = Math.min(info.priceRange.minValue, ex.sub.guide);
                    info.priceRange.maxValue = Math.max(info.priceRange.maxValue, ex.sub.guide);
                }
                return info;
            };
            const first = addRuns(small, ex.sub.values, nextDay, {
                autoscaleInfoProvider: withGuide,
                color: colors.line1, lineWidth: 2, priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: false
            });
            if (first) first.createPriceLine({ price: ex.sub.guide, color: colors.hold, lineWidth: 1, lineStyle: LW.LineStyle.Dashed, axisLabelVisible: true, title: '' });
            small.timeScale().fitContent();
        }
        requestAnimationFrame(() => requestAnimationFrame(placeOverlays));
    }

    function placeOverlays() {
        if (!view || !view.ex) return;
        [view.main, view.sub].forEach(target => {
            if (!target || !target.chart) return;
            const scale = target.chart.timeScale();
            const nodes = [];
            const place = (className, x) => {
                const e = h('div', { class: className });
                e.style.left = x + 'px';
                nodes.push(e);
                return e;
            };
            const at = scale.timeToCoordinate(view.step);
            if (at !== null) place('pr-cursor', at);
            if (view.dayAt > 0) {
                const a = scale.timeToCoordinate(view.dayAt - 1), b = scale.timeToCoordinate(view.dayAt);
                if (a !== null && b !== null) place('pr-daymark', (a + b) / 2).append(h('span', null, '다음 날'));
            }
            if (target === view.main && view.kind === 'f' && view.rule === 'on') {
                view.ex.scenes.filter(s => s.label === GHOST_LABEL).forEach(s => {
                    const x = scale.timeToCoordinate(s.i), y = target.series.priceToCoordinate(view.ex.bars[s.i][3]);
                    if (x === null || y === null) return;
                    const mark = place('pr-ghost', x);
                    mark.style.top = (y + 4) + 'px';
                    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
                    svg.setAttribute('viewBox', '0 0 14 13');
                    const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
                    path.setAttribute('d', 'M7 1.5 L13 11.5 H1 Z');
                    path.setAttribute('fill', 'none');
                    path.setAttribute('stroke-width', '2');
                    path.style.stroke = 'var(--tr-up-mark)';
                    svg.append(path);
                    mark.append(svg);
                });
            }
            target.overlay.replaceChildren(...nodes);
        });
    }

    // ---- 주소(#m-…, #f-…, #g-…) ----
    function open() {
        let key = location.hash.slice(1);
        if (!BY_HASH.has(key)) key = 'm-' + GROUPS[0][2][0].id;
        stopPlay();
        destroyCharts();
        const { kind, item } = BY_HASH.get(key);
        view = { kind, item, which: 0, rule: 'on', step: null, variant: null };
        if (kind === 'm' && item.variants) {
            item.variants.order = ['n', 'm', 'stop'];
            const byKey = Object.fromEntries(item.params.map(p => [p.key, p.default]));
            const pick = (list, value) => list.includes(value) ? value : list[Math.floor(list.length / 2)];
            view.variant = {
                n: pick(item.variants.n, byKey.n_pct), m: pick(item.variants.m, byKey.m_pct),
                stop: pick(item.variants.stop, 3)
            };
        }
        document.getElementById('pr-select').value = key;
        document.querySelectorAll('#pr-nav a').forEach(a => a.setAttribute('aria-current', String(a.dataset.key === key)));
        render();
    }

    buildMenus();
    open();
    window.addEventListener('hashchange', () => {
        open();
        // 아래쪽을 보다가 다른 항목을 고르면 설명의 처음으로 올려 줍니다.
        if (detail.getBoundingClientRect().top < 0) detail.scrollIntoView();
    });
    document.addEventListener('visibilitychange', () => { if (document.hidden) stopPlay(); });
    window.addEventListener('pagehide', stopPlay);
    Chart.onThemeChange(() => showExample());

    let width = detail.clientWidth, timer = null;
    window.addEventListener('resize', () => {
        clearTimeout(timer);
        timer = setTimeout(() => {
            if (detail.clientWidth === width) return;
            width = detail.clientWidth;
            lockHeights();
            setStep(view.step);
        }, 200);
    });
})();
