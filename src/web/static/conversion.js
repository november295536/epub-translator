// What the pages of a PDF project's conversion share: the reasons a page
// waits for the reader, in plain words, and the task's event stream.

const PAGE_STATUS = { pending: '還沒轉換', ok: '通過', blank: '空白頁', disputed: '有疑問',
                      failed: '轉換失敗', edited: '你改過', approved: '你核准了' };

const ISSUE_TITLES = {
    text: '文字和原頁不同', code: '程式碼和原頁不同', missing: '少了內容', extra: '多了內容',
    structure: '排版結構和原頁不同', format: '格式和原頁不同', check_failed: '檢查沒有完成',
    fix_rejected: '模型的修正沒有採用', fix_failed: '模型沒有完成修正',
    redo_failed: '重做沒有成功，保留了原本的內容',
};

// The messages of the format check (src/pdf/xhtml.py, shape_problems) and
// of the EPUB's assembly (src/pdf/assemble.py), by how they start
const SHAPE_PROBLEMS = [
    ['not well-formed XML', '標籤沒有正確成對'],
    ['tags not allowed', '不能用的標籤'],
    ['attributes not allowed', '不能用的屬性'],
    ['class values not allowed', '不能用的 class'],
    ['img src must be a figure id', '圖片的 src 要用這一頁的圖片編號'],
    ['text and inline elements must be inside a block element', '文字要放在段落（p）等區塊標籤裡'],
    ['the fix is empty', '修正的結果是空的'],
    ['page not converted', '沒有轉換成功，書裡沒有這一頁'],
    ['XHTML does not parse', '內容無法解析，沒有放進書裡'],
    ['figure without an image', '找不到圖片，只保留說明'],
];

function explainShape(problem) {
    const known = SHAPE_PROBLEMS.find(([start]) => problem.startsWith(start));
    if (!known) return problem;
    const line = problem.match(/line (\d+), column/);
    if (line) return `${known[1]}（大約在第 ${line[1]} 行）`;
    if (known[1].includes('，')) return known[1];  // says it all
    const detail = problem.match(/: (.*)$/);
    return detail ? `${known[1]}（${detail[1]}）` : known[1];
}

// An issue of a page as {title, detail}
function explainIssue(issue) {
    const { kind, found, expected, where } = issue;
    let title = ISSUE_TITLES[kind] || '和原頁不同';
    const digits = text => (text || '').replace(/\D/g, '');
    if (kind === 'text' && found && expected && digits(found) !== digits(expected)) title = '數字和原頁不同';
    let detail = '';
    if (kind === 'redo_failed') detail = explainError(where);
    else if (kind === 'fix_rejected') detail = (where || '').split('; ').map(explainShape).join('；');
    else if (found && expected) detail = `原頁「${expected}」，轉換結果「${found}」`;
    else if (expected) detail = `原頁有「${expected}」`;
    else if (found) detail = `轉換結果多了「${found}」`;
    else if (kind in { text: 1, code: 1, missing: 1, extra: 1, structure: 1, format: 1 }) detail = where || '';
    return { title, detail };
}

// Why no rebuild was made (a page record's `error`, src/pdf/pages.py)
function explainError(error) {
    return { 'rebuild calls failed': '模型沒有回應', 'no rebuild passed the shape gate': '模型的回覆不符合格式' }[error]
        || error || '';
}

// Why a page waits: [{title, detail}] ({status, issues, gate_problems, error})
function pageReasons(page) {
    if (page.status === 'failed') {
        const why = (page.gate_problems || []).map(explainShape).join('；');
        return [{ title: '這一頁沒有轉換成功',
                  detail: why || explainError(page.error) }];
    }
    return (page.issues || []).map(explainIssue);
}

