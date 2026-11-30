"""
Tests for external spool holder support (issue #75).

Bambu protocol (BambuStudio DevDefs.h / DeviceManager.cpp / DevExtruderSystem.cpp):
  - print.vt_tray           → single external spool (single-extruder printers) → "ext1"
  - print.vir_slot[] id 255 → main external slot → "ext1"
    print.vir_slot[] id 254 → deputy external slot (H2D left) → "ext2"
  - print mappings (amsDetailMapping.ams / amsMapping2.amsId): 255 → ext1, 254 → ext2
  - ams.tray_now: 254 = external spool loaded, 255 = nothing loaded
"""
import pytest
from unittest.mock import patch

from app import bambu_cloud_client as bcc
from tests.conftest import make_spool_payload


SERIAL = "EXTSERIAL"


@pytest.fixture(autouse=True)
def _clean_caches():
    """Isolate the module-level MQTT caches between tests."""
    for cache in (bcc._ams_cache, bcc._printer_status_cache, bcc._print_active_slot_keys,
                  bcc._print_active_trays, bcc._ams_unit_tray_counts):
        cache.pop(SERIAL, None)
    yield
    for cache in (bcc._ams_cache, bcc._printer_status_cache, bcc._print_active_slot_keys,
                  bcc._print_active_trays, bcc._ams_unit_tray_counts):
        cache.pop(SERIAL, None)


# ---------------------------------------------------------------------------
# MQTT parsing → cache
# ---------------------------------------------------------------------------

class TestExternalSpoolParsing:
    def test_vt_tray_stored_as_ext1(self):
        bcc._process_device_message(SERIAL, {"print": {"vt_tray": {
            "id": "254", "tray_type": "PETG", "tray_sub_brands": "PETG HF",
            "tray_color": "00FF00FF", "remain": 0,
        }}})
        ext = bcc.get_ams_detail_for_serial(SERIAL)["ext1"]
        assert ext["material"] == "PETG HF"
        assert ext["color"] == "#00FF00"

    def test_external_remain_not_stored(self):
        """The printer does not measure the external spool — remain must not leak
        into the weight-sync snapshot (would sync a bogus 0%)."""
        bcc._process_device_message(SERIAL, {"print": {"vt_tray": {
            "tray_type": "PLA", "tray_color": "FFFFFFFF", "remain": 0,
        }}})
        assert "remain" not in bcc.get_ams_detail_for_serial(SERIAL)["ext1"]
        assert "ext1" not in bcc.get_ams_snapshot_for_serial(SERIAL)

    def test_vir_slot_main_and_deputy(self):
        bcc._process_device_message(SERIAL, {"print": {"vir_slot": [
            {"id": "255", "tray_type": "PLA", "tray_color": "FF0000FF"},
            {"id": "254", "tray_type": "ABS", "tray_color": "0000FFFF"},
        ]}})
        detail = bcc.get_ams_detail_for_serial(SERIAL)
        assert detail["ext1"]["material"] == "PLA"
        assert detail["ext2"]["material"] == "ABS"
        assert bcc.has_deputy_ext(SERIAL) is True

    def test_vir_slot_takes_precedence_over_vt_tray(self):
        bcc._process_device_message(SERIAL, {"print": {
            "vir_slot": [{"id": "255", "tray_type": "PLA"}],
            "vt_tray": {"tray_type": "TPU"},
        }})
        assert bcc.get_ams_detail_for_serial(SERIAL)["ext1"]["material"] == "PLA"

    def test_incremental_update_keeps_material(self):
        bcc._process_device_message(SERIAL, {"print": {"vt_tray": {"tray_type": "PLA", "tray_color": "FF0000FF"}}})
        bcc._process_device_message(SERIAL, {"print": {"vt_tray": {"k": 0.02}}})
        ext = bcc.get_ams_detail_for_serial(SERIAL)["ext1"]
        assert ext["material"] == "PLA"
        assert ext["color"] == "#FF0000"

    def test_single_ext_printer_has_no_deputy(self):
        bcc._process_device_message(SERIAL, {"print": {"vt_tray": {"tray_type": "PLA"}}})
        assert bcc.has_deputy_ext(SERIAL) is False

    def test_external_does_not_touch_ams_trays(self):
        bcc._process_device_message(SERIAL, {"print": {
            "ams": {"ams": [{"id": "0", "tray": [{"id": "0", "tray_type": "PLA", "remain": 50}]}]},
            "vt_tray": {"tray_type": "PETG"},
        }})
        detail = bcc.get_ams_detail_for_serial(SERIAL)
        assert detail["ams1_tray1"]["material"] == "PLA"
        assert detail["ams1_tray1"]["remain"] == 50.0
        assert detail["ext1"]["material"] == "PETG"
        assert bcc.get_ams_unit_tray_counts(SERIAL) == {1: 1}


