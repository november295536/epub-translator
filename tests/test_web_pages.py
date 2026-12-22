"""The web pages: where a project opens, its step rail, the shelf, and the
review page's script (static/review.js run in Node with a small DOM stub)."""

import json
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from src.core.project import Issue, ProjectManager, SegmentStatus
from src.core.segmenter import Segment, SegmentType
from src.glossary.glossary_manager import GlossaryManager
from src.web import views
from src.web.server import create_app
from src.web.tasks import TaskManager

NAME = 'tides'
STATIC = os.path.join(os.path.dirname(views.__file__), 'static')
WARNING = Issue('quality', 'length_ratio', 'SHORT', False)


def _segments():
    def seg(seg_id, html, kind=SegmentType.TEXT):
        return Segment(id=seg_id, html=html, text=re.sub('<[^>]+>', '', html), word_count=2,
                       segment_type=kind)
    return [seg('c1_seg0001', '<h1>Two <em>Tides</em> &amp; More</h1><p>One.</p>'),
            seg('c1_seg0002', '<p>Two.</p>'),
            seg('c2_seg0001', '<p>No heading here.</p>')]


@pytest.fixture
def web(tmp_path):
    TaskManager._instance = None
    projects = tmp_path / 'projects'
    pm = ProjectManager(str(projects / NAME))
    os.makedirs(pm.project_dir)
    pm.create('/x.epub', 'The Book of Tides', 'M. Hallworth', _segments())
    pm.save()
    app = create_app(projects_dir=str(projects))
    app.config['TESTING'] = True
    with app.test_client() as client:
        yield SimpleNamespace(client=client, projects=str(projects), dir=pm.project_dir)
    TaskManager._instance = None


def _change(web, *statuses, issues=()):
    """Give the segments these statuses, and a warning to those at `issues`."""
    pm = ProjectManager(web.dir)
    pm.load()
    for i, status in enumerate(statuses):
        seg = pm.data.segments[i]
        seg.status = SegmentStatus(status)
        seg.translated_text = '' if status in ('pending', 'failed') else '<p>譯。</p>'
        seg.issues = [WARNING] if i in issues else []
    pm.save()
    return pm


def _html(web, path=''):
    response = web.client.get(f'/project/{NAME}{path}' if path != '/' else '/')
    assert response.status_code == 200, response.status
    return response.get_data(as_text=True)


# --- the page a project opens on ---------------------------------------------------

@pytest.mark.parametrize('statuses, issues, page', [
    (('pending',) * 3, (), '/translation'),
    (('reviewed', 'translated', 'pending'), (1,), '/translation'),
    (('translated', 'translated', 'failed'), (2,), '/translation'),
    (('translated',) * 3, (), '/review'),
    (('reviewed', 'reviewed', 'translated'), (0,), '/review?issues=1'),
    (('reviewed',) * 3, (1,), '/review?issues=1'),
    (('reviewed',) * 3, (), '/export'),
])
def test_project_opens_on_its_current_step(web, statuses, issues, page):
    _change(web, *statuses, issues=issues)
    for old in ('', '/overview'):
        response = web.client.get(f'/project/{NAME}{old}')
        assert response.status_code == 302
        assert response.headers['Location'] == f'/project/{NAME}{page}'
    assert web.client.get(response.headers['Location']).status_code == 200


def test_project_with_a_task_opens_on_the_translation(web, monkeypatch):
    _change(web, *['reviewed'] * 3)
    monkeypatch.setattr(TaskManager, 'task_active', lambda self, name: name == NAME)
    assert web.client.get(f'/project/{NAME}').headers['Location'].endswith('/translation')


def test_missing_project_is_404(web):
    assert web.client.get('/project/none').status_code == 404
    assert web.client.get('/project/none/overview').status_code == 404


# --- the step rail -----------------------------------------------------------------

def _steps(web):
    pm = ProjectManager(web.dir)
    pm.load()
    group, = views.step_groups(NAME, pm, views.counts(pm))
    return {s['name']: (s['status'], s['detail']) for s in group['steps']}


