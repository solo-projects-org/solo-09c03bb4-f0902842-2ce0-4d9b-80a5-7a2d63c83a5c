#!/usr/bin/env python3
"""端到端实测脚本（不依赖 pytest）：

场景1 基本流程：上传对照 -> 报送 -> 整表替换 -> 无对照退回 -> 按版号下载
场景2 换表退回：更换对照（含剔除警告）-> 旧卷面报送被整笔退回 -> 新卷面报送成功
场景3 交错补报：换表重算期间，其他卷型的补报先发布（且快照仍用已发布的旧对照）
场景4 页面冒烟：各 GET 页面状态码
场景5 换表中断恢复：发布前失败/停机 -> 沿用最后一次发布的对照，重启后也一样
"""
import csv
import io
import json
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import create_app  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLES = os.path.join(ROOT, "samples")

PASS, FAIL = [], []


def check(name, cond, extra=""):
    if cond:
        PASS.append(name)
        print(f"  PASS {name}")
    else:
        FAIL.append(name)
        print(f"  FAIL {name}  {extra}")


def make_client(delay=0.0):
    tmpdir = tempfile.mkdtemp(prefix="examdb_")
    dbpath = os.path.join(tmpdir, "test.db")
    app = create_app({
        "DATABASE": dbpath,
        "MAPPING_RECOMPUTE_DELAY_SECONDS": delay,
        "TESTING": True,
    })
    return app, app.test_client(), dbpath


def query(dbpath, sql, args=()):
    conn = sqlite3.connect(dbpath)
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def upload_mapping(client, paper_type, filename):
    with open(os.path.join(SAMPLES, filename), "rb") as f:
        data = f.read()
    return client.post(
        "/api/mappings",
        data={"paper_type": paper_type, "file": (io.BytesIO(data), filename)},
        content_type="multipart/form-data",
    )


def upload_report(client, site, paper_type, filename=None, csv_text=None):
    if csv_text is None:
        with open(os.path.join(SAMPLES, filename), "rb") as f:
            data = f.read()
        fname = filename
    else:
        data = csv_text.encode("utf-8")
        fname = filename or "inline.csv"
    return client.post(
        "/api/reports",
        data={"site": site, "paper_type": paper_type, "file": (io.BytesIO(data), fname)},
        content_type="multipart/form-data",
    )


def get_version(client, vid):
    r = client.get(f"/api/versions/{vid}")
    assert r.status_code == 200, f"version {vid} not found"
    return r.get_json()


def active_mapping_id(dbpath, paper_type):
    rows = query(
        dbpath,
        "SELECT id FROM mapping_versions WHERE paper_type = ? AND active = 1",
        (paper_type,),
    )
    return rows[0][0] if rows else None


def download(client, vid):
    r = client.get(f"/versions/{vid}/download")
    assert r.status_code == 200
    return r.get_data(as_text=True)


def parse_agg(csv_text):
    rows = list(csv.reader(io.StringIO(csv_text)))
    header, body = rows[0], rows[1:]
    out = {}
    for r in body:
        out[(r[0], r[1])] = {header[i]: int(r[i]) for i in range(2, len(header))}
    return header, out


# ---- 独立计算的期望值（不复用被测代码） ----

