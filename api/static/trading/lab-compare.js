/* 저장한 결과 겹쳐 보기. lab.js 뒤에 불러옵니다. ButlerLab.overlay 를 더합니다. */
(function () {
    'use strict';
    const Trade = window.ButlerTrade;
    const Chart = window.ButlerChart;
    const Charts = window.ButlerCharts;
    const Lab = window.ButlerLab;
    const { el, api } = Trade;

    const MAX = 3;
    const COLORS = ['line1', 'line2', 'line3'];
    const ZONES = { US: 'America/New_York', KR: 'Asia/Seoul' };
    const number = v => typeof v === 'number' ? v.toFixed(1) : '–';

    /** 저장한 결과 하나 → {points:[{time, value}], ret, hold, drop, holdName, start, end} */
    function extract(record) {
        const out = record.output;
        const input = record.input;
        const base = { start: input.start, end: input.end };
        let rows, ret, hold, drop;
        if (record.kind === 'dca') {
            rows = out.curve.map(p => [p.d, p.value / p.invested * 100]);
            [ret, hold, drop] = [out.return_pct, out.lump_sum.return_pct, out.max_drawdown_pct];
        } else if (record.kind === 'method') {
            const zone = new Intl.DateTimeFormat('en-CA', { timeZone: ZONES[out.data.market], year: 'numeric', month: '2-digit', day: '2-digit' });
            rows = out.curve.map(p => [zone.format(new Date(p.t * 1000)), p.equity / out.curve[0].equity * 100]);
            [ret, hold, drop] = [out.summary.return_pct, out.summary.hold_return_pct, out.summary.max_drawdown_pct];
        } else {
            rows = out.curve.map(p => [p.d, p.value / out.curve[0].value * 100]);
            [ret, hold, drop] = [out.return_pct, out.hold_return_pct, out.max_drawdown_pct];
        }
        const points = rows.filter(([, v]) => Number.isFinite(v)).map(([time, value]) => ({ time, value }));
        if (!points.length) throw new Error('empty curve');
        return { ...base, points, ret, hold, drop, holdName: record.kind === 'dca' ? '한꺼번에' : '그냥 보유' };
    }

    /** host 에 겹쳐 그립니다. 돌려주는 함수는 차트를 치웁니다 */
    function draw(host, records, kinds) {
        const rows = [];
        const skipped = [];
        records.forEach(record => {
            try { rows.push({ record, ...extract(record) }); }
            catch (e) { skipped.push(record.name); }
        });
        const notes = [];
        if (skipped.length) notes.push(`${skipped.join(', ')}: 저장한 모양이 달라 겹쳐 볼 수 없습니다.`);
        if (new Set(rows.map(r => r.start + r.end)).size > 1) notes.push('기간이 서로 달라 그대로 견주기 어렵습니다.');
        const chartHost = el('div');
        const percent = v => Lab.signed(v, Chart.pct(v));
        const table = Lab.compareTable(rows.map((r, n) => `${n + 1}. ${r.record.name}`), [
            ['종류', ...rows.map(r => kinds[r.record.kind] || r.record.kind)],
            ['기간', ...rows.map(r => el('span', {}, el('span', { class: 'tr-nowrap', text: r.start }), ' ~ ', el('span', { class: 'tr-nowrap', text: r.end })))],
            ['수익률', ...rows.map(r => percent(r.ret))],
            ['그냥 보유·한꺼번에 수익률', ...rows.map(r => el('span', {}, percent(r.hold), el('br'), el('span', { class: 'tr-small', text: r.holdName })))],
            ['가장 많이 떨어졌을 때', ...rows.map(r => percent(r.drop))]
        ]);
        table.classList.add('lab-overlay');
        host.replaceChildren(el('h3', { class: 'lab-saved-title', text: '겹쳐 보기' }),
            ...notes.map(text => el('p', { class: 'tr-banner', text })),
            el('p', { class: 'tr-small', text: '시작을 100으로 맞췄습니다. 정기 매수는 넣은 돈을 100으로 봅니다.' }),
            chartHost, ...(rows.length ? [table] : []));
        if (!rows.length) return () => {};
        const chart = Charts.lineChart(chartHost, {
            format: number,
            series: rows.map((r, n) => ({ name: `${n + 1}. ${r.record.name}`, tag: `${n + 1}번`, colorKey: COLORS[n], data: r.points }))
        });
        return () => chart.destroy();
    }

    /** 목록 줄의 고르기 칸과 [겹쳐 보기]. {pick(item), bar, output, destroy()} */
    Lab.overlay = function (kinds) {
        const chosen = [];
        let cleanup = null;
        let seq = 0;
        const output = el('div', { class: 'lab-overlay-output' });
        const count = el('p', { class: 'tr-small', role: 'status' });
        const button = el('button', { class: 'tr-btn tr-primary', type: 'button', text: '겹쳐 보기', disabled: true });
        const bar = el('div', { class: 'lab-overlay-bar' }, count, button);
        const say = text => { count.textContent = text || `${chosen.length}개 골랐습니다. 2개나 ${MAX}개를 고르면 겹쳐 봅니다.`; };
        say();

        function clear() {
            if (cleanup) cleanup();
            cleanup = null;
            output.replaceChildren();
        }

        button.addEventListener('click', async () => {
            const mine = ++seq;
            button.disabled = true;
            say('불러오는 중입니다.');
            try {
                const records = await Promise.all(chosen.map(id => api.get('/lab/results/' + encodeURIComponent(id))));
                if (mine !== seq) return;
                clear();
                cleanup = draw(output, records, kinds);
                say();
                Lab.goTo(output);
            } catch (e) {
                if (mine === seq) say(e.message);
            } finally {
                if (mine === seq) button.disabled = chosen.length < 2;
            }
        });

        return {
            bar,
            output,
            pick(item) {
                if (item.kind === 'grid') return null;
                const box = el('input', { type: 'checkbox', 'aria-label': item.name + ' 고르기' });
                box.addEventListener('change', () => {
                    if (box.checked && chosen.length >= MAX) {
                        box.checked = false;
                        say(`${MAX}개까지 고를 수 있습니다.`);
                        return;
                    }
                    if (box.checked) chosen.push(item.id);
                    else chosen.splice(chosen.indexOf(item.id), 1);
                    seq++;
                    clear();
                    say();
                    button.disabled = chosen.length < 2;
                });
                return el('label', { class: 'lab-pick' }, box);
            },
            destroy() { seq++; clear(); }
        };
    };
})();
