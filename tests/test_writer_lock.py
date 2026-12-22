from agent_top.writer_lock import WriterLock


def test_only_one_holder(tmp_path):
    a, b = WriterLock(tmp_path / "h.db"), WriterLock(tmp_path / "h.db")
    assert a.try_acquire() and a.try_acquire()
    assert not b.try_acquire()
    a.release()
    assert b.try_acquire()
    b.release()
