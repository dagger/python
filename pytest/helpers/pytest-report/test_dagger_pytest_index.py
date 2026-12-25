"""The parts of dagger_pytest_index.py a session of checks cannot reach cheaply.

    python -m unittest discover -s pytest/helpers/pytest-report

The e2e suite runs it; only the standard library is needed.
"""

import json
import sys
import time
import unittest

import dagger_pytest_index as index


def python(code):
    return [sys.executable, "-c", code]


def messages(line):
    """The message of each failed rank, as PytestResults reads the report."""
    report = json.loads(line.decode("utf-8"))
    return {
        rank: "\n".join(report["texts"][i] for i in entry["text"])
        for entry in report["failed"]
        for rank in entry["ranks"]
    }


class Run(unittest.TestCase):
    def test_ends_when_the_command_does_though_a_process_holds_its_output(self):
        code = (
            "import subprocess, sys\n"
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
            "print('said before exiting', flush=True)\n"
            "sys.exit(3)\n"
        )
        start = time.monotonic()
        status, stdout, _ = index.run(python(code))
        self.assertLess(time.monotonic() - start, 30)
        self.assertEqual(status, 3)
        self.assertIn("said before exiting", stdout.tail("out"))

    def test_status_of_a_command_a_signal_killed_is_a_shells(self):
        status, _, _ = index.run(python("import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"))
        self.assertEqual(status, 139)

    def test_keeps_the_end_of_each_stream(self):
        code = "import sys; sys.stderr.write('a' * 100000 + 'the end'); sys.stdout.write('quiet')"
        _, stdout, stderr = index.run(python(code))
        self.assertEqual(stdout.tail("out"), "out\nquiet\n")
        self.assertTrue(stderr.tail("err").startswith("err\n[earlier output omitted"))
        self.assertTrue(stderr.tail("err").endswith("the end\n"))
        self.assertLess(len(stderr.tail("err")), index.DIAGNOSTIC_LIMIT + 100)


class Summarize(unittest.TestCase):
    def test_a_test_pytest_stopped_before_fails(self):
        events = [
            {"type": "test", "nodeid": "t.py::test_a", "path": "t.py", "name": "test_a",
             "when": "call", "outcome": "failed", "longrepr": "boom"},
            {"type": "finish", "exitstatus": 1, "stopped": True},
        ]
        selections = [{"path": "t.py", "names": ["test_a", "test_b", "test_c"]}]
        results = index.summarize(events, selections, 1, "", "")
        self.assertIn("boom", results[("t.py", "test_a")])
        self.assertEqual(
            [results[("t.py", name)] for name in ("test_b", "test_c")],
            [index.UNREACHED] * 2,
        )

    def test_a_test_pytest_stopped_part_way_through_fails(self):
        def event(kind, name, *nodeids, **more):
            return dict(type=kind, path="t.py", name=name, nodeids=list(nodeids), **more)

        def report(name, nodeid, when, outcome="passed"):
            return event("test", name, nodeid=nodeid, when=when, outcome=outcome)

        events = [
            event("deselected", "TestPartly", nodeid="t.py::TestPartly::test_drop"),
            event("deselected", "TestGone", nodeid="t.py::TestGone::test_drop"),
            event("items", "test_a", "t.py::test_a"),
            event("items", "TestPartly", "t.py::TestPartly::test_keep"),
            event("items", "test_params", "t.py::test_params[1]", "t.py::test_params[2]"),
            report("test_params", "t.py::test_params[1]", "setup"),
            report("test_params", "t.py::test_params[1]", "teardown"),
            report("test_a", "t.py::test_a", "call", "failed"),
            {"type": "finish", "exitstatus": 1, "stopped": True},
        ]
        names = ["test_a", "TestPartly", "test_params", "TestGone"]
        results = index.summarize(events, [{"path": "t.py", "names": names}], 1, "", "")
        self.assertEqual(
            [results[("t.py", name)] for name in names[1:]],
            [index.UNREACHED, index.UNREACHED, ""],
        )


class FailedReport(unittest.TestCase):
    def test_short_messages_are_whole(self):
        failed = [(0, "a failed\nbecause"), (3, "d failed")]
        line = index.failed_report(5, failed)
        self.assertEqual(messages(line), dict(failed))
        self.assertEqual(json.loads(line.decode("utf-8"))["count"], 2)

    def test_long_messages_are_cut_keeping_their_start_and_end(self):
        failed = [(n, "test_%d failed\nstart %d " % (n, n) + "é" * 10000 + " end %d" % n) for n in range(50)]
        line = index.failed_report(50, failed)
        self.assertLessEqual(len(line), index.PRINT_LIMIT)
        # Cut to fill the room there is.
        self.assertGreater(len(line), index.PRINT_LIMIT * 9 // 10)
        self.assertNotIn(b"\n", line)
        texts = messages(line)
        self.assertEqual(sorted(texts), list(range(50)))
        for n, text in texts.items():
            self.assertTrue(text.startswith("test_%d failed\nstart %d " % (n, n)), text[:80])
            self.assertTrue(text.endswith(" end %d" % n), text[-80:])

    def test_a_shared_message_is_carried_once(self):
        shared = "the conftest does not import\n" + "x" * 20000
        line = index.failed_report(5000, [(n, shared) for n in range(5000)])
        self.assertLessEqual(len(line), index.PRINT_LIMIT)
        self.assertEqual(messages(line), {n: shared for n in range(5000)})

    def test_too_many_to_list_says_so(self):
        failed = [(n, "test_%d failed" % n) for n in range(5000)]
        line = index.failed_report(6000, failed)
        self.assertLessEqual(len(line), index.PRINT_LIMIT)
        report = json.loads(line.decode("utf-8"))
        self.assertEqual(
            (report["tests"], report["count"], report["overflow"], report["failed"]),
            (6000, 5000, True, []),
        )


if __name__ == "__main__":
    unittest.main()
