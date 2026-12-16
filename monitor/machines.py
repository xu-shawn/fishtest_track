"""Who runs fishtest's workers, and how fast they are.

The JSON API does not say which user runs each worker. Two places do:

- the MCP endpoint's `list_active_workers` tool, which needs an API token (a read
  token is enough; see FISHTEST_API_TOKEN in fishtest.py), and
- the /tests/machines page, which sits behind fishtest's proof-of-work check: the
  server sends a challenge, and a client proves it spent some CPU by finding a nonce
  for which SHA-256("<challenge>:<nonce>") starts with `bits` zero bits (22 at the
  moment, about 4 million hashes on average).

With a token the workers come from the MCP endpoint and the check never comes up. The
page is read without one, or when the endpoint fails. The check is then solved by
pow.c, built with the system C compiler the first time it is needed (about 35 million
hashes a second on one core with the SHA extensions), or by hashlib on all cores when
there is no compiler.
"""

from __future__ import annotations

import contextlib
import functools
import hashlib
import os
import platform
import re
import shutil
import subprocess
import time
from collections import defaultdict
from dataclasses import dataclass
from html.parser import HTMLParser
from multiprocessing import Pool
from pathlib import Path

from .fishtest import FetchError, api_token, call_tool, fetch

PATH = "/tests/machines"
COOKIE = "__Host-fishtest-ac"
PAGE_SIZE = 500  # fishtest's MACHINES_PAGE_SIZE
MAX_PAGES = 4
MCP_PAGE_SIZE = 100  # rows list_active_workers returns a page
MCP_MAX_PAGES = 50
MCP_RETRY_DELAY = 10  # seconds
SOLVE_TIME_LIMIT = 300  # seconds
SOLVER_SOURCE = Path(__file__).with_name("pow.c")
_CHUNK = 1_000_000  # nonces per hashlib work unit, about half a second on one core

_CHALLENGE = re.compile(
    r'var challenge="([0-9a-f]+)",bits=(\d+);\s*var slot="(\d+)",cap=(\d+);'
)
_RUN_ID = re.compile(r"/tests/view/([0-9a-f]{24})")


@dataclass
class Worker:
    username: str
    cores: int
    run: str  # id of the test the worker is playing games for
    key: str = ""  # the worker's short id or name, only used to drop duplicates
    arch: str = ""  # Stockfish build the worker uses, e.g. x86-64-avx512
    compiler: str = ""  # e.g. g++ 16.2.0
    # The whole worker's speed: cores x fishtest's MNps per core. None while fishtest has not
    # measured it yet (it shows 0, e.g. right after the worker restarts).
    mnps: float | None = None


# ---------------------------------------------------------------- proof of work

def _meets(digest: bytes, bits: int) -> bool:
    return int.from_bytes(digest[:8], "big") >> (64 - bits) == 0


def _cpus() -> int:
    try:
        return len(os.sched_getaffinity(0))
    except AttributeError:  # not on Linux
        return os.cpu_count() or 1


@functools.cache
def native_solver() -> Path | None:
    """pow.c built for this machine, compiled the first time and kept in the user's cache
    directory; None when it cannot be built."""
    source = SOLVER_SOURCE.read_bytes()
    tag = hashlib.sha256(source + platform.machine().encode()).hexdigest()[:12]
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "fishtest_track"
    binary = cache / f"pow-{tag}"
    if os.access(binary, os.X_OK):
        return binary
    compiler = (os.environ.get("CC") or shutil.which("cc") or shutil.which("gcc")
                or shutil.which("clang"))
    if not compiler:
        print("note: no C compiler, so the proof of work is solved with hashlib")
        return None
    temporary = binary.with_name(f"{binary.name}.{os.getpid()}.tmp")
    try:
        cache.mkdir(parents=True, exist_ok=True)
        subprocess.run([compiler, "-O3", "-pthread", "-o", str(temporary), str(SOLVER_SOURCE)],
                       check=True, capture_output=True, timeout=120)
        os.replace(temporary, binary)
    except (OSError, subprocess.SubprocessError) as e:
        temporary.unlink(missing_ok=True)
        output = getattr(e, "stderr", None) or b""
        detail = output.decode("utf-8", "replace").strip().splitlines()[-1:] or [str(e)]
        print(f"note: could not build {SOLVER_SOURCE.name} ({detail[0]}), so the proof of "
              "work is solved with hashlib")
        return None
    for old in cache.glob("pow-*"):  # builds of earlier versions of pow.c
        if old != binary and not old.name.endswith(".tmp"):
            old.unlink(missing_ok=True)
    return binary


