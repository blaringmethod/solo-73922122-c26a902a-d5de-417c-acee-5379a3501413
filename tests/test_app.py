import contextlib
import sqlite3
import threading

import pytest

from app import create_app
from app.planner import minimal_step_count, plan_swaps


@pytest.fixture()
def app(tmp_path):
    app = create_app(
        {"DATABASE": str(tmp_path / "test.db"), "TESTING": True, "SECRET_KEY": "t"}
    )
    yield app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def conn(app):
    with app.app_context():
        from app.db import get_db

        yield get_db()


def create(client, rows, temp):
    data = {
        "explanation": [r[2] for r in rows],
        "current_number": [str(r[0]) for r in rows],
        "target_number": [str(r[1]) for r in rows],
        "temp_number": str(temp),
    }
    return client.post("/clerk/plans", data=data, follow_redirects=False)


def issue(client, plan_id):
    return client.post(f"/clerk/plans/{plan_id}/instructions", follow_redirects=False)


def report(client, instruction_id, value):
    return client.post(
        f"/clerk/instructions/{instruction_id}/report",
        data={"number": str(value)},
        follow_redirects=False,
    )


def pending_id(conn, plan_id):
    row = conn.execute(
        "SELECT id FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)
    ).fetchone()
    return row["id"] if row else None


def test_plan_hits_minimum_and_produces_valid_sequence():
    cur = [3, 1, 2, 5, 4]
    tgt = [1, 2, 3, 4, 5]
    steps = plan_swaps(cur, tgt, 6)
    # 循环 (0,2,1) 长 3 -> 4 步；循环 (3,4) 长 2 -> 3 步。
    assert len(steps) == minimal_step_count(cur, tgt, 6) == 7

    where = dict(enumerate(cur))
    empty = 6
    for step in steps:
        assert where[step.exhibit_index] == step.from_number
        assert step.to_number == empty
        where[step.exhibit_index] = step.to_number
        empty = step.from_number
    assert [where[i] for i in range(len(cur))] == tgt
    assert empty == 6


def test_full_swap_confirms_and_completes(client, conn):
    r = create(
        client,
        [(1, 2, "甲"), (2, 1, "乙")],
        temp=9,
    )
    assert r.status_code == 302
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])

    r = issue(client, plan_id)
    assert r.status_code == 302
    ins = pending_id(conn, plan_id)
    row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()

    # 游客：两号都换牌中，临时号此时正是该步的新号（同样换牌中）。
    assert client.get("/gallery/lookup?number=1").status_code == 200
    html = client.get("/gallery/lookup?number=1").get_data(as_text=True)
    assert "换牌中" in html
    html = client.get("/gallery/lookup?number=2").get_data(as_text=True)
    assert "换牌中" in html
    # 既非展品号也非临时号的号码：查无此号
    html = client.get("/gallery/lookup?number=7").get_data(as_text=True)
    assert "没有这个号码" in html

    # 错误号码：保留待核对
    r = report(client, ins, 5)
    assert r.status_code == 302
    assert pending_id(conn, plan_id) == ins

    # 新号：确认
    r = report(client, ins, row["to_number"])
    status = conn.execute("SELECT status FROM instructions WHERE id=?", (ins,)).fetchone()[0]
    assert status == "confirmed"

    # 待核对清除后才能发下一步
    r = issue(client, plan_id)
    ins2 = pending_id(conn, plan_id)
    assert ins2 and ins2 != ins
    row2 = conn.execute("SELECT * FROM instructions WHERE id=?", (ins2,)).fetchone()

    # 重复上报已确认指令：不改变任何东西
    r = report(client, ins, row["to_number"])
    assert r.status_code == 302
    assert pending_id(conn, plan_id) == ins2

    report(client, ins2, row2["to_number"])

    # 互换共 3 步，还差最后一步
    issue(client, plan_id)
    ins3 = pending_id(conn, plan_id)
    row3 = conn.execute("SELECT * FROM instructions WHERE id=?", (ins3,)).fetchone()
    report(client, ins3, row3["to_number"])

    plan = conn.execute("SELECT status FROM plans WHERE id=?", (plan_id,)).fetchone()
    assert plan["status"] == "completed"


