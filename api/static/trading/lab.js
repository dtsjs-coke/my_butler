/* 백테스트 화면(/vwap/lab)의 공통 부분: 탭, 계산 진행, 결과 조각, 저장한 결과.
 * 정기 매수는 lab-dca.js, 사팔사팔은 lab-swing.js, 기법 시험은 lab-method.js, 겹쳐 보기는 lab-compare.js 입니다.
 * 전역은 ButlerLab 하나입니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const { el, api, josa, signedMoney, signClass, signed, segment, goTo } = Trade;
    const narrow = window.matchMedia('(max-width: 1179px)');     // trading_lab.html 의 두 칸 배치와 같은 값

    // ---------------------------------------------------------------- 날짜·말
    const pad = n => String(n).padStart(2, '0');
    const dayText = d => d.getFullYear() + '-' + pad(d.getMonth() + 1) + '-' + pad(d.getDate());
    const today = () => dayText(new Date());
    /** 오늘에서 months 달 전 (말일을 넘지 않게) */
    function monthsAgo(months) {
        const now = new Date();
        const d = new Date(now.getFullYear(), now.getMonth() - months, 1);
        const last = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
        d.setDate(Math.min(now.getDate(), last));
        return dayText(d);
    }
    const endText = day => day === today() ? '오늘' : day;      // 조건 문장의 마지막 날
    const isDay = s => typeof s === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(s);
    /** 두 날짜로 계산할 수 없는 까닭. 괜찮으면 빈 글 */
    const dateProblem = (start, end) => !isDay(start) || !isDay(end) ? '시작일과 마지막 날을 골라 주세요.'
        : start > end ? '마지막 날이 시작일보다 앞에 있습니다. 날짜를 바꿔 주세요.' : '';

    // ---------------------------------------------------------------- 조건 기억 (결과와 시세는 넣지 않습니다)
    /** defaults 와 같은 모양인 값만 받습니다. 하나라도 틀리면 null */
    function remember(key, defaults, valid) {
        return {
            load() {
                let saved = null;
                try { saved = JSON.parse(localStorage.getItem(key) || 'null'); } catch (e) { return null; }
                if (!saved || typeof saved !== 'object') return null;
                const out = {};
                for (const [name, value] of Object.entries(defaults)) {
                    const got = saved[name];
                    if (typeof got !== typeof value || Array.isArray(got) !== Array.isArray(value) || got === null) return null;
                    out[name] = got;
                }
                return valid(out) ? out : null;
            },
            save(state) {
                try { localStorage.setItem(key, JSON.stringify(state)); } catch (e) { /* 저장 못 해도 계산은 됩니다 */ }
            }
        };
    }

    // ---------------------------------------------------------------- 계산 진행
    /** 계산하는 동안 단추를 잠그고, 실패를 알맞은 자리에 보여 줍니다. */
    function runner({ root, status, banner, button }) {
        let busy = false;
        async function run(work) {
            if (busy) return;
            busy = true;
            Trade.clearErrors(root);
            banner.hidden = true;
            const label = button.textContent;
            button.disabled = true;
            button.textContent = '계산하는 중';
            status.className = 'tr-small';
            status.textContent = '시세를 받아 계산하는 중입니다.';
            try {
                const headline = await work();
                status.className = 'sr-only';
                status.textContent = headline || '';
            } catch (e) {
                status.textContent = '';
                if (e.status === 422) Trade.showErrors(root, e);
                else {
                    if (!e.status && e.status !== 0) console.error(e);
                    const retry = e.status === 503 || e.status === 0
                        ? el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: () => run(work) }) : null;
                    banner.replaceChildren(el('p', { text: e.status === undefined ? '화면을 그리는 중 문제가 생겼습니다. 새로고침해 주세요.' : e.message }), ...(retry ? [retry] : []));
                    banner.hidden = false;
                    banner.scrollIntoView({ block: 'nearest' });
                }
            } finally {
                busy = false;
                button.disabled = false;
                button.textContent = label;
            }
        }
        return { run, busy: () => busy };
    }

    // ---------------------------------------------------------------- 결과 조각
    const headline = text => el('p', { class: 'lab-headline' }, Trade.dated(text));

    /** 견주는 표. heads: ['나눠 사기', '그냥 보유'], rows: [[가로 이름, 칸, 칸]] (칸은 글자나 Node) */
    function compareTable(heads, rows) {
        return el('table', { class: 'tr-table tr-table-num lab-compare' },
            el('thead', {}, el('tr', {}, el('td'), heads.map(h => el('th', { scope: 'col', text: h })))),
            el('tbody', {}, rows.map(([name, ...cells]) =>
                el('tr', {}, el('th', { scope: 'row', text: name }), cells.map(c => el('td', {}, c))))));
    }

    function notes(list) {
        if (!list || !list.length) return null;
        return el('section', { class: 'lab-section' }, el('h3', { text: '알아 둘 점' }),
            el('ul', { class: 'lab-notes' }, list.map(n => el('li', {}, Trade.dated(n)))));
    }

    /** items 를 size 개씩 더 보여 줍니다 */
    function pager(items, size, row) {
        const list = el('ul', { class: 'lab-rows' });
        const more = el('button', { class: 'tr-btn', type: 'button', text: '더 보기' });
        let shown = 0;
        function next() {
            items.slice(shown, shown + size).forEach(item => list.append(row(item)));
            shown += size;
            more.hidden = shown >= items.length;
        }
        more.addEventListener('click', next);
        next();
        return el('div', {}, list, more);
    }

    function saveBlock(kind, source, defaultName) {
        const input = el('input', { class: 'tr-input', type: 'text', maxlength: '30', 'aria-label': '저장할 이름', enterkeyhint: 'done' });
        input.value = defaultName.slice(0, 30).trim();
        const confirm = el('button', { class: 'tr-btn tr-primary', type: 'submit', text: '저장' });
        const form = el('form', { class: 'lab-save-form', novalidate: true, hidden: true },
            el('div', { class: 'tr-field', 'data-path': 'name' }, input), confirm);
        const open = el('button', { class: 'tr-btn', type: 'button', text: kind === 'grid' ? '간격표 저장' : '결과 저장' });
        const message = el('p', { class: 'tr-small', role: 'status' });
        open.addEventListener('click', () => {
            open.hidden = true;
            form.hidden = false;
            input.focus();
        });
        form.addEventListener('submit', async e => {
            e.preventDefault();
            Trade.clearErrors(form);
            confirm.disabled = true;
            message.textContent = '';
            try {
                await api.post('/lab/results', { kind, name: input.value, source });
                form.hidden = true;
                message.textContent = '저장했습니다. 저장한 결과에서 볼 수 있습니다.';
            } catch (error) {
                if (error.status === 422) Trade.showErrors(form, error);
                else message.textContent = error.status === 409
                    ? '50개까지 저장됩니다. 저장한 결과에서 지운 뒤 다시 저장해 주세요.' : error.message;
            } finally {
                confirm.disabled = false;
            }
        });
        return el('section', { class: 'lab-section' }, open, form, message);
    }

    // ---------------------------------------------------------------- 탭
    const TABS = ['dca', 'swing', 'method', 'saved'];
    const views = {};
    let current = null;

    function route() {
        const [name, id] = location.hash.slice(1).split('/');
        const tab = TABS.includes(name) ? name : 'dca';
        TABS.forEach(t => {
            const button = document.getElementById('tab-' + t);
            button.setAttribute('aria-selected', String(t === tab));
            button.tabIndex = t === tab ? 0 : -1;
            document.getElementById('panel-' + t).hidden = t !== tab;
        });
        current = tab;
        if (views[tab] && views[tab].show) views[tab].show(id);
    }

    function go(tab) {
        if (location.hash === '#' + tab) route();
        else location.hash = tab;
    }

    function initTabs() {
        TABS.forEach((t, n) => {
            const button = document.getElementById('tab-' + t);
            button.addEventListener('click', () => go(t));
            button.addEventListener('keydown', e => {
                const step = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
                if (!step) return;
                e.preventDefault();
                const next = TABS[(n + step + TABS.length) % TABS.length];
                go(next);
                document.getElementById('tab-' + next).focus();
            });
        });
        window.addEventListener('hashchange', route);
    }

    // ---------------------------------------------------------------- 저장한 결과
    const KINDS = { dca: '정기 매수', swing: '사팔사팔', grid: '간격표', manual: '직접 찍기', method: '기법 시험' };
    const EMPTY = '아직 저장한 결과가 없습니다. 정기 매수, 사팔사팔, 기법 시험을 계산한 뒤 결과 저장을 누르면 여기에 모입니다.';
    const savedAt = seconds => new Intl.DateTimeFormat('ko-KR', {
        timeZone: 'Asia/Seoul', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hour12: false
    }).format(new Date(seconds * 1000));

    let savedSeq = 0;
    let cleanups = [];

    function savedFail(host, e, retry) {
        host.replaceChildren(el('div', { class: 'tr-banner' }, el('p', { text: e.message }),
            el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: retry })));
    }

    async function showList(host, mine) {
        host.replaceChildren(el('p', { class: 'tr-small', role: 'status', text: '불러오는 중입니다.' }));
        let data;
        try { data = await api.get('/lab/results'); }
        catch (e) { if (mine === savedSeq) savedFail(host, e, () => route()); return; }
        if (mine !== savedSeq) return;
        const warnings = [...(data.notes || [])];
        if (data.broken && data.broken.length) warnings.push('읽지 못한 파일 번호: ' + data.broken.join(', '));
        const overlay = window.ButlerLab.overlay(KINDS);
        cleanups.push(overlay.destroy);
        const rows = data.items.map(item => el('li', { class: 'lab-saved-row' },
            overlay.pick(item) || el('span', { class: 'lab-pick' }),
            el('button', { class: 'lab-row-button', type: 'button', onClick: () => { location.hash = 'saved/' + item.id; } },
                el('span', { class: 'lab-row-title', text: item.name }),
                el('span', { class: 'tr-small', text: (KINDS[item.kind] || item.kind) + ', ' + savedAt(item.created_at) + ' 저장' }),
                item.kind === 'grid' ? el('span', { class: 'tr-small', text: '간격표는 곡선이 없어 겹쳐 볼 수 없습니다.' }) : null,
                el('span', { class: 'lab-row-headline' }, Trade.dated(item.headline)))));
        host.replaceChildren(
            ...warnings.map(w => el('p', { class: 'tr-banner', text: w })),
            ...(rows.length ? [overlay.output, el('ul', { class: 'lab-rows' }, rows), overlay.bar] : [el('p', { class: 'lab-empty', text: EMPTY })]));
    }

    async function showOne(host, id, mine) {
        host.replaceChildren(el('p', { class: 'tr-small', role: 'status', text: '불러오는 중입니다.' }));
        const back = el('button', { class: 'tr-btn', type: 'button', text: '목록으로', onClick: () => go('saved') });
        let record;
        try { record = await api.get('/lab/results/' + encodeURIComponent(id)); }
        catch (e) {
            if (mine !== savedSeq) return;
            savedFail(host, e, () => route());
            host.prepend(back);
            return;
        }
        if (mine !== savedSeq) return;

        const title = el('h3', { class: 'lab-saved-title', text: record.name });
        const meta = el('p', { class: 'tr-small', text: (KINDS[record.kind] || record.kind) + ', ' + savedAt(record.created_at) + ' 저장. 저장할 때의 결과이며 다시 계산하지 않았습니다.' });
        const nameInput = el('input', { class: 'tr-input', type: 'text', maxlength: '30', 'aria-label': '새 이름' });
        const renameForm = el('form', { class: 'lab-save-form', novalidate: true, hidden: true },
            el('div', { class: 'tr-field', 'data-path': 'name' }, nameInput),
            el('button', { class: 'tr-btn tr-primary', type: 'submit', text: '이름 저장' }));
        const message = el('p', { class: 'tr-small', role: 'status' });
        const rename = el('button', { class: 'tr-btn', type: 'button', text: '이름 바꾸기', onClick: () => {
            renameForm.hidden = !renameForm.hidden;
            if (!renameForm.hidden) { nameInput.value = record.name; nameInput.focus(); }
        } });
        renameForm.addEventListener('submit', async e => {
            e.preventDefault();
            Trade.clearErrors(renameForm);
            try {
                const done = await api.post('/lab/results/' + encodeURIComponent(id) + '/rename', { name: nameInput.value });
                record.name = done.name;
                title.textContent = done.name;
                renameForm.hidden = true;
                message.textContent = '이름을 바꿨습니다.';
            } catch (error) {
                if (error.status === 422) Trade.showErrors(renameForm, error);
                else message.textContent = error.message;
            }
        });
        const remove = el('button', { class: 'tr-btn', type: 'button', text: '삭제', onClick: async () => {
            if (!await window.butlerConfirm(`'${record.name}' 결과를 삭제할까요? 되돌릴 수 없습니다.`, { okText: '삭제', danger: true })) return;
            remove.disabled = true;
            try {
                await api.post('/lab/results/' + encodeURIComponent(id) + '/delete');
                window.butlerToast('삭제했습니다.', 'success');
                go('saved');
            } catch (error) {
                message.textContent = error.message;
                remove.disabled = false;
            }
        } });
        const tab = record.kind === 'dca' || record.kind === 'method' ? record.kind : 'swing';
        const view = views[tab];
        const again = el('button', { class: 'tr-btn tr-primary', type: 'button', text: '이 조건으로 다시 계산', onClick: () => {
            go(tab);
            view.fill(record.input, record.kind);
            window.butlerToast('조건을 채웠습니다. 계산하기를 누르면 다시 계산합니다.', 'info');
        } });

        const body = el('div', { class: 'lab-saved-body' });
        let condition = '';
        try { condition = view.describe(record.input, record.kind); } catch (e) { /* 옛 모양이면 조건 문장만 빠집니다 */ }
        host.replaceChildren(back, title, meta, el('p', { class: 'lab-condition' }, Trade.dated(condition)),
            el('div', { class: 'lab-actions' }, again, rename, remove), renameForm, message, body);
        try {
            const cleanup = view.renderSaved(body, record);
            if (cleanup) cleanups.push(cleanup);
        } catch (e) {
            console.error(e);
            body.replaceChildren(headline(String(record.output.headline || '')),
                el('p', { class: 'tr-small', text: '저장한 모양이 달라 자세한 내용은 보여 주지 못합니다. 이 조건으로 다시 계산해 주세요.' }));
        }
    }

    views.saved = {
        show(id) {
            const host = document.getElementById('saved-body');
            const mine = ++savedSeq;
            cleanups.forEach(fn => fn());
            cleanups = [];
            if (id) showOne(host, id, mine);
            else showList(host, mine);
        }
    };

    window.ButlerLab = {
        views, narrow, today, endText, monthsAgo, isDay, dateProblem, josa, signedMoney, signClass, signed,
        remember, segment, runner, goTo, headline, compareTable, notes, pager, saveBlock, go,
        current: () => current
    };

    document.addEventListener('DOMContentLoaded', () => {
        Trade.subnav(document.getElementById('lab-subnav'), 'lab');
        initTabs();
        Object.values(views).forEach(view => view.init && view.init());
        Object.values(views).forEach(view => view.resume && view.resume());
        // 종목 비용 기본값 안내는 나중에 채워져도 됩니다
        api.get('/catalog').then(catalog => Object.values(views).forEach(view => view.catalog && view.catalog(catalog)))
            .catch(() => { /* 안내 글만 빠지고 계산은 서버 기본값으로 됩니다 */ });
        route();
    });
})();
