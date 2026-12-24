"""The work directory of one PDF conversion: every intermediate result is a
file here (plan/05-pdf2epub.md section 2). Independent of where it lives:
PR 1 uses `pdf-work/<name>/`, a project keeps it in `conversion/`."""

from __future__ import annotations

import json
import os
import tempfile


class WorkDir:
    def __init__(self, path: str, source_pdf: str | None = None):
        """`source_pdf`: where the PDF copy lives when not in the work
        directory (a project keeps it as `<project>/source.pdf`)."""
        self.path = os.path.abspath(path)
        self._source_pdf = os.path.abspath(source_pdf) if source_pdf else None

    def file(self, *parts: str) -> str:
        return os.path.join(self.path, *parts)

    @property
    def source_pdf(self) -> str:
        return self._source_pdf or self.file('source.pdf')

    @property
    def events(self) -> str:
        return self.file('events.jsonl')

    @property
    def report(self) -> str:
        return self.file('report.html')

    def page_png(self, page: int) -> str:
        return self.file('pages', f'{page:04d}.png')

    def page_json(self, page: int) -> str:
        return self.file('pages', f'{page:04d}.json')

    def ensure(self) -> None:
        os.makedirs(self.file('pages'), exist_ok=True)
        os.makedirs(self.file('images'), exist_ok=True)

    def exists(self, name: str) -> bool:
        return os.path.exists(self.file(name))

    def read_json(self, name: str, default=None):
        """A JSON file of the work directory (`name` relative to it); `default`
        when it does not exist."""
        path = self.file(name)
        if not os.path.exists(path):
            return default
        with open(path, encoding='utf-8') as f:
            return json.load(f)

    def write_json(self, name: str, data) -> None:
        write_bytes(self.file(name), (json.dumps(data, ensure_ascii=False, indent=1) + '\n').encode('utf-8'))

    def read_page(self, page: int) -> dict | None:
        return self.read_json(os.path.join('pages', f'{page:04d}.json'))

    def write_page(self, page: int, data: dict) -> None:
        self.write_json(os.path.join('pages', f'{page:04d}.json'), data)


def write_bytes(path: str, data: bytes) -> None:
    """Write a file atomically (temp file in the same directory, then rename)."""
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.tmp-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
