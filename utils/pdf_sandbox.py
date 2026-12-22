"""Read a PDF in a separate process with a memory limit and a time limit.

A PDF is compressed, so a small file can unpack into gigabytes: a 184 KB one took the whole
server down (tests/test_adversarial.py makes it). No check on the file's size, pages or text
can come first, because finding the text is what fills the memory. In here only this process
runs out, and the upload is refused.

The server calls read_pdf(). The rest of the file runs in the other process, which gets the
file on stdin, answers in JSON on stdout, and is not given the server's keys.
"""

import json
import os
import subprocess
import sys
import threading
from dataclasses import asdict
from pathlib import Path

try:
    from utils.pdf_parser import ExtractedPage, ExtractedPaper, PDFRejected, extract_text
except ImportError:  # run as a script: only this folder is on the path
    from pdf_parser import ExtractedPage, ExtractedPaper, PDFRejected, extract_text

MEMORY_MB = 400    # address space, of which Python and PyMuPDF take about 100 before any work
TIMEOUT_S = 60     # generous: the free server has a tenth of a CPU
_one_at_a_time = threading.Lock()  # two at their limit would not fit in 512 MB

TOO_HEAVY = "This PDF takes too much memory or time to read. Try exporting it again, or a smaller file."


def read_pdf(data: bytes, *, max_pages: int, max_chars: int, min_chars: int) -> ExtractedPaper:
    """The paper's text, or PDFRejected."""
    keep = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TEMP", "LD_LIBRARY_PATH") if k in os.environ}
    with _one_at_a_time:
        try:
            done = subprocess.run([sys.executable, str(Path(__file__)), str(max_pages), str(max_chars), str(min_chars)],
                                  input=data, capture_output=True, timeout=TIMEOUT_S, env=keep)
        except subprocess.TimeoutExpired:
            raise PDFRejected(422, TOO_HEAVY) from None
    try:
        answer = json.loads(done.stdout)
    except ValueError:  # killed, or crashed inside the PDF library
        raise PDFRejected(422, TOO_HEAVY) from None
    if "refused" in answer:
        raise PDFRejected(*answer["refused"])
    return ExtractedPaper(**{**answer, "pages": [ExtractedPage(**p) for p in answer["pages"]]})


def _limit_memory() -> None:
    try:
        import resource
    except ImportError:
        return  # Windows, for development: only the time limit holds
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_MB * 1024 * 1024,) * 2)
    try:  # if the machine runs out anyway, this process goes first, not the server
        Path("/proc/self/oom_score_adj").write_text("1000")
    except OSError:
        pass


def _main() -> None:
    _limit_memory()
    max_pages, max_chars, min_chars = map(int, sys.argv[1:4])
    try:
        answer = asdict(extract_text(sys.stdin.buffer.read(), max_pages=max_pages,
                                     max_chars=max_chars, min_chars=min_chars))
    except PDFRejected as e:
        answer = {"refused": [e.status_code, e.message]}
    except MemoryError:
        answer = {"refused": [422, TOO_HEAVY]}
    sys.stdout.write(json.dumps(answer))


if __name__ == "__main__":
    _main()
