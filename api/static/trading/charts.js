/* 주식 화면 공용 차트. 전역은 ButlerCharts 하나입니다.
 * lightweight-charts, chart-theme.js, common.js 뒤에 불러옵니다. 모양은 trading.css 의 .tr-chart-* 입니다.
 *
 * ButlerCharts.lineChart(host, {series:[{name, colorKey, data:[{time:'YYYY-MM-DD', value}], dash}], currency, height})
 *      colorKey 는 ButlerChart.colors() 의 이름(line1, line2, line3, hold, muted …). → {destroy()}
 *      format(값) 을 주면 돈 대신 그 글로 적습니다. series 의 tag 는 끝 이름표에 쓰는 짧은 이름입니다.
 *      time 이 숫자(1970년부터의 초)면 점을 하루로 합치지 않습니다. 이때 timeZone 을 주면 그 지역의 시각으로 적습니다.
 *      update([data, …])  series 순서대로 값만 바꿉니다(펼친 표는 그대로).
 *
 * ButlerCharts.priceChart(host, {bars:[[날짜,시가,고가,저가,종가,거래량]], currency, height, onPick, timeZone})  →
 *      날짜 대신 초(숫자)를 주면 하루 안의 봉으로 그립니다. setTrades 의 date 도 같은 초입니다.
 *      onPick(날짜, 눌린 표시의 날짜 또는 null)   눌렀을 때만 부릅니다
 *      setBars(bars, currency) / setPick(날짜, 이름표) (날짜가 null 이면 지움) / bar(날짜)
 *      setTrades([{date, side:'BUY'|'SELL', code, word}]) 사고판 곳(이른 날부터. word 를 주면 표시 글자로 씀) / setPlans([{date, side}]) 아직 계산하지 않은 살 날·팔 날
 *      focusDate(날짜, 봉 수) 그날 둘레로 확대(봉 수가 없으면 60) / destroy()
 *      처음에는 전체 기간이 보입니다. 단추나 두 손가락으로 확대하고, 옆으로 밉니다.
 */
