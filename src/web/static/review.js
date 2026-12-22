// The review page: edits save themselves, 通過 approves the text on screen,
// 重新翻譯 replaces it. The page defines projectName, issueKinds and authHint.
//
// Each segment has an editor. What it sends to the server goes through its
// queue, one request at a time and in order, so a save in flight is finished
// before an approval or a re-translation. `stored` is the text the server
// has; a text that differs from it is unsaved, and stays in the textarea
// whatever the server answers.

const SAVE_DELAY = 1000;    // ms after the last keystroke
const RETRY_DELAY = 10000;  // ms after a save that may work later (locked, offline)
const LOCKED = '專案鎖定，稍後再試';

const editors = new Map();  // segment id -> editor

function makeEditor(textarea) {
    return {
        id: textarea.dataset.id,
        textarea,
        stored: textarea.value,
        sending: null,  // the text of the save or approval in flight
        refused: null,  // the text the structural check refused: not sent again
        saveFailed: false,  // the message beside the segment is about a save
        timer: null,
        queue: Promise.resolve(),
    };
}

function isUnsaved(editor) {
    const text = editor.textarea.value;
    return text !== editor.stored || (editor.sending !== null && editor.sending !== text);
}

function segmentPart(editor, selector) {
    return document.getElementById(`seg-${editor.id}`).querySelector(selector);
}

function showState(editor, text, isError = false) {
    const state = segmentPart(editor, '.save-state');
    state.textContent = text;
    state.className = isError ? 'save-state is-error' : 'save-state';
}

function showStatus(editor, status) {
    const label = segmentPart(editor, '.segment-status');
    label.textContent = status === 'reviewed' ? '已通過' : '已翻譯';
    label.className = `segment-status status-${status}`;
    const button = segmentPart(editor, '.btn-approve');
    button.textContent = status === 'reviewed' ? '已通過' : '通過';
    button.className = `btn ${status === 'reviewed' ? 'btn-outline' : 'btn-primary'} btn-approve`;
}

// Show what the server returned for a segment: its issues, whether the
// glossary could be read, and the number of segments with stored issues
function showIssues(segId, data) {
    if (!data) return;
    const el = document.getElementById(`seg-${segId}`);
    if (typeof data.issue_count === 'number') showIssueCount(data.issue_count, el.dataset.chapter);
    el.querySelector('.glossary-notice').hidden = !data.glossary_unavailable;
    if (!Array.isArray(data.issues)) return;
    const list = el.querySelector('.segment-issues');
    list.hidden = data.issues.length === 0;
    list.replaceChildren(...data.issues.map(issue => {
        const li = document.createElement('li');
        li.className = `issue-${issue.kind}`;
        const kind = document.createElement('span');
        kind.className = 'issue-kind';
        kind.textContent = issueKinds[issue.kind] || issue.kind;
        li.append(kind, issue.detail);
        return li;
    }));
}

// The count in the sidebar, in the page header's step and, by the
// difference, of the chapter the change was made in
function showIssueCount(count, chapterId) {
    const total = document.getElementById('issue-count');
    const change = count - Number(total.textContent);
    if (!change) return;
    total.textContent = count;
    total.className = count ? 'link-count' : 'link-count is-zero';
    const step = document.querySelector('[data-step="review"]');
    if (step) {
        step.className = `step is-${count ? 'alert' : 'now'}`;
        step.querySelector('.step-detail').textContent = count ? `${count} 段待看` : '沒有待看的段落';
    }
    const chapter = [...document.querySelectorAll('.link-count[data-chapter]')]
        .find(el => el.dataset.chapter === chapterId);
    if (chapter) {
        const left = Math.max(0, Number(chapter.dataset.count) + change);
        chapter.dataset.count = left;
        chapter.textContent = `${left} 段`;
        chapter.hidden = left === 0;
    }
}

