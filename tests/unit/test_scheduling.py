"""Long tests get their own unit of work; everything else stays with its file."""

from tests.scheduling import updated_costs, work_unit, worker_count


def test_only_a_large_machine_keeps_two_cpus_free() -> None:
    assert [worker_count(cpus) for cpus in (1, 2, 4, 7)] == [1, 2, 4, 7]
    assert [worker_count(cpus) for cpus in (8, 10, 16)] == [6, 8, 14]


def test_work_unit_is_the_group_the_listed_test_or_the_file() -> None:
    costs = {"tests/a.py::test_long[x@y]": 9.0, "tests/a.py::test_grouped": 5.0}

    assert work_unit("tests/a.py::test_long[x@y]", costs) == "tests/a.py::test_long[x@y]"
    assert work_unit("tests/a.py::TestB::test_short", costs) == "tests/a.py"
    assert work_unit("tests/a.py::test_grouped[1]@shared", costs) == "shared"


def test_updated_costs_replace_only_measured_files_and_groups() -> None:
    before = {
        "tests/a.py::test_now_fast": 7.0,
        "tests/other.py": 3.0,
        "shared": 8.0,
        "unmeasured-group": 4.0,
    }
    measured = {
        # Shared setup counts for the file, so it cannot split off a test of its own.
        "tests/a.py": 3.0,
        "tests/a.py::test_now_fast": 0.6,
        "tests/a.py::test_other": 0.6,
        "tests/a.py::test_long": 2.04,
        "tests/b.py::test_short": 0.1,
        "tests/b.py::test_first@shared": 1.5,
        "tests/c.py::test_second@shared": 0.5,
    }

    assert updated_costs(before, measured) == {
        "shared": 2.0,
        "tests/a.py": 4.2,
        "tests/a.py::test_long": 2.0,
        "tests/other.py": 3.0,
        "unmeasured-group": 4.0,
    }
