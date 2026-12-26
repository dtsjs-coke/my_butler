/* 실거래 화면(/vwap/real). paper.js, paper-detail.js 뒤에 불러옵니다.
 * 보유·기다림·곡선·기록·설정·종목 목록은 가상 계좌 상세(paper-detail.js)의 것을 그대로 씁니다.
 * 여기에는 실제 돈에만 있는 것이 있습니다: 멈추기 단추, 손절 상태, 답이 필요한 것, 시작 전 점검, 비밀번호 창, 처음 만들기.
 * 비밀번호는 창의 칸에서 요청으로만 보내고, 저장하거나 화면·주소·콘솔에 남기지 않습니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Paper = window.ButlerPaper;
    const { el, api } = Trade;
    const { setText, setDated, keyed, money, when, QUIET } = Paper;

    const ACCOUNT = '/accounts/real';
    const OTHER_PROCESS = '다른 곳에서 실거래가 이미 돌고 있';      // 서버가 reason 에 넣는 문장의 앞부분
    const SIDE = { BUY: '매수', SELL: '매도' };
    const KEEP_OPEN_NOT = ['REV_CONFLICT', 'INVALID', 'LEGACY_RUNNING', 'RESOLVED', 'NOT_FOUND'];   // 창을 닫고 부른 쪽이 알리는 오류
    const ALERT_COUNT = 10;
    const ALERTS_EVERY_MS = 15000;
    const $ = id => document.getElementById(id);
    const marketName = m => m === 'KR' ? '국내 (원)' : '미국 (달러)';
    let current = null;            // 마지막으로 읽은 계좌. 멈추기 단추가 봅니다

    // ---------------------------------------------------------------- 비밀번호 창 (한 곳에서만 만듭니다)
    function canceled() {
        return Object.assign(new Error('비밀번호 창을 닫아 바꾸지 않았습니다.'), { code: 'CANCELED', fields: [] });
    }

    /** {title, lines:[문장], okText, ack: '확인했다는 말', run(password) → Promise}. run 의 결과를 돌려주고, 닫으면 CANCELED 로 거절합니다 */
    function askPassword(options) {
        return new Promise((resolve, reject) => {
            const previous = document.activeElement;
            const input = el('input', { class: 'tr-input', type: 'password', id: 'real-password', autocomplete: 'current-password', maxlength: '200' });
            const error = el('p', { class: 'tr-field-error', role: 'alert', hidden: true });
            const ack = options.ack ? el('input', { type: 'checkbox' }) : null;
            const ok = el('button', { class: 'tr-btn tr-primary', type: 'submit', text: options.okText || '확인' });
            const cancel = el('button', { class: 'tr-btn', type: 'button', text: '취소' });
            const form = el('form', { novalidate: true },
                el('h2', { class: 'tr-acct-title', id: 'real-password-title', text: options.title }),
                (options.lines || []).map(line => el('p', { class: 'tr-acct-gap' }, Trade.dated(line))),
                ack ? el('label', { class: 'tr-check tr-acct-gap' }, ack, el('span', { text: options.ack })) : null,
                el('div', { class: 'tr-field tr-acct-gap' }, el('label', { for: 'real-password', class: 'tr-acct-h', text: '비밀번호' }), input, error),
                el('div', { class: 'tr-dialog-actions' }, cancel, ok));
            const dialog = el('dialog', { class: 'tr-dialog', 'aria-labelledby': 'real-password-title' }, form);
            let busy = false;
            let done = false;

            function finish(settle, value) {
                if (done) return;
                done = true;
                input.value = '';
                if (dialog.open) dialog.close();
                dialog.remove();
                if (previous && previous.isConnected) previous.focus({ preventScroll: true });
                settle(value);
            }
            function say(text) {
                error.textContent = text;
                error.hidden = !text;
            }
            cancel.addEventListener('click', () => finish(reject, canceled()));
            dialog.addEventListener('cancel', e => { e.preventDefault(); if (!busy) finish(reject, canceled()); });
            dialog.addEventListener('close', () => { if (!busy) finish(reject, canceled()); });
            form.addEventListener('submit', async e => {
                e.preventDefault();
                if (busy) return;
                if (ack && !ack.checked) { say('위의 확인 칸을 눌러 주세요.'); ack.focus(); return; }
                if (!input.value) { say('비밀번호를 적어 주세요.'); input.focus(); return; }
                busy = true;
                ok.disabled = cancel.disabled = true;
                say('');
                try {
                    const result = await options.run(input.value);
                    finish(resolve, result);
                } catch (failure) {
                    input.value = '';
                    if (KEEP_OPEN_NOT.includes(failure.code) || !dialog.open) finish(reject, failure);
                    else {
                        say(failure.code === 'TOO_MANY_ATTEMPTS' && failure.retry_after
                            ? `비밀번호를 여러 번 틀려 잠시 막혔습니다. ${Math.ceil(failure.retry_after / 60)}분 뒤에 다시 해 주세요.`
                            : failure.message);
                    }
                } finally {
                    busy = false;
                    ok.disabled = cancel.disabled = false;
                    if (!done) input.focus();
                }
            });
            document.querySelector('.tr-root').append(dialog);
            dialog.showModal();
            input.focus();
        });
    }

    // ---------------------------------------------------------------- 다른 프로세스
    function showOther(text) {
        const box = $('real-other');
        setText(box, text || '');
        box.hidden = !text;
    }
    function noteError(e) {
        if (e.code === 'LEGACY_RUNNING') showOther(e.message);
    }

    // ---------------------------------------------------------------- 멈추기 (비밀번호를 묻지 않습니다)
    async function stopRequest(button, body, done) {
        button.disabled = true;
        try {
            await api.post(ACCOUNT + '/run', body);
            window.butlerToast(done, 'success');
        } catch (e) {
            noteError(e);
            window.butlerToast(Paper.explain(e), 'error');
        } finally {
            button.disabled = false;
            Paper.now();
        }
    }

    async function pauseOrResume() {
        const button = $('real-pause');
        if (!current || !current.buy_paused) { stopRequest(button, { action: 'pause_buy' }, '새로 사기를 멈췄습니다.'); return; }
        try {
            await askPassword({
                title: '새로 사기 다시 시작', lines: ['봇이 다시 실제 돈으로 삽니다.'], okText: '다시 시작',
                run: password => api.post(ACCOUNT + '/run', { action: 'resume_buy', password })
            });
            window.butlerToast('새로 사기를 다시 시작했습니다.', 'success');
        } catch (e) {
            noteError(e);
            if (e.code !== 'CANCELED') window.butlerToast(Paper.explain(e), 'error');
        }
        Paper.now();
    }

    async function turnOff() {
        const button = $('real-off');
        if (!await window.butlerConfirm('걸어 둔 주문을 취소하고 손절도 멈춥니다. 가진 종목은 직접 관리해야 합니다.', { okText: '봇 끄기', danger: true })) return;
        stopRequest(button, { action: 'stop' }, '봇을 껐습니다. 손절도 멈췄습니다.');
    }

    async function sellAll() {
        const button = $('real-sell-all');
        const count = current ? `봇이 산 종목 ${current.holdings.length}개를` : '봇이 산 종목을';
        if (!await window.butlerConfirm(`${count} 지금 가격에 모두 팔고 끕니다. 직접 산 주식은 그대로 둡니다. 장이 닫혀 있으면 다음 장에서 팝니다.`,
            { okText: '모두 팔고 끄기', danger: true })) return;
        stopRequest(button, { action: 'sell_all_stop' }, '모두 팔고 끕니다. 장이 닫혀 있으면 다음 장에서 팝니다.');
    }

    function drawStopBar(data) {
        const on = data.running || data.closing;
        $('real-stop').hidden = !on;
        const pause = $('real-pause');
        const all = $('real-sell-all');
        setText(pause, data.buy_paused ? '새로 사기 다시 시작' : '새로 사기 멈추기');
        pause.hidden = !data.running || data.selling_all;
        all.hidden = !data.running;
        setText(all, data.selling_all ? '모두 파는 중' : '모두 팔고 끄기');
        all.disabled = !!data.selling_all;
    }

    /** 붙어 있는 띠가 공통 머리글 바로 아래에 오게 합니다 */
    function placeTop() {
        const header = document.querySelector('main > header');
        const top = $('real-top');
        if (!header || !top) return;
        top.style.top = header.offsetHeight + 'px';
        document.querySelector('main').style.scrollPaddingTop = (header.offsetHeight + top.offsetHeight + 8) + 'px';
    }

    // ---------------------------------------------------------------- 계좌 상세에 실거래의 것을 더하기
    function extend(kit) {
        let ui = null;
        let tabbed = false;
        let legacyLoaded = false;
        let alertsAt = 0;
        // 시작 전 점검
        let check = null;             // {items, blocked, rev}
        let checkedRev = null;
        let checking = false;
        let checkError = '';

        const nameOf = symbol => (kit.data.names || {})[symbol] || symbol;
        const revOf = () => kit.saved ? kit.saved.rev : null;

        /** 설정 저장: 먼저 비밀번호 없이, 서버가 필요하다고 하면 창을 띄웁니다 */
        async function post(body) {
            const path = ACCOUNT + '/config';
            try {
                return await api.post(path, body);
            } catch (e) {
                noteError(e);
                if (e.code !== 'PASSWORD_REQUIRED') throw e;
                return askPassword({
                    title: '설정 바꾸기',
                    lines: ['다음과 같이 바뀝니다.', ...e.fields.map(f => f.message)],
                    okText: '저장', run: password => api.post(path, { ...body, password })
                });
            }
        }

        /** 비밀번호를 받는 확인 하나 (주문에 답하기, 정리, 수량 맞추기, 봇에서 빼기) */
        async function confirmWithPassword(options, path, body, done) {
            try {
                await askPassword({ ...options, run: password => api.post(path, { ...body, password }) });
                window.butlerToast(done, 'success');
                checkedRev = null;          // 점검 결과가 달라질 수 있어 다시 점검합니다
            } catch (e) {
                noteError(e);
                if (e.code !== 'CANCELED') window.butlerToast(Paper.explain(e), 'error');
            }
            Paper.now();
        }

        // ------------------------------------------------------------ 가진 종목 줄의 '더 보기'
        function holdingExtra(row) {
            const symbol = row.symbol;
            const panel = el('div', { class: 'tr-acct-row tr-acct-gap', hidden: true },
                el('button', { class: 'tr-btn', type: 'button', text: '봇에서 빼기', onClick: () => {
                    const name = nameOf(symbol);
                    confirmWithPassword({
                        title: `${name} 봇에서 빼기`, okText: '빼기',
                        lines: ['이 종목을 봇의 기록에서 뺍니다. 주식은 그대로 두고, 앞으로는 직접 관리합니다. 봇의 손절도 하지 않습니다.',
                            '봇에게 맡긴 총액은 그대로라 뺀 만큼 다른 종목을 새로 살 수 있습니다. 원하지 않으면 총액을 줄여 주세요.']
                    }, '/real/take-over', { symbol }, '봇에서 뺐습니다. 내가 직접 가진 것에는 몇 초 뒤에 보입니다.');
                } }));
            const more = el('button', { class: 'tr-btn', type: 'button', text: '더 보기', 'aria-expanded': 'false' });
            more.addEventListener('click', () => {
                panel.hidden = !panel.hidden;
                more.setAttribute('aria-expanded', String(!panel.hidden));
            });
            row.u.actions.append(more);
            row.node.querySelector('.tr-pos-top').after(panel);
        }

        // ------------------------------------------------------------ 자리 잡기
        function build(u) {
            ui = u;
            u.name = el('h2', { class: 'tr-acct-title' });
            u.state = el('span', { class: 'tr-tag' });
            u.autoText = el('p');
            u.autoNote = el('p', { class: 'tr-small' });
            u.leave = el('button', { class: 'tr-btn', type: 'button', text: '팔지 않고 꺼 두기',
                onClick: () => stopRequest(u.leave, { action: 'stop' }, '꺼 두었습니다. 가진 종목은 그대로입니다.') });
            u.auto = el('div', { class: 'tr-banner tr-warnbox', role: 'alert', hidden: true }, u.autoText, u.autoNote, u.leave);
            u.asks = el('ul', { 'aria-label': '답이 필요한 것' });
            u.error = el('div', { class: 'tr-banner', role: 'alert', hidden: true });

            u.draftList = el('ul');
            u.draft = el('section', { class: 'tr-banner', hidden: true },
                el('h3', { class: 'tr-acct-h', text: '켜려면 먼저 채워 주세요' }), u.draftList,
                el('p', { class: 'tr-small', text: '켠 기법이 없으면 아무것도 사지 않습니다. 기법은 모두 꺼진 채로 시작합니다.' }));

            u.checkList = el('ul');
            u.checkOkTitle = el('summary');
            u.checkOk = el('ul');
            u.checkOkBox = el('details', { class: 'tr-details' }, u.checkOkTitle, u.checkOk);
            u.checkNote = el('p', { class: 'tr-small', role: 'status' });
            u.recheck = el('button', { class: 'tr-btn', type: 'button', text: '다시 점검', onClick: () => runCheck() });
            u.start = el('button', { class: 'tr-btn tr-primary', type: 'button', text: '매매 시작', onClick: start });
            u.startWhy = el('p', { class: 'tr-small', id: 'real-start-why' });
            u.start.setAttribute('aria-describedby', 'real-start-why');
            u.check = el('section', { class: 'tr-acct-section tr-real-check', hidden: true },
                el('h3', { class: 'tr-acct-h', text: '시작 전 점검' }), u.checkNote, u.checkList, u.checkOkBox,
                el('div', { class: 'tr-acct-row tr-acct-gap' }, u.recheck, u.start), u.startWhy);

            // 손절 상태는 평가액 바로 아래에 언제나
            u.changeLine = u.equity.nextSibling;
            u.protect = el('p', { class: 'tr-protect', role: 'status' });
            u.never = el('p', { class: 'tr-small', text: '아직 켠 적이 없습니다.', hidden: true });
            u.equity.after(u.protect, u.never);

            u.holdSection.append(el('p', { class: 'tr-small tr-acct-gap',
                text: '봇이 산 종목을 토스 앱에서 직접 파셨으면, 봇이 알아챘다는 알림이 온 뒤에 다시 사 주세요.' }));
            u.userList = el('ul');
            u.userSection = el('section', { class: 'tr-acct-section', hidden: true },
                el('h3', { class: 'tr-acct-h', text: '내가 직접 가진 것 (봇이 건드리지 않음)' }), u.userList);
            u.holdSection.after(u.userSection);

            // Discord 알림을 받지 못했어도 볼 수 있게, 주의할 일만 모읍니다
            u.alerts = el('ul', { class: 'tr-log' });
            u.alertNote = el('p', { class: 'tr-small', role: 'status' });
            u.alertSection = el('section', { class: 'tr-acct-section', hidden: true },
                el('h3', { class: 'tr-acct-h', text: '최근 알림' }), u.alertNote, u.alerts);
            u.log.parentNode.before(u.alertSection);

            const legacy = el('div');
            root().replaceChildren(el('div', { class: 'tr-acct-row' }, u.name, u.state),
                u.auto, u.asks, u.error, u.draft, u.check, u.body, legacy);
            u.legacy = legacy;
        }
        const root = () => $('paper-view');

        // ------------------------------------------------------------ 답이 필요한 것
        function askItems(data) {
            const items = [];
            for (const order of data.orders) {
                if (['ask', 'odd', 'checking'].includes(order.state)) items.push({ key: `${order.state}:${order.id}:${order.found.length}`, order });
            }
            for (const [symbol, why] of Object.entries(data.locks || {})) {
                // 주문 때문에 잠긴 것은 위의 주문 줄이 말합니다
                if (items.some(i => i.order && i.order.symbol === symbol) && why === '확인되지 않은 주문이 있습니다.') continue;
                items.push({ key: `lock:${symbol}:${why}`, symbol, why });
            }
            // 답해야 하는 것이 먼저, 기다리면 되는 것은 뒤로
            const rank = i => !i.order ? 2 : i.order.state === 'ask' ? 0 : i.order.state === 'odd' ? 1 : 3;
            return items.sort((a, b) => rank(a) - rank(b));
        }

        function askRow(item) {
            const node = el('li', { class: 'tr-banner tr-warnbox' });
            if (!item.order) {
                const symbol = item.symbol;
                node.append(el('p', {}, el('b', { text: `${nameOf(symbol)}: 잠겨 있어 사고팔지 않습니다(손절도 멈춤).` })), el('p', {}, Trade.dated(item.why)));
                if (item.why.includes('수량을 맞춰')) {          // 서버의 MISMATCH 문장
                    node.append(el('button', { class: 'tr-btn', type: 'button', text: '토스 계좌에 맞추기', onClick: () => confirmWithPassword({
                        title: `${nameOf(symbol)} 토스 계좌에 맞추기`, okText: '맞추기',
                        lines: ['봇의 기록을 토스의 수량으로 줄입니다. 팔리는 것은 없습니다.']
                    }, '/real/match', { symbol }, '토스 계좌의 수량에 맞췄습니다.') }));
                }
                return { node };
            }
            const o = item.order;
            const market = kit.data.market;
            const name = nameOf(o.symbol);
            const what = `${name} ${Chart.number(o.qty, 4)}주 ${SIDE[o.side] || ''} 주문`;
            const sent = `봇이 보내려던 시각 ${when(o.ts)}, ${Chart.number(o.qty, 4)}주, ${typeof o.price === 'number' ? money(o.price, market) : '시장가'}`;
            const path = `/real/orders/${encodeURIComponent(o.id)}`;
            if (o.state === 'checking') {
                node.classList.remove('tr-warnbox');
                node.append(el('p', {}, el('b', { text: `${what}이 접수됐는지 확인하는 중입니다.` })),
                    el('p', { class: 'tr-small', text: '기다리면 됩니다.' }));
            } else if (o.state === 'odd') {
                node.append(el('p', {}, el('b', { text: `${what}: 토스의 답이 이상해 봇이 더 확인하지 않습니다.` })),
                    el('p', { text: '토스에서 이 주문을 찾을 수 없거나, 토스의 내용이 봇의 기록과 다릅니다. 이 종목은 사고팔지 않습니다(손절도 멈춤).' }),
                    el('p', { class: 'tr-small' }, Trade.dated(sent)),
                    el('p', { class: 'tr-acct-gap', text: '토스 앱의 주문 내역에서 이 주문이 끝난 것을 확인했으면 눌러 주세요.' }),
                    el('button', { class: 'tr-btn', type: 'button', text: '정리', onClick: () => confirmWithPassword({
                        title: '주문 정리', okText: '정리', lines: [`${what}을 끝난 것으로 정합니다.`, '토스 앱에서 끝난 것을 확인한 경우에만 눌러 주세요.']
                    }, path + '/settle', {}, '정리했습니다.') }));
            } else {
                const group = 'real-found-' + o.id;
                const one = o.found.length === 1;
                const error = el('p', { class: 'tr-field-error', role: 'alert', hidden: true });
                const rows = o.found.map(f => {
                    const text = `${f.at ? when(f.at) : '시각 모름'}, ${name} ${Chart.number(f.qty, 4)}주, `
                        + `${typeof f.price === 'number' ? money(f.price, market) : '시장가'}`
                        + (typeof f.filled === 'number' ? `, 체결 ${Chart.number(f.filled, 4)}주` : '');
                    if (one) return el('li', { class: 'tr-num' }, Trade.dated(text));
                    return el('li', {}, el('label', { class: 'tr-check tr-num' },
                        el('input', { type: 'radio', name: group, value: f.order_id, onChange: () => { error.hidden = true; } }), el('span', { text })));
                });
                const answer = mineIs => {
                    const picked = node.querySelector('input:checked');
                    if (mineIs && !one && !picked) {
                        error.textContent = '봇이 낸 주문을 하나 골라 주세요.';
                        error.hidden = false;
                        node.querySelector('input').focus();
                        return;
                    }
                    const chosen = mineIs ? (one ? o.found[0].order_id : picked.value) : null;
                    confirmWithPassword({
                        title: mineIs ? '봇이 낸 주문으로 정하기' : '내가 낸 주문으로 정하기', okText: '정하기',
                        lines: [what, mineIs ? '고른 주문을 봇의 주문으로 기록하고 이어서 관리합니다.'
                            : '위의 비슷한 주문은 봇의 것이 아닌 것으로 정합니다. 봇은 그 주문을 건드리지 않습니다.']
                    }, path + '/resolve', chosen ? { is_bot_order: true, order_id: chosen } : { is_bot_order: false }, '답을 저장했습니다.');
                };
                node.append(el('p', {}, el('b', { text: `${what}이 봇이 낸 주문인지 확인해 주세요.` })),
                    el('p', { class: 'tr-small' }, Trade.dated(sent)),
                    el('p', { class: 'tr-acct-gap', text: '토스에 있는 비슷한 주문' }), el('ul', {}, rows), error,
                    el('p', { class: 'tr-small', text: `토스 앱의 주문 내역에서 ${name}의 위 시각 주문을 찾아, 직접 내신 것인지 확인해 주세요. 답할 때까지 이 종목은 사고팔지 않습니다(손절도 멈춤).` }),
                    el('div', { class: 'tr-acct-row' },
                        el('button', { class: 'tr-btn', type: 'button', text: '봇이 낸 주문', onClick: () => answer(true) }),
                        el('button', { class: 'tr-btn', type: 'button', text: '내가 낸 주문', onClick: () => answer(false) })));
            }
            return { node };
        }

        // ------------------------------------------------------------ 처음 채우기
        function goTo(selector) {
            ui.showTab('config');
            const found = ui.cols.querySelector(selector);
            if (!found) return;
            if (found.tagName === 'DETAILS') found.open = true;
            found.scrollIntoView({ block: 'center' });
            const control = found.querySelector('input');
            if (control) control.focus({ preventScroll: true });
        }
        function drawDraft(data) {
            ui.draft.hidden = !data.draft;
            if (!data.draft) return;
            const limits = data.config.real_limits || {};
            const blanks = [
                !limits.budget_total && ['budget', '봇에게 맡길 총액', '[data-path="real_limits.budget_total"]'],
                !limits.max_order_amount && ['max', '1회 최대 금액', '[data-path="real_limits.max_order_amount"]'],
                !(data.config.symbols || []).length && ['symbols', '종목 (하나 이상)', '.tr-symbols']
            ].filter(Boolean).map(([id, label, selector]) => ({ id, label, selector }));
            keyed(ui.draftList, blanks, b => b.id, item => ({ node: el('li', { class: 'tr-symbol' }, el('span', { text: item.label }),
                el('button', { class: 'tr-btn', type: 'button', text: '채우기', 'aria-label': item.label + ' 채우기', onClick: () => goTo(item.selector) })) }),
            () => {});
        }

        // ------------------------------------------------------------ 시작 전 점검
        const HELP = {
            account: ['토스 키는 도움말 화면에서 바꿀 수 있습니다.', '/vwap/help', '도움말'],
            lease: ['서버가 하나만 켜져 있는지 확인한 뒤 다시 점검해 주세요.'],
            orders: ['위의 확인이 필요한 주문에 답한 뒤 다시 점검해 주세요.'],
            config: ['아래 설정에서 고친 뒤 저장해 주세요.'],
            emergency: ['아래 설정에서 고친 뒤 저장해 주세요.'],
            stocks: ['아래 종목 목록에서 고친 뒤 다시 점검해 주세요.']
        };
        const MARK = { block: '✕ 막힘', warn: '! 주의', ok: '✓ 정상' };

        function checkRow(item) {
            const help = item.level === 'block' && HELP[item.id];
            return el('li', { class: 'tr-check-row is-' + item.level },
                el('b', { text: MARK[item.level] || item.level }),
                el('span', {}, el('b', { text: item.label + ' ' }), Trade.dated(item.text),
                    help ? el('span', { class: 'tr-small tr-check-help' }, help[0], help[1] ? [' ', el('a', { href: help[1], text: help[2] })] : null) : null));
        }

        function drawCheck() {
            const data = kit.data;
            const off = !data.running && !data.closing && !data.draft;
            ui.check.hidden = !off;
            if (!off) return;
            const items = check ? check.items : [];
            const key = JSON.stringify(items);
            if (ui.checkList.dataset.key !== key) {
                ui.checkList.dataset.key = key;
                ui.checkList.replaceChildren(...['block', 'warn'].flatMap(level => items.filter(i => i.level === level).map(checkRow)));
                const fine = items.filter(i => i.level === 'ok');
                ui.checkOk.replaceChildren(...fine.map(checkRow));
                ui.checkOkTitle.textContent = `정상 ${fine.length}개`;
                ui.checkOkBox.hidden = !fine.length;
            }
            setText(ui.checkNote, checking ? '점검하는 중입니다. 몇 초 걸립니다.' : checkError);
            ui.recheck.disabled = checking;
            const stale = !!check && check.rev !== revOf();
            const why = checking || !check ? '점검이 끝나야 시작할 수 있습니다.' : stale ? '설정이 바뀌었습니다. 다시 점검해 주세요.'
                : check.blocked ? '✕ 표시된 것을 풀어야 시작할 수 있습니다.' : '';
            setText(ui.startWhy, why);
            ui.start.disabled = !!why;
        }

        async function runCheck() {
            if (checking) return;
            checking = true;
            checkError = '';
            const rev = revOf();
            checkedRev = rev;
            drawCheck();
            try {
                const result = await api.get('/real/preflight', QUIET);
                check = { items: result.items, blocked: result.blocked, rev };
                const elsewhere = (kit.data.reason || '').startsWith(OTHER_PROCESS);
                if (!elsewhere && !result.items.some(i => i.id === 'lease' && i.level === 'block')) showOther('');
            } catch (e) {
                check = null;
                noteError(e);
                checkError = '점검하지 못했습니다. ' + e.message;
            } finally {
                checking = false;
                if (ui && ui.check.isConnected) drawCheck();
            }
        }

        async function start() {
            const data = kit.data;
            const config = kit.saved;
            const limits = config.limits;
            const real = config.real_limits;
            const stop = ((config.guards || {}).stop_loss || {}).params || {};
            const methods = (kit.catalog.methods || []).filter(m => config.methods[m.id] && config.methods[m.id].on).map(m => m.name);
            const stopped = data.run.auto_stop;
            const lines = [
                `총액 ${money(real.budget_total, data.market)}, 1회 최대 ${money(real.max_order_amount, data.market)}`,
                `최대 ${limits.max_positions}종목, 손절 ${stop.pct}%` + (stop.overnight_pct !== undefined ? ` (밤을 넘긴 것 ${stop.overnight_pct}%)` : '')
                    + `, 하루 손실 한도 ${limits.daily_loss_pct}%`,
                `켠 기법: ${methods.join(', ') || '없음 (아무것도 사지 않습니다)'}`,
                `종목: ${config.symbols.map(s => s.name || s.symbol).join(', ')}`,
                '수수료를 빼고 꾸준히 버는 것이 확인된 기법은 아직 없습니다.',
                '이 서버(S9)가 꺼지면 손절도 멈춥니다.'
            ];
            if (!ui.saveBar.hidden) lines.push('저장하지 않은 값이 있습니다. 저장된 값으로 시작합니다.');
            const soon = ((check && check.items) || []).find(i => i.id === 'sell_now');
            if (soon) lines.unshift(soon.text);
            if (stopped) lines.unshift(`자동으로 멈춘 까닭: ${stopped.text}`);
            if (data.run.stop_when_flat) lines.push('모두 팔고 끄던 중이었습니다. 시작하면 남은 종목을 마저 팔고 끕니다.');
            else if (data.run.sell_now.length) lines.push('팔기를 눌러 둔 종목은 시작하면 바로 팝니다.');
            try {
                await askPassword({
                    title: '실제 돈으로 매매 시작', lines, okText: '매매 시작', ack: stopped ? '확인했습니다' : null,
                    run: async password => {
                        try {
                            return await api.post(ACCOUNT + '/run', { action: 'start', password, ...(stopped ? { acknowledge: true } : {}) });
                        } catch (e) {
                            if (e.code === 'PREFLIGHT_BLOCKED') runCheck();
                            noteError(e);
                            throw e;
                        }
                    }
                });
                window.butlerToast('매매를 시작했습니다.', 'success');
                check = null;
                checkedRev = null;
                showOther('');
            } catch (e) {
                if (e.code !== 'CANCELED') window.butlerToast(Paper.explain(e), 'error');
            }
            Paper.now();
        }

        // ------------------------------------------------------------ 읽을 때마다
        function drawProtect(data) {
            const guard = data.protecting;
            const alarm = !guard.on && (data.running || data.holdings.length > 0);      // 꺼져 있고 가진 것도 없으면 조용히
            setText(ui.protect, (guard.on ? '손절: ' : alarm ? '⚠ 손절 안 됨. ' : '') + guard.text);
            ui.protect.classList.toggle('is-off', alarm);
        }

        function drawUser(data) {
            const held = Object.entries(data.user_holdings || {}).map(([symbol, qty]) => ({ key: 'held:' + symbol,
                text: `${nameOf(symbol)} ${Chart.number(qty, 4)}주 보유` }));
            const seen = {};
            const orders = (data.user_orders || []).map(o => {
                const base = `${o.symbol}:${o.side}:${o.qty}`;
                seen[base] = (seen[base] || 0) + 1;
                return { key: `order:${base}:${seen[base]}`,
                    text: `${nameOf(o.symbol)} ${typeof o.qty === 'number' ? Chart.number(o.qty, 4) + '주 ' : ''}직접 낸 ${SIDE[o.side] || ''} 주문` };
            });
            const rows = [...held, ...orders];
            ui.userSection.hidden = !rows.length;
            keyed(ui.userList, rows, r => r.key, () => ({ node: el('li', { class: 'tr-symbol' }) }), (row, item) => setText(row.node, item.text));
        }

        async function loadAlerts() {
            if (Date.now() - alertsAt < ALERTS_EVERY_MS) return;
            alertsAt = Date.now();
            const u = ui;
            try {
                const rows = await api.get('/events?account=real&limit=100', QUIET);
                const items = rows.filter(e => e.level !== 'info').slice(0, ALERT_COUNT);
                keyed(u.alerts, items, e => [e.ts, e.type, e.text].join('|'), item => {
                    const text = el('p');
                    setDated(text, item.text);
                    return { node: el('li', {}, el('p', { class: 'tr-small tr-num', text: when(item.ts) }), text) };
                }, () => {});
                setText(u.alertNote, '');
                u.alertSection.hidden = !items.length;
            } catch (e) {
                console.error(e);
                setText(u.alertNote, '최근 알림을 새로 읽지 못했습니다.');
                u.alertSection.hidden = false;
            }
        }

        function draw(data) {
            current = data;
            const u = ui;
            drawStopBar(data);
            loadAlerts();
            if (data.reason && data.reason.startsWith(OTHER_PROCESS)) showOther(data.reason);
            setText(u.name, data.name);
            setText(u.state, data.closing ? '모두 파는 중' : data.draft ? '설정 중' : Paper.stateText(data));

            const broken = !!data.error && !data.draft && (data.cash === null || !data.config || !data.config.symbols);
            u.body.hidden = broken;
            u.error.hidden = !data.error || data.draft;
            u.error.classList.toggle('tr-warnbox', broken);
            setText(u.error, data.draft ? '' : data.error || '');
            keyed(u.asks, data.orders ? askItems(data) : [], i => i.key, askRow, () => {});

            const run = data.run;
            const stopped = run.auto_stop;
            u.auto.hidden = !stopped || broken;
            if (stopped) {
                setDated(u.autoText, `${stopped.at ? when(stopped.at) + '에 자동으로 멈췄습니다. ' : '자동으로 멈췄습니다. '}${stopped.text || ''}`);
                setText(u.autoNote, data.holdings.length ? '봇이 산 종목의 손절도 멈춰 있습니다. 다시 시작하거나 토스 앱에서 직접 관리해 주세요.' : '까닭을 확인한 뒤 다시 시작할 수 있습니다.');
                u.leave.hidden = !(run.stop_when_flat || run.sell_now.length);
            }
            if (broken) { u.draft.hidden = u.check.hidden = true; return false; }

            u.body.classList.remove('tr-is-stale');
            const never = !data.seq;
            u.equity.hidden = u.changeLine.hidden = u.cash.hidden = never;
            u.never.hidden = !never;
            drawProtect(data);
            drawUser(data);
            drawDraft(data);
            // 처음 채우는 동안에는 좁은 화면에서 설정부터 보여 줍니다
            if (!tabbed) { tabbed = true; if (never) u.showTab('config'); }

            const off = !data.running && !data.closing && !data.draft;
            if (!off) { check = null; checkedRev = null; }
            drawCheck();
            if (off && !checking && kit.saved && checkedRev !== revOf()) runCheck();
            if (!legacyLoaded) {
                legacyLoaded = true;
                Paper.loadLegacy(u.legacy, [['real', '예전 실거래']], '예전 실거래 기록');
            }
            placeTop();
            return true;
        }

        function stale(on) {
            if (!ui) return;
            ui.body.classList.toggle('tr-is-stale', on);
            if (!on) return;
            setText(ui.protect, '⚠ 통신이 끊겨 지금 손절이 되는지 알 수 없습니다. 아래는 마지막으로 받은 값입니다.');
            ui.protect.classList.add('is-off');
        }
        page.stale = stale;

        return { build, draw, post, holdingExtra };
    }
    const page = {};               // 지금 보이는 계좌 화면의 stale()

    // ---------------------------------------------------------------- 처음: 계좌가 없을 때
    function setup(root, done) {
        const status = el('p', { class: 'tr-small', role: 'status', text: '불러오는 중입니다.' });
        root.replaceChildren(el('div', { class: 'tr-acct-narrow' }, status));
        let old = null;

        async function load() {
            try { old = await api.get('/real/import'); }
            catch (e) {
                status.replaceChildren(e.message + ' ', el('button', { class: 'tr-btn', type: 'button', text: '다시 해 보기', onClick: load }));
                return;
            }
            draw();
        }

        function draw() {
            let market = old.market || 'US';
            const note = el('p', { class: 'tr-field-error', role: 'alert', hidden: true });
            const create = async (button, fromLegacy) => {
                button.disabled = true;
                note.hidden = true;
                try {
                    await api.post('/real/create', { market, from_legacy: fromLegacy });
                    window.butlerToast('실제 계좌를 만들었습니다. 이어서 금액과 종목을 정해 주세요.', 'success');
                    done();
                } catch (e) {
                    noteError(e);
                    note.textContent = Paper.explain(e);
                    note.hidden = false;
                    button.disabled = false;
                }
            };
            const seg = el('div', { class: 'tr-seg', role: 'group', 'aria-label': '시장', dataset: { value: market } },
                ['US', 'KR'].map(m => el('button', { type: 'button', dataset: { v: m }, text: marketName(m) })));
            const legacyButton = el('button', { class: 'tr-btn tr-primary', type: 'button', text: '예전 봇의 설정 가져오기',
                onClick: () => create(legacyButton, true) });
            const blankButton = el('button', { class: 'tr-btn', type: 'button', text: '새로 만들기', onClick: () => create(blankButton, false) });
            const legacyNote = el('p', { class: 'tr-small' });
            const legacyBox = el('div', { class: 'tr-acct-section' },
                el('h3', { class: 'tr-acct-h', text: '예전 실거래 설정' }), legacyNote,
                el('ul', { class: 'tr-log' }, (old.notes || []).map(n => el('li', { class: 'tr-small' }, Trade.dated(n)))),
                old.available ? el('div', { class: 'tr-acct-gap' }, legacyButton) : null);
            const sync = () => {
                if (!old.available) return;
                const same = market === old.market;
                legacyButton.disabled = !same;
                const symbols = (old.config.symbols || []).map(s => s.name || s.symbol).join(', ');
                legacyNote.textContent = `${marketName(old.market)}, 종목 ${symbols || '없음'}. `
                    + (same ? '금액은 가져오지 않습니다.' : '예전 설정은 시장이 달라 고른 시장에서는 가져올 수 없습니다.');
            };
            Trade.segment(seg, value => { market = value; sync(); });
            sync();

            const legacy = el('div');
            root.replaceChildren(el('div', { class: 'tr-acct-narrow' },
                el('h2', { class: 'tr-acct-title', text: '실거래 처음 설정' }),
                el('p', { text: '아직 실제 계좌가 없습니다. 만들어도 바로 매매하지 않습니다.' }),
                el('p', { class: 'tr-small', text: '순서: 시장, 총액과 1회 최대 금액, 종목, 기법. 그다음 점검하고 시작합니다.' }),
                el('h3', { class: 'tr-acct-h tr-acct-gap', text: '시장' }), seg,
                old.available || (old.notes || []).length ? legacyBox : null,
                el('div', { class: 'tr-acct-section' }, blankButton), note, legacy));
            Paper.loadLegacy(legacy, [['real', '예전 실거래']], '예전 실거래 기록');
        }
        load();
    }

    // ---------------------------------------------------------------- 화면
    Paper.views.real = function (root) {
        let detail = null;
        let waiting = false;         // 계좌가 없어 만들기를 기다리는 중
        let seen = false;            // 계좌를 한 번이라도 읽었음
        const open = () => { detail = Paper.parts.accountDetail(root, 'real', extend); };
        open();

        async function refresh(first) {
            if (waiting) return;
            try {
                await detail.refresh(first);
                seen = true;
            } catch (e) {
                if (current) seen = true;
                if (e.status === 404 && !seen) {
                    waiting = true;
                    detail.destroy();
                    $('real-stop').hidden = true;
                    setup(root, () => { waiting = false; open(); Paper.now(); });
                    return;
                }
                // 상태를 한 번도 못 읽었으면 켜져 있을 수 있으므로 멈추기 단추를 내놓습니다
                if (!current) $('real-stop').hidden = false;
                throw e;
            }
        }
        return {
            refresh,
            get loading() { return detail.loading; },
            stale: on => { if (page.stale) page.stale(on); },
            destroy() { detail.destroy(); }
        };
    };

    // paper.js 가 화면을 그리기 전에(DOMContentLoaded) 단추를 잇습니다
    document.addEventListener('DOMContentLoaded', () => {
        $('real-pause').addEventListener('click', pauseOrResume);
        $('real-off').addEventListener('click', turnOff);
        $('real-sell-all').addEventListener('click', sellAll);
        window.addEventListener('resize', placeTop);
        placeTop();
    });
})();
