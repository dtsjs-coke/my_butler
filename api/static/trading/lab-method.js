/* 백테스트 화면의 기법 시험 탭. lab.js 와 config-editor.js 뒤에 불러옵니다. */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Charts = window.ButlerCharts;
    const Config = window.ButlerConfig;
    const Lab = window.ButlerLab;
    const { el, api } = Trade;
    const $ = id => document.getElementById('mt-' + id);

    const PERIODS = { '1m': 1, '3m': 3, '6m': 6, '1y': 12, '3y': 36, '5y': 60 };
    const CASH = { US: '10,000', KR: '10,000,000' };
    const ZONES = { US: 'America/New_York', KR: 'Asia/Seoul' };
    const COUNT = ['', '한', '두', '세', '네', '다섯', '여섯', '일곱', '여덟', '아홉', '열'];
    const EXAMPLE_PRESET = 'swing';
    const JOB_KEY = 'trading.lab.job';
    const DAY_MS = 86400000;
    const STOPS = ['STOP_LOSS', 'METHOD_STOP'];
    const FOCUS_BARS = 30;        // 기록에서 차트로 갈 때 보이는 봉 수
    const DAY_ROWS = 10;          // 하루에 이보다 많이 사고팔았으면 까닭을 이만큼만 보입니다
    const EXAMPLE = {
        market: 'US', symbols: [{ symbol: 'QQQ', name: 'QQQ' }, { symbol: 'SPY', name: 'SPY' }],
        cash: '10,000', period: '3m', start: '', end: '', config: {}
    };
    const isObject = v => !!v && typeof v === 'object' && !Array.isArray(v);
    const store = Lab.remember('trading.lab.method', EXAMPLE, s =>
        ['US', 'KR'].includes(s.market) && s.config.market === s.market && typeof s.config.bar === 'string'
        && ['methods', 'filters', 'guards'].every(k => isObject(s.config[k]) && Object.values(s.config[k]).every(x => isObject(x) && isObject(x.params)))
        && isObject(s.config.limits) && isObject(s.config.cost)
        && s.symbols.every(i => i && typeof i.symbol === 'string' && Trade.symbolRe[s.market].test(i.symbol) && typeof i.name === 'string')
        && (s.period in PERIODS || s.period === 'custom'));

    let catalog = null;
    let editor = null;
    let market, period, picker;
    let symbols = [];
    let pending = null;          // catalog 가 오기 전에 채워 달라고 한 조건
    let jobId = null;
    let sending = false;
    let timer = null;
    let pollSeq = 0;
    let misses = 0;
    let shownKey = null;         // 지금 보이는 결과를 만든 조건
    let cleanup = null;
    let restoreMarket = 'US';

    // ---------------------------------------------------------------- 날짜
    const zoned = {};
    /** 그 시장의 날짜 (YYYY-MM-DD) */
    function marketDate(ms, m) {
        zoned[m] = zoned[m] || new Intl.DateTimeFormat('en-CA', { timeZone: ZONES[m], year: 'numeric', month: '2-digit', day: '2-digit' });
        return zoned[m].format(new Date(ms));
    }
    /** 그 시장의 시각 (HH:MM) */
    const marketTime = (seconds, m) => new Intl.DateTimeFormat('en-GB', { timeZone: ZONES[m], hour: '2-digit', minute: '2-digit' }).format(new Date(seconds * 1000));
    const toMs = day => Date.parse(day + 'T00:00:00Z');
    const toDay = ms => new Date(ms).toISOString().slice(0, 10);
    const yesterday = m => toDay(toMs(marketDate(Date.now(), m)) - DAY_MS);
    /** end 까지 months 달 동안의 첫날 */
    function monthsUpTo(end, months) {
        const after = new Date(toMs(end) + DAY_MS);
        const first = Date.UTC(after.getUTCFullYear(), after.getUTCMonth() - months, 1);
        const d = new Date(first);
        const last = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + 1, 0)).getUTCDate();
        return toDay(first + (Math.min(after.getUTCDate(), last) - 1) * DAY_MS);
    }
    function weekdays(start, end) {
        const total = Math.round((toMs(end) - toMs(start)) / DAY_MS) + 1;
        if (!(total > 0)) return 0;
        const first = new Date(toMs(start)).getUTCDay();
        let count = Math.floor(total / 7) * 5;
        for (let n = 0; n < total % 7; n++) if ((first + n) % 7 % 6 !== 0) count++;
        return count;
    }

    // ---------------------------------------------------------------- 조건
    const unit = m => m === 'KR' ? 'KRW' : 'USD';
    const money = (v, m) => Chart.money(v, unit(m));

    function dates() {
        if (period.get() === 'custom') return { start: $('start').value, end: $('end').value };
        const end = yesterday(market.get());
        return { start: monthsUpTo(end, PERIODS[period.get()]), end };
    }

    function body() {
        const config = editor.value();
        return {
            config: { ...config, symbols: symbols.map(s => ({ symbol: s.symbol, name: s.name })) },
            cash: Trade.readNumber($('cash')), ...dates()
        };
    }

    /** 결과에 영향을 주는 값만 늘어놓은 글. 켠 것만 봅니다 */
    function signature(input) {
        const c = input.config;
        const sorted = o => Object.keys(o || {}).sort().map(k => [k, o[k]]);
        const on = group => Object.keys(c[group] || {}).sort().filter(k => c[group][k].on)
            .map(k => [k, sorted(c[group][k].params), c[group][k].priority || 0]);
        return JSON.stringify([c.market, c.symbols.map(s => s.symbol), Number(input.cash), input.start, input.end, c.bar,
            on('methods'), on('filters'), on('guards'), sorted(c.limits), sorted(c.cost)]);
    }

    /** 조건 한 문장. 지금 화면의 조건과 저장한 조건에 함께 씁니다 */
    function describe(input) {
        const c = input.config;
        const names = c.symbols.map(s => s.name || s.symbol);
        const what = names.length === 1 ? Lab.josa(names[0], '을', '를')
            : names.length <= 4 ? `${names.join(', ')} ${COUNT[names.length]} 종목을`
                : `${names.slice(0, 3).join(', ')} 등 ${names.length}개 종목을`;
        const methods = Object.entries(c.methods).filter(([, m]) => m.on).sort((a, b) => a[1].priority - b[1].priority)
            .map(([id]) => { const found = catalog && catalog.methods.find(m => m.id === id); return found ? found.name : id; });
        const how = methods.length <= 2 ? Config.ro(methods.join('·')) : `${methods[0]} 등 ${methods.length}개 기법으로`;
        const cash = money(input.cash, c.market).replace(/\.00$/, '') + (c.market === 'KR' ? '을' : '를');
        return `${what} ${how}, ${cash} 가지고 ${input.start}부터 ${input.end}까지 매매한 것으로 계산합니다.`;
    }

    /** 분봉으로 도는지(서버와 같은 기준) */
    function intraday(config) {
        const flatten = config.guards.flatten;
        return editor.enabled().some(m => m.timeframe === 'intraday') || !!(flatten && flatten.on && flatten.params.scope === 'all');
    }

    function sizeNotes(input) {
        const fine = intraday(input.config);
        const days = input.start && input.end ? weekdays(input.start, input.end) : 0;
        const perDay = fine ? Math.ceil(390 / parseInt(input.config.bar, 10)) : 1;
        const count = symbols.length * perDay;
        const limit = catalog.lab.method.max_bars;
        let big = '';
        if (count && days * count > limit) {
            const allowed = Math.floor(limit / count);
            const calendar = Math.floor(allowed / 5) * 7 + allowed % 5;
            const longest = catalog.bars[catalog.bars.length - 1];
            const other = fine && input.config.bar !== longest.value ? `${longest.label}봉을 고르세요` : '종목을 줄이세요';
            big = `약 ${calendar}일까지 계산할 수 있습니다. 기간을 줄이거나 ${other}.`;
        }
        const long = fine && input.start && input.end && toMs(input.end) - toMs(input.start) > 60 * DAY_MS;
        return { big, long };
    }

    function update() {
        if (!editor) return;
        const custom = period.get() === 'custom';
        $('custom').hidden = !custom;
        $('cash-unit').textContent = market.get() === 'KR' ? '원' : '달러';
        const range = catalog.lab.cash[market.get()];
        $('cash-range').textContent = `${money(range.min, market.get()).replace(/\.00$/, '')}부터 ${money(range.max, market.get()).replace(/\.00$/, '')}까지`;
        $('end').max = yesterday(market.get());
        const input = body();
        const on = editor.enabled().length;
        $('counts').textContent = `종목 ${symbols.length}개, 켠 기법 ${on}개`;
        const missing = !symbols.length ? '종목을 하나 이상 골라 주세요.'
            : !on ? '기법을 하나 이상 켜 주세요.'
                : typeof input.cash !== 'number' ? '시작 금액을 적어 주세요.'
                    : !input.start || !input.end ? '기간을 정해 주세요.' : '';
        $('sentence').replaceChildren(...Trade.dated(missing || Lab.dateProblem(input.start, input.end) || describe(input)));
        const size = sizeNotes(input);
        $('size').textContent = size.big;
        $('size').hidden = !size.big;
        $('slow').hidden = !size.long;
        $('stale').hidden = shownKey === null || signature(input) === shownKey;
    }

    function save() {
        store.save({
            market: market.get(), symbols: symbols.map(s => ({ ...s })), cash: $('cash').value, period: period.get(),
            start: $('start').value, end: $('end').value, config: editor.value()
        });
    }

    // ---------------------------------------------------------------- 종목
    function drawSymbols() {
        $('symbols').replaceChildren(...symbols.map((item, n) => el('li', { 'data-path': `symbols.${n} symbols.${n}.symbol symbols.${n}.name` },
            el('div', { class: 'lab-item' },
                el('span', { class: 'lab-item-name' }, el('b', { text: item.name }),
                    item.name === item.symbol ? null : el('span', { class: 'tr-small', text: item.symbol })),
                el('button', {
                    class: 'tr-btn', type: 'button', text: '빼기', 'aria-label': item.symbol + ' 빼기',
                    onClick: () => { symbols.splice(n, 1); $('add-note').textContent = ''; drawSymbols(); update(); }
                })))));
    }

    function add(found) {
        const most = catalog ? catalog.max_symbols : 0;
        if (!catalog) return;
        if (symbols.some(s => s.symbol === found.symbol)) { $('add-note').textContent = '이미 고른 종목입니다.'; return; }
        if (symbols.length >= most) { $('add-note').textContent = `종목은 ${most}개까지입니다.`; return; }
        $('add-note').textContent = '';
        symbols.push({ symbol: found.symbol, name: found.name });
        drawSymbols();
        update();
    }

    async function changeMarket(next) {
        const before = restoreMarket;
        if (symbols.length && !await window.butlerConfirm('시장을 바꾸면 고른 종목이 비워지고 설정이 그 시장의 기본값으로 바뀝니다. 바꿀까요?', { okText: '바꾸기' })) {
            market.set(before);
            return;
        }
        restoreMarket = next;
        picker.setMarket(next);
        symbols = [];
        $('cash').value = CASH[next];
        $('add-note').textContent = '';
        if (editor) editor.setMarket(next);
        drawSymbols();
        update();
    }

    function write(s) {
        symbols = s.symbols.map(i => ({ ...i }));
        restoreMarket = s.market;
        market.set(s.market);
        picker.setMarket(s.market);
        period.set(s.period);
        $('cash').value = s.cash;
        const end = yesterday(s.market);
        $('start').value = s.start || monthsUpTo(end, 3);
        $('end').value = s.end || end;
        editor.set(s.config);
        drawSymbols();
        update();
    }

    function example() {
        const config = JSON.parse(JSON.stringify(catalog.defaults.US));
        const preset = catalog.presets.find(p => p.id === EXAMPLE_PRESET) || catalog.presets[0];
        preset.methods.forEach(id => { if (config.methods[id]) config.methods[id].on = true; });
        return { ...EXAMPLE, config };
    }

    function ready(found) {
        if (catalog) return;
        catalog = found;
        const start = pending || store.load() || example();
        pending = null;
        editor = Config.create($('editor'), { catalog, config: start.config, onChange: update });
        $('catalog-state').replaceChildren();
        write(start);
        lock();
    }

    async function loadCatalog() {
        $('catalog-state').replaceChildren(el('p', { class: 'tr-small', role: 'status', text: '설정 목록을 불러오는 중입니다.' }));
        try { ready(await api.get('/catalog')); }
        catch (e) {
            if (catalog) return;
            $('catalog-state').replaceChildren(el('div', { class: 'tr-banner', role: 'alert' }, el('p', { text: e.message }),
                el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: loadCatalog })));
        }
    }

    // ---------------------------------------------------------------- 계산 진행
    function remembered() {
        try { return localStorage.getItem(JOB_KEY); } catch (e) { return null; }
    }
    function keep(id) {
        try {
            if (id) localStorage.setItem(JOB_KEY, id);
            else localStorage.removeItem(JOB_KEY);
        } catch (e) { /* 저장 못 해도 이 화면에서는 이어서 보입니다 */ }
    }

    function lock() {
        const busy = sending || !!jobId;
        $('submit').disabled = busy || !catalog;
        $('submit').textContent = busy ? '계산하는 중' : '계산하기';
    }

    /** 좁은 화면이거나 결과 자리가 화면 위로 벗어나 있으면 그리로 갑니다 */
    function reveal(node) {
        if (Lab.current() !== 'method') return;
        if (Lab.narrow.matches || node.getBoundingClientRect().top < 0) Lab.goTo(node);
    }

    function showProgress(status, note) {
        $('progress').hidden = false;
        $('empty').hidden = true;
        $('progress-note').textContent = note || $('progress-note').textContent;
        $('progress-note').hidden = !$('progress-note').textContent;
        const pct = Math.max(0, Math.min(100, Math.round(status.pct || 0)));
        $('bar').value = pct;
        $('pct').textContent = pct + '%';
        if ($('message').textContent !== status.message) $('message').textContent = status.message || '';
    }

    function endJob() {
        jobId = null;
        pollSeq++;
        clearTimeout(timer);
        $('progress').hidden = true;
        $('progress-note').textContent = '';
        $('message').textContent = '';
        $('cancel').disabled = false;
        lock();
    }

    function banner(text, buttonText, action) {
        $('banner').replaceChildren(el('p', {}, Trade.dated(text)),
            ...(action ? [el('button', { class: 'tr-btn', type: 'button', text: buttonText, onClick: action })] : []));
        $('banner').hidden = false;
    }

    function follow(id, note) {
        jobId = id;
        keep(id);
        misses = 0;
        $('banner').hidden = true;
        $('status').className = 'tr-small';
        $('status').textContent = '';
        lock();
        showProgress({ pct: 0, message: '계산 상태를 확인하는 중입니다.' }, note);
        poll();
    }

    async function poll() {
        clearTimeout(timer);
        const mine = ++pollSeq;
        const id = jobId;
        if (!id) return;
        const again = () => { timer = setTimeout(poll, document.hidden ? 5000 : 1000); };
        let status;
        try { status = await api.get('/lab/jobs/' + encodeURIComponent(id)); }
        catch (e) {
            if (mine !== pollSeq) return;
            if (e.status === 404) {
                keep(null);
                endJob();
                if (shownKey === null) $('empty').hidden = false;
                return;
            }
            if (++misses <= 5) { again(); return; }
            $('message').textContent = '계산 상태를 확인하지 못하고 있습니다.';
            banner('서버와 연결이 끊겨 진행을 확인하지 못합니다. 계산은 서버에서 계속됩니다.', '다시 확인', () => follow(id));
            return;
        }
        if (mine !== pollSeq) return;
        misses = 0;
        $('banner').hidden = true;
        if (status.state === 'downloading' || status.state === 'running') {
            showProgress(status);
            again();
            return;
        }
        endJob();
        if (status.state === 'done') {
            show(status.result, status.input, id);
            return;
        }
        keep(null);
        if (shownKey === null) $('empty').hidden = false;
        if (status.state === 'canceled') $('status').textContent = '취소했습니다. 조건은 그대로 있습니다.';
        else {
            banner(status.message || '계산하지 못했습니다.', '다시 해 보기', () => $('form').requestSubmit());
            $('banner').scrollIntoView({ block: 'nearest' });
        }
    }

    async function submit() {
        if (sending || jobId || !editor) return;
        sending = true;
        lock();
        Trade.clearErrors($('form'));
        $('banner').hidden = true;
        $('status').className = 'tr-small';
        $('status').textContent = '';
        const request = body();
        try {
            const started = await api.post('/lab/method', request);
            save();
            sending = false;
            follow(started.job_id);
            reveal($('output'));
        } catch (e) {
            sending = false;
            if (e.status === 409 && e.job_id) {
                follow(e.job_id, '이미 계산 중인 시험이 있어 그것부터 보여 줍니다.');
                reveal($('output'));
            } else if (e.status === 422 && e.fields.length) {
                const rest = e.fields.filter(f => !editor.owns(f.path));
                if (rest.length) Trade.showErrors($('form'), { fields: rest });
                editor.setErrors(e.fields);
            } else if (e.status === 422) Trade.showErrors($('form'), e);
            else banner(e.message, '다시 해 보기', e.status === 503 || e.status === 0 ? () => $('form').requestSubmit() : null);
            lock();
        }
    }

    async function cancel() {
        const id = jobId;
        if (!id) return;
        $('cancel').disabled = true;
        try { await api.post('/lab/jobs/' + encodeURIComponent(id) + '/cancel'); }
        catch (e) {
            if (e.status !== 404) {      // 404 는 이미 끝난 것이라 다음 확인에서 보입니다
                $('cancel').disabled = false;
                window.butlerToast(e.message, 'error');
                return;
            }
        }
        if (jobId === id) poll();
    }

    // ---------------------------------------------------------------- 결과
    function section(title, ...children) {
        return el('section', { class: 'lab-section' }, title ? el('h3', { text: title }) : null, children);
    }

    function tally(rows, m) {
        const total = row => row.pnl + (row.open_pnl || 0);          // 아직 안 판 것까지. 더하면 위의 전체 손익과 같습니다
        return el('ul', { class: 'lab-rows' }, Object.values(rows).sort((a, b) => total(b) - total(a)).map(row =>
            el('li', { class: 'lab-line' },
                el('span', { class: 'lab-row-title' }, row.name + ' ', Lab.signed(total(row), Lab.signedMoney(total(row), unit(m)))),
                row.open_pnl ? el('span', { class: 'tr-small tr-num', text: `아직 안 판 것 ${Lab.signedMoney(row.open_pnl, unit(m))} 포함` }) : null,
                el('span', { class: 'tr-small tr-num', text: `판 횟수 ${row.closes}번, 이긴 비율 ${row.closes ? Math.round(row.win_rate_pct) + '%' : '–'}, 비용 ${money(row.cost, m)}` }))));
    }

    /** 종목의 일봉에 사고판 날을 표시합니다. {node, open(종목, 날짜), destroy()} */
    function tradeChart(out, input, names) {
        const m = out.data.market;
        const day = seconds => marketDate(seconds * 1000, m);
        const bySymbol = new Map();
        out.trades.forEach(t => bySymbol.set(t.symbol, [...(bySymbol.get(t.symbol) || []), t]));
        const list = Array.from(bySymbol.keys()).sort((a, b) => bySymbol.get(b).length - bySymbol.get(a).length);
        const select = el('select', { class: 'tr-select mt-2', 'aria-label': '차트로 볼 종목' }, list.map(s => el('option', { value: s, text: names[s] || s })));
        const chartHost = el('div', { class: 'mt-2' });
        const detail = el('div', { class: 'lab-reason', hidden: true });
        const message = el('p', { class: 'tr-small', role: 'status' });
        const node = section('언제 사고팔았나',
            el('p', { class: 'tr-small', text: '빨간 화살표는 산 날, 파란 화살표는 판 날입니다. 누르면 그날의 까닭이 나옵니다. 하루에 여러 번이면 화살표 하나로 모았습니다.'
                + (out.trades_total > out.trades.length ? ` 최근 ${Chart.number(out.trades.length)}건만 표시했습니다.` : '') }),
            list.length > 1 ? select : null, chartHost, detail, message);
        const chart = Charts.priceChart(chartHost, { currency: unit(m), onPick: (date, marked) => show(marked || date) });
        let events = [];
        let current = null;
        let loaded = false;
        let wanted = null;
        let seq = 0;

        /** 날짜와 방향마다 하나씩. 차트의 글자 겹침 계산에 맞게 이른 날부터 */
        function eventsOf(symbol) {
            const groups = new Map();
            const put = (date, side, t) => {
                const key = date + side;
                if (!groups.has(key)) groups.set(key, { date, side, rows: [] });
                groups.get(key).rows.push(t);
            };
            bySymbol.get(symbol).forEach(t => {
                put(day(t.buy_ts), 'BUY', t);
                if (!t.open) put(day(t.sell_ts), 'SELL', t);
            });
            return Array.from(groups.values()).map(g => {
                const word = g.side === 'BUY' ? '샀다' : '팔았다';
                const stop = g.side === 'SELL' && STOPS.includes(g.rows[0].reason_code);
                return { ...g, word: g.rows.length > 1 ? g.rows.length + '번' : stop ? '손절' : word };
            }).sort((a, b) => a.date < b.date ? -1 : a.date > b.date ? 1 : 0);
        }
        function show(date) {
            const rows = events.filter(e => e.date === date).flatMap(e => e.rows.map(t => ({ t, buy: e.side === 'BUY', ts: e.side === 'BUY' ? t.buy_ts : t.sell_ts })))
                .sort((a, b) => a.ts - b.ts);
            if (!rows.length) return;
            const when = ts => out.data.bar === '1d' ? date : `${date} ${marketTime(ts, m)}`;      // 일봉으로는 하루 가운데 언제인지 모릅니다
            chart.setPick(date);
            detail.replaceChildren(...rows.slice(0, DAY_ROWS).map(({ t, buy, ts }) => el('div', { class: 'lab-reason-item' },
                el('p', {}, el('b', { class: buy ? 'tr-up' : 'tr-down', text: `${when(ts)} ${buy ? '샀습니다' : '팔았습니다'}. ` }),
                    `${money(buy ? t.buy_price : t.sell_price, m)}, ${Chart.number(t.qty, 4)}주`),
                el('p', { class: 'tr-small', text: '까닭: ' + (buy ? t.buy_reason : t.reason) }))),
                ...(rows.length > DAY_ROWS ? [el('p', { class: 'tr-small', text: `이날 모두 ${rows.length}번입니다. 나머지는 아래 기록에 있습니다.` })] : []));
            detail.hidden = false;
        }
        function go() {
            if (!wanted) return;
            chart.focusDate(wanted, FOCUS_BARS);
            show(wanted);
            wanted = null;
        }
        async function open(symbol, date) {
            wanted = date || null;
            if (current === symbol) { if (loaded) go(); return; }
            const mine = ++seq;
            current = symbol;
            loaded = false;
            select.value = symbol;
            detail.hidden = true;
            events = eventsOf(symbol);
            chart.setPick(null);
            chart.setTrades([]);
            chart.setBars([]);
            message.replaceChildren('차트를 받는 중입니다.');
            try {
                const from = toDay(toMs(input.start) - 31 * DAY_MS);
                const data = await api.get(`/lab/bars?market=${m}&symbol=${encodeURIComponent(symbol)}&start=${from}&end=${encodeURIComponent(input.end)}`);
                if (mine !== seq) return;
                chart.setBars(data.bars);
                chart.setTrades(events);
                loaded = true;
                message.replaceChildren();
                go();
            } catch (e) {
                if (mine !== seq) return;
                current = null;
                message.replaceChildren('차트를 그리지 못했습니다. ' + e.message + ' ',
                    el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: () => open(symbol, date) }));
            }
        }
        select.addEventListener('change', () => open(select.value));
        open(list[0]);
        return { node, open, destroy() { seq++; chart.destroy(); } };
    }

    function tradeRow(t, m, names, methods, onChart) {
        const day = seconds => marketDate(seconds * 1000, m);
        const detail = el('div', { class: 'lab-trade-detail', hidden: true },
            el('p', {}, el('b', { text: '산 까닭 ' }), t.buy_reason),
            t.open ? el('p', { class: 'tr-small', text: '아직 팔지 않았습니다.' }) : el('p', {}, el('b', { text: '판 까닭 ' }), t.reason),
            el('p', { class: 'tr-small', text: `${methods[t.method] || t.method}, ${Chart.number(t.qty, 4)}주` }),
            el('div', {}, el('button', { class: 'tr-btn', type: 'button', text: '차트에서 보기', onClick: () => onChart(t.symbol, day(t.buy_ts)) })));
        const sold = t.open ? `아직 가지고 있음, 마지막 가격 ${money(t.last_price, m)}` : `${day(t.sell_ts)} ${money(t.sell_price, m)}에 팖`;
        const button = el('button', { class: 'lab-row-button', type: 'button', 'aria-expanded': 'false' },
            el('span', { class: 'lab-row-title' }, (names[t.symbol] || t.symbol) + ' ',
                Lab.signed(t.pnl, `${Lab.signedMoney(t.pnl, unit(m))} (${Chart.pct(t.pnl_pct)})`)),
            el('span', { class: 'tr-small tr-num' }, Trade.dated(`${day(t.buy_ts)} ${money(t.buy_price, m)}에 삼`)),
            el('span', { class: 'tr-small tr-num' }, Trade.dated(`${sold}, 들고 있던 날 ${t.days}일`)));
        button.addEventListener('click', () => {
            detail.hidden = !detail.hidden;
            button.setAttribute('aria-expanded', String(!detail.hidden));
        });
        return el('li', {}, button, detail);
    }

    /** 이 조건(종목·설정·금액)을 채운 가상 계좌 만들기 3단계로 갑니다 (paper-create.js 가 읽습니다) */
    function makeAccount(input) {
        const note = el('p', { class: 'tr-small', role: 'status' });
        const button = el('button', { class: 'tr-btn', type: 'button', text: '이 설정으로 가상 계좌 만들기', onClick: () => {
            const c = input.config;
            try {
                localStorage.setItem('trading.paper.draft', JSON.stringify({
                    market: c.market, name: '', cash: Number(input.cash).toLocaleString('en-US', { maximumFractionDigits: 6 }),
                    symbols: c.symbols.map(s => ({ symbol: s.symbol, name: s.name || s.symbol })),
                    config: { ...c, id: '', name: '', symbols: [] }
                }));
            } catch (e) {
                note.textContent = '이 브라우저에는 조건을 옮길 수 없습니다. 가상매매 화면에서 직접 골라 주세요.';
                return;
            }
            location.href = '/vwap/paper#new/3';
        } });
        return el('section', { class: 'lab-section' }, button, note);
    }

    /** 결과를 그립니다. 돌려주는 함수는 차트를 치웁니다 */
    function render(host, out, input, extra) {
        const m = out.data.market;
        const s = out.summary;
        const pct = v => Lab.signed(v, Chart.pct(v));
        const names = Object.fromEntries(input.config.symbols.map(i => [i.symbol, i.name || i.symbol]));
        const methods = Object.fromEntries([...(catalog ? catalog.methods.map(x => [x.id, x.name]) : []),
            ...Object.entries(out.by_method).map(([id, row]) => [id, row.name])]);

        const table = Lab.compareTable(['이 설정', '그냥 나눠 사 두기'], [
            ['마지막 금액', money(s.final, m), money(s.hold_final, m)],
            ['수익률', pct(s.return_pct), pct(s.hold_return_pct)],
            ['가장 많이 떨어졌을 때', pct(s.max_drawdown_pct), pct(s.hold_max_drawdown_pct)]
        ]);
        const rate = s.closes ? `${Math.round(s.win_rate_pct)}%` : '–';
        const facts = [
            ['판 횟수', `${s.closes}번`],
            ['이긴 비율', rate + (s.few_trades && s.closes ? ' (거래가 적어 우연일 수 있습니다)' : '')],
            ['수수료·세금', money(s.fees, m)],
            ['체결 오차', money(s.slippage, m)],
            ['끝까지 가지고 있던 종목', `${s.open_positions}개`]
        ];

        const halves = out.halves;
        const half = !halves ? null : section('앞 절반과 뒤 절반',
            Lab.compareTable(['이 설정', '그냥 나눠 사 두기'], [
                ['앞 절반', pct(halves.first.return_pct), pct(halves.first.hold_pct)],
                ['뒤 절반', pct(halves.second.return_pct), pct(halves.second.hold_pct)]
            ]),
            el('p', { class: 'tr-small' }, Trade.dated(`앞 절반은 ${halves.first.from}부터 ${halves.first.to}까지, 뒤 절반은 ${halves.second.from}부터 ${halves.second.to}까지입니다.`)),
            el('p', { class: 'tr-small', text: '앞뒤 결과가 크게 다르면 기법보다 그때의 장세 덕분일 수 있습니다.' }));

        const skipped = out.skipped.slice().sort((a, b) => b.count - a.count);
        const why = !skipped.length ? null : section('왜 사지 않았나',
            el('p', { class: 'tr-small', text: '판단할 때마다 센 횟수입니다.' }),
            el('ul', { class: 'lab-rows' }, skipped.map(row => el('li', { class: 'lab-line' },
                el('span', { class: 'lab-row-title', text: `${row.name} ${Chart.number(row.count)}번` }),
                el('span', { class: 'tr-small' }, Trade.dated('예: ' + row.example))))));

        const trades = out.trades;
        const view = trades.length ? tradeChart(out, input, names) : null;
        const onChart = (symbol, date) => { view.open(symbol, date); Lab.goTo(view.node); };
        const record = section('사고판 기록',
            trades.length ? el('p', { class: 'tr-small', text: '줄을 누르면 까닭이 펼쳐집니다.' }) : el('p', { class: 'tr-small', text: '한 번도 사지 않았습니다.' }),
            out.trades_total > trades.length ? el('p', { class: 'tr-small', text: `모두 ${Chart.number(out.trades_total)}건 가운데 최근 ${Chart.number(trades.length)}건만 보여 줍니다.` }) : null,
            Lab.pager(trades, 30, t => tradeRow(t, m, names, methods, onChart)));

        const curveHost = el('div');
        host.replaceChildren(...[
            Lab.headline(out.headline),
            table,
            el('dl', { class: 'lab-facts' }, facts.flatMap(([k, v]) => [el('dt', { text: k }), el('dd', { text: v })])),
            section(null, curveHost),
            half,
            Object.keys(out.by_method).length ? section('기법별 성적', tally(out.by_method, m)) : null,
            Object.keys(out.by_symbol).length ? section('종목별 성적', tally(out.by_symbol, m)) : null,
            why,
            view && view.node,
            record,
            Lab.notes(out.notes),
            makeAccount(input),
            extra
        ].filter(Boolean));

        // 5일 이하의 촘촘한 곡선은 하루로 합치지 않고 시장의 날짜·시각으로 그립니다
        const dayCount = new Set(out.curve.map(p => marketDate(p.t * 1000, m))).size;
        const fine = dayCount <= 5 && out.curve.length > dayCount;
        const line = key => out.curve.map(p => ({ time: fine ? p.t : marketDate(p.t * 1000, m), value: p[key] }));
        const chart = Charts.lineChart(curveHost, {
            currency: unit(m), timeZone: fine ? ZONES[m] : null,
            series: [{ name: '이 설정', colorKey: 'line1', data: line('equity') }, { name: '나눠 사 두기', colorKey: 'hold', data: line('hold') }]
        });
        return () => { chart.destroy(); if (view) view.destroy(); };
    }

    function show(out, input, id) {
        try {
            if (cleanup) cleanup();
            cleanup = null;
            const names = input.config.symbols.map(s => s.name || s.symbol).join('·');
            $('empty').hidden = true;
            $('result-wrap').hidden = false;
            cleanup = render($('result'), out, input, Lab.saveBlock('method', id, `기법 시험 ${names}`));
            shownKey = signature(input);
            update();
            $('status').className = 'sr-only';
            $('status').textContent = out.headline;
            reveal($('result-wrap'));
        } catch (e) {
            console.error(e);
            banner('화면을 그리는 중 문제가 생겼습니다. 새로고침해 주세요.');
        }
    }

    Lab.views.method = {
        describe,
        init() {
            const panel = document.getElementById('panel-method');
            const changed = () => update();
            market = Lab.segment($('market'), changeMarket);
            period = Lab.segment($('period'), changed);
            picker = Trade.symbolPicker($('picker'), { market: 'US', label: '더할 종목 이름이나 코드', onPick: add });
            Trade.moneyInput($('cash'));
            panel.addEventListener('input', changed);
            panel.addEventListener('change', changed);
            $('form').addEventListener('submit', e => { e.preventDefault(); submit(); });
            $('again').addEventListener('click', () => $('form').requestSubmit());
            $('cancel').addEventListener('click', cancel);
            document.addEventListener('visibilitychange', () => { if (!document.hidden && jobId && misses <= 5) poll(); });
            lock();
        },
        catalog: ready,
        show() {
            if (!catalog) loadCatalog();
        },
        /** 화면을 연 뒤 앞서 시작한 시험이 있으면 이어서 보입니다 */
        resume() {
            const id = remembered();
            if (id) follow(id);
        },
        fill(input) {
            const state = {
                market: input.config.market,
                symbols: input.config.symbols.map(s => ({ symbol: s.symbol, name: s.name || s.symbol })),
                cash: Number(input.cash).toLocaleString('en-US', { maximumFractionDigits: 6 }),
                period: 'custom', start: input.start, end: input.end,
                config: { ...input.config, id: '', name: '', symbols: [] }
            };
            if (catalog) write(state);
            else pending = state;
        },
        renderSaved(host, record) {
            return render(host, record.output, record.input, null);
        }
    };
})();
