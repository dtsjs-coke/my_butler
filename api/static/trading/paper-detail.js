/* 계좌 상세. paper.js 뒤에 불러옵니다. 가상 계좌와 실거래(real.js)가 함께 씁니다.
 * 5초마다 계좌만 다시 읽고 바뀐 글자만 바꿉니다. 성적·곡선·기록은 장부 번호(seq)가 바뀌었을 때와 30분마다 읽습니다.
 * 실거래는 ButlerPaper.parts.accountDetail(root, 'real', extend) 로 부릅니다. extend(kit) 가 돌려주는 것이 다른 점입니다.
 *      build(u)          화면 위·아래와 조각의 자리를 잡습니다(u 는 함께 쓰는 조각)
 *      draw(data)        읽을 때마다. 내용을 보여 줄 수 없으면 false
 *      post(body)        설정 저장 요청(비밀번호를 물을 수 있음)
 *      holdingExtra(row) 가진 종목 줄에 덧붙이기
 *      beforeEditor      설정 칸 사이에 끼울 조각(종목 목록)
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Charts = window.ButlerCharts;
    const Config = window.ButlerConfig;
    const Ruler = window.ButlerPriceRuler;
    const Paper = window.ButlerPaper;
    const { el, api } = Trade;
    const { setText, setDated, setSigned, keyed, money, signedMoney, when, clock, dayLabel, QUIET, unit } = Paper;

    const HISTORY_EVERY = 30 * 60 * 1000;
    const CHART_RETRY_MS = 60 * 1000;
    const RANGES = [['week', '1주', 7], ['month', '1달', 31], ['all', '전체', 0]];
    const ZONES = { US: 'America/New_York', KR: 'Asia/Seoul' };
    const OFF_SEEN = 'trading.paper.offNotice';
    const SECTIONS = ['methods', 'filters', 'guards'];
    const TABS = [['now', '지금'], ['log', '기록'], ['config', '설정']];
    const NOTIFY = [['summary', '하루 요약'], ['trades', '체결마다'], ['none', '받지 않음']];
    const OPS = { '<': '미만', '<=': '이하', '>': '초과', '>=': '이상', '==': '' };
    const clone = v => JSON.parse(JSON.stringify(v));

    // ---------------------------------------------------------------- 조건 목록
    function amount(v, u) {
        if (typeof v !== 'number') return '–';
        if (u === '$') return Chart.money(v, 'USD');
        if (u === '원') return Chart.money(v, 'KRW');
        return Chart.number(v, 2) + (u || '');
    }

    /** 확인한 조건. holding 이면 파는 조건이라 통과하지 못한 것은 '아직' 입니다.
     *  groups: [{title, checks:[{label, value, target, op, ok, unit, note}]}] */
    function drawChecks(host, groups, holding) {
        const key = JSON.stringify([groups, holding]);
        if (host.dataset.key === key) return;
        host.dataset.key = key;
        let first = true;
        const rows = groups.map(group => el('div', {}, el('h4', { text: group.title }), el('ul', {}, group.checks.map(c => {
            const bold = !c.ok && first;
            if (bold) first = false;
            const target = typeof c.target === 'number' ? `, 기준 ${amount(c.target, c.unit)} ${OPS[c.op] || ''}`.trimEnd() : '';
            const value = typeof c.value === 'number' ? `현재 ${amount(c.value, c.unit)}${target}` : '';
            return el('li', { class: bold ? 'is-first' : '' },
                el('span', { text: c.ok ? '✓ 통과' : holding ? '– 아직' : '✕ 막힘' }),
                el('span', {}, c.label, value ? el('span', { class: 'tr-small tr-num', text: ' ' + value }) : null,
                    !c.ok && c.note ? [el('br'), ...Trade.dated(c.note)] : null));
        }))));
        host.replaceChildren(...(rows.length ? rows : [el('p', { class: 'tr-small', text: '확인한 조건이 없습니다. 판단한 뒤에 보입니다.' })]));
    }

    /** 서버의 checks('method:<기법>', 'filter:<기법>:<거르개>')를 기법별로 묶습니다 */
    function groupChecks(checks, config, catalog) {
        const names = list => Object.fromEntries((list || []).map(x => [x.id, x.name]));
        const methods = names(catalog && catalog.methods);
        const filters = names(catalog && catalog.filters);
        const priority = id => ((config.methods || {})[id] || {}).priority || 99;
        const found = Object.entries(checks || {}).map(([key, list]) => {
            const [kind, method, filter] = key.split(':');
            return { method, filter: kind === 'filter' ? filter : '', checks: list };
        });
        found.sort((a, b) => priority(a.method) - priority(b.method) || (a.filter ? 1 : 0) - (b.filter ? 1 : 0));
        return found.filter(g => g.checks.length).map(g => ({
            title: (methods[g.method] || g.method) + (g.filter ? `, 거르개 ${filters[g.filter] || g.filter}` : ''), checks: g.checks
        }));
    }

    // ---------------------------------------------------------------- 펼치는 줄
    function expander(text, body, onOpen) {
        const button = el('button', { class: 'tr-pos-more', type: 'button', 'aria-expanded': 'false' }, text);
        body.hidden = true;
        button.addEventListener('click', () => {
            body.hidden = !body.hidden;
            button.setAttribute('aria-expanded', String(!body.hidden));
            if (!body.hidden && onOpen) onOpen();
        });
        return button;
    }

    // ---------------------------------------------------------------- 가진 종목의 차트
    /** 처음 펼칠 때 받고, 장부가 바뀌면 다시 받습니다 */
    function symbolChart(aid, symbol, market) {
        const note = el('p', { class: 'tr-small', role: 'status' });
        const host = el('div');
        const detail = el('div', { class: 'tr-marks', hidden: true });
        const node = el('div', {}, note, host, detail);
        let chart = null;
        let marks = [];
        let loadedSeq = null;
        let busy = false;
        let retryAt = 0;                            // 받지 못했으면 화면이 새로 읽힐 때마다 다시 부르지 않습니다

        function showMarks(t) {
            const rows = marks.filter(m => m.t === t);
            if (!rows.length) return;
            detail.replaceChildren(...rows.map(m => el('div', {},
                el('p', {}, el('b', { class: m.side === 'BUY' ? 'tr-up' : 'tr-down',
                    text: `${when(m.ts)} ${m.side === 'BUY' ? '샀습니다' : '팔았습니다'}. ` }),
                `${money(m.price, market)}, ${Chart.number(m.qty, 4)}주`),
                el('p', { class: 'tr-small' }, Trade.dated('까닭: ' + (m.reason || '남긴 까닭이 없습니다.'))))));
            detail.hidden = false;
        }

        async function load(seq, opened) {
            if (busy || loadedSeq === seq || (!opened && Date.now() < retryAt)) return;
            busy = true;
            if (!chart) note.textContent = '차트를 받는 중입니다. 몇 초 걸릴 수 있습니다.';
            try {
                const data = await api.get(`/accounts/${aid}/bars?symbol=${encodeURIComponent(symbol)}`);
                if (!data.bars.length) throw new Error('시세를 받지 못했습니다. 잠시 뒤 다시 열어 주세요.');
                if (!chart) {
                    chart = Charts.priceChart(host, {
                        currency: unit(market), timeZone: data.bar === '1d' ? null : ZONES[market], label: symbol + ' 가격 차트',
                        onPick: (day, marked) => { if (marked !== null) showMarks(marked); }
                    });
                }
                marks = data.marks;
                chart.setBars(data.bars);
                chart.setTrades(marks.map(m => ({ date: m.t, side: m.side, code: m.reason_code })));
                note.textContent = `${data.bar === '1d' ? '일' : data.bar.replace('m', '분')}봉, ${market === 'US' ? '미국' : '한국'} 시각. ▲ 산 곳, ▼ 판 곳을 누르면 까닭이 나옵니다.`;
                loadedSeq = seq;
            } catch (e) {
                retryAt = Date.now() + CHART_RETRY_MS;
                note.textContent = e.message;
            } finally {
                busy = false;
            }
        }
        return { node, load, destroy() { if (chart) chart.destroy(); chart = null; } };
    }

    Paper.parts = { drawChecks, groupChecks, expander, symbolChart };

    // ---------------------------------------------------------------- 화면
    Paper.views.detail = (root, aid) => accountDetail(root, aid, null);
    Paper.parts.accountDetail = accountDetail;

    function accountDetail(root, aid, extend) {
        const loading = el('p', { class: 'tr-small', role: 'status', text: '불러오는 중입니다.' });
        let ui = null;
        let data = null;              // 마지막으로 읽은 계좌
        let catalog = null;
        let gone = false;
        let readSeq = 0;
        root.replaceChildren(loading);

        // 설정
        let saved = null;             // 서버에 저장된 설정
        let editor = null;
        let base = null;              // 저장된 값 그대로일 때의 editor.value()
        let flags = '';               // 마지막으로 본 스위치·순서
        let queue = Promise.resolve();
        let saving = 0;
        let conflict = false;
        // 성적·곡선·기록
        let stats = null;
        let statsSeq = null;
        let statsAt = 0;
        let curve = null;
        let range = 'all';
        const log = { rows: [], next: null, kind: 'all', loaded: false };

        const accountPath = tail => `/accounts/${aid}${tail || ''}`;

        /** 누른 것 하나: 잠그고, 끝나면 말하고, 바로 다시 읽습니다 */
        async function act(button, work, done, note) {
            button.disabled = true;
            if (note) note.textContent = '';
            try {
                await work();
                if (done) window.butlerToast(done, 'success');
            } catch (e) {
                if (note) note.textContent = Paper.explain(e);
                else window.butlerToast(Paper.explain(e), 'error');
            } finally {
                button.disabled = false;
                if (!gone) Paper.now();
            }
        }
        const run = (button, body, done) => act(button, () => api.post(accountPath('/run'), body), done);
        // 실거래만 있는 것. 가상이면 null
        const page = extend ? extend({
            accountPath, act,
            get data() { return data; }, get saved() { return saved; }, get catalog() { return catalog; }
        }) : null;

        // ------------------------------------------------------------ 처음 한 번 만들기
        /** 가상 계좌의 윗부분: 이름, 켜고 끄기, 자동 정지 */
        function buildPaperHead(u) {
            u.name = el('h2', { class: 'tr-acct-title' });
            u.state = el('span', { class: 'tr-tag' });
            u.toggle = el('button', { class: 'tr-btn tr-primary', type: 'button', onClick: () => {
                const on = data.running;
                run(u.toggle, { action: on ? 'stop' : 'start' }, on ? '매매를 멈췄습니다.' : '매매를 시작했습니다.');
            } });
            u.pause = el('button', { class: 'tr-btn', type: 'button', onClick: () => {
                const paused = data.buy_paused;
                run(u.pause, { action: paused ? 'resume_buy' : 'pause_buy' }, paused ? '새로 사기를 다시 시작했습니다.' : '새로 사기를 멈췄습니다.');
            } });
            u.pauseHelp = el('p', { class: 'tr-small' });
            u.sellAll = el('button', { class: 'tr-btn', type: 'button', text: '모두 팔고 멈추기', onClick: async () => {
                if (!await window.butlerConfirm('가진 종목을 모두 지금 가격에 팔고 매매를 멈춥니다. 판 것은 되돌릴 수 없습니다.', { okText: '모두 팔기', danger: true })) return;
                run(u.sellAll, { action: 'sell_all_stop' }, '모두 팔고 멈춥니다. 장이 닫혀 있으면 다음 장에서 팝니다.');
            } });
            u.menu = el('details', { class: 'tr-details tr-acct-menu' }, el('summary', { text: '다른 멈추기' }),
                u.pause, u.pauseHelp, u.sellAll,
                el('p', { class: 'tr-small', text: '가진 종목을 지금 가격에 모두 판 뒤 멈춥니다.' }));
            u.stopHint = el('p', { class: 'tr-small tr-acct-gap' });
            u.stopNote = el('p', { class: 'tr-small' });

            u.autoText = el('p');
            u.autoNote = el('p');
            u.ack = el('button', { class: 'tr-btn tr-primary', type: 'button', onClick: () => run(u.ack, { action: 'start', acknowledge: true },
                data.run.stop_when_flat ? '남은 종목을 모두 팔고 멈춥니다.' : '매매를 다시 시작했습니다.') });
            u.leave = el('button', { class: 'tr-btn', type: 'button', text: '팔지 않고 꺼 두기',
                onClick: () => run(u.leave, { action: 'stop' }, '꺼 두었습니다. 가진 종목은 그대로입니다.') });
            u.auto = el('div', { class: 'tr-banner', role: 'alert', hidden: true }, u.autoText, u.autoNote, el('div', { class: 'tr-acct-row' }, u.ack, u.leave));

            u.error = el('div', { class: 'tr-banner', role: 'alert', hidden: true });
        }

        function build() {
            const u = {};
            const h = (title, ...children) => el('section', { class: 'tr-acct-section' }, el('h3', { class: 'tr-acct-h' }, title), children);
            if (!page) buildPaperHead(u);

            u.equity = el('p', { class: 'tr-acct-big' });
            u.change = el('b', { class: 'tr-num' });
            u.hold = el('span', { class: 'tr-num' });
            u.day = el('p', { class: 'tr-num' });
            u.dayValue = el('span');
            u.dayLabel = el('span');
            u.day.append(u.dayLabel, u.dayValue);
            u.cash = el('p', { class: 'tr-small tr-num' });
            u.reason = el('p', { class: 'tr-acct-gap' });
            u.decided = el('p', { class: 'tr-small' });

            // 곡선
            const seg = el('div', { class: 'tr-seg', role: 'group', 'aria-label': '기간' }, RANGES.map(([id, label]) =>
                el('button', { type: 'button', text: label, 'aria-pressed': String(id === range), onClick: () => {
                    range = id;
                    Array.from(seg.children).forEach((b, n) => b.setAttribute('aria-pressed', String(RANGES[n][0] === range)));
                    drawCurve();
                } })));
            u.curveHost = el('div', { class: 'tr-acct-gap' });
            u.curveNote = el('p', { class: 'tr-small', role: 'status' });
            u.gaps = el('div');
            u.holdNote = el('p', { class: 'tr-small' });
            const curveSection = el('section', { class: 'tr-acct-section' },
                el('div', { class: 'tr-acct-between' }, el('h3', { class: 'tr-acct-h', text: '내 계좌와 그냥 보유' }), seg),
                u.curveNote, u.curveHost, u.holdNote, u.gaps);

            u.holdTitle = el('span');
            u.holdings = el('ul');
            u.noHolding = el('p', { class: 'tr-small', text: '가진 종목이 없습니다.' });
            u.waiting = el('ul');

            // 설정
            u.editorHost = el('div');
            u.configNote = el('p', { class: 'tr-small', role: 'status' });
            u.offNote = el('p', { class: 'tr-banner', hidden: true,
                text: '기법을 끄면 새로 사기만 멈추고(걸어 둔 매수 주문도 취소), 이미 산 종목은 끝까지 관리합니다.' });
            u.conflict = el('div', { class: 'tr-banner', role: 'alert', hidden: true },
                el('p', { text: '다른 창에서 먼저 바꿨습니다. 새로 불러오면 여기서 적던 값은 사라집니다.' }),
                el('button', { class: 'tr-btn', type: 'button', text: '새로 불러오기', onClick: reload }));
            u.saveButton = el('button', { class: 'tr-btn tr-primary', type: 'button', text: '저장', onClick: saveValues });
            u.saveBar = el('div', { class: 'tr-save-bar tr-acct-between', hidden: true },
                el('span', { text: '바꾼 값은 저장해야 적용됩니다.' }),
                el('span', { class: 'tr-acct-row' },
                    el('button', { class: 'tr-btn', type: 'button', text: '되돌리기', onClick: () => { rebuild(saved); u.configNote.textContent = '되돌렸습니다.'; } }),
                    u.saveButton));
            const methods = h('기법과 설정', u.offNote, u.conflict, u.configNote, u.editorHost);

            // 종목 목록
            u.symbolSummary = el('summary');
            u.symbolList = el('ul');
            u.symbolPicker = el('div');
            u.symbolNote = el('p', { class: 'tr-small', role: 'status' });
            const symbols = el('details', { class: 'tr-details tr-acct-section tr-symbols' }, u.symbolSummary,
                el('p', { class: 'tr-small', text: '봇은 이 종목 안에서만 새로 삽니다.' }),
                u.symbolList, el('div', { class: 'tr-acct-gap' }, u.symbolPicker), u.symbolNote);

            // 기록
            const kinds = [['all', '전체'], ['buy', '산 것'], ['sell', '판 것']];
            const kindSeg = el('div', { class: 'tr-seg', role: 'group', 'aria-label': '기록 고르기' }, kinds.map(([id, label]) =>
                el('button', { type: 'button', text: label, 'aria-pressed': String(id === log.kind), onClick: () => {
                    log.kind = id;
                    Array.from(kindSeg.children).forEach((b, n) => b.setAttribute('aria-pressed', String(kinds[n][0] === id)));
                    drawLog();
                } })));
            u.log = el('ul', { class: 'tr-log' });
            u.logNote = el('p', { class: 'tr-small', role: 'status' });
            u.more = el('button', { class: 'tr-btn tr-acct-gap', type: 'button', text: '더 보기', hidden: true,
                onClick: () => act(u.more, () => loadLog(log.next), null, u.logNote) });
            const history = h('기록', kindSeg, u.log, u.logNote, u.more);

            // 실거래는 종목 목록을 설정의 '맡길 돈' 바로 아래에 둡니다(configEditor 의 afterMoney)
            const manage = page ? null : buildManage(u);
            if (page) u.symbols = symbols;

            // 좁은 화면에서는 셋 가운데 하나만 보입니다(trading.css 의 data-tab). 넓으면 모두 보이고 이 줄은 숨습니다
            u.holdSection = h(u.holdTitle, u.noHolding, u.holdings);
            const cols = el('div', { class: 'tr-acct-cols', dataset: { tab: 'now' } },
                el('div', {},
                    el('div', { dataset: { part: 'now' } }, curveSection, u.holdSection, h('기다리는 종목', u.waiting)),
                    el('div', { dataset: { part: 'log' } }, history)),
                el('div', { dataset: { part: 'config' } }, methods, page ? null : symbols, manage));
            const tabs = el('div', { class: 'tr-seg tr-acct-tabs', role: 'group', 'aria-label': '볼 것', dataset: { value: 'now' } },
                TABS.map(([id, label]) => el('button', { type: 'button', text: label, dataset: { v: id } })));
            const tabSeg = Trade.segment(tabs, id => { cols.dataset.tab = id; });
            u.showTab = id => { tabSeg.set(id); cols.dataset.tab = id; };
            u.cols = cols;
            u.equityBox = el('div', {}, u.equity, el('p', {}, u.change, '  ', u.hold), u.day, u.cash);
            u.body = el('div', {},
                u.equityBox, u.reason, u.decided, u.stopHint, u.menu,
                tabs, cols, u.saveBar);

            ui = u;
            if (page) { page.build(u); return; }
            root.replaceChildren(
                el('div', { class: 'tr-acct-between' }, el('a', { class: 'tr-btn tr-config-link', href: '#', text: '계좌 목록' }), u.toggle),
                el('div', { class: 'tr-acct-row tr-acct-gap' }, u.name, el('span', { class: 'tr-tag', text: '가상' }), u.state),
                u.stopNote, u.auto, u.error, u.body);
        }

        // ------------------------------------------------------------ 더 보기
        function buildManage(u) {
            const note = el('p', { class: 'tr-small', role: 'status' });
            const field = (label, input, path) => el('div', { class: 'tr-field', 'data-path': path },
                el('label', {}, el('span', { class: 'tr-small', text: label }), input));
            const input = (attrs) => el('input', { class: 'tr-input', type: 'text', autocomplete: 'off', ...attrs });
            const form = (submit, ...children) => {
                const node = el('form', { class: 'tr-inline-form', novalidate: true }, ...children);
                node.addEventListener('submit', e => { e.preventDefault(); submit(node); });
                return node;
            };
            /** 칸이 있는 요청: 틀리면 칸 옆에 */
            async function send(node, button, work, done) {
                button.disabled = true;
                note.textContent = '';
                Trade.clearErrors(node);
                try {
                    await work();
                    window.butlerToast(done, 'success');
                } catch (e) {
                    if (e.status === 422 && e.fields.length) {
                        Trade.showErrors(node, { fields: e.fields.map(f => ({ path: f.path.replace(/^config\./, ''), message: f.message })) });
                    } else note.textContent = Paper.explain(e);
                } finally {
                    button.disabled = false;
                    if (!gone) Paper.now();
                }
            }

            u.rename = input({ maxlength: '30' });
            const renameButton = el('button', { class: 'tr-btn', type: 'submit', text: '이름 바꾸기' });
            const rename = form(node => send(node, renameButton,
                () => saveConfig(next => { next.name = u.rename.value.trim(); }), '이름을 바꿨습니다.'),
            field('계좌 이름', u.rename, 'name'), renameButton);

            const notifyNote = el('p', { class: 'tr-small', role: 'status' });
            u.notify = el('div', { class: 'tr-seg', role: 'group', 'aria-label': '디스코드 알림' }, NOTIFY.map(([id, label]) =>
                el('button', { type: 'button', text: label, 'aria-pressed': 'false', dataset: { v: id }, onClick: e =>
                    act(e.currentTarget, () => saveConfig(next => { next.notify = id; }), '알림을 바꿨습니다.', notifyNote) })));
            const notify = el('div', {}, el('p', { class: 'tr-small', text: '디스코드 알림' }), u.notify,
                el('p', { class: 'tr-small', text: '하루 요약은 장이 끝난 뒤 한 번 옵니다. 자동으로 멈추면 바로 알립니다. 받지 않음을 고르면 둘 다 오지 않습니다.' }), notifyNote);

            const cashInput = Trade.moneyInput(input({}));
            u.cashLabel = el('span', { class: 'tr-small' });
            const depositButton = el('button', { class: 'tr-btn', type: 'submit', text: '돈 넣기' });
            const move = (node, op, button) => send(node, button, async () => {
                await api.post(accountPath('/cash'), { op, amount: Trade.readNumber(cashInput) });
                cashInput.value = '';
            }, op === 'deposit' ? '돈을 넣었습니다.' : '돈을 뺐습니다.');
            const withdrawButton = el('button', { class: 'tr-btn', type: 'button', text: '돈 빼기' });
            const cash = form(node => move(node, 'deposit', depositButton),
                el('div', { class: 'tr-field', 'data-path': 'amount' }, el('label', {}, u.cashLabel, cashInput)),
                depositButton, withdrawButton);
            withdrawButton.addEventListener('click', () => move(cash, 'withdraw', withdrawButton));

            const copyName = input({ maxlength: '30' });
            const copyButton = el('button', { class: 'tr-btn', type: 'submit', text: '복사' });
            const copy = form(node => send(node, copyButton, async () => {
                const made = await api.post(accountPath('/copy'), { name: copyName.value.trim() });
                copyName.value = '';
                location.hash = made.id;
            }, '설정을 복사해 새 계좌를 만들었습니다.'), field('같은 설정의 새 계좌 이름', copyName, 'name'), copyButton);

            const backtest = el('button', { class: 'tr-btn', type: 'button', text: '이 설정으로 백테스트', onClick: () => toLab(note) });

            const resetCash = Trade.moneyInput(input({}));
            u.resetCash = resetCash;
            u.resetLabel = el('span', { class: 'tr-small' });
            const resetButton = el('button', { class: 'tr-btn', type: 'submit', text: '처음부터 다시' });
            const reset = form(async node => {
                if (data.running) { note.textContent = '켜져 있는 계좌입니다. 먼저 매매를 멈춰 주세요.'; return; }
                if (!await window.butlerConfirm('가진 종목과 걸어 둔 주문을 없애고 성적을 처음부터 다시 셉니다. 지난 기록은 목록에 남습니다. 되돌릴 수 없습니다.', { okText: '처음부터 다시', danger: true })) return;
                send(node, resetButton, async () => {
                    await api.post(accountPath('/reset'), { cash: Trade.readNumber(resetCash) });
                    statsSeq = null;
                    log.loaded = false;
                }, '처음부터 다시 시작할 수 있게 비웠습니다.');
            }, el('div', { class: 'tr-field', 'data-path': 'cash' }, el('label', {}, u.resetLabel, resetCash)), resetButton);

            const archive = el('button', { class: 'tr-btn', type: 'button', text: '보관', onClick: () => {
                if (data.running) { note.textContent = '켜져 있는 계좌입니다. 먼저 매매를 멈춰 주세요.'; return; }
                const on = !data.archived;
                act(archive, async () => {
                    await api.post(accountPath('/archive'), { archived: on });
                    if (on) location.hash = '';
                }, on ? '보관했습니다. 계좌 목록 아래에서 다시 꺼낼 수 있습니다.' : '다시 꺼냈습니다.', note);
            } });
            u.archive = archive;

            u.remove = Paper.confirmByName(() => (data ? data.name : ''), async typed => {
                await api.post(accountPath('/delete'), { confirm_name: typed });
                window.butlerToast('삭제했습니다.', 'success');
                location.hash = '';
            });
            u.runningNote = el('p', { class: 'tr-small', text: '켜져 있는 동안에는 처음부터 다시, 보관, 삭제를 할 수 없습니다. 먼저 매매를 멈춰 주세요.' });
            return el('details', { class: 'tr-details tr-acct-section' }, el('summary', { text: '더 보기' }),
                note, rename, notify, cash, copy, el('p', {}, backtest), u.runningNote, reset,
                el('p', { class: 'tr-acct-row' }, archive), u.remove.node);
        }

        /** 백테스트 화면의 '기법 시험'에 이 설정을 채웁니다 (lab-method.js 가 읽는 모양) */
        function toLab(note) {
            const market = data.market;
            const limits = catalog.lab.cash[market];
            const cash = Math.max(limits.min, Math.min(limits.max, Math.round(data.invested)));
            try {
                localStorage.setItem('trading.lab.method', JSON.stringify({
                    market, symbols: saved.symbols.map(s => ({ symbol: s.symbol, name: s.name || s.symbol })),
                    cash: cash.toLocaleString('en-US'), period: '3m', start: '', end: '',
                    config: { ...saved, id: '', name: '', symbols: [] }
                }));
            } catch (e) {
                note.textContent = '이 브라우저에는 설정을 옮길 수 없습니다. 백테스트 화면에서 직접 골라 주세요.';
                return;
            }
            location.href = '/vwap/lab#method';
        }

        // ------------------------------------------------------------ 설정
        const valuesOf = c => JSON.stringify([c.bar, c.limits, c.cost, c.real_limits, SECTIONS.map(s =>
            Object.keys(c[s]).sort().map(id => [id, c[s][id].params]))]);
        const flagsOf = c => JSON.stringify(SECTIONS.map(s =>
            Object.keys(c[s]).sort().filter(id => c[s][id].on).map(id => [id, c[s][id].priority || 0])));
        const dirty = () => !!editor && valuesOf(editor.value()) !== valuesOf(base);
        const appliesText = () => data.running ? '1분 안에 적용됩니다.' : '저장했습니다.';

        /** 저장은 차례대로. 언제나 그때의 저장된 설정 위에 바꿀 것만 얹습니다 */
        function saveConfig(patch) {
            saving++;
            const job = queue.then(async () => {
                if (conflict) throw Object.assign(new Error('다른 창에서 먼저 바꿨습니다. 새로 불러온 뒤 다시 바꿔 주세요.'), { code: 'REV_CONFLICT', fields: [] });
                const next = clone(saved);
                patch(next);
                try {
                    const body = { config: next, rev: saved.rev };
                    const done = await (page ? page.post(body) : api.post(accountPath('/config'), body));
                    saved = done.config;
                } catch (e) {
                    if (e.code === 'REV_CONFLICT') { conflict = true; ui.conflict.hidden = false; }
                    throw e;
                }
            }).finally(() => { saving--; });
            queue = job.catch(() => {});
            return job;
        }

        /** 저장된 설정으로 다시 그립니다. typed 가 있으면 적던 값은 남깁니다 */
        function rebuild(config, typed) {
            const focused = document.activeElement && ui.editorHost.contains(document.activeElement)
                ? document.activeElement.getAttribute('aria-label') || document.activeElement.id : '';
            editor.set(config);
            base = editor.value();
            if (typed) {
                const merged = clone(base);
                merged.bar = typed.bar;
                merged.limits = typed.limits;
                merged.cost = typed.cost;
                if (typed.real_limits) merged.real_limits = typed.real_limits;
                SECTIONS.forEach(s => Object.keys(merged[s]).forEach(id => { if (typed[s][id]) merged[s][id].params = typed[s][id].params; }));
                editor.set(merged);
            }
            flags = flagsOf(editor.value());
            drawMethodStats();
            ui.saveBar.hidden = !dirty();
            if (focused) {
                const again = Array.from(ui.editorHost.querySelectorAll('button, input, select'))
                    .find(n => (n.getAttribute('aria-label') || n.id) === focused);
                if (again) again.focus({ preventScroll: true });
            }
        }

        /** 스위치나 순서가 바뀌면 그것만 바로 저장합니다 */
        function saveSwitches(value) {
            const wasOn = id => !!(saved.methods[id] && saved.methods[id].on);
            const turnedOff = Object.keys(value.methods).some(id => wasOn(id) && !value.methods[id].on);
            ui.configNote.textContent = '저장하는 중입니다.';
            Trade.clearErrors(ui.editorHost);
            saveConfig(next => SECTIONS.forEach(s => Object.entries(value[s]).forEach(([id, row]) => {
                if (!next[s][id]) next[s][id] = clone(base[s][id]);
                next[s][id].on = row.on;
                if (s === 'methods' && Number.isInteger(row.priority)) next[s][id].priority = row.priority;
            }))).then(() => {
                if (gone) return;
                ui.configNote.textContent = appliesText();
                if (turnedOff && !seenOffNotice()) ui.offNote.hidden = false;
                Paper.now();
            }, e => {
                if (gone) return;
                ui.configNote.textContent = '저장하지 못해 원래대로 되돌렸습니다. ' + Paper.explain(e);
                if (e.code === 'REV_CONFLICT') { ui.configNote.textContent = '저장하지 못했습니다.'; return; }   // 적던 것을 버리지 않습니다
                rebuild(saved, editor.value());
                if (e.status === 422) editor.setErrors(e.fields);
            });
        }

        function seenOffNotice() {
            try {
                if (localStorage.getItem(OFF_SEEN)) return true;
                localStorage.setItem(OFF_SEEN, '1');
            } catch (e) { /* 매번 보여 줍니다 */ }
            return false;
        }

        function saveValues() {
            const typed = editor.value();
            ui.saveButton.disabled = true;
            ui.configNote.textContent = '저장하는 중입니다.';
            Trade.clearErrors(ui.editorHost);
            saveConfig(next => {
                next.bar = typed.bar;
                next.limits = typed.limits;
                next.cost = typed.cost;
                if (typed.real_limits) next.real_limits = typed.real_limits;
                SECTIONS.forEach(s => Object.keys(typed[s]).forEach(id => {
                    if (!next[s][id]) next[s][id] = clone(typed[s][id]);
                    else next[s][id].params = typed[s][id].params;
                }));
            }).then(() => {
                if (gone) return;
                base = typed;
                ui.saveBar.hidden = !dirty();
                ui.configNote.textContent = appliesText();
                Paper.now();
            }, e => {
                if (gone) return;
                ui.configNote.textContent = e.status === 422 ? '적은 값을 확인해 주세요.' : Paper.explain(e);
                if (e.status === 422) editor.setErrors(e.fields);
            }).finally(() => { ui.saveButton.disabled = false; });
        }

        async function reload() {
            try {
                const fresh = await api.get(accountPath());
                if (gone) return;
                saved = fresh.config;
                conflict = false;
                ui.conflict.hidden = true;
                rebuild(saved);
                ui.configNote.textContent = '새로 불러왔습니다.';
                Paper.now();
            } catch (e) { ui.configNote.textContent = e.message; }
        }

        function onConfig(value) {
            ui.saveBar.hidden = !dirty();
            const now = flagsOf(value);
            if (now === flags) return;
            flags = now;
            saveSwitches(value);
        }

        /** 다른 창에서 바꾼 설정 따라가기 */
        function followConfig(config) {
            if (!saved) { saved = config; return; }
            if (saving || conflict || !(config.rev > saved.rev)) return;
            if (dirty()) { conflict = true; ui.conflict.hidden = false; return; }
            saved = config;
            if (editor) rebuild(saved);
        }

        function makeEditor() {
            if (editor || !catalog || !saved) return;
            editor = Config.create(ui.editorHost, { catalog, config: saved, onChange: onConfig, afterMoney: ui.symbols || null });
            base = editor.value();
            flags = flagsOf(base);
            const picker = Trade.symbolPicker(ui.symbolPicker, { market: saved.market, label: '더할 종목 이름이나 코드', onPick: addSymbol });
            ui.clearPicker = picker.clear;
            drawMethodStats();
        }

        /** 기법 줄 아래에 성적 */
        function drawMethodStats() {
            if (!editor || !stats) return;
            catalog.methods.forEach(m => {
                const row = ui.editorHost.querySelector(`[data-path~="methods.${m.id}"]`);
                if (!row) return;
                let line = row.querySelector('.tr-method-stats');
                const found = stats.by_method[m.id];
                if (!found) { if (line) line.remove(); return; }
                if (!line) {
                    line = el('p', { class: 'tr-small tr-num tr-method-stats' });
                    row.insertBefore(line, row.children[1]);
                }
                const total = found.pnl + (found.open_pnl || 0);
                const rate = found.closes ? `${Math.round(found.win_rate_pct)}%` : '–';
                line.replaceChildren(`판 횟수 ${found.closes}번, 이긴 비율 ${rate}, 손익 `,
                    Trade.signed(total, signedMoney(total, data.market)), found.open_pnl ? ' (안 판 것 포함)' : '');
            });
        }

        // ------------------------------------------------------------ 종목 목록
        function changeSymbols(change, message) {
            ui.symbolNote.textContent = '저장하는 중입니다.';
            saveConfig(next => { next.symbols = change(next.symbols); }).then(() => {
                if (gone) return;
                ui.symbolNote.textContent = message + (data.running ? ' 1분 안에 적용됩니다.' : '');
                drawSymbols();
                drawWaiting();
                Paper.now();
            }, e => { if (!gone) ui.symbolNote.textContent = '저장하지 못했습니다. ' + Paper.explain(e); });
        }
        function addSymbol(found) {
            if (saved.symbols.some(s => s.symbol === found.symbol)) { ui.symbolNote.textContent = '이미 있는 종목입니다.'; return; }
            if (saved.symbols.length >= catalog.max_symbols) { ui.symbolNote.textContent = `종목은 ${catalog.max_symbols}개까지입니다.`; return; }
            changeSymbols(list => [...list, { symbol: found.symbol, name: found.name }], `${Trade.josa(found.name, '을', '를')} 더했습니다.`);
        }
        function removeSymbol(item) {
            const held = data.holdings.some(h => h.symbol === item.symbol);
            const ordered = data.pending.some(o => o.symbol === item.symbol && o.side === 'BUY');
            const message = `${Trade.josa(item.name || item.symbol, '을', '를')} 뺐습니다.`
                + (held ? ' 새로 사지 않고, 가진 것은 끝까지 관리합니다.' : '')
                + (ordered ? ' 걸어 둔 매수 주문도 1분 안에 취소됩니다.' : '');
            changeSymbols(list => list.filter(s => s.symbol !== item.symbol), message);
        }
        function drawSymbols() {
            const list = saved.symbols || [];
            setText(ui.symbolSummary, `종목 목록 ${list.length}개`);
            keyed(ui.symbolList, list, s => s.symbol, item => {
                const title = el('b');
                const code = el('span', { class: 'tr-small' });
                const row = { current: item };
                row.button = el('button', { class: 'tr-btn', type: 'button', text: '빼기', onClick: () => removeSymbol(row.current) });
                row.node = el('li', { class: 'tr-symbol' }, el('span', {}, title, code), row.button);
                row.draw = next => {
                    row.current = next;
                    setText(title, next.name || next.symbol);
                    setText(code, next.name && next.name !== next.symbol ? next.symbol : '');
                    row.button.setAttribute('aria-label', (next.name || next.symbol) + ' 빼기');
                };
                return row;
            }, (row, item) => row.draw(item));
        }

        // ------------------------------------------------------------ 가진 종목·기다리는 종목
        // 방금 사거나 판 종목은 다음 판단까지 줄이 없습니다
        const decisionRow = symbol => (data.decision && data.decision.symbols.find(r => r.symbol === symbol)) || null;
        const judged = () => data.decided_at ? `${clock(data.decided_at)} 판단` : '';

        function holdingRow(h) {
            const market = data.market;
            const u = {
                name: el('b'), qty: el('span', { class: 'tr-small tr-num' }), pnl: el('span', { class: 'tr-num' }),
                ruler: el('div', { class: 'tr-acct-gap' }), why: el('span'), judged: el('p', { class: 'tr-small' }),
                checks: el('div', { class: 'tr-checks' }), sellNote: el('p', { class: 'tr-small' })
            };
            const symbol = h.symbol;
            const chart = symbolChart(aid, symbol, market);
            const body = el('div', { class: 'tr-pos-body' }, chart.node, u.judged, u.checks);
            u.sell = el('button', { class: 'tr-btn', type: 'button', onClick: async () => {
                if (!await window.butlerConfirm(`${Trade.josa(u.name.textContent, '을', '를')} 지금 가격에 모두 팝니다. 장이 닫혀 있으면 다음 장에서 팝니다. 오늘은 이 종목을 다시 사지 않습니다.`, { okText: '팔기' })) return;
                act(u.sell, () => api.post(accountPath('/sell'), { symbol }), '팔기를 받았습니다.');
            } });
            const more = expander(u.why, body, () => { row.open = true; chart.load(data.seq, true); });
            u.actions = el('div', { class: 'tr-acct-row' }, u.sell);
            const node = el('li', { class: 'tr-pos' },
                el('div', { class: 'tr-pos-top' },
                    el('div', { class: 'tr-pos-name' }, el('p', {}, u.name, ' ', u.qty), u.pnl), u.actions),
                u.sellNote, u.ruler, more, body);
            const row = { node, u, chart, body, symbol, open: false, destroy: () => chart.destroy() };
            if (page) page.holdingExtra(row);
            return row;
        }
        function updateHolding(row, h) {
            const u = row.u;
            const market = data.market;
            const title = h.name || h.symbol;
            setText(u.name, title);
            setText(u.qty, `${Chart.number(h.qty, 4)}주`);
            setSigned(u.pnl, h.pnl, `${signedMoney(h.pnl, market)} (${Chart.pct(h.pnl_pct)})`);
            const values = { current: h.last_price, entry: h.entry_price, target: h.target_price, stop: h.stop_price };
            const key = JSON.stringify(values);
            if (row.ruled !== key) {
                row.ruled = key;
                Ruler.render(u.ruler, values, { currency: unit(market) });
            }
            const found = decisionRow(h.symbol);
            const then = !data.running ? '꺼져 있어 판단하지 않습니다.' : h.reason || '다음 판단을 기다립니다.';
            setDated(u.why, `${Config.ro(h.method_name)} 샀습니다. ${then}`);
            const selling = data.run.sell_now.includes(h.symbol);
            setText(u.sell, selling ? '파는 중' : '팔기');
            u.sell.disabled = selling || !data.running;
            u.sell.setAttribute('aria-label', title + (selling ? ' 파는 중' : ' 팔기'));
            setText(u.sellNote, data.running ? '' : '매매를 켠 뒤에 팔 수 있습니다.');
            u.sellNote.hidden = data.running;
            setText(u.judged, found ? `${judged()} 때 확인한 조건` : '');
            drawChecks(u.checks, found ? groupChecks(found.checks, data.config, catalog) : [], true);
            if (row.open && !row.body.hidden) row.chart.load(data.seq);
        }

        function waitingRow() {
            const u = {
                name: el('b'), tag: el('span', { class: 'tr-tag', text: '주문 걸어 둠' }), why: el('span'),
                ruler: el('div'), rulerNote: el('p', { class: 'tr-small' }),
                judged: el('p', { class: 'tr-small' }), checks: el('div', { class: 'tr-checks' })
            };
            const body = el('div', { class: 'tr-pos-body' }, u.judged, u.checks);
            const node = el('li', { class: 'tr-pos' }, el('p', {}, u.name, ' ', u.tag), u.ruler, u.rulerNote, expander(u.why, body), body);
            return { node, u };
        }
        function updateWaiting(row, item) {
            const u = row.u;
            const market = data.market;
            const order = data.pending.find(o => o.symbol === item.symbol && o.side === 'BUY');
            const found = decisionRow(item.symbol);
            setText(u.name, item.name || item.symbol);
            u.tag.hidden = !order;
            u.ruler.hidden = u.rulerNote.hidden = !order;
            if (order) {
                const values = { current: data.prices[item.symbol], buy: order.kind === 'limit' ? order.price : order.trigger };
                const key = JSON.stringify(values);
                if (row.ruled !== key) {
                    row.ruled = key;
                    Ruler.render(u.ruler, values, { currency: unit(market) });
                }
                setText(u.rulerNote, order.kind === 'breakout' ? `${money(order.trigger, market)}를 넘으면 삽니다.` : '');
                u.rulerNote.hidden = order.kind !== 'breakout';
            }
            setDated(u.why, !data.running ? '꺼져 있어 판단하지 않습니다.' : found ? found.reason
                : !data.decision && data.reason || '다음 판단을 기다립니다.');
            setText(u.judged, found ? `${judged()} 때 확인한 조건` : '');
            drawChecks(u.checks, found ? groupChecks(found.checks, data.config, catalog) : [], false);
        }
        function drawWaiting() {
            const held = new Set(data.holdings.map(h => h.symbol));
            const list = (saved.symbols || []).slice();
            const listed = new Set(list.map(s => s.symbol));
            data.pending.forEach(o => { if (!listed.has(o.symbol)) { listed.add(o.symbol); list.push({ symbol: o.symbol, name: o.name }); } });
            keyed(ui.waiting, list.filter(s => !held.has(s.symbol)), s => s.symbol, waitingRow, updateWaiting);
        }

        // ------------------------------------------------------------ 곡선과 기록
        function points() {
            const all = stats.curve;
            const days = RANGES.find(r => r[0] === range)[2];
            const from = days && all.length ? all[all.length - 1].ts - days * 86400 : 0;
            return all.filter(p => p.ts >= from);
        }
        function drawCurve() {
            if (!stats) return;
            const shown = points();
            const series = [
                shown.map(p => ({ time: p.ts, value: p.equity })),
                shown.map(p => ({ time: p.ts, value: typeof p.hold_pct === 'number' ? p.invested * (1 + p.hold_pct / 100) : null }))
            ];
            setText(ui.curveNote, stats.curve.length < 2 ? '아직 그릴 기록이 없습니다. 매매를 켜 두면 30분마다 한 점씩 쌓입니다.' : '');
            ui.curveNote.hidden = stats.curve.length >= 2;
            ui.curveHost.hidden = stats.curve.length < 2;
            if (stats.curve.length < 2) return;
            if (curve) curve.update(series);
            else {
                curve = Charts.lineChart(ui.curveHost, {
                    currency: unit(data.market), timeZone: 'Asia/Seoul', height: 220,
                    series: [{ name: '내 계좌', colorKey: 'line1', data: series[0] }, { name: '그냥 보유했다면', tag: '그냥 보유', colorKey: 'hold', data: series[1] }]
                });
            }
        }

        const MOVES = { open: '시작 금액', reset: '처음부터 다시 시작', deposit: '넣은 돈', withdraw: '뺀 돈' };
        function logRow(e, names) {
            const market = data.market;
            const node = el('li', {}, el('p', { class: 'tr-small tr-num', text: when(e.ts) }));
            const name = names[e.symbol] || e.symbol;
            if (e.type === 'buy' || e.type === 'sell') {
                const sold = e.type === 'sell';
                const word = !sold ? '샀다' : ['STOP_LOSS', 'METHOD_STOP'].includes(e.reason_code) ? '손절' : '팔았다';
                node.append(el('p', {}, el('b', { class: sold ? 'tr-down' : 'tr-up', text: word + ' ' }),
                    `${name} ${Chart.number(e.qty, 4)}주, ${money(e.price, market)}`,
                    sold && typeof e.pnl === 'number' ? [', 손익 ', Trade.signed(e.pnl, signedMoney(e.pnl, market))] : null));
                if (e.reason) node.append(el('p', { class: 'tr-small' }, Trade.dated('까닭: ' + e.reason)));
            } else if (MOVES[e.type]) {
                const value = e.type === 'open' || e.type === 'reset' ? e.cash : e.amount;
                node.append(el('p', {}, `${MOVES[e.type]} ${money(value, market)}`));
            } else if (e.type === 'split') {
                node.append(el('p', { text: `${name} 주식 분할: 수량과 가격을 맞췄습니다.` }));
            } else node.append(el('p', {}, Trade.dated([name, e.reason || '계좌 기록을 바로잡았습니다.'].filter(Boolean).join(' '))));
            return node;
        }
        function drawLog() {
            if (!log.loaded) return;
            const rows = log.rows.filter(e => log.kind === 'all' || e.type === log.kind);
            // 새 줄만 더해 읽던 자리를 지킵니다
            const key = e => `${log.stamp}:${e.seq}`;
            keyed(ui.log, rows, key, e => ({ node: logRow(e, data.names) }), () => {});
            setText(ui.logNote, rows.length ? '' : log.next ? '여기까지에는 없습니다. 더 보기를 눌러 주세요.' : '아직 기록이 없습니다.');
            ui.more.hidden = !log.next;
        }
        /** before 가 있으면 더 옛것, 없으면 새로 생긴 것 */
        async function loadLog(before) {
            const page = await api.get(accountPath('/ledger?limit=30' + (before ? '&before=' + before : '')), QUIET);
            if (gone) return;
            const newest = log.rows.length ? log.rows[0].seq : 0;
            if (before) {
                log.rows.push(...page.rows.filter(e => e.seq < log.rows[log.rows.length - 1].seq));
                log.next = page.next_before;
            } else {
                const last = page.rows.length ? page.rows[page.rows.length - 1].seq : 0;
                const restarted = !log.loaded || (page.rows[0] && page.rows[0].seq < newest) || last > newest + 1;
                if (restarted) {
                    log.rows = page.rows;
                    log.next = page.next_before;
                    log.stamp = (log.stamp || 0) + 1;
                } else log.rows.unshift(...page.rows.filter(e => e.seq > newest));
                log.loaded = true;
            }
            drawLog();
        }

        async function loadHistory() {
            const seq = data.seq;
            const next = await api.get(accountPath('/stats'), QUIET);
            if (gone) return;
            await loadLog(null);
            if (gone) return;
            stats = next;
            statsSeq = seq;
            statsAt = Date.now();
            drawCurve();
            drawMethodStats();
        }

        // ------------------------------------------------------------ 값 바꾸기
        /** 가상 계좌의 윗부분. 내용을 보여 줄 수 없으면 false */
        function drawPaperHead() {
            const u = ui;
            const run_ = data.run;
            setText(u.name, data.name);
            const stopped = !!run_.auto_stop;
            setText(u.state, Paper.stateText(data));

            const broken = !!data.error && (data.cash === null || !data.config || !data.config.symbols);
            u.body.hidden = broken;
            u.toggle.hidden = broken || stopped || data.archived;
            setText(u.toggle, data.running ? '매매 멈추기' : '매매 시작');
            u.menu.hidden = !data.running || stopped || run_.stop_when_flat;
            setText(u.pause, data.buy_paused ? '새로 사기 다시 시작' : '새로 사기만 멈추기');
            setText(u.pauseHelp, data.buy_paused ? '지금은 새로 사지 않고, 가진 종목의 팔기와 손절만 합니다.' : '새로 사지 않고, 가진 종목의 팔기와 손절은 계속합니다.');

            u.auto.hidden = !stopped || broken;
            if (stopped) {
                setDated(u.autoText, `${run_.auto_stop.at ? when(run_.auto_stop.at) + '에 자동으로 멈췄습니다. ' : '자동으로 멈췄습니다. '}${run_.auto_stop.text}`);
                // 멈추기 전에 눌러 둔 팔기는 다시 시작하면 이어집니다
                const all = run_.stop_when_flat && data.holdings.length > 0;
                const some = !all && data.holdings.some(h => run_.sell_now.includes(h.symbol));
                setText(u.autoNote, all ? '모두 팔고 멈추던 중이었습니다. 다시 시작하면 남은 종목을 마저 팔고 멈춥니다.'
                    : some ? '팔기를 눌러 둔 종목은 다시 시작하면 바로 팝니다.' : '');
                u.autoNote.hidden = u.leave.hidden = !all && !some;
                setText(u.ack, all ? '확인했습니다. 마저 팔기' : '확인했습니다. 다시 시작');
            }
            const holding = data.holdings.length > 0;
            setText(u.stopNote, '멈춰 있는 동안에는 손절도 하지 않습니다. 가진 종목은 그대로 둡니다.');
            u.stopNote.hidden = !holding || data.running;
            setText(u.stopHint, run_.stop_when_flat
                ? '가진 종목을 모두 판 뒤 매매를 멈춥니다. 장이 닫혀 있으면 다음 장에서 팝니다. 그만두려면 매매 멈추기를 누르세요. 아직 팔리지 않은 종목은 그대로 둡니다.'
                : '매매 멈추기를 누르면 걸어 둔 주문을 취소하고 손절도 멈춥니다. 가진 종목은 그대로 둡니다.');
            u.stopHint.hidden = !data.running || stopped;

            u.error.hidden = !data.error;
            if (data.error && u.error.dataset.text !== data.error) {
                u.error.dataset.text = data.error;
                const remove = Paper.confirmByName(() => data.name, async typed => {
                    await api.post(accountPath('/delete'), { confirm_name: typed });
                    location.hash = '';
                });
                u.error.replaceChildren(el('p', { text: data.error }), broken ? remove.node : '');
            }
            return !broken;
        }

        function draw() {
            const u = ui;
            const market = data.market;
            if (!(page ? page.draw(data) : drawPaperHead())) return false;
            const holding = data.holdings.length > 0;

            setText(u.equity, money(data.equity, market));
            const gain = data.equity - data.invested;
            setSigned(u.change, gain, `${Chart.pct(data.return_pct)} (${signedMoney(gain, market)})`);
            setText(u.hold, typeof data.hold_pct === 'number' ? '그냥 보유했다면 ' + Chart.pct(data.hold_pct) : '');
            u.day.hidden = !data.day;
            if (data.day) {
                setText(u.dayLabel, `${dayLabel(data.day)} 하루 `);
                setSigned(u.dayValue, data.day_pnl, signedMoney(data.day_pnl, market));
            }
            setText(u.cash, `남은 현금 ${money(data.cash, market)}, 넣은 돈 ${money(data.invested, market)}`);
            // 꺼져 있으면 이름 옆의 표시와 u.stopNote 로 충분합니다
            setDated(u.reason, !data.running ? '' : (data.day_halted ? '오늘은 하루 손실 한도에 닿아 새로 사지 않습니다. ' : '') + (data.reason || ''));
            setText(u.decided, judged() ? `${when(data.decided_at)}에 마지막으로 판단했습니다.` : '');
            u.decided.hidden = !judged();

            setText(u.holdTitle, `가진 종목 ${data.holdings.length}/${data.config.limits.max_positions}`);
            u.noHolding.hidden = holding;
            keyed(u.holdings, data.holdings, h => h.symbol, holdingRow, updateHolding);
            drawWaiting();
            drawSymbols();

            const gaps = data.gaps.slice(-3);
            const gapKey = JSON.stringify(gaps);
            if (u.gaps.dataset.key !== gapKey) {
                u.gaps.dataset.key = gapKey;
                u.gaps.replaceChildren(...gaps.map(g => el('p', { class: 'tr-small',
                    text: `${when(g.from)}부터 ${when(g.to)}까지는 꺼져 있어 매매하지 않았습니다.` })));
            }
            const changedList = data.hold && data.hold.symbols.join() !== data.config.symbols.map(s => s.symbol).join();
            setText(u.holdNote, !data.hold ? '그냥 보유와의 비교는 처음 매매를 켠 때부터 시작합니다.'
                : '그냥 보유는 처음 켠 때의 종목을 같은 금액씩 산 것으로 봅니다.' + (changedList ? ' 종목 목록을 바꿔도 처음 기준을 씁니다.' : ''));
            if (!page) drawManage();
            return true;
        }

        /** 가상 계좌의 '더 보기' */
        function drawManage() {
            const u = ui;
            const market = data.market;
            if (document.activeElement !== u.rename) {
                if (u.rename.dataset.from !== data.name) { u.rename.value = data.name; u.rename.dataset.from = data.name; }
            }
            if (!saving) Array.from(u.notify.children).forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === data.config.notify)));
            const unitName = market === 'KR' ? '원' : '달러';
            setText(u.cashLabel, `넣거나 뺄 금액 (${unitName})`);
            setText(u.resetLabel, `다시 시작할 금액 (${unitName})`);
            if (!u.resetCash.dataset.filled) {
                u.resetCash.dataset.filled = '1';
                u.resetCash.value = Math.round(data.invested).toLocaleString('en-US');
            }
            setText(u.archive, data.archived ? '보관에서 꺼내기' : '보관');
            u.runningNote.hidden = !data.running;
            u.remove.sync();
        }

        // ------------------------------------------------------------ 읽기
        async function loadCatalog() {
            if (catalog) return;
            catalog = await api.get('/catalog', QUIET);
        }

        async function refresh(first) {
            const mine = ++readSeq;
            const [next] = await Promise.all([api.get(accountPath(), first ? undefined : QUIET), loadCatalog()]);
            if (gone || mine !== readSeq) return;
            data = next;
            loading.hidden = true;
            if (!ui) build();
            if (data.config && data.config.symbols) followConfig(data.config);
            if (!draw()) return;
            makeEditor();
            if (data.seq !== statsSeq || Date.now() - statsAt > HISTORY_EVERY || !log.loaded) await loadHistory();
        }

        return {
            refresh, loading,
            destroy() {
                gone = true;
                if (!ui) return;
                if (curve) curve.destroy();
                if (ui.holdings.trRows) ui.holdings.trRows.forEach(row => row.destroy());
            }
        };
    }
})();