def test_steps_follow_the_project(web):
    assert _steps(web) == {
        'glossary': ('todo', '選用，還沒建立'), 'translation': ('now', '0 / 3 段'),
        'review': ('todo', '可以邊翻邊看'), 'export': ('todo', '翻譯後才能匯出')}
    GlossaryManager(os.path.join(web.dir, 'glossary.json')).add_term('tide', '潮水')
    _change(web, 'translated', 'translated', 'failed', issues=(0,))
    assert _steps(web) == {
        'glossary': ('done', '1 個'), 'translation': ('alert', '1 段失敗'),
        'review': ('alert', '1 段待看'), 'export': ('todo', '隨時可以匯出')}
    _change(web, 'reviewed', 'translated', 'translated')
    assert _steps(web)['translation'] == ('done', '3 段')
    assert _steps(web)['review'] == ('now', '1 / 3 段通過')
    _change(web, *['reviewed'] * 3)
    assert _steps(web)['review'] == ('done', '全部通過')
    assert _steps(web)['export'] == ('now', '隨時可以匯出')
    os.makedirs(os.path.join(web.dir, 'output'))
    open(os.path.join(web.dir, 'output', 'a.epub'), 'w').close()
    assert _steps(web)['export'] == ('done', '已匯出過')
    with open(os.path.join(web.dir, 'glossary.json'), 'w') as f:
        f.write('broken')
    assert _steps(web)['glossary'] == ('alert', '無法讀取')


@pytest.mark.parametrize('page, current', [
    ('/glossary', 'glossary'), ('/translation', 'translation'), ('/review', 'review'),
    ('/review/chapter/c1', 'review'), ('/export', 'export'), ('/search', None), ('/stats', None)])
def test_every_page_has_the_rail(web, page, current):
    html = _html(web, page)
    marked = re.findall(r'data-step="(\w+)"[^>]*aria-current="step"', html)
    assert marked == ([current] if current else [])
    assert re.findall(r'data-step="(\w+)"', html.split('</header>')[0]) == [
        'glossary', 'translation', 'review', 'export']
    # nothing translated: the export is no link, and says why
    assert f'href="/project/{NAME}/export"' not in html
    assert '翻譯後才能匯出' in html
    for link in ('search', 'stats'):
        assert (f'/{link}" class="band-link" aria-current="page"' in html) == (page == f'/{link}')


def test_rail_takes_the_steps_of_a_pdf_project(web):
    step = views.step
    groups = [{'label': 'PDF 轉 EPUB', 'steps': [
                  step('convert', '轉換', 'done', '已鎖定', '/a'),
                  step('pages', '校對頁面', 'alert', '3 頁', '/b'),
                  step('generate', '生成 EPUB', 'todo', '校對完才能生成')]},
              {'label': '翻譯成繁體中文', 'steps': [
                  step(n, n, 'todo', '先生成 EPUB') for n in ('glossary', 'translation', 'review',
                                                          'export')]}]
    env = web.client.application.jinja_env
    html = str(env.get_template('project/_steps.html').module.step_rail(groups, 'pages'))
    assert html.count('data-step=') == 7 and html.count('<a ') == 2
    assert re.search(r'<a class="step is-alert" data-step="pages" href="/b" aria-current="step">',
                     html)
    assert '<div class="step is-todo is-closed" data-step="generate">' in html
    bars = str(env.get_template('project/_steps.html').module.step_bars(groups))
    assert bars.count('class="bar ') == 7 and bars.count('bars-group') == 2


# --- chapters ----------------------------------------------------------------------

def test_chapter_titles_and_counts(web):
    pm = _change(web, 'pending', 'translated', 'translated', issues=(1,))
    first, second = views.chapters(pm)
    assert (first['title'], first['issues'], first['total']) == ('Two Tides & More', 1, 2)
    assert second['title'] == 'c2'  # no heading: the chapter's id
    pm.data.segments[0].translated_text = '<h1>兩次<em>潮水</em></h1><p>一。</p>'
    assert views.chapters(pm)[0]['title'] == '兩次潮水'
    pm.save()
    assert '<span>兩次潮水</span>' in _html(web, '/review')
    assert json.dumps('兩次潮水') in _html(web, '/translation')  # the script's data


# --- the shelf ---------------------------------------------------------------------

def _book(web):
    book, = views.shelf(web.projects)
    return book


