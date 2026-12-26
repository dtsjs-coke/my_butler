/* 매매 설정 고르기 부품. 기법 시험, 가상 계좌, 실거래 화면이 같이 씁니다. 전역은 ButlerConfig 하나입니다.
 * common.js 뒤에 불러옵니다. 모양은 trading.css 의 .tr-config-* 입니다.
 *
 * const editor = ButlerConfig.create(host, {catalog, config, onChange});
 *      catalog   GET /catalog 의 data. 입력칸은 모두 이것으로 만듭니다(기법이 늘어도 여기를 고치지 않습니다).
 *      config    서버가 준 설정 모양 그대로(새로 만들 때는 catalog.defaults[시장]). 넘긴 객체는 바꾸지 않습니다.
 *      onChange(config)   사람이 무엇을 바꿀 때마다 부릅니다. set·setMarket 때는 부르지 않습니다.
 *      config.real_limits 가 있으면(실거래) 맨 위에 총액·1회 최대 금액·내가 가진 종목 칸이 생깁니다.
 *      afterMoney   그 바로 아래에 끼워 넣을 조각(실거래의 종목 목록).
 * editor.value()          config 와 같은 모양. 화면에 없는 칸(id, name, symbols …)은 받은 그대로입니다.
 * editor.set(config)      다른 설정으로 다시 그립니다. 지금 목록에 없는 기법·값은 빼고, 빠진 값은 기본값으로 채웁니다.
 * editor.setMarket(m)     매매 값(봉, 기법, 거르개, 지키기, 한도, 비용)을 그 시장의 기본값으로 바꾸고 symbols 를 비웁니다.
 * editor.owns(path)       서버 오류의 path 가 이 부품의 칸인지('config.' 이 붙어도 됩니다).
 * editor.setErrors(fields)  서버의 fields[{path, message}] 가운데 이 부품의 것만 그 칸에 적고, 접혀 있으면 폅니다.
 *      나머지(symbols.2.symbol, cash …)는 화면이 먼저 ButlerTrade.showErrors 로 적고, 그다음에 이것을 부릅니다
 *      (showErrors 는 root 안의 앞 오류를 모두 지우기 때문입니다).
 * editor.enabled()        켠 기법의 catalog 항목들(먼저 볼 순서대로).
 * ButlerConfig.ro(word)   '로' 또는 '으로' 를 붙입니다.
 */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const { el } = Trade;

    const OWN = /^(bar|methods|filters|guards|limits|cost|real_limits)(\.|$)/;
    const TIMEFRAMES = [['intraday', '하루 안에 보는 기법'], ['daily', '일봉으로 보는 기법']];
    const KEEP = ['schema', 'id', 'kind', 'name', 'created_at', 'archived', 'rev', 'notify', 'real_limits'];
    let seq = 0;

    const clone = v => JSON.parse(JSON.stringify(v));
    const strip = path => String(path || '').replace(/^config\./, '');
    const number = v => typeof v === 'number' ? v.toLocaleString('en-US', { maximumFractionDigits: 6 }) : String(v === null || v === undefined ? '' : v);

    function ro(word) {
        const text = String(word);
        const last = text.replace(/[^0-9A-Za-z가-힣]/g, '').slice(-1);
        const code = last.charCodeAt(0);
        let long = false;
        if (code >= 0xAC00 && code <= 0xD7A3) long = (code - 0xAC00) % 28 !== 0 && (code - 0xAC00) % 28 !== 8;
        else if (/[0-9]/.test(last)) long = '036'.includes(last);
        else long = /[mn]/i.test(last);
        return text + (long ? '으로' : '로');
    }

    /** 브라우저에 남아 있던 옛 설정도 서버가 받을 수 있게, 지금 목록(catalog)에 있는 칸만 남기고 빠진 칸은 기본값으로 */
    function tidy(config, catalog) {
        const out = clone(config);
        const base = catalog.defaults[out.market];
        const known = (mine, standard) => Object.fromEntries(Object.entries(standard).map(([k, v]) => [k, mine && mine[k] !== undefined ? mine[k] : v]));
        for (const section of ['methods', 'filters', 'guards']) {
            const mine = out[section] || {};
            out[section] = Object.fromEntries(Object.entries(base[section]).map(([id, standard]) =>
                [id, { ...known(mine[id], standard), params: known((mine[id] || {}).params, standard.params) }]));
        }
        out.limits = known(out.limits, base.limits);
        out.cost = known(out.cost, base.cost);
        if (!catalog.bars.some(b => b.value === out.bar)) out.bar = base.bar;
        return out;
    }

    function create(host, options) {
        const catalog = options.catalog;
        const uid = 'tr-config-' + (++seq);
        const open = new Set();          // 값 칸을 펴 둔 것: 'methods.id'
        const openSections = new Set();
        let cfg = tidy(options.config, catalog);
        let sync = [];                   // 값이 바뀔 때마다 화면을 맞추는 함수들

        const market = () => cfg.market;
        const defaultOf = spec => spec.default[market()];
        const defaults = specs => Object.fromEntries(specs.map(s => [s.key, defaultOf(s)]));
        const isOn = (section, id) => !!(cfg[section][id] && cfg[section][id].on);
        const changed = () => { refresh(); if (options.onChange) options.onChange(value()); };
        const value = () => clone(cfg);

        const enabled = () => catalog.methods.filter(m => isOn('methods', m.id))
            .sort((a, b) => cfg.methods[a.id].priority - cfg.methods[b.id].priority);

        /** 설정에 없는 것(기본이 꺼짐인 새 기법 등)은 처음 손댈 때 만듭니다 */
        function entry(section, item) {
            if (!cfg[section][item.id]) {
                cfg[section][item.id] = { on: false, params: defaults(item.params) };
                if (section === 'methods') cfg[section][item.id].priority = catalog.methods.indexOf(item) + 1;
            }
            return cfg[section][item.id];
        }

        /** 켠 기법의 우선순위가 겹치면 비어 있는 작은 숫자로 옮깁니다 */
        function separate(first) {
            const used = new Set();
            const list = enabled().sort((a, b) => (first.includes(a.id) ? 0 : 1) - (first.includes(b.id) ? 0 : 1));
            for (const method of list) {
                const row = cfg.methods[method.id];
                let p = row.priority;
                if (!Number.isInteger(p) || p < 1 || p > 99 || used.has(p)) for (p = 1; used.has(p); p++);
                row.priority = p;
                used.add(p);
            }
        }

        function setOn(section, item, on) {
            const before = enabled().map(m => m.id);
            entry(section, item).on = on;
            if (!on) open.delete(section + '.' + item.id);
            if (section === 'methods' && on) separate(before);
        }

        // ---------------------------------------------------------------- 값 칸 하나
        function paramField(spec, path, get, put) {
            const id = uid + '-' + path.replace(/\./g, '-');
            const money = () => !spec.unit && spec.max >= 1e9;      // 단위 없이 아주 큰 값은 돈입니다
            const start = get();
            let control, show;
            if (spec.kind === 'bool') {
                control = el('button', { type: 'button', class: 'tr-switch-row', role: 'switch', id },
                    el('span', { class: 'tr-switch', 'aria-hidden': 'true' }), el('span', { text: spec.label }));
                control.addEventListener('click', () => { put(!get()); changed(); });
                show = v => control.setAttribute('aria-checked', String(!!v));
            } else if (spec.kind === 'choice') {
                control = el('select', { class: 'tr-select', id }, spec.choices[market()].map(c => el('option', { value: c.value, text: c.label })));
                control.addEventListener('change', () => { put(control.value); changed(); });
                show = v => { control.value = v; };
            } else {
                control = el('input', { class: 'tr-input', type: 'text', inputmode: spec.kind === 'int' ? 'numeric' : 'decimal', id, autocomplete: 'off' });
                control.addEventListener('input', () => { put(Trade.readNumber(control)); changed(); });
                show = v => { control.value = spec.max >= 10000 ? number(v) : String(v === null || v === undefined ? '' : v); };
            }
            show(start);
            if (spec.max >= 10000 && control.tagName === 'INPUT') {
                control.addEventListener('blur', () => { if (typeof get() === 'number') show(get()); });
            }
            const range = spec.kind === 'int' || spec.kind === 'float'
                ? (spec.max >= 1e12 ? `${number(spec.min)} 이상` : `${number(spec.min)}~${number(spec.max)}${spec.unit}`) : '';
            const shown = v => spec.kind === 'bool' ? (v ? '켜짐' : '꺼짐')
                : spec.kind === 'choice' ? (spec.choices[market()].find(c => c.value === v) || { label: v }).label : number(v);
            const reset = el('button', { type: 'button', class: 'tr-btn tr-config-reset', text: `기본값 ${ro(shown(defaultOf(spec)))}` });
            reset.addEventListener('click', () => { put(defaultOf(spec)); show(defaultOf(spec)); changed(); control.focus(); });
            const warn = el('p', { class: 'tr-config-warn', role: 'alert', hidden: true });      // clearErrors 가 지우지 않는 이름
            const unit = spec.unit || (money() ? (market() === 'KR' ? '원' : '달러') : '');
            sync.push(() => {
                const v = get();
                if (spec.kind === 'bool') show(v);
                reset.hidden = v === defaultOf(spec);
                let problem = '';
                if (range) {
                    if (typeof v !== 'number') problem = `${range} 사이의 숫자를 적어 주세요.`;
                    else if (spec.kind === 'int' && !Number.isInteger(v)) problem = '소수점 없는 숫자를 적어 주세요.';
                    else if (v < spec.min || v > spec.max) problem = spec.max >= 1e12 ? `${range}의 숫자를 적어 주세요.` : `${range} 사이여야 합니다.`;
                }
                warn.textContent = problem;
                warn.hidden = !problem;
            });
            return el('div', { class: 'tr-config-param', 'data-path': path },
                spec.kind === 'bool' ? control : el('label', { class: 'tr-config-label', for: id, text: spec.label }),
                spec.kind === 'bool' ? null : el('div', { class: 'tr-config-input' }, control, unit ? el('span', { text: unit }) : null),
                spec.help ? el('p', { class: 'tr-small', text: spec.help }) : null,
                range || spec.kind !== 'bool' ? el('div', { class: 'tr-config-range' }, el('span', { class: 'tr-small', text: range ? '범위 ' + range : '' }), reset) : reset,
                warn);
        }

        // ---------------------------------------------------------------- 켜고 끄는 줄 (기법·거르개·지키기)
        function switchRow(section, item) {
            const key = section + '.' + item.id;
            const summaryId = uid + '-' + section + '-' + item.id;
            const flags = [item.holds_overnight ? '밤을 넘깁니다' : '', item.once_per_day ? '하루 한 번만 삽니다' : ''].filter(Boolean);
            const toggle = el('button', {
                type: 'button', class: 'tr-switch-row', role: 'switch', 'aria-label': item.name, 'aria-describedby': summaryId
            },
                el('span', { class: 'tr-switch', 'aria-hidden': 'true' }),
                el('span', { class: 'tr-config-text', id: summaryId },
                    el('b', { text: item.name }),
                    el('span', { class: 'tr-small', text: item.summary }),
                    flags.length ? el('span', { class: 'tr-config-flags', text: flags.join(', ') }) : null));
            toggle.addEventListener('click', () => { setOn(section, item, !isOn(section, item.id)); changed(); });

            const edit = item.params.length ? el('button', { type: 'button', class: 'tr-btn', text: '값 바꾸기' }) : null;
            const why = section === 'methods'
                ? el('a', { class: 'tr-btn tr-config-link', href: '/principles#m-' + encodeURIComponent(item.id), target: '_blank', rel: 'noopener', text: '원리 보기' }) : null;
            const actions = el('div', { class: 'tr-config-actions' }, edit, why);
            const params = el('div', { class: 'tr-config-params', dataset: { key } });
            if (edit) edit.addEventListener('click', () => {
                if (open.has(key)) open.delete(key); else open.add(key);
                refresh();
            });
            const get = spec => () => {
                const row = cfg[section][item.id];
                return row && row.params && spec.key in row.params ? row.params[spec.key] : defaultOf(spec);
            };
            params.append(...item.params.map(spec => paramField(spec, `${section}.${item.id}.params.${spec.key}`,
                get(spec), v => { entry(section, item).params[spec.key] = v; })));
            sync.push(() => {
                const on = isOn(section, item.id);
                const shown = open.has(key);
                toggle.setAttribute('aria-checked', String(on));
                actions.hidden = !(on && (edit || why)) && !shown;
                params.hidden = !shown;
                if (edit) {
                    edit.setAttribute('aria-expanded', String(shown));
                    edit.textContent = shown ? '값 접기' : '값 바꾸기';
                }
            });
            return el('div', { class: 'tr-config-row', 'data-path': `${key} ${key}.on ${key}.priority` }, toggle, actions, params);
        }

        // ---------------------------------------------------------------- 묶음
        function presets() {
            const status = el('p', { class: 'tr-config-status', role: 'status' });
            const buttons = catalog.presets.map(preset => {
                const button = el('button', { type: 'button', class: 'tr-config-preset' },
                    el('b', { text: preset.name }), el('span', { class: 'tr-small', text: preset.text }));
                button.addEventListener('click', () => {
                    catalog.methods.forEach(m => {
                        if (preset.methods.includes(m.id)) setOn('methods', m, true);
                        else if (cfg.methods[m.id]) setOn('methods', m, false);
                    });
                    changed();
                });
                return button;
            });
            sync.push(() => {
                const on = enabled();
                catalog.presets.forEach((preset, n) => {
                    buttons[n].setAttribute('aria-pressed', String(preset.methods.length === on.length && on.every(m => preset.methods.includes(m.id))));
                });
                const text = on.length ? `켠 기법 ${on.length}개: ${on.map(m => m.name).join(', ')}` : '켠 기법이 없습니다.';
                if (status.textContent !== text) status.textContent = text;
            });
            return el('div', {}, el('h4', { class: 'tr-config-head', text: '묶음으로 켜기' }), el('div', { class: 'tr-config-presets' }, buttons), status);
        }

        // ---------------------------------------------------------------- 먼저 볼 순서
        function order() {
            const list = el('ol', { class: 'tr-config-order' });
            const box = el('div', {}, el('h4', { class: 'tr-config-head', text: '먼저 볼 순서' }),
                el('p', { class: 'tr-small', text: '같은 종목을 두 기법이 사려고 하면 위에 있는 기법이 삽니다.' }), list);
            let drawn = '';
            function move(from, step) {
                const items = enabled();
                const numbers = items.map(m => cfg.methods[m.id].priority);
                const [moved] = items.splice(from, 1);
                items.splice(from + step, 0, moved);
                items.forEach((m, n) => { cfg.methods[m.id].priority = numbers[n]; });
                changed();
                const buttons = list.children[from + step].querySelectorAll('button');
                const next = buttons[step < 0 ? 0 : 1];
                (next.disabled ? buttons[step < 0 ? 1 : 0] : next).focus();
            }
            sync.push(() => {
                const items = enabled();
                box.hidden = items.length < 2;
                const key = items.map(m => m.id).join();
                if (key === drawn) return;
                drawn = key;
                list.replaceChildren(...items.map((m, n) => el('li', {},
                    el('span', { text: `${n + 1}. ${m.name}` }),
                    el('button', { type: 'button', class: 'tr-btn', text: '위로', 'aria-label': m.name + ' 위로', disabled: n === 0, onClick: () => move(n, -1) }),
                    el('button', { type: 'button', class: 'tr-btn', text: '아래로', 'aria-label': m.name + ' 아래로', disabled: n === items.length - 1, onClick: () => move(n, 1) }))));
            });
            return box;
        }

        // ---------------------------------------------------------------- 접어 두는 것
        function section(key, title, status, ...children) {
            const state = el('span', { class: 'tr-config-state' });
            const node = el('details', { class: 'tr-details tr-config-section' },
                el('summary', {}, el('span', { text: title }), state), ...children.flat());
            node.open = openSections.has(key);
            node.addEventListener('toggle', () => { if (node.open) openSections.add(key); else openSections.delete(key); });
            sync.push(() => { state.textContent = status(); });
            return node;
        }

        const onCount = (name, list) => () => `${list.filter(i => isOn(name, i.id)).length}개 켜짐`;

        function numberSection(name, specs) {
            return specs.map(spec => paramField(spec, `${name}.${spec.key}`, () => cfg[name][spec.key], v => { cfg[name][spec.key] = v; }));
        }
        const differs = (name, specs) => specs.filter(s => cfg[name][s.key] !== defaultOf(s)).length;

        function limitStatus() {
            const { position_pct: each, max_positions: most } = cfg.limits;
            if (each !== undefined && most !== undefined) return `한 종목 ${number(each)}%, 동시에 ${number(most)}개`;
            const count = differs('limits', catalog.limits);
            return count ? `바꾼 값 ${count}개` : '기본값';
        }

        function bars() {
            const buttons = catalog.bars.map(b => {
                const button = el('button', { type: 'button', text: b.label });
                button.addEventListener('click', () => { cfg.bar = b.value; changed(); });
                return button;
            });
            sync.push(() => catalog.bars.forEach((b, n) => buttons[n].setAttribute('aria-pressed', String(cfg.bar === b.value))));
            return el('div', { 'data-path': 'bar' },
                el('div', { class: 'tr-seg', role: 'group', 'aria-label': '판단 봉' }, buttons),
                el('p', { class: 'tr-small', text: '하루 안에 보는 기법이 이 길이의 봉으로 판단합니다.' }));
        }

        // ---------------------------------------------------------------- 실거래의 돈 (real_limits 가 있는 설정에만)
        /** 비어 있는 금액(0, null)은 빈칸으로 둡니다. 채워 주지 않습니다 */
        function moneyField(key, label, help) {
            const path = 'real_limits.' + key;
            const id = uid + '-' + path.replace(/\./g, '-');
            const input = el('input', { class: 'tr-input', type: 'text', inputmode: 'decimal', id, autocomplete: 'off' });
            const show = v => { input.value = v ? number(v) : ''; };
            show(cfg.real_limits[key]);
            input.addEventListener('input', () => { cfg.real_limits[key] = Trade.readNumber(input); changed(); });
            input.addEventListener('blur', () => { const v = cfg.real_limits[key]; if (typeof v === 'number') show(v); });
            return el('div', { class: 'tr-config-param', 'data-path': path },
                el('label', { class: 'tr-config-label', for: id, text: label }),
                el('div', { class: 'tr-config-input' }, input, el('span', { text: market() === 'KR' ? '원' : '달러' })),
                el('p', { class: 'tr-small', text: help }));
        }

        function realMoney() {
            const shared = el('button', { type: 'button', class: 'tr-switch-row', role: 'switch' },
                el('span', { class: 'tr-switch', 'aria-hidden': 'true' }),
                el('span', { class: 'tr-config-text' }, el('b', { text: '내가 가진 종목도 봇이 사기' }),
                    el('span', { class: 'tr-small', text: '끄면 내가 이미 가진 종목은 봇이 사지 않습니다. 켜도 팔 때는 봇이 산 만큼만 팝니다.' })));
            shared.addEventListener('click', () => { cfg.real_limits.allow_shared_symbols = !cfg.real_limits.allow_shared_symbols; changed(); });
            sync.push(() => shared.setAttribute('aria-checked', String(!!cfg.real_limits.allow_shared_symbols)));
            return el('div', {}, el('h4', { class: 'tr-config-head', text: '봇에게 맡길 돈' }),
                moneyField('budget_total', '총액', '봇은 이 돈 안에서만 삽니다.'),
                moneyField('max_order_amount', '1회 최대 금액', '한 번에 사는 주문은 이 금액을 넘지 않습니다.'),
                el('div', { 'data-path': 'real_limits.allow_shared_symbols' }, shared));
        }

        // ---------------------------------------------------------------- 그리기
        function build() {
            sync = [];
            const groups = TIMEFRAMES.map(([timeframe, title]) => {
                const list = catalog.methods.filter(m => m.timeframe === timeframe);
                return list.length ? el('div', {}, el('h4', { class: 'tr-config-head', text: title }), list.map(m => switchRow('methods', m))) : null;
            });
            host.replaceChildren(el('div', { class: 'tr-config' },
                cfg.real_limits ? realMoney() : null, options.afterMoney || null, presets(), groups, order(),
                el('div', {},
                    section('filters', '사지 않을 이유(거르개)', onCount('filters', catalog.filters), catalog.filters.map(f => switchRow('filters', f))),
                    section('guards', '파는 이유', onCount('guards', catalog.guards), catalog.guards.map(g => switchRow('guards', g))),
                    section('limits', '한도', limitStatus, numberSection('limits', catalog.limits)),
                    section('cost', '비용', () => { const n = differs('cost', catalog.cost); return n ? `바꾼 값 ${n}개` : '기본값'; },
                        numberSection('cost', catalog.cost), el('p', { class: 'tr-small', text: catalog.fee_note })),
                    section('bar', '판단 봉', () => (catalog.bars.find(b => b.value === cfg.bar) || { label: cfg.bar }).label, bars()))));
            refresh();
        }

        function refresh() {
            sync.forEach(fn => fn());
        }

        build();

        return {
            value,
            enabled,
            set(next) {
                cfg = tidy(next, catalog);
                open.clear();
                build();
            },
            setMarket(next) {
                const fresh = clone(catalog.defaults[next]);
                KEEP.forEach(key => { if (key in cfg) fresh[key] = cfg[key]; });
                fresh.symbols = [];
                cfg = fresh;
                open.clear();
                build();
            },
            owns: path => OWN.test(strip(path)),
            setErrors(fields) {
                const rows = (fields || []).filter(f => OWN.test(strip(f.path))).map(f => ({ path: strip(f.path), message: f.message }));
                if (!rows.length) { Trade.clearErrors(host); return; }
                for (const row of rows) {
                    // 값 칸의 오류면 그 값 칸들을 먼저 펴야 적을 수 있습니다
                    const parts = row.path.split('.');
                    if (parts.length > 3 && parts[2] === 'params') open.add(parts[0] + '.' + parts[1]);
                }
                refresh();
                Trade.showErrors(host, { fields: rows });
                // 서버가 이유를 적은 칸은 같은 말을 두 번 보이지 않게 합니다
                host.querySelectorAll('.tr-config-param .tr-field-error').forEach(n => {
                    const warn = n.parentElement.querySelector('.tr-config-warn');      // 돈 칸에는 없습니다
                    if (warn) warn.hidden = true;
                });
            }
        };
    }

    window.ButlerConfig = { create, ro };
})();
