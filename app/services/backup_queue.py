"""
PressPanel: backup_queue.py - Quản lý Hàng đợi Backup/Restore/Reindex 2 cấp, Retry Failed Items & Logging.
"""

import os
import json
import asyncio
import logging
import datetime
from typing import Dict, Any, List, Optional

from app.db.session import get_db_connection
from app.services.backup_settings import (
    BACKUP_LOGS_DIR,
    get_backup_settings,
    cleanup_old_backup_logs,
)
from app.services.cloud_backup import (
    RunLogger,
    ensure_backup_schema,
    create_website_backup,
    restore_website_backup,
    reindex_destination,
    enforce_retention,
    sanitize_excluded_tables,
)

logger = logging.getLogger(__name__)

_ACTIVE_RUN_CANCELS: Dict[int, asyncio.Event] = {}


async def mark_interrupted_runs_on_startup():
    """Khi service khởi động lại, đánh dấu các tiến trình đang chạy dở trước đó là 'interrupted' để có thể Retry."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute("SELECT id FROM backup_queue_runs WHERE status IN ('running', 'queued')")
        rows = await cur.fetchall()
        if not rows:
            return
        run_ids = [r["id"] for r in rows]
        placeholders = ",".join(["?"] * len(run_ids))
        await db.execute(
            f"""
            UPDATE backup_queue_items
            SET status = 'interrupted', current_step = 'Gián đoạn do khởi động lại dịch vụ', finished_at = datetime('now', 'localtime')
            WHERE run_id IN ({placeholders}) AND status IN ('running', 'pending')
            """,
            run_ids,
        )
        await db.execute(
            f"""
            UPDATE backup_queue_runs
            SET status = 'interrupted', summary_msg = 'Gián đoạn giữa chừng (có thể bấm Retry Failed Items để chạy tiếp)', finished_at = datetime('now', 'localtime')
            WHERE id IN ({placeholders})
            """,
            run_ids,
        )
        await db.commit()
    except Exception as e:
        logger.warning(f"mark_interrupted_runs_on_startup warning: {e}")
    finally:
        await db.close()


async def _update_item_step(item_id: int, step_text: str, pct: int):
    db = await get_db_connection()
    try:
        await db.execute(
            "UPDATE backup_queue_items SET current_step = ?, progress_pct = ? WHERE id = ?",
            (step_text[:180], max(0, min(100, int(pct))), item_id),
        )
        await db.commit()
    except Exception:
        pass
    finally:
        await db.close()


async def _execute_queue_items(run_id: int, item_ids: List[int]):
    """Thực thi danh sách queue items theo mức concurrency trong Settings."""
    cancel_ev = _ACTIVE_RUN_CANCELS.setdefault(run_id, asyncio.Event())
    cancel_ev.clear()

    db = await get_db_connection()
    await ensure_backup_schema(db)
    cfg = await get_backup_settings(db)
    try:
        c_run = await db.execute("SELECT * FROM backup_queue_runs WHERE id = ?", (run_id,))
        run_row = await c_run.fetchone()
        if not run_row:
            return
        run_dict = dict(run_row)
        log_file = run_dict.get("log_file") or os.path.join(BACKUP_LOGS_DIR, f"run_{run_id}.log")
        run_logger = RunLogger(log_file, level=cfg.get("log_level", "INFO"))

        await db.execute(
            "UPDATE backup_queue_runs SET status = 'running', started_at = COALESCE(started_at, datetime('now', 'localtime')), finished_at = NULL WHERE id = ?",
            (run_id,),
        )
        await db.commit()
    finally:
        await db.close()

    concurrency = max(1, min(4, int(cfg.get("concurrency") or 1)))
    sem = asyncio.Semaphore(concurrency)

    async def _run_one(item_id: int):
        async with sem:
            if cancel_ev.is_set():
                db_c = await get_db_connection()
                try:
                    await db_c.execute(
                        "UPDATE backup_queue_items SET status = 'cancelled', current_step = 'Đã hủy', finished_at = datetime('now', 'localtime') WHERE id = ? AND status = 'pending'",
                        (item_id,),
                    )
                    await db_c.commit()
                finally:
                    await db_c.close()
                return

            db_i = await get_db_connection()
            try:
                c_it = await db_i.execute("SELECT * FROM backup_queue_items WHERE id = ?", (item_id,))
                it_row = await c_it.fetchone()
                if not it_row:
                    return
                it = dict(it_row)
                await db_i.execute(
                    "UPDATE backup_queue_items SET status = 'running', current_step = 'Đang khởi tạo...', progress_pct = 2, attempts = attempts + 1, started_at = datetime('now', 'localtime'), error_msg = '' WHERE id = ?",
                    (item_id,),
                )
                await db_i.commit()
            finally:
                await db_i.close()

            payload = {}
            try:
                payload = json.loads(it.get("payload_json") or "{}")
            except Exception:
                payload = {}
            dest_ids = []
            try:
                dest_ids = json.loads(it.get("destination_ids_json") or "[]")
            except Exception:
                dest_ids = []

            action = (it.get("action") or "backup").lower()
            res: Dict[str, Any] = {"status": "error", "message": "Tác vụ không xác định"}

            async def _step_cb(txt: str, pct: int):
                await _update_item_step(item_id, txt, pct)

            try:
                if action == "backup":
                    res = await create_website_backup(
                        domain_id=int(it["domain_id"]),
                        user_id=int(payload.get("user_id") or 1),
                        destination_id=int(dest_ids[0]) if dest_ids else 0,
                        backup_mode=payload.get("backup_mode") or "full",
                        max_incremental_versions=int(payload.get("max_incremental_versions") or 6),
                        created_by_role=payload.get("created_by_role") or "admin",
                        destination_ids=dest_ids,
                        components=payload.get("components") or ["all"],
                        keep_local_copy=payload.get("keep_local_copy"),
                        queue_run_id=run_id,
                        step_cb=_step_cb,
                        run_logger=run_logger,
                        cancel_event=cancel_ev,
                        standalone_full=bool(payload.get("standalone_full", False)),
                        schedule_id=int(payload.get("schedule_id") or 0),
                        excluded_tables=payload.get("excluded_tables"),
                    )
                    if res.get("status") == "ok" and payload.get("retention_count"):
                        try:
                            await enforce_retention(
                                int(it["domain_id"]),
                                int(payload["retention_count"]),
                                schedule_id=int(payload.get("schedule_id") or 0),
                            )
                        except Exception:
                            pass
                elif action == "restore":
                    res = await restore_website_backup(
                        backup_id=int(it.get("backup_id") or payload.get("backup_id")),
                        components=payload.get("components") or ["all"],
                        selected_databases=payload.get("selected_databases"),
                        selected_db_users=payload.get("selected_db_users"),
                        selected_paths=payload.get("selected_paths"),
                        selected_crons=payload.get("selected_crons"),
                        clean_files=bool(payload.get("clean_files")),
                        target_user_id=payload.get("target_user_id"),
                        run_logger=run_logger,
                        step_cb=_step_cb,
                        cancel_event=cancel_ev,
                    )
                elif action == "reindex":
                    did = int(dest_ids[0]) if dest_ids else int(payload.get("destination_id") or 0)
                    res = await reindex_destination(
                        dest_id=did,
                        owner_user_id=int(payload.get("owner_user_id") or 1),
                        run_logger=run_logger,
                    )
            except Exception as ex:
                res = {"status": "error", "message": str(ex)}

            st_final = "success" if res.get("status") == "ok" else ("cancelled" if res.get("status") == "cancelled" else "failed")
            err_txt = "" if st_final == "success" else str(res.get("message") or "Lỗi không xác định")[:500]
            bk_id = res.get("backup_id") or it.get("backup_id")

            db_u = await get_db_connection()
            try:
                await db_u.execute(
                    """
                    UPDATE backup_queue_items
                    SET status = ?, current_step = ?, progress_pct = ?, backup_id = ?, error_msg = ?, finished_at = datetime('now', 'localtime')
                    WHERE id = ?
                    """,
                    (
                        st_final,
                        "Hoàn tất" if st_final == "success" else ("Đã hủy" if st_final == "cancelled" else "Lỗi"),
                        100 if st_final == "success" else int(it.get("progress_pct") or 0),
                        bk_id,
                        err_txt,
                        item_id,
                    ),
                )
                await db_u.commit()
            finally:
                await db_u.close()

            if st_final == "failed":
                run_logger.error(f"[{it.get('domain_name') or action}] Thất bại: {err_txt}")

    await asyncio.gather(*[_run_one(iid) for iid in item_ids])

    # Tổng kết Queue Run
    db_f = await get_db_connection()
    try:
        c_stats = await db_f.execute(
            """
            SELECT
                COUNT(*) as total,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) as ok_cnt,
                SUM(CASE WHEN status IN ('failed', 'interrupted') THEN 1 ELSE 0 END) as fail_cnt,
                SUM(CASE WHEN status = 'cancelled' THEN 1 ELSE 0 END) as cancel_cnt
            FROM backup_queue_items WHERE run_id = ?
            """,
            (run_id,),
        )
        st_row = await c_stats.fetchone()
        total = int(st_row["total"] or 0)
        ok_cnt = int(st_row["ok_cnt"] or 0)
        fail_cnt = int(st_row["fail_cnt"] or 0)
        cancel_cnt = int(st_row["cancel_cnt"] or 0)

        if cancel_ev.is_set() and ok_cnt == 0 and fail_cnt == 0:
            run_status = "cancelled"
        elif fail_cnt == 0 and cancel_cnt == 0:
            run_status = "completed"
        elif ok_cnt > 0 and (fail_cnt > 0 or cancel_cnt > 0):
            run_status = "partial"
        elif cancel_cnt > 0 and ok_cnt > 0:
            run_status = "partial"
        else:
            run_status = "failed"

        summary = f"Hoàn tất: {ok_cnt}/{total} thành công" + (f", {fail_cnt} lỗi" if fail_cnt else "") + (f", {cancel_cnt} đã hủy" if cancel_cnt else "")
        await db_f.execute(
            """
            UPDATE backup_queue_runs
            SET status = ?, total_items = ?, success_items = ?, failed_items = ?, cancelled_items = ?,
                summary_msg = ?, finished_at = datetime('now', 'localtime')
            WHERE id = ?
            """,
            (run_status, total, ok_cnt, fail_cnt, cancel_cnt, summary, run_id),
        )
        await db_f.commit()

        c_r2 = await db_f.execute("SELECT title, run_type FROM backup_queue_runs WHERE id = ?", (run_id,))
        r2 = await c_r2.fetchone()
        run_title = r2["title"] if r2 else f"Run #{run_id}"
        run_type = r2["run_type"] if r2 else "manual"
    finally:
        await db_f.close()
        _ACTIVE_RUN_CANCELS.pop(run_id, None)

    run_logger.info(f"=== KẾT THÚC {run_title} | {summary} (Trạng thái: {run_status}) ===")

    # Telegram Alert theo cấu hình Settings
    try:
        tmode = (cfg.get("notify_telegram_mode") or "all").lower()
        should_send = False
        if run_type == "restore":
            should_send = bool(cfg.get("notify_on_restore", True)) and tmode != "none"
        else:
            if tmode == "all":
                should_send = True
            elif tmode == "failed_only" and fail_cnt > 0:
                should_send = True

        if should_send:
            from app.services.telegram_notifier import send_telegram_alert
            icon = "✅" if fail_cnt == 0 else "⚠️"
            await send_telegram_alert(
                f"{icon} <b>[PressPanel Backup Queue #{run_id}]</b>\n\n"
                f"📋 <b>Tác vụ:</b> <code>{run_title}</code>\n"
                f"📊 <b>Kết quả:</b> <code>{summary}</code>\n"
                f"🔖 <b>Trạng thái:</b> <code>{run_status.upper()}</code>",
                event_type="backup",
            )
    except Exception:
        pass

    try:
        cleanup_old_backup_logs(int(cfg.get("log_retention_days") or 30))
    except Exception:
        pass


async def _create_queue_run(
    run_type: str,
    title: str,
    created_by_user_id: int,
    created_by_role: str,
    items: List[Dict[str, Any]],
    job_id: Optional[int] = None,
    created_by_domain_id: int = 0,
) -> Dict[str, Any]:
    os.makedirs(BACKUP_LOGS_DIR, exist_ok=True)
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute(
            """
            INSERT INTO backup_queue_runs (run_type, job_id, title, created_by_user_id, created_by_role, created_by_domain_id, status, total_items, created_at)
            VALUES (?, ?, ?, ?, ?, ?, 'queued', ?, datetime('now', 'localtime'))
            """,
            (run_type, job_id, title, created_by_user_id, created_by_role, int(created_by_domain_id or 0), len(items)),
        )
        run_id = cur.lastrowid
        ts_tag = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = os.path.join(BACKUP_LOGS_DIR, f"run_{run_id}_{run_type}_{ts_tag}.log")
        await db.execute("UPDATE backup_queue_runs SET log_file = ? WHERE id = ?", (log_file, run_id))

        item_ids: List[int] = []
        for it in items:
            c_it = await db.execute(
                """
                INSERT INTO backup_queue_items (
                    run_id, domain_id, domain_name, owner_username, destination_ids_json,
                    action, status, backup_id, payload_json
                )
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    run_id,
                    it.get("domain_id"),
                    it.get("domain_name") or "",
                    it.get("owner_username") or "",
                    json.dumps(it.get("destination_ids") or [0]),
                    it.get("action") or "backup",
                    it.get("backup_id"),
                    json.dumps(it.get("payload") or {}, ensure_ascii=False),
                ),
            )
            item_ids.append(c_it.lastrowid)
        await db.commit()
    finally:
        await db.close()

    rl = RunLogger(log_file)
    rl.info(f"=== KHỞI TẠO QUEUE RUN #{run_id}: {title} ({len(item_ids)} mục) ===")
    asyncio.create_task(_execute_queue_items(run_id, item_ids))
    return {"status": "ok", "run_id": run_id, "total_items": len(item_ids), "log_file": log_file}


