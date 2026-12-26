/* 주식 화면 공용 부품 (백테스트·가상매매·실거래). 전역은 ButlerTrade 하나입니다. base.html 과 chart-theme.js 뒤에 불러옵니다.
 *
 * ButlerTrade.api.get('/catalog')            앞에 /vwap/api/trading 을 붙입니다. 성공이면 data 를 돌려줍니다.
 * ButlerTrade.api.post('/lab/dca', body)     body 를 안 주면 {} 를 JSON 으로 보냅니다.
 *                                            실패면 Error{status, code, message, fields, symbol, job_id} 를 던집니다.
 * ButlerTrade.showErrors(root, error)        fields[].path 를 root 안의 [data-path] 칸 바로 아래에 적고 첫 칸으로 갑니다.
 *                                            맞는 칸이 없으면 [data-error-top] (없으면 root 맨 위)에 적습니다.
 * ButlerTrade.clearErrors(root)
 * ButlerTrade.symbolPicker(host, {market, label, onPick})  → {setMarket(m), clear()}
 *                                            onPick({market, symbol, name, type})
 * ButlerTrade.subnav(host, 'lab')            하위 메뉴 한 줄 (home, paper, real, lab, help)
 * ButlerTrade.segment(host, onChange)        .tr-seg[data-value] 안의 button[data-v] 고르기 → {set, get}
 * ButlerTrade.josa(word, '을', '를')          앞말에 맞는 조사를 붙입니다.
 * ButlerTrade.signedMoney(v, 'USD')          이익이면 + 를 붙인 돈. signClass(v) 는 색, signed(v, 글) 은 색 입힌 조각
 * ButlerTrade.goTo(node)                     화면을 다 바꾼 다음 그 자리로 갑니다.
 * api.get(path, {redirectOn401:false})       자동 새로고침처럼 로그인 화면으로 옮기면 안 될 때
 * ButlerTrade.moneyInput(input)              벗어날 때 쉼표를 붙입니다.
 * ButlerTrade.readNumber(input)              빈 칸은 null, 숫자면 숫자, 그 밖에는 적은 글자 그대로(서버가 이유를 알려 줍니다)
 * ButlerTrade.el(tag, attrs, ...children)    글자는 항상 textContent 로 들어갑니다.
 * ButlerTrade.dated(text)                    날짜가 줄 끝에서 잘리지 않게 나눈 조각들. el(...) 의 자식으로 넣습니다.
 */
