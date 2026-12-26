/* 가상매매 화면(/vwap/paper)의 공통 부분과 계좌 목록.
 * 만들기는 paper-create.js, 계좌 상세는 paper-detail.js 입니다. 전역은 ButlerPaper 하나입니다.
 *
 * 주소: '' 목록, #new/1~3 만들기, #p_xxxxxxxx 상세.
 * 화면 하나는 ButlerPaper.views.<이름>(root, 인자) → {refresh?, destroy?} 입니다.
 * refresh 가 있으면 5초마다(화면이 보일 때만) 부릅니다. refresh 는 바뀐 글자만 바꿉니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const { el, api } = Trade;
    const EVERY_MS = 5000;
    const QUIET = { redirectOn401: false };      // 자동 새로고침은 로그인 화면으로 옮기지 않습니다

    // ---------------------------------------------------------------- 글
    const unit = market => market === 'KR' ? 'KRW' : 'USD';
    const money = (v, market) => Chart.money(v, unit(market));
    const signedMoney = (v, market) => Trade.signedMoney(v, unit(market));
    const format = options => {
        const made = new Intl.DateTimeFormat('en-GB', { timeZone: 'Asia/Seoul', hourCycle: 'h23', ...options });
        return seconds => Object.fromEntries(made.formatToParts(new Date(seconds * 1000)).map(p => [p.type, p.value]));
    };
    const parts = format({ month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit' });
    /** 한국 시간 '12/24 23:31' */
    const when = seconds => { const p = parts(seconds); return `${p.month}/${p.day} ${p.hour}:${p.minute}`; };
    const clock = seconds => { const p = parts(seconds); return `${p.hour}:${p.minute}`; };
    /** '2026-12-23' → '12/23' */
    const dayLabel = day => { const [, m, d] = String(day).split('-'); return `${Number(m)}/${Number(d)}`; };

    /** 달라졌을 때만 바꿉니다(읽는 중인 글과 초점을 건드리지 않게) */
    function setText(node, text) {
        const next = String(text === null || text === undefined ? '' : text);
        if (node.textContent !== next) node.textContent = next;
        return node;
    }
    function setDated(node, text) {
        if (node.textContent !== String(text)) node.replaceChildren(...Trade.dated(text));
        return node;
    }
    /** 이익·손실 색까지 */
    function setSigned(node, value, text) {
        const name = Trade.signClass(value);
        if (node.dataset.sign !== name) {
            node.classList.remove('tr-up', 'tr-down');
            if (name) node.classList.add(name);
            node.dataset.sign = name;
        }
        return setText(node, text);
    }

    /** 목록을 열쇠로 맞춥니다. 있던 줄은 그대로 두고 값만 바꿔, 펼친 것과 초점이 남습니다.
     *  make(item) → {node, destroy?}, update(row, item). 돌려주는 Map 은 열쇠 → row */
    function keyed(host, items, keyOf, make, update) {
        const rows = host.trRows || (host.trRows = new Map());
        const wanted = new Set(items.map(keyOf));
        for (const [key, row] of rows) {
            if (wanted.has(key)) continue;
            if (row.destroy) row.destroy();
            row.node.remove();
            rows.delete(key);
        }
        items.forEach((item, n) => {
            const key = keyOf(item);
            let row = rows.get(key);
            if (!row) { row = make(item); rows.set(key, row); }
            update(row, item);
            if (host.children[n] !== row.node) host.insertBefore(row.node, host.children[n] || null);
        });
        return rows;
    }

    /** 되돌릴 수 없는 삭제: 이름을 그대로 적어야 눌립니다. run() 이 던지면 그 말을 보여 줍니다 */
    function confirmByName(getName, run) {
        const input = el('input', { class: 'tr-input', type: 'text', autocomplete: 'off', maxlength: '40' });
        const label = el('label', { class: 'tr-small' });
        const button = el('button', { class: 'tr-btn', type: 'submit', text: '삭제', disabled: true });
        const message = el('p', { class: 'tr-field-error', role: 'alert', hidden: true });
        const form = el('form', { class: 'tr-inline-form', novalidate: true },
            el('div', { class: 'tr-field' }, label, input), button, message);
        const sync = () => {
            setText(label, `삭제하면 되돌릴 수 없습니다. 지우려면 계좌 이름 '${getName()}'을 적어 주세요.`);
            button.disabled = input.value !== getName();
        };
        input.addEventListener('input', () => { message.hidden = true; sync(); });
        form.addEventListener('submit', async e => {
            e.preventDefault();
            if (input.value !== getName()) return;
            button.disabled = true;
            try { await run(input.value); }
            catch (error) {
                message.textContent = explain(error);
                message.hidden = false;
                sync();
            }
        });
        sync();
        return { node: form, sync, focus: () => input.focus() };
    }

    /** 서버 오류를 다음에 할 일까지 */
    function explain(error) {
        if (error.code === 'RUNNING') return '켜져 있는 계좌입니다. 먼저 매매를 멈춰 주세요.';
        const field = error.fields && error.fields[0];
        return field ? field.message : error.message;
    }

    // ---------------------------------------------------------------- 목록
    const stateText = row => row.auto_stop ? '자동으로 멈춤' : !row.running ? '꺼짐' : row.selling_all ? '모두 파는 중'
        : row.buy_paused ? '켜짐, 새로 사기 멈춤' : '켜짐';
    const holdText = v => typeof v === 'number' ? '그냥 보유 ' + Chart.pct(v) : '그냥 보유 –';

    /** 자동으로 멈춘 계좌, 켜진 계좌, 꺼진 계좌 순서로. 보관한 계좌는 뺍니다 (현황 화면도 함께 씁니다) */
    function liveRows(rows) {
        const rank = r => r.auto_stop ? 0 : r.running ? 1 : 2;
        return rows.filter(r => !r.archived).sort((a, b) => rank(a) - rank(b));
    }

    /** page 는 다른 화면에서 이 줄을 쓸 때 상세로 갈 주소 */
    function listRow(item, page = '') {
        const name = el('b', { class: 'tr-pos-name' });
        const state = el('span', { class: 'tr-tag' });
        const equity = el('b', { class: 'tr-acct-right' });
        const change = el('span', { class: 'tr-num' });
        const hold = el('span', { class: 'tr-small tr-num' });
        const reason = el('span', { class: 'tr-small is-wide' });
        const node = el('li', {}, el('a', { class: 'tr-acct-link', href: page + '#' + item.id },
            el('span', {}, name, ' ', state), equity,
            hold, el('span', { class: 'tr-acct-right' }, change),
            reason));
        return { node, name, state, equity, change, hold, reason };
    }
    function updateListRow(row, item) {
        setText(row.name, item.name);
        setText(row.state, stateText(item));
        setText(row.equity, money(item.equity, item.market));
        setSigned(row.change, item.return_pct, Chart.pct(item.return_pct));
        setText(row.hold, holdText(item.hold_pct));
        setDated(row.reason, item.auto_stop ? `멈춘 까닭: ${item.auto_stop.text}` : item.error || item.reason || '');
    }

    function archivedRow(item, refresh) {
        const name = el('b');
        const value = el('span', { class: 'tr-small tr-num' });
        const message = el('p', { class: 'tr-small', role: 'status' });
        const slot = el('div');
        let current = item;
        let form = null;
        const restore = el('button', { class: 'tr-btn', type: 'button', text: '다시 꺼내기', onClick: async () => {
            restore.disabled = true;
            try {
                await api.post(`/accounts/${current.id}/archive`, { archived: false });
                window.butlerToast('다시 꺼냈습니다.', 'success');
                refresh();
            } catch (e) {
                message.textContent = e.code === 'LIMIT_REACHED' ? e.message : explain(e);
                restore.disabled = false;
            }
        } });
        const remove = el('button', { class: 'tr-btn', type: 'button', text: '삭제', 'aria-expanded': 'false', onClick: () => {
            if (!form) {
                form = confirmByName(() => current.name, async typed => {
                    await api.post(`/accounts/${current.id}/delete`, { confirm_name: typed });
                    window.butlerToast('삭제했습니다.', 'success');
                    refresh();
                });
                slot.append(form.node);
            } else form.node.hidden = !form.node.hidden;
            remove.setAttribute('aria-expanded', String(!form.node.hidden));
            if (!form.node.hidden) form.focus();
        } });
        const node = el('li', { class: 'tr-pos' },
            el('div', { class: 'tr-acct-between' }, el('span', {}, name, ' ', value), el('span', { class: 'tr-acct-row' }, restore, remove)),
            slot, message);
        return { node, update(next) {
            current = next;
            setText(name, next.name);
            setText(value, money(next.equity, next.market));
        } };
    }

    const LEGACY_MODES = [['virtual_1', '예전 가상 1'], ['virtual_2', '예전 가상 2'], ['virtual_3', '예전 가상 3']];

    /** 예전 봇의 기록(읽기 전용). 기록이 하나도 없으면 보이지 않습니다. 실거래 화면은 modes 와 글을 바꿔 씁니다 */
    async function loadLegacy(host, modes = LEGACY_MODES, summary = '예전 가상매매 기록') {
        const found = await Promise.all(modes.map(([mode]) =>
            api.get(`/legacy/trades?mode=${mode}&limit=50`, QUIET).catch(() => [])));
        const groups = modes.map(([, title], n) => ({ title, rows: found[n] })).filter(g => g.rows.length);
        if (!groups.length) return;
        const row = t => {
            const usd = !/^[0-9]/.test(String(t.ticker));
            const price = Chart.money(t.price, usd ? 'USD' : 'KRW');
            const sold = t.side === 'SELL';
            return el('li', {},
                el('span', { class: 'tr-small tr-num' }, Trade.dated(String(t.timestamp || '').slice(0, 16))), el('br'),
                `${t.ticker} ${Chart.number(t.qty, 4)}주를 ${price}에 ${sold ? '팔았다' : '샀다'}`,
                sold && typeof t.pnl === 'number'
                    ? [' ', Trade.signed(t.pnl, Trade.signedMoney(t.pnl, usd ? 'USD' : 'KRW'))] : null);
        };
        host.replaceChildren(el('details', { class: 'tr-details tr-acct-section' },
            el('summary', { text: summary }),
            el('p', { class: 'tr-small', text: '예전 봇이 남긴 기록입니다. 보기만 할 수 있습니다. 가장 최근 50건씩 보여 줍니다.' }),
            groups.map(g => el('div', {}, el('h4', { class: 'tr-acct-h tr-acct-gap', text: g.title }),
                el('ul', { class: 'tr-log' }, g.rows.map(row))))));
    }

    function listView(root) {
        const loading = el('p', { class: 'tr-small', role: 'status', text: '불러오는 중입니다.' });
        const create = el('a', { class: 'tr-btn tr-primary tr-config-link', href: '#new/1', text: '계좌 만들기' });
        const empty = el('p', { class: 'tr-acct-gap', hidden: true,
            text: '아직 가상 계좌가 없습니다. 연습용 돈과 종목을 정하면 봇이 매매를 시작합니다.' });
        const list = el('ul', { class: 'tr-acct-list' });
        const archivedList = el('ul');
        const archivedTitle = el('summary');
        const archived = el('details', { class: 'tr-details tr-acct-section', hidden: true }, archivedTitle, archivedList);
        const legacy = el('div');
        root.replaceChildren(el('div', { class: 'tr-acct-narrow' },
            el('div', { class: 'tr-acct-between' },
                el('h2', { class: 'tr-acct-title' }, '가상 계좌 ', el('span', { class: 'tr-tag', text: '가상' })), create),
            el('p', { class: 'tr-small', text: '연습용 돈으로 봇이 매매합니다. 실제 주문은 나가지 않습니다.' }),
            loading, empty, list, archived, legacy));
        loadLegacy(legacy);

        let gone = false;
        let seq = 0;
        async function refresh(first) {
            const mine = ++seq;
            const rows = (await api.get('/overview', first ? undefined : QUIET)).filter(r => r.kind !== 'real');    // 실제 계좌 제외
            if (gone || mine !== seq) return;
            loading.hidden = true;
            const live = liveRows(rows);
            const old = rows.filter(r => r.archived);
            keyed(list, live, r => r.id, item => listRow(item), updateListRow);
            empty.hidden = live.length > 0;
            archived.hidden = !old.length;
            setText(archivedTitle, `보관한 계좌 ${old.length}개`);
            keyed(archivedList, old, r => r.id, item => archivedRow(item, () => refresh(false)), (row, item) => row.update(item));
        }
        return { refresh, loading, destroy() { gone = true; } };
    }

    // ---------------------------------------------------------------- 주소와 자동 새로고침
    const views = { list: listView };
    let view = null;
    let timer = null;
    let generation = 0;
    let lastRead = null;
    let currentKey = null;

    const stale = () => document.getElementById('paper-stale');

    async function tick(first) {
        clearTimeout(timer);
        const mine = generation;
        if (!view || !view.refresh || (document.hidden && !first)) return;
        try {
            await view.refresh(first);
            if (mine !== generation) return;
            lastRead = Date.now() / 1000;
            stale().hidden = true;
            if (view.stale) view.stale(false);
        } catch (e) {
            if (mine !== generation) return;
            if (e.status === undefined) console.error(e);
            if (view.loading) view.loading.hidden = true;
            const node = stale();
            const missing = e.status === 404;
            const text = missing ? '없는 계좌입니다. 삭제했을 수 있습니다.'
                : e.status === 401 ? '로그인이 풀렸습니다. 새로고침해 다시 로그인해 주세요.'
                    : (e.status === undefined ? '화면을 그리는 중 문제가 생겼습니다.' : e.message)
                        + (lastRead ? ` 마지막으로 받은 시각 ${when(lastRead)}.` : '');
            if (node.dataset.text !== text) {
                node.dataset.text = text;
                node.replaceChildren(el('p', { text }), missing
                    ? el('a', { class: 'tr-btn tr-config-link', href: '#', text: '계좌 목록' })
                    : el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기',
                        onClick: () => { if (e.status === 401) location.reload(); else tick(false); } }));
            }
            node.hidden = false;
            if (view.stale) view.stale(true);
            if (missing) return;
        }
        if (mine === generation) timer = setTimeout(() => tick(false), EVERY_MS);
    }

    function route() {
        const hash = location.hash.slice(1);
        const [head, step] = hash.split('/');
        const only = document.getElementById('paper-view').dataset.only;     // 화면이 하나뿐인 쪽(실거래)
        const name = only || (head === 'new' ? 'new' : /^p_[0-9a-f]{8}$/.test(head) ? 'detail' : 'list');
        const key = name === 'detail' ? head : name;
        if (key === currentKey) {           // 만들기의 단계만 바뀜
            if (view.go) view.go(step);
            return;
        }
        currentKey = key;
        generation++;
        clearTimeout(timer);
        if (view && view.destroy) view.destroy();
        stale().hidden = true;
        stale().dataset.text = '';
        lastRead = null;
        const root = document.getElementById('paper-view');
        view = views[name](root, name === 'detail' ? head : step);
        document.querySelector('main').scrollTop = 0;
        tick(true);
    }

    window.ButlerPaper = {
        views, QUIET, unit, money, signedMoney, when, clock, dayLabel, setText, setDated, setSigned, keyed,
        confirmByName, explain, stateText, liveRows, listRow, updateListRow, loadLegacy, now: () => tick(false)
    };

    document.addEventListener('DOMContentLoaded', () => {
        const host = document.getElementById('paper-view');
        if (!host) return;                                      // 다른 화면은 위의 부품만 씁니다
        Trade.subnav(document.getElementById('paper-subnav'), host.dataset.only || 'paper');
        window.addEventListener('hashchange', route);
        document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(timer); else tick(false); });
        route();
    });
})();
