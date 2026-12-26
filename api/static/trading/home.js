/* 현황 화면(/vwap/). "지금 괜찮나?"에 답합니다.
 * 실제 돈(새 실제 계좌)과 가상 계좌를 따로 읽고, 한쪽을 못 읽어도 다른 쪽은 보여 줍니다. 둘을 더하지 않습니다.
 * 새 실제 계좌가 없으면, 예전 봇이 자동으로 멈춘 기록이 있을 때 그 까닭을 보여 줍니다.
 * 5초마다 다시 읽고 화면이 가려지면 멈춥니다. 바뀐 글자만 바꿉니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Paper = window.ButlerPaper;
    const { el, api } = Trade;
    const { setText, setDated, keyed, QUIET } = Paper;
    const EVERY_MS = 5000;
    const EVENT_COUNT = 10;
    const $ = id => document.getElementById(id);

    // 아직 한 번도 읽지 못한 것은 null
    let oldStop = null;           // 예전 봇이 자동으로 멈춘 기록 {text}. 없거나 아직 모르면 null
    let mine = undefined;         // 새 실제 계좌의 현황 한 줄. 없으면 null, 아직 모르면 undefined
    let accounts = null;
    let events = null;
    let lastRead = null;
    let timer = null;
    let generation = 0;

    /** 예전 봇이 자동으로 멈춘 기록. 설정에 남아 있습니다 */
    async function readOldStop() {
        const response = await window.butlerFetch('/vwap/api/config', { redirectOn401: false, cache: 'no-store' });
        const data = await response.json().catch(() => null);
        if (!response.ok || !data || data.status !== 'success') {
            const error = new Error('예전 실거래 기록을 읽지 못했습니다.');
            error.status = response.status;
            throw error;
        }
        return (data.config || {}).real_auto_stop || null;
    }

    // ---------------------------------------------------------------- 그리기
    function drawMine() {
        setText($('home-real-state'), Paper.stateText(mine));
        setText($('home-real-ticker'), mine.invested > 0 ? Paper.money(mine.equity, mine.market) : '');
        const held = mine.invested > 0 ? `가진 종목 ${mine.positions}개, 오늘 ${Paper.signedMoney(mine.day_pnl, mine.market)}. ` : '';
        setDated($('home-real-reason'), mine.auto_stop ? `멈춘 까닭: ${mine.auto_stop.text || '기록 없음'}`
            : mine.error || held + (mine.running ? mine.reason || '' : '꺼져 있어 새로 사지도 팔지도 않습니다.'));
    }

    function drawReal(failed) {
        const state = $('home-real-state');
        const reason = $('home-real-reason');
        if (mine) { drawMine(); return; }
        if (mine === undefined) failed = true;       // 새 계좌가 있는지 모르면 '없음'으로 보여 주지 않습니다
        if (failed) {       // 못 읽었을 때 '꺼짐'처럼 보이면 안 됩니다
            setText(state, '확인 못 함');
            setText(reason, '실거래 상태를 읽지 못했습니다. 실거래 화면에서 확인해 주세요.');
            return;
        }
        setText(state, oldStop ? '자동으로 멈춤' : '설정 전');
        setText($('home-real-ticker'), '');
        setDated(reason, oldStop ? `멈춘 까닭: ${oldStop.text || '기록 없음'}` : '아직 설정하지 않았습니다.');
    }

    function alertRow(item) {
        const text = el('span');
        const node = el('li', { class: 'tr-banner tr-alert' }, text,
            el('a', { class: 'tr-btn tr-config-link', href: item.href, text: '보기' }));
        return { node, text };
    }

    function drawAlerts() {
        const items = [];
        if (mine && mine.auto_stop) {
            items.push({ key: 'real', href: '/vwap/real', text: `실제 돈: 실거래가 자동으로 멈췄습니다. ${mine.auto_stop.text || ''}` });
        } else if (mine === null && oldStop) {
            items.push({ key: 'real', href: '/vwap/real',
                text: `실제 돈: 예전 실거래 봇이 자동으로 멈췄습니다. ${oldStop.text || ''}` });
        }
        for (const row of accounts || []) {
            if (!row.auto_stop) continue;
            const josa = Trade.josa(row.name, '이', '가').slice(row.name.length);
            items.push({ key: row.id, href: '/vwap/paper#' + row.id,
                text: `가상 계좌 '${row.name}'${josa} 자동으로 멈췄습니다. ${row.auto_stop.text || ''}` });
        }
        keyed($('home-alerts'), items, i => i.key, alertRow, (row, item) => setDated(row.text, item.text));
    }

    function drawAccounts() {
        const live = Paper.liveRows(accounts);
        keyed($('home-accounts'), live, r => r.id, item => Paper.listRow(item, '/vwap/paper'), Paper.updateListRow);
        const note = $('home-paper-note');
        note.hidden = live.length > 0;
        setText(note, '아직 가상 계좌가 없습니다. 연습용 돈과 종목을 정하면 봇이 매매를 시작합니다.');
    }

    function eventRow() {
        const head = el('span', { class: 'tr-small tr-num' });
        const text = el('span');
        return { node: el('li', {}, head, el('br'), text), head, text };
    }

    function drawEvents() {
        const names = new Map((accounts || []).concat(mine || []).map(r => [r.id, r.name]));
        keyed($('home-events'), events, e => [e.ts, e.account_id, e.type, e.text].join('|'), eventRow, (row, item) => {
            setText(row.head, [Paper.when(item.ts), names.get(item.account_id)].filter(Boolean).join('  '));
            setDated(row.text, item.text);
        });
        const note = $('home-events-note');
        note.hidden = events.length > 0;
        setText(note, '아직 기록이 없습니다. 가상 계좌가 사고팔면 여기에 보입니다.');
    }

    // ---------------------------------------------------------------- 읽기
    function showStale(errors) {
        const node = $('home-stale');
        node.hidden = !errors.length;
        if (!errors.length) return;
        const loggedOut = errors.some(e => e.status === 401);
        const text = loggedOut ? '로그인이 풀렸습니다. 새로고침해 다시 로그인해 주세요.'
            : '일부를 새로 읽지 못했습니다. 5초 뒤에 다시 읽습니다.' + (lastRead ? ` 모두 받은 마지막 시각 ${Paper.when(lastRead)}.` : '');
        setText(node, text);
    }

    async function tick() {
        clearTimeout(timer);
        const turn = ++generation;
        const [r, a, e] = await Promise.allSettled([
            mine ? null : readOldStop(), api.get('/overview', QUIET), api.get('/events?limit=' + EVENT_COUNT, QUIET)
        ]);
        if (turn !== generation) return;
        if (r.status === 'fulfilled') oldStop = r.value;
        if (a.status === 'fulfilled') {
            accounts = a.value.filter(row => row.kind !== 'real');   // 실제 계좌는 가상 목록에 넣지 않습니다
            mine = a.value.find(row => row.kind === 'real') || null;
        }
        if (e.status === 'fulfilled') events = e.value;
        const errors = [r, a, e].filter(x => x.status === 'rejected').map(x => x.reason);
        if (!errors.length) lastRead = Date.now() / 1000;
        try {
            drawReal(!mine && r.status === 'rejected' && !oldStop);
            drawAlerts();
            if (accounts) drawAccounts();
            else setText($('home-paper-note'), '가상 계좌를 읽지 못했습니다.');
            if (events) drawEvents();
            else setText($('home-events-note'), '최근 일을 읽지 못했습니다.');
        } catch (error) {
            console.error(error);
            errors.push(error);
        }
        showStale(errors);
        if (!document.hidden) timer = setTimeout(tick, EVERY_MS);
    }

    document.addEventListener('DOMContentLoaded', () => {
        Trade.subnav($('home-subnav'), 'home');
        document.addEventListener('visibilitychange', () => { if (document.hidden) clearTimeout(timer); else tick(); });
        tick();
    });
})();