def _solve_native(binary: Path, challenge: str, bits: int, cap: int,
                  time_limit: float) -> int | None:
    """The nonce pow.c finds, or None if it cannot run or its answer does not pass (then
    hashlib takes over)."""
    try:
        done = subprocess.run([str(binary), challenge, str(bits), str(cap), str(_cpus())],
                              capture_output=True, text=True, timeout=time_limit)
    except subprocess.TimeoutExpired as e:
        raise FetchError(f"proof of work not solved within {time_limit:.0f} s") from e
    except OSError as e:
        print(f"warning: {binary.name} did not run ({e}); solving with hashlib")
        return None
    if done.returncode == 1 and not done.stdout.strip():
        raise FetchError("proof of work has no solution")
    try:
        nonce = int(done.stdout)
    except ValueError:
        print(f"warning: {binary.name} failed (exit {done.returncode}); solving with hashlib")
        return None
    if not (0 <= nonce < cap and _meets(hashlib.sha256(f"{challenge}:{nonce}".encode()).digest(),
                                        bits)):
        print(f"warning: {binary.name} answered {nonce}, which does not pass; solving with hashlib")
        return None
    return nonce


_TAILS = [b"%03d" % i for i in range(1000)]


def _scan(job: tuple[str, int, int, int]) -> int | None:
    """The first nonce in [start, start + count) that passes, by hashlib. From 1000 up,
    nonces come in runs of 1000 that share all but their last three digits, and each run
    hashes its shared digits once."""
    challenge, bits, start, count = job
    limit = (1 << (256 - bits)).to_bytes(32, "big")  # digests below it start with `bits` zeros
    prefix = hashlib.sha256(f"{challenge}:".encode())
    end = start + count
    for nonce in range(start, min(end, 1000)):
        h = prefix.copy()
        h.update(b"%d" % nonce)
        if h.digest() < limit:
            return nonce
    nonce = max(start, 1000)
    while nonce < end:
        high, low = divmod(nonce, 1000)
        shared = prefix.copy()
        shared.update(b"%d" % high)
        copy = shared.copy
        for i in range(low, min(1000, end - high * 1000)):
            h = copy()
            h.update(_TAILS[i])
            if h.digest() < limit:
                return high * 1000 + i
        nonce = (high + 1) * 1000
    return None


def _solve_hashlib(challenge: str, bits: int, cap: int, time_limit: float) -> int:
    deadline = time.monotonic() + time_limit
    jobs = ((challenge, bits, start, min(_CHUNK, cap - start)) for start in range(0, cap, _CHUNK))
    cpus = _cpus()
    with contextlib.ExitStack() as stack:
        # On one core a pool would only add a copy of this process.
        results = (stack.enter_context(Pool(cpus)).imap_unordered(_scan, jobs) if cpus > 1
                   else map(_scan, jobs))
        for nonce in results:
            if nonce is not None:
                return nonce
            if time.monotonic() > deadline:
                raise FetchError(f"proof of work not solved within {time_limit:.0f} s")
    raise FetchError("proof of work has no solution")


