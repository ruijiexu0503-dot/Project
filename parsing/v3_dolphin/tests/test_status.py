from parsing.v3_dolphin.status import compact_ranges


def test_compact_ranges() -> None:
    assert compact_ranges([]) == ""
    assert compact_ranges([0]) == "0"
    assert compact_ranges([0, 1, 2, 4, 6, 7]) == "0-2,4,6-7"
