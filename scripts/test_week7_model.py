import pytest
from scripts.week7_model import select, check_size, check_existing


def test_original_default_and_separate_chat_prefix():
    small = select([])
    chat = select(["chat", "a" * 40, "3500000000"])
    assert small[0].endswith("0.5B-Instruct") and small[2] == 2_000_000_000
    assert chat[0].endswith("1.5B-Instruct") and chat[1] == "a" * 40
    check_size({"weights": 3_100_000_000}, chat[2])
    with pytest.raises(ValueError):
        check_size({"weights": 3_100_000_000}, small[2])


@pytest.mark.parametrize("args", [["other"], ["chat", "main", "1"], ["chat", "a"*40, "0"]])
def test_reject_unreviewed_input(args):
    with pytest.raises(ValueError):
        select(args)


def test_resume_only_matching_objects():
    expected = {"config": 10, "weights": 100}
    check_existing({"config": 10}, expected)
    for existing in ({"weights": 99}, {"other": 1}):
        with pytest.raises(ValueError):
            check_existing(existing, expected)
