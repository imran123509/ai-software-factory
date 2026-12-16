"""pytest plugin baked into the sandbox image: ties tests to acceptance criteria.

Tag a test with the criterion it verifies::

    @pytest.mark.ac("AC-3")
    def test_a_rejected_request_returns_422(): ...

Run with ``-p factory_trace``. After the run it prints one line, ``FACTORY-TRACE {json}``, that
the factory reads: every collected test with its outcome and the criteria it is tagged with.
The factory, not the test author, decides what counts as verified.
"""

import json

_PREFIX = "FACTORY-TRACE "
_TESTS: dict = {}  # type: ignore[type-arg]


def pytest_configure(config):  # type: ignore[no-untyped-def]
    config.addinivalue_line("markers", "ac(key): the acceptance criterion this test verifies")


def pytest_collection_modifyitems(config, items):  # type: ignore[no-untyped-def]
    _TESTS.clear()
    for item in items:
        keys = [str(a) for m in item.iter_markers("ac") for a in m.args]
        # A test that never reports an outcome (for example a crash) stays an error.
        _TESTS[item.nodeid] = {"id": item.nodeid, "acs": keys, "outcome": "error"}


def pytest_runtest_logreport(report):  # type: ignore[no-untyped-def]
    entry = _TESTS.get(report.nodeid)
    if entry is None:
        return
    if report.when == "call":
        entry["outcome"] = report.outcome  # passed / failed / skipped
    elif report.when == "setup" and report.outcome != "passed":
        entry["outcome"] = "skipped" if report.outcome == "skipped" else "error"
    elif report.when == "teardown" and report.outcome == "failed" and entry["outcome"] == "passed":
        entry["outcome"] = "error"


def pytest_sessionfinish(session):  # type: ignore[no-untyped-def]
    tests = list(_TESTS.values())
    print(f"\n{_PREFIX}{json.dumps({'collected': len(tests), 'tests': tests})}")
