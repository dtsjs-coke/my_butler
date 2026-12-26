/* 도움말 화면(/vwap/help): 사용 설명서, 토스 연결 키와 비밀번호 바꾸기, 비용 안내.
 * 설명서는 docs/vwap_user_guide.md 를 marked 로 바꾸고 DOMPurify 로 거른 조각으로 받아 붙입니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const { el, api } = Trade;
    const $ = id => document.getElementById(id);

    // ---------------------------------------------------------------- 설명서
    /** 조사가 붙은 **굵게** 도 <strong> 으로 바꿉니다. 백틱 안은 그대로 둡니다 */
    function prepare(markdown) {
        return markdown.split(/(`[^`\n]*`)/).map((part, i) => i % 2 ? part
            : part.replace(/\*\*([^*\n]*[^*\s])\*\*/g, (_, t) => '<strong>' + t + '</strong>')).join('');
    }

    /** 설명서를 차례와 본문으로 */
    function section(markdown) {
        const body = el('div', { class: 'tr-doc' });
        // '10만 원~10억 원'의 물결표를 취소선으로 읽지 않게 합니다
        const marked = new window.marked.Marked({ gfm: true, breaks: false, tokenizer: { del() { return undefined; } } });
        body.append(window.DOMPurify.sanitize(marked.parse(prepare(markdown)), {
            USE_PROFILES: { html: true }, FORBID_TAGS: ['img', 'style', 'form', 'input', 'button'], RETURN_DOM_FRAGMENT: true
        }));
        body.querySelectorAll('a[href]').forEach(a => {
            if (/^https?:/i.test(a.getAttribute('href') || '')) { a.target = '_blank'; a.rel = 'noopener noreferrer'; }
        });
        body.querySelectorAll('table').forEach(table => {
            if (table.rows[0].cells.length > 4) table.classList.add('is-wide');     // 칸이 많은 표만 옆으로 밀어서 봅니다
            const wrap = el('div', { class: 'tr-scroll', tabindex: '0', role: 'region', 'aria-label': '표' });
            table.before(wrap);
            wrap.append(table);
        });
        const headings = Array.from(body.querySelectorAll('h2'));
        headings.forEach((h, n) => { h.id = 'guide-' + n; });
        const toc = headings.length > 1 ? el('nav', { class: 'tr-doc-toc', 'aria-label': '차례' },
            headings.map(h => el('a', { href: '#' + h.id, text: h.textContent.replace(/\s*[(*（].*$/, '').trim() }))) : null;
        return [toc, body];
    }

    function drawGuide(markdown) {
        const host = $('help-guide-body');
        if (!window.marked || !window.DOMPurify) {
            host.replaceChildren(el('pre', { class: 'tr-doc-raw', text: markdown }));
            return;
        }
        host.replaceChildren(...section(markdown).filter(Boolean));
    }

    async function loadGuide() {
        const note = $('help-guide-note');
        const retry = $('help-guide-retry');
        note.hidden = false;
        retry.hidden = true;
        note.textContent = '불러오는 중입니다.';
        try {
            const response = await window.butlerFetch('/vwap/api/user-guide', { cache: 'no-store' });
            const data = await response.json().catch(() => null);
            if (!response.ok || !data || typeof data.markdown !== 'string') {
                throw new Error((data && data.message) || '설명서를 불러오지 못했습니다.');
            }
            drawGuide(data.markdown);
            note.hidden = true;
        } catch (e) {
            console.error(e);
            note.textContent = e instanceof TypeError ? '설명서를 불러오지 못했습니다. 인터넷 연결을 확인해 주세요.' : e.message;
            retry.hidden = false;
        }
    }

    // ---------------------------------------------------------------- 토스 키와 비밀번호
    const FIELDS = {
        toss_client_id: 'help-client-id', toss_client_secret: 'help-client-secret', toss_account_seq: 'help-account-seq',
        new_admin_password: 'help-new-password', new_admin_password2: 'help-new-password2', current_password: 'help-current-password'
    };
    const TOSS_KEYS = ['toss_client_id', 'toss_client_secret', 'toss_account_seq'];

    /** 저장된 값이 있는지만 가린 표시로 보여 줍니다 */
    async function loadState() {
        let config = null;
        try {
            const response = await window.butlerFetch('/vwap/api/config', { redirectOn401: false, cache: 'no-store' });
            const data = await response.json();
            if (response.ok) config = data.config;
        } catch (e) { console.error(e); }
        document.querySelectorAll('[data-state]').forEach(node => {
            node.textContent = !config ? '지금 상태를 확인하지 못했습니다.'
                : config[node.dataset.state] ? '저장됨 ••••••••' : '아직 없습니다.';
        });
    }

    // 실제 돈으로 매매하는 것이 켜져 있는지. 켜져 있으면 true, 확인하지 못했으면 null
    async function realRunning() {
        return api.get('/accounts/real').then(account => !!(account.running || account.closing),
            e => e.status === 404 ? false : null);              // 404: 실제 계좌를 만든 적이 없음
    }

    async function save(event) {
        event.preventDefault();
        const form = $('help-form');
        const button = $('help-save');
        const value = name => $(FIELDS[name]).value;
        const fail = (path, message) => Trade.showErrors(form, { fields: [{ path, message }] });
        Trade.clearErrors(form);

        const payload = {};
        for (const key of TOSS_KEYS) if (value(key).trim()) payload[key] = value(key).trim();
        const password = value('new_admin_password');
        if (password !== value('new_admin_password2')) return fail('new_admin_password2', '새 비밀번호 두 칸이 서로 다릅니다.');
        if (password && password.length < 10) return fail('new_admin_password', '새 비밀번호는 10자 이상이어야 합니다.');
        if (password) payload.new_admin_password = password;
        if (!Object.keys(payload).length) return fail('', '바꿀 칸을 하나 이상 적어 주세요.');
        if (!value('current_password')) return fail('current_password', '현재 비밀번호를 적어 주세요.');
        payload.current_password = value('current_password');

        button.disabled = true;
        try {
            if (TOSS_KEYS.some(key => key in payload)) {
                const running = await realRunning();
                if (running !== false) {
                    const lead = running ? '실거래가 지금 켜져 있습니다.' : '실거래가 켜져 있는지 확인하지 못했습니다.';
                    const yes = await window.butlerConfirm(`${lead} 토스 키를 바꾸면 봇이 같은 계좌인지 확인한 뒤 이어서 매매합니다. 다른 계좌의 키면 봇이 멈추고 손절도 하지 않습니다. 저장할까요?`,
                        { okText: '저장' });
                    if (!yes) return;
                }
            }
            const response = await window.butlerFetch('/vwap/api/config', {
                method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
            });
            const data = await response.json().catch(() => ({}));
            if (!response.ok) {
                const message = data.message || '저장하지 못했습니다. 잠시 뒤 다시 눌러 주세요.';
                const about = data.reason === 'invalid_password' || data.reason === 'current_password_required'
                    || data.reason === 'too_many_attempts' ? 'current_password' : '';
                return fail(about, message);
            }
            for (const id of Object.values(FIELDS)) $(id).value = '';
            window.butlerToast(password ? '저장했습니다. 다른 기기의 로그인은 모두 풀렸습니다.' : '저장했습니다.', 'success');
            await loadState();
        } catch (e) {
            console.error(e);
            fail('', '서버에 연결하지 못했습니다. 인터넷 연결을 확인하고 다시 눌러 주세요.');
        } finally {
            button.disabled = false;
        }
    }

    document.addEventListener('DOMContentLoaded', async () => {
        Trade.subnav($('help-subnav'), 'help');
        $('help-form').addEventListener('submit', save);
        $('help-guide-retry').addEventListener('click', loadGuide);
        loadState();
        api.get('/catalog').then(catalog => { $('help-fee-note').textContent = catalog.fee_note; })
            .catch(e => { $('help-fee-note').textContent = e.message; });
        await loadGuide();
        // 주소에 적힌 자리(#help-keys 등)는 설명서가 채워진 다음에 다시 찾아갑니다
        const target = location.hash && $(location.hash.slice(1));
        if (target) target.scrollIntoView({ block: 'start' });
    });
})();
