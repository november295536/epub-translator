"""Background task of a PDF project's conversion stage (src/pdf/project.py):
one per project, in the server process; it goes on when the page is closed.
The pipeline has its own workers and rate-limit waits, so the task is one
thread around `project.convert`. A pause cancels that run (pages done are
kept) and a start runs it again, which resumes; after a server restart
there is no task and the stage still says `converting`."""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field

from src.core.project import ProjectLockedError, project_mutex
from src.llm import CancelledError
from src.pdf import project as pdf_project
from src.pdf.calls import RunStopped
from src.web.tasks import STOP_WAIT_SECONDS, EventBroadcaster, TaskManager

logger = logging.getLogger(__name__)

IDLE = {'state': 'idle', 'ending': False, 'error': None, 'resume_in': None, 'step': None,
        'message': None, 'todo': []}


@dataclass
class ConversionTask:
    project_name: str
    projects_dir: str
    state: str = 'running'          # running/paused/completed/failed
    error: str | None = None
    step: str | None = None         # probe/extract/structure/pages/generate/translate
    message: str | None = None      # what the step is doing, or what the end needs
    todo: list = field(default_factory=list)   # the pages this run still has to convert
    resume_at: float | None = None  # end of a rate-limit wait (time.monotonic)
    # The pages are done and the end (generate, start of the translation)
    # goes on: no pause any more
    finishing: bool = False
    cancel: threading.Event = field(default_factory=threading.Event, repr=False)
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    progress: EventBroadcaster = field(default_factory=EventBroadcaster, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    @property
    def project_dir(self) -> str:
        return os.path.join(self.projects_dir, self.project_name)

    def view(self) -> dict:
        """The task as the API gives it. `ending`: paused, but the calls in
        flight (or the extract step) have not ended yet."""
        with self._lock:
            wait = None if self.resume_at is None else self.resume_at - time.monotonic()
            return {'state': self.state, 'ending': self.state == 'paused' and not self.done.is_set(),
                    'error': self.error, 'resume_in': round(wait, 1) if wait and wait > 0 else None,
                    'step': self.step, 'message': self.message, 'todo': list(self.todo)}

    def _publish(self) -> None:
        self.progress.put({'event': 'state', 'data': self.view()})

    def _publish_step(self) -> None:
        self.progress.put({'event': 'step', 'data': {'step': self.step, 'message': self.message,
                                                     'todo': list(self.todo)}})

    def observe(self, event: str, data: dict) -> None:
        """What the pipeline tells (from its threads)."""
        with self._lock:
            if event == 'step':
                self.step, self.message, self.todo = data['step'], None, list(data.get('todo') or [])
                self._publish_step()
            elif event == 'page':
                if data['n'] in self.todo:
                    self.todo.remove(data['n'])
                self.progress.put({'event': 'page', 'data': data})
            elif event == 'rate_limit':
                self.resume_at = max(self.resume_at or 0, time.monotonic() + data['resume_in'])
                self._publish()

    def say(self, message: str) -> None:
        """A progress line of the pipeline; the `page` events tell the pages."""
        with self._lock:
            if self.step != 'pages':
                self.message = message
                self._publish_step()

    def pause(self) -> bool:
        """Cancel the run; True also when it is paused already. False when
        there is nothing to pause (ended, or `finishing`)."""
        with self._lock:
            if self.state == 'paused':
                return True
            if self.state != 'running' or self.finishing:
                return False
            self.state = 'paused'
            self.resume_at = None
            self.cancel.set()
            self._publish()
        return True

    def end(self, state: str, error: str | None = None, message: str | None = None) -> None:
        with self._lock:
            self.state, self.error, self.message = state, error, message
            self.resume_at, self.todo = None, []
            self.done.set()
            self._publish()


class ConversionManager:
    """The conversion tasks of the server, by project directory."""

    def __init__(self):
        self._tasks: dict[str, ConversionTask] = {}
        self._exit_hook = False

    def get(self, project_dir: str) -> ConversionTask | None:
        return self._tasks.get(os.path.realpath(project_dir))

    def view(self, project_dir: str) -> dict:
        task = self.get(project_dir)
        return task.view() if task else dict(IDLE)

    def active(self, project_dir: str) -> bool:
        """True until the task's thread is through with the project."""
        task = self.get(project_dir)
        return task is not None and not task.done.is_set()

    def forget(self, project_dir: str) -> None:
        self._tasks.pop(os.path.realpath(project_dir), None)

    def start(self, project_name: str, projects_dir: str, *, redo: set[int] | frozenset = frozenset(),
              note: str | None = None, overrides: dict | None = None,
              after: str | None = None, translation: dict | None = None) -> ConversionTask:
        """Start (or resume) the conversion in a thread. Refusals come here,
        before anything runs: ProjectLockedError (also: running already),
        ConversionLockedError, PdfProjectError, SettingError."""
        task = ConversionTask(project_name, projects_dir)
        old = self.get(task.project_dir)
        if old is not None and old.state == 'paused':
            old.done.wait(STOP_WAIT_SECONDS)   # its cancelled calls end first
            if not old.done.is_set():
                raise ProjectLockedError('上一次轉換仍在結束中，請稍候再繼續')
        # Under the mutex until the task is registered: a delete sees it
        with project_mutex(task.project_dir):
            if self.active(task.project_dir):
                raise ProjectLockedError('轉換已在進行中')
            pdf_project.check_convert(task.project_dir, redo=redo, note=note, overrides=overrides,
                                      translation=translation, busy=translating(project_name))
            self._cancel_at_exit()
            threading.Thread(target=self._run, args=(task, redo, note, overrides, after, translation),
                             daemon=True).start()
            self._tasks[os.path.realpath(task.project_dir)] = task
        return task

    def _cancel_at_exit(self) -> None:
        """At interpreter exit the runs are cancelled before the exit waits
        for their worker threads (a rate-limit wait would hold it)."""
        if not self._exit_hook:
            self._exit_hook = True
            threading._register_atexit(lambda: [t.cancel.set() for t in self._tasks.values()])

    def _run(self, task: ConversionTask, redo, note, overrides, after, translation) -> None:
        end = ('failed', '轉換意外中止')
        project_dir, busy = task.project_dir, translating(task.project_name)
        logger.info('PDF 轉換開始: %s', task.project_name)
        try:
            result = pdf_project.convert(project_dir, redo=redo, note=note, overrides=overrides, after=after,
                                         translation=translation, progress=task.say, busy=busy, cancel=task.cancel, observe=task.observe)
            translate = pdf_project.read_state(project_dir).get('after') == 'translate'
            with task._lock:
                if translate and task.cancel.is_set():
                    raise CancelledError('paused')   # before the step that locks the pages
                task.finishing = True
            if translate:
                task.observe('step', {'step': 'generate'})
                pdf_project.generate(project_dir, task.say, busy)
                task.observe('step', {'step': 'translate'})
                TaskManager().start_translation(task.project_name, task.projects_dir,
                                                num_workers=conversion_workers(project_dir))
            failed = result.pages.get('failed')
            end = ('completed', None, f'{failed} 頁轉換失敗，請先重做或編輯' if failed else None)
        except CancelledError:
            end = ('paused',)
        except RunStopped as e:   # expired login / backend unavailable: the user resumes
            end = ('paused', str(e))
        except Exception as e:  # noqa: BLE001 - told on the page
            logger.exception('PDF 轉換失敗: %s', task.project_name)
            end = ('failed', str(e) or type(e).__name__)
        finally:
            logger.info('PDF 轉換結束: %s（%s）', task.project_name, end[0])
            task.end(*end)


conversions = ConversionManager()


def translating(project_name: str):
    """The `busy` check of the conversion operations: a translation task of
    the project is active."""
    return lambda: TaskManager().task_active(project_name)


def conversion_workers(project_dir: str) -> int:
    return (pdf_project.work_dir(project_dir).read_json('settings.json') or {}).get('workers') or 1


def project_kind(project_name: str, project_dir: str) -> dict:
    """What the project list and the project pages need to know of the
    conversion stage: `kind` (`epub`/`pdf`) and, for a PDF, its `stage`,
    `locked` (translation started) and the page counts."""
    if not pdf_project.is_pdf_project(project_dir):
        return {'kind': 'epub', 'stage': None, 'locked': False, 'conversion': None}
    info = pdf_project.status(project_dir)
    counts = status_counts(info)
    return {
        'kind': 'pdf',
        'stage': info['stage'],
        'locked': info['translation_started'] or TaskManager().task_active(project_name),
        'conversion': {
            'state': conversions.view(project_dir)['state'],
            'pages': len(info['statuses']),
            'done': len(info['statuses']) - counts.get('pending', 0),
            'counts': counts,
            'redo': len(info['redo']),
            'flagged': len(info['disputed']) + len(info['failed']),
        },
    }


def status_counts(info: dict) -> dict:
    counts: dict = {}
    for status in info['statuses'].values():
        counts[status] = counts.get(status, 0) + 1
    return counts
