"""
Background job that tracks Bambu Cloud prints via MQTT callbacks.

State machine per printer (cloud source only):
  idle / unknown  ──► RUNNING  → open a new PrintJob
  RUNNING         ──► FINISH   → close job as success
  RUNNING         ──► FAILED   → close job as failure
  RUNNING         ──► IDLE     → close job as success
"""
import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.orm import Session

from .database import SessionLocal
from .models import PrinterConfig, PrintJob, PrintUsage, Spool, SpoolAudit
from .routers.filament_sync import _sync_spool_weight_to_cloud

log = logging.getLogger(__name__)

_state: dict[int, dict] = {}

_PRINTING_STAGES = {"printing", "auto_bed_leveling", "heatbed_preheating",
                    "scanning_bed_surface", "first_layer_scan", "cooling_filament",
                    "RUNNING"}
_FAILED_STAGES   = {"failed", "filament_runout", "front_cover_falling",
                    "nozzle_temp_fail", "bed_temp_fail", "FAILED"}


async def _on_print_end(
    printer: PrinterConfig, db: Session, job_id: int | None, success: bool,
    extra_fields: dict | None = None,
) -> None:
    log.info("Print ended on %s (success=%s)", printer.name, success)
    if job_id is None:
        _state[printer.id] = {"stage": "idle", "job_id": None}
        return

    job = db.get(PrintJob, job_id)
    if not job:
        _state[printer.id] = {"stage": "idle", "job_id": None}
        return

    now = datetime.now(timezone.utc)
    job.finished_at = now
    job.success = success
    if job.started_at:
        started = job.started_at.replace(tzinfo=timezone.utc) if job.started_at.tzinfo is None else job.started_at
        job.duration_seconds = int((now - started).total_seconds())

    if extra_fields:
        for k, v in extra_fields.items():
            if hasattr(job, k) and v is not None:
                setattr(job, k, v)

    # Read energy sensor once — used for both print energy and standby snapshot
    energy_now: float | None = None
    if printer.energy_sensor_entity_id:
        try:
            from .ha_client import get_ha_state
            energy_now = await get_ha_state(printer.energy_sensor_entity_id)
        except Exception as exc:
            log.warning("Cloud: energy sensor read failed for job #%d: %s", job_id, exc)

    # Print energy calculation
    if energy_now is not None and job.energy_start_kwh is not None:
        if energy_now >= job.energy_start_kwh:
            job.energy_kwh = round(energy_now - job.energy_start_kwh, 4)
            log.info("Cloud: energy consumed = %.4f kWh for job #%d", job.energy_kwh, job_id)
            if printer.price_sensor_entity_id:
                try:
                    from .ha_client import get_ha_state
                    price = await get_ha_state(printer.price_sensor_entity_id)
                    if price is not None and price > 0:
                        job.energy_cost = round(job.energy_kwh * price, 4)
                        log.info("Cloud: energy cost = %.4f € for job #%d", job.energy_cost, job_id)
                except Exception as exc:
                    log.warning("Cloud: price sensor read failed for job #%d: %s", job_id, exc)
        else:
            log.warning(
                "Cloud: energy end reading unavailable or less than start — "
                "skipping energy tracking for job #%d", job_id,
            )
    elif printer.energy_sensor_entity_id and energy_now is None and job.energy_start_kwh is not None:
        log.warning("Cloud: energy end reading failed — skipping energy tracking for job #%d", job_id)

    # Standby snapshot: start measuring idle consumption from now
    if energy_now is not None:
        printer.standby_start_kwh = energy_now
        log.info("Standby: started measuring from %.4f kWh for %s", energy_now, printer.name)

    auto_deduct = getattr(printer, "auto_deduct", False)

    db.commit()
    _state[printer.id] = {"stage": "idle", "job_id": None}
    log.info("Closed PrintJob #%d", job_id)

    from . import ha_publisher
    ha_publisher.trigger()

    # Capture active slot keys immediately (in-memory cache; reset at next print start)
    from . import bambu_cloud_client
    serial: str | None = getattr(printer, "bambu_serial", None)
    active_slot_keys: set[str] = bambu_cloud_client.get_print_active_slot_keys(serial) if serial else set()
    spool_snapshot: dict = job.ams_spool_snapshot or {}

    log.info(
        "PRINT END [%s] job=#%d success=%s active_slots=%s snapshot_slots=%s",
        printer.name, job_id or 0, success, sorted(active_slot_keys), sorted(spool_snapshot.keys()),
    )

    if active_slot_keys:
        job.ams_active_trays = list(active_slot_keys)
        db.commit()

    # Schedule background task: fetch task data + build suggestions.
    # Bambu Cloud takes 15–60 s after print end to finalize amsDetailMapping,
    # so we fetch in a background task (own DB session) rather than holding the
    # print-end session open.  Two attempts: immediately, then after 45 s.
    if serial and job_id:
        asyncio.create_task(
            _background_fetch_suggestions(
                job_id=job_id,
                serial=serial,
                auto_deduct=auto_deduct,
                spool_snapshot=spool_snapshot,
                active_slot_keys=active_slot_keys,
                printer_name=job.printer_name or "",
            )
        )


