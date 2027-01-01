"""CA-14 / 需求 item 9 · 功能开关。

这一组测试要钉住的是**"能关掉"这件事本身**，不是开关的默认值。
新功能一旦写进主路径，"能不能关"就不再是配置问题，而是代码有没有留门
的问题 —— 等到出事才想关，会发现编排器已经在 turn() 中间被调用了。

关键断言：
    1. 不写配置 = 全关 = 老行为
    2. `"false"` 不能变成 True（bool("false") 是 True，这个坑会静默打开功能）
    3. 写错的键要**看得见**，不能静默忽略
    4. 旧键名（orchestrator / dag / checkpoint / parallel）仍然生效，
       但要被标成 legacy —— 直接不认会让用户的配置静默失效
    5. 新名压过旧名（同一段里两个都写时，结果不能取决于行序）

不需要 pytest，直接 python tests/test_flags.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jarvis.core.flags import ALIASES, KNOWN, Flags  # noqa: E402

PASS, FAIL = [], []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print(f"  [ok]   {name}")
    except AssertionError as e:
        FAIL.append((name, str(e)))
        print(f"  [FAIL] {name} -> {e}")
    except Exception as e:
        FAIL.append((name, f"{type(e).__name__}: {e}"))
        print(f"  [FAIL] {name} -> {type(e).__name__}: {e}")


def t_default_all_off():
    """默认值必须是"什么都没变"。这是唯一能保证老配置行为不变的写法。"""
    f = Flags()
    assert f.as_dict() == {k: False for k in KNOWN}, f.as_dict()
    assert "全部关闭" in f.fallback_note(), f.fallback_note()


def t_empty_config_all_off():
    """配置里没有 [features] 段时，返回的是全关，不是抛错。
    老配置文件不该因为少一段而起不来。"""
    for raw in (None, {}, [], "x", 0):
        f = Flags.from_config(raw)
        assert f.as_dict() == {k: False for k in KNOWN}, (raw, f.as_dict())


def t_names_are_the_frozen_five():
    """键名是定死的，不能是别的写法。

    单独钉一遍的理由：这些名字会出现在配置、审计 extra、/api/state
    三处，任何一处改了名，另外两处的历史数据就对不上了。

    **第五个（`planner_enabled`）是 C 阶段加的。** 加它是按"一个开关
    只关一件事"来的：规划层要是拆错了任务，你希望只关它、保留编排器，
    而不是把整套编排都关掉 —— 那等于连"单动作也走状态机"一起放弃了。
    """
    assert set(KNOWN) == {"orchestrator_enabled", "planner_enabled", "dag_enabled",
                          "checkpoint_enabled", "concurrent_enabled"}, set(KNOWN)


def t_string_false_is_false():
    """**bool("false") 是 True。** 写 `orchestrator_enabled = "false"` 的人
    本意是关掉，如果这里变成 True，等于用户亲手关了一个功能却把它打开了。"""
    for v in ("false", "off", "0", "关"):
        assert Flags.from_config({"orchestrator_enabled": v}).orchestrator_enabled is False, v


def t_truthy_spellings():
    """手写配置时 true/on/1/开 都会出现，都要认。"""
    for v in (True, 1, "true", "TRUE", "on", "yes", "1", "开", "是"):
        assert Flags.from_config({"dag_enabled": v}).dag_enabled is True, v


def t_unknown_keys_are_visible():
    """拼错的键不能静默忽略 —— 静默忽略表现为"我明明开了它却没生效"，
    这是最难查的一类问题。"""
    f = Flags.from_config({"orchestrater_enabled": True,
                           "orchestrator_enabled": True})
    assert f.orchestrator_enabled is True, f
    assert "orchestrater_enabled" in f.unknown, f.unknown


def t_unknown_key_does_not_crash():
    f = Flags.from_config({"nope": "whatever"})
    assert f.unknown == ("nope",), f.unknown
    assert f.as_dict() == {k: False for k in KNOWN}


def t_case_insensitive_keys():
    assert Flags.from_config({"Orchestrator_Enabled": True}).orchestrator_enabled is True


# ------------------------------------------------------------ 旧键名兼容

def t_legacy_names_still_work():
    """老配置文件里写的是 `orchestrator = true`。直接不认 = 用户的开关
    静默失效，而他会以为是功能坏了 —— 这正是这个文件最想避免的事。"""
    f = Flags.from_config({"orchestrator": True, "dag": "on",
                           "checkpoint": 1, "parallel": True})
    assert f.orchestrator_enabled is True, f
    assert f.dag_enabled is True, f
    assert f.checkpoint_enabled is True, f
    # parallel 和 concurrent 是同一个东西的两个说法，不是两个开关
    assert f.concurrent_enabled is True, f
    # planner_enabled 是 C 阶段加的，老配置里没有对应的旧名 ——
    # 它保持关着，其余四个为真。老配置不该因为多了个开关就全变样。
    assert f.as_dict() == {**{k: True for k in KNOWN},
                           "planner_enabled": False}, f.as_dict()


def t_legacy_names_are_reported():
    """老名字仍然生效，但要能提示"该改名了"。不报的话，用户永远不会知道
    新写法是什么，下一代再改名时又是一轮静默失效。"""
    f = Flags.from_config({"orchestrator": True})
    assert f.legacy == ("orchestrator",), f.legacy
    assert f.unknown == (), "旧名不该被当成写错"


def t_legacy_not_reported_when_new_present():
    """新旧同时出现时不算"遗留" —— 用户显然知道新名字，旧名只是没删干净。
    留着提示就是喊狼来了，喊几次之后真拼错的那条也没人看了。"""
    f = Flags.from_config({"orchestrator": True, "orchestrator_enabled": True})
    assert f.legacy == (), f.legacy


def t_new_name_beats_legacy():
    """同一段里两个都写、值还相反时，必须有个确定的答案。

    **新名赢。** 按行序后者覆盖前者的写法会让结果取决于两个键谁先出现，
    而那个顺序在 TOML 里是随手排的 —— 排查时会看到"同样的配置，结果不一样"。
    """
    for order in ({"orchestrator": True, "orchestrator_enabled": False},
                  {"orchestrator_enabled": False, "orchestrator": True}):
        f = Flags.from_config(order)
        assert f.orchestrator_enabled is False, (order, f)


def t_alias_table_is_consistent():
    """别名表里的每个值都必须是真开关名。写错一个字的后果是
    "配了但没生效"，而且不会报错 —— 它只是被当成 unknown 丢掉了。"""
    for old, new in ALIASES.items():
        assert new in KNOWN, f"{old} → {new} 不是已知开关"
        assert old not in KNOWN, f"{old} 同时是旧名和新名"


def t_on_accepts_both_names():
    f = Flags.from_config({"dag_enabled": True})
    assert f.on("dag_enabled") is True
    assert f.on("dag") is True, "on() 不认旧名的话，调用方得自己维护一张映射表"


# ------------------------------------------------------------ 其它

def t_with_flag_returns_new():
    """frozen 的意义：已经交出去的 Flags 不会被别人悄悄改掉。
    如果原地改，一个读过它做决策的模块会在下次读时得到另一个答案。"""
    a = Flags()
    b = a.with_flag("orchestrator_enabled", True)
    assert a.orchestrator_enabled is False, "原对象被改了"
    assert b.orchestrator_enabled is True
    assert a is not b


def t_with_flag_accepts_legacy_name():
    assert Flags().with_flag("orchestrator", True).orchestrator_enabled is True


def t_with_flag_unknown_raises():
    try:
        Flags().with_flag("nope", True)
        raise AssertionError("未知开关没抛错")
    except KeyError:
        pass


def t_describe_shape():
    rows = Flags.from_config({"dag_enabled": True}).describe()
    assert len(rows) == len(KNOWN), len(rows)
    names = {r["name"] for r in rows}
    assert names == set(KNOWN), names
    dag = [r for r in rows if r["name"] == "dag_enabled"][0]
    assert dag["on"] is True and dag["desc"], dag
    # 关着的项要有一句"关着时走哪条路"，否则用户不知道关掉意味着什么
    off = [r for r in rows if not r["on"]]
    assert off and all(r["fallback"] for r in off), off


def t_fallback_note_names_the_off_ones():
    """一句话要说清"哪些没开"，不能只说"降级了" ——
    用户看到"降级"只会问"降了什么"。"""
    note = Flags.from_config({"orchestrator_enabled": True}).fallback_note()
    assert "orchestrator_enabled" in note, note
    assert "dag_enabled" in note and "checkpoint_enabled" in note, note
    assert "concurrent_enabled" in note, note


def t_all_on_note():
    f = Flags.from_config({k: True for k in KNOWN})
    assert f.fallback_note() == "全部开启", f.fallback_note()


def t_unknown_value_treated_as_off():
    """认不出来的值一律当"关"。宁可少开，不要误开 ——
    误开的代价是用户以为某条路径没启用，实际它在跑。"""
    assert Flags.from_config({"dag_enabled": "maybe"}).dag_enabled is False


if __name__ == "__main__":
    print("CA-14 / item 9 · 功能开关\n")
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
