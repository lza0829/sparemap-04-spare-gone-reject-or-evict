#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
拉起对拍：真实 uvicorn 进程 × 同一 SQLite 库，跑“零备块挤测甲”后重启，
核对重启后映射集合、备块计数、块规所听立场与重启前完全一致，并再写一笔确认
重启后仍按同一立场（挤号）行事。只用标准库 + 子进程；不手改业务库。

运行：/tmp/venv/bin/python -I /workspace/verify/restart_check.py
"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import quote
from pathlib import Path

PORT = 12711
BASE = f"http://127.0.0.1:{PORT}/api"
WORK = Path("/tmp/spare-restart-demo")
DB = WORK / "sparemap.db"
LOG = WORK / "uvicorn.log"
REPORT = Path("/workspace/verify/重启拉起记录.md")

CHECKS: list[tuple[str, bool, str]] = []


def check(cell: str, ok: bool, observed: str):
    CHECKS.append((cell, bool(ok), observed))
    print(f"  [{'PASS' if ok else 'FAIL'}] {cell} | {observed}")


def http(method: str, path: str, body=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    url = BASE + quote(path, safe="/")  # 中文路由需百分号编码
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8"))
        except Exception:
            return e.code, {"raw": "<non-json>"}


def wait_health(proc, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出，见 {LOG}")
        try:
            st, _ = http("GET", "/健康")
            if st == 200:
                return
        except Exception:
            time.sleep(0.7)
    raise TimeoutError("等待 uvicorn 健康超时")


def start_server():
    WORK.mkdir(parents=True, exist_ok=True)
    logf = open(LOG, "ab")
    env = os.environ.copy()
    env["SPAREMAP_DB"] = str(DB)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(PORT)],
        cwd="/workspace/backend", env=env, stdout=logf, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    try:
        wait_health(proc)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        logf.close()
        raise
    return proc, logf


def stop_server(proc, logf):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    logf.close()
    time.sleep(1.0)


def ro_counts():
    con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        return {
            "map_main": [dict(r) for r in con.execute(
                "SELECT lba,phys_no,generation,align FROM map_rows WHERE media_id=1 ORDER BY lba")],
            "spare_main": con.execute("SELECT COUNT(*) FROM blocks WHERE media_id=1 AND kind='备用'").fetchone()[0],
            "spare_api_kind_rows": [dict(r) for r in con.execute(
                "SELECT phys_no,kind FROM blocks WHERE media_id=1 AND kind IN ('备用','落空') ORDER BY phys_no")],
            "rules": dict(con.execute("SELECT * FROM block_rules ORDER BY id LIMIT 1").fetchone()),
            "card2_spare": con.execute("SELECT COUNT(*) FROM blocks WHERE media_id=2 AND kind='备用'").fetchone()[0],
            "card2_map": con.execute("SELECT COUNT(*) FROM map_rows WHERE media_id=2").fetchone()[0],
            "trail_kinds": [r[0] for r in con.execute(
                "SELECT kind FROM trail_events WHERE media_id=1 ORDER BY id DESC LIMIT 12")],
        }
    finally:
        con.close()


def scenario_phase(tag: str):
    """返回挤测甲后的状态快照（重启前 / 重启后共用同一套动作的前置已在外部完成）。"""
    rules = http("GET", "/块规")[1]
    print(f"[{tag}] 块规 exhausted={rules['exhausted']}")
    mp = http("GET", "/映射")[1]
    print(f"[{tag}] 映射行数={len(mp)} lbas={[r['lba'] for r in mp]}")
    return mp


def main():
    if WORK.exists():
        import shutil
        shutil.rmtree(WORK)
    WORK.mkdir(parents=True)

    proc, logf = start_server()
    snapshot_before = None
    try:
        # ---- 夹具配置：挤号袋（策略经块规入口配置，场景动作只走写入入口）----
        st, rules = http("POST", "/块规", {"exhausted": "挤掉最大逻辑号"})
        check("重启前·块规置挤号", st == 200 and rules["exhausted"] == "挤掉最大逻辑号", rules.get("exhausted"))

        # ---- 已验证耗尽：标坏 + 写入，吃光物13/14/15 三个空闲备块 ----
        for phys, lba in [(5, 5), (6, 6), (7, 7)]:
            assert http("POST", "/坏块/标记", {"phys_no": phys})[0] == 200
            st, w = http("POST", "/读写/写入", {"lba": lba, "payload": f"耗备-逻{lba}"})
            assert st == 200, w
        counts = ro_counts()
        check("重启前·备块耗尽为零", counts["spare_main"] == 0 and len(http("GET", "/备块")[1]) == 0,
              f"db备用={counts['spare_main']} /备块行={len(http('GET','/备块')[1])}")

        mp = http("GET", "/映射")[1]
        C = max(r["lba"] for r in mp)
        C_phys = next(r["phys_no"] for r in mp if r["lba"] == C)
        print(f"  >> 纸面候选（写前抄录）：最大逻辑号 逻{C} @ 物{C_phys}")
        (WORK / "candidate.txt").write_text(f"{C},{C_phys}\n", encoding="utf-8")

        # ---- ★ 零备块挤测甲 ★ ----
        assert http("POST", "/坏块/标记", {"phys_no": 8})[0] == 200
        st, receipt = http("POST", "/读写/写入", {"lba": 8, "payload": "零备块挤测甲"})
        check("重启前·挤测甲回执200成功", st == 200 and receipt.get("lba") == 8 and receipt.get("phys_no") == C_phys,
              f"HTTP {st} 逻8→物{receipt.get('phys_no')} {receipt.get('align')}")

        mp_after = http("GET", "/映射")[1]
        check("重启前·候选号已出映射", not any(r["lba"] == C for r in mp_after),
              f"rows={len(mp_after)} 候选{C}在={any(r['lba']==C for r in mp_after)}")
        trail = http("GET", "/迁迹")[1]
        ev = next((t for t in trail if t["kind"] == "挤号" and t["lba"] == C), None)
        check("重启前·迁迹挤号事件在", ev is not None and ev["from_phys"] == C_phys,
              json.dumps(ev, ensure_ascii=False)[:160] if ev else "无挤号迹")
        check("重启前·副卡未受影响", ro_counts()["card2_spare"] == 3 and ro_counts()["card2_map"] == 8,
              f"副卡备块={ro_counts()['card2_spare']} 映射={ro_counts()['card2_map']}")

        snapshot_before = ro_counts()
        (WORK / "snapshot-before.json").write_text(
            json.dumps({"map_main": snapshot_before["map_main"],
                        "spare_main": snapshot_before["spare_main"],
                        "rules_exhausted": snapshot_before["rules"]["exhausted"],
                        "card2_spare": snapshot_before["card2_spare"],
                        "card2_map": snapshot_before["card2_map"],
                        "candidate": [C, C_phys]}, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        stop_server(proc, logf)
        print("  >> 服务已停止（模拟拉起前关机）")

    # ---- 拉起：同一库、同一端口重启 ----
    proc, logf = start_server()
    try:
        rules = http("GET", "/块规")[1]
        check("拉起后·块规所听立场仍为挤号", rules.get("exhausted") == "挤掉最大逻辑号",
              rules.get("exhausted"))
        snap_after = ro_counts()
        before = json.loads((WORK / "snapshot-before.json").read_text(encoding="utf-8"))

        map_before = [(r["lba"], r["phys_no"], r["generation"], r["align"])
                      for r in snapshot_before["map_main"]]
        map_after = [(r["lba"], r["phys_no"], r["generation"], r["align"]) for r in snap_after["map_main"]]
        check("拉起后·映射集合与重启前逐行一致", sorted(map_after) == sorted(map_before),
              f"重启后 {len(map_after)} 行；重启前 {len(map_before)} 行")
        check("拉起后·备块计数一致", snap_after["spare_main"] == before["spare_main"] == 0,
              f"重启后备用={snap_after['spare_main']}（重启前 {before['spare_main']}）")
        C, C_phys = map(int, (WORK / "candidate.txt").read_text().splitlines()[0].split(","))
        check("拉起后·被挤候选仍不在映射", not any(r["lba"] == C for r in snap_after["map_main"]),
              f"候选逻{C} 在={any(r['lba']==C for r in snap_after['map_main'])}")
        check("拉起后·副卡计数一致", snap_after["card2_spare"] == before["card2_spare"] == 3
              and snap_after["card2_map"] == before["card2_map"] == 8,
              f"副卡备块={snap_after['card2_spare']} 映射={snap_after['card2_map']}")

        # 拉起后再写一笔零备块：必须仍按挤号处理（集合仍按所听）
        mp = http("GET", "/映射")[1]
        C2 = max(r["lba"] for r in mp)
        C2_phys = next(r["phys_no"] for r in mp if r["lba"] == C2)
        assert http("POST", "/坏块/标记", {"phys_no": 9})[0] == 200
        st, receipt = http("POST", "/读写/写入", {"lba": 9, "payload": "拉起后续挤号"})
        mp2 = http("GET", "/映射")[1]
        ev2 = next((t for t in http("GET", "/迁迹")[1] if t["kind"] == "挤号"), None)
        check("拉起后·连续零备块写入仍挤号成功",
              st == 200 and receipt.get("phys_no") == C2_phys and not any(r["lba"] == C2 for r in mp2)
              and ev2 is not None and ev2["lba"] == C2,
              f"HTTP {st} 逻9→物{receipt.get('phys_no')}；最新挤号=逻{ev2['lba'] if ev2 else None}（候选逻{C2}@物{C2_phys}）")
    finally:
        stop_server(proc, logf)

    # ---- 报告 ----
    passed = sum(1 for _, ok, _ in CHECKS if ok)
    lines = ["# 备块楔 · 拉起对拍记录（真实 uvicorn 重启）\n",
            f"- 数据库：`{DB}`（两阶段同一文件）",
            f"- 结果：{passed}/{len(CHECKS)} 通过\n",
            "| 结果 | 检查格 | 实测 |", "|---|---|---|"]
    for cell, ok, obs in CHECKS:
        lines.append(f"| {'✅' if ok else '❌'} | {cell} | {obs.replace('|', '/')[:240]} |")
    REPORT.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n重启对拍报告：{REPORT}")
    print(f"RESTART CHECK: {passed}/{len(CHECKS)} passed")
    if passed != len(CHECKS):
        sys.exit(1)


if __name__ == "__main__":
    main()