(function () {
    'use strict';
    const BASE = '/vwap/api/trading';
    const OFFLINE = '서버에 연결하지 못했습니다. 인터넷 연결을 확인하고 다시 눌러 주세요.';
    const UNREADABLE = '서버의 답을 읽지 못했습니다. 잠시 뒤 다시 눌러 주세요.';
    const SYMBOL_RE = { US: /^[A-Z]{1,5}([.-][A-Z]{1,2})?$/, KR: /^[0-9][0-9A-Z]{5}$/ };

    /** el('button', {class:'tr-btn', type:'button', onClick: fn, dataset:{path:'x'}}, '글자') */
    function el(tag, attrs, ...children) {
        const node = document.createElement(tag);
        for (const [key, value] of Object.entries(attrs || {})) {
            if (value === null || value === undefined || value === false) continue;
            if (key === 'class') node.className = value;
            else if (key === 'dataset') Object.assign(node.dataset, value);
            else if (key === 'onClick') node.addEventListener('click', value);
            else if (key === 'onChange') node.addEventListener('change', value);
            else if (key === 'onInput') node.addEventListener('input', value);
            else if (key === 'text') node.textContent = value;
            else node.setAttribute(key, value === true ? '' : String(value));
        }
        for (const child of children.flat()) {
            if (child === null || child === undefined || child === false) continue;
            node.append(child instanceof Node ? child : document.createTextNode(String(child)));
        }
        return node;
    }

    function dated(text) {
        return String(text).split(/(\d{4}-\d{2}-\d{2})/).map((part, n) => n % 2 ? el('span', { class: 'tr-nowrap', text: part }) : part);
    }

    // ---------------------------------------------------------------- API
    function apiError(status, info) {
        const e = new Error(info.message || UNREADABLE);
        e.status = status;
        e.code = info.code || 'UNKNOWN';
        e.fields = Array.isArray(info.fields) ? info.fields : [];
        e.symbol = info.symbol;
        e.job_id = info.job_id;
        e.retry_after = info.retry_after;
        return e;
    }

    async function request(path, options) {
        let response;
        try {
            response = await window.butlerFetch(BASE + path, options);
        } catch (e) {
            throw apiError(0, { code: 'NETWORK', message: OFFLINE });
        }
        let payload = null;
        try { payload = await response.json(); } catch (e) { /* 아래에서 처리 */ }
        if (response.ok && payload && payload.ok) return payload.data;
        throw apiError(response.status, (payload && payload.error) || {});
    }

    const api = {
        get: (path, options) => request(path, { method: 'GET', ...options }),
        post: (path, body) => request(path, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {})
        })
    };

    // ---------------------------------------------------------------- 칸 옆 오류
    let errorSeq = 0;

    function clearErrors(root) {
        root.querySelectorAll('.tr-field-error').forEach(node => node.remove());
        root.querySelectorAll('[aria-invalid="true"]').forEach(node => {
            node.removeAttribute('aria-invalid');
            node.removeAttribute('aria-describedby');
        });
    }

    /** 그 칸을 고치기 시작하면 오류 글을 지웁니다 */
    function clearOnEdit(field, message, control) {
        const done = e => {
            if (e.type === 'click' && !e.target.closest('button')) return;
            message.remove();
            if (control && control.getAttribute('aria-describedby') === message.id) {
                control.removeAttribute('aria-invalid');
                control.removeAttribute('aria-describedby');
            }
            ['input', 'change', 'click'].forEach(type => field.removeEventListener(type, done));
        };
        ['input', 'change', 'click'].forEach(type => field.addEventListener(type, done));
    }

    function findField(root, path) {
        const parts = String(path || '').split('.');
        while (parts.length) {
            const wanted = parts.join('.');
            const found = Array.from(root.querySelectorAll('[data-path]'))
                .find(node => node.dataset.path.split(' ').includes(wanted) && !node.closest('[hidden]'));
            if (found) return found;
            parts.pop();
        }
        return null;
    }

    function showErrors(root, error) {
        clearErrors(root);
        const rows = error.fields && error.fields.length ? error.fields : [{ path: '', message: error.message }];
        let first = null;
        for (const row of rows) {
            const id = 'tr-error-' + (++errorSeq);
            const message = el('p', { class: 'tr-field-error', id, role: 'alert', text: row.message });
            const field = findField(root, row.path);
            if (field) {
                for (let d = field.closest('details'); d; d = d.parentElement.closest('details')) d.open = true;
                field.append(message);
                const control = field.matches('input,select,textarea') ? field : field.querySelector('input,select,textarea,button');
                if (control) {
                    control.setAttribute('aria-invalid', 'true');
                    control.setAttribute('aria-describedby', id);
                }
                clearOnEdit(field, message, control);
                first = first || { node: field, control };
            } else {
                const top = root.querySelector('[data-error-top]') || root;
                top.prepend(message);
                first = first || { node: message, control: null };
            }
        }
        if (first) {
            if (first.control) first.control.focus({ preventScroll: true });
            first.node.scrollIntoView({ block: 'center' });
        }
    }

    // ---------------------------------------------------------------- 종목 찾기
    let pickerSeq = 0;

    function symbolPicker(host, options) {
        const id = 'tr-picker-' + (++pickerSeq);
        let market = options.market || 'US';
        let items = [];
        let active = -1;
        let latest = 0;          // 늦게 온 옛 답을 버리기 위한 번호
        let timer = null;
        let listFailed = false;

        const input = el('input', {
            class: 'tr-input', type: 'text', role: 'combobox', id: id + '-input', autocomplete: 'off',
            autocapitalize: 'characters', spellcheck: 'false', maxlength: '20', enterkeyhint: 'search',
            'aria-autocomplete': 'list', 'aria-expanded': 'false', 'aria-controls': id + '-list',
            'aria-label': options.label || '종목 이름이나 코드', placeholder: '종목 이름이나 코드'
        });
        const list = el('ul', { class: 'tr-picker-list', id: id + '-list', role: 'listbox', hidden: true });
        const note = el('p', { class: 'tr-small tr-picker-note', role: 'status', hidden: true });
        host.replaceChildren(el('div', { class: 'tr-picker' }, input, list), note);

        function say(text) {
            note.textContent = text || '';
            note.hidden = !text;
        }
        function close() {
            list.hidden = true;
            input.setAttribute('aria-expanded', 'false');
            input.removeAttribute('aria-activedescendant');
            active = -1;
        }
        function setActive(next) {
            active = next;
            Array.from(list.children).forEach((li, n) => li.setAttribute('aria-selected', String(n === active)));
            if (active >= 0) {
                input.setAttribute('aria-activedescendant', id + '-opt-' + active);
                list.children[active].scrollIntoView({ block: 'nearest' });
            } else input.removeAttribute('aria-activedescendant');
        }
        function choose(item) {
            latest++;
            clearTimeout(timer);
            close();
            say('');
            input.value = '';
            options.onPick({ market, symbol: item.symbol, name: item.name || item.symbol, type: item.type || '' });
        }
        function show() {
            list.replaceChildren(...items.map((item, n) => {
                const li = el('li', { role: 'option', id: id + '-opt-' + n, 'aria-selected': 'false' },
                    el('span', { class: 'tr-picker-name', text: item.name }),
                    el('span', { class: 'tr-small', text: item.symbol }));
                li.addEventListener('pointerdown', e => e.preventDefault());   // 고르기 전에 닫히지 않게
                li.addEventListener('click', () => choose(item));
                return li;
            }));
            list.hidden = !items.length;
            input.setAttribute('aria-expanded', String(!!items.length));
            active = -1;
        }
        async function search(query) {
            const mine = ++latest;
            try {
                const found = await api.get('/symbols?market=' + market + '&q=' + encodeURIComponent(query));
                if (mine !== latest) return;
                listFailed = false;
                items = found;
                show();
                say(found.length ? '' : '찾는 종목이 없습니다. 이름이나 코드를 다시 확인해 주세요.');
            } catch (e) {
                if (mine !== latest) return;
                items = [];
                close();
                listFailed = e.status === 503;
                say(listFailed ? '종목 목록을 받지 못했습니다. 코드를 그대로 적고 엔터를 눌러 주세요.' : e.message);
            }
        }

        input.addEventListener('input', () => {
            clearTimeout(timer);
            latest++;
            const query = input.value.trim();
            if (!query) { items = []; close(); say(''); return; }
            timer = setTimeout(() => search(query), 250);
        });
        input.addEventListener('keydown', e => {
            if (e.isComposing) return;
            if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && items.length) {
                e.preventDefault();
                if (list.hidden) show();
                const step = e.key === 'ArrowDown' ? 1 : -1;
                setActive(active < 0 ? (step > 0 ? 0 : items.length - 1) : (active + step + items.length) % items.length);
            } else if (e.key === 'Enter') {
                e.preventDefault();      // 종목을 고르는 엔터는 계산을 시작하지 않습니다
                const code = input.value.trim().toUpperCase();
                if (!list.hidden && active >= 0) choose(items[active]);
                else if (listFailed && SYMBOL_RE[market].test(code)) choose({ symbol: code });
                else if (!list.hidden && items.length) choose(items.find(i => i.symbol === code) || items[0]);
                else if (listFailed) say('코드 모양이 맞지 않습니다. ' + (market === 'US' ? '영어 대문자 1~5자' : '숫자로 시작하는 6자리') + '로 적어 주세요.');
            } else if (e.key === 'Escape') {
                e.preventDefault();
                close();
            }
        });
        input.addEventListener('blur', close);
        document.addEventListener('pointerdown', e => { if (!host.contains(e.target)) close(); });

        return {
            setMarket(next) {
                market = next;
                latest++;
                clearTimeout(timer);
                items = [];
                listFailed = false;
                input.value = '';
                close();
                say('');
            },
            clear() { input.value = ''; close(); say(''); }
        };
    }

    // ---------------------------------------------------------------- 하위 메뉴
    const PAGES = [
        { id: 'home', label: '현황', href: '/vwap/' },
        { id: 'paper', label: '가상매매', href: '/vwap/paper' },
        { id: 'real', label: '실거래', href: '/vwap/real' },
        { id: 'lab', label: '백테스트', href: '/vwap/lab' },
        { id: 'help', label: '도움말', href: '/vwap/help' }
    ];

    function subnav(host, currentId) {
        host.replaceChildren(el('nav', { class: 'tr-subnav', 'aria-label': '주식 화면' },
            PAGES.map(page => el('a', { href: page.href, 'aria-current': page.id === currentId ? 'page' : null, text: page.label }))));
    }

    // ---------------------------------------------------------------- 숫자 입력
    function plain(text) {
        return String(text).replace(/[,\s]/g, '');
    }
    function format(input) {
        const text = plain(input.value);
        if (/^\d+(\.\d*)?$/.test(text)) {
            const [whole, part] = text.split('.');
            input.value = whole.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (part ? '.' + part : '');
        }
    }
    function moneyInput(input) {
        input.setAttribute('inputmode', 'decimal');
        input.addEventListener('blur', () => format(input));
        format(input);
        return input;
    }
    function readNumber(input) {
        const text = plain(input.value);
        if (!text) return null;
        const value = Number(text);
        return Number.isFinite(value) ? value : input.value.trim();
    }

    // ---------------------------------------------------------------- 말·숫자 (chart-theme.js 가 필요합니다)
    function josa(word, withFinal, without) {
        const text = String(word);
        const last = text.replace(/[^0-9A-Za-z가-힣]/g, '').slice(-1);
        const code = last.charCodeAt(0);
        let final = false;
        if (code >= 0xAC00 && code <= 0xD7A3) final = (code - 0xAC00) % 28 !== 0;
        else if (/[0-9]/.test(last)) final = '013678'.includes(last);
        else final = /[lmnr]/i.test(last);
        return text + (final ? withFinal : without);
    }
    const signedMoney = (v, currency) => {
        // 가격은 1달러 미만이면 4자리까지 보이지만, 손익은 센트까지만
        const text = window.ButlerChart.money(typeof v === 'number' && currency !== 'KRW' && Math.abs(v) < 1 ? Math.round(v * 100) / 100 : v, currency);
        return v > 0 && /[1-9]/.test(text) ? '+' + text : text;
    };
    const signClass = v => typeof v !== 'number' || Math.abs(v) < 0.005 ? '' : v > 0 ? 'tr-up' : 'tr-down';
    const signed = (v, text) => el('span', { class: signClass(v), text });

    // ---------------------------------------------------------------- 고르기 단추 묶음
    /** <div class="tr-seg" data-value="..."> 안의 button[data-v] 를 눌러 고릅니다 */
    function segment(host, onChange) {
        const buttons = Array.from(host.querySelectorAll('button[data-v]'));
        function set(value) {
            host.dataset.value = value;
            buttons.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.v === value)));
        }
        buttons.forEach(b => b.addEventListener('click', () => {
            if (b.disabled || host.dataset.value === b.dataset.v) return;
            set(b.dataset.v);
            onChange(b.dataset.v);
        }));
        set(host.dataset.value);
        return { set, get: () => host.dataset.value };
    }

    /** 화면이 다 바뀐 다음 틀에서 옮깁니다. 바로 옮기면 그사이 줄어든 높이만큼 어긋납니다 */
    function goTo(node) {
        const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        requestAnimationFrame(() => node.scrollIntoView({ block: 'start', behavior: reduce ? 'auto' : 'smooth' }));
    }

    window.ButlerTrade = {
        el, dated, api, showErrors, clearErrors, symbolPicker, subnav, moneyInput, readNumber, symbolRe: SYMBOL_RE,
        josa, signedMoney, signClass, signed, segment, goTo
    };
})();
