"""Normalize treatments from Trio, Loop, AAPS, xDrip+ and tconnectsync into one row shape."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .timeutil import doc_time

TYPES = (
    "bolus", "smb", "carbs", "temp_basal", "suspend", "resume",
    "temp_target", "override", "profile_switch",
    "site_change", "sensor_change", "insulin_change", "bg_check", "note", "other",
)

_BOLUS_EVENTS = {"correction bolus", "meal bolus", "snack bolus", "bolus", "combo bolus", "bolus wizard"}
_CARB_EVENTS = {"carb correction", "carbs", "meal", "snack"}
_SIMPLE = {
    "temp basal": "temp_basal",
    "suspend pump": "suspend", "pump suspend": "suspend", "suspend": "suspend",
    "resume pump": "resume", "pump resume": "resume", "resume": "resume",
    "temporary target": "temp_target", "temp target": "temp_target",
    "temporary override": "override", "exercise": "override", "override": "override",
    "profile switch": "profile_switch",
    "site change": "site_change", "cannula change": "site_change", "pod change": "site_change",
    "sensor start": "sensor_change", "sensor change": "sensor_change",
    "insulin change": "insulin_change", "reservoir change": "insulin_change", "cartridge change": "insulin_change",
    "bg check": "bg_check",
    "note": "note", "announcement": "note", "question": "note", "d.a.d. alert": "note",
}


@dataclass
class Treatment:
    t: datetime
    type: str
    insulin: float | None = None
    carbs: float | None = None
    rate: float | None = None
    duration_min: float | None = None
    detail: str = ""
    by: str = ""
    id: str | None = None
    raw: dict = field(default_factory=dict, repr=False)

    @property
    def end(self) -> datetime | None:
        if self.duration_min is None:
            return None
        return self.t + timedelta(minutes=self.duration_min)


def _num(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _duration(doc: dict) -> float | None:
    d = _num(doc.get("duration"))
    if d is None:
        ms = _num(doc.get("durationInMilliseconds"))
        if ms is not None:
            d = ms / 60000
    return d


def _clip(s, n: int = 80) -> str:
    s = " ".join(str(s or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def is_auto_bolus(doc: dict) -> bool:
    if doc.get("isSMB") is True or doc.get("automatic") is True:
        return True
    if str(doc.get("type", "")).upper() == "SMB":
        return True
    return str(doc.get("eventType", "")).strip().lower() in ("smb", "automatic bolus")


def normalize(doc: dict) -> Treatment | None:
    t = doc_time(doc)
    if t is None:
        return None
    ev_raw = str(doc.get("eventType") or "").strip()
    ev = ev_raw.lower()
    insulin = _num(doc.get("insulin"))
    if insulin is None and ev in ("smb", "automatic bolus"):
        insulin = _num(doc.get("amount"))
    carbs = _num(doc.get("carbs"))
    by = _clip(doc.get("enteredBy"), 40)
    tid = str(doc["_id"]) if doc.get("_id") is not None else None
    base = dict(t=t, by=by, id=tid, raw=doc)

    if ev in _BOLUS_EVENTS or ev in ("smb", "automatic bolus") or (insulin and insulin > 0 and ev not in _SIMPLE):
        if insulin and insulin > 0:
            typ = "smb" if is_auto_bolus(doc) else "bolus"
            return Treatment(type=typ, insulin=insulin, carbs=carbs if carbs else None,
                             detail=_clip(doc.get("notes"), 80), **base)
        if carbs and carbs > 0:
            return Treatment(type="carbs", carbs=carbs, detail=_clip(doc.get("notes"), 80), **base)
        return None  # zero bolus records carry nothing
    if ev in _CARB_EVENTS or (not ev and carbs):
        if carbs and carbs > 0:
            return Treatment(type="carbs", carbs=carbs, insulin=insulin if insulin else None,
                             detail=_clip(doc.get("notes"), 80), **base)
        return None

    typ = _SIMPLE.get(ev)
    if typ == "temp_basal":
        rate = _num(doc.get("absolute"))
        if rate is None:
            rate = _num(doc.get("rate"))
        detail = ""
        if rate is None and _num(doc.get("percent")) is not None:
            detail = f"{_num(doc.get('percent')):+g}%"
        return Treatment(type="temp_basal", rate=rate, duration_min=_duration(doc), detail=detail, **base)
    if typ in ("suspend", "resume"):
        return Treatment(type=typ, duration_min=_duration(doc), **base)
    if typ == "temp_target":
        lo, hi = _num(doc.get("targetBottom")), _num(doc.get("targetTop"))
        units = doc.get("units") or ""
        detail = _clip(doc.get("reason") or doc.get("notes"), 40)
        if lo is not None or hi is not None:
            rng = f"{lo:g}-{hi:g}" if lo is not None and hi is not None else f"{(lo if lo is not None else hi):g}"
            detail = f"{rng} {units}".strip() + (f" {detail}" if detail else "")
        dur = _duration(doc)
        return Treatment(type="temp_target", duration_min=dur, detail=detail if dur else "cancel", **base)
    if typ == "override":
        name = doc.get("reason") or doc.get("notes") or doc.get("name") or ""
        extra = []
        if _num(doc.get("insulinNeedsScaleFactor")) not in (None, 1.0):
            extra.append(f"{round(_num(doc.get('insulinNeedsScaleFactor')) * 100):d}%")
        if doc.get("correctionRange"):
            cr = doc["correctionRange"]
            if isinstance(cr, list) and len(cr) == 2:
                extra.append(f"target {cr[0]}-{cr[1]}")
        detail = _clip(" ".join([str(name)] + extra), 80)
        return Treatment(type="override", duration_min=_duration(doc), detail=detail, **base)
    if typ == "profile_switch":
        name = doc.get("profile") or doc.get("profileName") or ""
        pct = _num(doc.get("percentage"))
        ts = _num(doc.get("timeshift"))
        bits = [str(name)]
        if pct not in (None, 100.0):
            bits.append(f"{pct:g}%")
        if ts:
            bits.append(f"shift {ts:+g}h")
        return Treatment(type="profile_switch", duration_min=_duration(doc), detail=_clip(" ".join(bits), 80), **base)
    if typ == "bg_check":
        g = _num(doc.get("glucose"))
        detail = f"{g:g} {doc.get('units') or ''}".strip() if g is not None else ""
        return Treatment(type="bg_check", carbs=carbs if carbs else None, detail=detail, **base)
    if typ in ("site_change", "sensor_change", "insulin_change"):
        return Treatment(type=typ, detail=_clip(doc.get("notes"), 80), **base)
    if typ == "note":
        return Treatment(type="note", detail=_clip(doc.get("notes") or doc.get("reason"), 80), **base)
    return Treatment(type="other", detail=_clip(ev_raw or doc.get("notes"), 80), insulin=insulin, carbs=carbs, **base)


def normalize_all(docs: list[dict]) -> list[Treatment]:
    out: list[Treatment] = []
    seen: set = set()
    for d in docs:
        t = normalize(d)
        if t is None:
            continue
        # The same event uploaded by two apps: same type, minute and amounts.
        key = (t.type, int(t.t.timestamp() // 60), t.insulin, t.carbs, t.rate)
        if key in seen and t.type not in ("note", "other"):
            continue
        seen.add(key)
        out.append(t)
    out.sort(key=lambda x: x.t)
    return out


def parse_types(types: list[str] | str | None) -> set[str] | None:
    if not types:
        return None
    if isinstance(types, str):
        types = [x.strip() for x in types.split(",") if x.strip()]
    bad = [x for x in types if x not in TYPES]
    if bad:
        raise ValueError(f"unknown treatment type(s) {bad}; use {', '.join(TYPES)}")
    return set(types)