def solve_with(challenge: str, bits: int, cap: int,
               time_limit: float = SOLVE_TIME_LIMIT) -> tuple[int, str]:
    """A nonce below `cap` whose hash has `bits` leading zero bits, and what found it."""
    if not 0 < bits <= 64:
        raise FetchError(f"unsupported proof-of-work difficulty ({bits} bits)")
    binary = native_solver()
    if binary is not None:
        nonce = _solve_native(binary, challenge, bits, cap, time_limit)
        if nonce is not None:
            return nonce, "pow.c"
    return _solve_hashlib(challenge, bits, cap, time_limit), "hashlib"


def solve(challenge: str, bits: int, cap: int, time_limit: float = SOLVE_TIME_LIMIT) -> int:
    """Find a nonce below `cap` whose hash has `bits` leading zero bits."""
    return solve_with(challenge, bits, cap, time_limit)[0]


def _page(path: str, cookie: str | None) -> str:
    body, _, _ = fetch(path, timeout=60, cookie=cookie)
    return body.decode("utf-8", "replace")


def _pass_check(page: str) -> str | None:
    """If `page` is the proof-of-work check, solve it and return the cookie."""
    m = _CHALLENGE.search(page)
    if not m:
        return None
    challenge, bits, slot, cap = m.group(1), int(m.group(2)), m.group(3), int(m.group(4))
    started = time.monotonic()
    nonce, solver = solve_with(challenge, bits, cap)
    print(f"proof of work: {bits} bits solved in {time.monotonic() - started:.2f} s ({solver})")
    return f"{COOKIE}={slot}.{nonce}"


# ---------------------------------------------------------------- parsing

class _MachineRows(HTMLParser):
    """Collects the cells of each row in the machines table body."""

    def __init__(self) -> None:
        super().__init__()
        self.rows: list[list[dict[str, str]]] = []
        self._row: list[dict[str, str]] | None = None
        self._cell: dict[str, str] | None = None
        self._in_body = False

    def handle_starttag(self, tag, attrs):
        if tag == "tbody":
            self._in_body = True
        elif tag == "tr" and self._in_body:
            self._row = []
        elif tag == "td" and self._row is not None:
            self._cell = {"text": "", "href": ""}
        elif tag == "a" and self._cell is not None:
            self._cell["href"] = dict(attrs).get("href") or ""

    def handle_endtag(self, tag):
        if tag == "td" and self._cell is not None and self._row is not None:
            self._row.append(self._cell)
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None
        elif tag == "tbody":
            self._in_body = False

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"] += data


def parse_workers(page: str) -> list[Worker]:
    """Workers from the machines table: username, cores and current test.

    Columns follow fishtest's machines_fragment template: username, cores
    (after a country flag), worker, MNps (per core), memory, system, arch,
    compiler, python, worker version, run/task, last active.
    """
    parser = _MachineRows()
    parser.feed(page)
    workers = []
    for row in parser.rows:
        if len(row) < 11:
            continue  # e.g. the "No machines running" row
        cores = row[1]["text"].strip()
        run = _RUN_ID.search(row[10]["href"])
        if not cores.isdigit():
            raise FetchError(f"unexpected machines table layout (cores cell {cores!r})")
        try:
            per_core = float(row[3]["text"].strip())
        except ValueError:
            per_core = 0.0
        workers.append(Worker(row[0]["text"].strip(), int(cores), run.group(1) if run else "",
                              row[2]["text"].strip(), row[6]["text"].strip(),
                              " ".join(row[7]["text"].split()),
                              int(cores) * per_core if per_core > 0 else None))
    if not workers and "No machines running" not in page:
        raise FetchError("machines table not found")
    return workers