// Show a segment's text as the book would: in a frame without scripts, as
// it is markup of the book or a model. Code is shown as it is.
function showPreview(frame, text) {
    const code = 'code' in frame.dataset;
    const escaped = () => text.replace(/&/g, '&amp;').replace(/</g, '&lt;');
    frame.onload = () => {
        const fit = () => { frame.style.height = `${frame.contentDocument.body.offsetHeight}px`; };
        fit();
        new ResizeObserver(fit).observe(frame.contentDocument.body);
    };
    frame.srcdoc = `<!DOCTYPE html><link rel="stylesheet" href="${frame.dataset.css}">`
        + `<body class="book-text html-preview">${code ? `<pre>${escaped()}</pre>` : text}</body>`;
}

// POST to a segment; resolves to {ok, status, data}, status 0 when the
// server cannot be reached
async function postSegment(editor, action, body, leaving = false) {
    editor.sending = 'text' in body ? body.text : null;
    try {
        const res = await fetch(`/api/projects/${projectName}/segments/${editor.id}${action}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
            keepalive: leaving,  // goes on when the page is closed (up to 64 KB)
        });
        const data = await res.json().catch(() => ({}));
        return { ok: res.ok && data.status === 'ok', status: res.status, data };
    } catch (e) {
        return { ok: false, status: 0, data: {} };
    } finally {
        editor.sending = null;
    }
}

// Why a request changed nothing, for the reader
function reason({ status, data }) {
    if (status === 0) return `連不上伺服器。${LOCKED}`;
    // a lock's own message names a process and a path; other conflicts say what to do
    if (status === 409) return data.error && !data.error.includes('另一個程序') ? data.error : LOCKED;
    return data.error || `伺服器錯誤（HTTP ${status}）`;
}

// Run `work` after everything the segment has under way
function enqueue(editor, work) {
    const result = editor.queue.then(work);
    editor.queue = result.catch(() => {});
    return result;
}

function saveLater(editor, delay = SAVE_DELAY) {
    clearTimeout(editor.timer);
    editor.timer = setTimeout(() => flush(editor), delay);
}

// Save now what is typed; resolves to whether the server has all of it
function flush(editor, leaving = false) {
    clearTimeout(editor.timer);
    return enqueue(editor, () => saveText(editor, leaving));
}

async function saveText(editor, leaving) {
    const text = editor.textarea.value;
    if (text === editor.stored) {
        if (editor.saveFailed) showState(editor, '');  // changed back by hand
        editor.saveFailed = false;
        editor.refused = null;
        return true;
    }
    if (text === editor.refused) return false;
    if (!text.trim() && editor.stored.trim()) {
        // cut to be written anew: the stored translation stays until there is a new text
        editor.saveFailed = true;
        showState(editor, '空白不會儲存，原來的譯文還在', true);
        return false;
    }
    showState(editor, '儲存中');
    const answer = await postSegment(editor, '', { text }, leaving);
    if (answer.ok) {
        editor.stored = text;
        editor.refused = null;
        editor.saveFailed = false;
        if (segmentPart(editor, '.segment-status').className.includes('status-failed')) {
            showStatus(editor, 'translated');  // as the server: a failed segment has a text now
        }
        showIssues(editor.id, answer.data);
        showState(editor, '已儲存');
    } else {
        showRefusal(editor, text, answer, '還沒儲存：');
    }
    return !isUnsaved(editor);
}

// A save or approval that changed nothing: say why, keep the text, and try
// the save again when that can help
function showRefusal(editor, text, answer, prefix) {
    if (answer.status === 422) {
        if (text !== editor.stored) editor.refused = text;
        showIssues(editor.id, { ...answer.data, issues: undefined });  // the reason names them
    }
    editor.saveFailed = text !== editor.stored;
    showState(editor, prefix + reason(answer), true);
    const later = answer.status === 0 || answer.status === 409 || answer.status >= 500;
    if (later && editor.saveFailed) saveLater(editor, RETRY_DELAY);
}

function setBusy(editor, busy) {
    segmentPart(editor, '.btn-approve').disabled = busy;
    segmentPart(editor, '.btn-retranslate').disabled = busy;
}

function approveSegment(segId) {
    const editor = editors.get(segId);
    if (!editor.textarea.value.trim()) {
        showState(editor, '沒有譯文可以通過', true);
        return Promise.resolve();
    }
    clearTimeout(editor.timer);  // the approval carries the text
    setBusy(editor, true);
    return enqueue(editor, async () => {
        const text = editor.textarea.value;
        showState(editor, '儲存中');
        const answer = await postSegment(editor, '/approve', { text });
        if (answer.ok) {
            editor.stored = text;
            editor.refused = null;
            editor.saveFailed = false;
            showStatus(editor, 'reviewed');
            showIssues(segId, answer.data);
            showState(editor, '已儲存');
            if (isUnsaved(editor)) saveLater(editor);  // typed meanwhile
        } else {
            showRefusal(editor, text, answer, '還沒通過：');
        }
    }).finally(() => setBusy(editor, false));
}

async function retranslateSegment(segId) {
    const editor = editors.get(segId);
    const button = segmentPart(editor, '.btn-retranslate');
    setBusy(editor, true);
    // The new translation replaces the text: nothing may be typed meanwhile
    editor.textarea.readOnly = true;
    try {
        if (!await flush(editor)
                && !confirm('這段修改還沒有存好，重新翻譯會取代它。要繼續嗎？')) return;
        button.textContent = '翻譯中…';
        await enqueue(editor, async () => {
            clearTimeout(editor.timer);  // the retry of a save given up here
            const answer = await postSegment(editor, '/retranslate', {});
            showIssues(segId, answer.data);  // a failure's too: they are stored
            if (answer.ok) {
                editor.textarea.value = answer.data.translated_text;
                editor.stored = editor.textarea.value;
                editor.refused = null;
                editor.saveFailed = false;
                showStatus(editor, 'translated');
                showState(editor, '已重新翻譯');
                const preview = segmentPart(editor, '.translation iframe');
                if (preview.offsetParent) showPreview(preview, editor.textarea.value);  // open: not the old text
            } else {
                const why = answer.data.auth_error ? answer.data.error || authHint : reason(answer);
                showState(editor, `重新翻譯沒有成功，譯文沒有變：${why}`, true);
                if (isUnsaved(editor)) saveLater(editor, RETRY_DELAY);
            }
        });
    } finally {
        editor.textarea.readOnly = false;
        button.textContent = '重新翻譯';
        setBusy(editor, false);
    }
}

function unsavedEditors() {
    return [...editors.values()].filter(isUnsaved);
}

document.querySelectorAll('.translation-input').forEach(textarea => {
    const editor = makeEditor(textarea);
    editors.set(editor.id, editor);
    // Pressing a button keeps the focus here: a save on blur could move the
    // button away under the pointer, and the button saves by itself
    segmentPart(editor, '.segment-actions').addEventListener('mousedown', e => e.preventDefault());
    textarea.addEventListener('input', () => saveLater(editor));
    textarea.addEventListener('blur', () => { if (isUnsaved(editor)) flush(editor); });
});

// A link clicked right after typing waits for the save, so the browser's
// warning comes only for a text that could not be saved
document.addEventListener('click', async (event) => {
    const link = event.target.closest('a[href]');
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey
            || event.shiftKey || event.altKey || !unsavedEditors().length) return;
    event.preventDefault();
    await Promise.all(unsavedEditors().map(editor => flush(editor)));
    window.location.href = link.href;
});

window.addEventListener('beforeunload', (event) => {
    const unsaved = unsavedEditors();
    if (!unsaved.length) return;
    unsaved.forEach(editor => flush(editor, true));
    event.preventDefault();
    event.returnValue = '';  // older browsers
});

// Hidden (another tab, the phone locked): the page may not come back
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
        unsavedEditors().forEach(editor => flush(editor, true));
    }
});
