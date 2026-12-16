"""Battery-terminal power and measured installation conversion losses.

Curves describe reported meter boundaries, not cell-internal roundtrip efficiency.
Neither percentages clipped for display nor forecast power are fit observations.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from hashlib import sha256
import json
from math import isfinite, sqrt
from statistics import median


@dataclass(frozen=True)
class Curve:
    gain: float
    overhead_w: float

    def __post_init__(self):
        if any(type(x) not in (int, float) or not isfinite(x) for x in (self.gain, self.overhead_w)):
            raise ValueError("conversion curve needs finite numbers")
        if not 0 < self.gain <= 1 or not 0 <= self.overhead_w <= 10000:
            raise ValueError("conversion gain/overhead outside physical bounds")

    def output(self, input_w):
        return max(0.0, self.gain * input_w - self.overhead_w) if input_w > 0 else 0.0

    def input(self, output_w):
        return (output_w + self.overhead_w) / self.gain if output_w > 0 else 0.0


@dataclass(frozen=True)
class Conversion:
    revision: str
    grid_charge: Curve
    surplus_charge: Curve
    discharge: Curve
    idle_loss_w: float

    def __post_init__(self):
        if not isinstance(self.revision, str) or not 0 < len(self.revision) <= 128:
            raise ValueError("conversion needs a model revision")
        if type(self.idle_loss_w) not in (int, float) or not isfinite(self.idle_loss_w) or not 0 <= self.idle_loss_w <= 10000:
            raise ValueError("invalid idle loss")

    @classmethod
    def read(cls, value):
        if type(value) is not dict or set(value) != {"revision", "grid_charge", "surplus_charge", "discharge", "idle_loss_w"}:
            raise ValueError("unknown conversion model fields")
        curves = []
        for key in ("grid_charge", "surplus_charge", "discharge"):
            row = value[key]
            if type(row) is not dict or set(row) != {"gain", "overhead_w"}:
                raise ValueError("unknown conversion curve fields")
            curves.append(Curve(**row))
        return cls(value["revision"], *curves, value["idle_loss_w"])

    def wire(self):
        return asdict(self)

    def solar_capacity(self, pv_w, house_w):
        return self.surplus_charge.output(max(0.0, pv_w - house_w))

    def charge_inputs(self, dc_w, pv_w, house_w):
        solar = min(dc_w, self.solar_capacity(pv_w, house_w))
        return self.surplus_charge.input(solar), self.grid_charge.input(max(0.0, dc_w - solar))

    def charge_dc(self, ac_w, pv_w, house_w):
        """Greatest terminal input whose actual AC input fits the allocation.

        If surplus cannot activate its converter, charge_inputs assigns none
        of the allocation to that branch. A mixed branch starts only after
        its own fixed overhead is covered.
        """
        surplus = max(0.0, pv_w - house_w)
        if self.solar_capacity(pv_w, house_w) == 0:
            return self.grid_charge.output(ac_w)
        return (self.surplus_charge.output(min(ac_w, surplus))
                + self.grid_charge.output(max(0.0, ac_w - surplus)))

    def net_grid(self, charge_dc_w, discharge_dc_w, pv_w, house_w):
        """Installation overhead persists across idle and active operation.

        Directional fits include fixed overhead; efficiency-only configured
        curves do not. Keep the measured idle floor without counting fitted
        overhead twice, including discharge below the curve's zero crossing.
        """
        solar, grid = self.charge_inputs(charge_dc_w, pv_w, house_w)
        charge_fixed = ((self.surplus_charge.overhead_w / self.surplus_charge.gain if solar > 0 else 0)
                        + (self.grid_charge.overhead_w / self.grid_charge.gain if grid > 0 else 0))
        discharge_fixed = self.discharge.overhead_w if discharge_dc_w > 0 else 0
        represented = charge_fixed + min(discharge_fixed, self.discharge.gain * discharge_dc_w)
        idle = max(self.idle_loss_w, charge_fixed + discharge_fixed) - represented
        return house_w - pv_w + solar + grid - self.discharge.output(discharge_dc_w) + idle

    def house_w(self, charge_dc_w, discharge_dc_w, pv_w, net_grid_w):
        """The household demand this model needs to reproduce a measured grid exchange.

        The inverse of `net_grid`: what is left of the grid, solar and battery
        meters once the losses `net_grid` adds have been taken out.
        """
        balance = max(0.0, net_grid_w + pv_w + discharge_dc_w - charge_dc_w)
        house = balance
        # One step is exact unless solar is charging the battery, where the
        # source of the charge depends on the demand being solved for.
        for _ in range(8):
            house = min(balance, max(0.0, house + net_grid_w - self.net_grid(charge_dc_w, discharge_dc_w, pv_w, house)))
        return house


@dataclass(frozen=True)
class LossWindow:
    """Integrated comparable readings over one single-branch observation window.

    `stable` windows also hold power steady enough to place on a power curve;
    the others still measure energy, because window means are linear.
    """
    start_ms: int
    end_ms: int
    branch: str
    input_wh: float
    output_wh: float
    source_revision: str
    raw_loss_wh: float
    stable: bool = True

    def __post_init__(self):
        if (type(self.start_ms) is not int or type(self.end_ms) is not int or
                not 0 <= self.start_ms < self.end_ms or self.end_ms - self.start_ms > 900000 or
                self.branch not in ("grid_charge", "surplus_charge", "discharge", "idle") or not self.source_revision):
            raise ValueError("invalid conversion observation interval")
        if any(type(v) not in (int, float) or not isfinite(v) for v in (self.input_wh, self.output_wh, self.raw_loss_wh)):
            raise ValueError("invalid conversion observation energy")
        if self.input_wh < 0 or self.output_wh < 0:
            raise ValueError("direction must be isolated before fitting")
        if type(self.stable) is not bool:
            raise ValueError("invalid conversion observation stability")

    @property
    def hours(self):
        return (self.end_ms - self.start_ms) / 3600000


# The least evidence that identifies a branch, by regression or energy ratio.
MIN_FIT_WINDOWS = 6
MIN_FIT_INPUT_WH = 200
# Conversion and storage evidence both cover this recent period, long enough
# that a branch the battery seldom uses is still learned.
CONVERSION_EVIDENCE_MS = 30 * 86400000
# The most recent windows of each branch that a fit uses.
MAX_FIT_WINDOWS = 2000


def measured_ratio(fit):
    """The branch's measured energy ratio, or None without enough evidence."""
    ratio = fit.get("effective_energy_ratio")
    if (ratio is None or not 0 < ratio <= 1 or fit["windows"] < MIN_FIT_WINDOWS
            or fit["input_kwh"] * 1000 < MIN_FIT_INPUT_WH):
        return None
    return ratio