def _build_suggestions(
    job: PrintJob,
    db: Session,
    ams_detail: list,
    ams_mapping2: list,
    weight: float | None,
    spool_snapshot: dict,
    active_slot_keys: set[str],
    serial: str | None,
    printer_name: str,
) -> list[dict]:
    """Convert amsDetailMapping entries into suggestion dicts. Returns empty list if nothing built."""
    from . import bambu_cloud_client

    if ams_detail:
        suggestions: list[dict] = []
        handled_slots: set[str] = set()
        unit_counts = bambu_cloud_client.get_ams_unit_tray_counts(serial) if serial else {}
        has_ext2 = bambu_cloud_client.has_deputy_ext(serial) if serial else False

        for entry in ams_detail:
            slicer_idx = entry.get("ams")
            tray_weight = entry.get("weight")
            if slicer_idx is None or tray_weight is None:
                continue
            try:
                slicer_idx = int(slicer_idx)
                tray_weight = float(tray_weight)
            except (TypeError, ValueError):
                continue

            # Convert slicer filament index → physical slot_key via amsMapping2 (correct)
            # Falls back to the legacy index-based method when amsMapping2 is absent.
            primary_slot: str | None = None
            ams_mapping2_covered = False
            if slicer_idx < len(ams_mapping2):
                m = ams_mapping2[slicer_idx]
                if isinstance(m, dict):
                    ams_mapping2_covered = True
                    raw_ams_id = int(m.get("amsId", 0))
                    raw_slot_id = int(m.get("slotId", 0))
                    if raw_slot_id == 255:
                        continue  # 255/255 = invalid / unmapped filament — skip, don't guess
                    if raw_ams_id in (bambu_cloud_client.EXT_MAIN_ID, bambu_cloud_client.EXT_DEPUTY_ID):
                        # External spool: amsId 255 (main) / 254 (deputy), slotId 0
                        primary_slot = bambu_cloud_client.mapping_index_to_slot_key(
                            raw_ams_id, unit_counts, has_ext2,
                        )
                    else:
                        primary_slot = f"ams{raw_ams_id + 1}_tray{raw_slot_id + 1}"
            if not ams_mapping2_covered:
                primary_slot = bambu_cloud_client.mapping_index_to_slot_key(
                    slicer_idx, unit_counts, has_ext2,
                )
            if primary_slot is None:
                continue  # index beyond known AMS capacity

            primary_snap = spool_snapshot.get(primary_slot, {})
            material = (primary_snap.get("material")
                        or entry.get("filamentType")
                        or entry.get("targetFilamentType") or "")
            color_raw = entry.get("sourceColor") or entry.get("targetColor") or ""
            color_hex = f"#{color_raw[:6]}" if len(color_raw) >= 6 else primary_snap.get("color")

            primary_snap_spool_id = primary_snap.get("spool_id")
            primary_snap_weight = float(primary_snap.get("weight_g") or 0.0)

            full_slot = f"{printer_name}:{primary_slot}" if printer_name else primary_slot
            current_spool = (
                db.query(Spool).filter(Spool.ams_slot == full_slot).first()
                or db.query(Spool).filter(Spool.ams_slot == primary_slot).first()
            )
            current_spool_id = current_spool.id if current_spool else None

            swap_detected = (
                primary_snap_spool_id is not None
                and current_spool_id is not None
                and primary_snap_spool_id != current_spool_id
            )

            auto_switch_slots: list[str] = []
            # AMS backup auto-switch only happens between AMS trays — never to/from the external spool
            if not swap_detected and active_slot_keys and not bambu_cloud_client.is_external_slot(primary_slot):
                for slot_key in sorted(active_slot_keys):
                    if slot_key == primary_slot or slot_key in handled_slots:
                        continue
                    if bambu_cloud_client.is_external_slot(slot_key):
                        continue
                    snap = spool_snapshot.get(slot_key, {})
                    if (snap.get("spool_id") is not None
                            and snap.get("material") == primary_snap.get("material")
                            and snap.get("color") == primary_snap.get("color")):
                        auto_switch_slots.append(slot_key)

            if swap_detected:
                original_g = round(min(primary_snap_weight, tray_weight), 1)
                replacement_g = round(max(0.0, tray_weight - primary_snap_weight), 1)
                if original_g > 0:
                    suggestions.append({
                        "ams_slot": primary_slot, "grams": original_g,
                        "filament_type": material, "color": color_hex,
                        "spool_id": primary_snap_spool_id,
                        "estimated": True, "swap_index": 0,
                    })
                if replacement_g > 0:
                    suggestions.append({
                        "ams_slot": primary_slot, "grams": replacement_g,
                        "filament_type": material, "color": color_hex,
                        "spool_id": current_spool_id,
                        "estimated": True, "swap_index": 1,
                    })
                log.info("Cloud: swap detected on %s for job #%d — %.1fg + %.1fg",
                         primary_slot, job.id, original_g, replacement_g)

            elif auto_switch_slots:
                # Primary slot is consumed first (AMS drains it before switching to backup).
                primary_snap_weight = float(primary_snap.get("weight_g") or 0.0)
                primary_used = round(min(primary_snap_weight, tray_weight), 1)
                remaining = round(tray_weight - primary_used, 1)
                if primary_used > 0:
                    suggestions.append({
                        "ams_slot": primary_slot, "grams": primary_used,
                        "filament_type": material, "color": color_hex,
                        "spool_id": primary_snap_spool_id,
                        "estimated": True, "swap_index": None,
                    })
                for extra_slot in auto_switch_slots:
                    extra_snap = spool_snapshot.get(extra_slot, {})
                    extra_weight = float(extra_snap.get("weight_g") or 0.0)
                    used = round(min(extra_weight, remaining), 1)
                    if used > 0:
                        suggestions.append({
                            "ams_slot": extra_slot, "grams": used,
                            "filament_type": material, "color": color_hex,
                            "spool_id": extra_snap.get("spool_id"),
                            "estimated": True, "swap_index": None,
                        })
                        remaining -= used
                    handled_slots.add(extra_slot)
                log.info("Cloud: auto-switch detected on %s (+ %s) for job #%d",
                         primary_slot, auto_switch_slots, job.id)

            else:
                suggestions.append({
                    "ams_slot": primary_slot, "grams": round(tray_weight, 1),
                    "filament_type": material, "color": color_hex,
                    "spool_id": primary_snap_spool_id or current_spool_id,
                    "estimated": False, "swap_index": None,
                })

            handled_slots.add(primary_slot)

        if suggestions:
            # Add estimated suggestions for any active slots not covered by amsDetailMapping.
            # This handles multi-spool prints where the first slot was active at print start
            # but amsDetailMapping only lists the slot(s) used after the first tray change.
            uncovered = sorted(active_slot_keys - handled_slots)
            if uncovered and weight is not None:
                covered_grams = sum(s["grams"] for s in suggestions)
                remaining = round(float(weight) - covered_grams, 1)
                if remaining > 0:
                    per_uncovered = round(remaining / len(uncovered), 1)
                    for slot_key in uncovered:
                        snap = spool_snapshot.get(slot_key, {})
                        snap_spool_id = snap.get("spool_id")
                        if snap_spool_id is None:
                            full_slot = f"{printer_name}:{slot_key}" if printer_name else slot_key
                            fb_spool = (
                                db.query(Spool).filter(Spool.ams_slot == full_slot, Spool.current_weight_g > 0).first()
                                or db.query(Spool).filter(Spool.ams_slot == slot_key, Spool.current_weight_g > 0).first()
                            )
                            snap_spool_id = fb_spool.id if fb_spool else None
                        suggestions.append({
                            "ams_slot": slot_key, "grams": per_uncovered,
                            "filament_type": snap.get("material") or "",
                            "color": snap.get("color"),
                            "spool_id": snap_spool_id,
                            "estimated": True, "swap_index": None,
                        })
                    log.info(
                        "_build_suggestions: added %d uncovered active slot(s) %s for job #%d (%.1fg remaining of %.1fg total)",
                        len(uncovered), uncovered, job.id, remaining, float(weight),
                    )
            return suggestions
        # No amsDetailMapping entry could be mapped to a slot — fall through to active_slot_keys fallback
        log.info("_build_suggestions: no amsDetailMapping entry could be mapped for job #%d — trying active_slot_keys fallback", job.id)

    # No amsDetailMapping (or none of it mappable) — fallback: distribute total weight across active trays.
    # Single tray: exact. Multiple trays: equal split marked as estimated.
    # Uses snapshot captured at print end (not live MQTT cache which may be stale).
    if weight is not None and active_slot_keys:
        slot_list = sorted(active_slot_keys)
        multi = len(slot_list) > 1
        per_slot = round(float(weight) / len(slot_list), 1) if multi else round(float(weight), 1)
        fallback_suggestions: list[dict] = []
        for slot_key in slot_list:
            snap = spool_snapshot.get(slot_key, {})
            snap_spool_id = snap.get("spool_id")
            if snap_spool_id is None:
                full_slot = f"{printer_name}:{slot_key}" if printer_name else slot_key
                fb_spool = (
                    db.query(Spool).filter(Spool.ams_slot == full_slot, Spool.current_weight_g > 0).first()
                    or db.query(Spool).filter(Spool.ams_slot == slot_key, Spool.current_weight_g > 0).first()
                )
                snap_spool_id = fb_spool.id if fb_spool else None
            fallback_suggestions.append({
                "ams_slot": slot_key, "grams": per_slot,
                "filament_type": snap.get("material") or "",
                "color": snap.get("color"),
                "spool_id": snap_spool_id,
                "estimated": multi, "swap_index": None,
            })
        return fallback_suggestions

    return []


