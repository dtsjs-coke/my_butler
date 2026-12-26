/* 백테스트 화면의 정기 매수 탭. lab.js 뒤에 불러옵니다. */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Charts = window.ButlerCharts;
    const Lab = window.ButlerLab;
    const { el, api } = Trade;
    const $ = id => document.getElementById('dca-' + id);

    const MAX_ITEMS = 10;
    const PERIODS = { '1y': 12, '3y': 36, '5y': 60, '10y': 120 };
    const WEEKDAYS = ['월', '화', '수', '목', '금'];
    const EXAMPLE = {
        items: [{ market: 'US', symbol: 'QQQ', name: 'QQQ', weight: '100' }],
        currency: 'KRW', amount: '500,000', schedule: 'monthly', weekday: '0', monthday: '25', period: '5y',
        start: '', end: '', fractional: true, reinvest: false, feeBuy: '', feeSell: '', fxFee: '0.2', taxUs: '', taxKr: ''
    };
    const store = Lab.remember('trading.lab.dca', EXAMPLE, s =>
        s.items.length >= 1 && s.items.length <= MAX_ITEMS
        && s.items.every(i => i && ['US', 'KR'].includes(i.market) && typeof i.symbol === 'string'
            && Trade.symbolRe[i.market].test(i.symbol) && typeof i.name === 'string' && typeof i.weight === 'string')
        && ['KRW', 'USD'].includes(s.currency) && ['daily', 'weekly', 'monthly'].includes(s.schedule)
        && ['1y', '3y', '5y', '10y', 'custom'].includes(s.period));

    let items = [];
    let market, currency, schedule, period, picker, runner;
    let shownKey = null;        // 지금 보이는 결과를 만든 조건
    let cleanup = null;

    const hasKr = () => items.some(i => i.market === 'KR');
    const moneyUnit = () => $('currency').dataset.value === 'USD' ? 'USD' : 'KRW';
    const needsFx = () => moneyUnit() === 'KRW' && items.some(i => i.market === 'US');

    // ---------------------------------------------------------------- 조건 읽고 쓰기
    function read() {
        return {
            items: items.map(i => ({ ...i })), currency: moneyUnit(), amount: $('amount').value,
            schedule: schedule.get(), weekday: $('weekday').value, monthday: $('monthday').value, period: period.get(),
            start: $('start').value, end: $('end').value,
            fractional: $('fractional').checked, reinvest: $('reinvest').checked,
            feeBuy: $('fee-buy').value, feeSell: $('fee-sell').value, fxFee: $('fx-fee').value,
            taxUs: $('tax-us').value, taxKr: $('tax-kr').value
        };
    }

    function write(s) {
        items = s.items.map(i => ({ ...i }));
        currency.set(s.currency);
        schedule.set(s.schedule);
        period.set(s.period);
        $('amount').value = s.amount;
        $('weekday').value = s.weekday;
        $('monthday').value = s.monthday;
        $('start').value = s.start || Lab.monthsAgo(60);
        $('end').value = s.end || Lab.today();
        $('fractional').checked = s.fractional;
        $('reinvest').checked = s.reinvest;
        $('fee-buy').value = s.feeBuy;
        $('fee-sell').value = s.feeSell;
        $('fx-fee').value = s.fxFee;
        $('tax-us').value = s.taxUs;
        $('tax-kr').value = s.taxKr;
        drawItems();
        update();
    }

    function dates() {
        const months = PERIODS[period.get()];
        return months ? { start: Lab.monthsAgo(months), end: Lab.today() } : { start: $('start').value, end: $('end').value };
    }

    function body() {
        const number = id => Trade.readNumber($(id));
        const out = {
            items: items.map(i => ({ market: i.market, symbol: i.symbol, weight: Number(i.weight.trim() || NaN) })),
            ...dates(), currency: moneyUnit(), amount: number('amount'), schedule: schedule.get(),
            fractional: $('fractional').checked, reinvest_dividends: $('reinvest').checked
        };
        if (out.schedule === 'weekly') out.weekday = Number($('weekday').value);
        if (out.schedule === 'monthly') out.monthday = number('monthday');
        if (number('fee-buy') !== null) out.fee_buy_pct = number('fee-buy');
        if (number('fee-sell') !== null) out.fee_sell_pct = number('fee-sell');
        if (needsFx()) out.fx_fee_pct = number('fx-fee') === null ? 0 : number('fx-fee');
        const tax = {};
        if (number('tax-us') !== null) tax.US = number('tax-us');
        if (number('tax-kr') !== null) tax.KR = number('tax-kr');
        if (Object.keys(tax).length) out.dividend_tax_pct = tax;
        return out;
    }

    // ---------------------------------------------------------------- 종목
    function weightTotal() {
        return items.reduce((sum, i) => sum + (Number(i.weight.trim()) || 0), 0);
    }
    function showTotal() {
        const total = Math.round(weightTotal() * 1e6) / 1e6;
        const node = $('total');
        if (!items.length) node.textContent = '종목을 하나 이상 골라 주세요.';
        else if (total === 100) node.textContent = '비율 합계 100%';
        else node.textContent = total < 100
            ? `지금 ${total}%입니다. ${Math.round((100 - total) * 1e6) / 1e6}%를 더 정해 주세요.`
            : `지금 ${total}%입니다. ${Math.round((total - 100) * 1e6) / 1e6}%를 줄여 주세요.`;
        node.classList.toggle('lab-warn', total !== 100);
    }
    function split() {
        const each = Math.floor(10000 / items.length) / 100;
        items.forEach((item, n) => {
            item.weight = String(n ? each : Math.round((100 - each * (items.length - 1)) * 100) / 100);
        });
        drawItems();
    }
    function drawItems() {
        $('items').replaceChildren(...items.map((item, n) => {
            const input = el('input', {
                class: 'tr-input lab-weight', type: 'text', inputmode: 'decimal', 'aria-label': item.symbol + ' 비율(%)',
                onInput: e => { item.weight = e.target.value; showTotal(); }
            });
            input.value = item.weight;
            return el('li', { 'data-path': `items.${n} items.${n}.weight items.${n}.symbol items.${n}.market` },
                el('div', { class: 'lab-item' },
                    el('span', { class: 'lab-item-name' },
                        el('b', { text: item.name }),
                        el('span', { class: 'tr-small', text: (item.name === item.symbol ? '' : item.symbol + ', ') + (item.market === 'KR' ? '국내' : '미국') })),
                    input, el('span', { text: '%' }),
                    el('button', {
                        class: 'tr-btn', type: 'button', text: '빼기', 'aria-label': item.symbol + ' 빼기',
                        onClick: () => { items.splice(n, 1); drawItems(); update(); }
                    })));
        }));
        $('split').hidden = items.length < 2;
        showTotal();
    }
    function add(found) {
        if (items.some(i => i.symbol === found.symbol)) { $('add-note').textContent = '이미 고른 종목입니다.'; return; }
        if (items.length >= MAX_ITEMS) { $('add-note').textContent = `종목은 ${MAX_ITEMS}개까지입니다.`; return; }
        $('add-note').textContent = '';
        const rest = Math.max(0, Math.round((100 - weightTotal()) * 100) / 100);
        items.push({ market: found.market, symbol: found.symbol, name: found.name, weight: String(rest) });
        drawItems();
        update();
    }

    // ---------------------------------------------------------------- 화면 맞추기
    /** 조건 한 문장. 지금 화면의 조건과 저장한 조건에 함께 씁니다 */
    function describe(input, nameOf) {
        const name = i => (nameOf && nameOf(i.symbol)) || i.symbol;
        const when = input.schedule === 'daily' ? '매일'
            : input.schedule === 'weekly' ? `매주 ${WEEKDAYS[input.weekday || 0]}요일에` : `매달 ${input.monthday}일에`;
        const what = input.items.length === 1 ? Lab.josa(name(input.items[0]), '을', '를') + ' 삽니다.'
            : input.items.map(i => `${name(i)} ${Chart.number(i.weight)}%`).join(', ') + '로 나눠 삽니다.';
        return `${input.start || '시작일'}부터 ${Lab.endText(input.end) || '마지막 날'}까지 ${when} ${Chart.money(input.amount, input.currency)}씩 ${what}`;
    }
    function sentence() {
        const input = body();
        if (!items.length || typeof input.amount !== 'number') return '종목과 금액을 정하면 여기에 조건이 한 문장으로 보입니다.';
        return Lab.dateProblem(input.start, input.end) || describe(input, symbol => items.find(i => i.symbol === symbol).name);
    }

    function update() {
        const kr = hasKr();
        if (kr && moneyUnit() !== 'KRW') currency.set('KRW');
        $('currency').querySelector('[data-v="USD"]').disabled = kr;
        $('currency-note').hidden = !kr;
        $('weekday-field').hidden = schedule.get() !== 'weekly';
        $('monthday-field').hidden = schedule.get() !== 'monthly';
        $('custom').hidden = period.get() !== 'custom';
        $('fx-field').hidden = !needsFx();
        $('sentence').replaceChildren(...Trade.dated(sentence()));
        const stale = shownKey !== null && JSON.stringify(body()) !== shownKey;
        $('stale').hidden = !stale;
    }

    // ---------------------------------------------------------------- 결과
    function render(host, out, names, extra) {
        const unit = out.currency;
        const money = v => Chart.money(v, unit);
        const nameOf = symbol => names[symbol] || symbol;
        const marketOf = Object.fromEntries(out.items.map(i => [i.symbol, i.market]));
        const lump = out.lump_sum;
        const gain = (profit, pct) => el('span', { class: Lab.signClass(profit) },
            Lab.signedMoney(profit, unit), el('br'), '(' + Chart.pct(pct) + ')');

        const table = Lab.compareTable(['나눠 사기', '처음에 한꺼번에'], [
            ['마지막 평가액', money(out.value), money(lump.value)],
            ['번 돈(수익률)', gain(out.profit, out.return_pct), gain(lump.profit, lump.return_pct)],
            ['가장 많이 떨어졌을 때', Lab.signed(out.max_drawdown_pct, Chart.pct(out.max_drawdown_pct)),
                Lab.signed(lump.max_drawdown_pct, Chart.pct(lump.max_drawdown_pct))]
        ]);
        const yearly = typeof out.xirr_pct === 'number'
            ? el('p', {}, '1년으로 바꾼 수익률 ', el('b', {}, Lab.signed(out.xirr_pct, Chart.pct(out.xirr_pct)))) : null;

        const chartHost = el('div');
        const usInKrw = unit === 'KRW' && out.items.some(i => i.market === 'US');
        const parts = [['주가', out.price_profit], usInKrw ? ['환율', out.fx_profit] : null,
            ['배당', out.dividends], ['낸 비용', -out.fees]].filter(Boolean);
        const origin = el('dl', { class: 'lab-facts' },
            parts.flatMap(([name, v]) => [el('dt', { text: name }), el('dd', {}, Lab.signed(v, Lab.signedMoney(v, unit)))]),
            el('dt', { text: '번 돈' }), el('dd', {}, el('b', {}, Lab.signed(out.profit, Lab.signedMoney(out.profit, unit)))));

        const perItem = el('ul', { class: 'lab-rows' }, out.items.map(item => {
            const price = v => Chart.money(v, item.market === 'KR' ? 'KRW' : 'USD');
            return el('li', { class: 'lab-line' },
                el('span', { class: 'lab-row-title' }, nameOf(item.symbol) + ` (${item.weight}%) `,
                    Lab.signed(item.profit, `${Lab.signedMoney(item.profit, unit)} (${Chart.pct(item.return_pct)})`)),
                el('span', { class: 'tr-small tr-num', text: `넣은 돈 ${money(item.invested)}, 평가액 ${money(item.value)}` }),
                el('span', { class: 'tr-small tr-num', text: `${Chart.number(item.qty, 4)}주, 평균 산 가격 ${price(item.avg_price)}, 마지막 가격 ${price(item.last_price)}` }));
        }));

        const history = el('details', { class: 'tr-details' }, el('summary', { text: '산 기록' }));
        history.addEventListener('toggle', () => {
            if (!history.open || history.children.length > 1) return;
            history.append(Lab.pager(out.buys.slice().reverse(), 50, buy => el('li', { class: 'lab-line' },
                el('span', { class: 'tr-num', text: `${buy.date}  ${nameOf(buy.symbol)}  ${money(buy.amount)}` }),
                el('span', { class: 'tr-small tr-num', text: `${Chart.money(buy.price, marketOf[buy.symbol] === 'KR' ? 'KRW' : 'USD')}에 ${Chart.number(buy.qty, 4)}주` + (buy.kind === 'dividend' ? ', 받은 배당으로 삼' : '') }))));
        });

        host.replaceChildren(
            Lab.headline(out.headline),
            table,
            ...[yearly].filter(Boolean),
            el('p', { class: 'tr-small', text: lump.note || '' }),
            el('section', { class: 'lab-section' }, chartHost),
            el('section', { class: 'lab-section' }, el('h3', { text: '번 돈이 어디서 왔나' }), origin),
            el('section', { class: 'lab-section' }, el('h3', { text: '종목별' }), perItem, history),
            ...[Lab.notes(out.notes), extra].filter(Boolean));

        const line = key => out.curve.map(p => ({ time: p.d, value: p[key] }));
        const chart = Charts.lineChart(chartHost, {
            currency: unit,
            series: [
                { name: '나눠 사기', colorKey: 'line1', data: line('value') },
                { name: '한꺼번에', colorKey: 'hold', data: line('lump_sum') },
                { name: '넣은 돈', colorKey: 'muted', data: line('invested'), dash: true }
            ]
        });
        return () => chart.destroy();
    }

    function calculate() {
        const request = body();
        const names = Object.fromEntries(items.map(i => [i.symbol, i.name]));
        const defaultName = `${items.map(i => i.name).join('·')} ${schedule.get() === 'daily' ? '매일' : schedule.get() === 'weekly' ? '매주' : '매달 ' + $('monthday').value + '일'} ${$('amount').value}${moneyUnit() === 'KRW' ? '원' : '달러'}`;
        const state = read();
        runner.run(async () => {
            const out = await api.post('/lab/dca', request);
            store.save(state);
            $('empty').hidden = true;
            if (cleanup) cleanup();
            cleanup = null;
            $('result-wrap').hidden = false;
            cleanup = render($('result'), out, names, Lab.saveBlock('dca', out.source, defaultName));
            shownKey = JSON.stringify(request);
            update();
            if (Lab.narrow.matches) Lab.goTo($('result-wrap'));
            return out.headline;
        });
    }

    Lab.views.dca = {
        describe: input => describe(input),
        init() {
            const panel = document.getElementById('panel-dca');
            const changed = () => update();
            currency = Lab.segment($('currency'), changed);
            schedule = Lab.segment($('schedule'), changed);
            period = Lab.segment($('period'), changed);
            market = Lab.segment($('market'), v => picker.setMarket(v));
            picker = Trade.symbolPicker($('picker'), { market: market.get(), label: '더할 종목 이름이나 코드', onPick: add });
            for (let d = 1; d <= 31; d++) $('monthday').append(el('option', { value: d, text: d + '일' }));
            Trade.moneyInput($('amount'));
            $('split').addEventListener('click', () => { split(); update(); });
            panel.addEventListener('input', changed);
            panel.addEventListener('change', changed);
            runner = Lab.runner({ root: $('form'), status: $('status'), banner: $('banner'), button: $('submit') });
            $('form').addEventListener('submit', e => { e.preventDefault(); calculate(); });
            $('again').addEventListener('click', () => $('form').requestSubmit());
            write(store.load() || EXAMPLE);
        },
        catalog(catalog) {
            const cost = Object.fromEntries((catalog.cost || []).map(c => [c.key, c.default]));
            if (!cost.fee_buy_pct) return;
            const tax = cost.tax_sell_pct ? `, 국내는 팔 때 세금 ${cost.tax_sell_pct.KR}%를 더합니다` : '';
            $('fee-help').textContent = `비워 두면 살 때 미국 ${cost.fee_buy_pct.US}%, 국내 ${cost.fee_buy_pct.KR}%, 팔 때 미국 ${cost.fee_sell_pct.US}%, 국내 ${cost.fee_sell_pct.KR}%${tax}. 내 계좌와 다를 수 있습니다.`;
        },
        fill(input) {
            const text = v => v === undefined || v === null ? '' : String(v);
            write({
                ...EXAMPLE,
                items: input.items.map(i => ({ market: i.market, symbol: i.symbol, name: i.symbol, weight: text(i.weight) })),
                currency: input.currency, amount: Number(input.amount).toLocaleString('en-US', { maximumFractionDigits: 6 }),
                schedule: input.schedule, weekday: text(input.weekday === undefined ? 0 : input.weekday),
                monthday: text(input.monthday || 25), period: 'custom', start: input.start, end: input.end,
                fractional: input.fractional !== false, reinvest: !!input.reinvest_dividends,
                feeBuy: text(input.fee_buy_pct), feeSell: text(input.fee_sell_pct),
                fxFee: input.fx_fee_pct === undefined ? '0.2' : text(input.fx_fee_pct),
                taxUs: text((input.dividend_tax_pct || {}).US), taxKr: text((input.dividend_tax_pct || {}).KR)
            });
        },
        renderSaved(host, record) {
            return render(host, record.output, {}, null);
        }
    };
})();