# ---------------------------------------------------------------------------
# Index converters
# ---------------------------------------------------------------------------

class TestConverters:
    @pytest.mark.parametrize("idx,has_ext2,expected", [
        (255, False, "ext1"),
        (254, False, "ext1"),
        (255, True, "ext1"),
        (254, True, "ext2"),
        (0, False, "ams1_tray1"),
        (128, False, "ams129_tray1"),
    ])
    def test_mapping_index_to_slot_key(self, idx, has_ext2, expected):
        assert bcc.mapping_index_to_slot_key(idx, {}, has_ext2) == expected

    @pytest.mark.parametrize("idx,expected", [
        (254, "ext1"),        # external spool loaded
        (255, None),          # nothing loaded
        (3, "ams1_tray4"),
    ])
    def test_tray_now_to_slot_key(self, idx, expected):
        assert bcc.tray_now_to_slot_key(idx, {}) == expected

    def test_ams_index_converter_unchanged_for_sentinels(self):
        assert bcc._ams_index_to_slot_key(254) is None
        assert bcc._ams_index_to_slot_key(255) is None

    def test_tray_now_tracking_marks_ext1_active(self):
        bcc.reset_print_trays(SERIAL)
        bcc._process_device_message(SERIAL, {"print": {"ams": {"tray_now": "254"}}})
        assert bcc.get_print_active_slot_keys(SERIAL) == {"ext1"}

    def test_tray_now_255_tracks_nothing(self):
        bcc.reset_print_trays(SERIAL)
        bcc._process_device_message(SERIAL, {"print": {"ams": {"tray_now": "255"}}})
        assert bcc.get_print_active_slot_keys(SERIAL) == set()


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------

def _printer(client, serial=SERIAL, name="P1S"):
    r = client.post("/api/printers", json={"name": name, "bambu_serial": serial, "is_active": True})
    assert r.status_code == 201
    return r.json()


class TestAMSEndpointExternal:
    def test_ext1_always_present_without_mqtt_data(self, client):
        p = _printer(client)
        trays = client.get(f"/api/printers/{p['id']}/ams").json()
        ext = [t for t in trays if t["is_external"]]
        assert [t["slot_key"] for t in ext] == ["ext1"]
        assert ext[0]["ams_id"] is None
        assert ext[0]["ha_remaining"] is None
        assert ext[0]["spool"] is None

    def test_ext_reported_material_and_ams_trays_flagged(self, client):
        p = _printer(client)
        bcc._ams_cache[SERIAL] = {
            "ams1_tray1": {"material": "PLA", "color": "#FF0000", "remain": 80.0},
            "ext1": {"material": "PETG", "color": "#00FF00"},
        }
        trays = client.get(f"/api/printers/{p['id']}/ams").json()
        by_key = {t["slot_key"]: t for t in trays}
        assert by_key["ams1_tray1"]["is_external"] is False
        assert by_key["ext1"]["is_external"] is True
        assert by_key["ext1"]["ha_material"] == "PETG"
        assert by_key["ext1"]["ha_color_hex"] == "#00FF00"
        # external entries come after the AMS trays
        assert trays[-1]["slot_key"] == "ext1"

    def test_ext2_only_when_reported(self, client):
        p = _printer(client)
        bcc._ams_cache[SERIAL] = {"ext1": {}, "ext2": {"material": "ABS"}}
        trays = client.get(f"/api/printers/{p['id']}/ams").json()
        assert [t["slot_key"] for t in trays if t["is_external"]] == ["ext1", "ext2"]

    def test_assign_spool_to_external_slot(self, client):
        p = _printer(client)
        spool = client.post("/api/spools", json=make_spool_payload()).json()
        r = client.post(f"/api/printers/{p['id']}/ams/ext1/assign", json={"spool_id": spool["id"]})
        assert r.status_code == 200
        assert client.get(f"/api/spools/{spool['id']}").json()["ams_slot"] == "P1S:ext1"

        trays = client.get(f"/api/printers/{p['id']}/ams").json()
        ext = next(t for t in trays if t["slot_key"] == "ext1")
        assert ext["spool"]["id"] == spool["id"]

    def test_status_active_tray_external(self, client):
        p = _printer(client)
        with patch("app.bambu_cloud_client.get_printer_cloud_status", return_value={"tray_now": "254"}):
            assert client.get(f"/api/printers/{p['id']}/status").json()["active_tray"] == "ext1"
        with patch("app.bambu_cloud_client.get_printer_cloud_status", return_value={"tray_now": "255"}):
            assert client.get(f"/api/printers/{p['id']}/status").json()["active_tray"] is None