@pytest.mark.parametrize('statuses, issues, tone, headline, button', [
    (('pending',) * 3, (), 'go', '還沒開始翻譯', '開始翻譯'),
    (('translated', 'pending', 'failed'), (), 'go', '翻譯到一半，1 / 3 段', '繼續翻譯'),
    (('translated', 'translated', 'failed'), (2,), 'alert', '1 段翻譯失敗', '處理失敗段落'),
    (('translated',) * 3, (0, 1), 'alert', '2 段需要審閱', '審閱譯文'),
    (('translated',) * 3, (), 'go', '翻譯完成，可以審閱', '審閱譯文'),
    (('reviewed',) * 3, (), 'calm', '全部審閱完成', '匯出'),
])
def test_shelf_says_what_is_next(web, statuses, issues, tone, headline, button):
    _change(web, *statuses, issues=issues)
    book = _book(web)
    assert (book['tone'], book['headline'], book['button']) == (tone, headline, button)
    html = _html(web, '/')
    assert headline in html and f'>{button}</a>' in html
    assert ('其中 1 本在等你' in html) == (tone == 'alert')
    # its link is the page the project opens on
    assert book['href'] == web.client.get(f'/project/{NAME}').headers['Location']


@pytest.mark.parametrize('state, error, resume_at, tone, headline', [
    ('running', None, None, 'calm', '翻譯中，1 / 3 段'),
    ('paused', None, None, 'calm', '翻譯已暫停，1 / 3 段'),
    ('paused', 'limit', 50.0, 'calm', '翻譯已暫停，1 / 3 段'),  # goes on by itself
    ('paused', 'sign in again', None, 'alert', '翻譯停下來了，1 / 3 段'),
])
def test_shelf_shows_a_running_task(web, monkeypatch, state, error, resume_at, tone, headline):
    _change(web, 'translated', 'pending', 'pending')
    task = SimpleNamespace(state=state, error=error, resume_at=resume_at)
    monkeypatch.setattr(TaskManager, 'task_active', lambda self, name: True)
    monkeypatch.setattr(TaskManager, 'get_task', lambda self, name: task)
    book = _book(web)
    assert (book['tone'], book['headline']) == (tone, headline)
    assert book['href'] == f'/project/{NAME}/translation'
    if tone == 'alert':
        assert book['detail'] == error


def test_empty_shelf(tmp_path):
    client = create_app(projects_dir=str(tmp_path / 'none')).test_client()
    assert '書架還是空的' in client.get('/').get_data(as_text=True)


def test_titles_are_escaped_and_covers_keep_their_cloth(web):
    pm = ProjectManager(web.dir)
    pm.load()
    pm.data.title = "Tides' <b>\"End\"</b>"
    pm.save()
    html = _html(web, '/')
    assert '<b>"End"' not in html and 'data-title="Tides&#39; &lt;b&gt;' in html
    assert views.cover('a', '潮汐之書')['vertical'] and not views.cover('a', 'Tides')['vertical']
    assert views.cover('a', 'x')['cloth'] == views.cover('a', 'y')['cloth'] < views.CLOTHS


# --- the review page's script ------------------------------------------------------