def fill_unmeasured(workers: list[Worker]) -> int:
    """Give each worker whose speed is not measured yet the average speed per core of the
    same user's measured workers (usually identical machines), or of all measured workers
    if the user has none, so a restart does not read as a drop in speed. Returns how many
    workers were filled in."""
    def per_core(group: list[Worker]) -> float | None:
        cores = sum(w.cores for w in group if w.mnps is not None)
        return sum(w.mnps for w in group if w.mnps is not None) / cores if cores else None

    overall = per_core(workers)
    by_user: dict[str, list[Worker]] = defaultdict(list)
    for w in workers:
        by_user[w.username].append(w)
    filled = 0
    for group in by_user.values():
        rate = per_core(group) or overall
        for w in group:
            if w.mnps is None and rate is not None:
                w.mnps = w.cores * rate
                filled += 1
    return filled


def worker_from_mcp(row: dict) -> Worker:
    """A worker from a list_active_workers row, with the values the machines page shows."""
    try:
        cores = int(row["cores"])
        nps = float(row.get("nps") or 0)  # per core
        username = str(row["username"])
    except (KeyError, TypeError, ValueError) as e:
        raise FetchError(f"unexpected worker row from the MCP endpoint ({e!r})") from e
    compiler = " ".join(f"{row.get('compiler', 'g++')} {row.get('compiler_version', '')}".split())
    return Worker(username, cores, str(row.get("run_id", "")), str(row.get("name", "")),
                  str(row.get("arch", "")), compiler, cores * nps / 1e6 if nps > 0 else None)


def _list_active_workers(page: int) -> dict:
    try:
        return call_tool("list_active_workers", {"page": page})
    except FetchError:
        time.sleep(MCP_RETRY_DELAY)  # one retry, so a single blip does not cost the page check
        return call_tool("list_active_workers", {"page": page})


def fetch_workers_mcp() -> list[Worker]:
    """Every active worker, from the MCP endpoint. Its rows (one per task a worker plays) are
    sorted by their last update, so a row that updates while the pages are read can move to
    a page already read and push another out of reach; when the rows read fall short of the
    total, they are read again."""
    rows: dict[tuple, dict] = {}
    for _ in range(3):
        rows, total, page = {}, 0, 1
        while True:
            data = _list_active_workers(page)
            batch, total = data.get("workers"), data.get("total")
            if not isinstance(batch, list) or not isinstance(total, int):
                raise FetchError("unexpected list_active_workers result")
            for row in batch:
                if isinstance(row, dict):
                    rows[(row.get("name"), row.get("run_id"), row.get("task_id"))] = row
            if not batch or page * MCP_PAGE_SIZE >= total or page >= MCP_MAX_PAGES:
                break
            page += 1
        if len(rows) >= total:
            break
    unique = {}
    for row in rows.values():
        worker = worker_from_mcp(row)
        unique[worker.key or id(worker)] = worker  # a worker playing two tasks counts once
    return list(unique.values())


def fetch_workers_page() -> list[Worker]:
    """Every active worker, from the machines page, passing the proof-of-work check if it is
    shown. A rejected answer is retried with the new challenge; it happens now and then."""
    page = _page(PATH, None)
    cookie = None
    for _ in range(3):
        if not _CHALLENGE.search(page):
            break
        cookie = _pass_check(page)
        page = _page(PATH, cookie)
    else:
        if _CHALLENGE.search(page):
            raise FetchError("proof-of-work check not accepted")
    workers = parse_workers(page)
    page_number = 1
    while len(workers) == PAGE_SIZE * page_number and page_number < MAX_PAGES:
        page_number += 1
        workers += parse_workers(_page(f"{PATH}?page={page_number}", cookie))
    # fishtest clamps out-of-range pages to the last one, so drop repeats.
    unique = {(w.key or id(w)): w for w in workers}
    return list(unique.values())


def fetch_workers() -> list[Worker]:
    """Every active worker: from the MCP endpoint when an API token is set, otherwise (or
    when the endpoint fails) from the machines page."""
    if api_token():
        try:
            return fetch_workers_mcp()
        except FetchError as e:
            print(f"warning: could not list workers through the MCP endpoint ({e}); "
                  "reading the machines page instead")
    return fetch_workers_page()
