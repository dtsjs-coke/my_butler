/* 가상 계좌 만들기 (3단계). paper.js 뒤에 불러옵니다. 적던 것은 이 브라우저에 남깁니다(비밀값 없음). */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Config = window.ButlerConfig;
    const Paper = window.ButlerPaper;
    const { el, api } = Trade;

    const KEY = 'trading.paper.draft';
    const CASH = { US: '10,000', KR: '10,000,000' };
    const QUICK = { US: [['$1,000', '1,000'], ['$10,000', '10,000'], ['$30,000', '30,000']],
        KR: [['100만', '1,000,000'], ['1,000만', '10,000,000'], ['3,000만', '30,000,000']] };
    const TITLES = ['돈', '종목', '기법'];
    const isObject = v => !!v && typeof v === 'object' && !Array.isArray(v);

    function goodConfig(c, market) {
        return isObject(c) && c.market === market && typeof c.bar === 'string'
            && ['methods', 'filters', 'guards'].every(k => isObject(c[k]) && Object.values(c[k]).every(x => isObject(x) && isObject(x.params)))
            && isObject(c.limits) && isObject(c.cost);
    }
    function load() {
        let s = null;
        try { s = JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { /* 새로 시작합니다 */ }
        const blank = { market: 'US', name: '', cash: CASH.US, symbols: [], config: null };
        if (!isObject(s) || !['US', 'KR'].includes(s.market)) return blank;
        return {
            market: s.market,
            name: typeof s.name === 'string' ? s.name : '',
            cash: typeof s.cash === 'string' ? s.cash : CASH[s.market],
            symbols: Array.isArray(s.symbols) ? s.symbols.filter(i => i && typeof i.symbol === 'string'
                && Trade.symbolRe[s.market].test(i.symbol) && typeof i.name === 'string') : [],
            config: goodConfig(s.config, s.market) ? s.config : null
        };
    }
    const forget = () => { try { localStorage.removeItem(KEY); } catch (e) { /* 남아도 해가 없습니다 */ } };

    Paper.views.new = function (root, firstStep) {
        const draft = load();
        let catalog = null;
        let editor = null;
        let step = 1;
        let gone = false;
        let busy = false;
        const save = () => { try { localStorage.setItem(KEY, JSON.stringify(draft)); } catch (e) { /* 새로 고치면 사라집니다 */ } };

        // ---- 1. 돈
        const name = el('input', { class: 'tr-input', type: 'text', maxlength: '30', id: 'pc-name', autocomplete: 'off' });
        const marketSeg = el('div', { class: 'tr-seg', role: 'group', 'aria-label': '시장', dataset: { value: draft.market } },
            el('button', { type: 'button', dataset: { v: 'US' }, text: '미국 (달러)' }),
            el('button', { type: 'button', dataset: { v: 'KR' }, text: '국내 (원)' }));
        const cash = el('input', { class: 'tr-input', type: 'text', id: 'pc-cash', autocomplete: 'off' });
        const cashUnit = el('span');
        const cashRange = el('p', { class: 'tr-small' });
        const quick = el('div', { class: 'tr-seg tr-acct-gap', role: 'group', 'aria-label': '빠른 금액' });
        const panel1 = el('div', { class: 'lab-stack' },
            el('div', {}, el('label', { class: 'tr-acct-h', for: 'pc-name', text: '계좌 이름' }), el('div', { 'data-path': 'name' }, name)),
            el('div', { class: 'tr-acct-gap' }, el('p', { class: 'tr-acct-h', text: '시장' }), el('div', { 'data-path': 'market' }, marketSeg)),
            el('div', { class: 'tr-acct-gap' }, el('label', { class: 'tr-acct-h', for: 'pc-cash', text: '시작 금액' }),
                el('div', { 'data-path': 'cash' }, el('div', { class: 'tr-config-input' }, cash, cashUnit)), cashRange, quick));

        // ---- 2. 종목
        const pickerHost = el('div');
        const addNote = el('p', { class: 'tr-small', role: 'status' });
        const chosen = el('ul');
        const count = el('p', { class: 'tr-acct-h tr-acct-gap' });
        const panel2 = el('div', {},
            el('p', { class: 'tr-acct-h', text: '종목 찾기' }), pickerHost, addNote,
            el('div', { 'data-path': 'symbols' }, count, chosen),
            el('p', { class: 'tr-small tr-acct-gap', text: '봇은 이 종목 안에서만 사고팝니다.' }));

        // ---- 3. 기법
        const editorHost = el('div');
        const summary = el('p', { class: 'tr-acct-h tr-acct-gap', role: 'status' });
        const notice = el('p', { class: 'tr-small' });
        const panel3 = el('div', {},
            el('p', { class: 'tr-small', text: '묶음으로 켜거나 하나씩 고릅니다. 나머지 값은 그대로 두고 나중에 바꿀 수 있습니다.' }),
            editorHost, el('div', { 'data-path': 'methods' }), summary,
            notice);

        const panels = [panel1, panel2, panel3];
        const steps = el('ol', { class: 'tr-steps' }, TITLES.map((t, n) => el('li', { text: `${n + 1}. ${t}` })));
        const banner = el('div', { class: 'tr-banner', role: 'alert', hidden: true });
        const back = el('button', { class: 'tr-btn', type: 'button', text: '이전', onClick: () => { location.hash = 'new/' + (step - 1); } });
        const next = el('button', { class: 'tr-btn tr-primary', type: 'submit', text: '다음' });
        const only = el('button', { class: 'tr-btn', type: 'button', text: '만들기만', onClick: () => create(false) });
        const form = el('form', { class: 'tr-acct-narrow', novalidate: true },
            el('div', { class: 'tr-acct-between' },
                el('h2', { class: 'tr-acct-title' }, '계좌 만들기 ', el('span', { class: 'tr-tag', text: '가상' })),
                el('a', { class: 'tr-btn tr-config-link', href: '#', text: '계좌 목록' })),
            steps, el('div', { 'data-error-top': true }), panels, banner,
            el('div', { class: 'tr-save-bar tr-acct-between' }, back, el('span', { class: 'tr-acct-row' }, only, next)));
        const loading = el('p', { class: 'tr-small', role: 'status', text: '설정 목록을 불러오는 중입니다.' });
        root.replaceChildren(loading, form);
        form.hidden = true;

        // ---- 값
        function drawMoney() {
            const m = draft.market;
            cashUnit.textContent = m === 'KR' ? '원' : '달러';
            const range = catalog.lab.cash[m];
            const show = v => Paper.money(v, m).replace(/\.00$/, '');
            cashRange.textContent = `${show(range.min)}부터 ${show(range.max)}까지`;
            if (quick.dataset.market !== m) {           // 누를 때마다 새로 만들면 초점이 사라집니다
                quick.dataset.market = m;
                quick.replaceChildren(...QUICK[m].map(([label, value]) => el('button', {
                    type: 'button', text: label, dataset: { v: value },
                    onClick: () => { cash.value = value; draft.cash = value; save(); Trade.clearErrors(panel1); drawMoney(); }
                })));
            }
            Array.from(quick.children).forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === cash.value)));
        }

        function drawSymbols() {
            count.textContent = `고른 종목 ${draft.symbols.length}개 (최대 ${catalog.max_symbols}개)`;
            chosen.replaceChildren(...draft.symbols.map((item, n) => el('li', { class: 'tr-symbol', 'data-path': `symbols.${n} symbols.${n}.symbol symbols.${n}.name` },
                el('span', {}, el('b', { text: item.name }), item.name === item.symbol ? null : el('span', { class: 'tr-small', text: item.symbol })),
                el('button', { class: 'tr-btn', type: 'button', text: '빼기', 'aria-label': item.name + ' 빼기', onClick: () => {
                    draft.symbols.splice(n, 1);
                    addNote.textContent = '';
                    save();
                    drawSymbols();
                } }))));
        }

        function add(found) {
            if (draft.symbols.some(s => s.symbol === found.symbol)) { addNote.textContent = '이미 고른 종목입니다.'; return; }
            if (draft.symbols.length >= catalog.max_symbols) { addNote.textContent = `종목은 ${catalog.max_symbols}개까지입니다.`; return; }
            addNote.textContent = '';
            draft.symbols.push({ symbol: found.symbol, name: found.name });
            Trade.clearErrors(panel2);
            save();
            drawSymbols();
        }

        function sentence() {
            const methods = editor.enabled().map(m => m.name);
            if (!methods.length) return '켠 기법이 없습니다. 하나 이상 켜 주세요.';
            const limits = editor.value().limits;
            const names = draft.symbols.map(s => s.name);
            const what = !names.length ? '고른 종목을' : names.length === 1 ? Trade.josa(names[0], '을', '를') : `${names[0]} 등 ${names.length}개 종목을`;
            const how = methods.length <= 3 ? Config.ro(methods.join(', ')) : `${methods[0]} 등 ${methods.length}개 기법으로`;
            const value = Trade.readNumber(cash);
            const amount = typeof value === 'number'
                ? Config.ro(Paper.money(value, draft.market).replace(/\.00$/, '').replace(/^\$(.*)$/, '$1달러')) : '';
            return `${amount} ${what} ${how} 매매합니다. 한 종목에 최대 ${limits.position_pct}%, 동시에 ${limits.max_positions}개까지 삽니다.`;
        }
        const drawSummary = () => { if (editor) summary.textContent = sentence(); };

        // ---- 단계
        function show(n) {
            step = n;
            panels.forEach((p, i) => { p.hidden = i !== n - 1; });
            Array.from(steps.children).forEach((li, i) => {
                if (i === n - 1) li.setAttribute('aria-current', 'step');
                else li.removeAttribute('aria-current');
            });
            back.hidden = n === 1;
            only.hidden = n !== 3;
            next.textContent = n === 3 ? '만들고 매매 시작' : '다음';
            banner.hidden = true;
            if (n === 3) drawSummary();
            document.querySelector('main').scrollTop = 0;
        }

        /** 그 단계에서 빠진 것. [{path, message}] */
        function problems(n) {
            if (n === 1) {
                const out = [];
                const range = catalog.lab.cash[draft.market];
                const value = Trade.readNumber(cash);
                if (!name.value.trim()) out.push({ path: 'name', message: '계좌 이름을 적어 주세요.' });
                if (typeof value !== 'number' || value < range.min || value > range.max) {
                    out.push({ path: 'cash', message: `시작 금액은 ${Paper.money(range.min, draft.market).replace(/\.00$/, '')}부터 ${Paper.money(range.max, draft.market).replace(/\.00$/, '')} 사이로 적어 주세요.` });
                }
                return out;
            }
            if (n === 2) return draft.symbols.length ? [] : [{ path: 'symbols', message: '종목을 하나 이상 골라 주세요.' }];
            return editor.enabled().length ? [] : [{ path: 'methods', message: '기법을 하나 이상 켜 주세요.' }];
        }

        function wanted(n) {
            let target = [1, 2, 3].includes(n) ? n : 1;
            for (let i = 1; i < target; i++) if (problems(i).length) { target = i; break; }
            return target;
        }
        function go(text) {
            if (!catalog) return;
            const asked = Number(text) || 1;
            const target = wanted(asked);
            show(target);
            if (target !== asked) {
                history.replaceState(null, '', '#new/' + target);
                Trade.showErrors(form, { fields: problems(target) });
            }
        }

        function failed(e) {
            if (e.status === 422 && e.fields.length) {
                const stepOf = path => /^(config\.)?(name|cash|market)/.test(path) ? 1 : /^(config\.)?symbols/.test(path) ? 2 : 3;
                const fields = e.fields.map(f => ({ path: f.path.replace(/^config\./, ''), message: f.message }));
                const target = Math.min(...fields.map(f => stepOf(f.path)));
                show(target);
                history.replaceState(null, '', '#new/' + target);
                const here = fields.filter(f => stepOf(f.path) === target);
                const mine = here.filter(f => !(target === 3 && editor.owns(f.path)));
                if (mine.length) Trade.showErrors(form, { fields: mine });
                if (target === 3) editor.setErrors(here);
                return;
            }
            banner.replaceChildren(el('p', { text: e.code === 'LIMIT_REACHED'
                ? e.message + ' 계좌 목록에서 쓰지 않는 계좌를 보관하거나 삭제한 뒤 다시 만들어 주세요.' : e.message }),
            e.code === 'LIMIT_REACHED' ? el('a', { class: 'tr-btn tr-config-link', href: '#', text: '계좌 목록' }) : '');
            banner.hidden = false;
            banner.scrollIntoView({ block: 'nearest' });
        }

        async function create(start) {
            if (busy) return;
            for (const n of [1, 2, 3]) {
                const found = problems(n);
                if (!found.length) continue;
                show(n);
                history.replaceState(null, '', '#new/' + n);
                Trade.showErrors(form, { fields: found });
                return;
            }
            busy = true;
            next.disabled = only.disabled = true;
            banner.hidden = true;
            Trade.clearErrors(form);
            const config = { ...editor.value(), id: '', kind: 'paper', name: name.value.trim(),
                symbols: draft.symbols.map(s => ({ symbol: s.symbol, name: s.name })) };
            try {
                const made = await api.post('/accounts', { config, cash: Trade.readNumber(cash) });
                forget();
                if (start) {
                    try {
                        await api.post(`/accounts/${made.id}/run`, { action: 'start' });
                        window.butlerToast('계좌를 만들고 매매를 시작했습니다.', 'success');
                    } catch (e) {
                        window.butlerToast('계좌는 만들었지만 매매를 시작하지 못했습니다. ' + e.message, 'error');
                    }
                } else window.butlerToast('계좌를 만들었습니다.', 'success');
                if (!gone) location.hash = made.id;
            } catch (e) {
                if (!gone) failed(e);
            } finally {
                busy = false;
                next.disabled = only.disabled = false;
            }
        }

        form.addEventListener('submit', e => {
            e.preventDefault();
            if (step === 3) { create(true); return; }
            const found = problems(step);
            if (found.length) Trade.showErrors(form, { fields: found });
            else location.hash = 'new/' + (step + 1);
        });

        // ---- 불러오기
        async function start() {
            let list, accounts;
            try { [list, accounts] = await Promise.all([api.get('/catalog'), api.get('/overview')]); }
            catch (e) {
                if (gone) return;
                loading.replaceChildren(e.message + ' ', el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: start }));
                return;
            }
            if (gone) return;
            catalog = list;
            loading.hidden = true;
            form.hidden = false;
            if (!draft.name) {
                const used = new Set(accounts.filter(a => a.kind !== 'real').map(a => a.name));
                let n = 1;
                while (used.has('연습 ' + n)) n++;
                draft.name = '연습 ' + n;
            }
            name.value = draft.name;
            cash.value = draft.cash;
            Trade.moneyInput(cash);
            const config = draft.config || catalog.defaults[draft.market];
            editor = Config.create(editorHost, { catalog, config, onChange: value => {
                draft.config = value;
                Trade.clearErrors(panel3.querySelector('[data-path="methods"]'));
                save();
                drawSummary();
            } });
            notice.textContent = catalog.notice;
            const picker = Trade.symbolPicker(pickerHost, { market: draft.market, label: '더할 종목 이름이나 코드', onPick: add });
            const market = Trade.segment(marketSeg, async value => {
                if (draft.symbols.length && !await window.butlerConfirm('시장을 바꾸면 고른 종목이 비워지고 설정이 그 시장의 기본값으로 바뀝니다. 바꿀까요?', { okText: '바꾸기' })) {
                    market.set(draft.market);
                    return;
                }
                draft.market = value;
                draft.symbols = [];
                draft.cash = cash.value = CASH[value];
                editor.setMarket(value);
                draft.config = editor.value();
                picker.setMarket(value);
                Trade.clearErrors(panel1);
                save();
                drawMoney();
                drawSymbols();
            });
            name.addEventListener('input', () => { draft.name = name.value; save(); });
            cash.addEventListener('input', () => { draft.cash = cash.value; save(); drawMoney(); });
            cash.addEventListener('blur', () => { draft.cash = cash.value; save(); });
            save();
            drawMoney();
            drawSymbols();
            go(location.hash.split('/')[1] || firstStep);
        }
        start();

        return { go, destroy() { gone = true; } };
    };
})();
