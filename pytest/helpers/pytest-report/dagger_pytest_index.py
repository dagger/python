"""Run one shared pytest command and report every test check that failed.

    python -I dagger_pytest_index.py --report FILE --selection FILE [--filter] \
        -- PYTEST_ARGS

Runs dagger_pytest_report.py beside this file as a child, passing its output
through, then reads the report it wrote into one result per test check.

The selection is a JSON list of {"path", "names"}: the test files of one
project, relative to its root, and the top-level tests of each that are
checks. With --filter, pytest runs only those.

The exit code is 0 only when every check passes; otherwise it is pytest's own,
or 1 when pytest passed, so that the engine does not keep a failed run. A
failed run ends with one line of JSON naming the failed checks:

    {"tests": N, "count": K, "overflow": false, "texts": [...],
     "failed": [{"ranks": [...], "text": [...]}]}

A check's rank is its place among all the selected tests, in byte order of
file then name, so a name never has to be matched. Its message is the texts at
the indices of "text", joined by newlines; checks that share a message share
an entry. The engine keeps only the last 100 KiB of a failed command's output,
so the line is at most 90 KiB: texts are cut to fit, and past what fits even
then, "overflow" says that no check is listed.
"""

import argparse
import json
import os
import selectors
import subprocess
import sys
import time

DIAGNOSTIC_LIMIT = 32 << 10
PRINT_LIMIT = 90 << 10
# How long output is still read after pytest exits, so that a process a test
# left running, which holds the pipes open, does not hold up the run.
DRAIN_SECONDS = 1
# The message of every test -x or --maxfail stopped the session short of. It
# names no test, so that the report carries it once; the check's error names it.
UNREACHED = "did not run: pytest stopped at an earlier failure"


class Tail:
    """The last DIAGNOSTIC_LIMIT characters written, whatever was written."""

    def __init__(self):
        self.data = ""
        self.truncated = False

    def add(self, text):
        if not text:
            return
        self.data += text if text.endswith("\n") else text + "\n"
        if len(self.data) > DIAGNOSTIC_LIMIT:
            self.data = self.data[-DIAGNOSTIC_LIMIT:]
            self.truncated = True

    def __str__(self):
        if self.truncated:
            return "[earlier output omitted; showing diagnostic tail]\n" + self.data
        return self.data


class Test:
    def __init__(self):
        self.observed = False
        self.failed = False
        self.items = set()  # what pytest was to run of it
        self.started = set()
        self.finished = set()
        self.log = Tail()


class File:
    def __init__(self, names):
        self.tests = {name: Test() for name in names}
        self.failed = False  # failed outside every selected test
        self.skipped = False
        self.log = Tail()


def failure_text(event):
    text = event.get("longrepr") or ""
    for title, body in event.get("sections") or []:
        text += "\n" + "-" * 8 + " " + title + " " + "-" * 8 + "\n" + body
    return event["nodeid"] + " " + event.get("when", "collection") + " failed\n" + text