def fit_branch(windows, branch):
    rows = [w for w in windows if w.branch == branch]
    if not rows:
        return {"state": "no_observations", "windows": 0}
    if len({w.source_revision for w in rows}) != 1:
        raise ValueError("conversion observations use different source mappings")
    total_in = sum(w.input_wh for w in rows)
    # Energy is summed over every single-branch window; only steady windows
    # place points on the power curve.
    stable = [w for w in rows if w.stable]
    inputs = [w.input_wh / w.hours for w in stable]
    outputs = [w.output_wh / w.hours for w in stable]
    stable_in = sum(w.input_wh for w in stable)
    evidence = {"windows": len(rows), "stable_windows": len(stable), "input_kwh": total_in / 1000,
                "input_range_w": [min(inputs), max(inputs)] if inputs else None,
                "effective_energy_ratio": sum(w.output_wh for w in rows) / total_in if total_in > 0 else None,
                "basis": "reported_site_surplus" if branch == "surplus_charge" else "installation_including_overhead"}
    # Subtracting AC house consumption from PV does not independently identify
    # the PV-to-battery converter. Keep useful balances without calling them a fit.
    if branch == "surplus_charge":
        return {**evidence, "state": "source_paths_not_isolated"}
    if len(stable) < MIN_FIT_WINDOWS or stable_in < MIN_FIT_INPUT_WH or max(inputs) - min(inputs) < 500:
        return {**evidence, "state": "insufficient_power_variation"}
    rows = stable
    weights = [w.hours for w in rows]
    duration = sum(weights)
    mean_x = sum(w*x for w,x in zip(weights,inputs)) / duration
    mean_y = sum(w*y for w,y in zip(weights,outputs)) / duration
    variance = sum(w*(x-mean_x)**2 for w,x in zip(weights,inputs))
    gain = sum(w*(x-mean_x)*(y-mean_y) for w,x,y in zip(weights,inputs,outputs)) / variance
    overhead = gain*mean_x-mean_y
    rms = sqrt(sum(w*(y-(gain*x-overhead))**2 for w,x,y in zip(weights,inputs,outputs))/duration)
    if not 0 < gain <= 1 or not 0 <= overhead <= 10000 or rms > max(50, mean_y*.05):
        return {**evidence, "state": "inconsistent_fit", "rms_w": rms}
    return {**evidence, "state": "measured", "curve": asdict(Curve(gain, overhead)), "rms_w": rms}