HARNESS = r"""
const {steps, status, scripts} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
class El {
    constructor() { this.children = []; this.hidden = true; this.textContent = ''; this.className = '';
                    this.dataset = {}; this.listeners = {}; this.disabled = false; }
    append(...items) { this.children.push(...items); }
    replaceChildren(...items) { this.children = items; }
    addEventListener(name, fn) { this.listeners[name] = fn; }
    querySelector(sel) { return this.parts[sel]; }
}
const part = {};
for (const sel of ['.save-state', '.segment-status', '.btn-approve', '.btn-retranslate',
                   '.segment-issues', '.glossary-notice', '.segment-actions', '.translation iframe']) part[sel] = new El();
part['.segment-status'].className = `segment-status status-${status}`;
const seg = Object.assign(new El(), {parts: part, dataset: {chapter: 'c1'}});
const textarea = Object.assign(new El(), {value: 'OLD', dataset: {id: 's1'}, readOnly: false});
const count = Object.assign(new El(), {textContent: '3'});
const detail = new El();
const rail = Object.assign(new El(), {parts: {'.step-detail': detail}});
const chapter = Object.assign(new El(), {dataset: {chapter: 'c1', count: '2'}, hidden: false});
const doc = new El(), win = new El();
global.document = Object.assign(doc, {
    visibilityState: 'visible',
    getElementById: id => ({'issue-count': count, 'seg-s1': seg})[id],
    createElement: () => new El(),
    querySelector: sel => sel === '[data-step="review"]' ? rail : null,
    querySelectorAll: sel => sel === '.translation-input' ? [textarea] : [chapter],
});
global.window = Object.assign(win, {location: {href: 'here'}});
const confirms = [];
let confirmAnswer = true;
global.confirm = m => { confirms.push(m); return confirmAnswer; };
// timers run only when the scenario says so
let timers = new Map(), next = 1;
global.setTimeout = (fn, ms) => { timers.set(next, {fn, ms}); return next++; };
global.clearTimeout = id => timers.delete(id);
const sent = [], waiting = [];
global.fetch = (url, options) => new Promise((resolve, reject) => {
    sent.push([url.split('/segments/s1')[1], JSON.parse(options.body), options.keepalive]);
    waiting.push({resolve, reject});
});
const tick = () => new Promise(r => setImmediate(r));
(0, eval)(scripts.join('\n') + '\nglobalThis.reviewPage = {editors, isUnsaved};');
const out = [];
const act = {
    type(value) { textarea.value = value; textarea.listeners.input(); },
    blur() { textarea.listeners.blur(); },
    timers() { const due = [...timers.values()]; timers.clear(); due.forEach(t => t.fn()); },
    approve() { approveSegment('s1'); },
    retranslate() { retranslateSegment('s1'); },
    show(data) { showIssues('s1', data); },
    noConfirm() { confirmAnswer = false; },
    openPreview() { part['.translation iframe'].offsetParent = seg; },
    async answer([status, body]) {
        const {resolve, reject} = waiting.shift();
        if (status === 0) reject(new TypeError('offline'));
        else resolve({ok: status === 200, status, json: async () => body});
    },
    link() {
        const event = {target: {closest: () => ({href: 'there'})}, button: 0,
                       preventDefault() { this.defaultPrevented = true; }};
        doc.listeners.click(event);
        out.push({prevented: !!event.defaultPrevented});
    },
    leave() {
        const event = {preventDefault() { this.warned = true; }};
        win.listeners.beforeunload(event);
        out.push({warned: !!event.warned});
    },
    hide() { doc.visibilityState = 'hidden'; doc.listeners.visibilitychange(); },
    look() {
        const e = reviewPage.editors.get('s1');
        out.push({text: textarea.value, state: part['.save-state'].textContent,
            error: part['.save-state'].className.includes('is-error'),
            status: part['.segment-status'].textContent, approve: part['.btn-approve'].textContent,
            unsaved: reviewPage.isUnsaved(e), sent: sent.splice(0), timers: [...timers.values()].map(t => t.ms),
            readOnly: textarea.readOnly, disabled: part['.btn-approve'].disabled,
            issues: part['.segment-issues'].children.map(li => [li.className, li.children[0].textContent, li.children[1]]),
            issuesHidden: part['.segment-issues'].hidden, notice: !part['.glossary-notice'].hidden,
            count: String(count.textContent), countClass: count.className, rail: detail.textContent, railClass: rail.className,
            chapter: chapter.textContent, chapterHidden: chapter.hidden,
            location: window.location.href, confirms: confirms.length,
            preview: part['.translation iframe'].srcdoc || ''});
    },
};
(async () => {
    for (const [name, arg] of steps) {
        await act[name](arg);
        for (let i = 0; i < 10; i++) await tick();
    }
    process.stdout.write(JSON.stringify(out));
})();
"""


@pytest.fixture
def review(web):
    """Run steps on the review page; returns what each `look`, `link` and
    `leave` saw."""
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is not installed')
    html = _html(web, '/review/chapter/c1')
    config = re.search(r'<script>\n(const projectName.*?)</script>', html, re.DOTALL).group(1)
    assert 'src="/static/review.js"' in html
    with open(os.path.join(STATIC, 'review.js'), encoding='utf-8') as f:
        scripts = [config, f.read()]

    def run(*steps, status='translated'):
        steps = [s if isinstance(s, tuple) else (s,) for s in steps]
        out = subprocess.run([node, '-e', HARNESS], text=True, capture_output=True, timeout=30,
                             input=json.dumps({'steps': steps, 'status': status,
                                               'scripts': scripts}))
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)
    return run


OK = {'status': 'ok', 'issues': [], 'issue_count': 3}
LOCK = {'error': '專案正由另一個程序使用（PID 7）：/x/project.lock'}
REFUSED = {'error': '譯文未通過結構檢查：缺少標籤', 'issues': [], 'issue_count': 3}


