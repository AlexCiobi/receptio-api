"""The widget must survive an SSE frame split across two network reads.

With the reply chunked server-side after the fact, every frame arrived whole
and the per-read `split('\\n\\n')` never saw a torn one. Real streaming tears
frames all the time; a torn frame was silently dropped, and the visitor read a
sentence with words missing. This runs the widget's parsing loop in Node over
a deliberately torn stream.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WIDGET = Path(__file__).resolve().parent.parent / "app" / "static" / "widget.js"

HARNESS = r"""
const src = require('fs').readFileSync(process.argv[2], 'utf8');
// Lift the pump loop out of the widget: everything between the reader setup
// and the catch, as the browser would run it, against a fake reader.
const start = src.indexOf("var reader = res.body.getReader()");
const end = src.indexOf("}).catch(function () { target.textContent");
const body = src.slice(start, end);
const frames = process.argv[3];
const chunks = JSON.parse(process.argv[4]).map(s => new TextEncoder().encode(s));
let i = 0;
const res = { ok: true, body: { getReader: () => ({ read: async () => i < chunks.length ? { value: chunks[i++], done: false } : { done: true } }) } };
const target = { textContent: '' }; const box = {};
const fn = new Function('res', 'target', 'box', body + "\nreturn new Promise(r => setTimeout(() => r(target.textContent), 50));");
fn(res, target, box).then(t => { process.stdout.write(t); });
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_torn_frames_are_reassembled(tmp_path: Path) -> None:
    stream = (
        'data: {"delta": "Avem loc "}\n\n'
        'data: {"delta": "luni la nouă."}\n\n'
        'data: {"done": true, "escalated": false}\n\n'
    )
    # Tear it at the worst places: inside a JSON string, and inside the "\n\n".
    cut1 = stream.index("luni") - 4
    cut2 = stream.index("done") - 9
    chunks = [stream[:cut1], stream[cut1:cut2], stream[cut2:]]

    harness = tmp_path / "harness.js"
    harness.write_text(HARNESS)
    out = subprocess.run(
        ["node", str(harness), str(WIDGET), "", json.dumps(chunks)],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout == "Avem loc luni la nouă."
