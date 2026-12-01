"""HTTP 路由：页面 + JSON API。"""
import csv
import io
import json

from flask import (
    Blueprint, Response, abort, current_app, jsonify, render_template, request,
)

from . import logic
from .db import get_db

bp = Blueprint("main", __name__)


def _paper_lock(paper_type):
    return current_app.extensions["paper_locks"].get(paper_type)


def _csv_rows(csv_text):
    return list(csv.reader(io.StringIO(csv_text)))


def _discard_staged(conn, mvid):
    """清理发布失败/中断的暂存对照（短写事务，失败不影响原生效对照）。"""
    try:
        if conn.in_transaction:
            conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        logic.discard_staged_mapping(conn, mvid)
        conn.commit()
    except Exception:  # noqa: BLE001
        conn.rollback()
        current_app.logger.exception("清理暂存对照失败（不影响已生效对照）")


# ------------------------------------------------------------------ 页面

@bp.get("/")
def index():
    conn = get_db()
    version = conn.execute(
        "SELECT * FROM versions ORDER BY id DESC LIMIT 1"
    ).fetchone()
    states = conn.execute(
        "SELECT * FROM paper_state ORDER BY paper_type"
    ).fetchall()
    rows = _csv_rows(version["csv_text"]) if version else None
    warnings = json.loads(version["warnings_json"]) if version else []
    return render_template(
        "index.html", version=version, rows=rows, warnings=warnings, states=states,
    )


@bp.get("/upload/mapping")
def upload_mapping_page():
    return render_template("upload_mapping.html")


@bp.get("/upload/report")
def upload_report_page():
    return render_template("upload_report.html")


@bp.get("/versions")
def versions():
    conn = get_db()
    items = []
    for v in conn.execute(
        "SELECT id, created_at, trigger_type, trigger_detail, warnings_json"
        " FROM versions ORDER BY id DESC"
    ):
        items.append(
            {
                "id": v["id"],
                "created_at": v["created_at"],
                "trigger_type": v["trigger_type"],
                "trigger_detail": json.loads(v["trigger_detail"]),
                "warnings": json.loads(v["warnings_json"]),
            }
        )
    return render_template("versions.html", versions=items)


@bp.get("/versions/<int:vid>")
def version_detail(vid):
    conn = get_db()
    v = conn.execute("SELECT * FROM versions WHERE id = ?", (vid,)).fetchone()
    if v is None:
        abort(404)
    return render_template(
        "version_detail.html",
        version=v,
        rows=_csv_rows(v["csv_text"]),
        meta=json.loads(v["meta_json"]),
        trigger=json.loads(v["trigger_detail"]),
        warnings=json.loads(v["warnings_json"]),
    )


@bp.get("/versions/<int:vid>/download")
def version_download(vid):
    """按版号下载当时的汇总 CSV：直接取快照，不重算。"""
    conn = get_db()
    v = conn.execute("SELECT csv_text FROM versions WHERE id = ?", (vid,)).fetchone()
    if v is None:
        abort(404)
    return Response(
        v["csv_text"],
        mimetype="text/csv",
        headers={
            "Content-Disposition": f"attachment; filename=aggregate_v{vid}.csv"
        },
    )


# ------------------------------------------------------------------ JSON API

@bp.get("/api/versions/<int:vid>")
def api_version(vid):
    conn = get_db()
    v = conn.execute("SELECT * FROM versions WHERE id = ?", (vid,)).fetchone()
    if v is None:
        abort(404)
    return jsonify(
        id=v["id"],
        created_at=v["created_at"],
        trigger_type=v["trigger_type"],
        trigger_detail=json.loads(v["trigger_detail"]),
        csv_text=v["csv_text"],
        meta=json.loads(v["meta_json"]),
        warnings=json.loads(v["warnings_json"]),
    )