def test_withdraw_then_reissue(client, conn):
    r = create(client, [(1, 2, "甲"), (2, 1, "乙")], temp=9)
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    issue(client, plan_id)
    ins = pending_id(conn, plan_id)
    row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()

    report(client, ins, row["from_number"])
    assert conn.execute("SELECT status FROM instructions WHERE id=?", (ins,)).fetchone()[0] == "withdrawn"
    assert pending_id(conn, plan_id) is None

    # 撤回后重发同一步（新指令，同一步号）
    issue(client, plan_id)
    ins2 = pending_id(conn, plan_id)
    row2 = conn.execute("SELECT * FROM instructions WHERE id=?", (ins2,)).fetchone()
    assert row2["step_index"] == row["step_index"]

    # 已撤回的再报：不改动
    report(client, ins, row["from_number"])
    assert pending_id(conn, plan_id) == ins2


def test_mismatch_and_invalid_keep_pending(client, conn):
    r = create(client, [(1, 2, "甲"), (2, 1, "乙")], temp=9)
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    issue(client, plan_id)
    ins = pending_id(conn, plan_id)
    report(client, ins, 777)
    assert pending_id(conn, plan_id) == ins
    client.post(f"/clerk/instructions/{ins}/report", data={"number": "abc"})
    assert pending_id(conn, plan_id) == ins
    statuses = [r["result"] for r in conn.execute("SELECT result FROM reports WHERE instruction_id=? ORDER BY id", (ins,))]
    assert statuses[-2:] == ["mismatch", "invalid"]


def test_validation_rejects_bad_numbers(client, conn):
    r = create(client, [(1, 1, "甲"), (1, 2, "乙")], temp=9)  # 现号重复
    assert r.status_code == 400
    r = create(client, [(1, 2, "甲"), (2, 3, "乙")], temp=9)  # 号码组不一致
    assert r.status_code == 400
    r = create(client, [(1, 2, "甲"), (2, 1, "乙")], temp=1)  # 临时号冲突
    assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0