def test_typing_is_saved_after_a_pause(review):
    typed, during, saved = review(('type', 'NEW'), 'look', 'timers', 'look',
                                  ('answer', [200, OK]), 'look')
    assert typed['sent'] == [] and typed['timers'] == [1000] and typed['unsaved']
    assert during['sent'] == [['', {'text': 'NEW'}, False]] and during['state'] == '儲存中'
    assert (saved['state'], saved['unsaved'], saved['timers']) == ('已儲存', False, [])
    assert saved['status'] == ''  # the status is left as it was


def test_unchanged_text_is_not_sent(review):
    seen, = review('blur', ('type', 'NEW'), ('type', 'OLD'), 'timers', 'blur', 'look')
    assert seen['sent'] == [] and seen['state'] == ''


def test_blur_saves_at_once(review):
    seen, = review(('type', 'NEW'), 'blur', 'look')
    assert len(seen['sent']) == 1 and seen['timers'] == []


def test_text_typed_during_a_save_is_saved_after_it(review):
    during, after, end = review(('type', 'A'), 'timers', ('type', 'AB'), 'timers', 'look',
                                ('answer', [200, OK]), 'look', ('answer', [200, OK]), 'look')
    assert [s[1]['text'] for s in during['sent']] == ['A']  # one request at a time
    assert [s[1]['text'] for s in after['sent']] == ['AB'] and after['unsaved']
    assert not end['unsaved'] and end['text'] == 'AB'


def test_refused_save_keeps_the_text_and_is_not_repeated(review):
    refused, again, left, fixed = review(
        ('type', 'BAD'), 'timers', ('answer', [422, REFUSED]), 'look', 'blur', 'look', 'leave',
        ('type', 'OLD'), 'timers', 'look')
    assert refused['text'] == 'BAD' and refused['unsaved'] and refused['error']
    assert refused['state'] == '還沒儲存：譯文未通過結構檢查：缺少標籤'
    assert refused['timers'] == []
    assert left == {'warned': True}
    assert again['sent'] == [] and again['state'] == refused['state']
    assert (fixed['state'], fixed['unsaved']) == ('', False)  # put back by hand


@pytest.mark.parametrize('answer, state', [
    ([409, LOCK], '還沒儲存：專案鎖定，稍後再試'),
    ([409, {'error': '先重新產生 EPUB'}], '還沒儲存：先重新產生 EPUB'),
    ([0, None], '還沒儲存：連不上伺服器。專案鎖定，稍後再試'),
    ([500, {}], '還沒儲存：伺服器錯誤（HTTP 500）'),
])
def test_save_that_may_work_later_is_tried_again(review, answer, state):
    failed, saved = review(('type', 'NEW'), 'timers', ('answer', answer), 'look',
                           'timers', ('answer', [200, OK]), 'look')
    assert failed['state'] == state and failed['text'] == 'NEW' and failed['unsaved']
    assert failed['timers'] == [10000]
    assert (saved['state'], saved['unsaved']) == ('已儲存', False)


def test_approval_waits_for_the_save_in_flight(review):
    pressed, sent, done = review(
        ('type', 'A'), 'timers', ('type', 'AB'), 'approve', 'look',
        ('answer', [200, OK]), 'look', ('answer', [200, OK]), 'look')
    assert [s[0] for s in pressed['sent']] == ['']
    assert pressed['timers'] == [] and pressed['disabled']  # the pending save is cancelled
    assert sent['sent'] == [['/approve', {'text': 'AB'}, False]]
    assert (done['status'], done['approve'], done['unsaved'], done['disabled']) == (
        '已通過', '已通過', False, False)


def test_text_typed_during_an_approval_is_saved(review):
    seen, = review('approve', ('type', 'NEW'), ('answer', [200, OK]), 'look')
    assert seen['unsaved'] and seen['timers'] == [1000]


@pytest.mark.parametrize('answer, timers', [([422, REFUSED], []), ([409, LOCK], [10000])])
def test_refused_approval_keeps_the_text(review, answer, timers):
    seen, = review(('type', 'NEW'), 'approve', ('answer', answer), 'look')
    assert seen['text'] == 'NEW' and seen['unsaved'] and seen['status'] == ''
    assert seen['state'].startswith('還沒通過：') and seen['error'] and not seen['disabled']
    assert seen['timers'] == timers