def summarize(events, selections, exit_code, stdout, stderr):
    files = {}
    for s in selections:
        if not s["path"] or s["path"] in files:
            raise ValueError("invalid or duplicate selected file %r" % s["path"])
        if len(set(s["names"])) != len(s["names"]) or not all(s["names"]):
            raise ValueError("invalid or duplicate selected test in %s" % s["path"])
        files[s["path"]] = File(s["names"])

    outside = []
    outside_log = Tail()
    any_failure = False
    stopped = False
    for e in events:
        kind = e.get("type")
        if kind == "finish":
            stopped = bool(e.get("stopped"))
            continue
        f = files.get(e.get("path"))
        t = f.tests.get(e.get("name")) if f is not None else None
        if kind == "items":
            if t is not None:
                t.items.update(e["nodeids"])
            continue
        if kind == "deselected":
            # Left out by the project's own -k, -m or addopts.
            if t is not None:
                t.observed = True
            continue
        failed = e.get("outcome") == "failed"
        any_failure = any_failure or failed
        if kind == "collect":
            if t is not None:
                # A test class that failed to collect.
                t.observed = True
                if failed:
                    t.failed = True
                    t.log.add(failure_text(e))
            elif f is not None and e.get("name") is None:
                if failed:
                    f.failed = True
                    f.log.add(failure_text(e))
                else:
                    f.skipped = True
            elif failed:
                outside.append(e.get("nodeid") or "<session>")
                outside_log.add(failure_text(e))
            continue
        if t is None:
            if failed:
                if f is not None:
                    # A test the discovery missed, in a file it found.
                    f.failed = True
                    f.log.add(failure_text(e))
                else:
                    outside.append(e["nodeid"])
                    outside_log.add(failure_text(e))
            continue
        t.observed = True
        if e.get("when") == "setup":
            t.started.add(e["nodeid"])
        if e.get("when") == "teardown" or (e.get("when") == "setup" and e.get("outcome") != "passed"):
            t.finished.add(e["nodeid"])
        if failed:
            t.failed = True
            t.log.add(failure_text(e))

    tails = str(stdout) + str(stderr)
    global_failure = ""
    if outside:
        global_failure = (
            "failures outside the selected test checks: " + ", ".join(sorted(set(outside))) + "\n"
            + str(outside_log) + tails
        )
    elif exit_code != 0 and not any_failure:
        global_failure = "shared pytest command failed (pytest exit %d)\n%s" % (exit_code, tails)

    results = {}
    for s in selections:
        f = files[s["path"]]
        for name in s["names"]:
            t = f.tests[name]
            failure = global_failure
            if not failure:
                if t.failed:
                    failure = name + " failed\n" + str(t.log)
                elif f.failed:
                    failure = "%s failed outside a selected test check (pytest exit %d)\n%s" % (
                        s["path"], exit_code, str(f.log))
                elif t.observed and t.started - t.finished:
                    failure = "%s did not finish (pytest exit %d)\n%s" % (name, exit_code, tails)
                elif stopped and any_failure and t.items - t.finished:
                    # A passing check is kept, so one that never ran in full
                    # must fail. Deselecting some of it does not run the rest.
                    failure = UNREACHED
                elif t.observed or f.skipped:
                    pass
                elif exit_code == 0:
                    # pytest left the test out: discovery read a declaration that
                    # pytest does not collect, such as a test class with __init__.
                    failure = "%s did not run: pytest passed %s without it\n%s" % (name, s["path"], str(stdout))
                elif stopped and any_failure:
                    failure = UNREACHED
                else:
                    failure = "no result for %s (pytest exit %d)\n%s" % (name, exit_code, tails)
            if len(failure) > 3 * DIAGNOSTIC_LIMIT:
                failure = failure[: 3 * DIAGNOSTIC_LIMIT] + "\n[remaining diagnostics omitted]\n"
            results[(s["path"], name)] = failure
    return results


def read_events(path):
    events = []
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    events.append(json.loads(line))
                except ValueError:
                    # A report cut short by a crash ends in a partial line.
                    pass
    return events


class Stream:
    """One of pytest's output pipes: passed through, and its end kept."""

    def __init__(self, pipe, out):
        self.pipe = pipe
        self.out = out
        self.data = bytearray()
        self.truncated = False
        self.newline = True

    def forward(self, chunk):
        self.out.write(chunk)
        self.out.flush()
        self.newline = chunk.endswith(b"\n")
        self.data += chunk
        if len(self.data) > DIAGNOSTIC_LIMIT:
            del self.data[:-DIAGNOSTIC_LIMIT]
            self.truncated = True

    def tail(self, header):
        if not self.data:
            return ""
        text = self.data.decode("utf-8", "replace")
        if not text.endswith("\n"):
            text += "\n"
        if self.truncated:
            text = "[earlier output omitted; showing diagnostic tail]\n" + text
        return header + "\n" + text