def test_restart_resumes_pending(tmp_path):
    db = str(tmp_path / "restart.db")
    app1 = create_app({"DATABASE": db, "TESTING": True, "SECRET_KEY": "t"})
    c1 = app1.test_client()
    r = c1.post(
        "/clerk/plans",
        data={
            "explanation": ["甲", "乙"],
            "current_number": ["1", "2"],
            "target_number": ["2", "1"],
            "temp_number": "9",
        },
    )
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    c1.post(f"/clerk/plans/{plan_id}/instructions")

    # 重新创建应用（模拟重启）
    app2 = create_app({"DATABASE": db, "TESTING": True, "SECRET_KEY": "t"})
    c2 = app2.test_client()
    html = c2.get("/clerk").get_data(as_text=True)
    assert "待核对指令" in html
    with app2.app_context():
        from app.db import get_db

        conn2 = get_db()
        ins = conn2.execute("SELECT * FROM instructions WHERE status='pending'").fetchone()
        from_number, to_number = ins["from_number"], ins["to_number"]
        # 重启后按现场号码继续：看到新号 -> 确认
        c2.post(f"/clerk/instructions/{ins['id']}/report", data={"number": str(to_number)})
        assert conn2.execute("SELECT status FROM instructions WHERE id=?", (ins["id"],)).fetchone()[0] == "confirmed"
        # 互换共 3 步：继续把剩下两步走完
        for _ in range(2):
            c2.post(f"/clerk/plans/{plan_id}/instructions")
            ins2 = conn2.execute("SELECT * FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)).fetchone()
            assert ins2 is not None
            c2.post(f"/clerk/instructions/{ins2['id']}/report", data={"number": str(ins2["to_number"])})
        assert conn2.execute("SELECT status FROM plans WHERE id=?", (plan_id,)).fetchone()[0] == "completed"


def test_lookup_by_plate_after_confirmation(client, conn):
    r = create(client, [(1, 2, "甲讲解"), (2, 1, "乙讲解")], temp=9)
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    issue(client, plan_id)
    ins = pending_id(conn, plan_id)
    row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()
    report(client, ins, row["to_number"])  # 甲 1 -> 9 已确认

    # 第 1 步确认后、下一步待核对前：9 号上已是甲，2 号仍是乙。
    html = client.get(f"/gallery/lookup?number=9&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html
    html = client.get(f"/gallery/lookup?number=2&plan={plan_id}").get_data(as_text=True)
    assert "乙讲解" in html

    # 发出第 2 步（乙 2 -> 1）待核对：2 与 1 都提示换牌中；9 仍按现牌查。
    issue(client, plan_id)
    html = client.get(f"/gallery/lookup?number=2&plan={plan_id}").get_data(as_text=True)
    assert "换牌中" in html
    html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "换牌中" in html
    html = client.get(f"/gallery/lookup?number=9&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html


def test_noop_plan_completes_immediately(client, conn):
    r = create(client, [(1, 1, "甲"), (2, 2, "乙")], temp=9)
    assert r.status_code == 302
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    row = conn.execute("SELECT * FROM plans WHERE id=?", (plan_id,)).fetchone()
    assert row["status"] == "completed"
    # 游客仍可按现牌查询
    html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "甲" in html


def test_json_api_and_single_pending(client, conn):
    r = client.post(
        "/clerk/plans?format=json",
        json={
            "explanation": ["甲", "乙"],
            "current_number": ["1", "2"],
            "target_number": ["2", "1"],
            "temp_number": "9",
        },
        headers={"Accept": "application/json"},
    )
    assert r.status_code in (302, 308, 415, 400)  # 该表单端点仅接受表单
    r = create(client, [(1, 2, "甲"), (2, 1, "乙")], temp=9)
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    first = client.post(f"/clerk/plans/{plan_id}/instructions?format=json")
    assert first.status_code == 201
    body = first.json
    assert body["created"] is True
    second = client.post(f"/clerk/plans/{plan_id}/instructions?format=json")
    assert second.status_code == 200
    assert second.json["created"] is False
    assert second.json["instruction"]["id"] == body["instruction"]["id"]
    # 核对完才能发下一条
    ins = body["instruction"]
    rep = client.post(
        f"/clerk/instructions/{ins['id']}/report?format=json",
        json={"number": ins["to_number"]},
    )
    assert rep.status_code == 200
    assert rep.json["result"] == "confirmed"
    nxt = client.post(f"/clerk/plans/{plan_id}/instructions?format=json")
    assert nxt.json["created"] is True


def test_withdraw_middle_step_keeps_confirmed_progress(client, conn):
    # 4 件、两个 2-循环；确认第 1 步后，在第 2 步撤回，再重走。
    r = create(
        client,
        [(1, 2, "甲"), (2, 1, "乙"), (3, 4, "丙"), (4, 3, "丁")],
        temp=5,
    )
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])
    issue(client, plan_id)
    first = conn.execute(
        "SELECT * FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)
    ).fetchone()
    report(client, first["id"], first["to_number"])

    issue(client, plan_id)
    second = conn.execute(
        "SELECT * FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)
    ).fetchone()
    report(client, second["id"], second["from_number"])
    assert conn.execute(
        "SELECT status FROM instructions WHERE id=?", (second["id"],)
    ).fetchone()[0] == "withdrawn"

    # 撤回后同一位置重发，出发号依然是现场实际的号
    issue(client, plan_id)
    third = conn.execute(
        "SELECT * FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)
    ).fetchone()
    assert third["step_index"] == second["step_index"]
    assert third["from_number"] == second["from_number"]
    assert third["to_number"] == second["to_number"]

    # 继续走完
    report(client, third["id"], third["to_number"])
    for _ in range(10):
        issue(client, plan_id)
        ins = conn.execute(
            "SELECT * FROM instructions WHERE plan_id=? AND status='pending'", (plan_id,)
        ).fetchone()
        if ins is None:
            break
        report(client, ins["id"], ins["to_number"])
    assert conn.execute(
        "SELECT status FROM plans WHERE id=?", (plan_id,)
    ).fetchone()[0] == "completed"
    # 最终按号查讲解：每个号对应目标展品
    expected = {2: "甲", 1: "乙", 4: "丙", 3: "丁", 5: "临时空号"}
    for number, keyword in expected.items():
        html = client.get(f"/gallery/lookup?number={number}&plan={plan_id}").get_data(
            as_text=True
        )
        assert keyword in html, (number, keyword)


def test_second_active_plan_rejected(client, conn):
    create(client, [(1, 2, "甲"), (2, 1, "乙")], temp=9)
    r = create(client, [(1, 2, "丙"), (2, 1, "丁")], temp=8)
    assert r.status_code == 400
    assert conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 1


# --------------------------------------------------------------------------
# 查号读库开销：记录真实执行的 SELECT
# --------------------------------------------------------------------------

_SELECT_PREFIX = ("SELECT",)


@contextlib.contextmanager
def _trace_request_sql(conn, monkeypatch):
    """在 with 块内记录真实执行的 SELECT。

    测试夹具的 app context 会让请求复用同一个连接；生产里每个请求
    通常新建连接。两种情况都覆盖，才能测到真实的读库语句。
    """
    statements: list[str] = []

    def callback(sql: str) -> None:
        if sql.lstrip().upper().startswith(_SELECT_PREFIX):
            statements.append(" ".join(sql.split()))

    conn.set_trace_callback(callback)
    real_connect = sqlite3.connect

    def connect(*args, **kwargs):
        created = real_connect(*args, **kwargs)
        created.set_trace_callback(callback)
        return created

    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        yield statements
    finally:
        conn.set_trace_callback(None)


def _setup_two_cycles(client):
    """4 件展品、两个互换循环；返回方案 id。"""
    r = create(
        client,
        [(1, 2, "甲讲解"), (2, 1, "乙讲解"), (3, 4, "丙讲解"), (4, 3, "丁讲解")],
        temp=5,
    )
    return int(r.headers["Location"].rstrip("/").split("/")[-1])


def test_first_lookup_does_not_select_explanations_until_hit(
    client, conn, monkeypatch
):
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)

    with _trace_request_sql(conn, monkeypatch) as statements:
        # 首笔查号（查无此号）也不该取讲解。
        html = client.get(f"/gallery/lookup?number=7&plan={plan_id}").get_data(
            as_text=True
        )

    assert "没有这个号码" in html
    assert statements, "没有捕获到 SQL，探针失效"
    joins = [s for s in statements if "JOIN" in s.upper()]
    assert not joins, f"查号不应联表读讲解，实际：{joins}"
    explanation_reads = [
        s
        for s in statements
        if "EXPLANATION" in s.upper() or s.upper().startswith("SELECT * FROM EXHIBITS")
    ]
    assert not explanation_reads, f"未命中时不应读讲解，实际：{explanation_reads}"


