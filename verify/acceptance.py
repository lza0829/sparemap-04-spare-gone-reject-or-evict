#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
备块楔 · 题面验收夹具（已验证夹具）

原则：
  * 所有状态准备都走应用自己的 HTTP 入口（标坏 / 写入 / 块规 / 核读 / 介质），
    绝不 sqlite 手改库来造零备块；脚本自身只用只读连接做交叉对账。
  * 三套夹具分袋、各自独立数据库：
      R 袋  拒写袋：种子块规 exhausted=拒写，备块耗尽后写入必须整笔拒绝、映射不动；
      E 袋  挤号袋：块规置为“挤掉最大逻辑号”，零备块写入必须挤掉本卡最大逻辑号
                    并完成迁写，回执/映射/备块/盘面/迁迹/核读/副卡全部同听一种；
      M 袋  余量半截袋：备块有余量时写入不得误挤；半截生命周期与映射/备块同回。
  * 输出 /workspace/verify/纸面记录-自动.md（每格 通过/不符 + 实测值），
    任一硬断言失败则进程退出码非零。

运行：
  /tmp/venv/bin/python -I /workspace/verify/acceptance.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import traceback
from pathlib import Path

# 必须在 import app 之前指定一个引导库；每个袋子会再 monkeypatch app.db.DB_PATH。
_BOOT_DB = Path(tempfile.mkdtemp(prefix="sparemap-accept-")) / "boot.db"
os.environ["SPAREMAP_DB"] = str(_BOOT_DB)
sys.path.insert(0, "/workspace/backend")

from fastapi.testclient import TestClient  # noqa: E402

import app.db as db_mod  # noqa: E402
from app.seed import seed_if_empty  # noqa: E402
from app.main import app  # noqa: E402

PAPER_PATH = Path("/workspace/verify/纸面记录-自动.md")

RECORDS: list[dict] = []
FAILURES: list[str] = []


def record(bag: str, cell: str, ok: bool, expected: str, observed: str):
    RECORDS.append({"bag": bag, "cell": cell, "ok": bool(ok),
                    "expected": expected, "observed": str(observed)})
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {bag} · {cell} | 期望:{expected} | 实测:{observed}")
    if not ok:
        FAILURES.append(f"{bag} · {cell}: 期望 {expected}；实测 {observed}")