async function conversionRequest(url, method = 'GET', body = undefined) {
    let res, data;
    try {
        res = await fetch(url, {
            method,
            ...(body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
        });
        data = await res.json().catch(() => ({}));
    } catch (e) {
        throw new Error('連不上伺服器，請稍後再試');
    }
    if (!res.ok) throw Object.assign(new Error(data.error || `HTTP ${res.status}`), { status: res.status, data });
    return data;
}

// Follow the task until it ends: `on` has a function per event (snapshot,
// step, page, state) and `lost`, called when the connection drops while the
// task may still run. The server ends the stream when nothing runs.
function followConversion(base, on) {
    const source = new EventSource(base + '/stream');
    const ended = task => task.state !== 'running' && !task.ending;
    source.addEventListener('snapshot', e => {
        const data = JSON.parse(e.data);
        if (ended(data.task)) source.close();
        if (on.snapshot) on.snapshot(data);
    });
    for (const name of ['step', 'page', 'state']) {
        source.addEventListener(name, e => {
            const data = JSON.parse(e.data);
            if (name === 'state' && ended(data)) source.close();
            if (on[name]) on[name](data);
        });
    }
    source.onerror = () => {
        source.close();
        if (on.lost) on.lost();
    };
    return source;
}

// A step of the page header, rendered when the page loaded
function setStep(name, status, detail) {
    const step = document.querySelector(`[data-step="${name}"]`);
    if (!step) return;
    step.className = `step is-${status}`;
    step.querySelector('.step-detail').textContent = detail;
}

// --- the conversion page ---------------------------------------------------------------

const STEP_TEXT = { probe: '正在讀取 PDF', extract: '正在分析版面', structure: '正在整理章節結構',
                    pages: '正在轉換頁面', generate: '正在組合 EPUB', translate: '正在開始翻譯' };
const STRUCTURE_SOURCES = { outline: '取自 PDF 書籤', contents: '取自目錄頁', inferred: '沒有目錄，依各頁的標題',
                            edited: '你編輯的' };
const FILTERS = { all: '全部', flagged: '有疑問', person: '你看過', blank: '空白頁' };
const FILTER_STATUSES = { flagged: ['disputed', 'failed'], person: ['edited', 'approved'], blank: ['blank'] };

function conversionPage(base, projectUrl, data, translation, models) {
    return {
        c: data,          // as GET .../conversion
        filter: 'all',
        busy: false,      // a request is under way
        error: '',
        waitUntil: 0,     // end of a rate-limit wait
        startTranslation: true,
        choice: translationChoice(translation, data.translation),
        roles: pageModels(models, data.settings || {}),
        source: null,
        refreshTimer: null,
        refreshing: false,
        again: false,     // something happened during a refresh: its answer may be older

        init() {
            this.setTask(this.c.task);
            if (this.running()) this.follow();
        },

        running() { return this.c.task.state === 'running' || this.c.task.ending; },

        follow() {
            if (this.source) this.source.close();
            this.source = followConversion(base, {
                snapshot: d => this.take(d),
                step: d => {
                    this.again = true;
                    Object.assign(this.c.task, d);
                    this.waitUntil = 0;
                    // what the steps before it found out
                    if (this.c.stage !== 'converting' || !this.c.pages.length || !this.c.structure.kind) this.refresh();
                },
                page: d => this.pageDone(d),
                state: d => {
                    this.again = true;
                    this.setTask(d);
                    if (d.state === 'completed') window.location.reload();  // the next step, also in the header
                    else if (!this.running()) this.refresh();
                },
                lost: () => setTimeout(() => this.follow(), 3000),
            });
        },

        // The state as the server has it. The header and the panels of
        // another stage were not rendered: load the page again.
        take(fresh) {
            if (fresh.stage !== data.stage || fresh.locked !== data.locked) window.location.reload();
            this.c = fresh;
            this.setTask(fresh.task);
        },

        setTask(task) {
            this.c.task = task;
            this.waitUntil = task.resume_in ? Date.now() + task.resume_in * 1000 : 0;
        },

        pageDone({ n, status }) {
            this.again = true;
            this.waitUntil = 0;
            this.c.task.todo = this.c.task.todo.filter(p => p !== n);
            this.c.redo = this.c.redo.filter(p => p !== n);
            const page = this.c.pages.find(p => p.n === n);
            if (page) page.status = status;
            this.c.flagged = this.c.flagged.filter(p => p.n !== n);
            if (this.c.pages.length) setStep('conversion', 'now', `${this.c.pages.length - this.left()} / ${this.c.pages.length} 頁`);
            // its reasons come with the next reading
            if (FILTER_STATUSES.flagged.includes(status) && !this.refreshTimer) {
                this.refreshTimer = setTimeout(() => this.refresh(), 2000);
            }
        },

        async refresh() {
            clearTimeout(this.refreshTimer);
            this.refreshTimer = null;
            if (this.refreshing) return;  // it reads again (`again`)
            this.refreshing = true;
            try {
                do {
                    this.again = false;
                    this.take(await conversionRequest(base));
                } while (this.again);
            } catch (e) {
                this.error = e.message;
            }
            this.refreshing = false;
        },

        // One request at a time; its refusal is shown
        async run(work) {
            if (this.busy) return;
            this.busy = true;
            this.error = '';
            try {
                await work();
            } catch (e) {
                this.error = e.message;
            }
            this.busy = false;
        },

        start() {
            return this.run(async () => {
                const body = this.modelsChanged() ? { settings: { ...this.roles.settings } } : {};
                this.setTask((await conversionRequest(base + '/start', 'POST', body)).task);
                Object.assign(this.c.settings, body.settings);
                this.follow();
            });
        },

        // The models can change while nothing runs (e.g. one became unavailable)
        canChangeModels() { return !this.running() && !this.c.locked; },
        modelsChanged() { return this.roles.changed(this.c.settings); },

        pause() {
            return this.run(async () => {
                this.setTask((await conversionRequest(base + '/pause', 'POST')).task);
            });
        },

        generate() {
            const failed = this.count('failed');
            if (failed && this.startTranslation && !confirm(
                `${failed} 頁轉換失敗，它們的文字不會出現在書裡。開始翻譯後就不能再重做。要繼續嗎？`)) return;
            return this.run(async () => {
                const body = { start_translation: this.startTranslation };
                if (this.startTranslation) body.translation = this.choice.value();
                try {
                    const done = await conversionRequest(base + '/generate', 'POST', body);
                    if (done.translation) window.location.href = projectUrl + '/translation';
                    else window.location.reload();
                } catch (e) {
                    if (e.data && e.data.stage) {  // generated; only the start was refused
                        alert(e.message);
                        window.location.reload();
                    }
                    throw e;
                }
            });
        },

        count(...statuses) { return this.c.pages.filter(p => statuses.includes(p.status)).length; },

        left() {
            const pages = new Set(this.c.pages.filter(p => p.status === 'pending').map(p => p.n));
            [...this.c.task.todo, ...this.c.redo].forEach(n => pages.add(n));
            return pages.size;
        },

        // Every page is there, but the structure changed since
        stale() {
            return this.c.stage === 'converting' && !this.running() && this.c.pages.length > 0 && !this.left();
        },

        percent() {
            const total = this.c.pages.length;
            return total ? Math.max(0, Math.floor((total - this.left()) / total * 100)) : 0;
        },

        headline() {
            const { task, stage, locked, pages } = this.c;
            if (locked) return '已經開始翻譯';
            if (task.ending) return '正在暫停…';
            if (task.state === 'running') {
                if (task.step === 'pages' && pages.length && task.todo.length && !this.count('pending')) return `正在重做 ${task.todo.length} 頁`;
                if (task.step === 'pages' && pages.length) return `正在轉換，完成 ${pages.length - this.left()} 頁，共 ${pages.length} 頁`;
                return STEP_TEXT[task.step] || '準備開始';
            }
            if (task.state === 'failed') return '轉換出錯了';
            if (stage === 'converting') {
                if (task.error) return '轉換停下來了';
                if (this.stale()) return '頁面要重新轉換';
                return task.state === 'paused' ? '轉換已暫停' : '還有頁面要轉換';
            }
            const flagged = this.count('disputed', 'failed');
            if (flagged) return `${flagged} 頁需要你看一眼`;
            return stage === 'generated' ? 'EPUB 已生成' : '全部轉換好了';
        },

        summary() {
            const { stage, locked, task } = this.c;
            if (locked) return '頁面和結構已鎖定，可以看，不能再改。';
            if (this.running()) {
                return task.step === 'extract' ? '整本書只做一次，可能要幾分鐘。可以關掉網頁，進度會保留。'
                    : '每一頁由一個模型重建，再由另一個模型對照原頁檢查。可以關掉網頁，進度會保留。';
            }
            if (this.stale()) return '章節結構改過了，頁面要照新的結構再轉一次。你改過或核准的頁會保留。';
            if (stage === 'converting') return '轉換好的頁面都保留著，可以接著轉。';
            const flagged = this.count('disputed', 'failed');
            return flagged ? `其餘 ${this.c.pages.length - flagged} 頁沒有疑問。點任何一頁可以看原頁和轉換結果。`
                : '點任何一頁可以看原頁和轉換結果。';
        },

        waitText() {
            const minutes = Math.ceil((this.waitUntil - Date.now()) / 60000);
            return this.waitUntil && minutes > 0 ? `模型的用量到上限了，約 ${minutes} 分鐘後自動繼續。` : '';
        },

        filterLabel(key) {
            const n = key === 'all' ? this.c.pages.length : this.count(...FILTER_STATUSES[key]);
            return `${FILTERS[key]} ${n}`;
        },

        cellClass(page) {
            return { [`is-${page.status}`]: true, 'is-todo': this.c.task.todo.includes(page.n) || this.c.redo.includes(page.n),
                     'is-dim': this.filter !== 'all' && !FILTER_STATUSES[this.filter].includes(page.status) };
        },

        cellName(page) {
            const redo = page.status !== 'pending' && this.c.task.todo.includes(page.n);
            const waiting = !redo && this.c.redo.includes(page.n);
            return `第 ${page.n} 頁，${redo ? '重做中' : waiting ? '等著重做' : PAGE_STATUS[page.status]}`;
        },

        modelText(role) {
            const { [role + '_model']: model, [role + '_effort']: effort } = this.c.settings;
            const known = models.find(m => m.alias === model);
            return (known ? known.label : model) + (effort ? '，' + effort : '');
        },

        structureText() {
            const { kind, headings } = this.c.structure;
            return `${headings} 個標題，${STRUCTURE_SOURCES[kind] || kind}`;
        },
    };
}

// --- one page ------------------------------------------------------------------------

// Mark `text` in the element where it is found exactly once, or once inside
// the context `where`; otherwise nothing is marked (a wrong place would
// mislead). Whitespace counts as one space.
function markText(root, text, where) {
    const nodes = [];
    let all = '';
    const map = [];  // for every character of `all`: [node index, offset]
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const node = walker.currentNode;
        for (let i = 0; i < node.data.length; i++) {
            const space = /\s/.test(node.data[i]);
            if (space && all.endsWith(' ')) continue;
            all += space ? ' ' : node.data[i];
            map.push([nodes.length, i]);
        }
        nodes.push(node);
    }
    const at = findOnce(all, text, where);
    if (!at) return false;
    const ranges = new Map();  // node index -> [first, last] offset
    for (const [node, offset] of map.slice(at[0], at[1])) {
        const range = ranges.get(node);
        if (range) range[1] = offset;
        else ranges.set(node, [offset, offset]);
    }
    for (const [index, [first, last]] of ranges) {
        const range = document.createRange();
        range.setStart(nodes[index], first);
        range.setEnd(nodes[index], last + 1);
        range.surroundContents(document.createElement('mark'));
    }
    return true;
}

