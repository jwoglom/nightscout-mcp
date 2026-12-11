"""Closed-loop history from devicestatus (Trio/OpenAPS/AAPS `openaps`, Loop `loop`)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .timeutil import doc_time, parse_ns_time

GAP = timedelta(minutes=15)


@dataclass
class LoopRow:
    t: datetime
    iob: float | None = None
    cob: float | None = None
    eventual_bg: float | None = None      # mg/dL
    sensitivity_ratio: float | None = None
    temp_rate: float | None = None
    smb_u: float | None = None
    enacted: bool = False
    failure: str | None = None
    reason: str | None = None
    device: str | None = None
    predictions: dict[str, list[float]] = field(default_factory=dict)


def _n(v) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def from_devicestatus(doc: dict) -> LoopRow | None:
    t = doc_time(doc)
    if t is None:
        return None
    oa = doc.get("openaps")
    lp = doc.get("loop")
    if isinstance(oa, dict):
        sug = oa.get("suggested") if isinstance(oa.get("suggested"), dict) else {}
        en = oa.get("enacted") if isinstance(oa.get("enacted"), dict) else {}
        iob = oa.get("iob")
        if isinstance(iob, list):
            iob = iob[0] if iob else {}
        iob = iob if isinstance(iob, dict) else {}
        row = LoopRow(t=t, device=doc.get("device"))
        row.iob = _n(iob.get("iob")) if iob else _n(sug.get("IOB"))
        row.cob = _n(sug.get("COB"))
        row.eventual_bg = _n(sug.get("eventualBG"))
        row.sensitivity_ratio = _n(sug.get("sensitivityRatio"))
        row.reason = sug.get("reason")
        if en:
            # Some systems re-upload the last enactment; count it only if it's recent.
            et = parse_ns_time(en.get("timestamp")) or parse_ns_time(en.get("deliverAt")) or t
            fresh = abs((et - t).total_seconds()) <= 600
            ok = en.get("received") is not False and fresh
            if ok:
                row.enacted = True
                row.temp_rate = _n(en.get("rate"))
                smb = _n(en.get("units"))
                row.smb_u = smb if smb and smb > 0 else None
        err = sug.get("error") or oa.get("error")
        if err:
            row.failure = str(err)[:120]
        for src in (sug, en):
            if isinstance(src.get("predBGs"), dict) and not row.predictions:
                row.predictions = {k: v for k, v in src["predBGs"].items() if isinstance(v, list)}
        return row
    if isinstance(lp, dict):
        row = LoopRow(t=t, device=doc.get("device"))
        if isinstance(lp.get("iob"), dict):
            row.iob = _n(lp["iob"].get("iob"))
        if isinstance(lp.get("cob"), dict):
            row.cob = _n(lp["cob"].get("cob"))
        pred = lp.get("predicted")
        if isinstance(pred, dict) and isinstance(pred.get("values"), list) and pred["values"]:
            row.eventual_bg = _n(pred["values"][-1])
            row.predictions = {"Loop": pred["values"]}
        en = lp.get("enacted")
        if isinstance(en, dict) and en.get("received") is not False:
            row.enacted = True
            row.temp_rate = _n(en.get("rate"))
            smb = _n(en.get("bolusVolume"))
            row.smb_u = smb if smb and smb > 0 else None
        if lp.get("failureReason"):
            row.failure = str(lp["failureReason"])[:120]
        return row
    return None


def rows_from(docs: list[dict]) -> list[LoopRow]:
    out = [r for r in (from_devicestatus(d) for d in docs) if r is not None]
    out.sort(key=lambda r: r.t)
    # Drop duplicate uploads of the same cycle.
    dedup: list[LoopRow] = []
    for r in out:
        if dedup and abs((r.t - dedup[-1].t).total_seconds()) < 30 and r.device == dedup[-1].device:
            continue
        dedup.append(r)
    return dedup


def gaps(rows: list[LoopRow], start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    pts = [start] + [r.t for r in rows] + [end]
    out = []
    for a, b in zip(pts, pts[1:]):
        if b - a > GAP:
            out.append((a, b))
    return out


def pump_info(doc: dict) -> dict:
    p = doc.get("pump") if isinstance(doc.get("pump"), dict) else {}
    out = {}
    if _n(p.get("reservoir")) is not None:
        out["reservoir_u"] = _n(p.get("reservoir"))
    bat = p.get("battery")
    if isinstance(bat, dict):
        if _n(bat.get("percent")) is not None:
            out["battery_pct"] = _n(bat.get("percent"))
        elif _n(bat.get("voltage")) is not None:
            out["battery_v"] = _n(bat.get("voltage"))
    st = p.get("status")
    if isinstance(st, dict):
        if "suspended" in st:
            out["suspended"] = bool(st.get("suspended"))
        if "bolusing" in st:
            out["bolusing"] = bool(st.get("bolusing"))
    return out
