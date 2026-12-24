"""The web pages of a PDF project's conversion: where it opens, its step
rail and shelf card in every stage, the data of the pages, and their script
(static/conversion.js) in Node."""

import json
import os
import re
import shutil
import subprocess

import pytest

from src.llm import AuthError
from src.llm.fake import FakeBackend
from src.pdf import project as pp
from src.web import views
from src.web.conversion_tasks import conversions
from tests import pdf_fixtures as pf
from tests.test_web_conversion import (  # noqa: F401 - fixtures
    API, WAIT, HeldBackend, _create, _echo, _ended, _start_translation_state, _translated, backend, client,
    converted, pdf_stage, project,
)

PAGE = '/project/book/conversion'
STATIC = os.path.join(os.path.dirname(views.__file__), 'static')


def _html(client, path=PAGE):
    response = client.get(path)
    assert response.status_code == 200, response.status
    return response.get_data(as_text=True)


def _data(html, name):
    return json.loads(re.search(rf'^const {name} = (.*);$', html, re.MULTILINE).group(1))


def _rail(project):
    pdf = views.conversion_info('book', project)
    return [(s['status'], s['detail']) for s in views.conversion_steps('book', pdf)]


def _card(client):
    book, = views.shelf(client.application.config['PROJECTS_DIR'])
    assert book['headline'] in _html(client, '/')
    return book['tone'], book['headline'], book['button'], book['href']


def _set(project, statuses, stage='review'):
    work = pp.work_dir(project)
    for n, status in statuses.items():
        work.write_page(n, {**work.read_page(n), 'status': status})
    work.write_json('state.json', {**pp.read_state(project), 'stage': stage})


# --- every stage ---------------------------------------------------------------------

def test_while_it_converts(client, tmp_path, project, backend):
    fake = backend(HeldBackend({3}))
    _create(client, tmp_path)
    assert fake.held.wait(WAIT)
    assert client.get('/project/book').headers['Location'] == PAGE
    html = _html(client)
    assert _data(html, 'conversionData')['task']['state'] == 'running'
    # the steps after it are no links; search and statistics need the EPUB's project
    assert re.findall(r'<a class="step [^"]*" data-step="(\w+)"', html) == ['conversion']
    assert 'data-step="conversion" href="/project/book/conversion" aria-current="step"' in html
    assert '/project/book/search' not in html
    tone, headline, button, href = _card(client)
    assert (tone, button, href) == ('calm', '看進度', PAGE) and headline.startswith('轉換中，')
    client.post(f'{API}/pause')
    _ended(project)
    assert _card(client)[0::2] == ('go', '繼續轉換')


def test_stopped_by_an_expired_login(client, tmp_path, project, backend):
    def refuse(request):
        raise AuthError('sign in again')
    backend(FakeBackend(responder=refuse))
    _create(client, tmp_path)
    assert _ended(project)['state'] == 'paused'
    assert _rail(project)[0] == ('alert', '停下來了')
    assert _card(client)[0::2] == ('alert', '看原因')
    assert 'sign in again' in _html(client, '/')


def test_review_and_generated(client, converted):
    assert _rail(converted) == [('done', '5 頁'), ('done', '沒有疑問'), ('now', '可以生成')]
    assert _card(client) == ('go', '可以生成 EPUB 了', '生成 EPUB', PAGE)
    _set(converted, {2: 'disputed', 4: 'failed'})
    assert _rail(converted)[1] == ('alert', '2 頁待看')
    assert _card(client) == ('alert', '2 頁需要你校對', '校對頁面', PAGE)
    assert 'data-step="pages" href="/project/book/conversion" aria-current="step"' in _html(client)
    flagged = client.get(API).get_json()['flagged']
    assert [(p['n'], p['status']) for p in flagged] == [(2, 'disputed'), (4, 'failed')]
    assert flagged[0]['issues'] == [pf.ISSUE_2]
    assert client.post(f'{API}/generate', json={}).status_code == 200
    assert _rail(converted)[2] == ('done', '可下載')
    assert client.get('/project/book').headers['Location'] == '/project/book/translation'
    html = _html(client)
    assert '/project/book/search' in html and html.count('<a class="step ') == 6   # not the export yet
    assert _card(client)[1] == '還沒開始翻譯'