// [start, end] of the one place of `text` in `all`; null: none, or several
function findOnce(all, text, where) {
    const clean = s => (s || '').replace(/<[^>]*>/g, '').replace(/\s+/g, ' ').trim();
    const once = (hay, needle) => {
        const i = hay.indexOf(needle);
        return needle && i >= 0 && hay.indexOf(needle, i + 1) < 0 ? i : -1;
    };
    const needle = clean(text);
    const whole = once(all, needle);
    if (whole >= 0) return [whole, whole + needle.length];
    const context = clean(where);
    const around = once(all, context);
    const inside = once(context, needle);
    return around >= 0 && inside >= 0 ? [around + inside, around + inside + needle.length] : null;
}

function pageReview(base, pageUrl, overviewUrl, data) {
    return {
        p: data,           // as GET .../pages/<n>
        view: 'read',
        text: data.xhtml,  // in the editor
        stored: data.xhtml,
        note: '',
        zoom: false,
        busy: false,
        error: '',
        problems: [],      // why the edited XHTML was refused
        redoing: false,    // this page is being converted again
        source: null,

        init() {
            window.addEventListener('beforeunload', e => {
                if (!this.dirty()) return;
                e.preventDefault();
                e.returnValue = '';
            });
            this.$nextTick(() => this.render());
            this.redoing = this.running() && this.p.task.todo.includes(this.p.n);
            if (this.running()) this.follow();
        },

        dirty() { return this.text !== this.stored; },
        running() { return this.p.task.state === 'running' || this.p.task.ending; },
        readOnly() { return this.p.locked || this.running(); },
        statusText() { return this.redoing ? '重做中' : PAGE_STATUS[this.p.status]; },
        flagged() { return ['disputed', 'failed'].includes(this.p.status); },
        // Kept (edited, approved) but its last redo failed
        redoFailed() { return !this.flagged() && this.p.issues.some(i => i.kind === 'redo_failed'); },
        // Nothing left to approve: no failed or waiting redo either
        approved() { return this.p.status === 'approved' && !this.redoFailed() && !this.p.redo_waiting; },
        reasons() {
            return pageReasons(this.redoFailed()
                ? { issues: this.p.issues.filter(i => i.kind === 'redo_failed').slice(-1) } : this.p);
        },
        shapeText(problem) { return explainShape(problem); },

        position() {
            const i = this.p.flagged.indexOf(this.p.n);
            return i < 0 ? '' : `有疑問的第 ${i + 1} 頁，共 ${this.p.flagged.length} 頁`;
        },

        // The page as the server has it; the API's preview is sanitised
        render() {
            const root = this.$refs.result;
            if (!root) return;
            root.innerHTML = this.p.html;
            if (!this.flagged()) return;  // the issues are settled
            for (const issue of this.p.issues) if (issue.found) markText(root, issue.found, issue.where);
        },

        // A new state from the server. A text being edited is kept.
        show(page) {
            if (!this.dirty()) this.text = page.xhtml;
            this.stored = page.xhtml;
            this.p = page;
            const n = page.flagged.length;
            if (page.stage !== 'converting' && !page.locked) {
                setStep('pages', n ? 'alert' : 'done', n ? `${n} 頁待看` : '沒有疑問');
            }
            this.$nextTick(() => this.render());
        },

        async run(work) {
            if (this.busy) return;
            this.busy = true;
            this.error = '';
            this.problems = [];
            try {
                await work();
            } catch (e) {
                this.error = e.message;
                if (e.status === 422 && e.data.problems) {
                    this.error = '還沒儲存，內容不符合格式：';
                    this.problems = e.data.problems;
                }
            }
            this.busy = false;
        },

        save() {
            return this.run(async () => {
                const sent = this.text;
                const page = await conversionRequest(base + '/pages/' + this.p.n, 'PUT', { xhtml: sent });
                if (this.text === sent) this.text = page.xhtml;  // typed meanwhile: kept, not saved yet
                this.stored = page.xhtml;
                this.show(page);
                if (!this.dirty()) this.view = 'read';
            });
        },

        // Then the next page that waits, else back to the overview
        approve() {
            return this.run(async () => {
                const page = await conversionRequest(`${base}/pages/${this.p.n}/approve`, 'POST');
                this.show(page);
                const next = page.next_flagged || page.prev_flagged;
                window.location.href = next ? pageUrl + next : overviewUrl;
            });
        },

        redo() {
            if (this.dirty() && !confirm('修改還沒有儲存，重做會放棄它。要繼續嗎？')) return;
            return this.run(async () => {
                const body = this.note.trim() ? { note: this.note.trim() } : {};
                const { task } = await conversionRequest(`${base}/pages/${this.p.n}/redo`, 'POST', body);
                this.text = this.stored;
                this.view = 'read';
                this.p.task = task;
                this.redoing = true;
                this.follow();
            });
        },

        follow() {
            if (this.source) this.source.close();
            this.source = followConversion(base, {
                snapshot: d => this.setTask(d.task),
                page: d => { if (d.n === this.p.n) this.reload(); },
                state: d => this.setTask(d),
                lost: () => setTimeout(() => this.follow(), 3000),
            });
        },

        setTask(task) {
            this.p.task = task;
            if (this.running()) return;
            if (task.error) this.error = `沒有轉換完：${task.error}`;
            this.reload();
        },

        async reload() {
            this.redoing = false;
            try {
                this.show(await conversionRequest(`${base}/pages/${this.p.n}`));
            } catch (e) {
                this.error = e.message;
            }
        },
    };
}