def test_first_lookup_reads_only_the_matched_explanation(
    client, conn, monkeypatch
):
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)

    with _trace_request_sql(conn, monkeypatch) as statements:
        html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(
            as_text=True
        )

    assert "甲讲解" in html
    explanation_reads = [s for s in statements if "EXPLANATION" in s.upper()]
    assert len(explanation_reads) == 1, explanation_reads
    # 只按主键读一条：没有 JOIN，也没有 SELECT *
    assert "JOIN" not in explanation_reads[0].upper()
    assert "SELECT *" not in explanation_reads[0].upper()
    # 首笔时展品元数据只读 id / 初始号，不带讲解。
    metadata = [s for s in statements if "FROM EXHIBITS WHERE PLAN_ID" in s.upper()]
    assert metadata and all("EXPLANATION" not in s.upper() for s in metadata), metadata


def test_swapping_lookup_reads_no_explanation(client, conn, monkeypatch):
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)
    assert "甲讲解" in client.get(
        f"/gallery/lookup?number=1&plan={plan_id}"
    ).get_data(as_text=True)
    issue(client, plan_id)  # 进入换牌中

    with _trace_request_sql(conn, monkeypatch) as statements:
        html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(
            as_text=True
        )
    assert "暂时无法提供讲解" in html
    explanation_reads = [s for s in statements if "EXPLANATION" in s.upper()]
    assert not explanation_reads, f"换牌中不应读讲解，实际：{explanation_reads}"


def test_cached_lookups_skip_instruction_history(client, conn, monkeypatch):
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)

    client.get(f"/gallery/lookup?number=1&plan={plan_id}")  # 首笔：建立快照

    with _trace_request_sql(conn, monkeypatch) as statements:
        # 同一个进程、同一方案，没有任何派工 / 确认 / 撤回。
        for number in (2, 3, 4, 5, 7):
            client.get(f"/gallery/lookup?number={number}&plan={plan_id}")

    assert statements, "没有捕获到 SQL，探针失效"
    history_reads = [
        s for s in statements if "FROM INSTRUCTIONS" in s.upper()
    ]
    assert not history_reads, f"缓存有效时不应重放指令流水，实际：{history_reads}"
    # 每次查号只允许：版本号探测 / 方案读取 / 命中时一条讲解。
    for s in statements:
        upper = s.upper()
        assert (
            "PLAN_STATE_REVISIONS" in upper
            or "FROM EXHIBITS WHERE ID" in upper
            or "FROM PLANS" in upper
        ), s