def test_a_changed_structure(client, converted):
    entries = client.get(f'{API}/structure').get_json()['entries']
    client.put(f'{API}/structure', json={'entries': entries[:1]})
    assert _rail(converted) == [('now', '頁面要重新轉換'), ('todo', '轉換完再看'), ('todo', '轉換完才能生成')]
    assert _card(client)[1] == '轉換還沒完成，頁面要重新轉換'


def test_locked(client, converted):
    client.post(f'{API}/generate', json={})
    _start_translation_state(converted)
    assert _rail(converted) == [('done', '已鎖定'), ('done', '已鎖定'), ('done', '可下載')]
    assert _data(_html(client), 'conversionData')['locked'] is True
    assert _data(_html(client, f'{PAGE}/page/2'), 'pageData')['locked'] is True
    structure = _html(client, f'{PAGE}/structure')
    assert '<fieldset class="structure" disabled>' in structure and 'save()' not in structure
    for path in ('/project/book/glossary', '/project/book/review'):   # the other pages have the whole rail
        assert _html(client, path).count('data-step=') == 7


def test_after_translate_opens_on_the_translation(client, tmp_path, project):
    with _echo():
        _create(client, tmp_path, after='translate')
        assert _ended(project)['state'] == 'completed'
        _translated()
    assert client.get('/project/book').headers['Location'].startswith('/project/book/review')


def test_an_interrupted_redo_is_said(client, backend, converted):
    fake = backend(HeldBackend({2}))
    client.post(f'{API}/pages/2/redo', json={'note': 'N'})
    assert fake.held.wait(WAIT)
    client.post(f'{API}/pause')
    _ended(converted)
    assert client.get(API).get_json()['redo'] == [2]
    assert client.get(f'{API}/pages/2').get_json()['redo_waiting'] is True
    assert _card(client)[1] == '轉換還沒完成，4 / 5 頁'


def test_conversion_page_lists_the_providers(client, converted):
    html = _html(client)
    assert [p['name'] for p in _data(html, 'providers')] == ['copilot', 'claude']
    assert _data(html, 'pageDefaults')['rebuild_model'] == 'claude-opus-5.6'
    assert _data(html, 'conversionData')['settings']['check_provider'] == 'copilot'


# --- the pages -----------------------------------------------------------------------

def test_page_review_and_structure_pages(client, converted):
    data = _data(_html(client, f'{PAGE}/page/2'), 'pageData')
    assert (data['n'], data['flagged'], data['task']['state']) == (2, [], 'completed')
    html = _html(client, f'{PAGE}/structure')
    assert len(_data(html, 'structureData')['entries']) == 2 and 'max="5"' in html
    assert client.get(f'{PAGE}/page/9').status_code == 404


def test_book_text_cannot_leave_the_page_data(client, converted):
    evil = '<p>&lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt;</p>'
    assert client.put(f'{API}/pages/2', json={'xhtml': evil}).status_code == 200
    html = _html(client, f'{PAGE}/page/2')
    assert 'alert(1)</script>' not in html and _data(html, 'pageData')['xhtml'] == evil


def test_no_conversion_pages_for_other_projects(client, tmp_path):
    for path in ('/project/none/conversion', '/project/none/conversion/page/1', '/project/none/conversion/structure',
                 '/project/none', '/project/none/translation'):
        assert client.get(path).status_code == 404


def test_pages_that_need_the_epub_say_so(client, converted):
    response = client.get('/project/book/translation')
    assert response.status_code == 404 and '還沒有生成 EPUB' in response.get_data(as_text=True)


def test_new_page_offers_the_translation_models(client):
    html = _html(client, '/new')
    assert '"backend": "copilot"' in html
    default = pp.default_translation()
    assert default['backend'] == 'copilot' and default['effort'] == 'low'
    assert "value=\"translate\" x-model=\"after\"" in html and '停下來讓我校對' in html