async def enqueue_job_run(
    job_id: int,
    triggered_by_user_id: int = 0,
    triggered_by_role: str = "admin",
    triggered_by_domain_id: int = 0,
) -> Dict[str, Any]:
    """Đưa 1 Backup Job vào Queue và chạy nền."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        cur = await db.execute("SELECT * FROM backup_schedules WHERE id = ?", (job_id,))
        sched = await cur.fetchone()
        if not sched:
            return {"status": "error", "message": "Không tìm thấy Backup Job!"}
        s = dict(sched)
        sched_uid = int(s.get("user_id") or 0)
        sched_dom_id = int(s.get("domain_id") or 0)
        is_user_job = (sched_uid > 0 or sched_dom_id > 0)

        dest_ids: List[int] = []
        try:
            dest_ids = [int(x) for x in json.loads(s.get("destination_ids_json") or "[]")]
        except Exception:
            dest_ids = []
        if not dest_ids:
            dest_ids = [int(s.get("destination_id") or 0)]

        if is_user_job:
            dest_ids = [did for did in dest_ids if did > 0]
            if dest_ids:
                ph_d = ",".join(["?"] * len(dest_ids))
                if sched_dom_id > 0:
                    c_vd = await db.execute(
                        f"SELECT id FROM backup_destinations WHERE id IN ({ph_d}) AND user_id = ? AND COALESCE(domain_id, 0) = ? AND (LOWER(storage_type) != 'local' OR COALESCE(is_default, 0) = 1)",
                        [*dest_ids, sched_uid, sched_dom_id],
                    )
                else:
                    c_vd = await db.execute(
                        f"SELECT id FROM backup_destinations WHERE id IN ({ph_d}) AND user_id = ? AND COALESCE(domain_id, 0) = 0 AND LOWER(storage_type) != 'local'",
                        [*dest_ids, sched_uid],
                    )
                dest_ids = [int(r["id"]) for r in await c_vd.fetchall()]
            if not dest_ids:
                return {"status": "error", "message": f"Backup Job '{s['name']}' không có Destination hợp lệ thuộc sở hữu của bạn!"}

        target_ids: List[int] = []
        exclude_ids: List[int] = []
        components: List[str] = ["all"]
        try:
            target_ids = [int(x) for x in json.loads(s.get("target_ids_json") or "[]")]
        except Exception:
            pass
        try:
            exclude_ids = [int(x) for x in json.loads(s.get("exclude_ids_json") or "[]")]
        except Exception:
            pass
        try:
            components = json.loads(s.get("components_json") or '["all"]') or ["all"]
        except Exception:
            components = ["all"]
        try:
            excluded_tables = sanitize_excluded_tables(json.loads(s.get("excluded_tables_json") or "{}"))
        except Exception:
            excluded_tables = {}

        ttype = (s.get("target_type") or "all").lower()
        base_q = """
            SELECT d.id, d.domain_name, d.user_id, u.username as owner_username
            FROM domains d
            JOIN users u ON d.user_id = u.id
            WHERE d.is_system = 0 AND d.status = 'active'
        """
        params: List[Any] = []
        if sched_dom_id > 0:
            base_q += " AND d.id = ?"
            params.append(sched_dom_id)
        elif sched_uid > 0:
            base_q += " AND d.user_id = ?"
            params.append(sched_uid)

        if ttype == "website" and int(s.get("target_id") or 0) > 0:
            base_q += " AND d.id = ?"
            params.append(int(s["target_id"]))
        elif ttype == "selected_domains" and target_ids:
            ph = ",".join(["?"] * len(target_ids))
            base_q += f" AND d.id IN ({ph})"
            params.extend(target_ids)
        elif ttype == "hosting_user" and target_ids and not is_user_job:
            ph = ",".join(["?"] * len(target_ids))
            base_q += f" AND d.user_id IN ({ph})"
            params.extend(target_ids)

        c_doms = await db.execute(base_q, params)
        rows = [dict(r) for r in await c_doms.fetchall()]
        if ttype == "exclude_domains" and exclude_ids:
            excl_set = set(exclude_ids)
            rows = [r for r in rows if r["id"] not in excl_set]

        now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        await db.execute("UPDATE backup_schedules SET last_run = ? WHERE id = ?", (now_str, job_id))
        await db.commit()
    finally:
        await db.close()

    if not rows:
        return {"status": "error", "message": f"Backup Job '{s['name']}' không có website nào phù hợp để sao lưu!"}

    items = []
    for r in rows:
        items.append({
            "domain_id": r["id"],
            "domain_name": r["domain_name"],
            "owner_username": r["owner_username"],
            "destination_ids": dest_ids,
            "action": "backup",
            "payload": {
                "user_id": r["user_id"],
                "schedule_id": int(job_id),
                "backup_mode": s.get("backup_mode") or "full",
                "max_incremental_versions": int(s.get("max_incremental_versions") or 6),
                "components": components,
                "excluded_tables": excluded_tables,
                "retention_count": int(s.get("retention_count") or 7),
                "keep_local_copy": False if is_user_job else bool(s.get("keep_local_copy")),
                "created_by_role": "user" if is_user_job else "admin",
            },
        })

    return await _create_queue_run(
        run_type="job",
        title=f"Job: {s['name']}",
        created_by_user_id=triggered_by_user_id or sched_uid,
        created_by_role="user" if is_user_job else triggered_by_role,
        items=items,
        job_id=job_id,
        created_by_domain_id=triggered_by_domain_id or sched_dom_id,
    )


async def enqueue_manual_backup(
    domain_id: int,
    domain_name: str,
    owner_username: str,
    user_id: int,
    created_by_user_id: int,
    created_by_role: str,
    destination_ids: List[int],
    backup_mode: str = "full",
    max_incremental_versions: int = 6,
    components: Optional[List[str]] = None,
    keep_local_copy: Optional[bool] = None,
    created_by_domain_id: int = 0,
    excluded_tables: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    excl_map = sanitize_excluded_tables(excluded_tables)
    items = [{
        "domain_id": domain_id,
        "domain_name": domain_name,
        "owner_username": owner_username,
        "destination_ids": destination_ids or [0],
        "action": "backup",
        "payload": {
            "user_id": user_id,
            "backup_mode": "full",
            "max_incremental_versions": 0,
            "standalone_full": True,
            "components": components or ["all"],
            "excluded_tables": excl_map,
            "keep_local_copy": keep_local_copy,
            "created_by_role": created_by_role,
        },
    }]
    return await _create_queue_run(
        run_type="manual",
        title=f"Backup thủ công: {domain_name}",
        created_by_user_id=created_by_user_id,
        created_by_role=created_by_role,
        items=items,
        created_by_domain_id=created_by_domain_id,
    )


async def enqueue_manual_backup_batch(
    domains_list: List[Dict[str, Any]],
    created_by_user_id: int,
    created_by_role: str,
    destination_ids: List[int],
    backup_mode: str = "full",
    max_incremental_versions: int = 6,
    components: Optional[List[str]] = None,
    keep_local_copy: Optional[bool] = None,
    created_by_domain_id: int = 0,
    title: Optional[str] = None,
    excluded_tables: Optional[Dict[str, List[str]]] = None,
) -> Dict[str, Any]:
    excl_map = sanitize_excluded_tables(excluded_tables)
    items = []
    for d in domains_list:
        items.append({
            "domain_id": int(d["id"]),
            "domain_name": d["domain_name"],
            "owner_username": d.get("owner_username") or "admin",
            "destination_ids": destination_ids or [0],
            "action": "backup",
            "payload": {
                "user_id": int(d["user_id"]),
                "backup_mode": "full",
                "max_incremental_versions": 0,
                "standalone_full": True,
                "components": components or ["all"],
                "excluded_tables": excl_map,
                "keep_local_copy": keep_local_copy,
                "created_by_role": created_by_role,
            },
        })
    run_title = title or (
        f"Backup thủ công: {domains_list[0]['domain_name']}"
        if len(domains_list) == 1
        else f"Backup thủ công ({len(domains_list)} websites)"
    )
    return await _create_queue_run(
        run_type="manual",
        title=run_title,
        created_by_user_id=created_by_user_id,
        created_by_role=created_by_role,
        items=items,
        created_by_domain_id=created_by_domain_id,
    )


async def enqueue_restore(
    backup_id: int,
    domain_id: Optional[int],
    domain_name: str,
    owner_username: str,
    created_by_user_id: int,
    created_by_role: str,
    payload: Dict[str, Any],
    created_by_domain_id: int = 0,
) -> Dict[str, Any]:
    items = [{
        "domain_id": domain_id,
        "domain_name": domain_name,
        "owner_username": owner_username,
        "destination_ids": [],
        "action": "restore",
        "backup_id": backup_id,
        "payload": payload,
    }]
    return await _create_queue_run(
        run_type="restore",
        title=f"Khôi phục {domain_name} (Backup #{backup_id})",
        created_by_user_id=created_by_user_id,
        created_by_role=created_by_role,
        items=items,
        created_by_domain_id=created_by_domain_id,
    )


async def enqueue_reindex(
    dest_id: int,
    dest_name: str,
    created_by_user_id: int,
    created_by_role: str,
    created_by_domain_id: int = 0,
) -> Dict[str, Any]:
    items = [{
        "domain_id": None,
        "domain_name": f"Destination: {dest_name}",
        "owner_username": "",
        "destination_ids": [dest_id],
        "action": "reindex",
        "payload": {"destination_id": dest_id, "owner_user_id": created_by_user_id},
    }]
    return await _create_queue_run(
        run_type="reindex",
        title=f"Quét / Reindex: {dest_name}",
        created_by_user_id=created_by_user_id,
        created_by_role=created_by_role,
        items=items,
        created_by_domain_id=created_by_domain_id,
    )


async def retry_failed_run_items(run_id: int) -> Dict[str, Any]:
    """Chạy lại chỉ những item bị lỗi / gián đoạn / hủy / đang chờ trong 1 Queue Run."""
    db = await get_db_connection()
    await ensure_backup_schema(db)
    try:
        c_run = await db.execute("SELECT * FROM backup_queue_runs WHERE id = ?", (run_id,))
        run_row = await c_run.fetchone()
        if not run_row:
            return {"status": "error", "message": "Không tìm thấy tiến trình Queue!"}
        if run_row["status"] == "running":
            return {"status": "error", "message": "Tiến trình này đang chạy!"}

        c_items = await db.execute(
            "SELECT id FROM backup_queue_items WHERE run_id = ? AND status IN ('failed', 'interrupted', 'cancelled', 'pending')",
            (run_id,),
        )
        retry_rows = await c_items.fetchall()
        if not retry_rows:
            return {"status": "error", "message": "Không có mục nào bị lỗi hoặc chưa chạy để Retry!"}
        item_ids = [r["id"] for r in retry_rows]

        ph = ",".join(["?"] * len(item_ids))
        await db.execute(
            f"UPDATE backup_queue_items SET status = 'pending', current_step = 'Chờ chạy lại...', progress_pct = 0, error_msg = '', finished_at = NULL WHERE id IN ({ph})",
            item_ids,
        )
        await db.execute(
            "UPDATE backup_queue_runs SET status = 'running', finished_at = NULL WHERE id = ?",
            (run_id,),
        )
        await db.commit()
        log_file = run_row["log_file"] or os.path.join(BACKUP_LOGS_DIR, f"run_{run_id}.log")
    finally:
        await db.close()

    rl = RunLogger(log_file)
    rl.info(f"=== RETRY FAILED ITEMS ({len(item_ids)} mục) ===")
    asyncio.create_task(_execute_queue_items(run_id, item_ids))
    return {"status": "ok", "run_id": run_id, "retry_count": len(item_ids), "message": f"Đang chạy lại {len(item_ids)} mục lỗi/chưa hoàn tất!"}


async def cancel_queue_run(run_id: int) -> Dict[str, Any]:
    ev = _ACTIVE_RUN_CANCELS.get(run_id)
    if ev:
        ev.set()
    db = await get_db_connection()
    try:
        await db.execute(
            "UPDATE backup_queue_items SET status = 'cancelled', current_step = 'Đã hủy', finished_at = datetime('now', 'localtime') WHERE run_id = ? AND status = 'pending'",
            (run_id,),
        )
        await db.execute(
            "UPDATE backup_queue_runs SET status = 'cancelled', finished_at = datetime('now', 'localtime') WHERE id = ? AND status IN ('queued', 'running')",
            (run_id,),
        )
        await db.commit()
    finally:
        await db.close()
    return {"status": "ok", "message": f"Đã gửi yêu cầu hủy tiến trình #{run_id}!"}
