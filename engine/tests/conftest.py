"""With AIBOOK_REQUIRE_PDF=1 (the PDF job in CI), a skipped test is a failed run."""

import os

import pytest


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = reporter.stats.get("skipped", []) if reporter else []
    if os.environ.get("AIBOOK_REQUIRE_PDF") and skipped and exitstatus == 0:
        reporter.write_line(f"\nAIBOOK_REQUIRE_PDF is set and {len(skipped)} test(s) or module(s) were skipped", red=True)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
