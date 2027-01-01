"""需求 item 2 · 幂等键与幂等记录表。

这一组测试要钉住的**不是"表建出来了"**，而是四件容易做错的事：

    1. 重复的调用真的被挡住了（第二次没有动系统）
    2. 挡住之后**返回的是上一次的结果**，不是一句"重复请求"
    3. 失败和超时**不进表** —— 它们本来就该允许重试
    4. 重放**不计入降级失败计数** —— 它没有真的执行

还有一条容易忽略的：幂等检查必须放在**降级检查之前**。
反过来的话，降级期间用户重试一次已经成功的操作，会得到"权限已降级"，
看起来像操作失败了。

不需要 pytest，直接 python tests/test_idempotency.py
"""

from __future__ import annotations

import shutil
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.actions import files as _files  # noqa: F401,E402
from jarvis.actions import shell as _shell  # noqa: F401,E402
from jarvis.actions import system as _system  # noqa: F401,E402
from jarvis.core import AuditLog, Executor, Policy  # noqa: E402
from jarvis.core.degrade import Degrader  # noqa: E402
from jarvis.core.idempotency import IdempotencyStore, fingerprint, result_hash  # noqa: E402

PASS, FAIL = [], []

# 开着的库。Windows 上"还开着的 sqlite 文件"删不掉，于是断言全过了、
# 却在退出临时目录时抛 WinError 32 —— 那个异常会把真正的失败盖住，
# 表现成一个和测试内容完全无关的报错。所以在退出临时目录**之前**关。
_OPEN: list = []


@contextmanager
def _tmp():
    """临时目录 + 保证库先关再删。"""
    d = tempfile.mkdtemp()
    try:
        yield d
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass
        shutil.rmtree(d, ignore_errors=True)


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e) or "断言失败（无消息）"))
        print(f"  [FAIL] {name} -> {e or '断言失败（无消息）'}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")
    finally:
        while _OPEN:
            try:
                _OPEN.pop().close()
            except Exception:
                pass


class _Ex(Executor):
    """测试专用执行器：确认一律放行。

    要测的是"同一次调用会不会被执行两遍"，不是确认流程。
    不这么做的话，每个用例都得记得传 confirm_fn —— 忘一次就会得到
    NeedsConfirmation，而它在临时目录清理阶段会被另一个异常盖住，
    表现为一个完全无关的 WinError。
    """

    def execute(self, request, action_name, raw_args, confirm_fn=None, **kw):
        return super().execute(request, action_name, raw_args,
                               confirm_fn or (lambda _: True), **kw)


def _exec(tmp: str, *, store=None, degrader=None) -> Executor:
    pol = Policy(dir_whitelist=[tmp], confirm_fn=lambda _: True)
    if store is None:
        store = IdempotencyStore(Path(tmp) / "idem.db")
        _OPEN.append(store)
    return _Ex(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp,
               degrader=degrader, idempotency=store)


def _file(tmp: str, name: str = "a.txt", body: str = "hi") -> Path:
    p = Path(tmp) / name
    p.write_text(body, encoding="utf-8")
    return p


# ------------------------------------------------------------ 1. 表的形状

def t_fingerprint_ignores_key_order():
    """同一组参数换个键序，指纹必须一样。不一样的话，"参数没变过"
    这个判断就永远为假，幂等键的比对全失效。"""
    a = fingerprint("write_file", {"path": "D:/x", "content": "1"})
    b = fingerprint("write_file", {"content": "1", "path": "D:/x"})
    assert a == b, (a, b)
    assert a != fingerprint("write_file", {"path": "D:/x", "content": "2"})
    assert a != fingerprint("read_file", {"path": "D:/x", "content": "1"})


def t_result_hash_stable():
    assert result_hash({"a": 1, "b": 2}) == result_hash({"b": 2, "a": 1})
    assert result_hash({"a": 1}) != result_hash({"a": 2})


def t_record_is_append_only():
    """同一个 key 再写一次**不覆盖**。

    覆盖会把"第一次"的时间戳和结果抹掉，而排查问题时第一个要看的就是
    第一次 —— 第二次是重复，第一次才是原因。
    """
    with _tmp() as tmp:
        st = IdempotencyStore(Path(tmp) / "idem.db")
        st.record("k1", call_id="c1", skill="s", result={"detail": "第一次"})
        first_ts = st.lookup("k1")["created_at"]
        st.record("k1", call_id="c1", skill="s", result={"detail": "第二次"})
        row = st.lookup("k1")
        assert row["result"]["detail"] == "第一次", row["result"]
        assert row["created_at"] == first_ts
        assert st.stats()["records"] == 1, st.stats()
        st.close()


def t_lookup_missing_returns_none():
    """"没执行过"是常态，不该抛错。"""
    with _tmp() as tmp:
        st = IdempotencyStore(Path(tmp) / "idem.db")
        assert st.lookup("nope") is None
        assert st.lookup("") is None, "空键不该去查表"
        st.close()


