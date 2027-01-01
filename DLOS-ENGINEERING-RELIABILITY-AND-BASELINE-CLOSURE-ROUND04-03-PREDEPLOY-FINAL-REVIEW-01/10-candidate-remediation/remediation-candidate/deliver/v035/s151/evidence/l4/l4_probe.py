"""L4 / S1.6 预留核验探针（独立于 tests/test_reserve.py 的原始证据输出）。

用法：PYTHONPATH=E:/0/pydeps python .uishot/l4_probe.py
输出：.uishot/l4-probe-<UTC>.json + 标准输出逐项 PASS/FAIL
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.core.grace import GraceError, GraceMachine, GraceState, GraceStore  # noqa: E402
from jarvis.core.redlines import Redlines  # noqa: E402
from jarvis.core.reserve_flags import ReserveFlags  # noqa: E402
from jarvis.core.sovereign import (  # noqa: E402
    BIO_SOURCE, BioProof, BioProofSigner, CredentialStore, SovereignError,
    SovereignGuard, evaluate_l4_override, normalize_target, params_hash,
)

SECRET = b"l4-probe-secret-32-bytes-00000001"
ON = ReserveFlags(sovereign_l4_enabled=True, comfyui_enabled=True, self_learning_enabled=True)
OUT: list[dict] = []


def rec(name: str, ok: bool, detail: str = "") -> None:
    OUT.append({"item": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}")


def raises(exc, fn, *a, **kw) -> str:
    try:
        fn(*a, **kw)
    except exc as e:
        return f"{type(e).__name__}: {e}"
    except Exception as e:  # noqa: BLE001
        raise AssertionError(f"期望 {exc.__name__}，实际 {type(e).__name__}: {e}")
    raise AssertionError(f"期望 {exc.__name__}，未抛异常")


def guard(tmp: Path, name="cred.db", secret=SECRET, flags=ON, ttl_s=120):
    return SovereignGuard(flags=flags, credential_store=CredentialStore(tmp / name),
                          secret=secret, ttl_s=ttl_s)


def bio(g, now=1000.0, ttl_s=120.0, **kw):
    base = dict(password_ok=True, voice_ok=True, face_ok=True,
                voice_score=0.91, face_score=0.93)
    base.update(kw)
    return BioProofSigner(shared_secret=g._secret).sign(now=now, ttl_s=ttl_s, **base)


def issue(g, *, directive="删除桌面 a.txt", action="delete_file",
          target="~/Desktop/a.txt", params=None, now=1000.0, **kw):
    return g.issue(directive=directive, action=action, target=target,
                   params=params if params is not None else {"path": "~/Desktop/a.txt"},
                   bio=bio(g, now), now=now, **kw)


def main() -> int:
    tmp = Path(tempfile.mkdtemp(prefix="jarvis-l4probe-"))
    print(f"tmp={tmp}  utc={time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}")

    # ---- 0. 三开关默认全关 + 主路径零调用
    raw_cfg = (ROOT / "config.toml").read_text(encoding="utf-8")
    cfg = tomllib.loads(raw_cfg)
    rf = ReserveFlags.from_config(cfg.get("reserve"))
    rec("flags_default_off", rf.as_dict() == {k: False for k in rf.as_dict()},
        f"config.toml [reserve] -> {rf.as_dict()}")
    mods = ["reserve_flags", "redlines", "sovereign", "grace", "comfy", "selflearn"]
    hits = []
    for p in (ROOT / "jarvis").rglob("*.py"):
        if p.stem in mods:
            continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for m in mods:
            if f"core.{m}" in txt or f"from .{m} import" in txt or f"from ..core.{m}" in txt:
                hits.append(f"{p.relative_to(ROOT)} -> {m}")
    rec("main_path_zero_calls", hits == [], f"jarvis/ 非预留模块引用={hits}")

    # ---- 1. BioProof 来源可信、不可伪造
    g = guard(tmp)
    forged = BioProof(password_ok=True, voice_ok=True, face_ok=True, voice_score=.9,
                      face_score=.9, verified_at=1000.0, expires_at=1120.0,
                      source=BIO_SOURCE, proof_id="raw")
    d1 = raises(SovereignError, g.issue, directive="d", action="delete_file",
                target="~/Desktop/a.txt", params={"path": "~/Desktop/a.txt"}, bio=forged, now=1000.0)
    other = guard(tmp, name="other.db", secret=b"other-secret-00000000000000000000000")
    d2 = raises(SovereignError, g.issue, directive="d", action="delete_file",
                target="~/Desktop/a.txt", params={"path": "~/Desktop/a.txt"},
                bio=bio(other, 1000.0), now=1000.0)
    tampered = replace(bio(g, 1000.0), face_ok=True, voice_ok=False)
    d3 = raises(SovereignError, g.issue, directive="d", action="delete_file",
                target="~/Desktop/a.txt", params={"path": "~/Desktop/a.txt"},
                bio=tampered, now=1000.0)
    rec("bioproof_unforgeable", all(x.startswith("SovereignError") for x in (d1, d2, d3))
        and g.store.count() == 0, f"raw=[{d1[:40]}] other=[{d2[:40]}] tampered=[{d3[:40]}]")

    # ---- 2. subject / 令牌绑定；3. 参数变化令牌失效
    tok = issue(g, now=1000.0)
    okv = g.verify(tok, directive=tok.directive, action=tok.action, target=tok.target,
                   params={"path": "~/Desktop/a.txt"}, now=1001.0)
    r_subj = g.verify(replace(tok, subject="guest"), directive=tok.directive, action=tok.action,
                      target=tok.target, params={"path": "~/Desktop/a.txt"}, now=1001.0)
    r_dir = g.verify(tok, directive=tok.directive + " ", action=tok.action, target=tok.target,
                     params={"path": "~/Desktop/a.txt"}, now=1001.0)
    r_act = g.verify(tok, directive=tok.directive, action="write_file", target=tok.target,
                     params={"path": "~/Desktop/a.txt"}, now=1001.0)
    r_tgt = g.verify(tok, directive=tok.directive, action=tok.action, target="~/Desktop/b.txt",
                     params={"path": "~/Desktop/a.txt"}, now=1001.0)
    rec("subject_and_token_binding", okv.sovereign and not r_subj.ok
        and any("主体" in r or "签名" in r for r in r_subj.reasons),
        f"valid={okv.sovereign} subject_guest=[{';'.join(r_subj.reasons)[:60]}]")
    r_par = g.verify(tok, directive=tok.directive, action=tok.action, target=tok.target,
                     params={"path": "~/Desktop/b.txt"}, now=1001.0)
    rec("params_change_invalidates_token", not r_par.ok and any("参数" in r for r in r_par.reasons)
        and not r_dir.ok and not r_act.ok and not r_tgt.ok,
        f"params=[{';'.join(r_par.reasons)[:50]}] dir={r_dir.ok} act={r_act.ok} target={r_tgt.ok}")

    # ---- 4. nonce 一次性 + 并发重放
    tok2 = issue(g, now=1000.0)
    barrier = threading.Barrier(8)
    res: list[bool] = []

    def worker():
        barrier.wait()
        res.append(g.consume_nonce(tok2.nonce, 1001.0))

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(lambda _: worker(), range(8)))
    vr_after = g.verify(tok2, directive=tok2.directive, action=tok2.action, target=tok2.target,
                        params={"path": "~/Desktop/a.txt"}, now=1002.0)
    rec("nonce_single_use_concurrent", res.count(True) == 1 and not vr_after.ok,
        f"8 threads consume True={res.count(True)} verify_after={vr_after.ok}")

    # ---- 5. 缓冲重启不重复执行
    st = GraceStore(tmp / "grace.db")
    gm = GraceMachine(st, g)
    tok3 = issue(g, now=1000.0, grace_period_ms=5000)
    task = gm.schedule(tok3, action=tok3.action, target=tok3.target,
                       params={"path": "~/Desktop/a.txt"}, now=1000.0)
    st.close()
    g.close()
    g2 = guard(tmp)
    st2 = GraceStore(tmp / "grace.db")
    gm2 = GraceMachine(st2, g2)
    r0 = gm2.recover(now=1001.0)
    d0 = gm2.due(now=1004.9)
    ran = []
    gm2.run_due(lambda t: ran.append(t.task_id) or (True, "ok"), now=1005.0)
    rep2 = gm2.run_due(lambda t: ran.append("again") or True, now=1006.0)
    rec("grace_restart_no_duplicate", r0["pending"] == [task.task_id] and d0 == []
        and ran == [task.task_id] and rep2 == [],
        f"pending_after_reopen={r0['pending']} early_due={len(d0)} ran={ran} second_tick={rep2}")

    # ---- 6. 普通开关/配置不能绕过安全边界
    g_off = guard(tmp, name="off.db", flags=ReserveFlags())
    d_off = raises(Exception, g_off.issue, directive="d", action="delete_file",
                   target="~/Desktop/a.txt", params={"path": "~/Desktop/a.txt"},
                   bio=bio(g_off, 1000.0), now=1000.0)
    vr_off = g_off.verify(tok, directive=tok.directive, action=tok.action, target=tok.target,
                          params={"path": "~/Desktop/a.txt"}, now=1001.0)
    r = Redlines.from_config({"tier1": {"l4_override_normal_policy": False,
                                        "l4_cancelable_default": False,
                                        "irreversible_requires_scope_and_recovery": True}})
    relaxed_ignored = {k for k, _ in r.ignored}
    rec("switch_and_config_cannot_bypass", vr_off.ok is False and vr_off.mode == "normal"
        and r.tier1.l4_override_normal_policy is True
        and "tier1.l4_override_normal_policy" in relaxed_ignored,
        f"off_issue=[{d_off[:36]}] off_verify=({vr_off.ok},{vr_off.mode}) ignored={sorted(relaxed_ignored)}")

    # ---- 7. 不可逆提示不拒绝/不延迟
    vr_ok = g2.verify(tok, directive=tok.directive, action=tok.action, target=tok.target,
                      params={"path": "~/Desktop/a.txt"}, now=1001.0)
    dec = evaluate_l4_override(verify=vr_ok, base_level="L3", base_reasons=("命中不可逆红线",),
                               irreversible=True, recovery_plan=None, irreversible_ack=False)
    st3 = GraceStore(tmp / "grace0.db")
    gm3 = GraceMachine(st3, g2)
    tok0 = issue(g2, target="~/Desktop/z.txt", params={"path": "~/Desktop/z.txt"},
                 now=1000.0, grace_period_ms=0)
    t0 = gm3.schedule(tok0, action=tok0.action, target=tok0.target,
                      params={"path": "~/Desktop/z.txt"}, now=1000.0)
    due0 = gm3.due(now=1000.0)
    rec("irreversible_not_blocked_or_delayed", dec.l4_applied is True and dec.needs_confirm is False
        and dec.recovery_status == "none_declared" and t0.due_at == 1000.0
        and [x.task_id for x in due0] == [t0.task_id],
        f"applied={dec.l4_applied} confirm={dec.needs_confirm} recovery={dec.recovery_status} due_at={t0.due_at}")

    # ---- 8. 独立凭证不阻止主用户清空/自毁
    gp = guard(tmp, name="purge.db")
    t_p = issue(gp, directive="清空所有授权凭证", action="purge_credentials",
                target="sovereign_credentials.db", params={"scope": "credentials"}, now=1000.0)
    issue(gp, now=1000.0)
    d_nopurge = raises(SovereignError, gp.store.purge, t_p.nonce, 1000.5)
    out = gp.purge_credentials(t_p, directive=t_p.directive, action=t_p.action,
                               target=t_p.target, params={"scope": "credentials"},
                               now=1001.0, reason="主用户要求清空")
    log = gp.store.destruction_log()
    rec("l4_can_purge_credentials", d_nopurge.startswith("SovereignError")
        and out["ok"] and out["irrecoverable"] and out["purged"] == 2
        and gp.store.count() == 0 and len(log) == 1 and log[0]["irrecoverable"] == 1,
        f"no_auth_purge=[{d_nopurge[:30]}] purged={out['purged']} tombstone={log[0]['irrecoverable']}")

    # ---- 9. Qoder P1 缺陷回归（本轮已修）
    d_mem = raises(SovereignError, CredentialStore, ":memory:")
    d_gmem = raises(GraceError, GraceStore, ":memory:")
    d_def = raises(SovereignError, SovereignGuard, flags=ON)
    rec("qoder_no_memory_default", all(x.startswith(("SovereignError", "GraceError"))
        for x in (d_mem, d_gmem, d_def)) and not hasattr(gp, "sign_bio_proof"),
        f"cred=[{d_mem[:24]}] grace=[{d_gmem[:24]}] guard_default=[{d_def[:30]}] has_sign={hasattr(gp, 'sign_bio_proof')}")

    gd = guard(tmp, name="dotdot.db")
    td = issue(gd, now=1000.0)
    vd = gd.verify(td, directive=td.directive, action=td.action,
                   target="~/Desktop/../Windows/System32/a.txt",
                   params={"path": "~/Desktop/../Windows/System32/a.txt"}, now=1001.0)
    rec("qoder_dotdot_path_escape", normalize_target("~/Desktop/../Windows/System32") == "~/windows/system32"
        and not vd.ok, f"norm=~/windows/system32 verify_escape={vd.ok}")

    d_p1 = raises(SovereignError, params_hash, {"a": Path("x")})
    d_p2 = raises(SovereignError, params_hash, {1: "a"})
    d_p3 = raises(SovereignError, params_hash, {"a": float("nan")})
    rec("qoder_params_collision", all(x.startswith("SovereignError") for x in (d_p1, d_p2, d_p3))
        and params_hash({"a": 1}) != params_hash({"a": "1"}),
        "non-JSON/非字符串键/NaN 拒绝；1 vs '1' 哈希不同")

    gx = guard(tmp, name="destr.db")
    tx = issue(gx, now=1000.0)
    fake_rec = {"nonce": "deadbeef" * 4, "master_directive_id": "x", "directive_hash": "x",
                "action": "purge_credentials", "target": "x", "params_hash": "x",
                "issued_at": 1.0, "recorded_at": 2.0}
    d_fake = raises(SovereignError, gx.store.record_destruction, fake_rec)
    d_mis = raises(SovereignError, gx.store.record_destruction, dict(
        fake_rec, nonce=tx.nonce, master_directive_id=tx.master_directive_id,
        directive_hash=tx.directive_hash, action="purge_credentials", target=tx.target,
        params_hash=tx.params_hash))
    rec("qoder_destruction_requires_credential", d_fake.startswith("SovereignError")
        and d_mis.startswith("SovereignError") and gx.store.count() == 1,
        f"fake=[{d_fake[:26]}] mismatch=[{d_mis[:26]}] count={gx.store.count()}")

    gz = guard(tmp, name="modify.db")
    sz = GraceStore(tmp / "grace-mod.db")
    gz_m = GraceMachine(sz, gz)
    tz = issue(gz, now=1000.0, grace_period_ms=5000)
    taskz = gz_m.schedule(tz, action=tz.action, target=tz.target,
                          params={"path": "~/Desktop/a.txt"}, now=1000.0)
    assert sz.claim(taskz.task_id, 1005.0, taskz.task_id) is True
    tn = issue(gz, target="~/Desktop/c.txt", params={"path": "~/Desktop/c.txt"},
               now=1005.0, grace_period_ms=3000)
    d_race = raises(GraceError, gz_m.modify, taskz.task_id, new_token=tn, action=tn.action,
                    target=tn.target, params={"path": "~/Desktop/c.txt"}, now=1005.0)
    nt = gz_m._build_task(tn, action=tn.action, now=1005.0)
    atomic_false = sz.replace_pending(taskz.task_id, 1005.0, "modified", nt)
    rec("qoder_grace_modify_race", d_race.startswith("GraceError") and len(sz.all()) == 1
        and sz.get(taskz.task_id).state == GraceState.EXECUTING.value
        and atomic_false is False and sz.get(nt.task_id) is None,
        f"modify_after_claim=[{d_race[:30]}] replace_pending={atomic_false} tasks={len(sz.all())}")

    ge = guard(tmp, name="expiry.db", ttl_s=5)
    se = GraceStore(tmp / "grace-exp.db")
    ge_m = GraceMachine(se, ge)
    te = issue(ge, now=1000.0, grace_period_ms=10000)
    taske = ge_m.schedule(te, action=te.action, target=te.target,
                          params={"path": "~/Desktop/a.txt"}, now=1000.0)
    ran_e = []
    ge_m.run_due(lambda t: ran_e.append(t.task_id) or True, now=1010.0)
    row_e = se.get(taske.task_id)
    rec("qoder_due_expiry_recheck", ran_e == [] and row_e.state == GraceState.FAILED.value
        and row_e.error == "token_expired",
        f"expires_at={te.expires_at} due_at={taske.due_at} ran={ran_e} state={row_e.state} error={row_e.error}")

    for obj in (se, sz, st2, st3, gx, gz, ge, gd, g2, gp, other, g_off):
        try:
            obj.close()
        except Exception:
            pass

    passed = sum(1 for x in OUT if x["ok"])
    print(f"\n通过 {passed} / {len(OUT)}")
    out = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "passed": passed, "total": len(OUT), "items": OUT}
    dst = ROOT / ".uishot" / ("l4-probe-%s.json" % time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
    dst.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"json={dst}")
    return 0 if passed == len(OUT) else 1


if __name__ == "__main__":
    raise SystemExit(main())
