# 02 · 输入冻结与身份核验（WP00）

生成时间（UTC）：2027-01-01T11:40Z ｜ 脚本：`00-input-frozen/freeze_and_verify_input.py`（SHA-256 `3760b5e0f2b027e2aba91129ad171419016e1f001726914ada8f4a5baa1741b1`）
证据：`00-input-frozen/input-freeze.json`（SHA-256 `cf957f1c2d538f943de7cffcd62da645e72259211b2063bbd100268d62538189`，200,430 B）

## 1. 输入基线

唯一输入：`C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-POST-CORRECTION-01-CLOSURE`

| 核验项 | 声明 | 实测 | 结果 |
|---|---|---|---|
| MANIFEST 文件数 / 字节 | 869 / 1,038,514,347 | 869 / 逐文件一致 | PASS（869/869） |
| SHA256SUMS 行数 | 870（含 MANIFEST 自身） | 870/870 匹配 | PASS |
| ZIP SHA-256 | `cf07737e6f95a70ec60bc13fa8a5fd332524bdb2dbdc844785c5d40bfa25e6d0` | 同 | PASS |
| ZIP 字节 | 1,021,499,908 | 同 | PASS |
| ZIP 成员数 / 解压字节 | 871 / 1,038,823,128 | 同，CRC 全通过（testzip=None） | PASS |
| 磁盘文件（含排除项） | — | 875 文件 / 2,060,325,352 B | 说明 |

磁盘 875 = MANIFEST 869 + 6 个被 MANIFEST 明确排除的对象（`11-archive/` 4 个、`09-evidence/archive-verification.json`、`10-logs/build-archive.out`）。无"未登记且未排除"的多余文件。

## 2. 工作区隔离

- 独立复审目录：`C:\Users\SHAONVDEMENG\Desktop\DLOS-ENGINEERING-RELIABILITY-AND-BASELINE-CLOSURE-ROUND04-03-PREDEPLOY-FINAL-REVIEW-01`
- 输入包全程只读；唯一一次对输入包内文件的 git 读取均使用 `--no-optional-locks`（不会刷新 `.git/index`）。
- 整改只发生在 `10-candidate-remediation/remediation-candidate/`（从冻结候选复制的 711 个非 `.git` 文件，复制时逐文件 SHA 断言一致）。
- 独立测试根：`E:\DLOS-PREDEPLOY-REVIEW-TEST`（见 07 号报告），`E:\Jarvis` 全程只读。

## 3. 身份核验结论

- 输入包内部一致性（MANIFEST / SHA256SUMS / ZIP sidecar）**PASS**。
- 冻结候选副本的"树摘要"声明值与实测不一致（仅 `.git/index`），见 04 号报告 F-WP01-01；不阻塞依赖该输入的工作，因为 774/775 个文件（含全部源码）与清单和源目录逐字节一致，且 10 个部署登记文件身份全部核验通过。