def t_empty_key_is_not_recorded():
    """空键不写。空串不是"同一个调用"，它是"没有 id" ——
    把它当键去重，第二次无关的调用会被当成重复挡掉。"""
    with _tmp() as tmp:
        st = IdempotencyStore(Path(tmp) / "idem.db")
        st.record("", call_id="c1", skill="s", result={"detail": "x"})
        assert st.stats()["records"] == 0, st.stats()
        st.close()


def t_prune_keeps_window():
    """保留窗口要比最长重试窗口长得多。删早了，迟到的重试会被当成
    第一次执行 —— 那正是这个表要防的事。"""
    with _tmp() as tmp:
        st = IdempotencyStore(Path(tmp) / "idem.db")
        st.record("old", call_id="c1", skill="s", result={})
        st.conn.execute(
            "UPDATE idempotency SET created_at='2000-01-01T00:00:00'"
            " WHERE idempotency_key='old'")
        st.conn.commit()
        st.record("new", call_id="c2", skill="s", result={})
        assert st.prune(days=7) == 1
        assert st.lookup("old") is None
        assert st.lookup("new") is not None
        assert st.prune(days=0) == 0, "days<=0 不该删任何东西"
        st.close()


# ------------------------------------------------------------ 2. 执行器接线

def t_same_call_id_does_not_execute_twice():
    """核心断言：同一个 call_id 执行两次，文件只被写了一次。

    用"写文件 + 第二次传不同内容"来测，是因为光看返回值分不清
    "真的没执行"和"执行了但结果碰巧一样"。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        r1 = ex.execute("写", "write_file",
                        {"path": str(p), "content": "第一次", "overwrite": True}, call_id="call_same")
        assert r1.status == "verified", r1.detail
        r2 = ex.execute("写", "write_file",
                        {"path": str(p), "content": "第二次", "overwrite": True}, call_id="call_same")
        assert r2.replayed is True, "第二次没被识别成重放"
        assert p.read_text(encoding="utf-8") == "第一次", \
            f"文件被写了第二次：{p.read_text(encoding='utf-8')!r}"


def t_replay_returns_cached_result():
    """命中要**返回缓存的结果本身**，不是一句"重复请求"。

    从用户视角这件事确实已经完成了，报"未执行"是另一种谎；
    但 detail 要说清没有重复执行。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        r1 = ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                        call_id="call_cache")
        r2 = ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                        call_id="call_cache")
        assert r2.status == r1.status, (r1.status, r2.status)
        assert r2.ok == r1.ok
        assert r2.verify_detail == r1.verify_detail, (r1.verify_detail, r2.verify_detail)
        assert "重放" in r2.detail, r2.detail
        assert "重放" in r2.render(), r2.render()
        # 标题也要换：只改 detail 的话，用户扫一眼看到的还是"已执行"
        assert "已执行" not in r2.render().splitlines()[0], r2.render()


def t_replay_is_audited_as_such():
    """重放也要留一条审计，并标 idempotent_hit。

    不留的话，审计里只有一条记录，事后会以为"用户只请求过一次" ——
    而真实情况是请求了两次、第二次被挡住了。这两件事在排查时完全不同。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                   call_id="call_audit")
        ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                   call_id="call_audit")
        rows = ex.audit.by_call("call_audit")
        assert len(rows) == 2, len(rows)
        assert rows[0]["extra"].get("idempotent_hit") is None
        assert rows[1]["extra"].get("idempotent_hit") is True, rows[1]["extra"]
        assert rows[1]["extra"]["idempotency_key"] == "call_audit"


def t_replay_does_not_claim_it_executed():
    """重放那条审计的 exec_ok / verify_ok 必须是空的。

    状态沿用原结果（"已执行·已验证"），但那说的是**上一次**。
    这一次什么都没跑 —— 填 True 会让"成功执行次数"把重放也算进去，
    而那个数直接决定"这套系统到底跑了多少活"。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        args = {"path": str(p), "content": "x", "overwrite": True}
        ex.execute("写", "write_file", dict(args), call_id="call_x")
        ex.execute("写", "write_file", dict(args), call_id="call_x")
        first, second = ex.audit.by_call("call_x")
        assert first["exec_ok"] is True and first["verify_ok"] is True, first
        assert second["exec_ok"] is None, second["exec_ok"]
        assert second["verify_ok"] is None, second["verify_ok"]
        assert second["status"] == "verified", "状态要沿用原结果"


