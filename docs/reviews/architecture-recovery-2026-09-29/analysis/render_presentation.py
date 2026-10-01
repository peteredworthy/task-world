"""Render both browser entry points from the same cached report snapshot."""
from __future__ import annotations

import json
from pathlib import Path


OUT = Path(__file__).resolve().parent


def render(report: dict) -> None:
    template = (OUT / 'presentation.html.in').read_text()
    if template.count('__REPORT_DATA__') != 1:
        raise ValueError('Presentation source must have exactly one data slot')
    serialized = json.dumps(report, ensure_ascii=False, separators=(',', ':'))
    serialized = serialized.replace('<', '\\u003c').replace('\u2028', '\\u2028').replace('\u2029', '\\u2029')
    html = template.replace('__REPORT_DATA__', serialized)
    for filename in ('architecture-recovery.html', 'presentation.template.html'):
        (OUT.parent / filename).write_text(html)


if __name__ == '__main__':
    render(json.loads((OUT / 'report.json').read_text()))
    print('Both HTML entry points rendered from the cached report.')