def test_issue_and_report_invalidate_cache_immediately(client, conn):
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)

    html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html

    issue(client, plan_id)
    # 派工后：新旧两号换牌中，同一进程也必须立刻看到。
    html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "暂时无法提供讲解" in html
    html = client.get(f"/gallery/lookup?number=5&plan={plan_id}").get_data(as_text=True)
    assert "暂时无法提供讲解" in html

    ins = pending_id(conn, plan_id)
    row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()
    report(client, ins, row["from_number"])  # 撤回
    html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html

    issue(client, plan_id)
    ins = pending_id(conn, plan_id)
    row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()
    report(client, ins, row["to_number"])  # 确认：甲到 5 号
    html = client.get(f"/gallery/lookup?number=5&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html


def test_default_entry_follows_current_plan(client, conn):
    from app import service

    service.clear_lookup_cache()
    first = _setup_two_cycles(client)
    # 默认入口（不带 plan）指向进行中的方案。
    html = client.get("/gallery").get_data(as_text=True)
    assert f"plan={first}" in html

    # 走完第一个方案。
    for _ in range(20):
        issue(client, first)
        ins = pending_id(conn, first)
        if ins is None:
            break
        row = conn.execute("SELECT * FROM instructions WHERE id=?", (ins,)).fetchone()
        report(client, ins, row["to_number"])
    assert conn.execute("SELECT status FROM plans WHERE id=?", (first,)).fetchone()[0] == "completed"

    r = create(client, [(11, 12, "戊讲解"), (12, 11, "己讲解")], temp=13)
    second = int(r.headers["Location"].rstrip("/").split("/")[-1])
    # 新方案成为进行中：默认入口跟着切换。
    html = client.get("/gallery").get_data(as_text=True)
    assert f"plan={second}" in html

    # 带方案号的链接仍查指定方案。
    assert "甲讲解" in client.get(
        f"/gallery/lookup?number=2&plan={first}"
    ).get_data(as_text=True)
    assert "戊讲解" in client.get(
        f"/gallery/lookup?number=11&plan={second}"
    ).get_data(as_text=True)


def test_other_process_commit_visible_to_existing_process(tmp_path):
    """A 进程先建缓存，B 进程派工后，A 进程下一次查号必须看到新状态。"""
    from app import service

    service.clear_lookup_cache()
    db = str(tmp_path / "shared.db")
    app_a = create_app({"DATABASE": db, "TESTING": True, "SECRET_KEY": "a"})
    app_b = create_app({"DATABASE": db, "TESTING": True, "SECRET_KEY": "b"})
    ca, cb = app_a.test_client(), app_b.test_client()

    r = ca.post(
        "/clerk/plans",
        data={
            "explanation": ["甲讲解", "乙讲解"],
            "current_number": ["1", "2"],
            "target_number": ["2", "1"],
            "temp_number": "9",
        },
    )
    plan_id = int(r.headers["Location"].rstrip("/").split("/")[-1])

    # A 先查一次，建立进程内快照。
    html = ca.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "甲讲解" in html

    # B 派工（另一进程，另一个连接）。
    cb.post(f"/clerk/plans/{plan_id}/instructions")

    # A 必须看到换牌中，不能继续用旧快照。
    html = ca.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(as_text=True)
    assert "暂时无法提供讲解" in html, html
    html = ca.get(f"/gallery/lookup?number=9&plan={plan_id}").get_data(as_text=True)
    assert "暂时无法提供讲解" in html


def test_reader_sees_one_committed_state_during_concurrent_writes(
    client, conn, tmp_path
):
    """查询落在单个已提交快照上：不能看到别人未提交的换牌状态。"""
    from app import service

    service.clear_lookup_cache()
    plan_id = _setup_two_cycles(client)

    assert "甲讲解" in client.get(
        f"/gallery/lookup?number=1&plan={plan_id}"
    ).get_data(as_text=True)

    # 另一个连接开写事务，插入待核对指令但先不提交。
    other = sqlite3.connect(
        str(tmp_path / "test.db"),
        timeout=15,
        isolation_level=None,
        check_same_thread=False,
    )
    other.row_factory = sqlite3.Row
    other.execute("BEGIN IMMEDIATE")
    other.execute(
        """INSERT INTO instructions (plan_id, step_index, exhibit_id, from_number,
                                     to_number, status, created_at)
           SELECT plan_id, 0, id, 1, 5, 'pending', 'now' FROM exhibits
            WHERE plan_id=? AND initial_number=1""",
        (plan_id,),
    )
    try:
        html = client.get(f"/gallery/lookup?number=1&plan={plan_id}").get_data(
            as_text=True
        )
        assert "甲讲解" in html, html  # 未提交的指令不可见
        assert "暂时无法提供讲解" not in html, html
    finally:
        other.execute("ROLLBACK")
        other.close()