def test_empty_text_is_not_approved(review):
    # the server would approve the stored text, which is not on screen
    seen, = review(('type', '  '), 'approve', 'look')
    assert seen['sent'] == [] and seen['state'] == '沒有譯文可以通過'
    assert seen['timers'] == [1000]


def test_emptied_text_leaves_the_stored_translation(review):
    empty, saved = review(('type', ' '), 'blur', 'look', ('type', 'NEW'), 'timers', ('answer', [200, OK]), 'look')
    assert empty['sent'] == [] and empty['unsaved'] and empty['error']
    assert empty['state'] == '空白不會儲存，原來的譯文還在'
    assert [s[1]['text'] for s in saved['sent']] == ['NEW'] and saved['state'] == '已儲存'


def test_open_preview_shows_the_new_translation(review):
    fresh = ('answer', [200, {**OK, 'translated_text': 'FRESH'}])
    opened, = review('openPreview', 'retranslate', fresh, 'look')
    assert 'FRESH' in opened['preview']
    closed, = review('retranslate', fresh, 'look')
    assert closed['preview'] == ''


def test_retranslation_saves_first(review):
    saving, calling, done = review(
        ('type', 'NEW'), 'retranslate', 'look', ('answer', [200, OK]), 'look',
        ('answer', [200, {**OK, 'translated_text': 'FRESH'}]), 'look')
    assert [s[0] for s in saving['sent']] == [''] and saving['readOnly']
    assert [s[0] for s in calling['sent']] == ['/retranslate'] and calling['confirms'] == 0
    assert (done['text'], done['unsaved'], done['readOnly'], done['disabled']) == (
        'FRESH', False, False, False)
    assert done['status'] == '已翻譯' and done['state'] == '已重新翻譯'


def test_retranslation_of_an_unsaved_text_asks(review):
    refused = (('type', 'BAD'), 'retranslate', ('answer', [422, REFUSED]), 'look')
    seen, = review('noConfirm', *refused)
    assert seen['confirms'] == 1 and [s[0] for s in seen['sent']] == ['']
    assert seen['text'] == 'BAD' and not seen['readOnly'] and not seen['disabled']
    seen, = review(*refused)
    assert [s[0] for s in seen['sent']] == ['', '/retranslate']


def test_failed_retranslation_keeps_the_text(review):
    issue = {'kind': 'backend', 'code': 'refusal', 'blocking': True, 'detail': 'NO'}
    seen, = review('retranslate', ('answer', [500, {'error': 'ERR', 'issues': [issue],
                                                    'issue_count': 4}]), 'look')
    assert seen['text'] == 'OLD' and seen['error'] and seen['state'].endswith('ERR')
    assert seen['issues'] == [['issue-backend', '模型回覆', 'NO']] and seen['status'] == ''
    assert seen['count'] == '4'


def test_leaving(review):
    assert review('leave') == [{'warned': False}]
    warned, seen = review(('type', 'NEW'), 'leave', 'look')
    assert warned == {'warned': True}
    assert seen['sent'] == [['', {'text': 'NEW'}, True]]  # keepalive
    seen, = review(('type', 'NEW'), 'hide', 'look')
    assert seen['sent'] == [['', {'text': 'NEW'}, True]]


def test_a_link_waits_for_the_save(review):
    assert review('link') == [{'prevented': False}]
    prevented, waiting, gone, left = review(('type', 'NEW'), 'link', 'look',
                                            ('answer', [200, OK]), 'look', 'leave')
    assert prevented == {'prevented': True}
    assert waiting['location'] == 'here' and gone['location'] == 'there'
    assert left == {'warned': False}


def test_edit_of_a_failed_segment_makes_it_translated(review):
    seen, = review(('type', 'NEW'), 'timers', ('answer', [200, OK]), 'look', status='failed')
    assert seen['status'] == '已翻譯'


