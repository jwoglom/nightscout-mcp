from datetime import datetime, timedelta

import pytest

from nightscout_mcp import insulin as I
from nightscout_mcp import profile as P
from nightscout_mcp import treatments as T

from conftest import TZ, UTC, iso, profile_doc

DAY = datetime(2026, 11, 10, 5, 0, tzinfo=UTC)  # local midnight EST


def tr(minutes, **kw):
    return {"created_at": iso(DAY + timedelta(minutes=minutes)), **kw}


def test_normalize_variants():
    rows = T.normalize_all([
        tr(0, eventType="Correction Bolus", insulin=0.3, isSMB=True, enteredBy="Trio"),          # Trio SMB
        tr(5, eventType="Correction Bolus", insulin=0.2, automatic=True, enteredBy="loop://iPhone"),  # Loop auto
        tr(10, eventType="Correction Bolus", insulin=0.25, type="SMB", enteredBy="AndroidAPS"),  # AAPS
        tr(15, eventType="Meal Bolus", insulin=4.0, carbs=40, enteredBy="Trio"),
        tr(20, eventType="Carb Correction", carbs=15),
        tr(25, eventType="Temp Basal", absolute=0.8, duration=30),
        tr(30, eventType="Temporary Target", targetBottom=140, targetTop=140, units="mg/dl", duration=60),
        tr(35, eventType="Temporary Target", duration=0),
        tr(40, eventType="Exercise", notes="Walk", duration=60),
        tr(45, eventType="Profile Switch", profile="Default", percentage=80, duration=0),
        tr(50, eventType="Site Change"),
        tr(55, eventType="Note", notes="made-up note"),
        tr(60, eventType="Correction Bolus", insulin=0),   # empty, dropped
        tr(65, eventType="Something New"),
    ])
    types = [r.type for r in rows]
    assert types == ["smb", "smb", "smb", "bolus", "carbs", "temp_basal", "temp_target", "temp_target",
                     "override", "profile_switch", "site_change", "note", "other"]
    meal = rows[3]
    assert meal.insulin == 4.0 and meal.carbs == 40
    assert rows[6].detail.startswith("140-140")
    assert rows[7].detail == "cancel"
    assert rows[9].detail == "Default 80%"


def test_duplicate_uploads_collapse():
    a = tr(0, eventType="Meal Bolus", insulin=2.0, carbs=20, enteredBy="Trio")
    b = tr(0, eventType="Meal Bolus", insulin=2.0, carbs=20, enteredBy="tconnectsync")
    assert len(T.normalize_all([a, b])) == 1


def timeline(trs, basal=1.0):
    return P.Timeline([profile_doc(basal=basal)], trs, TZ)


def test_basal_integration_temp_and_suspend():
    trs = T.normalize_all([
        tr(60, eventType="Temp Basal", absolute=2.0, duration=60),      # +1 U over scheduled
        tr(300, eventType="Suspend Pump"),
        tr(330, eventType="Resume Pump"),                               # -0.5 U
        tr(600, eventType="Correction Bolus", insulin=1.0, isSMB=True),
        tr(700, eventType="Meal Bolus", insulin=3.0, carbs=30),
    ])
    end = DAY + timedelta(days=1)
    g = I.summarize(DAY, end, trs, timeline(trs), TZ, "day")["2026-11-10"].out()
    assert g["basal_u"] == pytest.approx(24.5, abs=0.01)
    assert g["scheduled_basal_u"] == pytest.approx(24.0, abs=0.01)
    assert g["bolus_auto_u"] == 1.0 and g["bolus_manual_u"] == 3.0
    assert g["tdd_u"] == pytest.approx(28.5, abs=0.01)
    assert g["carbs_g"] == 30 and g["carb_entries"] == 1
    assert g["basal_estimated"] is True  # almost all scheduled fill


def test_continuous_temp_basals_not_estimated():
    docs = [tr(m, eventType="Temp Basal", absolute=0.5, duration=30) for m in range(0, 1440, 5)]
    trs = T.normalize_all(docs)
    g = I.summarize(DAY, DAY + timedelta(days=1), trs, timeline(trs), TZ, "none")["all"].out()
    assert g["basal_u"] == pytest.approx(12.0, abs=0.01)
    assert g["basal_estimated"] is False


def test_profile_switch_percentage_scales_basal():
    trs = T.normalize_all([tr(0, eventType="Profile Switch", profile="Default", percentage=50, duration=0)])
    g = I.summarize(DAY, DAY + timedelta(days=1), trs, timeline(trs), TZ, "none")["all"].out()
    assert g["basal_u"] == pytest.approx(12.0, abs=0.01)


def test_dst_day_has_25_hours_of_basal():
    day = datetime(2026, 11, 1, 4, 0, tzinfo=UTC)  # local midnight EDT
    end = day + timedelta(hours=25)
    g = I.summarize(day, end, [], timeline([]), TZ, "day")["2026-11-01"].out()
    assert g["basal_u"] == pytest.approx(25.0, abs=0.01)


def test_profile_compact_switch_and_diff():
    doc1 = profile_doc(datetime(2026, 1, 1, tzinfo=UTC), basal=1.0)
    doc2 = profile_doc(datetime(2026, 11, 5, tzinfo=UTC), basal=1.2)
    doc2["store"]["Default"]["basal"] = [{"time": "00:00", "value": 1.2}, {"time": "06:00", "value": 1.4}]
    tl = P.Timeline([doc1, doc2], [], TZ)
    a = tl.at(datetime(2026, 11, 1, tzinfo=UTC)).compact("mg/dL")
    b = tl.at(datetime(2026, 11, 10, tzinfo=UTC)).compact("mg/dL")
    assert a["total_daily_basal_u"] == 24.0
    assert b["basal"] == [["00:00", 1.2], ["06:00", 1.4]]
    changes = P.diff(a, b)
    assert "basal 00:00 1.0->1.2" in changes
    assert "basal 06:00 added 1.4" in changes
    mm = b
    assert mm["isf"] == [["00:00", 50]]
    assert tl.at(datetime(2026, 11, 10, tzinfo=UTC)).compact("mmol/L")["isf"] == [["00:00", 2.8]]


def test_profile_timeshift():
    doc = profile_doc()
    doc["store"]["Default"]["basal"] = [{"time": "00:00", "value": 1.0}, {"time": "06:00", "value": 2.0}]
    sw = T.normalize_all([tr(0, eventType="Profile Switch", profile="Default", percentage=100, timeshift=2, duration=0)])
    p = P.Timeline([doc], sw, TZ).at(DAY + timedelta(hours=1))
    # 06:00 value now applies from 08:00
    assert P.value_at(p.basal, 7 * 3600) == 1.0
    assert P.value_at(p.basal, 8 * 3600) == 2.0