// --- the structure -------------------------------------------------------------------

function structureEditor(base, data, overviewUrl) {
    const rows = entries => entries.map((e, i) => ({ ...e, pdf_page: e.pdf_page || '', key: i }));
    return {
        s: data,           // as GET .../structure
        rows: rows(data.entries),
        saved: '',         // the entries the server has, as sent
        nextKey: data.entries.length,
        busy: false,
        error: '',
        done: '',          // what the last save did

        init() {
            this.saved = JSON.stringify(this.entries());
            window.addEventListener('beforeunload', e => {
                if (!this.dirty()) return;
                e.preventDefault();
                e.returnValue = '';
            });
            if (this.running()) this.follow();
        },

        // As in the page editor: nothing can be saved while a conversion runs
        running() { return this.s.task.state === 'running' || this.s.task.ending; },

        follow() {
            const take = task => {
                this.s.task = task;
                if (!this.running()) window.location.reload();  // the run may have made the structure
            };
            followConversion(base, {
                snapshot: d => take(d.task),
                state: take,
                lost: () => setTimeout(() => this.follow(), 3000),
            });
        },

        entries() {
            return this.rows.map(({ level, label, title, printed_page, pdf_page }) => ({
                level: Number(level), label: label || '', title: title || '', printed_page: printed_page || '',
                pdf_page: pdf_page === '' || pdf_page === null ? null : Number(pdf_page) }));
        },

        dirty() { return JSON.stringify(this.entries()) !== this.saved; },

        // A new row below row `i` (-1: first), of the same level
        add(i) {
            const above = this.rows[i];
            this.rows.splice(i + 1, 0, { level: above ? above.level : 1, label: '', title: '', printed_page: '',
                                         pdf_page: '', key: this.nextKey++ });
            this.$nextTick(() => document.getElementById('title-' + this.rows[i + 1].key).focus());
        },

        remove(i) { this.rows.splice(i, 1); },

        async save() {
            if (this.busy || this.running()) return;
            this.busy = true;
            this.error = this.done = '';
            try {
                const sent = this.entries();
                this.s = await conversionRequest(base + '/structure', 'PUT', { entries: sent });
                this.saved = JSON.stringify(sent);
                this.done = this.s.stage === 'converting' ? 'stale' : 'same';
                if (this.done === 'stale') {
                    setStep('conversion', 'now', '頁面要重新轉換');
                    setStep('pages', 'todo', '轉換完再看');
                    setStep('generate', 'todo', '轉換完才能生成');
                }
            } catch (e) {
                this.error = e.message;
            }
            this.busy = false;
        },

        async resume() {
            this.busy = true;
            this.error = '';
            try {
                await conversionRequest(base + '/start', 'POST', {});
                window.location.href = overviewUrl;
            } catch (e) {
                this.error = e.message;
                this.busy = false;
            }
        },
    };
}