# ---------------------------------------------------------------------------
# Print start — spool snapshot includes the external spool
# ---------------------------------------------------------------------------

class TestPrintStartSnapshotExternal:
    async def _start(self, session, session_factory, printer_name="P1S"):
        from unittest.mock import AsyncMock
        from app import print_monitor
        from app.models import PrinterConfig, PrintJob

        printer = PrinterConfig(name=printer_name, bambu_serial=SERIAL, is_active=True)
        session.add(printer)
        session.commit()
        print_monitor._state.pop(printer.id, None)
        with patch("app.print_monitor.SessionLocal", session_factory), \
             patch("app.bambu_cloud_client.get_task_metadata", new=AsyncMock(return_value={})):
            await print_monitor.on_cloud_print_start(printer.id, "part.3mf", SERIAL)
        print_monitor._state.pop(printer.id, None)
        session.expire_all()
        return session.query(PrintJob).filter(PrintJob.printer_name == printer_name).one()

    async def test_assigned_external_spool_snapshotted_without_vt_tray(self, session, session_factory):
        """Manually assigned external spool is captured even if the printer never sent vt_tray."""
        from app.models import Spool
        spool = Spool(brand="X", material="PLA", color_name="Red", color_hex="#FF0000",
                      initial_weight_g=1000, current_weight_g=700, ams_slot="P1S:ext1")
        session.add(spool)
        session.commit()

        job = await self._start(session, session_factory)

        assert job.ams_spool_snapshot["ext1"]["spool_id"] == spool.id
        assert job.ams_spool_snapshot["ext1"]["weight_g"] == 700

    async def test_unassigned_unreported_external_not_snapshotted(self, session, session_factory):
        job = await self._start(session, session_factory)
        assert "ext1" not in (job.ams_spool_snapshot or {})
        assert "ext2" not in (job.ams_spool_snapshot or {})

    async def test_reported_external_snapshotted_with_material(self, session, session_factory):
        bcc._ams_cache[SERIAL] = {"ext1": {"material": "PETG", "color": "#00FF00"}}
        job = await self._start(session, session_factory)
        assert job.ams_spool_snapshot["ext1"]["material"] == "PETG"
        assert job.ams_spool_snapshot["ext1"]["spool_id"] is None


# ---------------------------------------------------------------------------
# Export / import round-trip — no model change, but the slot value must survive
# ---------------------------------------------------------------------------

class TestExternalSlotExportImport:
    def test_json_backup_roundtrip_keeps_external_slot(self, client):
        client.post("/api/spools", json=make_spool_payload(ams_slot="P1S:ext1"))
        backup = client.get("/api/data/export").json()
        assert any(s["ams_slot"] == "P1S:ext1" for s in backup["spools"])

    def test_csv_export_contains_external_slot(self, client):
        client.post("/api/spools", json=make_spool_payload(ams_slot="P1S:ext1"))
        csv_text = client.get("/api/data/export-spools-csv").text
        assert "P1S:ext1" in csv_text