# --- the script ------------------------------------------------------------------------

HARNESS = r"""
const input = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const listeners = {};
global.window = {addEventListener: (name, fn) => { listeners[name] = fn; }, location: {href: 'here', reload() { this.href = 'reloaded'; }}};
global.document = {querySelector: () => null};
global.alert = () => {};
const sources = [];
global.EventSource = class {
    constructor(url) { this.on = {}; this.closed = false; sources.push(this); }
    addEventListener(name, fn) { this.on[name] = fn; }
    close() { this.closed = true; }
    send(name, data) { this.on[name]({data: JSON.stringify(data)}); }
};
const sent = [], replies = input.replies || [];
global.fetch = async (url, options = {}) => {
    sent.push([options.method || 'GET', url, options.body ? JSON.parse(options.body) : null]);
    const [status, body] = replies.shift();
    return {ok: status === 200, status, json: async () => body};
};
let confirms = 0;
global.confirm = () => { confirms++; return input.confirm !== false; };
const settle = async () => { for (let i = 0; i < 30; i++) await new Promise(r => setImmediate(r)); };
const component = c => Object.assign(c, {$nextTick: fn => fn(), $refs: {}});
(0, eval)(input.scripts.join('\n') + `
;globalThis.api = {explainIssue, explainShape, pageReasons, findOnce, conversionPage, pageReview, structureEditor};`);
(async () => {
    const out = await (0, eval)('(async (h) => {' + input.code + '})')({
        ...api, input, sources, sent, settle, component, listeners, confirms: () => confirms});
    process.stdout.write(JSON.stringify(out));
    process.exit(0);
})();
"""


@pytest.fixture
def script():
    node = shutil.which('node')
    if node is None:
        pytest.skip('node is not installed')
    scripts = []
    for name in ('models.js', 'conversion.js'):
        with open(os.path.join(STATIC, name), encoding='utf-8') as f:
            scripts.append(f.read())

    def run(code, **data):
        out = subprocess.run([node, '-e', HARNESS], text=True, capture_output=True, timeout=30,
                             input=json.dumps({'code': code, 'scripts': scripts, **data}))
        assert out.returncode == 0, out.stderr
        return json.loads(out.stdout)
    return run


def test_reasons_in_plain_words(script):
    issues = [{'kind': 'text', 'found': '1,841', 'expected': '1,847', 'where': ''},
              {'kind': 'text', 'found': 'tide', 'expected': 'tides', 'where': ''},
              {'kind': 'missing', 'found': '', 'expected': 'One row', 'where': ''},
              {'kind': 'extra', 'found': 'twice', 'expected': '', 'where': ''},
              {'kind': 'fix_rejected', 'found': '', 'expected': '',
               'where': 'tags not allowed: div; not well-formed XML (x: h2 line 1 and p, line 4, column 7)'},
              {'kind': 'check_failed', 'found': '', 'expected': '', 'where': 'no usable check reply'},
              {'kind': 'new-kind', 'found': '', 'expected': '', 'where': ''}]
    assert script('return h.input.issues.map(h.explainIssue).map(r => [r.title, r.detail]);', issues=issues) == [
        ['數字和原頁不同', '原頁「1,847」，轉換結果「1,841」'],
        ['文字和原頁不同', '原頁「tides」，轉換結果「tide」'],
        ['少了內容', '原頁有「One row」'],
        ['多了內容', '轉換結果多了「twice」'],
        ['模型的修正沒有採用', '不能用的標籤（div）；標籤沒有正確成對（大約在第 4 行）'],
        ['檢查沒有完成', ''],
        ['和原頁不同', '']]
    failed = [{'status': 'failed', 'gate_problems': ['tags not allowed: div']},
              {'status': 'failed', 'error': 'rebuild calls failed'}]
    assert [r[0]['detail'] for r in script('return h.input.failed.map(h.pageReasons);', failed=failed)] == [
        '不能用的標籤（div）', '模型沒有回應']