async def _background_fetch_suggestions(
    job_id: int,
    serial: str,
    auto_deduct: bool,
    spool_snapshot: dict,
    active_slot_keys: set[str],
    printer_name: str,
) -> None:
    """Fetch Bambu task data in the background and store suggested usages.

    Two attempts: immediately (Bambu is often fast), then 45 s later
    (gives the cloud time to finalize amsDetailMapping for slow jobs).
    Each attempt opens its own DB session so the print-end session closes promptly.
    """
    from . import bambu_cloud_client, ha_publisher

    delays = [0, 45]
    for attempt, delay in enumerate(delays):
        if delay:
            await asyncio.sleep(delay)

        db = SessionLocal()
        try:
            job = db.get(PrintJob, job_id)
            if not job:
                log.warning("background suggestions: job #%d not found", job_id)
                return
            if job.suggested_usages is not None:
                log.info("background suggestions: job #%d already has suggestions", job_id)
                return

            task_data = await bambu_cloud_client.get_task_data_for_serial(serial)
            weight      = task_data.get("weight")
            ams_detail  = task_data.get("amsDetailMapping") or []
            ams_mapping2 = task_data.get("amsMapping2") or []

            log.info(
                "background suggestions attempt %d for job #%d: "
                "weight=%s amsDetailMapping=%d entries amsMapping2=%d entries",
                attempt + 1, job_id, weight, len(ams_detail), len(ams_mapping2),
            )

            if weight is not None and job.print_weight_g is None:
                job.print_weight_g = weight

            if not ams_detail and attempt == 0:
                # Cloud hasn't finalised the task yet — commit the weight if we
                # have it, then let the loop retry after 45 s.
                if job.print_weight_g is not None:
                    db.commit()
                log.info("background suggestions: no amsDetailMapping on attempt 1 for job #%d, will retry in 45 s", job_id)
                continue

            suggestions = _build_suggestions(
                job=job,
                db=db,
                ams_detail=ams_detail,
                ams_mapping2=ams_mapping2,
                weight=weight,
                spool_snapshot=spool_snapshot,
                active_slot_keys=active_slot_keys,
                serial=serial,
                printer_name=printer_name,
            )

            # Always store suggestions (even empty list) to mark the job as processed.
            # An empty list causes the "Log Usage" banner to appear so the user can
            # manually log — null means "not yet processed" and hides the banner.
            job.suggested_usages = suggestions
            suggestions_count = len(suggestions)
            if suggestions:
                log.info("background suggestions: stored %d entries for job #%d (attempt %d)",
                         suggestions_count, job_id, attempt + 1)
            else:
                log.info("background suggestions: no suggestions for job #%d after attempt %d — "
                         "Log Usage banner will still appear for manual entry",
                         job_id, attempt + 1)

            deducted_spool_ids: list[int] = []
            if suggestions and auto_deduct:
                deducted_spool_ids = _apply_suggested_usages(job, db)
                log.info("background auto-deduct: applied %d usages for job #%d",
                         suggestions_count, job.id)

            db.commit()
            for spool_id in deducted_spool_ids:
                asyncio.create_task(_sync_spool_weight_to_cloud(spool_id))
            ha_publisher.trigger()
            return  # done — no need for the second attempt

        except Exception as exc:
            log.warning("background suggestions attempt %d failed for job #%d: %s",
                        attempt + 1, job_id, exc, exc_info=True)
        finally:
            db.close()


