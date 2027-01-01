"""验证 v0.3 修正后的认证语义。只碰逻辑，不碰 UI。"""
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.security import voice as voice_mod  # noqa: E402
from jarvis.security.gate import Gate  # noqa: E402
from jarvis.security.vault import Vault  # noqa: E402

PW = "jarvis-demo-2026"
ok_all = True


def check(name, cond, extra=""):
    global ok_all
    ok_all = ok_all and bool(cond)
    print(f"  {'PASS' if cond else 'FAIL'}  {name}{('  ' + str(extra)) if extra else ''}")


def fresh():
    d = Path(tempfile.mkdtemp(prefix="jarvis-auth-"))
    v = Vault(d)
    v.create(PW)                      # 走 UI 默认路径：不传 policy
    return d, v, Gate(v)


print("=" * 66)
print("1. 默认策略 / 密码本身")
print("=" * 66)
d, v, g = fresh()
check("默认策略是仅密码", v.policy == "password", v.policy)
check("policy_explicit 为 False", v.status()["policy_explicit"] is False)

r = g.unlock(password=PW)
check("正确密码可解锁", r["ok"] is True, r.get("reason_code"))
check("通过的因子是 password", r["passed"] == ["password"], r["passed"])

r = g.unlock(password="wrong-password")
check("错误密码被拒", r["ok"] is False and r["reason_code"] == "bad_password", r["reason_code"])
check("错误密码计入失败", v._data["lockout"]["failures"] == 1, v._data["lockout"])

print()
print("=" * 66)
print("2. 录入生物特征不该偷偷升级策略（这次报错的真凶）")
print("=" * 66)
# 直接塞一个声纹模板，绕开麦克风
import numpy as np  # noqa: E402
vec = np.random.RandomState(0).rand(voice_mod.N_MFCC * 3).astype(np.float32)
v.set_template("voice", voice_mod.to_bytes(vec), {"dim": int(vec.size)})
check("已录入声纹", v.enabled_factors() == ["voice"], v.enabled_factors())
check("策略仍然是仅密码", v.policy == "password", v.policy)

r = g.unlock(password=PW)
check("录了声纹后，单输密码依然能进", r["ok"] is True, r.get("reason_code"))
check("失败计数已清零", v._data["lockout"]["failures"] == 0, v._data["lockout"])

print()
print("=" * 66)
print("3. 用户显式选择「密码+生物」后：正确密码缺因子 ≠ 密码错误")
print("=" * 66)
v.set_policy("password+biometric")
check("策略已生效", v.policy == "password+biometric", v.policy)

before = v._data["lockout"]["failures"]
r = g.unlock(password=PW)
check("不放行", r["ok"] is False)
check("原因码是 need_factor 而不是 bad_password", r["reason_code"] == "need_factor", r["reason_code"])
check("missing 指出还缺生物因子", r["missing"] == ["face|voice"], r["missing"])
check("密码是对的，不记失败", v._data["lockout"]["failures"] == before,
      f'{before} -> {v._data["lockout"]["failures"]}')

# 连点 6 次正确密码，仍不该被锁
for _ in range(6):
    g.unlock(password=PW)
check("连点 6 次正确密码也不会被锁", v.locked_for() == 0, v.locked_for())

r = g.unlock(password="nope")
check("密码真错时才算失败", r["reason_code"] == "bad_password"
      and v._data["lockout"]["failures"] == 1, v._data["lockout"])

print()
print("=" * 66)
print("4. 锁定与解锁策略降级")
print("=" * 66)
d2, v2, g2 = fresh()
for i in range(5):
    r = g2.unlock(password=f"bad-{i}")
check("5 次错误后锁定", v2.locked_for() > 0, f"{v2.locked_for()}s")
r = g2.unlock(password=PW)
check("锁定期间正确密码也进不去", r["ok"] is False and r["reason_code"] == "locked", r["reason_code"])

# 策略要生物但一项没录 → 降级，不能死锁
v2.set_policy("password")          # 先显式设回密码
v2._data["policy"] = "password+biometric"   # 手动伪造一个"要生物但没录"的状态
check("没有生物模板时降级为仅密码", v2.policy == "password", v2.policy)

print()
print("=" * 66)
print("4.5 L3 复核（reauth）")
print("=" * 66)
d4, v4, g4 = fresh()
r = g4.reauth(PW)
check("正确密码放行", r["ok"] is True and r["reason_code"] == "ok", r)
check("复核不发会话", "session" not in r, list(r))
r = g4.reauth("wrong-one")
check("错误密码拒绝", r["ok"] is False and r["reason_code"] == "bad_password", r)
check("复核失败也计数", v4._data["lockout"]["failures"] == 1, v4._data["lockout"])
# 复核成功后不该清掉失败计数：它是"再证明一次"，不是一次完整登录
r = g4.reauth(PW)
check("复核成功不清失败计数", v4._data["lockout"]["failures"] == 1,
      v4._data["lockout"]["failures"])
for i in range(6):
    g4.reauth("bad")
r = g4.reauth(PW)
check("锁定期内正确密码也不放行", r["ok"] is False and r["reason_code"] == "locked",
      r["reason_code"])

print()
print("=" * 66)
print("5. 未初始化")
print("=" * 66)
d3 = Path(tempfile.mkdtemp(prefix="jarvis-auth-"))
v3 = Vault(d3)
g3 = Gate(v3)
r = g3.unlock(password="whatever")
check("未初始化返回 not_initialized", r["reason_code"] == "not_initialized", r["reason_code"])
check("未初始化不抛异常", isinstance(r, dict))

for p in (d, d2, d3):
    shutil.rmtree(p, ignore_errors=True)

print()
print("=" * 66)
print("  全部通过" if ok_all else "  有失败项")
print("=" * 66)
sys.exit(0 if ok_all else 1)
