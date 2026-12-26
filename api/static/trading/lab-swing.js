/* 백테스트 화면의 사팔사팔 탭. lab.js 뒤에 불러옵니다. */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Charts = window.ButlerCharts;
    const Lab = window.ButlerLab;
    const { el, api } = Trade;
    const $ = id => document.getElementById('sw-' + id);

    const RANGES = { '6m': 6, '1y': 12, '3y': 36, '5y': 60 };
    const COSTS = { 'cost-fee-buy': 'fee_buy_pct', 'cost-fee-sell': 'fee_sell_pct', 'cost-tax': 'tax_sell_pct',
        'cost-slip': 'slippage_side_pct', 'cost-buffer': 'limit_fill_buffer_pct' };
    // 화면 칸 이름 → 기억하는 이름
    const TEXTS = { price: 'price', amount: 'amount', qty: 'qty', up: 'up', down: 'down', 'runaway-days': 'runawayDays',
        'runaway-pct': 'runawayPct', stop: 'stop', cash: 'cash', tax: 'tax', ups: 'ups', downs: 'downs',
        'cost-fee-buy': 'costFeeBuy', 'cost-fee-sell': 'costFeeSell', 'cost-tax': 'costTax', 'cost-slip': 'costSlip', 'cost-buffer': 'costBuffer' };
    const SELECTS = { ratio: 'ratio', runaway: 'runaway', 'stop-mode': 'stopMode', 'after-stop': 'afterStop' };
    const EXAMPLE = {
        market: 'US', symbol: 'QQQ', name: 'QQQ', range: '1y', from: '', to: '', date: '',
        priceMode: 'close', price: '', sizeMode: 'amount', amount: '10,000', qty: '', mode: 'rules',
        up: '5', ratio: '100', down: '5', runaway: 'wait', runawayDays: '20', runawayPct: '5',
        stopMode: 'none', stop: '10', afterStop: 'end', actions: [], cash: '10,000',
        bar: '1d', fractional: true, reinvest: false, tax: '', ups: '2, 3, 5, 7, 10', downs: '2, 3, 5, 7, 10',
        costFeeBuy: '', costFeeSell: '', costTax: '', costSlip: '', costBuffer: ''
    };
    const CASH = { US: '10,000', KR: '10,000,000' };      // 시장을 바꾸면 돈 단위가 바뀌므로 이 금액으로 다시 채웁니다
    const validAction = a => a && Lab.isDay(a.date) && (a.side === 'BUY' || a.side === 'SELL')
        && (a.price === null || typeof a.price === 'number') && [25, 50, 75, 100].includes(a.ratio_pct);
    const store = Lab.remember('trading.lab.swing', EXAMPLE, s =>
        ['US', 'KR'].includes(s.market) && Trade.symbolRe[s.market].test(s.symbol)
        && ['6m', '1y', '3y', '5y', 'custom'].includes(s.range) && ['close', 'manual'].includes(s.priceMode)
        && ['amount', 'qty'].includes(s.sizeMode) && ['rules', 'manual'].includes(s.mode) && ['1d', '5m'].includes(s.bar)
        && ['25', '50', '75', '100'].includes(s.ratio) && ['wait', 'days', 'above_pct'].includes(s.runaway)
        && ['none', 'pct'].includes(s.stopMode) && ['end', 'rebuy'].includes(s.afterStop)
        && s.actions.length <= 200 && s.actions.every(validAction));

    const stock = { market: 'US', symbol: 'QQQ', name: 'QQQ' };
    let actions = [];
    let date = '';
    let bars = [];
    let barsKey = '';            // 지금 차트에 있는 종목·기간
    let barsSeq = 0;
    let chart = null;
    let market, range, priceMode, sizeMode, mode, bar, picker, runner, gridRunner;
    let shown = null;            // {key, out, names} 지금 보이는 결과
    let grid = null;             // {key, data} 지금 보이는 간격표
    let curveCleanup = null;
    let costDefaults = {};       // {칸 이름: {US, KR}} /catalog 의 기본 비용
    let ready = false;

    const unit = () => stock.market === 'KR' ? 'KRW' : 'USD';
    const money = v => Chart.money(v, unit());

    // ---------------------------------------------------------------- 조건 읽고 쓰기
    function read() {
        const s = {
            market: stock.market, symbol: stock.symbol, name: stock.name, range: range.get(),
            from: $('from').value, to: $('to').value, date, priceMode: priceMode.get(), sizeMode: sizeMode.get(),
            mode: mode.get(), bar: bar.get(), actions: actions.map(a => ({ ...a })),
            fractional: $('fractional').checked, reinvest: $('reinvest').checked
        };
        for (const [id, key] of Object.entries(TEXTS)) s[key] = $(id).value;
        for (const [id, key] of Object.entries(SELECTS)) s[key] = $(id).value;
        return s;
    }

    function write(s) {
        Object.assign(stock, { market: s.market, symbol: s.symbol, name: s.name });
        actions = s.actions.map(a => ({ ...a }));
        date = s.date;
        market.set(s.market);
        picker.setMarket(s.market);
        range.set(s.range);
        priceMode.set(s.priceMode);
        sizeMode.set(s.sizeMode);
        mode.set(s.mode);
        bar.set(s.bar);
        $('from').value = s.from || Lab.monthsAgo(12);
        $('to').value = s.to || Lab.today();
        $('fractional').checked = s.fractional;
        $('reinvest').checked = s.reinvest;
        for (const [id, key] of Object.entries(TEXTS)) $(id).value = s[key];
        for (const [id, key] of Object.entries(SELECTS)) $(id).value = s[key];
        drawActions();
        update();
    }

    function period() {
        const months = RANGES[range.get()];
        return months ? { start: Lab.monthsAgo(months), end: Lab.today() } : { start: $('from').value, end: $('to').value };
    }

    function body() {
        const number = id => Trade.readNumber($(id));
        const out = {
            market: stock.market, symbol: stock.symbol, start: date || period().start, end: period().end,
            bar: bar.get(), fractional: $('fractional').checked, reinvest_dividends: $('reinvest').checked
        };
        const cost = {};
        for (const [id, key] of Object.entries(COSTS)) if (number(id) !== null) cost[key] = number(id);
        if (Object.keys(cost).length) out.cost = cost;
        if (number('tax') !== null) out.dividend_tax_pct = number('tax');
        if (mode.get() === 'manual') {
            out.actions = actions.map(a => ({ ...a }));
            out.amount = number('cash');
            if (actions.length) out.start = actions[0].date;
            return out;
        }
        out[sizeMode.get()] = number(sizeMode.get());
        if (priceMode.get() === 'manual') out.entry_price = number('price');
        const runaway = $('runaway').value;
        Object.assign(out, {
            sell_up_pct: number('up'), sell_ratio_pct: Number($('ratio').value), buy_down_pct: number('down'), runaway,
            stop_loss_pct: $('stop-mode').value === 'pct' ? number('stop') : null,
            after_stop: $('stop-mode').value === 'pct' ? $('after-stop').value : 'end'
        });
        if (runaway === 'days') out.runaway_value = number('runaway-days');
        if (runaway === 'above_pct') out.runaway_value = number('runaway-pct');
        return out;
    }

    /** 간격표는 팔 폭과 다시 살 폭 말고 다른 조건이 같으면 그대로 씁니다 */
    function gridKey(request) {
        const rest = { ...request };
        delete rest.sell_up_pct;
        delete rest.buy_down_pct;
        return JSON.stringify(rest);
    }

    // ---------------------------------------------------------------- 차트와 날짜
    function chartMessage(text, retry) {
        $('chart-message').replaceChildren(...(text ? [el('p', { text })] : []),
            ...(retry ? [el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: retry })] : []));
    }

    async function loadBars(force) {
        const { start, end } = period();
        const key = [stock.market, stock.symbol, start, end].join('|');
        if (!force && key === barsKey) return;
        barsKey = key;
        const mine = ++barsSeq;
        $('symbol-name').textContent = stock.name === stock.symbol ? stock.symbol : `${stock.name} (${stock.symbol})`;
        chartMessage('시세를 받는 중입니다.');
        bars = [];
        chart.setBars([], unit());
        update();
        let data;
        try {
            data = await api.get(`/lab/bars?market=${stock.market}&symbol=${encodeURIComponent(stock.symbol)}&start=${encodeURIComponent(start)}&end=${encodeURIComponent(end)}`);
        } catch (e) {
            if (mine !== barsSeq) return;
            barsKey = '';
            const reason = e.fields && e.fields.length ? e.fields.map(f => f.message).join(' ') : e.message;
            chartMessage(reason, () => loadBars(true));
            return;
        }
        if (mine !== barsSeq) return;
        bars = data.bars;
        chart.setBars(bars, unit());
        chartMessage(bars.length ? (data.truncated ? data.notes.join(' ') : '') : '이 기간에는 시세가 없습니다. 기간을 바꿔 주세요.');
        if (bars.length) {
            // 고른 날이 차트에 없으면 1/4 지점을 고릅니다
            const inside = date && date >= bars[0][0] && date <= bars[bars.length - 1][0];
            setDate(inside ? date : bars[Math.floor(bars.length / 4)][0], false);
        }
        update();
    }

    function setDate(wanted, tell) {
        if (!bars.length) return;
        let found = bars.find(b => b[0] >= wanted);
        let note = '';
        if (!found) {
            found = bars[bars.length - 1];
            note = `차트의 마지막 날 ${found[0]}로 옮겼습니다.`;
        } else if (wanted < bars[0][0]) note = `차트의 첫날 ${found[0]}로 옮겼습니다. 더 앞을 보려면 차트 기간을 늘려 주세요.`;
        else if (found[0] !== wanted) note = `${wanted}은 휴장일이라 다음 거래일 ${found[0]}로 옮겼습니다.`;
        date = found[0];
        $('date').value = date;
        $('date-note').textContent = tell === false ? '' : note;
        showPick();
        update();
    }

    function step(by) {
        const i = bars.findIndex(b => b[0] === date);
        const next = bars[Math.max(0, Math.min(bars.length - 1, i + by))];
        if (next) { $('reason').hidden = true; setDate(next[0]); }
    }

    const isFresh = () => !!shown && shown.key === JSON.stringify(body());

    /** 규칙: 결과가 지금 조건의 것이면 산 곳·판 곳만, 아니면 새로 살 날도 함께.
     *  직접 찍기: 결과가 지금 것이면 산 곳·판 곳, 아니면 넣어 둔 살 날·팔 날 */
    function showPick() {
        if (!chart) return;
        const manual = mode.get() === 'manual';
        const fresh = isFresh();
        chart.setPlans(manual && !fresh ? actions : []);
        chart.setTrades(manual && !fresh ? [] : visibleTrades());
        if (manual) chart.setPick(date, '');       // 세로줄과 점만. 이름은 아래 날짜 칸에 있습니다
        else if (fresh) chart.setPick(null);
        else chart.setPick(date, visibleTrades().length ? '새로 살 날' : '샀다');
    }

    function visibleTrades() {
        return shown && shown.out.symbol === stock.symbol && shown.out.market === stock.market ? shown.out.trades : [];
    }

    function reasonNode(trades, currency) {
        return trades.map(t => {
            const buy = t.side === 'BUY';
            const word = t.code === 'STOP_LOSS' ? '손절했습니다' : buy ? '샀습니다' : '팔았습니다';
            return el('div', { class: 'lab-reason-item' },
                el('p', {}, el('b', { class: buy ? 'tr-up' : 'tr-down', text: `${t.date} ${word}. ` }),
                    `${buy ? '산' : '판'} 가격 ${Chart.money(t.price, currency)}, ${Chart.number(t.qty, 4)}주`),
                el('p', { class: 'tr-small', text: '까닭: ' + t.reason }));
        });
    }

    function showReason(days) {
        const found = visibleTrades().filter(t => days.includes(t.date));
        $('reason').hidden = !found.length;
        $('reason').replaceChildren(...reasonNode(found, unit()));
        return found.length;
    }

    function jump(days) {
        chart.focusDate(days[0]);
        showReason(days);
        if (Lab.narrow.matches) Lab.goTo($('chartblock'));
    }

    function picked(day, markDay) {
        const traded = markDay || (visibleTrades().some(t => t.date === day) ? day : null);
        if (traded && (markDay || isFresh())) {
            showReason([traded]);
            if (mode.get() === 'manual') setDate(traded);
            return;
        }
        $('reason').hidden = true;
        setDate(day);
    }

    // ---------------------------------------------------------------- 직접 찍기
    function addAction(side) {
        if (!date) return;
        if (actions.length >= 200) { $('action-note').textContent = '200개까지 넣을 수 있습니다.'; return; }
        const price = Trade.readNumber($('action-price'));
        if (price !== null && typeof price !== 'number') { $('action-note').textContent = '가격은 숫자로 적어 주세요.'; return; }
        actions.push({ date, side, price, ratio_pct: Number($('action-ratio').value) });
        actions.sort((a, b) => a.date < b.date ? -1 : a.date > b.date ? 1 : 0);
        $('action-price').value = '';
        $('action-note').textContent = `${date}에 ${side === 'BUY' ? '사기' : '팔기'}를 넣었습니다.${actions[0].side === 'SELL' ? ' 처음은 사기여야 하니, 그 전 날짜에 사기를 넣어 주세요.' : ''}`;
        Trade.clearErrors($('manual'));
        drawActions();
        update();
    }

    function drawActions() {
        $('actions').replaceChildren(...(actions.length ? actions.map((a, n) => el('li', { class: 'lab-action', 'data-path': `actions.${n}` },
            el('div', { class: 'lab-action-row' },
                el('span', { class: 'tr-num' }, a.date + ' ',
                    el('b', { class: a.side === 'BUY' ? 'tr-up' : 'tr-down', text: a.side === 'BUY' ? '사기' : '팔기' }),
                    ` ${a.ratio_pct === 100 ? '전부' : a.ratio_pct + '%'}, ${a.price === null ? '그날 마지막 값' : money(a.price)}`),
                el('button', { class: 'tr-btn', type: 'button', text: '빼기', 'aria-label': `${a.date} ${a.side === 'BUY' ? '사기' : '팔기'} 빼기`,
                    onClick: () => { actions.splice(n, 1); drawActions(); update(); } }))))
            : [el('li', { class: 'tr-small', text: '아직 넣은 것이 없습니다. 날짜를 고르고 이날 사기를 눌러 주세요.' })]));
    }

    // ---------------------------------------------------------------- 화면 맞추기
    /** 조건 한 문장. 지금 화면의 조건과 저장한 조건에 함께 씁니다. close 는 그날 마지막 값(모르면 null) */
    function describe(input, kind, close) {
        const currency = input.market === 'KR' ? 'KRW' : 'USD';
        const cash = v => Chart.money(v, currency);
        if (kind === 'manual') {
            return `처음 가진 돈 ${cash(input.amount)}${currency === 'KRW' ? '으로' : '로'} ${input.start}부터 ${Lab.endText(input.end)}까지 직접 고른 ${input.actions.length}번을 사고팝니다.`;
        }
        const price = input.entry_price || close;
        const what = input.qty ? Chart.number(input.qty, 4) + '주' : cash(input.amount) + '어치';
        const bought = `${input.start}에 ${price ? cash(price) + ' 가격' : '그날 마지막 값'}으로 ${what}`;
        if (kind === 'grid') return `${input.symbol}: ${bought} 산 뒤 ${Lab.endText(input.end)}까지 간격을 바꿔 가며 사고판 결과입니다.`;
        const part = input.sell_ratio_pct && input.sell_ratio_pct !== 100 ? ` ${input.sell_ratio_pct}%를` : '';
        const chase = input.runaway === 'days' ? ` 못 사고 ${input.runaway_value}거래일이 지나면 그냥 삽니다.`
            : input.runaway === 'above_pct' ? ` 못 사고 ${input.runaway_value}% 더 오르면 따라 삽니다.` : '';
        const stop = input.stop_loss_pct ? ` ${input.stop_loss_pct}% 내리면 손절하고 ${input.after_stop === 'rebuy' ? '다시 기회를 봅니다' : '끝냅니다'}.` : '';
        return `${bought} 사고, ${input.sell_up_pct}% 오르면${part} 팔고 ${input.buy_down_pct}% 내리면 다시 삽니다.${chase}${stop}`;
    }

    function sentence() {
        const input = body();
        if (mode.get() === 'manual') {
            if (!actions.length) return '차트에서 날짜를 고르고 이날 사기를 눌러 주세요.';
            if (actions[0].side === 'SELL') return `처음은 사기여야 합니다. ${actions[0].date}보다 앞선 날에 사기를 넣어 주세요.`;
            if (typeof input.amount !== 'number') return '처음 가진 돈을 적어 주세요.';
            return Lab.dateProblem(input.start, input.end) || describe(input, 'manual');
        }
        const found = chart && chart.bar(date);
        const size = input[sizeMode.get()];
        const priced = priceMode.get() === 'manual' ? typeof input.entry_price === 'number' : !!found;
        if (!date || !priced || typeof size !== 'number') return '날짜와 금액을 정하면 여기에 조건이 한 문장으로 보입니다.';
        return Lab.dateProblem(input.start, input.end) || describe(input, 'swing', found && found[4]);
    }

    function update() {
        const manual = mode.get() === 'manual';
        $('rules').hidden = manual;
        $('entry').hidden = manual;
        $('manual-cash').hidden = !manual;
        $('manual').hidden = !manual;
        $('grid-area').hidden = manual;
        $('custom').hidden = range.get() !== 'custom';
        $('price-field').hidden = priceMode.get() !== 'manual';
        $('amount-field').hidden = sizeMode.get() !== 'amount';
        $('qty-field').hidden = sizeMode.get() !== 'qty';
        $('runaway-days-box').hidden = $('runaway').value !== 'days';
        $('runaway-pct-box').hidden = $('runaway').value !== 'above_pct';
        $('stop-box').hidden = $('stop-mode').value !== 'pct';
        $('bar-note').hidden = bar.get() !== '5m';
        $('pick-help').textContent = manual ? '차트에서 날짜를 누른 뒤 이날 사기나 이날 팔기를 누릅니다.' : '차트에서 날짜를 누르면 그날 산 것으로 합니다.';
        $('date-label').textContent = manual ? '고른 날' : '산 날';
        ['amount-unit', 'cash-unit'].forEach(id => { $(id).textContent = unit() === 'KRW' ? '원' : '달러'; });
        for (const [id, key] of Object.entries(COSTS)) {
            if (costDefaults[key]) $(id).placeholder = '기본 ' + costDefaults[key][stock.market];
        }

        const found = chart && chart.bar(date);
        $('close-label').textContent = found ? `그날 마지막 값 ${money(found[4])}` : '그날 마지막 값';
        const price = Trade.readNumber($('price'));
        const outside = found && typeof price === 'number' && (price < found[3] || price > found[2]);
        $('price-range').textContent = found
            ? `이 날 거래된 가격 ${money(found[3])} ~ ${money(found[2])}` + (outside ? '. 벗어났습니다. 이 안에서 적어 주세요.' : '') : '';
        $('price-range').classList.toggle('lab-warn', !!outside);
        $('sentence').replaceChildren(...Trade.dated(sentence()));
        $('stale').hidden = !shown || isFresh();
        showPick();
    }

    // ---------------------------------------------------------------- 결과
    function render(host, out, options) {
        const currency = out.market === 'KR' ? 'KRW' : 'USD';
        const cash = v => Chart.money(v, currency);
        const pct = v => Lab.signed(v, Chart.pct(v));
        const who = out.kind === 'manual' ? '직접 사고팔기' : '사팔사팔';
        const table = Lab.compareTable([who, '그냥 보유'], [
            ['마지막 금액', cash(out.final_value), cash(out.hold_value)],
            ['수익률', pct(out.return_pct), pct(out.hold_return_pct)],
            ['가장 많이 떨어졌을 때', pct(out.max_drawdown_pct), pct(out.hold_max_drawdown_pct)]
        ]);
        const facts = [['팔고 쉰 날', `${out.idle_days}일 (${Math.round(out.idle_pct)}%)`]];
        if (out.missed_rise > 0) facts.push(['쉬는 동안 놓친 오름', cash(out.missed_rise)]);
        if (out.avoided_fall > 0) facts.push(['쉬는 동안 피한 내림', cash(out.avoided_fall)]);
        facts.push(['사고판 횟수', out.trades_truncated ? `${out.trades.length}번 넘게` : `${out.trades.length}번`], ['낸 비용', cash(out.fees)]);

        const cycles = out.cycles.slice().reverse();
        const cycleRow = c => {
            const first = `${c.sell_date} ${cash(c.sell_price)}에 팔고, ` + (c.buy_date ? `${c.buy_date} ${cash(c.buy_price)}에 다시 삼` : '아직 다시 못 샀습니다');
            const result = c.result === '아직 다시 못 샀습니다' ? '' : ', ' + c.result;
            return el('li', {}, el('button', { class: 'lab-row-button', type: 'button',
                onClick: () => options.onDays(c.buy_date ? [c.sell_date, c.buy_date] : [c.sell_date]) },
                el('span', { class: 'tr-num' }, Trade.dated(first)),
                el('span', { class: 'tr-small tr-num', text: `쉰 거래일 ${c.idle_days}일${result}` })));
        };

        const history = el('details', { class: 'tr-details' }, el('summary', { text: '사고판 기록과 까닭' }));
        history.addEventListener('toggle', () => {
            if (!history.open || history.children.length > 1) return;
            history.append(Lab.pager(out.trades.slice().reverse(), 20, t => el('li', {},
                el('button', { class: 'lab-row-button', type: 'button', onClick: () => options.onDays([t.date]) }, reasonNode([t], currency)))));
        });

        const curveHost = el('div');
        host.replaceChildren(
            Lab.headline(out.headline),
            table,
            el('dl', { class: 'lab-facts' }, facts.flatMap(([k, v]) => [el('dt', { text: k }), el('dd', { text: v })])),
            el('section', { class: 'lab-section' }, el('h3', { text: '회차' }),
                cycles.length ? el('p', { class: 'tr-small', text: '누르면 차트가 그날로 갑니다.' }) : el('p', { class: 'tr-small', text: '한 번도 팔지 않았습니다.' }),
                Lab.pager(cycles, 20, cycleRow), history),
            el('section', { class: 'lab-section' }, curveHost),
            ...[options.grid, Lab.notes(out.notes), options.save].filter(Boolean));

        const line = key => out.curve.map(p => ({ time: p.d, value: p[key] }));
        const curve = Charts.lineChart(curveHost, {
            currency, height: 220,
            series: [{ name: who, colorKey: 'line1', data: line('value') }, { name: '그냥 보유', colorKey: 'hold', data: line('hold') }]
        });
        return () => curve.destroy();
    }

    // ---------------------------------------------------------------- 간격표
    function renderGrid(data, options) {
        const max = Math.max(1, ...data.cells.flat().map(c => Math.abs(c.diff_pct)));
        const rows = data.cells.map((row, r) => el('tr', {},
            el('th', { scope: 'row', text: data.ups[r] + '%' }),
            row.map(cell => {
                const now = options.current && cell.up === options.current.up && cell.down === options.current.down;
                const zero = Math.abs(cell.diff_pct) < 0.05;
                const strength = Math.round(10 + 30 * Math.min(1, Math.abs(cell.diff_pct) / max));
                const text = Chart.pct(cell.diff_pct, 1);
                const node = options.onCell
                    ? el('button', { type: 'button', class: 'lab-cell', text, onClick: () => options.onCell(cell) })
                    : el('span', { class: 'lab-cell', text });
                node.setAttribute('aria-label', `팔 폭 ${cell.up}%, 다시 살 폭 ${cell.down}%: 그냥 보유와 차이 ${text}` + (now ? ', 지금 간격' : ''));
                node.style.background = zero ? 'color-mix(in srgb, var(--tr-hold) 22%, transparent)'
                    : `color-mix(in srgb, var(--tr-${cell.diff_pct > 0 ? 'up' : 'down'}-mark) ${strength}%, transparent)`;
                if (now) node.classList.add('is-now');
                return el('td', {}, node);
            })));
        return el('div', {},
            el('p', { class: 'lab-headline is-small', text: data.headline }),
            el('p', { class: 'tr-small', text: '왼쪽 숫자는 팔 폭, 위 숫자는 다시 살 폭입니다. 칸의 숫자는 그냥 보유와의 차이(처음 돈 대비)이며, 빨강은 더 벌고 파랑은 덜 번 것입니다.' + (options.onCell ? ' 칸을 누르면 그 간격으로 다시 계산합니다.' : '') }),
            el('div', { class: 'tr-scroll' }, el('table', { class: 'lab-grid' },
                el('thead', {}, el('tr', {}, el('th', { scope: 'col' }, '팔\\살'), data.downs.map(d => el('th', { scope: 'col', text: d + '%' })))),
                el('tbody', {}, rows))),
            el('p', { class: 'tr-small', text: data.warning }));
    }

    function drawGrid() {
        const host = $('grid-result');
        const request = body();
        if (!grid || grid.key !== gridKey(request)) { host.replaceChildren(); return; }
        host.replaceChildren(
            renderGrid(grid.data, {
                current: { up: request.sell_up_pct, down: request.buy_down_pct },
                onCell: cell => {
                    if (runner.busy() || gridRunner.busy()) return;
                    $('up').value = cell.up;
                    $('down').value = cell.down;
                    update();
                    calculate();
                }
            }),
            Lab.saveBlock('grid', grid.data.source, `${stock.name} 간격표 ${date}`));
    }

    function numbers(id) {
        return $(id).value.split(/[,\s]+/).filter(Boolean).map(v => Number.isFinite(Number(v)) ? Number(v) : v);
    }

    function calculateGrid() {
        const request = body();
        gridRunner.run(async () => {
            const data = await api.post('/lab/swing/grid', { ...request, ups: numbers('ups'), downs: numbers('downs') });
            store.save(read());
            grid = { key: gridKey(request), data };
            drawGrid();
            return data.headline;
        });
    }

    function clearResult() {
        if (curveCleanup) curveCleanup();
        curveCleanup = null;
    }

    function calculate() {
        const manual = mode.get() === 'manual';
        if (manual && !actions.length) {
            Trade.showErrors($('panel-root'), { fields: [{ path: 'actions', message: '날짜를 고르고 이날 사기를 먼저 눌러 주세요.' }] });
            return;
        }
        const request = body();
        const state = read();
        const name = stock.name;
        const defaultName = manual ? `${name} 직접 찍기 ${request.start}` : `${name} ${$('up').value}%·${$('down').value}% ${date}`;
        runner.run(async () => {
            const out = await api.post(manual ? '/lab/manual' : '/lab/swing', request);
            store.save(state);
            clearResult();
            shown = { key: JSON.stringify(request), out };
            $('empty').hidden = true;
            $('result-wrap').hidden = false;
            // 간격표는 결과 안에 들어갑니다
            const gridArea = $('grid-area');
            curveCleanup = render($('result'), out, {
                onDays: jump, grid: gridArea, save: Lab.saveBlock(out.kind, out.source, defaultName)
            });
            $('reason').hidden = true;
            update();
            drawGrid();
            Lab.goTo(Lab.narrow.matches ? $('result-wrap') : $('chartblock'));
            return out.headline;
        });
    }

    /** 그 날짜의 months 달 전 */
    function earlier(day, months) {
        const d = new Date(day + 'T00:00:00');
        d.setMonth(d.getMonth() - months);
        return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    }

    // ---------------------------------------------------------------- 저장한 결과에서 보기
    function renderSaved(host, record) {
        const out = record.output;
        const input = record.input;
        const currency = out.market === 'KR' ? 'KRW' : 'USD';
        if (record.kind === 'grid') {
            host.replaceChildren(...[renderGrid(out, {}), Lab.notes(out.notes)].filter(Boolean));
            return null;
        }
        const chartHost = el('div');
        const reason = el('div', { class: 'lab-reason', hidden: true });
        const message = el('p', { class: 'tr-small', role: 'status', text: '차트를 받는 중입니다.' });
        const block = el('div', {}, chartHost, reason, message);
        const body_ = el('div', { class: 'lab-saved-result' });
        host.replaceChildren(block, body_);
        const show = days => {
            reason.replaceChildren(...reasonNode(out.trades.filter(t => days.includes(t.date)), currency));
            reason.hidden = false;
        };
        const savedChart = Charts.priceChart(chartHost, {
            currency, onPick: (day, markDay) => {
                const d = markDay || day;
                if (out.trades.some(t => t.date === d)) show([d]);
            }
        });
        savedChart.setTrades(out.trades);
        let alive = true;
        // 처음 산 표시가 왼쪽 끝에 붙지 않게 한 달 앞부터 그립니다
        api.get(`/lab/bars?market=${out.market}&symbol=${encodeURIComponent(out.symbol)}&start=${earlier(input.start, 1)}&end=${encodeURIComponent(input.end)}`)
            .then(data => {
                if (!alive) return;
                savedChart.setBars(data.bars, currency);
                savedChart.setTrades(out.trades);
                message.textContent = '';
            })
            .catch(e => { if (alive) message.textContent = '차트를 그리지 못했습니다. ' + e.message; });
        const curve = render(body_, out, {
            onDays: days => { savedChart.focusDate(days[0]); show(days); Lab.goTo(block); }
        });
        return () => { alive = false; savedChart.destroy(); curve(); };
    }

    // ---------------------------------------------------------------- 시작
    function place() {
        const node = $('chartblock');
        if (Lab.narrow.matches) $('left').insertBefore(node, $('form'));
        else $('right').prepend(node);
    }

    function start() {
        if (ready) return;
        ready = true;
        chart = Charts.priceChart($('chart'), { currency: unit(), onPick: picked });
        loadBars(true);
    }

    function choose(found) {
        if (found.market !== stock.market) ['amount', 'cash'].forEach(id => { $(id).value = CASH[found.market]; });
        Object.assign(stock, { market: found.market, symbol: found.symbol, name: found.name });
        actions = [];
        $('price').value = '';
        $('reason').hidden = true;
        drawActions();
        loadBars(false);
        update();
    }

    Lab.views.swing = {
        describe: (input, kind) => describe(input, kind),
        init() {
            const changed = () => update();
            market = Lab.segment($('market'), v => picker.setMarket(v));
            picker = Trade.symbolPicker($('picker'), { market: 'US', onPick: choose });
            range = Lab.segment($('range'), v => { update(); if (v !== 'custom') loadBars(false); });
            priceMode = Lab.segment($('price-mode'), changed);
            sizeMode = Lab.segment($('size-mode'), changed);
            mode = Lab.segment($('mode'), () => { $('reason').hidden = true; update(); });
            bar = Lab.segment($('bar'), changed);
            ['amount', 'cash'].forEach(id => Trade.moneyInput($(id)));
            place();
            Lab.narrow.addEventListener('change', place);

            const panel = $('panel-root');
            panel.addEventListener('input', changed);
            panel.addEventListener('change', changed);
            $('draw').addEventListener('click', () => loadBars(true));
            ['from', 'to'].forEach(id => $(id).addEventListener('keydown', e => {
                if (e.key === 'Enter') { e.preventDefault(); loadBars(true); }
            }));
            $('prev').addEventListener('click', () => step(-1));
            $('next').addEventListener('click', () => step(1));
            $('date').addEventListener('change', () => {
                // 연도를 다 적기 전의 값은 넘어갑니다
                if (Lab.isDay($('date').value) && $('date').value >= '1970') setDate($('date').value);
            });
            $('buy').addEventListener('click', () => addAction('BUY'));
            $('sell').addEventListener('click', () => addAction('SELL'));
            runner = Lab.runner({ root: panel, status: $('status'), banner: $('banner'), button: $('submit') });
            gridRunner = Lab.runner({ root: panel, status: $('grid-status'), banner: $('grid-banner'), button: $('grid-submit') });
            $('form').addEventListener('submit', e => { e.preventDefault(); calculate(); });
            $('again').addEventListener('click', () => $('form').requestSubmit());
            $('grid-submit').addEventListener('click', calculateGrid);
            $('ups').closest('details').addEventListener('keydown', e => {
                if (e.key === 'Enter' && e.target.matches('input')) { e.preventDefault(); calculateGrid(); }
            });
            write(store.load() || EXAMPLE);
        },
        show() { start(); },
        catalog(catalog) {
            costDefaults = Object.fromEntries((catalog.cost || []).map(c => [c.key, c.default]));
            update();
        },
        fill(input, kind) {
            const text = v => v === undefined || v === null ? '' : String(v);
            const big = v => v === undefined || v === null ? '' : Number(v).toLocaleString('en-US', { maximumFractionDigits: 6 });
            const cost = input.cost || {};
            const state = {
                ...EXAMPLE, market: input.market, symbol: input.symbol, name: input.symbol, range: 'custom', from: earlier(input.start, 3), to: input.end,
                date: input.start, mode: kind === 'manual' ? 'manual' : 'rules', bar: input.bar || '1d',
                fractional: input.fractional !== false, reinvest: !!input.reinvest_dividends, tax: text(input.dividend_tax_pct),
                costFeeBuy: text(cost.fee_buy_pct), costFeeSell: text(cost.fee_sell_pct), costTax: text(cost.tax_sell_pct),
                costSlip: text(cost.slippage_side_pct), costBuffer: text(cost.limit_fill_buffer_pct)
            };
            if (kind === 'manual') {
                state.cash = big(input.amount);
                state.actions = input.actions.map(a => ({ date: a.date, side: a.side, price: a.price === undefined ? null : a.price, ratio_pct: a.ratio_pct }));
            } else {
                Object.assign(state, {
                    priceMode: input.entry_price === undefined || input.entry_price === null ? 'close' : 'manual', price: text(input.entry_price),
                    sizeMode: input.qty === undefined || input.qty === null ? 'amount' : 'qty', amount: big(input.amount), qty: text(input.qty),
                    up: text(input.sell_up_pct === undefined ? 5 : input.sell_up_pct), ratio: text(input.sell_ratio_pct || 100),
                    down: text(input.buy_down_pct === undefined ? 5 : input.buy_down_pct), runaway: input.runaway || 'wait',
                    stopMode: input.stop_loss_pct === undefined || input.stop_loss_pct === null ? 'none' : 'pct',
                    afterStop: input.after_stop || 'end'
                });
                if (input.stop_loss_pct) state.stop = text(input.stop_loss_pct);
                if (input.runaway === 'days') state.runawayDays = text(input.runaway_value);
                if (input.runaway === 'above_pct') state.runawayPct = text(input.runaway_value);
                if (input.ups) state.ups = input.ups.join(', ');
                if (input.downs) state.downs = input.downs.join(', ');
            }
            write(state);
            if (ready) loadBars(true);
        },
        renderSaved
    };
})();