def test_issues_and_counts(review):
    issues = [{'kind': 'glossary', 'code': 'x', 'blocking': False, 'detail': '<b>甲</b>'},
              {'kind': 'other-kind', 'code': 'x', 'blocking': False, 'detail': 'D2'}]
    shown, less, none, kept = review(
        ('show', {'issues': issues, 'issue_count': 4, 'glossary_unavailable': True}), 'look',
        ('show', {'issues': [], 'issue_count': 1}), 'look',
        ('show', {'issue_count': 0}), 'look', ('show', {'error': 'x'}), 'look')
    # the detail is text, never markup; an unknown kind shows its key
    assert shown['issues'] == [['issue-glossary', '術語', '<b>甲</b>'],
                               ['issue-other-kind', 'other-kind', 'D2']]
    assert (shown['issuesHidden'], shown['notice'], shown['count'], shown['chapter']) == (
        False, True, '4', '3 段')
    assert (shown['rail'], shown['railClass']) == ('4 段待看', 'step is-alert')
    assert (less['issues'], less['issuesHidden'], less['notice']) == ([], True, False)
    assert less['chapterHidden'] and less['rail'] == '1 段待看'
    assert (none['rail'], none['railClass']) == ('沒有待看的段落', 'step is-now')
    assert kept == {**none, 'notice': False}


def test_text_put_back_during_a_save_is_saved_again(review):
    """A -> B, the save of B in flight, back to A: the server gets B, so the
    text on screen is not saved yet, though it is the one stored before."""
    left, prevented, waiting, again, done = review(
        ('type', 'B'), 'timers', ('type', 'OLD'), 'leave', 'link', 'look',
        ('answer', [200, OK]), 'look', ('answer', [200, OK]), 'look')
    assert left == {'warned': True} and prevented == {'prevented': True}
    assert waiting['unsaved'] and waiting['location'] == 'here'
    assert [s[1]['text'] for s in again['sent']] == ['OLD']
    assert not done['unsaved'] and done['location'] == 'there'


def test_no_issues_left_is_not_an_alert(review):
    none, some = review(('show', {'issue_count': 0}), 'look', ('show', {'issue_count': 2}), 'look')
    assert (none['countClass'], some['countClass']) == ('link-count is-zero', 'link-count')


def test_previews_run_no_script(web):
    """Book markup is shown in a sandboxed frame, never in the page."""
    pm = _change(web, *['translated'] * 3)
    pm.data.segments[0].html = '<p>x<img src="n" onerror="steal()"/></p>'
    pm.data.segments[1].segment_type = 'code'
    pm.save()
    html = _html(web, '/review/chapter/c1')
    assert '<img src="n"' not in html and 'x-html' not in html
    frames = re.findall(r'<iframe [^>]*>', html, re.DOTALL)
    assert len(frames) == 4 and all('sandbox="allow-same-origin"' in f for f in frames)
    assert [' data-code' in f for f in frames] == [False, False, True, True]  # shown as text


@pytest.mark.parametrize('statuses, issues, chapter', [
    (('translated', 'translated', 'translated'), (2,), 'c2'),
    (('reviewed', 'reviewed', 'translated'), (), 'c2'),
    (('reviewed', 'translated', 'translated'), (), 'c1'),
    (('reviewed',) * 3, (), 'c1'),
])
def test_review_opens_the_chapter_to_go_on_with(web, statuses, issues, chapter):
    _change(web, *statuses, issues=issues)
    html = _html(web, '/review')
    assert re.findall(r'id="seg-(c\d)_', html)[0] == chapter
    assert len(set(re.findall(r'id="seg-(c\d)_', html))) == 1
    assert f'review/chapter/{chapter}" class="chapter-link" aria-current="page"' in html


def test_review_page_markup(web):
    _change(web, 'translated', 'reviewed', 'pending', issues=(0,))
    html = _html(web, '/review/chapter/c1')
    assert 'autocomplete="off"' in html  # a reload never shows a text the server does not have
    assert '>\n&lt;p&gt;譯。&lt;/p&gt;</textarea>' in html
    assert '儲存</button>' not in html
    assert re.findall(r'btn-approve" [^>]*>(\w+)</button>', html) == ['通過', '已通過']
    assert '這一章有 1 段需要看，其餘 1 段沒有問題' in html


def test_new_page_reads_the_uploaded_book(web):
    html = web.client.get('/new').get_data(as_text=True)
    assert "sessionStorage.getItem('uploadedBook')" in html and 'upload.js' in html
    assert '同名的書' in html  # an existing project is replaced: said before it is
    with open(os.path.join(STATIC, 'upload.js'), encoding='utf-8') as f:
        assert "const BOOK_TYPES = { '.epub': 50, '.pdf': 1000 };" in f.read()