def _apply_suggested_usages(job: PrintJob, db: Session) -> list[int]:
    """Write PrintUsage rows and update spool weights from job.suggested_usages.

    Skips slots that already have a usage row (idempotent).
    Each suggestion entry may carry a spool_id (set by HA delta path) or
    ams_slot only (cloud path — looks up by slot assignment).
    Returns the list of spool IDs whose weight was changed.
    """
    if not job.suggested_usages:
        return []
    # Dedup by (ams_slot, spool_id) — swap scenario produces two entries for the same slot
    existing = {(u.ams_slot, u.spool_id) for u in job.usages}
    deducted_spool_ids: list[int] = []
    for s in job.suggested_usages:
        slot_key = s.get("ams_slot", "")
        spool_id = s.get("spool_id")
        if (slot_key, spool_id) in existing:
            continue
        grams = float(s.get("grams") or 0)
        if grams <= 0:
            continue
        # Prefer explicit spool_id then fall back to AMS slot lookup
        spool_id = s.get("spool_id")
        if spool_id:
            spool = db.get(Spool, spool_id)
        else:
            full_slot = f"{job.printer_name}:{slot_key}" if job.printer_name else slot_key
            spool = (
                db.query(Spool).filter(Spool.ams_slot == full_slot, Spool.current_weight_g > 0).first()
                or db.query(Spool).filter(Spool.ams_slot == slot_key, Spool.current_weight_g > 0).first()
            )
        if not spool:
            log.warning("auto-deduct: no spool found for slot %s — skipping", slot_key)
            continue
        weight_before = spool.current_weight_g
        spool.current_weight_g = max(0.0, spool.current_weight_g - grams)
        db.add(PrintUsage(
            print_job_id=job.id,
            spool_id=spool.id,
            grams_used=grams,
            ams_slot=slot_key,
        ))
        db.add(SpoolAudit(
            spool_id=spool.id,
            action="print_auto",
            delta_g=-grams,
            weight_before=weight_before,
            weight_after=spool.current_weight_g,
            print_job_id=job.id,
            print_name=job.name,
        ))
        log.info("auto-deduct: %.1fg from spool #%d (%s) for job #%d",
                 grams, spool.id, slot_key, job.id)
        if spool.bambu_spool_id:
            deducted_spool_ids.append(spool.id)
    job.suggested_usages = None  # mark as confirmed so the UI yellow icon goes away
    return deducted_spool_ids


