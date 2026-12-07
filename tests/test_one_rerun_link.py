"""A run page offers one "run again with these settings" link (2026-12-07).

The results partials each added their own "Run again with different
parameters" link on top of the run page's "Clone to new run", so a finished
run showed the same clone_from URL two or three times. The run page's
action bar now carries the only one; a failed or timed-out run shows its
retry button instead.
"""

from __future__ import annotations

import re
from unittest.mock import patch

import pytest

from shared.jobs import ToolJob
from tests.test_jobs_history import _get
from tests.test_jobs_list_columns import NOW, _iso, client  # noqa: F401
from tests.test_worked_examples import (  # noqa: F401
    _GENERIC_RESULT, _PAYLOAD_SHAPES, _render_partial, tools_app,
)

_CLONE_HREF = re.compile(r'href="[^"]*clone_from=[^"]*"')


def test_no_results_partial_emits_its_own_clone_link(tools_app):  # noqa: F811
    flask_app, slugs = tools_app
    leaks = {
        (slug, shape)
        for slug in slugs
        for shape, result in _PAYLOAD_SHAPES.items()
        if _CLONE_HREF.search(_render_partial(
            flask_app, slug, job_id="real-job-123", example=False,
            result=result,
        ))
    }
    assert not leaks, f"results partials still emit a clone link: {sorted(leaks)}"


def _page(client, status):  # noqa: F811
    job = ToolJob.from_row({
        "id": "j-1", "user_id": "u-1", "tool": "bindcraft", "preset": "pilot",
        "status": status, "inputs": {}, "job_token": "t",
        "created_at": _iso(NOW), "result": _GENERIC_RESULT,
    })
    with patch("blueprints.jobs.get_job", return_value=job):
        return _get(client, "/jobs/j-1", [job])[0].get_data(as_text=True)


@pytest.mark.parametrize("status", ["succeeded", "failed", "timeout", "running"])
def test_the_run_page_has_exactly_one_clone_link(client, status):  # noqa: F811
    html = _page(client, status)
    assert len(_CLONE_HREF.findall(html)) == 1, status
    assert re.search(r'href="/tools/bindcraft"[^>]*>New run</a>', html)
    if status in ("failed", "timeout"):
        assert "data-retry-link" in html and "data-clone-link" not in html
    else:
        assert re.search(r"data-clone-link>Run again with these settings</a>", html)