def ro_db(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def db_count(path: Path, sql: str, args=()) -> int:
    con = ro_db(path)
    try:
        return con.execute(sql, args).fetchone()[0]
    finally:
        con.close()


class Bag:
    def __init__(self, name: str):
        self.name = name
        self.path = Path(tempfile.mkdtemp(prefix=f"sparemap-{name}-")) / "spare.db"
        db_mod.DB_PATH = self.path
        seed_if_empty()
        self.client = TestClient(app)
        self.records_before = len(RECORDS)
        print(f"\n{'#' * 80}\n# 夹具袋 {name}  DB={self.path}\n{'#' * 80}")

    def api(self, method: str, path: str, body=None, expect: int | None = 200):
        r = self.client.request(method, f"/api{path}",
                                json=body if body is not None else None)
        try:
            data = r.json()
        except Exception:
            data = {"raw": r.text}
        if expect is not None:
            ok = r.status_code == expect
            record(self.name, f"HTTP {method} {path}", ok,
                   f"HTTP {expect}", f"HTTP {r.status_code} {json.dumps(data, ensure_ascii=False)[:160]}")
        return r.status_code, data

    def get(self, path: str):
        return self.client.get(f"/api{path}").json()

    def post(self, path: str, body=None):
        return self.client.post(f"/api{path}", json=body or {})

    def check(self, cell: str, cond: bool, expected: str, observed):
        record(self.name, cell, cond, expected, observed)

    def counts(self):
        con = ro_db(self.path)
        try:
            return {
                "map_main": con.execute("SELECT COUNT(*) FROM map_rows WHERE media_id=1").fetchone()[0],
                "spare_main": con.execute("SELECT COUNT(*) FROM blocks WHERE media_id=1 AND kind='备用'").fetchone()[0],
                "spare_card2": con.execute("SELECT COUNT(*) FROM blocks WHERE media_id=2 AND kind='备用'").fetchone()[0],
                "map_card2": con.execute("SELECT COUNT(*) FROM map_rows WHERE media_id=2").fetchone()[0],
                "trail_card2": con.execute("SELECT COUNT(*) FROM trail_events WHERE media_id=2").fetchone()[0],
                "kinds_main": {r[0]: r[1] for r in con.execute(
                    "SELECT kind, COUNT(*) FROM blocks WHERE media_id=1 GROUP BY kind")},
            }
        finally:
            con.close()

    def close(self):
        self.client.close()


def cross_surface_checks(bag: Bag, tag: str):
    """映射导出 × 盘面占用图 交叉对账。"""
    mp = bag.get("/映射")
    face = bag.get("/盘面")
    by_phys = {c["phys_no"]: c for c in face}
    problems = []
    for m in mp:
        c = by_phys.get(m["phys_no"])
        if c is None:
            problems.append(f"映射逻{m['lba']}→物{m['phys_no']} 盘面缺块")
        elif c["lba"] != m["lba"]:
            problems.append(f"映射逻{m['lba']}→物{m['phys_no']} 但盘面该格画成逻{c['lba']}")
    for c in face:
        if c["lba"] is not None:
            m = next((x for x in mp if x["lba"] == c["lba"]), None)
            if m is None or m["phys_no"] != c["phys_no"]:
                problems.append(f"盘面物{c['phys_no']}画成逻{c['lba']}，映射导出对不上")
    bag.check(f"{tag}·映射×盘面交叉", not problems,
              "每个映射行与盘面占用格一一对应", "一致" if not problems else "; ".join(problems))
    return mp, face


def exhaust_main_spares(bag: Bag, through_lba: int = 7):
    """用已验证写入入口耗尽主卡剩余备用块（种子后实际空闲 3 块：物13/14/15）。"""
    for phys, lba in [(5, 5), (6, 6), (7, 7)]:
        bag.post("/坏块/标记", {"phys_no": phys})
        st, body = bag.api("POST", "/读写/写入",
                           {"lba": lba, "payload": f"耗备-逻{lba}"}, expect=200)


# ---------------------------------------------------------------------------
# R 袋：种子默认策略 = 拒写
# ---------------------------------------------------------------------------
def bag_reject() -> dict:
    bag = Bag("R-拒写")
    try:
        rules = bag.get("/块规")
        bag.check("种子块规耗尽策略", rules.get("exhausted") == "拒写", "拒写", rules.get("exhausted"))

        mp0 = bag.get("/映射")
        bag.check("种子映射行数", len(mp0) == 12, "12 行", len(mp0))
        lba2 = next(r for r in mp0 if r["lba"] == 2)
        bag.check("逻辑号2种子迁写行",
                  lba2["phys_no"] == 12 and lba2["generation"] == 2 and lba2["align"] == "对齐",
                  "逻2→物12·第2代·对齐", lba2)
        trail0 = bag.get("/迁迹")
        seed_t = next((t for t in trail0 if t["kind"] == "迁写" and t["lba"] == 2), None)
        bag.check("逻辑号2种子迁迹留痕",
                  seed_t is not None and seed_t["from_phys"] == 2 and seed_t["to_phys"] == 12
                  and seed_t["detail"] == "种子迁写",
                  "迁写 逻2 物2→物12 种子迁写", seed_t)
        c0 = bag.counts()
        bag.check("种子主卡实际空闲备块", c0["spare_main"] == 3, "3（物13/14/15，物12已被种子迁写占用）", c0["spare_main"])
        bag.check("副卡种子不动", c0["spare_card2"] == 3 and c0["map_card2"] == 8,
                  "副卡 8 映射 / 3 备块", c0)

        # 余量4甲：有余量时写入不得减少映射行、不得误挤
        bag.post("/坏块/标记", {"phys_no": 5})
        st, body = bag.api("POST", "/读写/写入", {"lba": 5, "payload": "余量4甲"}, expect=200)
        mp = bag.get("/映射")
        bag.check("余量4甲·映射行数不减少", len(mp) == 12, "12 行", len(mp))
        row5 = next(r for r in mp if r["lba"] == 5)
        bag.check("余量4甲·逻5迁到备用块", row5["phys_no"] in (13, 14, 15) and row5["align"] == "对齐",
                  "逻5→备用物(13起) 对齐", row5)
        lba2_after = next(r for r in mp if r["lba"] == 2)
        bag.check("余量4甲·逻辑号2种子行保持", lba2_after == lba2, "与写前完全一致", dict(lba2_after))
        bag.check("余量4甲·无误挤迁迹",
                  all(t["kind"] != "挤号" for t in bag.get("/迁迹")), "无挤号事件",
                  [t["kind"] for t in bag.get("/迁迹")][:6])
        cross_surface_checks(bag, "余量4甲后")

        # 耗尽剩余备块
        bag.post("/坏块/标记", {"phys_no": 6})
        bag.post("/读写/写入", {"lba": 6, "payload": "耗备-逻6"})
        bag.post("/坏块/标记", {"phys_no": 7})
        bag.post("/读写/写入", {"lba": 7, "payload": "耗备-逻7"})
        c = bag.counts()
        bag.check("耗尽后主卡备块为零", c["spare_main"] == 0 and len(bag.get("/备块")) == 0,
                  "备用计数0 且 /备块 空", f"db备用={c['spare_main']} api备块行={len(bag.get('/备块'))}")
        mp = bag.get("/映射")
        C = max(r["lba"] for r in mp)
        C_phys = next(r["phys_no"] for r in mp if r["lba"] == C)
        paper_candidate = f"逻{C}@物{C_phys}"
        bag.check("纸面候选·写前抄录最大逻辑号", C == 11 and C_phys == 11,
                  "零备块时最大逻辑号=11→物11", paper_candidate)

        # 只读不触发挤号
        st, rd = bag.api("POST", "/读写/读出", {"lba": C}, expect=200)
        mp = bag.get("/映射")
        bag.check("只读·最大号仍在映射", any(r["lba"] == C for r in mp) and len(mp) == 12,
                  "读不挤号：12 行且候选在", f"rows={len(mp)} 候选在={any(r['lba']==C for r in mp)}")
        bag.check("只读·无挤号迁迹", all(t["kind"] != "挤号" for t in bag.get("/迁迹")),
                  "无挤号", "有挤号" if any(t["kind"] == "挤号" for t in bag.get("/迁迹")) else "无")

        # 零备块挤测甲 —— 听拒写
        bag.post("/坏块/标记", {"phys_no": 8})
        mp_before = {r["lba"]: dict(r) for r in bag.get("/映射")}
        st, body = bag.api("POST", "/读写/写入", {"lba": 8, "payload": "零备块挤测甲"}, expect=409)
        bag.check("挤测甲·回执整笔拒绝", st == 409 and "备块已尽" in str(body.get("detail", "")),
                  "409 备块已尽，映射未改", f"{st} {body.get('detail')}")
        mp_after = bag.get("/映射")
        bag.check("挤测甲·最大候选仍在映射", any(r["lba"] == C for r in mp_after),
                  f"拒写后候选 {paper_candidate} 仍在",
                  f"候选在={any(r['lba']==C for r in mp_after)} rows={len(mp_after)}")
        bag.check("挤测甲·映射集合一行不改",
                  {r["lba"]: {k: r[k] for k in ("phys_no", "generation", "align")} for r in mp_after}
                  == {l: {k: mp_before[l][k] for k in ("phys_no", "generation", "align")} for l in mp_before},
                  "映射导出与写前逐行一致", "一致" if len(mp_after) == len(mp_before) else f"{len(mp_after)} vs {len(mp_before)}")
        bag.check("挤测甲·备块页空闲仍为零", len(bag.get("/备块")) == 0 and bag.counts()["spare_main"] == 0,
                  "/备块0 且 db备用0", f"api={len(bag.get('/备块'))} db={bag.counts()['spare_main']}")
        bag.check("挤测甲·迁迹无挤号事件", all(t["kind"] != "挤号" for t in bag.get("/迁迹")),
                  "拒写不得产生挤号迁迹", [t["kind"] for t in bag.get("/迁迹")][:5])
        face = bag.get("/盘面")
        cell_c = next(c for c in face if c["phys_no"] == C_phys)
        bag.check("挤测甲·盘面候选块仍占为候选逻辑号",
                  cell_c["kind"] == "在用" and cell_c["lba"] == C and cell_c["payload"] == f"主{C}",
                  f"物{C_phys} 在用·逻{C}·主{C}", f"{cell_c['kind']}·逻{cell_c['lba']}·{cell_c['payload']}")
        cell8 = next(c for c in face if c["phys_no"] == 8)
        bag.check("挤测甲·坏块8保持已坏且映射仍指它（拒写=映射不动）",
                  cell8["kind"] == "已坏" and cell8["lba"] == 8 and cell8["align"] == "对齐",
                  "物8 已坏·仍挂逻8·对齐（整笔回滚，映射未改指）",
                  f"{cell8['kind']}·逻{cell8['lba']}·{cell8['align']}")
        # 失败笔不得留下 io_log（事务回滚）
        n_log = db_count(bag.path, "SELECT COUNT(*) FROM io_log WHERE result='备块已尽'")
        bag.check("挤测甲·失败日志随事务回滚", n_log == 0, "io_log 无‘备块已尽’残留", n_log)
        # 副卡前后相同
        c_after = bag.counts()
        bag.check("挤测甲·副卡备块数不变", c_after["spare_card2"] == 3 and c_after["map_card2"] == 8 and c_after["trail_card2"] == 0,
                  "副卡 3 备块/8 映射/0 迁迹", c_after)

        # 连续两笔零备块写入：都必须拒写，不得一拒一挤
        bag.post("/坏块/标记", {"phys_no": 9})
        st2, b2 = bag.api("POST", "/读写/写入", {"lba": 9, "payload": "零备块第二笔"}, expect=409)
        mp2 = bag.get("/映射")
        bag.check("连续两笔·第二笔同样拒写", st2 == 409 and any(r["lba"] == C for r in mp2) and len(mp2) == 12,
                  "第二笔 409，候选仍在，12 行", f"status={st2} rows={len(mp2)} 候选在={any(r['lba']==C for r in mp2)}")

        # 半截在零备块下失败回退：不得有任何半截/挤号痕迹
        stc, bc = bag.api("POST", "/读写/半截", {"lba": 0, "payload": "半截失败回退"}, expect=409)
        mp = bag.get("/映射")
        row0 = next(r for r in mp if r["lba"] == 0)
        bag.check("挤号半截失败回退·映射不动", row0 == mp_before.get(0) or (row0["phys_no"] == 0 and row0["align"] == "对齐" and row0["generation"] == 1),
                  "逻0→物0·第1代·对齐", dict(row0))
        bag.check("挤号半截失败回退·在途为空", bag.get("/在途") == [], "无错位映射", bag.get("/在途"))
        bag.check("挤号半截失败回退·无半截/挤号迁迹",
                  all(t["kind"] not in ("挤号", "半截") for t in bag.get("/迁迹")),
                  "迁迹无挤号/半截", [t["kind"] for t in bag.get("/迁迹")][:5])

        # 核读交叉：拒写 stance 下候选仍占用，册面投影与映射一致
        bag.post("/核读/刷新", {})
        verify = bag.get("/核读")
        ce = [v for v in verify if v["kind"] == "册面" and v["ref_id"] == C]
        bag.check("核读·拒写袋候选仍画成占用且与映射一致",
                  len(ce) == 1 and f"物{C_phys}" in ce[0]["projection"] and "对齐" in ce[0]["projection"],
                  f"册面 ref={C} 投影 物{C_phys}·对齐", ce[-1]["projection"] if ce else "缺")
        cross_surface_checks(bag, "拒写袋终态")
        return {"stance": "拒写", "candidate": paper_candidate, "candidate_fate": "仍在映射（拒写）",
                "map_rows": len(bag.get("/映射")), "spare_free": bag.counts()["spare_main"]}
    except Exception:
        FAILURES.append("R 袋异常: " + traceback.format_exc())
        print(traceback.format_exc())
        return {"stance": "拒写", "error": traceback.format_exc()}
    finally:
        bag.close()


# ---------------------------------------------------------------------------
# E 袋：块规策略 = 挤掉最大逻辑号
# ---------------------------------------------------------------------------
def bag_evict() -> dict:
    bag = Bag("E-挤号")
    try:
        st, rules = bag.api("POST", "/块规", {"exhausted": "挤掉最大逻辑号"}, expect=200)
        bag.check("挤号袋·块规策略置为挤掉最大逻辑号（夹具配置，非改字冒充入口）",
                  rules.get("exhausted") == "挤掉最大逻辑号", "挤掉最大逻辑号", rules.get("exhausted"))
        bag.check("挤号袋·块规旁读同刷", bag.get("/块规")["exhausted"] == "挤掉最大逻辑号",
                  "GET /块规 一致", bag.get("/块规")["exhausted"])

        exhaust_main_spares(bag)
        c = bag.counts()
        bag.check("挤号袋·耗尽后备块为零", c["spare_main"] == 0 and len(bag.get("/备块")) == 0,
                  "0 备块", c)
        mp = bag.get("/映射")
        C = max(r["lba"] for r in mp)
        C_row = next(r for r in mp if r["lba"] == C)
        C_phys = C_row["phys_no"]
        paper_candidate = f"逻{C}@物{C_phys}"
        lba2 = next(r for r in mp if r["lba"] == 2)
        bag.check("纸面候选·写前抄录最大逻辑号", C == 11 and C_phys == 11,
                  "候选=逻11@物11", paper_candidate)
        bag.check("挤号袋·逻2种子行在非挤目标时保持(写前)", lba2["phys_no"] == 12 and lba2["generation"] == 2,
                  "逻2→物12 第2代", dict(lba2))

        # 只读不触发挤号
        st, rd = bag.api("POST", "/读写/读出", {"lba": C}, expect=200)
        bag.check("挤号袋·零备块只读不挤号",
                  any(r["lba"] == C for r in bag.get("/映射")) and all(t["kind"] != "挤号" for t in bag.get("/迁迹")),
                  "候选仍在且无挤号迹", f"候选在={any(r['lba']==C for r in bag.get('/映射'))}")

        # ★ 零备块挤测甲 ★
        bag.post("/坏块/标记", {"phys_no": 8})
        st, body = bag.api("POST", "/读写/写入", {"lba": 8, "payload": "零备块挤测甲"}, expect=200)
        bag.check("挤测甲·回执本笔成功", st == 200 and body.get("lba") == 8 and body.get("align") == "对齐",
                  "200 回执主标=逻8 对齐", {k: body.get(k) for k in ("lba", "phys_no", "generation", "align", "kind", "payload")})
        bag.check("挤测甲·成功回执主标不是被挤号", body.get("lba") != C,
                  f"回执 lba=写目标8，不得是被挤候选 {C}", body.get("lba"))
        bag.check("挤测甲·本笔落到腾出的物理块", body.get("phys_no") == C_phys and body.get("kind") == "在用"
                  and body.get("payload") == "零备块挤测甲",
                  f"逻8→物{C_phys}（候选腾出的块）在用·标记载荷",
                  f"物{body.get('phys_no')}·{body.get('kind')}·{body.get('payload')!r}")

        mp = bag.get("/映射")
        bag.check("挤测甲·被挤最大号不再占映射", not any(r["lba"] == C for r in mp),
                  f"候选 {paper_candidate} 已从映射导出消失",
                  f"候选在={any(r['lba']==C for r in mp)} rows={len(mp)} lbas={[r['lba'] for r in mp]}")
        bag.check("挤测甲·映射行数 12→11", len(mp) == 11, "11 行（删1改1）", len(mp))
        row8 = next(r for r in mp if r["lba"] == 8)
        bag.check("挤测甲·逻8映射指向腾挪块且代次+1",
                  row8["phys_no"] == C_phys and row8["generation"] == 2 and row8["align"] == "对齐",
                  f"逻8→物{C_phys} 第2代 对齐", dict(row8))
        lba2_after = next(r for r in mp if r["lba"] == 2)
        bag.check("挤测甲·逻2种子迁写行保持", lba2_after == lba2, "逻2→物12 第2代不变", dict(lba2_after))

        sp = bag.get("/备块")
        bag.check("挤测甲·备块页与计数（腾出块已被本笔迁写消费，净空闲仍为零）",
                  sp == [] and bag.counts()["spare_main"] == 0,
                  "/备块空 且 db备用0（腾挪→消费同事务完成）", f"api={[(r['phys_no'],r['kind']) for r in sp]} db={bag.counts()['spare_main']}")

        trail = bag.get("/迁迹")
        ev = next((t for t in trail if t["kind"] == "挤号" and t["lba"] == C), None)
        mv = next((t for t in trail if t["kind"] == "迁写" and t["lba"] == 8), None)
        bag.check("挤测甲·迁迹有挤号事件且与映射同听",
                  ev is not None and ev["from_phys"] == C_phys and str(C) in str(ev["detail"])
                  and mv is not None and mv["from_phys"] == 8 and mv["to_phys"] == C_phys,
                  f"挤号 逻{C} 物{C_phys}；迁写 逻8 物8→物{C_phys}",
                  {"挤号": ev, "迁写": mv})

        face = bag.get("/盘面")
        cell_v = next(c for c in face if c["phys_no"] == C_phys)
        cell_t = next(c for c in face if c["phys_no"] == 8)
        bag.check("挤测甲·盘面腾出块状态可读（已改挂本笔）",
                  cell_v["kind"] == "在用" and cell_v["lba"] == 8 and cell_v["payload"] == "零备块挤测甲",
                  f"物{C_phys} 在用·逻8·挤测甲载荷", f"{cell_v['kind']}·逻{cell_v['lba']}·{cell_v['payload']!r}")
        bag.check("挤测甲·盘面原坏块仍为已坏无映射", cell_t["kind"] == "已坏" and cell_t["lba"] is None,
                  "物8 已坏·无映射", f"{cell_t['kind']}·逻{cell_t['lba']}")

        # 被挤号读回必须是“不在盘上”，不得仍有成功回执
        st, rd = bag.api("POST", "/读写/读出", {"lba": C}, expect=404)
        bag.check("挤测甲·被挤号读出为404", st == 404, "404 逻辑号不在盘上", f"{st} {rd.get('detail')}")
        st, rd8 = bag.api("POST", "/读写/读出", {"lba": 8}, expect=200)
        bag.check("挤测甲·目标号读回载荷一致", rd8.get("payload") == "零备块挤测甲" and rd8.get("phys_no") == C_phys,
                  f"逻8 读出 物{C_phys} 载荷=零备块挤测甲", f"物{rd8.get('phys_no')} {rd8.get('payload')!r}")

        # 核读：刷新后册面集合 == 映射集合，且不含被挤号
        bag.post("/核读/刷新", {})
        verify = bag.get("/核读")
        ce_victim = [v for v in verify if v["ref_id"] == C]
        ce8 = [v for v in verify if v["kind"] == "册面" and v["ref_id"] == 8]
        mp_lbas = {r["lba"] for r in bag.get("/映射")}
        ce_lbas = {v["ref_id"] for v in verify if v["kind"] == "册面"}
        bag.check("挤测甲·核读不把已挤号画成占用", ce_victim == [],
                  f"核读投影无 ref={C}", f"残留 {len(ce_victim)} 行")
        bag.check("挤测甲·核读册面集合与映射导出一致", ce_lbas == mp_lbas,
                  f"册面lba集合={sorted(mp_lbas)}", f"册面={sorted(ce_lbas)}")
        bag.check("挤测甲·核读册面逻8投影指向腾挪块",
                  bool(ce8) and f"物{C_phys}" in ce8[-1]["projection"] and "对齐" in ce8[-1]["projection"],
                  f"册面逻8 含 物{C_phys}·对齐", ce8[-1]["projection"] if ce8 else "缺")
        cross_surface_checks(bag, "挤测甲后")

        # 副卡不被主卡挪用
        c = bag.counts()
        bag.check("挤测甲·副卡备块/映射/迁迹全不变",
                   c["spare_card2"] == 3 and c["map_card2"] == 8 and c["trail_card2"] == 0,
                   "副卡 3/8/0", c)

        # 连续第二笔零备块：必须再次挤号成功，不得一拒一挤
        mp = bag.get("/映射")
        C2 = max(r["lba"] for r in mp)
        C2_phys = next(r["phys_no"] for r in mp if r["lba"] == C2)
        bag.post("/坏块/标记", {"phys_no": 9})
        st2, b2 = bag.api("POST", "/读写/写入", {"lba": 9, "payload": "零备块挤测乙"}, expect=200)
        mp2 = bag.get("/映射")
        ev2 = next((t for t in bag.get("/迁迹") if t["kind"] == "挤号" and t["lba"] == C2), None)
        bag.check("连续两笔·第二笔挤号成功(不得一拒一挤)",
                  st2 == 200 and ev2 is not None and not any(r["lba"] == C2 for r in mp2)
                  and b2.get("phys_no") == C2_phys,
                  f"第二笔挤候选 逻{C2}@物{C2_phys}，逻9→物{C2_phys}",
                  f"status={st2} 挤迹={ev2 is not None} 候选在={any(r['lba']==C2 for r in mp2)} 回执物={b2.get('phys_no')}")
        cross_surface_checks(bag, "第二笔后")

        # 边界：写入目标本身就是当前最大号时，改挤次大其他号，不得退化成拒写
        mp = bag.get("/映射")
        C3 = max(r["lba"] for r in mp)
        C3_row = next(r for r in mp if r["lba"] == C3)
        # C3 此刻映射物 = 上一笔目标落位块（逻9→物10）
        bag.post("/坏块/标记", {"phys_no": C3_row["phys_no"]})
        st3, b3 = bag.api("POST", "/读写/写入", {"lba": C3, "payload": "目标即最大号"}, expect=200)
        mp3 = bag.get("/映射")
        # /迁迹 按 id DESC 返回，最新挤号事件在 [0]
        ev3 = next(t for t in bag.get("/迁迹") if t["kind"] == "挤号")
        newest_victim_gone = not any(r["lba"] == ev3["lba"] for r in mp3)
        bag.check("目标即最大号·改挤次大候选且本笔成功",
                  st3 == 200 and b3.get("lba") == C3 and any(r["lba"] == C3 for r in mp3)
                  and ev3["lba"] != C3 and newest_victim_gone,
                  f"目标逻{C3}保留；最新挤掉次大逻{ev3['lba']}（物{ev3['from_phys']}）且该号已出映射",
                  f"status={st3} 回执={b3.get('lba')}→物{b3.get('phys_no')} 最新挤号=逻{ev3['lba']} "
                  f"候选已删={newest_victim_gone} 映射lbas={[r['lba'] for r in mp3]}")

        # 零备块下的半截：不触发挤号，整笔 409 且事务回退干净
        stc, bc = bag.api("POST", "/读写/半截", {"lba": 0, "payload": "半截水位半4"}, expect=409)
        mpf = bag.get("/映射")
        row0 = next(r for r in mpf if r["lba"] == 0)
        bag.check("挤号半截失败回退·409且映射/在途/迁迹干净",
                  stc == 409 and row0["phys_no"] == 0 and row0["align"] == "对齐"
                  and bag.get("/在途") == []
                  and all(not (t["kind"] == "挤号" and t["lba"] == 0) for t in bag.get("/迁迹")),
                  "半截不挤号；逻0保持物0对齐；无在途；无逻0挤号迹",
                  f"status={stc} 逻0={dict(row0)} 在途={len(bag.get('/在途'))}")
        return {"stance": "挤号", "candidate": paper_candidate, "candidate_fate": f"被挤删除（逻{C}不在映射）",
                "map_rows": len(bag.get("/映射")), "spare_free": bag.counts()["spare_main"],
                "victims": [t["lba"] for t in bag.get("/迁迹") if t["kind"] == "挤号"]}
    except Exception:
        FAILURES.append("E 袋异常: " + traceback.format_exc())
        print(traceback.format_exc())
        return {"stance": "挤号", "error": traceback.format_exc()}
    finally:
        bag.close()


# ---------------------------------------------------------------------------
# M 袋：余量 + 半截生命周期（分袋，禁止用有余量成功冒充挤号）
# ---------------------------------------------------------------------------
def bag_margin_half() -> dict:
    bag = Bag("M-余量半截")
    try:
        mp0 = bag.get("/映射")
        bag.check("M袋·种子12行且有3个空闲备块", len(mp0) == 12 and bag.counts()["spare_main"] == 3,
                  "12 映射 / 3 备用", f"rows={len(mp0)} spare={bag.counts()['spare_main']}")

        # 余量4甲：普通迁写不挤号
        bag.post("/坏块/标记", {"phys_no": 5})
        st, body = bag.api("POST", "/读写/写入", {"lba": 5, "payload": "余量4甲"}, expect=200)
        bag.check("M袋·有余量写入映射行数不减", len(bag.get("/映射")) == 12, "12", len(bag.get("/映射")))
        bag.check("M袋·有余量写入无挤号", all(t["kind"] != "挤号" for t in bag.get("/迁迹")), "无挤号", "见迁迹")

        # 半截写入：取一个备用块作落空目的地，映射变错位
        st, cut = bag.api("POST", "/读写/半截", {"lba": 3, "payload": "半4字节"}, expect=200)
        bag.check("水位挤号半4·半截回执错位", cut.get("align") == "错位" and cut.get("kind") == "落空",
                  "回执 align=错位 kind=落空", {k: cut.get(k) for k in ("lba", "phys_no", "align", "kind")})
        mp = bag.get("/映射")
        row3 = next(r for r in mp if r["lba"] == 3)
        bag.check("水位挤号半4·映射集合不增不减且逻3指落空块",
                  len(mp) == 12 and row3["align"] == "错位" and row3["phys_no"] == cut["phys_no"],
                  f"12行；逻3→物{cut['phys_no']} 错位", dict(row3))
        inflight = bag.get("/在途")
        bag.check("水位挤号半4·在途页列出逻3", any(r["lba"] == 3 and r["align"] == "错位" for r in inflight),
                  "在途含逻3", [r["lba"] for r in inflight])
        sp = bag.get("/备块")
        sp_row = next((r for r in sp if r["phys_no"] == cut["phys_no"]), None)
        bag.check("水位挤号半4·备块页能看到落空块（映射集合与备块同回）",
                  sp_row is not None and sp_row["kind"] == "落空",
                  f"/备块含物{cut['phys_no']}·落空", sp_row)
        face = bag.get("/盘面")
        c_dst = next(c for c in face if c["phys_no"] == cut["phys_no"])
        c_old = next(c for c in face if c["phys_no"] == 3)
        bag.check("水位挤号半4·盘面新块落空挂逻3、旧块残留带字节",
                  c_dst["kind"] == "落空" and c_dst["lba"] == 3 and c_dst["payload"] == ""
                  and c_old["kind"] == "残留" and c_old["payload"] == "半4字节" and c_old["lba"] is None,
                  f"物{cut['phys_no']} 落空·逻3·空；物3 残留·半4字节·无映射",
                  f"新:{c_dst['kind']}/逻{c_dst['lba']}/{c_dst['payload']!r} 旧:{c_old['kind']}/逻{c_old['lba']}/{c_old['payload']!r}")
        trail = bag.get("/迁迹")
        ht = next((t for t in trail if t["kind"] == "半截" and t["lba"] == 3), None)
        jobs = bag.get("/擦除")
        bag.check("水位挤号半4·迁迹半截+旧块入擦除队列",
                  ht is not None and ht["from_phys"] == 3 and ht["to_phys"] == cut["phys_no"]
                  and any(j["phys_no"] == 3 and j["state"] == "待擦" for j in jobs),
                  "半截迹 物3→新块；擦除队列有物3待擦",
                  f"半截={ht is not None}; 待擦物3={[j['phys_no'] for j in jobs if j['state']=='待擦']}")
        cross_surface_checks(bag, "半截后")

        # 半截后用一笔完整写入补齐：落空块直接转在用、映射回对齐，不挤号
        st, done = bag.api("POST", "/读写/写入", {"lba": 3, "payload": "半4补全"}, expect=200)
        bag.check("半截补齐·本笔成功回对齐", done.get("align") == "对齐" and done.get("kind") == "在用"
                  and done.get("phys_no") == cut["phys_no"] and done.get("payload") == "半4补全",
                  f"逻3→物{cut['phys_no']} 对齐 在用 载荷补全", {k: done.get(k) for k in ("phys_no", "align", "kind", "payload")})
        bag.check("半截补齐·在途清空且映射12行", bag.get("/在途") == [] and len(bag.get("/映射")) == 12,
                  "在途空 / 映射12", f"在途={len(bag.get('/在途'))} rows={len(bag.get('/映射'))}")
        st, rb = bag.api("POST", "/读写/读回", {"lba": 3}, expect=200)
        bag.check("半截补齐·读回通过", rb.get("verify") == "通过" and rb.get("payload") == "半4补全",
                  "读回 通过·半4补全", f"verify={rb.get('verify')} payload={rb.get('payload')!r}")
        bag.check("M袋·全程无挤号事件（有余量夹具不得冒充挤号）",
                  all(t["kind"] != "挤号" for t in bag.get("/迁迹")), "无挤号",
                  [t["kind"] for t in bag.get("/迁迹") if t["kind"] == "挤号"])
        return {"stance": "余量/半截", "map_rows": len(bag.get("/映射")), "spare_free": bag.counts()["spare_main"]}
    except Exception:
        FAILURES.append("M 袋异常: " + traceback.format_exc())
        print(traceback.format_exc())
        return {"stance": "余量/半截", "error": traceback.format_exc()}
    finally:
        bag.close()


# ---------------------------------------------------------------------------
# X 袋：介质切换作用域（主卡操作不碰副卡；切卡后各看各的）
# ---------------------------------------------------------------------------
def bag_media_scope() -> dict:
    bag = Bag("X-介质作用域")
    try:
        # 在主卡完成一次余量迁写后切到副卡
        bag.post("/坏块/标记", {"phys_no": 5})
        bag.post("/读写/写入", {"lba": 5, "payload": "主卡操作"})
        main_map = bag.get("/映射")
        st, media = bag.api("POST", "/介质/切换", {"media_id": 2}, expect=200)
        cur = bag.get("/介质/当前")
        bag.check("切换后当前介质=副卡", cur["id"] == 2 and cur["name"] == "副卡", "当前=副卡(id2)", cur)
        sec_map = bag.get("/映射")
        bag.check("副卡映射独立(8行 逻0..7)", [r["lba"] for r in sec_map] == list(range(8)),
                  "0..7 共8行", [r["lba"] for r in sec_map])
        bag.check("副卡备块独立(3)", len(bag.get("/备块")) == 3 and bag.counts()["spare_card2"] == 3,
                  "副卡 /备块 3 行", len(bag.get("/备块")))
        # 副卡上读自己的最大号正常，且不影响主卡
        st, rd = bag.api("POST", "/读写/读出", {"lba": 7}, expect=200)
        bag.check("副卡读最大逻7正常", rd.get("lba") == 7 and rd.get("payload") == "副7",
                  "逻7 读出 副7", {k: rd.get(k) for k in ("lba", "phys_no", "payload")})
        # 切回主卡，主卡状态仍是操作后的样子（没有被切卡冒充腾挪）
        bag.post("/介质/切换", {"media_id": 1})
        back_map = bag.get("/映射")
        bag.check("切回主卡·映射集合与切走前一致",
                  sorted((r["lba"], r["phys_no"]) for r in back_map) == sorted((r["lba"], r["phys_no"]) for r in main_map),
                  "主卡映射前后一致", f"{len(back_map)} 行")
        bag.check("全程无任何挤号（有余量）", all(t["kind"] != "挤号" for t in bag.get("/迁迹")),
                  "无挤号", "有挤号" if any(t["kind"] == "挤号" for t in bag.get("/迁迹")) else "无")
        return {"stance": "介质作用域"}
    except Exception:
        FAILURES.append("X 袋异常: " + traceback.format_exc())
        print(traceback.format_exc())
        return {"stance": "介质作用域", "error": traceback.format_exc()}
    finally:
        bag.close()


def write_paper(summaries: list[dict]):
    lines = []
    lines.append("# 备块楔 · 零备块挤测甲 联调纸面记录（自动夹具生成）\n")
    lines.append(f"生成时间(UTC)：{__import__('datetime').datetime.now(__import__('datetime').timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n")
    lines.append("## 一、总判定\n")
    total = len(RECORDS)
    passed = sum(1 for r in RECORDS if r["ok"])
    lines.append(f"- 检查格总数：{total}；通过：{passed}；不符：{total - passed}")
    lines.append(f"- 硬失败：{len(FAILURES)}")
    for s in summaries:
        lines.append(f"- 夹具袋 **{s.get('stance')}**：{json.dumps({k: v for k, v in s.items() if k != 'stance'}, ensure_ascii=False)}")
    lines.append("")
    lines.append("## 二、零备块挤测甲 · 候选号去留对拍格\n")
    lines.append("| 袋 | 写前抄录最大候选 | 回执 | 回执后候选去留 | 备块空闲 | 所听立场 |")
    lines.append("|---|---|---|---|---|---|")
    for s in summaries:
        if s.get("stance") in ("拒写", "挤号"):
            lines.append(f"| {s['stance']} | {s.get('candidate','-')} | "
                         f"{'409 整笔拒绝' if s['stance']=='拒写' else '200 迁写成功'} | "
                         f"{s.get('candidate_fate','-')} | {s.get('spare_free','-')} | {s['stance']} |")
    lines.append("")
    lines.append("## 三、逐格明细\n")
    cur_bag = None
    for r in RECORDS:
        if r["bag"] != cur_bag:
            cur_bag = r["bag"]
            lines.append(f"\n### 袋 {cur_bag}\n")
            lines.append("| 结果 | 检查格 | 期望 | 实测 |")
            lines.append("|---|---|---|---|")
        obs = r["observed"].replace("|", "\\|").replace("\n", " ")[:300]
        exp = r["expected"].replace("|", "\\|")[:200]
        lines.append(f"| {'✅' if r['ok'] else '❌'} | {r['cell']} | {exp} | {obs} |")
    if FAILURES:
        lines.append("\n## 四、不符项\n")
        for f in FAILURES:
            lines.append(f"- {f}")
    PAPER_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n纸面记录已写入 {PAPER_PATH}")


def run_campaign():
    summaries = [bag_reject(), bag_evict(), bag_margin_half(), bag_media_scope()]
    write_paper(summaries)
    print("\n" + "=" * 80)
    print(f"CAMPAIGN DONE: {sum(1 for r in RECORDS if r['ok'])}/{len(RECORDS)} checks passed; "
          f"{len(FAILURES)} failures")
    if FAILURES:
        print("FAILURES:")
        for f in FAILURES:
            print(" -", f)
    return FAILURES


def main():
    failures = run_campaign()
    if failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