async def on_printer_disconnect(printer_id: int) -> None:
    """Called when MQTT disconnects. Clears standby snapshot so offline time is not counted."""
    db: Session = SessionLocal()
    try:
        printer = db.get(PrinterConfig, printer_id)
        if printer and printer.standby_start_kwh is not None:
            printer.standby_start_kwh = None
            db.commit()
            log.info("Standby: paused for %s (MQTT disconnected)", printer.name)
    except Exception as exc:
        log.warning("Standby: disconnect handler failed for printer_id=%s: %s", printer_id, exc)
    finally:
        db.close()


# ── Bambu Cloud MQTT bridge ───────────────────────────────────────────────────

async def on_cloud_print_start(printer_id: int, subtask_name: str, serial: str, design_title: str = "", title: str = "") -> None:
    """
    Called by bambu_cloud_client when MQTT gcode_state transitions to RUNNING.
    """
    db: Session = SessionLocal()
    try:
        printer = db.get(PrinterConfig, printer_id)
        if not printer:
            log.warning("Cloud: on_cloud_print_start — no printer found for id=%s", printer_id)
            return

        # On first MQTT event after (re)start, recover open job from DB instead of
        # creating a duplicate when the printer is already mid-print.
        if printer_id not in _state:
            open_job = (
                db.query(PrintJob)
                .filter(
                    PrintJob.printer_name == printer.name,
                    PrintJob.source == "auto",
                    PrintJob.finished_at == None,  # noqa: E711
                )
                .order_by(PrintJob.started_at.desc())
                .first()
            )
            if open_job:
                # Cross-check: if the new RUNNING message names a different file
                # than the open job, the open job is stale (finished but not closed,
                # e.g. container crashed before FINISH arrived).  Close it and fall
                # through to create the new job.
                stale = (
                    open_job.model_name
                    and subtask_name
                    and open_job.model_name != subtask_name
                )
                if stale:
                    log.info(
                        "Cloud: stale open job #%d (%r) — new print is %r; closing stale job",
                        open_job.id, open_job.model_name, subtask_name,
                    )
                    open_job.finished_at = datetime.now(timezone.utc)
                    if open_job.started_at:
                        started = (
                            open_job.started_at.replace(tzinfo=timezone.utc)
                            if open_job.started_at.tzinfo is None
                            else open_job.started_at
                        )
                        open_job.duration_seconds = int(
                            (open_job.finished_at - started).total_seconds()
                        )
                    db.commit()
                    # Fall through to create the new job
                else:
                    log.info(
                        "Cloud: Recovered open PrintJob #%d for %s after restart",
                        open_job.id, printer.name,
                    )
                    _state[printer_id] = {"stage": "printing", "job_id": open_job.id}
                    return  # already have an open job — do not create a duplicate

        # Guard: don't open a duplicate job if already tracking one
        prev = _state.get(printer_id, {})
        if prev.get("stage") in _PRINTING_STAGES:
            return

        # Finalize standby measurement: idle period ends when new print starts
        if printer.energy_sensor_entity_id and printer.standby_start_kwh is not None:
            try:
                from .ha_client import get_ha_state
                energy_now = await get_ha_state(printer.energy_sensor_entity_id)
                if energy_now is not None and energy_now >= printer.standby_start_kwh:
                    delta = round(energy_now - printer.standby_start_kwh, 4)
                    printer.standby_kwh = round((printer.standby_kwh or 0.0) + delta, 4)
                    log.info("Standby: +%.4f kWh for %s (total: %.4f)", delta, printer.name, printer.standby_kwh)
                printer.standby_start_kwh = None
                db.commit()
            except Exception as exc:
                log.warning("Standby: finalization failed for %s: %s", printer.name, exc)

        from . import bambu_cloud_client
        bambu_cloud_client.reset_print_trays(serial)
        ams_snapshot = bambu_cloud_client.get_ams_snapshot_for_serial(serial)  # remain_pct only (legacy field)
        ams_detail_now = bambu_cloud_client.get_ams_detail_for_serial(serial)  # full detail for rich snapshot
        status = bambu_cloud_client.get_printer_cloud_status(serial)

        # The MQTT pushall delivers tray_now BEFORE gcode_state=RUNNING, so
        # reset_print_trays() above already cleared it.  Re-seed the slot now
        # from the cached status so the initial tray is always captured.
        tray_now_at_start = status.get("tray_now")
        if tray_now_at_start is not None:
            try:
                seeded_idx = int(tray_now_at_start)
                bambu_cloud_client.seed_active_slot(serial, seeded_idx)
                log.info(
                    "PRINT START [%s]: seeded initial tray_now=%s into active slots",
                    printer.name, tray_now_at_start,
                )
            except (TypeError, ValueError):
                pass

        log.info(
            "PRINT START [%s] subtask=%r task_id=%s ams_slots=%s",
            printer.name, subtask_name, status.get("task_id"),
            sorted(ams_detail_now.keys()),
        )

        task_id_str = str(status["task_id"]) if status.get("task_id") is not None else None

        # Fetch start time and designTitle from the cloud task API in one call.
        # - start_time: MQTT pushall lacks the real print start time when the app
        #   was down at print start — the task API has the authoritative value.
        # - design_title: the MQTT pushall delivers fields across multiple messages;
        #   the gcode_state=RUNNING message often arrives before the designTitle
        #   message, so the MQTT cache may not have it yet.
        task_meta = await bambu_cloud_client.get_task_metadata(serial, task_id_str)
        real_started_at = task_meta.get("start_time")
        if real_started_at:
            log.info(
                "Cloud: using task API start time %s for job (task_id=%s)",
                real_started_at.isoformat(), task_id_str,
            )

        # Use cloud designTitle if MQTT cache doesn't have it yet
        if not design_title and task_meta.get("design_title"):
            design_title = task_meta["design_title"]
            log.info("Cloud: using task API designTitle %r for job", design_title)

        # Re-evaluate display name with potentially updated design_title
        if design_title:
            display_name = design_title
        elif title:
            display_name = title
        else:
            display_name = subtask_name
            for ext in (".gcode", ".3mf", ".bgcode"):
                if display_name.lower().endswith(ext):
                    display_name = display_name[: -len(ext)]
                    break
        if not display_name:
            display_name = f"Print {datetime.now().strftime('%Y-%m-%d %H:%M')}"

        # Rich spool snapshot: {slot_key: {spool_id, weight_g, material, color}}
        # Used at print end for swap detection and auto-switch split calculation.
        spool_snap: dict = {}
        # The external spool can be assigned manually even when the printer has not
        # reported vt_tray yet — include it so swap detection works for it too.
        snapshot_slots = dict(ams_detail_now)
        for ext_key in bambu_cloud_client.EXT_SLOT_KEYS:
            snapshot_slots.setdefault(ext_key, {})
        for slot_key, slot_info in snapshot_slots.items():
            full_slot = f"{printer.name}:{slot_key}"
            snap_spool = (
                db.query(Spool).filter(Spool.ams_slot == full_slot, Spool.current_weight_g > 0).first()
                or db.query(Spool).filter(Spool.ams_slot == slot_key, Spool.current_weight_g > 0).first()
            )
            if not slot_info and snap_spool is None:
                continue  # unreported external slot with no assigned spool — nothing to snapshot
            spool_snap[slot_key] = {
                "spool_id": snap_spool.id if snap_spool else None,
                "weight_g": snap_spool.current_weight_g if snap_spool else None,
                "material": slot_info.get("material"),
                "color": slot_info.get("color"),
            }

        for _sk, _sv in spool_snap.items():
            log.info(
                "PRINT START snapshot [%s] %s: spool_id=%s material=%s color=%s weight_g=%s",
                printer.name, _sk, _sv.get("spool_id"), _sv.get("material"), _sv.get("color"), _sv.get("weight_g"),
            )

        nozzle_d = status.get("nozzle_diameter")
        job = PrintJob(
            name=display_name,
            model_name=subtask_name or None,
            design_title=design_title or None,
            started_at=real_started_at or datetime.now(timezone.utc),
            source="auto",
            printer_name=printer.name,
            success=True,
            ams_snapshot_start=ams_snapshot,
            ams_spool_snapshot=spool_snap if spool_snap else None,
            task_id=task_id_str,
            project_id=str(status["project_id"]) if status.get("project_id") is not None else None,
            total_layer_num=status.get("total_layer_num"),
            nozzle_diameter=str(nozzle_d) if nozzle_d is not None else None,
            nozzle_type=status.get("nozzle_type"),
            print_type=status.get("print_type"),
        )
        db.add(job)
        db.commit()
        db.refresh(job)

        # Snapshot energy sensor value at print start — stored in DB so it survives container restarts
        if printer.energy_sensor_entity_id:
            try:
                from .ha_client import get_ha_state
                energy_snapshot = await get_ha_state(printer.energy_sensor_entity_id)
                if energy_snapshot is not None:
                    job.energy_start_kwh = energy_snapshot
                    db.commit()
                    log.info("Cloud: energy snapshot at start = %.4f kWh for job #%d", energy_snapshot, job.id)
                else:
                    log.warning("Cloud: could not read energy sensor %s at print start", printer.energy_sensor_entity_id)
            except Exception as exc:
                log.warning("Cloud: energy sensor read failed at print start for job #%d: %s", job.id, exc)

        _state[printer_id] = {"stage": "printing", "job_id": job.id}
        log.info("Cloud: Created PrintJob #%d for %s", job.id, printer.name)
    except Exception as exc:
        log.error("Cloud: on_cloud_print_start failed for printer_id=%s serial=%s: %s",
                  printer_id, serial, exc, exc_info=True)
    finally:
        db.close()