def run(command):
    """The exit status of command, and its stdout and stderr as Streams.

    It is done when the command exits, not when its pipes close.
    """
    proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout = Stream(proc.stdout, sys.stdout.buffer)
    stderr = Stream(proc.stderr, sys.stderr.buffer)
    deadline = None
    with selectors.DefaultSelector() as selector:
        for stream in (stdout, stderr):
            selector.register(stream.pipe, selectors.EVENT_READ, stream)
        while selector.get_map():
            if deadline is None and proc.poll() is not None:
                deadline = time.monotonic() + DRAIN_SECONDS
            # Once the command has exited, only what is already there.
            ready = selector.select(0.1 if deadline is None else 0)
            if deadline is not None and (not ready or time.monotonic() > deadline):
                break
            for key, _ in ready:
                chunk = os.read(key.fd, 1 << 16)
                if chunk:
                    key.data.forward(chunk)
                else:
                    selector.unregister(key.fileobj)
    status = proc.wait()
    # A shell's status for a command a signal killed: a segfault is 139.
    return 128 - status if status < 0 else status, stdout, stderr


def cut(text, limit):
    """text within limit characters, keeping its start and its end."""
    if len(text) <= limit:
        return text
    if limit == 0:
        return ""
    head = limit // 3
    return text[:head] + "\n[...]\n" + text[len(text) - (limit - head):]


def encode(line):
    return line.encode("utf-8", "replace")


def failed_report(tests, failed):
    """The line naming the failed checks, from their (rank, message) pairs."""
    texts = {}
    entries = {}
    for rank, message in failed:
        # A message's first line usually names the test and the rest is shared,
        # so the two are kept apart.
        text = tuple(texts.setdefault(part, len(texts)) for part in message.split("\n", 1))
        entries.setdefault(text, []).append(rank)
    texts = sorted(texts, key=texts.get)

    def line(limit, overflow=False):
        report = {"tests": tests, "count": len(failed), "overflow": overflow, "texts": [], "failed": []}
        if not overflow:
            report["texts"] = [cut(text, limit) for text in texts]
            report["failed"] = [{"ranks": ranks, "text": list(text)} for text, ranks in entries.items()]
        return encode(json.dumps(report, ensure_ascii=False, separators=(",", ":")))

    longest = max(len(text) for text in texts)
    best = line(longest)
    if len(best) <= PRINT_LIMIT:
        return best
    best = line(0)
    if len(best) > PRINT_LIMIT:
        return line(0, overflow=True)
    low, high = 1, longest
    while low <= high:
        middle = (low + high) // 2
        cut_line = line(middle)
        if len(cut_line) <= PRINT_LIMIT:
            best, low = cut_line, middle + 1
        else:
            high = middle - 1
    return best


def main(argv):
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", required=True)
    parser.add_argument("--selection", required=True)
    parser.add_argument("--filter", action="store_true")
    split = argv.index("--")
    args = parser.parse_args(argv[:split])
    with open(args.selection, encoding="utf-8") as f:
        selections = json.load(f)

    here = os.path.dirname(os.path.abspath(__file__))
    command = [sys.executable, os.path.join(here, "dagger_pytest_report.py"), "--report", args.report]
    if args.filter:
        command += ["--selection", args.selection]
    status, stdout, stderr = run(command + argv[split:])

    results = summarize(
        read_events(args.report),
        selections,
        status,
        stdout.tail("-------- pytest output --------"),
        stderr.tail("-------- pytest stderr --------"),
    )
    # The same byte-order ranks PytestResults counts.
    key = lambda text: text.encode("utf-8")
    ordered = [
        results[(s["path"], name)]
        for s in sorted(selections, key=lambda s: key(s["path"]))
        for name in sorted(s["names"], key=key)
    ]
    failed = [(rank, message) for rank, message in enumerate(ordered) if message]
    if not failed and status == 0:
        return 0
    if not stdout.newline:
        sys.stdout.buffer.write(b"\n")
    # Nothing is printed after this line: it is how the caller finds it.
    if failed:
        sys.stdout.buffer.write(failed_report(len(ordered), failed) + b"\n")
    sys.stdout.buffer.flush()
    return status or 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception as err:  # noqa: BLE001 - one line, not a traceback
        print("pytest report indexer: %s" % err, file=sys.stderr)
        sys.exit(1)