@bp.post("/api/mappings")
def api_upload_mapping():
    """上传/更换某卷型的对照表 CSV，成功后重算该卷型并发布新版本。"""
    paper_type = (request.form.get("paper_type") or "").strip()
    f = request.files.get("file")
    if not paper_type:
        return jsonify(ok=False, errors=["缺少卷型 paper_type"]), 400
    if f is None or not f.filename:
        return jsonify(ok=False, errors=["缺少对照表文件 file"]), 400
    try:
        rows = logic.parse_mapping_csv(f)
    except logic.ValidationError as e:
        return jsonify(ok=False, errors=e.errors), 400

    with _paper_lock(paper_type):  # 只阻塞本卷型
        conn = get_db()
        # 第 1 步：暂存新对照（active=0）。重算期间不生效、不进入汇总。
        conn.execute("BEGIN IMMEDIATE")
        try:
            mvid = logic.replace_mapping(conn, paper_type, rows, f.filename)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        try:
            # 第 2 步：用暂存的新对照重算（写事务之外；其他卷型可继续发布）。
            delay = current_app.config["MAPPING_RECOMPUTE_DELAY_SECONDS"]
            _mvid2, contrib, warnings = logic.compute_contribution(
                conn, paper_type, delay=delay, mvid=mvid
            )
            # 第 3 步：同一写事务内切换生效对照 + 写入重算结果 + 发布快照。
            # 生效对照、汇总中的对照版号、重算人数与剔除警告一起切换。
            conn.execute("BEGIN IMMEDIATE")
            try:
                logic.activate_mapping(conn, paper_type, mvid)
                vid = logic.store_state_and_publish(
                    conn, paper_type, mvid, contrib, warnings,
                    "mapping",
                    {
                        "paper_type": paper_type,
                        "mapping_version_id": mvid,
                        "filename": f.filename,
                    },
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        except Exception as exc:  # noqa: BLE001
            # 发布前失败：清理暂存对照，该卷型继续沿用最后一次发布的对照。
            _discard_staged(conn, mvid)
            current_app.logger.exception("更换对照表失败，已回滚到上一次发布的对照")
            return jsonify(
                ok=False,
                errors=[f"更换对照表失败，仍沿用上一次发布的对照：{exc}"],
            ), 500
    return jsonify(
        ok=True, mapping_version_id=mvid, version_id=vid, warnings=warnings
    )


@bp.post("/api/reports")
def api_upload_report():
    """考点报送某卷型各题各选项人数 CSV；整表替换；成功即发布新版本。"""
    site = (request.form.get("site") or "").strip()
    paper_type = (request.form.get("paper_type") or "").strip()
    f = request.files.get("file")
    errors = []
    if not site:
        errors.append("缺少考点 site")
    if not paper_type:
        errors.append("缺少卷型 paper_type")
    if f is None or not f.filename:
        errors.append("缺少报送文件 file")
    if errors:
        return jsonify(ok=False, errors=errors), 400
    try:
        rows = logic.parse_report_csv(f)
    except logic.ValidationError as e:
        return jsonify(ok=False, errors=e.errors), 400

    with _paper_lock(paper_type):
        conn = get_db()
        conn.execute("BEGIN IMMEDIATE")
        try:
            rid, _mvid = logic.submit_report(conn, site, paper_type, rows, f.filename)
            conn.commit()
        except logic.ValidationError as e:
            conn.rollback()  # 整笔退回：不改对照、不改统计、不发布版本
            return jsonify(ok=False, errors=e.errors), 400
        except Exception:
            conn.rollback()
            raise
        _mvid, contrib, warnings = logic.compute_contribution(conn, paper_type)
        conn.execute("BEGIN IMMEDIATE")
        try:
            vid = logic.store_state_and_publish(
                conn, paper_type, _mvid, contrib, warnings,
                "submission",
                {
                    "site": site,
                    "paper_type": paper_type,
                    "report_id": rid,
                    "filename": f.filename,
                },
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return jsonify(ok=True, report_id=rid, version_id=vid, warnings=warnings)