def test_every_shape_problem_is_translated(script):
    from src.pdf.xhtml import shape_problems
    problems = [p for x in ('<div>a</div>', '<p style="x">a</p>', '<p class="x">a</p>', '<p>a', 'bare',
                            '<figure><img src="x.png" alt="a"/></figure>') for p in shape_problems(x)]
    assert len(problems) >= 6
    for text in script('return h.input.problems.map(h.explainShape);', problems=problems):
        assert re.match('[\u4e00-\u9fff]', text), text


def test_a_difference_is_marked_only_where_it_is_certain(script):
    cases = [['a tide and a tide', 'tide', ''], ['a tide and a tide', 'tide', 'and a tide'],
             ['one tide', '<em>tide</em>', ''], ['one tide', 'ebb', ''], ['one', '', '']]
    assert script('return h.input.cases.map(c => h.findOnce(...c));', cases=cases) == [
        None, [13, 17], [4, 8], None, None]


CONVERSION = {
    'stage': 'converting', 'locked': False, 'redo': [], 'epub_ready': False, 'after': 'review', 'problems': [], 'flagged': [],
    'task': {'state': 'running', 'ending': False, 'error': None, 'resume_in': None, 'step': 'pages',
             'message': None, 'todo': [2, 3]},
    'pages': [{'n': 1, 'status': 'ok'}, {'n': 2, 'status': 'pending'}, {'n': 3, 'status': 'pending'}],
    'structure': {'kind': 'outline', 'headings': 2},
    'settings': {'rebuild_provider': 'copilot', 'rebuild_model': 'm', 'rebuild_effort': 'low',
                 'check_provider': 'copilot', 'check_model': 'gone', 'check_effort': 'low'},
    'translation': {'backend': 'copilot', 'model': 'm', 'effort': 'low'}}
MODELS = [{'name': 'copilot', 'label': 'Copilot', 'default_model': 'x-2', 'models': [
              {'alias': 'm', 'label': 'M', 'description': '', 'efforts': ['low', 'high'], 'images': True},
              {'alias': 'x-2', 'label': 'X-2 Two', 'description': '', 'efforts': [], 'images': True}]},
          {'name': 'claude', 'label': 'Claude', 'default_model': 'opus', 'models': [
              {'alias': 'sonnet', 'label': 'Sonnet', 'description': '', 'efforts': ['none', 'low'], 'images': False},
              {'alias': 'opus', 'label': 'Opus', 'description': '', 'efforts': ['none', 'low'], 'images': False}]}]
START = "const c = h.component(h.conversionPage('/api', '/project/book', h.input.data, h.input.models, h.input.data.settings)); c.init();"


def test_progress_follows_the_stream(script):
    out = script(START + '''
        const source = h.sources[0], seen = [c.headline(), c.percent()];
        source.send('page', {n: 2, status: 'ok'});
        seen.push(c.headline(), c.percent());
        source.send('state', {...c.c.task, resume_in: 90});
        seen.push(c.waitText());
        source.send('page', {n: 3, status: 'ok'});
        seen.push(c.waitText());
        source.send('state', {...c.c.task, state: 'paused', ending: true});
        seen.push(c.headline(), source.closed);
        source.send('state', {...c.c.task, state: 'completed', ending: false});
        seen.push(source.closed, window.location.href);
        return seen;''', data=CONVERSION, models=MODELS)
    assert out == ['正在轉換，完成 1 頁，共 3 頁', 33, '正在轉換，完成 2 頁，共 3 頁', 66,
                   '模型的用量到上限了，約 2 分鐘後自動繼續。', '', '正在暫停…', False, True, 'reloaded']


def test_start_opens_the_stream_again(script):
    idle = {**CONVERSION, 'task': {**CONVERSION['task'], 'state': 'idle', 'todo': []}}
    out = script(START + '''
        const before = [h.sources.length, c.headline()];
        await c.start();
        return [before, h.sources.length, c.running(), h.sent];''', data=idle, models=MODELS,
        replies=[[200, {'task': CONVERSION['task']}]])
    assert out == [[0, '還有頁面要轉換'], 1, True, [['POST', '/api/start', {}]]]


