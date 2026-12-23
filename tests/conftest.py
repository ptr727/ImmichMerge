from collections.abc import Generator

import pytest
import synthetic
from answer_check import AnswerCheck


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers", "undeclared_answer(*routes): these routes answer what the supported API does not declare, on purpose"
    )


@pytest.fixture(scope="session")
def corpus() -> synthetic.Corpus:
    """The small synthetic corpus, shared read-only; a test that mutates builds its own Library from it."""
    return synthetic.small()


@pytest.fixture(autouse=True)
def answer_check(request: pytest.FixtureRequest) -> Generator[AnswerCheck]:
    """Fail a test in which a supported route gave an answer that does not fit what it declares."""
    marker = request.node.get_closest_marker("undeclared_answer")
    check = AnswerCheck(() if marker is None else marker.args)
    with check.watching():
        yield check
    if report := check.report():
        pytest.fail("\n".join(report), pytrace=False)
