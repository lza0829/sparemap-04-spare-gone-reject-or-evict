# verify/ · 「零备块挤测甲」验收夹具与纸面

本目录是题面场景 **零备块挤测甲** 的可复现验收包。所有状态都通过**应用自身入口**
（`/坏块/标记`、`/读写/写入`、`/读写/半截`、`/块规`、`/核读/刷新`、`/介质/切换`）构造，
不手改业务库；直接读 sqlite 只用于跨页对账与重启快照对拍。

## 交付物

| 文件 | 作用 | 最近结果 |
|---|---|---|
| `acceptance.py` | 四袋夹具 + 100 个验收格，进程内 FastAPI TestClient，每袋独立临时库；结束自动重写 `纸面记录-自动.md` | **100/100 通过，0 失败** |
| `test_acceptance.py` | pytest 包装，`run_campaign()` 失败即断言 | `1 passed` |
| `restart_check.py` | 标准库真实拉起 uvicorn 两阶段（同一 SQLite 文件、端口 12711），重启后对拍映射/备块/立场并再写一笔 | **12/12 通过** |
| `纸面记录.md` | 主联调纸面：候选号去留核心格 + 题面条款覆盖矩阵 + 代码修正说明 | 人工主报告 |
| `纸面记录-自动.md` | 脚本生成的 100 格逐格明细（含每格观察/期望） | 100 行明细，0 ❌ |
| `重启拉起记录.md` | 重启对拍 12 格结果表（脚本生成） | 12 ✅ |

## 一次跑完

```bash
# 依赖：fastapi uvicorn httpx pytest（本机已在 /tmp/venv）
/tmp/venv/bin/python -I /workspace/verify/acceptance.py     # 100 格
/tmp/venv/bin/python -m pytest /workspace/verify/test_acceptance.py -q
/tmp/venv/bin/python -I /workspace/verify/restart_check.py   # 真实重启 12 格
```

重建虚拟环境（系统 Python 受 PEP 668 保护）：

```bash
python3 -m venv /tmp/venv
/tmp/venv/bin/pip install -i https://pypi.tuna.tsinghua.edu.cn/simple \
  fastapi==0.115.5 uvicorn==0.32.1 httpx pytest
```

> `acceptance.py` 用 `-I` 运行也没问题：它在导入 `app.main` 前自行把 `/workspace/backend`
> 插入 `sys.path`，并通过 `SPAREMAP_DB` 环境变量 + monkeypatch `app.db.DB_PATH`
> 把每袋数据库指到 `tempfile.mkdtemp()` 下的独立文件。

## 四袋分法（有余量 / 零备块绝不混袋）

| 袋 | 数据库 | 块规立场 | 目的 |
|---|---|---|---|
| **R** `bag_reject` | 独立临时库，seed 默认 `拒写` | 拒写 | 零备块挤测甲必须 409 整笔回滚、映射一行不动、候选逻11 留 |
| **E** `bag_evict` | 独立临时库，经 `/块规` 置 `挤掉最大逻辑号` | 挤号 | 零备块挤测甲必须 200 成功、挤掉本卡最大逻11→物11、各页同听 |
| **M** `bag_margin_half` | 独立临时库，默认拒写 | 拒写 | 余量4甲不得误挤；半截失败→错位/落空/在途/待擦→补全读回 |
| **X** `bag_media_scope` | 独立临时库 | 拒写 | 主卡操作不碰副卡；切卡后副卡 8 映射/3 备块可读，切回主卡不变 |

每袋内部严格按题面页序：**先耗尽备块（仅 R/E 需要）→ 写前抄录最大候选号 → 写入挤测甲 →
立即对拍映射与备块 → 查迁迹/盘面/核读/副卡**。核心袋全程不切介质卡。

## 立场决策（为什么默认 seed 不改）

题面原话：块规耗尽策略「只是旁读，题面不把改策略当成这题的分叉」。因此：

- `seed.py` 的默认 `block_rules.exhausted = 拒写` **保持不动**——交付系统的开箱账是
  「整笔拒绝且映射不动」，这是题面允许的两个互斥结果之一，且实现完全原子一致；
- 另一个合法结果「挤掉最大逻辑号」由 `block_rules` 驱动，代码路径已修到同样账实一致，
  并由 E 袋与 `restart_check.py` 用**应用自己的 `/块规` 入口**配置后证明；
- 验收不以改策略替代写入入口，所有场景动作都打 `/读写/写入`。

## 关键不变量（每格都在对）

1. 一次写入结束只有一种账：要么 409 且全事务回滚（映射/备块/盘面/迁迹/日志写前态），
   要么 200 且「挤号 + 迁写」成对、被挤 LBA 从映射与核读册面消失、回执主标仍是写目标。
2. 挤号候选只在**当前激活卡**的映射中取（`map_rows JOIN blocks`，排除写目标本身取次大），
   副卡永不入候选。
3. 完整写入入口才挤号；读出、半截写入均不触发。
4. 连续两笔零备块写入立场一致（R 两拒 / E 两挤），不存在一拒一挤。
5. 重启后映射集合、备块计数、块规立场与重启前一致。

## 注意

- 运行后会生成 `__pycache__/`、`.pytest_cache/`，均为缓存，可删；`纸面记录-自动.md`
  每次跑 `acceptance.py` 会按最新结果重写。
- `restart_check.py` 固定使用 `/tmp/spare-restart-demo/` 与端口 12711，启动前会清掉旧目录；
  脚本结束（含失败）会杀掉自己拉起的进程组，不留 uvicorn。