def conversion_model(windows, *, charge_efficiency, discharge_efficiency, source_revision):
    """Existing configured assumptions remain labelled until a curve is identified.

    This does not switch command paths or silently replace a failed live reading.
    Solar-path calibration needs independent branch information; a site residual
    is retained as evidence, never relabelled as pure DC conversion efficiency.

    User requirement, 26 October 2026: efficiency is measured, not assumed.
    Charging at one constant power cannot separate gain from overhead, but its
    measured energy ratio is still a measurement at the power actually used.
    """
    current = [w for w in windows if w.source_revision == source_revision]
    # Cap each branch separately so frequent idle windows cannot crowd out a
    # branch the battery seldom uses.
    rows = [w for branch in ("grid_charge", "surplus_charge", "discharge", "idle")
            for w in [w for w in current if w.branch == branch][-MAX_FIT_WINDOWS:]]
    fits = {key: fit_branch(rows, key) for key in ("grid_charge", "surplus_charge", "discharge")}
    curves = {}
    for key, fit in fits.items():
        ratio = measured_ratio(fit)
        if fit["state"] == "measured":
            curves[key] = Curve(**fit["curve"])
            fit["model_source"] = "measured"
        elif key != "surplus_charge" and ratio is not None:
            curves[key] = Curve(ratio, 0)
            fit["model_source"] = "measured_energy_ratio"
        else:
            curves[key] = Curve(discharge_efficiency if key == "discharge" else charge_efficiency, 0)
            fit["model_source"] = "configured"
    idle = [w.raw_loss_wh/w.hours for w in rows if w.branch == "idle" and w.stable]
    idle_w = median(idle) if len(idle) >= 6 else 0.0
    if not 0 <= idle_w <= 10000:
        raise ValueError("inconsistent idle-loss observations")
    fits["idle"]={"windows":len(idle),"model_source":"measured" if len(idle)>=6 else "unmeasured_zero", "overhead_w":idle_w}
    identity = {"accounting": "installation-overhead-floor-v1", "source": source_revision,
                "curves": {k:asdict(v) for k,v in curves.items()}, "idle_loss_w": idle_w}
    revision = "sha256:"+sha256(json.dumps(identity,sort_keys=True).encode()).hexdigest()
    return Conversion(revision, curves['grid_charge'], curves['surplus_charge'], curves['discharge'], idle_w), fits


def planning_physics(conversion, storage):
    """The complete installation law and separate terminal/stored ratios.

    Conversion curves already include their measured installation overhead.
    Multiplying their observed energy ratios into storage efficiencies would
    lose their power dependence and count conversion loss a second time.
    An unmeasured storage boundary remains the existing unit-ratio model;
    diagnostics retain that evidence label separately from the physical record.
    """
    def storage_side(direction):
        row = storage.get(direction, {})
        return row["ratio"] if row.get("state") == "measured" else 1.0
    return {"conversion": conversion.wire(),
            "charge_efficiency": storage_side("charge"),
            "discharge_efficiency": storage_side("discharge")}


def windows_from_statistics(series, *, source_revision, unit_scale=1000, end_ms):
    """Fit evidence from complete aligned HA five-minute statistics, not live state.

    Min/max reject changing direction or source mixes inside an average. Historical
    aggregates cannot provide current command freshness or physical confirmations.
    Grid charging and discharging keep unsteady windows, marked unstable: their
    energy is still exact, though they cannot place a point on a power curve.
    """
    if set(series) != {"battery", "house", "pv", "grid"}:
        raise ValueError("four explicit source mappings are required")
    if not isfinite(unit_scale) or unit_scale<=0:
        raise ValueError("positive unit scale required")
    maps = {key: {r['start']:r for r in rows} for key,rows in series.items()}
    result = []
    for start in sorted(set.intersection(*(set(v) for v in maps.values()))):
        if type(start) is not int or start+300000 > end_ms:
            continue
        try:
            b,h,p,g = [{k:float(maps[key][start][k])*unit_scale for k in ('mean','min','max')} for key in ('battery','house','pv','grid')]
            if any(not isfinite(v) for r in (b,h,p,g) for v in r.values()):
                continue
            if any(not r['min']<=r['mean']<=r['max'] for r in (b,h,p,g)) or min(h['min'],p['min'])<0:
                continue
            stable = all(r['max']-r['min'] <= 250 for r in (b,h,p,g))
            loss = p['mean']+g['mean']-b['mean']-h['mean']
            if p['max'] <= 20 and b['min'] >= 100:
                branch,x,y = 'grid_charge',g['mean']-h['mean'],b['mean']
            elif p['max'] <= 20 and b['max'] <= -100:
                branch,x,y = 'discharge',-b['mean'],h['mean']-g['mean']
            elif max(abs(g['min']),abs(g['max'])) <= 20 and b['min'] >= 100:
                branch,x,y = 'surplus_charge',p['mean']-h['mean'],b['mean']
            elif p['max'] <= 20 and max(abs(b['min']),abs(b['max'])) <= 20:
                branch,x,y = 'idle',max(0,g['mean']-h['mean']),0
            else:
                continue
            if x < 0 or y < 0 or not stable and branch not in ('grid_charge', 'discharge'):
                continue
            result.append(LossWindow(start,start+300000,branch,x/12,y/12,source_revision,loss/12,stable))
        except (KeyError, TypeError, ValueError):
            continue
    return tuple(result)