async def on_cloud_print_end(printer_id: int, success: bool, gcode_state: str) -> None:
    """
    Called by bambu_cloud_client when MQTT gcode_state transitions to FINISH,
    FAILED, or IDLE (with an open job).
    """
    prev = _state.get(printer_id, {})
    if prev.get("stage") not in _PRINTING_STAGES:
        # Not actively tracking a job in memory.  On IDLE/FINISH/FAILED events
        # (which the printer also sends after a restart + pushall), close any
        # stale open job that was left unclosed when the container restarted
        # mid-print.  Without this, the recovery block in on_cloud_print_start
        # would re-attach the next new print to the stale job instead of opening
        # a fresh one.
        if gcode_state in ("IDLE", "FINISH", "FAILED"):
            db: Session = SessionLocal()
            try:
                printer = db.get(PrinterConfig, printer_id)
                if printer:
                    stale = (
                        db.query(PrintJob)
                        .filter(
                            PrintJob.printer_name == printer.name,
                            PrintJob.source == "auto",
                            PrintJob.finished_at == None,  # noqa: E711
                        )
                        .order_by(PrintJob.started_at.desc())
                        .first()
                    )
                    if stale:
                        log.info(
                            "Cloud: closing stale open job #%d for %s "
                            "(gcode_state=%s, not actively tracked)",
                            stale.id, printer.name, gcode_state,
                        )
                        await _on_print_end(
                            printer, db, stale.id,
                            success=(gcode_state != "FAILED"),
                        )
                        # _on_print_end already takes a standby snapshot
                    elif gcode_state == "IDLE" and printer.energy_sensor_entity_id and printer.standby_start_kwh is None:
                        # Reconnect or initial startup in IDLE — restart standby measurement
                        try:
                            from .ha_client import get_ha_state
                            energy_now = await get_ha_state(printer.energy_sensor_entity_id)
                            if energy_now is not None:
                                printer.standby_start_kwh = energy_now
                                db.commit()
                                log.info("Standby: started from %.4f kWh for %s (idle/reconnect)", energy_now, printer.name)
                        except Exception as exc:
                            log.warning("Standby: reconnect snapshot failed for %s: %s", printer.name, exc)
            finally:
                db.close()
        return

    db: Session = SessionLocal()
    try:
        printer = db.get(PrinterConfig, printer_id)
        if not printer:
            return

        from . import bambu_cloud_client
        serial = getattr(printer, "bambu_serial", None)
        status = bambu_cloud_client.get_printer_cloud_status(serial) if serial else {}
        extra = {
            "layer_num":       status.get("layer_num"),
            "total_layer_num": status.get("total_layer_num"),
            "error_code":      str(status["mc_print_error_code"]) if not success and status.get("mc_print_error_code") is not None else None,
        }

        job_id = prev.get("job_id")
        try:
            await _on_print_end(printer, db, job_id, success=success, extra_fields=extra)
        except Exception as exc:
            log.error("Cloud: _on_print_end failed for printer %s job #%s: %s", printer.name, job_id, exc)
            _state[printer_id] = {"stage": "idle", "job_id": None}
    finally:
        db.close()