def test_a_page_opened_before_the_pages_are_known_fills_up(script):
    early = {**CONVERSION, 'pages': [], 'structure': {'kind': None, 'headings': 0},
             'task': {**CONVERSION['task'], 'step': None, 'todo': []}}
    known = {**CONVERSION, 'structure': {'kind': None, 'headings': 0}}
    out = script(START + '''
        const source = h.sources[0];
        source.send('step', {step: 'pages', message: null, todo: [1, 2, 3]});
        const seen = [c.headline(), c.percent()];
        source.send('page', {n: 1, status: 'ok'});
        seen.push(c.percent());
        await h.settle();
        return [...seen, c.headline(), c.percent(), h.sent.length];''', data=early, models=MODELS,
        replies=[[200, known], [200, CONVERSION]])   # read again: an event came in between
    assert out == ['正在轉換頁面', 0, 0, '正在轉換，完成 1 頁，共 3 頁', 33, 2]


def test_a_snapshot_of_another_stage_loads_the_page_again(script):
    ended = {**CONVERSION, 'stage': 'review', 'task': {**CONVERSION['task'], 'state': 'completed', 'todo': []}}
    code = START + "h.sources[0].send('snapshot', h.input.snapshot); return window.location.href;"
    assert script(code, data=CONVERSION, models=MODELS, snapshot=ended) == 'reloaded'
    assert script(code, data=CONVERSION, models=MODELS, snapshot=CONVERSION) == 'here'


def test_another_model_goes_with_the_next_start(script):
    stopped = {**CONVERSION, 'task': {**CONVERSION['task'], 'state': 'paused', 'error': 'E', 'todo': []}}
    out = script(START + '''
        const seen = [c.canChangeModels(), c.modelsChanged(), !!c.roles.check.info(), c.modelText('check')];
        c.roles.check.pickModel('m');
        seen.push(c.modelsChanged());
        await c.start();
        return [...seen, h.sent[0][2], c.canChangeModels(), c.modelsChanged()];''', data=stopped, models=MODELS,
        replies=[[200, {'task': CONVERSION['task']}]])
    settings = {**CONVERSION['settings'], 'check_model': 'm'}
    assert out == [True, False, False, 'Copilot，gone，low', True, {'settings': settings}, False, False]


def test_the_model_choice(script):
    out = script('''
        const picked = [], start = {backend: 'copilot', model: 'm', effort: 'high'};
        const c = modelChoice(h.input.models, start, {onPick: x => picked.push(x)});
        const state = c => [c.backend, c.model, c.effort];
        const seen = [c.text(), c.groups().map(g => g.label)];
        c.pickProvider('claude');       // its models and its default
        seen.push(state(c), c.groups().map(g => [g.label, g.models.map(m => m.alias)]));
        c.pickEffort('none');
        c.pickProvider('copilot');
        seen.push(state(c), picked);
        const page = {images: true, preferred: {model: 'm', effort: 'high'}};
        const role = modelChoice(h.input.models, {...start, model: 'x-2', effort: null}, page);
        seen.push(role.providers.map(p => p.reason));
        role.pickProvider('copilot');   // the role's default
        seen.push(state(role), modelChoice(h.input.models, {...start, model: 'gone'}).value());
        // a provider without the role's default: its model for pages
        const other = modelChoice([{...h.input.models[0], page_model: 'm'}], {...start, model: 'x-2'},
                                  {images: true, preferred: {model: 'elsewhere'}});
        other.pickProvider('copilot');
        seen.push(other.model);
        return seen;''', models=MODELS)
    assert out == [
        'Copilot，M，high', ['Copilot', 'X'],
        ['claude', 'opus', 'low'], [['Claude', ['sonnet', 'opus']]],
        ['copilot', 'x-2', None],
        [{'backend': 'claude', 'model': 'opus'}, {'effort': 'none'}, {'backend': 'copilot', 'model': 'x-2'}],
        ['', '目前不支援圖片'], ['copilot', 'm', 'high'], None, 'm']


