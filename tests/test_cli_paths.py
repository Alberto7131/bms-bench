from pathlib import Path

from logmon import cli


def test_logmon_test_finds_the_repo_tests():
    # `logmon test` used to look one directory too high and always reported
    # "tests are not bundled with this build".
    assert cli.TESTS_DIR == Path(__file__).resolve().parent