def load_mapping_csv(filename):
    m = {}
    with open(os.path.join(SAMPLES, filename), newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            m[(r["paper_qno"], r["paper_option"])] = (r["bank_qno"], r["bank_option"])
    return m


def load_report_csv(filename):
    rows = []
    with open(os.path.join(SAMPLES, filename), newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            rows.append((r["paper_qno"], r["paper_option"], int(r["count"])))
    return rows


def expected_contrib(mapping, reports):
    out = {}
    for rep in reports:
        for pq, po, c in rep:
            key = mapping.get((pq, po))
            if key is None:
                continue
            out[key] = out.get(key, 0) + c
    return out


def agg_matches(agg, pt_col, expected):
    for key, v in expected.items():
        row = agg.get(key)
        if row is None or row[f"{pt_col}_count"] != v:
            print(f"    不符: {key} 期望 {pt_col}={v} 实际 {row}")
            return False
    return True


# ---------------------------------------------------------------- 场景1

def test_basic_flow():
    print("== 场景1：基本报送、整表替换、无对照退回、按版号下载 ==")
    app, c, db = make_client()

    j = upload_mapping(c, "A", "mapping_A.csv").get_json()
    check("上传卷型A对照表 -> 发布 v1", j["ok"] and j["version_id"] == 1, str(j))
    j = upload_mapping(c, "B", "mapping_B.csv").get_json()
    check("上传卷型B对照表 -> 发布 v2", j["ok"] and j["version_id"] == 2, str(j))

    j = upload_report(c, "site01", "A", "report_site01_A.csv").get_json()
    check("site01 报送 A 卷 -> v3", j["ok"] and j["version_id"] == 3, str(j))
    j = upload_report(c, "site01", "B", "report_site01_B.csv").get_json()
    check("site01 报送 B 卷 -> v4", j["ok"] and j["version_id"] == 4, str(j))
    j = upload_report(c, "site02", "B", "report_site02_B.csv").get_json()
    check("site02 报送 B 卷 -> v5", j["ok"] and j["version_id"] == 5, str(j))

    mapA = load_mapping_csv("mapping_A.csv")
    mapB = load_mapping_csv("mapping_B.csv")
    expA = expected_contrib(mapA, [load_report_csv("report_site01_A.csv")])
    expB = expected_contrib(
        mapB, [load_report_csv("report_site01_B.csv"), load_report_csv("report_site02_B.csv")]
    )
    header, agg = parse_agg(download(c, 5))
    check(
        "v5 汇总列为 题库题号/选项/总计/各卷型",
        header == ["bank_qno", "bank_option", "total_count", "A_count", "B_count"],
        str(header),
    )
    check("v5 A 卷数值与独立计算一致", agg_matches(agg, "A", expA))
    check("v5 B 卷数值与独立计算一致", agg_matches(agg, "B", expB))
    ok = all(
        agg[k]["total_count"] == expA.get(k, 0) + expB.get(k, 0)
        for k in set(expA) | set(expB)
    )
    check("v5 总计 = 各卷型之和", ok)

    # 同一考点同一卷型重报 -> 整表替换
    j = upload_report(c, "site01", "A", "report_site01_A_resubmit.csv").get_json()
    check("site01 重报 A 卷 -> v6", j["ok"] and j["version_id"] == 6, str(j))
    expA2 = expected_contrib(mapA, [load_report_csv("report_site01_A_resubmit.csv")])
    _, agg6 = parse_agg(download(c, 6))
    check("v6 中 A 卷为重报数值（整表替换、未叠加）", agg_matches(agg6, "A", expA2))
    check(
        "v6 中 A 卷未残留旧报送（如题库1选项A=111 而非 11+111）",
        agg6[("1", "A")]["A_count"] == 111,
        str(agg6.get(("1", "A"))),
    )
    _, agg5 = parse_agg(download(c, 5))
    check("v5 快照仍是当时数值（按版号下载当时的汇总）", agg_matches(agg5, "A", expA))

    # 报送项找不到对照 -> 整笔退回
    r = upload_report(c, "site03", "B", csv_text="paper_qno,paper_option,count\n99,A,5\n1,A,3\n")
    j = r.get_json()
    check(
        "含无对照项的报送被整笔退回(400)",
        r.status_code == 400 and not j["ok"] and any("99" in e for e in j["errors"]),
        str(j),
    )
    check("退回后未发布新版本", c.get("/api/versions/7").status_code == 404)
    check("退回后未写入任何报送记录", query(db, "SELECT COUNT(*) FROM reports WHERE site='site03'")[0][0] == 0)
    check("退回后版本数不变", query(db, "SELECT MAX(id) FROM versions")[0][0] == 6)

    # 其他格式类退回
    r = upload_report(c, "site01", "Z", "report_site01_A.csv")
    check("未建对照的卷型报送被拒", r.status_code == 400 and "尚未上传对照表" in str(r.get_json()), str(r.get_json()))
    r = upload_report(c, "site01", "A", csv_text="paper_qno,paper_option,count\n1,A,5\n1,A,6\n")
    check("报送表内重复行被拒", r.status_code == 400 and "重复" in str(r.get_json()), str(r.get_json()))
    r = upload_report(c, "site01", "A", csv_text="paper_qno,paper_option,count\n1,A,abc\n")
    check("人数非整数被拒", r.status_code == 400 and "非负整数" in str(r.get_json()), str(r.get_json()))
    r = c.post(
        "/api/mappings",
        data={"paper_type": "A", "file": (io.BytesIO(b"paper_qno,bank_qno\n1,1\n"), "bad.csv")},
        content_type="multipart/form-data",
    )
    check("对照表缺列被拒", r.status_code == 400 and "缺少必需列" in str(r.get_json()), str(r.get_json()))
    check("各类退回均未写入报送记录", query(db, "SELECT COUNT(*) FROM reports")[0][0] == 4)
    check("各类退回均未新增版本", query(db, "SELECT MAX(id) FROM versions")[0][0] == 6)
    check("退回后 A 卷生效对照未变", query(db, "SELECT COUNT(*) FROM mapping_versions WHERE paper_type='A' AND active=1")[0][0] == 1)


# ---------------------------------------------------------------- 场景2

def test_mapping_change_and_rejection():
    print("== 场景2：换表重算（含剔除警告）、换表后旧卷面报送退回 ==")
    app, c, db = make_client()
    upload_mapping(c, "A", "mapping_A.csv")
    upload_mapping(c, "B", "mapping_B.csv")
    upload_report(c, "site01", "A", "report_site01_A.csv")
    upload_report(c, "site01", "B", "report_site01_B.csv")

    # 换表：A 卷 v2 —— 卷面1..4保留但选项 A<->B、C<->D 对调；卷面第5题取消
    j = upload_mapping(c, "A", "mapping_A_v2.csv").get_json()
    mvid_v2 = j.get("mapping_version_id")
    check("更换 A 卷对照表 -> 发布 v5", j["ok"] and j["version_id"] == 5, str(j))
    check(
        "换表重算产生 4 条剔除警告（site01 卷面第5题4个选项）",
        len(j["warnings"]) == 4 and all(w["paper_qno"] == "5" and w["site"] == "site01" for w in j["warnings"]),
        str(j["warnings"]),
    )
    mapA2 = load_mapping_csv("mapping_A_v2.csv")
    # 换表发布采用该考点最后生效的报表（report_site01_A.csv）按新对照重算
    expA = expected_contrib(mapA2, [load_report_csv("report_site01_A.csv")])
    _, agg = parse_agg(download(c, 5))
    check("v5 用最后生效报表按新对照重算（选项已对调）", agg_matches(agg, "A", expA))
    check("v5 中题库第5题 A 卷人数为 0（卷面5已取消）", agg[("5", "A")]["A_count"] == 0, str(agg.get(("5", "A"))))
    mapB = load_mapping_csv("mapping_B.csv")
    expB = expected_contrib(mapB, [load_report_csv("report_site01_B.csv")])
    check("v5 中 B 卷数值不受 A 卷换表影响", agg_matches(agg, "B", expB))

    # 换表退回：按旧卷面（含第5题）报送 -> 整笔退回，对照与统计均不动
    state_before = query(db, "SELECT contribution_json FROM paper_state WHERE paper_type='A'")[0][0]
    r = upload_report(c, "site01", "A", "report_site01_A.csv")
    j = r.get_json()
    check("换表后按旧卷面报送被整笔退回(400)", r.status_code == 400 and not j["ok"], str(j))
    check("退回原因指明找不到对照的题号5", any("题号5" in e for e in j["errors"]), str(j["errors"]))
    check("退回后未发布新版本", query(db, "SELECT MAX(id) FROM versions")[0][0] == 5)
    check("退回后 A 卷统计未改动", query(db, "SELECT contribution_json FROM paper_state WHERE paper_type='A'")[0][0] == state_before)
    check("退回后对照表未改动（仍是 v2）", query(db, "SELECT id FROM mapping_versions WHERE paper_type='A' AND active=1")[0][0] == mvid_v2)
    check("退回后旧报送仍是最后生效报表", query(
        db,
        "SELECT COUNT(*) FROM effective_reports er JOIN reports r ON r.id=er.report_id"
        " WHERE er.site='site01' AND er.paper_type='A' AND r.filename='report_site01_A.csv'",
    )[0][0] == 1)

    # 按新卷面报送成功
    j = upload_report(c, "site01", "A", "report_site01_A_v2.csv").get_json()
    check("按新对照报送 -> 发布 v6", j["ok"] and j["version_id"] == 6, str(j))
    expA3 = expected_contrib(mapA2, [load_report_csv("report_site01_A_v2.csv")])
    _, agg6 = parse_agg(download(c, 6))
    check("v6 中 A 卷为新报送数值", agg_matches(agg6, "A", expA3))
    check("v6 无剔除警告", get_version(c, 6)["warnings"] == [])


# ---------------------------------------------------------------- 场景3

def test_interleaved_publish():
    print("== 场景3：换表重算期间，其他卷型的补报先发布 ==")
    app, c, db = make_client(delay=1.5)
    upload_mapping(c, "A", "mapping_A.csv")
    upload_mapping(c, "B", "mapping_B.csv")
    upload_report(c, "site01", "A", "report_site01_A.csv")
    upload_report(c, "site01", "B", "report_site01_B.csv")  # v1..v4
    published_a = active_mapping_id(db, "A")  # 换表发布前已生效的旧对照

    result = {}

    def do_mapping_change():
        c2 = app.test_client()
        try:
            result["mapping"] = upload_mapping(c2, "A", "mapping_A_v2.csv").get_json()
        except Exception as e:  # noqa: BLE001
            result["error"] = repr(e)

    t = threading.Thread(target=do_mapping_change)
    t0 = time.time()
    t.start()
    time.sleep(0.3)  # 让换表请求先进入重算（人为延时 1.5 秒）
    j = upload_report(c, "site02", "B", "report_site02_B.csv").get_json()
    check("A 卷换表重算期间，B 卷补报提交成功", j.get("ok") is True, str(j))
    t.join()
    mj = result.get("mapping", {})
    check("换表请求无异常", "error" not in result, result.get("error", ""))
    check("A 卷换表最终也成功发布", mj.get("ok") is True, str(mj))
    vb, va = j["version_id"], mj["version_id"]
    check(f"B 卷补报版本 v{vb} 先于 A 卷换表版本 v{va} 发布", vb < va, f"vb={vb} va={va}")
    check("换表重算确实耗时（人为延时生效）", time.time() - t0 >= 1.5)

    mapA = load_mapping_csv("mapping_A.csv")
    mapB = load_mapping_csv("mapping_B.csv")
    expA_old = expected_contrib(mapA, [load_report_csv("report_site01_A.csv")])
    expB_new = expected_contrib(
        mapB, [load_report_csv("report_site01_B.csv"), load_report_csv("report_site02_B.csv")]
    )
    _, aggb = parse_agg(download(c, vb))
    check(f"v{vb}（先发布）：A 卷仍是旧对照数值", agg_matches(aggb, "A", expA_old))
    check(f"v{vb}（先发布）：B 卷已含 site02 补报", agg_matches(aggb, "B", expB_new))
    # 未发布的新对照不得提前进入其他卷型的快照：
    # 新对照（v2）增加而旧对照（v1）没有的题库选项不得提前出现在 v{vb} 的汇总行中；
    # 且快照中 A 卷的对照版号必须是当时已发布的旧对照。
    keys_old = set(expA_old)
    mapA2 = load_mapping_csv("mapping_A_v2.csv")
    keys_new_only = {
        k for k in expected_contrib(mapA2, [load_report_csv("report_site01_A.csv")])
        if k not in keys_old
    }
    agg_keys = set(aggb)
    check(
        f"v{vb}（先发布）：汇总不含新对照独有的题库选项",
        not (keys_new_only & agg_keys),
        f"泄漏={sorted(keys_new_only & agg_keys)}",
    )
    check(
        f"v{vb}（先发布）：汇总行与旧对照覆盖口径一致",
        agg_keys == keys_old,
        f"多出={sorted(agg_keys - keys_old)} 缺少={sorted(keys_old - agg_keys)}",
    )
    meta_b = get_version(c, vb)["meta"]
    check(
        f"v{vb}（先发布）：汇总中 A 卷对照版号为已发布的旧对照",
        meta_b["A"]["mapping_version_id"] == published_a,
        f"{meta_b.get('A')} vs {published_a}",
    )

    mapA2 = load_mapping_csv("mapping_A_v2.csv")
    expA_new = expected_contrib(mapA2, [load_report_csv("report_site01_A.csv")])
    _, agga = parse_agg(download(c, va))
    check(f"v{va}（换表）：A 卷按新对照重算（用最后生效报表）", agg_matches(agga, "A", expA_new))
    check(f"v{va}（换表）：B 卷保留补报数值", agg_matches(agga, "B", expB_new))
    check(f"v{va} 含 4 条剔除警告", len(get_version(c, va)["warnings"]) == 4)


def test_publish_includes_committed_unpublished_report():
    """其他卷型的补报已提交生效、但其版本尚未发布时，本卷型发布的新版仍须纳入。"""
    print("== 场景3b：新版纳入其他卷型已生效（尚未发布版本）的补报 ==")
    app, c, db = make_client()
    upload_mapping(c, "A", "mapping_A.csv")
    upload_mapping(c, "B", "mapping_B.csv")
    upload_report(c, "site01", "A", "report_site01_A.csv")
    upload_report(c, "site01", "B", "report_site01_B.csv")

    # 模拟 A 卷补报：effective_reports 已切换，但该请求尚未走到“发布版本”
    with app.app_context():
        from app import logic
        from app.db import get_db
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        with open(os.path.join(SAMPLES, "report_site01_A_resubmit.csv"), "rb") as f:
            data = f.read()
        logic.submit_report(
            conn, "site01", "A", logic.parse_report_csv(io.BytesIO(data)),
            "report_site01_A_resubmit.csv",
        )
        conn.commit()

    # B 卷补报发布：其快照应纳入 A 卷这笔已生效的补报
    j = upload_report(c, "site01", "B", "report_site01_B.csv").get_json()
    check("B 卷报送发布新版本", j.get("ok") is True, str(j))
    _, agg = parse_agg(download(c, j["version_id"]))
    expA = expected_contrib(
        load_mapping_csv("mapping_A.csv"),
        [load_report_csv("report_site01_A_resubmit.csv")],
    )
    check("新版纳入 A 卷已生效但尚未发布版本的补报",
          agg_matches(agg, "A", expA))
    check("A 卷数值为重报值（未叠加旧报送）",
          agg[("1", "A")]["A_count"] == expA[("1", "A")],
          str(agg.get(("1", "A"))))


# ---------------------------------------------------------------- 场景4

def test_pages():
    print("== 场景4：页面冒烟 ==")
    app, c, db = make_client()
    upload_mapping(c, "A", "mapping_A.csv")
    upload_report(c, "site01", "A", "report_site01_A.csv")
    for path in ["/", "/versions", "/versions/1", "/versions/2",
                 "/versions/2/download", "/upload/mapping", "/upload/report"]:
        r = c.get(path)
        check(f"GET {path} -> 200", r.status_code == 200, str(r.status_code))
    check("GET /versions/999 -> 404", c.get("/versions/999").status_code == 404)
    r = c.get("/versions/2/download")
    check("下载响应为 CSV 附件", "attachment" in r.headers.get("Content-Disposition", "")
          and r.mimetype == "text/csv", str(r.headers))


# ---------------------------------------------------------------- 场景5

CRASH_CHILD = r'''
"""子进程：上传 A 卷新对照表后卡在“重算”中，由父进程强杀以模拟停机。"""
import io, os, sys
sys.path.insert(0, {root!r})
from app import create_app
app = create_app({{"DATABASE": os.environ["CRASH_DB"],
                   "MAPPING_RECOMPUTE_DELAY_SECONDS": 30}})
c = app.test_client()
with open(os.path.join({root!r}, "samples", "mapping_A_v2.csv"), "rb") as f:
    data = f.read()
print("POSTING", flush=True)
c.post("/api/mappings",
       data={{"paper_type": "A", "file": (io.BytesIO(data), "mapping_A_v2.csv")}},
       content_type="multipart/form-data")
print("DONE", flush=True)
'''


def test_interrupted_mapping_change():
    print("== 场景5：换表发布前中断，重启后沿用最后一次发布的对照 ==")
    tmpdir = tempfile.mkdtemp(prefix="examdb_crash_")
    dbpath = os.path.join(tmpdir, "test.db")
    app = create_app({
        "DATABASE": dbpath,
        "MAPPING_RECOMPUTE_DELAY_SECONDS": 0.0,
        "TESTING": True,
    })
    c = app.test_client()

    upload_mapping(c, "A", "mapping_A.csv")          # v1, m1
    j = upload_report(c, "site01", "A", "report_site01_A.csv")  # v2
    check("准备：旧对照 + 旧卷面报送已发布", j.get_json().get("version_id") == 2)

    script = os.path.join(tmpdir, "crash_child.py")
    with open(script, "w", encoding="utf-8") as f:
        f.write(CRASH_CHILD.format(root=ROOT))
    child = subprocess.Popen(
        [sys.executable, script],
        env={**os.environ, "CRASH_DB": dbpath},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    first = child.stdout.readline()
    check("子进程已写入暂存对照、进入重算", first.strip() == "POSTING", first)
    time.sleep(0.8)
    child.send_signal(signal.SIGKILL)   # 模拟重算期间停机
    child.wait()
    m1 = query(dbpath, "SELECT id FROM mapping_versions WHERE paper_type='A' AND active=1")
    check("停机时生效对照仍是最后一次发布的 m1", m1 == [(1,)],
          str(m1))
    staged = query(dbpath, "SELECT COUNT(*) FROM mapping_versions WHERE paper_type='A' AND active=0")
    check("停机时新对照以暂存形式存在（未生效）", staged[0][0] == 1, str(staged))

    # 重启
    app2 = create_app({
        "DATABASE": dbpath,
        "MAPPING_RECOMPUTE_DELAY_SECONDS": 0.0,
        "TESTING": True,
    })
    c2 = app2.test_client()
    m1 = query(dbpath, "SELECT id FROM mapping_versions WHERE paper_type='A' AND active=1")
    check("重启后生效对照仍为 m1", m1 == [(1,)], str(m1))
    staged = query(dbpath, "SELECT COUNT(*) FROM staged_mappings")
    check("重启后清理了未发布的暂存对照", staged[0][0] == 0, str(staged))

    # 重启后按旧卷面报送仍可用（沿用旧对照），按新卷面报送被拒
    r = upload_report(c2, "site01", "A", "report_site01_A.csv")
    check("重启后按旧卷面（含卷面第5题）报送成功（沿用最后发布的对照）",
          r.status_code == 200, str(r.get_json()))
    # 旧、新对照都没有的卷面题仍被整笔退回
    r = upload_report(c2, "site01", "A", csv_text="paper_qno,paper_option,count\n99,A,9\n")
    check("重启后无对照项报送仍被整笔退回(400)", r.status_code == 400, str(r.get_json()))
    # 重启后汇总仍按旧对照统计
    _, agg = parse_agg(download(c2, 3))
    mapA = load_mapping_csv("mapping_A.csv")
    expA = expected_contrib(mapA, [load_report_csv("report_site01_A.csv")])
    check("重启后新版本汇总仍按旧对照", agg_matches(agg, "A", expA))
    check("重启后汇总中 A 卷对照版号为 m1",
          get_version(c2, 3)["meta"]["A"]["mapping_version_id"] == 1)

    # 失败路径（发布步骤抛异常）：直接调用逻辑接口模拟“发布前失败”
    conn = sqlite3.connect(dbpath, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        with app2.app_context():
            from app import logic
            conn.execute("BEGIN IMMEDIATE")
            mvid_bad = logic.replace_mapping(conn, "A", [], "broken.csv")
            conn.commit()
            conn.execute("BEGIN IMMEDIATE")
            logic.activate_mapping(conn, "A", mvid_bad)
            conn.rollback()  # 模拟发布事务失败回滚
        check("发布事务回滚后生效对照仍为 m1",
              query(dbpath, "SELECT id FROM mapping_versions WHERE paper_type='A' AND active=1") == [(1,)])
        # 模拟调用方失败清理
        with app2.app_context():
            conn.execute("BEGIN IMMEDIATE")
            logic.discard_staged_mapping(conn, mvid_bad)
            conn.commit()
        check("失败清理后暂存对照行已删除",
              query(dbpath, "SELECT COUNT(*) FROM mapping_versions WHERE id=? AND active=0", (mvid_bad,))[0][0] == 0)
        check("失败清理后暂存标记已删除",
              query(dbpath, "SELECT COUNT(*) FROM staged_mappings WHERE mapping_version_id=?", (mvid_bad,))[0][0] == 0)
    finally:
        conn.close()

    # 旧版按版号下载仍是当时的快照
    old = download(c2, 2)
    _, agg2 = parse_agg(old)
    check("旧版 v2 的 CSV 仍可原样下载且为旧对照口径",
          agg_matches(agg2, "A", expA))


if __name__ == "__main__":
    test_basic_flow()
    test_mapping_change_and_rejection()
    test_interleaved_publish()
    test_publish_includes_committed_unpublished_report()
    test_pages()
    test_interrupted_mapping_change()
    print(f"\n通过 {len(PASS)} 项，失败 {len(FAIL)} 项")
    if FAIL:
        print("失败项：")
        for name in FAIL:
            print(" -", name)
        sys.exit(1)
    print("全部通过。")