def test_every_page_with_a_model_has_the_three_selects(client, converted):
    def selects(html):
        return re.findall(r'<select id="(\w+)-(provider|model|effort)"', html)
    three = ['provider', 'model', 'effort']
    roles = [(role, x) for role in ('rebuild', 'check') for x in three]
    translation = [('translation', x) for x in three]
    # the EPUB's, then the PDF's options
    assert selects(_html(client, '/new')) == translation * 2 + roles
    assert selects(_html(client, PAGE)) == translation + roles


def test_generate_warns_of_failed_pages_and_sends_the_model(script):
    data = {**CONVERSION, 'stage': 'review', 'task': {**CONVERSION['task'], 'state': 'completed', 'todo': []},
            'pages': [{'n': 1, 'status': 'ok'}, {'n': 2, 'status': 'failed'}]}
    code = START + "c.choice.effort = 'high'; await c.generate(); return [h.confirms(), h.sent, window.location.href];"
    assert script(code, data=data, models=MODELS, confirm=False) == [1, [], 'here']
    assert script(code, data=data, models=MODELS, replies=[[200, {'translation': {'state': 'running'}}]]) == [
        1, [['POST', '/api/generate', {'start_translation': True, 'translation': {
            'backend': 'copilot', 'model': 'm', 'effort': 'high'}}]], '/project/book/translation']


REVIEW = {'n': 2, 'status': 'disputed', 'xhtml': '<p>a</p>', 'html': '<p>a</p>', 'issues': [], 'fixed': False,
          'flagged': [2, 5], 'prev_flagged': None, 'next_flagged': 5, 'stage': 'review', 'locked': False,
          'task': {'state': 'idle', 'ending': False, 'todo': [], 'error': None}}
REVIEW_START = "const c = h.component(h.pageReview('/api', '/page/', '/all', h.input.data)); c.init();"


def test_refused_edit_keeps_the_text_and_warns_on_leaving(script):
    out = script(REVIEW_START + '''
        const leave = () => { const e = {preventDefault() { this.warned = true; }}; h.listeners.beforeunload(e); return !!e.warned; };
        const seen = [leave()];
        c.text = '<p>b';
        await c.save();
        seen.push(c.text, c.dirty(), c.problems, leave());
        c.text = '<p>b</p>';
        const saving = c.save();
        c.text = '<p>bc</p>';   // typed while it is saved
        await saving;
        return [...seen, c.text, c.stored, c.dirty(), c.error];''', data=REVIEW, replies=[
        [422, {'error': 'E', 'problems': ['not well-formed XML (x)']}],
        [200, {**REVIEW, 'status': 'edited', 'xhtml': '<p>b</p>'}]])
    assert out == [False, '<p>b', True, ['not well-formed XML (x)'], True, '<p>bc</p>', '<p>b</p>', True, '']


def test_redo_shows_the_page_once_it_is_done(script):
    running = {**REVIEW['task'], 'state': 'running'}
    out = script(REVIEW_START + '''
        c.note = ' watch the digits ';
        await c.redo();
        const seen = [c.statusText(), c.readOnly()];
        h.sources[0].send('snapshot', {task: h.input.running});
        h.sources[0].send('page', {n: 4, status: 'ok'});
        seen.push(c.statusText());
        h.sources[0].send('page', {n: 2, status: 'ok'});
        await h.settle();
        seen.push(c.statusText(), c.text, c.readOnly());
        h.sources[0].send('state', {...h.input.running, state: 'completed'});
        await h.settle();
        return [...seen, c.readOnly(), h.sent.slice(0, 2)];''', data=REVIEW, running=running, replies=[
        [200, {'task': running}], [200, {**REVIEW, 'status': 'ok', 'xhtml': '<p>new</p>', 'task': running}],
        [200, {**REVIEW, 'status': 'ok', 'xhtml': '<p>new</p>'}]])
    assert out == ['重做中', True, '重做中', '通過', '<p>new</p>', True, False,
                   [['POST', '/api/pages/2/redo', {'note': 'watch the digits'}], ['GET', '/api/pages/2', None]]]