def t_failed_does_not_enter_table():
    """失败不进表。**这条最容易被写成"什么都记"** ——
    记了之后"改完参数再试一次"会被当成重复请求挡掉，
    而改参数重试恰恰是失败之后的正确动作。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        missing = Path(tmp) / "没有这个文件.txt"
        rep = ex.execute("读", "read_file", {"path": str(missing)},
                         call_id="call_fail")
        assert rep.status in ("rejected", "failed"), rep.status
        assert ex.idempotency.lookup("call_fail") is None, \
            "失败被记进幂等表了"


def t_timeout_does_not_enter_table():
    """超时同样不进表。它和失败的处理方式一样：值得改参数重来。"""
    with _tmp() as tmp:
        ex = _exec(tmp)
        rep = ex.execute("等", "run_command",
                         {"cmd": "ping -n 20 127.0.0.1", "timeout": 1},
                         call_id="call_timeout")
        assert rep.status == "timeout", rep.status
        assert ex.idempotency.lookup("call_timeout") is None


def t_explicit_key_overrides_call_id():
    """默认键等于 call_id，但可以显式换键 —— 同一个任务要跑两遍、
    只去重其中一遍的场景是存在的。"""
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        ex.execute("写", "write_file", {"path": str(p), "content": "1", "overwrite": True},
                   call_id="call_a", idempotency_key="key_shared")
        r2 = ex.execute("写", "write_file", {"path": str(p), "content": "2", "overwrite": True},
                        call_id="call_b", idempotency_key="key_shared")
        assert r2.replayed is True, "换了 call_id 但共用幂等键，应该命中"
        assert p.read_text(encoding="utf-8") == "1"


def t_no_store_means_no_dedup():
    """不传幂等库时行为和加这个功能之前**完全一样**。
    这是"只加字段不加逻辑"的底线：没接线的路径不能悄悄变。"""
    with _tmp() as tmp:
        pol = Policy(dir_whitelist=[tmp])
        ex = _Ex(pol, AuditLog(Path(tmp) / "audit.jsonl"), tmp)
        p = _file(tmp)
        ex.execute("写", "write_file", {"path": str(p), "content": "1", "overwrite": True},
                   call_id="call_same")
        r2 = ex.execute("写", "write_file", {"path": str(p), "content": "2", "overwrite": True},
                        call_id="call_same")
        assert r2.replayed is False
        assert p.read_text(encoding="utf-8") == "2"


def t_replay_not_counted_as_degrade_failure():
    """重放不计入降级失败计数 —— 它没有真的执行。

    计进去的话，用户手抖连点两下就可能触发降级，而系统其实一次都没出错。
    """
    with _tmp() as tmp:
        deg = Degrader(threshold=2, window_s=60)
        ex = _exec(tmp, degrader=deg)
        p = _file(tmp)
        ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                   call_id="call_rep")
        before = deg.snapshot().get("fails", 0)
        ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                   call_id="call_rep")
        after = deg.snapshot().get("fails", 0)
        assert after == before, f"重放改了失败计数：{before} → {after}"


def t_idempotency_checked_before_degrade():
    """幂等检查必须在降级检查**之前**。

    反过来的话，降级期间用户重试一次已经成功的操作，会得到
    "权限已降级" —— 从用户视角看，就是"我只是重试了一下，它告诉我没权限"，
    而实际上那次操作早就成功了。
    """
    with _tmp() as tmp:
        deg = Degrader(threshold=1, window_s=60)
        ex = _exec(tmp, degrader=deg)
        p = _file(tmp)
        ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                   call_id="call_deg")
        # 造一次失败，把系统打进降级态
        ex.execute("读", "read_file", {"path": str(Path(tmp) / "不存在.txt")})
        assert deg.active() if hasattr(deg, "active") else True
        r = ex.execute("写", "write_file", {"path": str(p), "content": "x", "overwrite": True},
                       call_id="call_deg")
        assert r.replayed is True, f"降级挡住了重放：{r.status} {r.detail}"
        # 而新的调用确实被降级挡住了
        r2 = ex.execute("读", "read_file", {"path": str(p)}, call_id="call_new")
        assert r2.status == "rejected" and "降级" in r2.detail, (r2.status, r2.detail)


def t_retry_shares_call_id():
    """重试共享同一个 call_id（需求"重试与恢复共享同一个 call_id"）。

    如果每次重试生成新 id，幂等就无从谈起 —— 检查点按 id 找，
    找不到就会再建一个。这里断言的是"传了同一个 id，第二次真的被挡住"，
    而不是"执行器会替你记住上次的 id"。
    """
    with _tmp() as tmp:
        ex = _exec(tmp)
        p = _file(tmp)
        cid = "call_retry_001"
        ex.execute("写", "write_file", {"path": str(p), "content": "v1", "overwrite": True}, call_id=cid)
        for _ in range(3):
            r = ex.execute("写", "write_file", {"path": str(p), "content": "v2", "overwrite": True},
                           call_id=cid)
            assert r.replayed is True
        assert p.read_text(encoding="utf-8") == "v1"
        assert ex.idempotency.stats()["records"] == 1, ex.idempotency.stats()


if __name__ == "__main__":
    print("需求 item 2 · 幂等键与幂等记录表\n")
    for name, fn in sorted(list(globals().items())):
        if name.startswith("t_") and callable(fn):
            check(name[2:].replace("_", " "), fn)

    print(f"\n通过 {len(PASS)} / {len(PASS) + len(FAIL)}")
    if FAIL:
        print("\n失败项：")
        for n, msg in FAIL:
            print(f"  - {n}: {msg}")
        raise SystemExit(1)
    print("全部通过。")