(function () {
    'use strict';
    const LW = window.LightweightCharts;
    const Chart = window.ButlerChart;
    const { el } = window.ButlerTrade;
    const MARK_TEXT_GAP = 46;    // 같은 쪽 표시의 글자끼리 이만큼(px) 떨어져야 글자를 적습니다
    const MARK_ROOM = 26;        // 같은 쪽 옆 표시가 이보다(px) 가까우면 화살표와 겹치므로 글자를 적지 않습니다
    const MIN_SPAN = 12;         // 가장 크게 확대했을 때 보이는 봉 수

    const pad = n => String(n).padStart(2, '0');
    const zones = {};
    /** 차트는 초를 UTC 로 적으므로, 그 지역의 시각이 보이도록 차이만큼 밉니다 */
    function shifter(timeZone) {
        if (!timeZone) return t => t;
        const format = zones[timeZone] = zones[timeZone] || new Intl.DateTimeFormat('en-US', {
            timeZone, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit'
        });
        return t => {
            if (typeof t !== 'number') return t;
            const p = Object.fromEntries(format.formatToParts(new Date(t * 1000)).map(x => [x.type, x.value]));
            return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute) / 1000 + t % 60;
        };
    }
    const iso = t => typeof t === 'number' ? new Date(t * 1000).toISOString() : String(t);
    /** 화면에 적는 때: 날짜는 그대로, 초는 '12-23 23:30' */
    const label = t => typeof t === 'number' ? iso(t).slice(5, 10) + ' ' + iso(t).slice(11, 16) : (t || '');
    const byTime = (a, b) => a < b ? -1 : a > b ? 1 : 0;

    function timeText(time) {
        if (typeof time === 'string' || typeof time === 'number') return time;
        if (time && typeof time === 'object') {
            return time.year + '-' + String(time.month).padStart(2, '0') + '-' + String(time.day).padStart(2, '0');
        }
        return null;
    }
    const localization = currency => ({
        priceFormatter: v => Chart.money(v, currency),
        timeFormatter: t => label(timeText(t))
    });
    /** 세로축의 큰 원화는 짧게(6,000만, 1.2억). 줄여서 같은 글자가 되면 그대로 적습니다 */
    function axisMoney(values, currency) {
        const full = values.map(v => Chart.money(v, currency));
        const top = Math.max(0, ...values.map(Math.abs));
        if (currency !== 'KRW' || top < 1e6) return full;
        const [unit, name] = top >= 1e8 ? [1e8, '억'] : [1e4, '만'];
        const short = values.map(v => v === 0 ? '0' : Chart.number(v / unit, 2) + name);
        return new Set(short).size === new Set(full).size ? short : full;
    }

    // ---------------------------------------------------------------- 선 차트
    function lineChart(host, options) {
        const currency = options.currency;
        const text = v => options.format ? options.format(v) : Chart.money(v, currency);
        const shift = shifter(options.timeZone);
        function prepare(s, source) {
            const byDay = new Map();
            source.forEach(p => { if (typeof p.value === 'number') byDay.set(shift(p.time), p.value); });
            const data = Array.from(byDay, ([time, value]) => ({ time, value })).sort((a, b) => byTime(a.time, b.time));
            return { ...s, data, byDay };
        }
        const list = options.series.map(s => prepare(s, s.data));
        let removed = false;            // 치운 뒤에 예약해 둔 그리기가 돌 수 있습니다
        const allDays = () => Array.from(new Set(list.flatMap(s => s.data.map(p => p.time)))).sort(byTime);
        let days = allDays();
        const timed = () => typeof days[0] === 'number';
        /** 그날의 값. 기록이 없는 날은 그 선의 기간 안이면 바로 앞 값입니다 */
        function valueAt(s, day) {
            if (s.byDay.has(day)) return s.byDay.get(day);
            if (!s.data.length || day < s.data[0].time || day > s.data[s.data.length - 1].time) return undefined;
            let found;
            for (const p of s.data) { if (p.time > day) break; found = p.value; }
            return found;
        }

        const legend = el('div', { class: 'tr-legend' });
        const readout = el('p', { class: 'tr-readout' });
        const canvas = el('div', { class: 'tr-chart-host' });
        const labels = el('div', { class: 'tr-chart-labels', 'aria-hidden': 'true' });
        const box = el('div', { class: 'tr-chart-box', role: 'img' }, canvas, labels);
        box.style.height = (options.height || 260) + 'px';

        const values = list.map(() => el('b', { class: 'tr-num' }));
        const swatches = list.map(s => el('i', { class: s.dash ? 'is-dash' : '' }));
        legend.append(...list.map((s, n) => el('span', {}, swatches[n], s.name + ' ', values[n])));

        const table = el('table', { class: 'tr-table tr-table-num' },
            el('thead', {}, el('tr', {}, el('th', { scope: 'col', text: '달' }), list.map(s => el('th', { scope: 'col', text: s.name })))));
        const details = el('details', { class: 'tr-details' },
            el('summary', { text: '표로 보기' }),
            el('p', { class: 'tr-small', text: '달마다 마지막 기록의 값입니다.' }),
            el('div', { class: 'tr-scroll' }, table));
        function fillTable() {
            const months = new Map();
            days.forEach(day => months.set(iso(day).slice(0, 7), day));
            const body = el('tbody');
            Array.from(months).reverse().forEach(([month, day]) => {
                body.append(el('tr', {}, el('th', { scope: 'row', text: month }),
                    list.map(s => el('td', { text: text(valueAt(s, day)) }))));
            });
            Array.from(table.tBodies).forEach(old => old.remove());
            table.append(body);
        }
        details.addEventListener('toggle', () => { if (details.open && !table.tBodies.length) fillTable(); });
        host.replaceChildren(legend, readout, box, details);

        // 점이 많아도(최대 1,000개) 좁은 화면에 모두 들어가게 봉 간격의 하한을 낮춥니다
        const lineOptions = () => Chart.options({
            autoSize: true,
            localization: options.format
                ? { priceFormatter: text, timeFormatter: t => label(timeText(t)) }
                : { ...localization(currency), tickmarksPriceFormatter: values => axisMoney(values, currency) },
            timeScale: { borderColor: Chart.colors().border, minBarSpacing: 0.01, timeVisible: timed(), secondsVisible: false }
        });
        const chart = LW.createChart(canvas, lineOptions());
        const lines = list.map(s => {
            const line = chart.addSeries(LW.LineSeries, {
                lineWidth: 2, lineStyle: s.dash ? LW.LineStyle.Dashed : LW.LineStyle.Solid,
                priceLineVisible: false, lastValueVisible: false
            });
            line.setData(s.data);
            return line;
        });

        function show(day) {
            const at = day || days[days.length - 1];
            list.forEach((s, n) => {
                const last = s.data[s.data.length - 1];
                values[n].textContent = text(day ? valueAt(s, day) : last && last.value);
            });
            readout.textContent = (day ? label(day) : (timed() ? '마지막 기록 ' : '마지막 날 ') + label(at)) + ' 기준';
            box.setAttribute('aria-label', list.map((s, n) => s.name + ' ' + values[n].textContent).join(', '));
        }
        function paint() {
            const colors = Chart.colors();
            chart.applyOptions(lineOptions());
            list.forEach((s, n) => {
                const color = colors[s.colorKey] || colors.fg;
                lines[n].applyOptions({ color });
                swatches[n].style.borderTopColor = color;
            });
            placeLabels();
        }
        // 끝 이름표: 선의 마지막 값 높이에 두고, 겹치면 위아래로 벌립니다
        function placeLabels() {
            if (removed) return;
            const colors = Chart.colors();
            const height = canvas.clientHeight - chart.timeScale().height();
            const rows = [];
            list.forEach((s, n) => {
                const last = s.data[s.data.length - 1];
                const y = last ? lines[n].priceToCoordinate(last.value) : null;
                if (y !== null) rows.push({ name: s.tag || s.name, y, color: colors[s.colorKey] || colors.fg });
            });
            rows.sort((a, b) => a.y - b.y);
            const gap = 18;
            rows.forEach((row, n) => { row.top = Math.max(row.y - gap / 2, n ? rows[n - 1].top + gap : 0); });
            for (let n = rows.length - 1, limit = height - gap; n >= 0; n--, limit -= gap) {
                rows[n].top = Math.max(0, Math.min(rows[n].top, limit));
            }
            const right = chart.priceScale('right').width() + 2;
            labels.replaceChildren(...rows.map(row => {
                const label = el('span', { text: row.name });
                label.style.top = row.top + 'px';
                label.style.right = right + 'px';
                label.style.borderColor = row.color;
                return label;
            }));
        }
        function labelWidth() {
            const probes = list.map(s => el('span', { text: s.tag || s.name }));
            labels.append(...probes);
            const widest = Math.max(...probes.map(p => p.offsetWidth));
            probes.forEach(p => p.remove());
            return widest;
        }
        function fit() {
            if (removed || !canvas.clientWidth || days.length < 2) return;
            const width = chart.timeScale().width();
            if (width <= 0) return;
            // 선 끝과 이름표가 겹치지 않게, 가장 긴 이름표만큼 오른쪽을 비웁니다
            const room = Math.min(labelWidth() + 8, width * 0.35);
            chart.timeScale().setVisibleLogicalRange({ from: 0, to: (days.length - 1) * width / (width - room) });
            requestAnimationFrame(placeLabels);
        }
        chart.subscribeCrosshairMove(p => show(p && p.point ? timeText(p.time) : null));
        const resize = new ResizeObserver(() => requestAnimationFrame(fit));
        resize.observe(canvas);
        const stopTheme = Chart.onThemeChange(paint);
        paint();
        show(null);

        return {
            update(series) {
                series.forEach((source, n) => { list[n] = prepare(list[n], source); lines[n].setData(list[n].data); });
                days = allDays();
                chart.applyOptions(lineOptions());
                if (table.tBodies.length) fillTable();
                show(null);
                requestAnimationFrame(fit);
            },
            destroy() {
                removed = true;
                resize.disconnect();
                stopTheme();
                chart.remove();
                host.replaceChildren();
            }
        };
    }

    // ---------------------------------------------------------------- 가격 차트
    function priceChart(host, options) {
        let currency = options.currency;
        let bars = [];
        let index = new Map();
        let pick = null;
        let trades = [];
        let plans = [];
        let focused = false;
        let painting = 0;
        let removed = false;
        const shift = shifter(options.timeZone);
        const timed = () => !!bars.length && typeof bars[0][0] === 'number';

        const readout = el('p', { class: 'tr-readout' });
        const canvas = el('div', { class: 'tr-chart-host' });
        const line = el('div', { class: 'tr-chart-pick', hidden: true });
        const overlay = el('div', { class: 'tr-chart-labels', 'aria-hidden': 'true' }, line);
        const box = el('div', { class: 'tr-chart-box is-price', role: 'img', 'aria-label': options.label || '일봉 가격 차트' }, canvas, overlay);
        if (options.height) box.style.height = options.height + 'px';
        const closer = el('button', { class: 'tr-btn', type: 'button', text: '확대', 'aria-label': '차트 확대', onClick: () => zoom(1 / 3) });
        const wider = el('button', { class: 'tr-btn', type: 'button', text: '축소', 'aria-label': '차트 축소', onClick: () => zoom(3) });
        const whole = el('button', { class: 'tr-btn', type: 'button', text: '전체 보기', onClick: () => home() });
        host.replaceChildren(readout, box, el('div', { class: 'tr-chart-tools' }, closer, wider, whole));

        const chartOptions = () => Chart.options({
            autoSize: true,
            localization: localization(currency),
            // 옆으로 밀기만 합니다. 위아래로 밀면 쪽이 움직입니다
            handleScroll: { pressedMouseMove: true, horzTouchDrag: true, vertTouchDrag: false, mouseWheel: false },
            handleScale: { pinch: true, mouseWheel: false, axisPressedMouseMove: false, axisDoubleClickReset: false },
            // 10년치도 좁은 화면에 모두 들어가게 하한을 낮춥니다
            timeScale: { borderColor: Chart.colors().border, fixLeftEdge: true, fixRightEdge: true, minBarSpacing: 0.02,
                timeVisible: timed(), secondsVisible: false }
        });
        const chart = LW.createChart(canvas, chartOptions());
        const candles = chart.addSeries(LW.CandlestickSeries, Chart.candleOptions());
        // 아래쪽 표시 글자가 출처 표시에 가리지 않게 자리를 비웁니다
        candles.priceScale().applyOptions({ scaleMargins: { top: 0.14, bottom: 0.2 } });
        const marks = LW.createSeriesMarkers(candles, []);

        function describe(day) {
            const at = day && index.has(day) ? day : bars.length ? bars[bars.length - 1][0] : null;
            if (!at) { readout.textContent = ''; return; }
            const [date, open, high, low, close] = bars[index.get(at)];
            const money = v => Chart.money(v, currency);
            readout.textContent = `${label(date)}  마지막 ${money(close)}, 시작 ${money(open)}, 고가 ${money(high)}, 저가 ${money(low)}`;
        }
        /** 그 날짜의 봉. 없으면 그다음 봉(그것도 없으면 마지막 봉) */
        function barIndex(day) {
            if (index.has(day)) return index.get(day);
            const next = bars.findIndex(b => b[0] > day);
            return next < 0 ? bars.length - 1 : next;
        }
        function markers() {
            const colors = Chart.colors();
            const out = [];
            const sides = { BUY: [], SELL: [] };
            const place = (row, id, shape, word) => {
                if (!bars.length || row.date < bars[0][0] || row.date > bars[bars.length - 1][0]) return;
                const buy = row.side === 'BUY';
                const time = bars[barIndex(row.date)][0];
                const mark = {
                    id, time, position: buy ? 'belowBar' : 'aboveBar', shape: shape || (buy ? 'arrowUp' : 'arrowDown'),
                    color: buy ? colors.upMark : colors.downMark
                };
                sides[row.side].push({ mark, word, x: chart.timeScale().timeToCoordinate(time) });
                out.push(mark);
            };
            /** 글자는 앞뒤 표시와 겹치지 않고 차트 끝에서 잘리지 않는 자리에만 적습니다 */
            const width = chart.timeScale().width();
            const label = list => {
                list.sort((a, b) => a.x - b.x);
                let last = -Infinity;
                list.forEach(({ mark, word, x }, n) => {
                    const near = [list[n - 1], list[n + 1]].some(o => o && x !== null && Math.abs(o.x - x) < MARK_ROOM);
                    const half = word.length * 6 + 2;
                    if (near || (x !== null && (x - last < MARK_TEXT_GAP || x < half || x > width - half))) return;
                    if (x !== null) last = x;
                    mark.text = word;
                });
            };
            trades.forEach((t, n) => place(t, 't' + n, null, t.word || (t.code === 'STOP_LOSS' ? '손절' : t.side === 'BUY' ? '샀다' : '팔았다')));
            plans.forEach((p, n) => place(p, 'p' + n, 'circle', p.side === 'BUY' ? '살 날' : '팔 날'));
            label(sides.BUY);
            label(sides.SELL);
            if (pick && bars.length) {
                const bought = pick.label === '샀다';
                out.push({
                    id: 'pick', time: bars[barIndex(pick.date)][0], position: 'belowBar',
                    shape: bought ? 'arrowUp' : 'circle', color: bought ? colors.upMark : colors.fg, text: pick.label || undefined
                });
            }
            out.sort((a, b) => byTime(a.time, b.time));
            marks.setMarkers(out);
        }
        function placeLine() {
            const x = pick && bars.length ? chart.timeScale().timeToCoordinate(bars[barIndex(pick.date)][0]) : null;
            line.hidden = x === null || x < 0 || x > chart.timeScale().width();
            if (!line.hidden) {
                line.style.left = x + 'px';
                line.style.bottom = chart.timeScale().height() + 'px';
            }
        }
        /** 보이는 자리가 바뀌면 단추, 세로줄, 표시 글자를 맞춥니다 */
        function moved() {
            if (removed) return;
            placeLine();
            const range = chart.timeScale().getVisibleLogicalRange();
            const span = range ? range.to - range.from : 0;
            const all = !range || span >= bars.length - 1.5;
            wider.disabled = all;
            whole.disabled = all;
            closer.disabled = !range || span <= MIN_SPAN + 1;
            cancelAnimationFrame(painting);
            painting = requestAnimationFrame(markers);
        }
        function home() {
            focused = false;
            if (bars.length && chart.timeScale().width() > 0) chart.timeScale().fitContent();
        }
        /** 고른 날이 보이면 그날을, 아니면 지금 보이는 곳의 가운데를 중심으로 */
        function zoom(factor) {
            const range = chart.timeScale().getVisibleLogicalRange();
            if (!range || !bars.length) return;
            const span = Math.max(MIN_SPAN, (range.to - range.from) * factor);
            if (span >= bars.length - 1) { home(); return; }
            focused = true;
            const i = pick ? barIndex(pick.date) : -1;
            center(i >= range.from && i <= range.to ? i : (range.from + range.to) / 2, span);
        }
        function center(i, span) {
            const half = span / 2;
            const from = Math.max(0, Math.min(i - half, bars.length - 1 - span));
            chart.timeScale().setVisibleLogicalRange({ from, to: Math.min(bars.length - 1, from + span) });
        }
        function reveal(day) {
            const range = chart.timeScale().getVisibleLogicalRange();
            if (!range || !bars.length) return;
            const i = barIndex(day);
            if (i < range.from + 1 || i > range.to - 1) center(i, Math.max(10, range.to - range.from));
        }
        function focusDate(day, span) {
            if (!bars.length) return;
            focused = true;
            center(barIndex(day), Math.min(span || 60, bars.length - 1));
            describe(bars[barIndex(day)][0]);
        }

        function setBars(next, nextCurrency) {
            bars = (next || []).map(b => typeof b[0] === 'number' ? [shift(b[0]), ...b.slice(1)] : b);
            currency = nextCurrency || currency;
            index = new Map(bars.map((b, i) => [b[0], i]));
            chart.applyOptions(chartOptions());
            candles.setData(bars.map(b => ({ time: b[0], open: b[1], high: b[2], low: b[3], close: b[4] })));
            markers();
            describe(pick ? pick.date : null);
            // 자료를 넣자마자 focusDate 로 확대했으면 그 자리를 지킵니다
            focused = false;
            requestAnimationFrame(() => { if (removed) return; if (!focused) home(); moved(); });
        }

        chart.subscribeCrosshairMove(p => describe(p && p.point ? timeText(p.time) : (pick ? pick.date : null)));
        // 두 손가락으로 벌린 뒤 손을 떼는 것은 누르기로 받지 않습니다
        let pinched = false;
        canvas.addEventListener('pointerdown', e => { pinched = !e.isPrimary; }, true);
        chart.subscribeClick(p => {
            const day = timeText(p && p.time);
            if (!day || !options.onPick || pinched) return;
            const hit = /^t(\d+)$/.exec(String(p.hoveredObjectId || ''));
            options.onPick(day, hit && trades[Number(hit[1])] ? trades[Number(hit[1])].at : null);
        });
        chart.timeScale().subscribeVisibleLogicalRangeChange(moved);
        let lastWidth = 0;
        const resize = new ResizeObserver(() => requestAnimationFrame(() => {
            const width = canvas.clientWidth;
            if (!removed && width && width !== lastWidth) {
                lastWidth = width;
                if (!focused) home();
            }
            moved();
        }));
        resize.observe(canvas);
        const stopTheme = Chart.onThemeChange(() => {
            chart.applyOptions(chartOptions());
            candles.applyOptions(Chart.candleOptions());
            markers();
        });
        setBars(options.bars || [], currency);

        return {
            setBars,
            setPick(date, label) {
                // 날짜가 바뀐 때만 차트를 옮깁니다(밀어 본 자리를 지킵니다)
                const changed = !!date && (!pick || pick.date !== date);
                pick = date ? { date, label } : null;
                markers();
                if (changed && bars.length) { reveal(pick.date); describe(bars[barIndex(pick.date)][0]); }
                placeLine();
            },
            setTrades(next) {
                trades = (next || []).map(t => ({ ...t, date: shift(t.date), at: t.date }));
                markers();
            },
            setPlans(next) {
                plans = next || [];
                markers();
            },
            focusDate,
            bar(date) { return index.has(date) ? bars[index.get(date)] : null; },
            destroy() {
                removed = true;
                cancelAnimationFrame(painting);
                resize.disconnect();
                stopTheme();
                chart.remove();
                host.replaceChildren();
            }
        };
    }

    window.ButlerCharts = { lineChart, priceChart };
})();
