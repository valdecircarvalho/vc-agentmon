from agent_top.collectors.jsonl_tail import JsonlTailCache, read_complete_lines


def test_partial_line_is_counted_once(tmp_path):
    f = tmp_path / "x.jsonl"
    cache = JsonlTailCache(lambda: {"n": 0})

    def total():
        state, objs = cache.advance(f)
        for o in objs:
            state["n"] += o["v"]
        return state["n"]

    f.write_text('{"v": 1}\n{"v": ')
    assert total() == 1
    f.write_text('{"v": 1}\n{"v": 10}\nnot json\n[1]\n')
    assert total() == 11
    assert total() == 11
    f.write_text('{"v": 5}\n')  # truncated: start over
    assert total() == 5


def test_oversized_line_is_skipped(tmp_path):
    f = tmp_path / "x"
    f.write_bytes(b"a" * 25 + b"\nok\n")
    lines, off = read_complete_lines(f, 0, max_bytes=10)
    assert (lines, off) == ([], 10)
    assert read_complete_lines(f, off, max_bytes=100)[0][-1] == b"ok"