def test_a_failed_redo_is_shown_on_an_approved_page(script):
    issues = [pf.ISSUE_2, {'kind': 'redo_failed', 'found': '', 'expected': '', 'where': 'rebuild calls failed'}]
    code = REVIEW_START + "return [c.redoFailed(), c.reasons().map(r => [r.title, r.detail])];"
    assert script(code, data={**REVIEW, 'status': 'approved', 'issues': issues}) == [
        True, [['重做沒有成功，保留了原本的內容', '模型沒有回應']]]
    assert script(code, data={**REVIEW, 'status': 'approved', 'issues': issues[:1]})[0] is False
    assert len(script(code, data={**REVIEW, 'issues': issues})[1]) == 2   # a disputed page: every reason


def test_an_approved_page_can_be_approved_again_when_its_redo_waits(script, client, converted):
    page = {**REVIEW, 'status': 'approved', 'redo_waiting': False}
    code = REVIEW_START + 'return c.approved();'
    assert [script(code, data=page), script(code, data={**page, 'redo_waiting': True})] == [True, False]
    assert 'approve()" :disabled="busy || running() || approved()"' in _html(client, PAGE + '/page/2')


def test_structure_is_read_only_while_a_conversion_runs(script, client, backend, converted):
    running = {**REVIEW['task'], 'state': 'running'}
    out = script('''
        const c = h.component(h.structureEditor('/api', h.input.data, '/all'));
        c.init();
        const seen = [c.running()];
        await c.save();
        h.sources[0].send('state', {...h.input.data.task, state: 'paused', ending: true});
        seen.push(c.running(), window.location.href);
        h.sources[0].send('state', {...h.input.data.task, state: 'paused', ending: false});
        return [...seen, h.sent.length, window.location.href];''',
        data={'entries': [], 'stage': 'converting', 'task': running})
    assert out == [True, True, 'here', 0, 'reloaded']

    fake = backend(HeldBackend({2}))
    client.post(f'{API}/pages/2/redo', json={})
    assert fake.held.wait(WAIT)
    html = _html(client, PAGE + '/structure')
    assert _data(html, 'structureData')['task']['state'] == 'running'
    assert '<fieldset class="structure" :disabled="running()">' in html and '轉換正在進行，現在只能看' in html
    client.post(f'{API}/pause')
    _ended(converted)


def test_redo_asks_before_an_unsaved_edit_is_given_up(script):
    assert script(REVIEW_START + "c.text = 'x'; await c.redo(); return [c.text, h.sent, h.confirms()];",
                  data=REVIEW, confirm=False) == ['x', [], 1]


def test_approve_goes_to_the_next_page_that_waits(script):
    code = REVIEW_START + 'await c.approve(); return window.location.href;'
    assert script(code, data=REVIEW, replies=[[200, REVIEW]]) == '/page/5'
    assert script(code, data=REVIEW, replies=[[200, {**REVIEW, 'next_flagged': None}]]) == '/all'


def test_structure_editor(script):
    entry = {'level': 2, 'label': '', 'title': 'One', 'printed_page': None, 'pdf_page': 2}
    out = script('''
        document.getElementById = () => ({focus() {}});
        const c = h.component(h.structureEditor('/api', h.input.data, '/all'));
        c.init();
        const seen = [c.dirty()];
        c.add(0);
        Object.assign(c.rows[1], {title: 'Two', pdf_page: '4'});
        await c.save();
        seen.push(c.done, c.dirty(), h.sent[0][2].entries);
        c.remove(0);
        return [...seen, c.dirty()];''', data={'entries': [entry], 'stage': 'review', 'task': REVIEW['task']},
        replies=[[200, {'entries': [], 'stage': 'converting', 'task': REVIEW['task']}]])
    assert out == [False, 'stale', False, [
        {**entry, 'printed_page': ''},
        {'level': 2, 'label': '', 'title': 'Two', 'printed_page': '', 'pdf_page': 4}], True]
