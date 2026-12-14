"""The store holder's ``state_meta`` prefix read returns nothing for an empty prefix."""
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_holder import raw_holder


def test_empty_prefix(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        store.state_meta.set("loop:s1", "1")
        assert raw_holder(store).list_meta_prefix("") == []


def _run_prefix_read(store, prefix):
    """Call the real ``list_meta_prefix`` on the store's own read connection and report what it ran.

    Returns ``(rows, statements, vm_steps, plans)``: the state_meta statements SQLite traced, the VM steps the call took
    (progress handler, one per opcode), and ``EXPLAIN QUERY PLAN`` of each traced statement run on the same connection.
    """
    holder = raw_holder(store)
    statements, steps = [], [0]
    with holder._read_ctx() as conn:  # a nested read on this thread reuses this connection
        holder.list_meta_prefix("warm-up")  # the connection's first statement also loads the schema; keep that out of the count
        conn.set_trace_callback(lambda sql: statements.append(sql) if "state_meta" in sql else None)
        conn.set_progress_handler(lambda: steps.__setitem__(0, steps[0] + 1) or 0, 1)
        try:
            rows = holder.list_meta_prefix(prefix)
        finally:
            conn.set_progress_handler(None, 0)
            conn.set_trace_callback(None)
        plans = [" | ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)) for sql in statements]
    return rows, statements, steps[0], plans


def _seed_bulk(store, n=3000):
    holder = raw_holder(store)
    holder._execute_write(lambda conn: conn.executemany(
        "INSERT INTO state_meta (key, value) VALUES (?, ?)", [(f"zz:{i}", "x") for i in range(n)]))


def test_prefix_read_uses_the_key_index_not_a_table_scan(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _seed_bulk(store)
        store.state_meta.set("loop:s1", "1")
        for prefix in ("loop:", "LOOP:", "Loop:s", "7day", "_x"):
            _, statements, steps, plans = _run_prefix_read(store, prefix)
            assert statements, prefix
            assert not any("SCAN" in p and "state_meta" in p for p in plans), (prefix, plans)
            assert any("SEARCH" in p and "INDEX" in p for p in plans), (prefix, plans)
            # 3000 non-matching rows: a scan costs thousands of VM steps, a key-range search a few dozen.
            assert steps < 500, (prefix, steps)


def test_prefix_read_matches_either_ascii_case_in_rowid_order(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        _seed_bulk(store, 50)
        for key in ("loop:b", "LOOP:a", "Loop:c", "loopx", "loo", "mloop:z", "loop:a"):
            store.state_meta.set(key, key.upper())
        rows, *_ = _run_prefix_read(store, "loop:")
        assert [k for k, _ in rows] == ["loop:b", "LOOP:a", "Loop:c", "loop:a"]
        rows, *_ = _run_prefix_read(store, "LOOP:")
        assert [k for k, _ in rows] == ["loop:b", "LOOP:a", "Loop:c", "loop:a"]
        rows, *_ = _run_prefix_read(store, "mloop:")
        assert [k for k, _ in rows] == ["mloop:z"]


def test_prefix_read_keeps_like_as_the_exact_filter(tmp_path):
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for key in ("k_1", "k%1", "k11", "kx1", "K_1"):
            store.state_meta.set(key, "v")
        rows, *_ = _run_prefix_read(store, "k_")
        assert [k for k, _ in rows] == ["k_1", "K_1"]
        rows, *_ = _run_prefix_read(store, "k%")
        assert [k for k, _ in rows] == ["k%1"]


def test_prefix_whose_first_character_has_no_successor_falls_back_to_like(tmp_path):
    top, below_surrogates = "\U0010ffff", "\ud7ff"
    with open_persistence(profile_scope(home=tmp_path)) as store:
        for key in (top + "a", top, below_surrogates + "b", "plain"):
            store.state_meta.set(key, "v")
        rows, statements, _, _ = _run_prefix_read(store, top)
        assert statements and [k for k, _ in rows] == [top + "a", top]
        rows, statements, _, _ = _run_prefix_read(store, below_surrogates)
        assert statements and [k for k, _ in rows] == [below_surrogates + "b"]
