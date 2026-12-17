"""Planner-owned battery reference and receipt-ordered execution accounting.

No services, prices, horizon search or inferred meter delivery live here. The
account is an immutable evidence journal; balances and objective outcomes are
read models. All energies are integer mWh, all times UTC milliseconds.
"""
from __future__ import annotations

from hashlib import sha256
import json
from functools import cached_property
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass, replace
from fractions import Fraction
from math import ceil, isfinite
from sys import intern
from typing import Optional

from .battery_conversion import MIN_FIT_INPUT_WH, MIN_FIT_WINDOWS, Conversion
from .battery_mode import SUPPLY_MODES, supply_request_ac_w
from .battery_supply import ExecutionDemand, proportional_supply

SCHEMA = "battery-plan-execution-v1"
SCHEMA_V2 = "battery-plan-execution-v2"
SCHEMA_V3 = "battery-plan-execution-v3"


def _integer(value, *, minimum=None):
    if type(value) is not int or abs(value) > 2**53 - 1 or (minimum is not None and value < minimum):
        raise ValueError("expected an exact integer on the declared accounting basis")
    return value


def _text(value):
    if type(value) is not str or not value:
        raise ValueError("explicit identity or reason required")
    return value


def _fields(value, names):
    if type(value) is not dict or set(value) != set(names.split()):
        raise ValueError("unknown or missing execution contract fields")
    return value


def _round(value: Fraction) -> int:
    """Nearest mWh, ties toward +infinity, matching the producer's Math.round."""
    return (value + Fraction(1, 2)).__floor__()


@dataclass(frozen=True)
class Bounds:
    low: int
    high: Optional[int]

    def __post_init__(self):
        _integer(self.low)
        if self.high is not None and _integer(self.high) < self.low:
            raise ValueError("reversed energy bounds")

    @property
    def exact(self):
        return self.high == self.low

    def plus(self, other):
        return Bounds(self.low + other.low, None if self.high is None or other.high is None else self.high + other.high)


@dataclass(frozen=True, slots=True)
class ReferenceInterval:
    start_ms: int
    end_ms: int
    stored_start_mwh: int
    stored_end_mwh: int
    operation: str
    target_kind: str
    grid_charge_allowed: bool
    export_allowed: bool
    charge_ac_limit_w: int
    discharge_ac_limit_w: int
    # How supply responds to live demand (contract v2; a v1 row is
    # follow_demand or a fixed figure equal to its ceiling). `none` off supply.
    supply_mode: str
    discharge_ac_w: Optional[int]
    import_target_w: Optional[int]
    profile_id: Optional[str]
    charge_ac_mwh: int
    discharge_ac_mwh: int
    pv_mwh: int
    load_mwh: int
    import_mwh: int
    export_mwh: int
    curtailed_mwh: int
    unserved_mwh: int
    rounding_mwh: int
    # V3 names installation demand separately from household consumption.
    installation_mwh: int = 0

    def __post_init__(self):
        for name in ('operation', 'target_kind'):
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, intern(value))
        for key, value in asdict(self).items():
            if value is None and key in ("discharge_ac_w", "import_target_w"):
                continue
            if key.endswith("_ms") or key.endswith("_mwh") or key.endswith("_w"):
                _integer(value, minimum=None if key == "rounding_mwh" else 0)
        if self.end_ms <= self.start_ms:
            raise ValueError("reference interval must have positive duration")
        if self.operation not in ("hold", "idle", "grid_charge", "solar_charge", "supply_house", "export"):
            raise ValueError("unsupported nominal battery role")
        if self.target_kind not in ("stored_energy", "demand_following", "permission"):
            raise ValueError("target, forecast and permission must be distinguished")
        if any(type(v) is not bool for v in (self.grid_charge_allowed, self.export_allowed)):
            raise ValueError("explicit source/export permissions required")
        if self.supply_mode not in SUPPLY_MODES or (self.supply_mode != "none") != (self.operation == "supply_house"):
            raise ValueError("household supply needs exactly one stated response")
        if (self.supply_mode == "fixed") != (self.discharge_ac_w is not None):
            raise ValueError("only a fixed response states a discharge figure")
        if self.supply_mode in ("none", "follow_demand") and self.import_target_w is not None:
            raise ValueError("only a capped response defends an import target")
        if self.supply_mode == "import_target" and self.import_target_w is None:
            raise ValueError("an import-target response needs its target")
        if self.discharge_ac_w is not None and self.discharge_ac_w > self.discharge_ac_limit_w:
            raise ValueError("fixed discharge exceeds its stated ceiling")
        if self.profile_id is not None:
            _text(self.profile_id)
        if self.operation == "grid_charge" and not self.grid_charge_allowed:
            raise ValueError("nominal operation lacks grid permission")
        if self.operation == "export" and not self.export_allowed:
            raise ValueError("nominal operation lacks export permission")
        if self.charge_ac_mwh and self.discharge_ac_mwh:
            raise ValueError("nominal charge and discharge cannot coincide")
        if self.import_mwh and self.export_mwh:
            raise ValueError("nominal import and export cannot coincide")
        # Nine independently rounded gross terms have at most 4 mWh residual.
        residual = (self.pv_mwh + self.import_mwh + self.discharge_ac_mwh
                    - self.load_mwh + self.unserved_mwh - self.charge_ac_mwh
                    - self.export_mwh - self.curtailed_mwh - self.installation_mwh)
        if residual != self.rounding_mwh or abs(residual) > 4:
            raise ValueError("nominal electrical account does not conserve energy")
        if self.unserved_mwh > self.load_mwh:
            raise ValueError("unserved energy exceeds total demand")
        # Hold and household supply use the automatic surplus-absorbing mode.
        # Only Idle closes that charge permission; forecast solar charging is
        # compatible with Hold and Supply house, as it is on the equipment.
        if (self.operation == "idle" and (self.charge_ac_mwh or self.discharge_ac_mwh)
                or self.operation in ("hold", "grid_charge", "solar_charge") and self.discharge_ac_mwh
                or self.operation == "export" and self.charge_ac_mwh):
            raise ValueError("nominal role contradicts directional flows")

    def stored_at(self, at_ms):
        elapsed = min(self.end_ms, max(self.start_ms, at_ms)) - self.start_ms
        return self.stored_start_mwh + _round(Fraction(
            (self.stored_end_mwh - self.stored_start_mwh) * elapsed,
            self.end_ms - self.start_ms))


@dataclass(frozen=True)
class Objective:
    id: str
    kind: str
    start_ms: int
    deadline_ms: int
    target_mwh: int
    reason: str

    def __post_init__(self):
        _text(self.id); _text(self.reason)
        for value in (self.start_ms, self.deadline_ms, self.target_mwh):
            _integer(value, minimum=0)
        if self.kind not in ("stored_energy", "demand_following", "permission") or self.deadline_ms <= self.start_ms:
            raise ValueError("objective needs a typed target and original deadline")


@dataclass(frozen=True)
class Recovery:
    objective_id: str
    start_ms: int
    end_ms: int
    max_correction_mwh: int
    extra_charge_dc_w: int
    order: int
    resource_id: str
    rule: str
    reason: str

    def __post_init__(self):
        for value in (self.objective_id, self.resource_id, self.reason):
            _text(value)
        for value in (self.start_ms, self.end_ms, self.max_correction_mwh, self.extra_charge_dc_w, self.order):
            _integer(value, minimum=0)
        if self.end_ms <= self.start_ms or self.rule != "nominal_first_then_earliest":
            raise ValueError("recovery needs explicit timing and shared allocation")


@dataclass(frozen=True)
class Disposition:
    objective_id: str
    outcome: str
    replacement_id: Optional[str]
    reason: str

    def __post_init__(self):
        _text(self.objective_id); _text(self.reason)
        if self.outcome not in ("retained", "incorporated", "retired"):
            raise ValueError("planner cannot manufacture measured fulfilment")
        if (self.outcome == "incorporated") != (self.replacement_id is not None):
            raise ValueError("incorporation needs exactly one replacement objective")
        if self.replacement_id is not None:
            _text(self.replacement_id)


@dataclass(frozen=True)
class StorageRatios:
    """Terminal DC to stored energy and stored energy to terminal DC."""
    charge_efficiency: float
    discharge_efficiency: float

    def __post_init__(self):
        if any(type(v) not in (int, float) or not isfinite(v) or not 0 < v <= 1
               for v in (self.charge_efficiency, self.discharge_efficiency)):
            raise ValueError("terminal/stored ratios must be positive shares")


@dataclass(frozen=True)
class ExecutionContract:
    id: str
    plan_id: str
    generation: int
    mode: str
    scope_revision: str
    model_revision: str
    energy_basis: str
    capacity_mwh: int
    minimum_mwh: int
    maximum_mwh: int
    export_reserve_mwh: int
    valid_until_ms: int
    source_receipt: int
    previous_contract_id: Optional[str]
    intervals: tuple[ReferenceInterval, ...]
    objectives: tuple[Objective, ...]
    recovery: tuple[Recovery, ...]
    dispositions: tuple[Disposition, ...]
    # The plan's demand partition (v2). A v1 contract left it to the plan's
    # separate supply scope and HA's planned-device inventory.
    demand: Optional[ExecutionDemand] = None
    wire_schema: str = ""
    storage: StorageRatios = StorageRatios(1.0, 1.0)

    def __post_init__(self):
        if self.wire_schema in ("", SCHEMA, SCHEMA_V2):
            object.__setattr__(self, "wire_schema", SCHEMA_V2 if self.demand is not None else SCHEMA)
        if self.wire_schema not in (SCHEMA, SCHEMA_V2, SCHEMA_V3):
            raise ValueError("unsupported execution contract")
        if self.wire_schema == SCHEMA_V3 and self.demand is None:
            raise ValueError("refined battery reference requires its demand partition")
        for value in (self.id, self.plan_id, self.scope_revision, self.model_revision):
            _text(value)
        profiles = {p.id for p in self.demand.profiles} if self.demand is not None else set()
        for row in self.intervals:
            supplies = row.operation in ("supply_house", "export")
            if self.demand is None and row.profile_id is not None:
                raise ValueError("a v1 reference cannot name demand profiles")
            if self.demand is not None and (supplies != (row.profile_id is not None)
                                            or supplies and row.profile_id not in profiles):
                raise ValueError("every supplying interval names one of the plan's demand profiles")
        if self.energy_basis != "stored_energy_mwh" or self.mode not in ("controlling", "control_verification"):
            raise ValueError("unsupported accounting basis or execution mode")
        for value in (self.generation, self.capacity_mwh, self.minimum_mwh, self.maximum_mwh, self.export_reserve_mwh, self.valid_until_ms, self.source_receipt):
            _integer(value, minimum=0)
        if not self.minimum_mwh < self.maximum_mwh <= self.capacity_mwh or not self.intervals:
            raise ValueError("battery reference requires capacity and intervals")
        if not self.minimum_mwh <= self.export_reserve_mwh <= self.capacity_mwh:
            raise ValueError("export reserve must lie inside physical storage limits")
        if self.previous_contract_id is not None:
            _text(self.previous_contract_id)
        if not self.intervals[0].start_ms < self.valid_until_ms <= self.intervals[-1].end_ms:
            raise ValueError("validity must lie inside the reference")
        for i, row in enumerate(self.intervals):
            if any(not 0 <= v <= self.capacity_mwh for v in (row.stored_start_mwh, row.stored_end_mwh)):
                raise ValueError("reference exceeds physical storage capacity")
            if i and (row.start_ms != self.intervals[i-1].end_ms or row.stored_start_mwh != self.intervals[i-1].stored_end_mwh):
                raise ValueError("reference intervals and state must be contiguous")
        ids = {o.id for o in self.objectives}
        if len(ids) != len(self.objectives) or len({d.objective_id for d in self.dispositions}) != len(self.dispositions):
            raise ValueError("objective and disposition identities must be unique")
        for objective in self.objectives:
            lower, upper = (self.minimum_mwh, self.maximum_mwh) if objective.kind == "stored_energy" else (0, self.capacity_mwh)
            if not lower <= objective.target_mwh <= upper:
                raise ValueError("objective exceeds physical storage capacity")
            if not self.intervals[0].start_ms <= objective.start_ms < objective.deadline_ms <= self.intervals[-1].end_ms:
                raise ValueError("objective timing is outside its reference")
        for d in self.dispositions:
            if d.replacement_id is not None and d.replacement_id not in ids:
                raise ValueError("incorporation names an absent objective")
        for r in self.recovery:
            objective = next((o for o in self.objectives if o.id == r.objective_id), None)
            if objective is None or objective.kind != "stored_energy" or not objective.start_ms <= r.start_ms < r.end_ms <= objective.deadline_ms:
                raise ValueError("recovery must respect its original objective deadline")
        # One battery cannot spend the same delegated headroom on two objectives.
        for i, r in enumerate(self.recovery):
            if any(max(r.start_ms, other.start_ms) < min(r.end_ms, other.end_ms) for other in self.recovery[:i]):
                raise ValueError("overlapping battery recovery allocations")

    def interval(self, at_ms):
        return next((r for r in self.intervals if r.start_ms <= at_ms < min(r.end_ms, self.valid_until_ms)), None)

    def supply_scope(self, row):
        """The interval's supply scope and the plan's listed loads; None for v1."""
        if self.demand is None or row is None or row.profile_id is None:
            return None
        return self.demand.scope(row.profile_id), self.demand.keys

    def stored_at(self, at_ms):
        if not self.intervals[0].start_ms <= at_ms <= self.intervals[-1].end_ms:
            raise ValueError("reference does not cover accounting instant")
        return next(r for r in self.intervals if at_ms <= r.end_ms).stored_at(at_ms)


_V1_FIELDS = "schema id plan_id generation mode scope_revision model_revision energy_basis capacity_mwh minimum_mwh maximum_mwh export_reserve_mwh valid_until_ms source_receipt previous_contract_id intervals objectives recovery dispositions"
_V1_INTERVAL = ("start_ms end_ms stored_start_mwh stored_end_mwh operation target_kind grid_charge_allowed export_allowed "
                "charge_ac_limit_w discharge_ac_limit_w follows_demand charge_ac_mwh discharge_ac_mwh pv_mwh load_mwh "
                "import_mwh export_mwh curtailed_mwh unserved_mwh rounding_mwh")
_ACCOUNT = "charge_ac_mwh discharge_ac_mwh pv_mwh load_mwh import_mwh export_mwh curtailed_mwh unserved_mwh rounding_mwh"
_V2_INTERVAL = "start_ms end_ms stored_start_mwh stored_end_mwh target_kind instruction " + _ACCOUNT
_V3_INTERVAL = _V2_INTERVAL + " installation_mwh"
_INSTRUCTIONS = {
    "idle": "kind", "hold": "kind charge_ac_limit_w", "solar_charge": "kind charge_ac_limit_w",
    "grid_charge": "kind charge_ac_w", "export": "kind profile_id discharge_ac_w",
    "supply": "kind profile_id charge_ac_limit_w discharge_ac_limit_w response",
}
_RESPONSES = {"follow_demand": "mode", "import_target": "mode import_target_w",
              "fixed": "mode discharge_ac_w import_target_w"}


def _v1_interval(value):
    row = dict(_fields(value, _V1_INTERVAL))
    follows = row.pop("follows_demand")
    if type(follows) is not bool:
        raise ValueError("explicit demand-following flag required")
    supplying = row["operation"] == "supply_house"
    mode = ("follow_demand" if follows else "fixed") if supplying else "none"
    return ReferenceInterval(**row, supply_mode=mode,
                             discharge_ac_w=row["discharge_ac_limit_w"] if mode == "fixed" else None,
                             import_target_w=None, profile_id=None)


def _stated_interval(value, schema):
    row = dict(_fields(value, _V3_INTERVAL if schema == SCHEMA_V3 else _V2_INTERVAL))
    instruction = row.pop("instruction")
    kind = instruction.get("kind") if type(instruction) is dict else None
    if kind not in _INSTRUCTIONS:
        raise ValueError("unsupported battery instruction")
    _fields(instruction, _INSTRUCTIONS[kind])
    role = {"idle": "idle", "hold": "hold", "solar_charge": "solar_charge", "grid_charge": "grid_charge",
            "supply": "supply_house", "export": "export"}[kind]
    charge = instruction.get("charge_ac_w", instruction.get("charge_ac_limit_w", 0))
    discharge = instruction.get("discharge_ac_w") if kind == "export" else instruction.get("discharge_ac_limit_w", 0)
    mode, fixed, target = "none", None, None
    if kind == "supply":
        response = instruction["response"]
        mode = response.get("mode") if type(response) is dict else None
        if mode not in _RESPONSES:
            raise ValueError("unsupported supply response")
        _fields(response, _RESPONSES[mode])
        fixed, target = response.get("discharge_ac_w"), response.get("import_target_w")
        if mode == "fixed" and fixed is None:
            raise ValueError("a fixed response needs its discharge figure")
    return ReferenceInterval(**row, operation=role, grid_charge_allowed=kind == "grid_charge",
                             export_allowed=kind == "export", charge_ac_limit_w=charge, discharge_ac_limit_w=discharge,
                             supply_mode=mode, discharge_ac_w=fixed, import_target_w=target,
                             profile_id=instruction.get("profile_id"))


def read_contract(value):
    schema = value.get("schema") if type(value) is dict else None
    if schema not in (SCHEMA, SCHEMA_V2, SCHEMA_V3):
        raise ValueError("unsupported execution contract; no legacy translation")
    raw = dict(_fields(value, _V1_FIELDS + (" demand" if schema != SCHEMA else "")
                       + (" storage" if schema == SCHEMA_V3 else "")))
    raw.pop("schema")
    raw["demand"] = ExecutionDemand.read(raw["demand"]) if schema != SCHEMA else None
    if schema == SCHEMA_V3:
        raw["storage"] = StorageRatios(**_fields(raw["storage"], "charge_efficiency discharge_efficiency"))
    for field, cls in (("intervals", None), ("objectives", Objective), ("recovery", Recovery), ("dispositions", Disposition)):
        if type(raw[field]) is not list:
            raise ValueError("execution records must be arrays")
        if cls is None:
            raw[field] = tuple(_v1_interval(v) if schema == SCHEMA else _stated_interval(v, schema) for v in raw[field])
        else:
            raw[field] = tuple(cls(**_fields(v, " ".join(cls.__dataclass_fields__))) for v in raw[field])
    return ExecutionContract(**raw, wire_schema=schema)


def upgrade_persisted_contracts(raw):
    """One-way, idempotent upgrade of persisted v1-shaped contract records.

    A stored v1 interval keeps exactly its meaning: `follows_demand` follows
    demand, any other household supply is a fixed figure equal to its ceiling.
    A stored contract predating the plan's demand partition has none.
    """
    if isinstance(raw, list):
        return [upgrade_persisted_contracts(v) for v in raw]
    if not isinstance(raw, dict):
        return raw
    value = {k: upgrade_persisted_contracts(v) for k, v in raw.items()}
    if value.get("type") == "ReferenceInterval" and "follows_demand" in value:
        follows = value.pop("follows_demand")
        mode = ("follow_demand" if follows else "fixed") if value.get("operation") == "supply_house" else "none"
        value.update(supply_mode=mode, discharge_ac_w=value["discharge_ac_limit_w"] if mode == "fixed" else None,
                     import_target_w=None, profile_id=None)
    if value.get("type") == "ExecutionContract" and "demand" not in value:
        value["demand"] = None
    # Historical records explicitly retain the electrical law they recorded.
    # New wire v3 parsing never supplies these missing required terms.
    if value.get("type") == "ReferenceInterval" and "installation_mwh" not in value:
        value["installation_mwh"] = 0
    if value.get("type") == "ExecutionContract" and "wire_schema" not in value:
        value["wire_schema"] = SCHEMA_V2 if value.get("demand") is not None else SCHEMA
    if value.get("type") == "ExecutionContract" and "storage" not in value:
        value["storage"] = {"type": "StorageRatios", "charge_efficiency": 1.0, "discharge_efficiency": 1.0}
    return value


def _instruction_wire(row):
    if row.operation == "supply_house":
        response = {"mode": row.supply_mode}
        if row.supply_mode == "fixed":
            response["discharge_ac_w"] = row.discharge_ac_w
        if row.supply_mode in ("fixed", "import_target"):
            response["import_target_w"] = row.import_target_w
        return {"kind": "supply", "profile_id": row.profile_id, "charge_ac_limit_w": row.charge_ac_limit_w,
                "discharge_ac_limit_w": row.discharge_ac_limit_w, "response": response}
    if row.operation == "export":
        return {"kind": "export", "profile_id": row.profile_id, "discharge_ac_w": row.discharge_ac_limit_w}
    if row.operation == "grid_charge":
        return {"kind": "grid_charge", "charge_ac_w": row.charge_ac_limit_w}
    if row.operation == "idle":
        return {"kind": "idle"}
    return {"kind": row.operation, "charge_ac_limit_w": row.charge_ac_limit_w}


def contract_wire(contract):
    """The wire form the planner would have sent for this contract."""
    value = {k: v for k, v in asdict(contract).items() if k not in ("demand", "wire_schema", "storage")}
    if contract.wire_schema == SCHEMA_V3:
        value['storage'] = asdict(contract.storage)
    for field in ("objectives", "recovery", "dispositions"):
        value[field] = list(value[field])
    timing = "start_ms end_ms stored_start_mwh stored_end_mwh target_kind".split() + _ACCOUNT.split()
    if contract.wire_schema == SCHEMA_V3:
        timing.append("installation_mwh")
    if contract.demand is None:
        def v1(row):
            if row.supply_mode == "fixed" and (row.import_target_w is not None or row.discharge_ac_w != row.discharge_ac_limit_w):
                raise ValueError("a v1 reference cannot state an import target or separate fixed figure")
            names = [n for n in _V1_INTERVAL.split() if n != "follows_demand"]
            return {**{n: getattr(row, n) for n in names}, "follows_demand": row.supply_mode == "follow_demand"}
        return {"schema": SCHEMA, **value, "intervals": [v1(row) for row in contract.intervals]}
    demand = {"loads": [asdict(load) for load in contract.demand.loads],
              "profiles": [{**asdict(p), "eligible_keys": list(p.eligible_keys)} for p in contract.demand.profiles]}
    intervals = [{**{n: getattr(row, n) for n in timing}, "instruction": _instruction_wire(row)} for row in contract.intervals]
    return {"schema": contract.wire_schema, **value, "intervals": intervals, "demand": demand}


@dataclass(frozen=True, slots=True)
class MeterReceipt:
    event_id: str
    stream: str
    direction: str
    boundary: str
    epoch: str
    source_at_ms: int
    total_mwh: int
    receipt: int
    physical_id: Optional[str] = None

    def __post_init__(self):
        if self.physical_id is not None:
            _text(self.physical_id)
        for value in (self.event_id, self.stream, self.epoch):
            _text(value)
        for value in (self.source_at_ms, self.total_mwh, self.receipt):
            _integer(value, minimum=0)
        if (self.boundary, self.direction) not in (("battery_dc", "charge"), ("battery_dc", "discharge"), ("grid_ac", "import"), ("grid_ac", "export")):
            raise ValueError("explicit supported meter boundary/direction required")
        # These labels repeat for every receipt. Intern only vocabulary, never
        # unique event identities; the audit values and wire format are unchanged.
        for name in ('stream', 'direction', 'boundary', 'epoch', 'physical_id'):
            value = getattr(self, name)
            if isinstance(value, str):
                object.__setattr__(self, name, intern(value))


class MeterIndex:
    """Receipt-corrected directional counters with indexed aggregate intervals."""
    def __init__(self, receipts):
        streams={}
        for row in receipts:
            streams.setdefault((row.direction,row.stream),{})[row.source_at_ms]=row
        self.streams={}
        self.by_stream={}
        for (direction,stream), latest in streams.items():
            rows=sorted(latest.values(),key=lambda r:r.source_at_ms)
            energy=[0];unknown=[0]
            for a,b in zip(rows,rows[1:]):
                valid=a.epoch==b.epoch and b.total_mwh>=a.total_mwh
                energy.append(energy[-1]+(b.total_mwh-a.total_mwh if valid else 0))
                unknown.append(unknown[-1]+int(not valid))
            indexed = (rows,[r.source_at_ms for r in rows],energy,unknown)
            self.streams.setdefault(direction,[]).append(indexed)
            self.by_stream[stream] = indexed

    def neighbours(self, stream, at_ms):
        """Latest correction at this source instant and its strict predecessor."""
        indexed = self.by_stream.get(stream)
        if indexed is None:
            return None, None
        rows, times, _, _ = indexed
        position = bisect_left(times, at_ms)
        return (rows[position] if position < len(rows) and times[position] == at_ms else None,
                rows[position - 1] if position else None)

    def appended(self, receipt):
        """Copy one stream's arrays; preserve older immutable account views.

        Normal arrivals extend prefix sums without re-sorting/recalculating the
        old prefix. A late insertion/correction recalculates the affected suffix.
        """
        old = self.by_stream.get(receipt.stream)
        if old is None:
            indexed = ([receipt], [receipt.source_at_ms], [0], [0])
        else:
            rows, times, energy, unknown = (list(values) for values in old)
            position = bisect_left(times, receipt.source_at_ms)
            if position < len(times) and times[position] == receipt.source_at_ms:
                rows[position] = receipt
            else:
                rows.insert(position, receipt)
                times.insert(position, receipt.source_at_ms)
                energy.insert(position, 0)
                unknown.insert(position, 0)
            for index in range(max(1, position), len(rows)):
                left, right = rows[index - 1:index + 1]
                valid = left.epoch == right.epoch and right.total_mwh >= left.total_mwh
                energy[index] = energy[index - 1] + (right.total_mwh - left.total_mwh if valid else 0)
                unknown[index] = unknown[index - 1] + int(not valid)
            indexed = (rows, times, energy, unknown)
        result = object.__new__(MeterIndex)
        result.by_stream = {**self.by_stream, receipt.stream: indexed}
        result.streams = dict(self.streams)
        result.streams[receipt.direction] = [item for item in self.streams.get(receipt.direction, ()) if item is not old] + [indexed]
        return result

    def measure(self,direction,start,end):
        if end<start:raise ValueError("reversed accounting interval")
        if end==start:return Bounds(0,0)
        if direction not in self.streams:return Bounds(0,None)
        result=Bounds(0,0)
        for rows,times,energy,unknown in self.streams[direction]:
            low=high=0
            uncertain=start<times[0] or end>times[-1]
            first=bisect_left(times,start);last=bisect_right(times,end)-1
            if first<=last:
                low=energy[last]-energy[first]
                high=low
                uncertain=uncertain or unknown[last]!=unknown[first]
            # Only the two boundary intervals lack an exact allocation.
            edges={bisect_right(times,start)-1,bisect_left(times,end)-1}
            for i in edges:
                if i<0 or i+1>=len(rows):continue
                a,b=rows[i:i+2]
                left,right=max(start,a.source_at_ms),min(end,b.source_at_ms)
                if left>=right or (left==a.source_at_ms and right==b.source_at_ms):continue
                if a.epoch!=b.epoch or b.total_mwh<a.total_mwh:uncertain=True
                else:high+=b.total_mwh-a.total_mwh
            result=result.plus(Bounds(low,None if uncertain else high))
        return result


def measured(receipts,direction,start_ms,end_ms):
    """Never prorate a measured counter interval or order admission by source time."""
    index=receipts if isinstance(receipts,MeterIndex) else MeterIndex(receipts)
    return index.measure(direction,start_ms,end_ms)


@dataclass(frozen=True)
class Admission:
    contract: ExecutionContract
    at_ms: int
    reference_adjustment_mwh: int
    receipt: int

    def __post_init__(self):
        for value in (self.at_ms, self.receipt):
            _integer(value, minimum=0)
        _integer(self.reference_adjustment_mwh)
        if self.contract.interval(self.at_ms) is None:
            raise ValueError("admission lies outside contract validity")


@dataclass(frozen=True, slots=True)
class StateObservation:
    at_ms: int
    stored_mwh: int
    source: str
    measured: bool = True

    def __post_init__(self):
        _integer(self.at_ms, minimum=0); _integer(self.stored_mwh, minimum=0); _text(self.source)
        object.__setattr__(self, 'source', intern(self.source))


@dataclass(frozen=True)
class RequestAnchor:
    generation: int
    source_receipt: int

    def __post_init__(self):
        _integer(self.generation, minimum=1); _integer(self.source_receipt, minimum=0)


@dataclass(frozen=True)
class StateReconciliation:
    at_ms: int
    old_capacity_mwh: int
    new_capacity_mwh: int
    observation: StateObservation
    prior_flow_debt_low_mwh: Optional[int]
    prior_flow_debt_high_mwh: Optional[int]
    reason: str

    def __post_init__(self):
        _integer(self.at_ms, minimum=0)
        _integer(self.old_capacity_mwh, minimum=1)
        _integer(self.new_capacity_mwh, minimum=1)
        if self.observation.at_ms != self.at_ms or not self.reason:
            raise ValueError("state reconciliation needs a common-instant observation and reason")
        for value in (self.prior_flow_debt_low_mwh, self.prior_flow_debt_high_mwh):
            if value is not None: _integer(value)
        if (self.prior_flow_debt_low_mwh is not None and self.prior_flow_debt_high_mwh is not None
                and self.prior_flow_debt_low_mwh > self.prior_flow_debt_high_mwh):
            raise ValueError("inverted pre-reconciliation flow bounds")


class _Lookup:
    """An immutable sharded lookup shared by successive journal snapshots."""
    __slots__ = ('buckets',)

    def __init__(self, pairs):
        buckets = tuple({} for _ in range(256))
        for key, value in pairs:
            buckets[hash(key) % 256][key] = value
        self.buckets = buckets

    def get(self, key, default=None):
        return self.buckets[hash(key) % 256].get(key, default)

    def appended(self, key, value):
        index = hash(key) % 256
        buckets = list(self.buckets)
        buckets[index] = {**buckets[index], key: value}
        result = object.__new__(_Lookup)
        result.buckets = tuple(buckets)
        return result


@dataclass(frozen=True)
class Account:
    requested_generation: int = 0
    receipt: int = 0
    admissions: tuple[Admission, ...] = ()
    meters: tuple[MeterReceipt, ...] = ()
    opening: Optional[StateObservation] = None
    observations: tuple[StateObservation, ...] = ()
    requests: tuple[RequestAnchor, ...] = ()
    reconciliations: tuple[StateReconciliation, ...] = ()

    def __post_init__(self):
        _integer(self.requested_generation, minimum=0); _integer(self.receipt, minimum=0)
        records = (*self.meters, *self.admissions)
        if len({r.receipt for r in records}) != len(records) or any(r.receipt > self.receipt for r in records):
            raise ValueError("journal receipts must be unique and within the accepted prefix")
        if any(b.receipt <= a.receipt for a, b in zip(self.meters, self.meters[1:])):
            raise ValueError("meter journal must preserve local receipt order")
        if self.admissions and (self.opening is None or self.opening.at_ms != self.admissions[0].at_ms):
            raise ValueError("reference history must retain its opening physical anchor")
        for before, after in zip(self.admissions, self.admissions[1:]):
            if (after.receipt <= before.receipt or after.at_ms < before.at_ms
                    or after.contract.generation <= before.contract.generation
                    or after.contract.previous_contract_id != before.contract.id):
                raise ValueError("reference history has a broken local handover chain")
        if self.admissions and self.admissions[-1].contract.generation > self.requested_generation:
            raise ValueError("accepted response exceeds local request generation")
        if self.requests and (self.requests[-1].generation != self.requested_generation or
                any(r.source_receipt > self.receipt for r in self.requests)):
            raise ValueError("request snapshot differs from local receipt history")

    @cached_property
    def meter_index(self):
        return MeterIndex(self.meters)

    @cached_property
    def _storage_regimes(self):
        if '_evidence' in self.__dict__:
            rows = self._evidence.storage_regimes()
        else:
            rows = ((row.at_ms, row.contract.storage) for row in self.admissions)
        result = ()
        for at, ratios in rows:
            result = _append_storage_regime(result, at, ratios)
        return result

    @cached_property
    def _meter_events(self):
        return _Lookup((row.event_id, row) for row in self.meters)

    @cached_property
    def _observed_at(self):
        return _Lookup((row.at_ms, row) for row in self.observations)

    @cached_property
    def _measured_at(self):
        return _Lookup((row.at_ms, row) for row in self.observations if row.measured)

    @cached_property
    def _meter_bindings(self):
        return {row.stream: (row.boundary, row.direction, row.physical_id) for row in self.meters}

    @cached_property
    def _physical_meters(self):
        return frozenset((row.stream, row.boundary, row.direction, row.physical_id) for row in self.meters)

    def anchor(self, at_ms):
        row=_at_or_before(self.reconciliations,at_ms)
        return row.observation if row else self.opening

    @property
    def contract(self):
        return self.admissions[-1].contract if self.admissions else None

    @property
    def observed(self):
        return self.observations[-1] if self.observations else None


def _append_history(rows, record):
    """The online store appends a delta; the offline reference uses tuples."""
    return rows.append_record(record) if hasattr(rows,'append_record') else (*rows,record)


def _at_or_before(rows, at_ms):
    if hasattr(rows,'at_or_before'):return rows.at_or_before(at_ms)
    return next((row for row in reversed(rows) if row.at_ms<=at_ms),None)


def _append_storage_regime(regimes, at_ms, storage):
    if regimes and regimes[-1][1] == storage:
        return regimes
    if regimes and regimes[-1][0] == at_ms:
        return _append_storage_regime(regimes[:-1], at_ms, storage)
    return (*regimes, (at_ms, storage))


def _carry_storage_cache(before, after, changes):
    """Carry derived evidence, invalidating the affected counter suffix.

    A late counter correction can amend any later energy balance. Ordinary
    chronological receipts preserve closed calibration segments, while the
    active segment is always read against the current meter index.
    """
    if 'admissions' in changes:
        prior = before.__dict__.get('_storage_regimes')
        if prior is None:
            after.__dict__.pop('_storage_regimes', None)
        else:
            row = changes['admissions'][-1]
            after.__dict__['_storage_regimes'] = _append_storage_regime(prior, row.at_ms, row.contract.storage)
    if 'meters' in changes:
        cache = before.__dict__.get('_stored_segments')
        if cache is not None:
            row = changes['meters'][-1]
            _, previous = before.meter_index.neighbours(row.stream, row.source_at_ms)
            after.__dict__['_stored_segments'] = ({key: value for key, value in cache.items()
                if key[1] <= previous.source_at_ms} if previous is not None else {})


def _scaled_bounds(value, factor):
    return Bounds(_round(value.low * factor), None if value.high is None else _round(value.high * factor))


def _stored_delivery(account, start_ms, end_ms):
    """Measured terminal counters expressed on each admitted storage basis."""
    if end_ms < start_ms:
        raise ValueError('reversed accounting interval')
    charge, discharge = Bounds(0, 0), Bounds(0, 0)
    if end_ms == start_ms:
        return charge, discharge
    regimes = account._storage_regimes
    if not regimes or start_ms < regimes[0][0]:
        raise ValueError('stored delivery precedes its physical reference')
    cache = account.__dict__.setdefault('_stored_segments', {})
    first = bisect_right(regimes, start_ms, key=lambda row: row[0]) - 1
    for i in range(first, len(regimes)):
        at, storage = regimes[i]
        left = max(start_ms, at)
        right = min(end_ms, regimes[i + 1][0]) if i + 1 < len(regimes) else end_ms
        if right > left:
            key = (left, right, storage.charge_efficiency, storage.discharge_efficiency)
            closed = i + 1 < len(regimes) and right == regimes[i + 1][0]
            item = cache.get(key) if closed else None
            if item is None:
                item = (_scaled_bounds(measured(account.meter_index, 'charge', left, right),
                                       Fraction(str(storage.charge_efficiency))),
                        _scaled_bounds(measured(account.meter_index, 'discharge', left, right),
                                       1 / Fraction(str(storage.discharge_efficiency))))
                if closed:
                    cache[key] = item
            charge, discharge = charge.plus(item[0]), discharge.plus(item[1])
        if right >= end_ms:
            break
    return charge, discharge


def _evolve(account, **changes):
    """Internal validated transitions extend an already validated prefix.

    Public construction/replace and archive restore still validate the complete
    journal. The four transitions below validate their new evidence and handover
    before using this helper; no caller-selectable validation switch exists.
    Derived read models are shared only while their evidence is unchanged.
    """
    if '_evidence' in account.__dict__:
        return account._evidence.evolve(account,changes)
    for name in ('receipt', 'requested_generation'):
        if name in changes:
            _integer(changes[name], minimum=0)
    result = object.__new__(Account)
    result.__dict__.update(account.__dict__)
    result.__dict__.update(changes)
    _carry_storage_cache(account, result, changes)
    if 'meters' in changes:
        receipt = changes['meters'][-1]
        result.__dict__['meter_index'] = account.meter_index.appended(receipt)
        result.__dict__['_meter_events'] = account._meter_events.appended(receipt.event_id, receipt)
        result.__dict__['_meter_bindings'] = {**account._meter_bindings,
            receipt.stream: (receipt.boundary, receipt.direction, receipt.physical_id)}
        result.__dict__['_physical_meters'] = account._physical_meters | {
            (receipt.stream, receipt.boundary, receipt.direction, receipt.physical_id)}
        if '_summary' in account.__dict__:
            acknowledged, prior, count, earliest = account.__dict__['_summary']
            late = receipt.source_at_ms <= prior.get(receipt.stream, -1)
            result.__dict__['_summary'] = (acknowledged, prior, count + int(late),
                min(earliest, receipt.source_at_ms) if late and earliest is not None
                else receipt.source_at_ms if late else earliest)
    if 'observations' in changes:
        observation = changes['observations'][-1]
        result.__dict__['_observed_at'] = account._observed_at.appended(observation.at_ms, observation)
        if observation.measured:
            result.__dict__['_measured_at'] = account._measured_at.appended(observation.at_ms, observation)
    if 'admissions' in changes:
        result.__dict__.pop('_summary', None)
        result.__dict__.pop('_live_catalog', None)
    return result


def request_replan(account):
    """Reserve a local generation before sending; network results carry it back."""
    generation = account.requested_generation + 1
    return _evolve(account, requested_generation=generation,
                   requests=(RequestAnchor(generation, account.receipt),))


def observe_state(account, observation):
    # Source time never decides receipt order. Interval time remains provenance.
    if account.observed == observation:
        return account
    return _evolve(account, receipt=account.receipt + 1, observations=_append_history(account.observations, observation))


def record_meter(account, *, event_id, stream, direction, boundary, epoch, source_at_ms, total_mwh, physical_id=None):
    receipt = MeterReceipt(event_id, stream, direction, boundary, epoch, source_at_ms, total_mwh, account.receipt + 1, physical_id)
    existing = account._meter_events.get(event_id)
    if existing:
        if replace(existing, receipt=receipt.receipt) != receipt:
            raise ValueError("one meter event identity cannot describe conflicting evidence")
        return account
    previous = account._meter_bindings.get(stream)
    if previous and previous[:2] != (boundary, direction):
        raise ValueError("meter mapping changes need a distinct physical stream")
    if any(key != stream and (bound, flow, physical) == (boundary, direction, physical_id)
           for key, bound, flow, physical in account._physical_meters):
        raise ValueError("one declared physical boundary cannot be counted twice")
    return _evolve(account, receipt=receipt.receipt, meters=_append_history(account.meters, receipt))


def admit_plan(account, contract, at_ms, observation):
    """Atomic admission at a common instant, without rebasing physical actuals."""
    _integer(at_ms, minimum=0)
    old = account.contract
    if old and contract.id == old.id:
        if contract != old:
            raise ValueError("an accepted reference revision is immutable")
        return account
    if contract.generation != account.requested_generation or (old and contract.generation <= old.generation):
        raise ValueError("response belongs to a superseded local request generation")
    if contract.source_receipt > account.receipt:
        raise ValueError("planner acknowledges evidence that was never received")
    anchor = next((r for r in account.requests if r.generation == contract.generation), None)
    if anchor and contract.source_receipt != anchor.source_receipt:
        raise ValueError("planner acknowledgement differs from the request's actuals prefix")
    if old and contract.previous_contract_id != old.id:
        raise ValueError("replacement must identify the accepted reference")
    if account.admissions and at_ms < account.admissions[-1].at_ms:
        raise ValueError("activation must use the local acceptance clock")
    if not old and contract.previous_contract_id is not None:
        raise ValueError("initial contract names an unknown reference")
    if contract.interval(at_ms) is None:
        raise ValueError("contract does not authorise the activation instant")
    if observation.at_ms != at_ms:
        raise ValueError("activation requires an observation captured at acceptance")
    if not 0 <= observation.stored_mwh <= contract.capacity_mwh:
        raise ValueError("observed state is outside the declared battery capacity")
    reconciliations=account.reconciliations
    if old and old.capacity_mwh != contract.capacity_mwh:
        prior=balance(account,at_ms)
        reconciliations=_append_history(reconciliations,StateReconciliation(at_ms,old.capacity_mwh,contract.capacity_mwh,
            observation,prior.flow_debt_low_mwh,prior.flow_debt_high_mwh,
            "Configured capacity changed; observed SOC establishes a new stored-energy basis, not delivered charge"))
    previous = old.stored_at(min(at_ms, old.valid_until_ms)) if old else contract.stored_at(at_ms)
    amendment = contract.stored_at(at_ms) - previous
    # Omitted dispositions never erase an outcome; objective_history retains it.
    old_objectives = (account._evidence.objective_catalog() if '_evidence' in account.__dict__
                      else _objective_catalog(account, at_ms)[0])
    history_ids = old_objectives.keys()
    if any(d.objective_id not in history_ids for d in contract.dispositions):
        raise ValueError("disposition names an unknown prior objective")
    if old:
        for objective in contract.objectives:
            prior = old_objectives.get(objective.id)
            if prior and (prior.kind, prior.deadline_ms) != (objective.kind, objective.deadline_ms):
                raise ValueError("stable objective identity cannot move its original deadline")
            if prior and prior.target_mwh != objective.target_mwh and at_ms < prior.deadline_ms:
                if not any(d.objective_id == objective.id and d.outcome == "retained" for d in contract.dispositions):
                    raise ValueError("changed objective target needs an explicit retained amendment")
    number = account.receipt + 1
    return _evolve(account, receipt=number, opening=account.opening or observation, reconciliations=reconciliations,
                   observations=_append_history(account.observations, observation),
                   admissions=_append_history(account.admissions, Admission(contract, at_ms, amendment, number)))


@dataclass(frozen=True)
class Balance:
    reference_mwh: int
    charge: Bounds
    discharge: Bounds
    flow_debt_low_mwh: Optional[int]
    flow_debt_high_mwh: Optional[int]
    state_debt_mwh: Optional[int]
    state_residual_low_mwh: Optional[int]
    state_residual_high_mwh: Optional[int]


def balance(account, at_ms):
    if not account.admissions or account.opening is None:
        raise ValueError("account has no accepted reference and opening state")
    admission = _at_or_before(account.admissions,at_ms)
    if admission is None:
        raise ValueError("accounting instant precedes admission")
    contract = admission.contract
    reference = contract.stored_at(min(at_ms, contract.valid_until_ms))
    anchor=account.anchor(at_ms)
    charge = measured(account.meter_index, "charge", anchor.at_ms, at_ms)
    discharge = measured(account.meter_index, "discharge", anchor.at_ms, at_ms)
    origin = anchor.stored_mwh
    stored_charge, stored_discharge = _stored_delivery(account, anchor.at_ms, at_ms)
    lo = None if stored_charge.high is None else reference - origin - stored_charge.high + stored_discharge.low
    hi = None if stored_discharge.high is None else reference - origin - stored_charge.low + stored_discharge.high
    observation = account._observed_at.get(at_ms)
    state_debt = reference - observation.stored_mwh if observation else None
    return Balance(reference, charge, discharge, lo, hi, state_debt,
                   None if lo is None or state_debt is None else lo - state_debt,
                   None if hi is None or state_debt is None else hi - state_debt)


def _measured_observations(account):
    """The last measured state observation at each instant."""
    return account._measured_at


def _objective_outcome(account, objective, closed_at_ms, at_ms, observed):
    """One objective's outcome as of at_ms; shared by the audit and the live view."""
    result = {"outcome": "open", "shortfall_mwh": None, "fulfilment_basis": None}
    deadline = objective.deadline_ms
    if closed_at_ms is not None and closed_at_ms < deadline:
        result["outcome"] = "changed_before_deadline"
    elif objective.kind == "stored_energy" and deadline <= at_ms and account.opening.at_ms <= deadline:
        anchor=account.anchor(deadline)
        charged, discharged = _stored_delivery(account, anchor.at_ms, deadline)
        if charged.exact and discharged.exact:
            shortfall = max(0, objective.target_mwh - anchor.stored_mwh - charged.low + discharged.low)
            result.update(outcome="missed" if shortfall else "fulfilled", shortfall_mwh=shortfall,
                          fulfilment_basis="accounted_stored_energy", flow_shortfall_mwh=shortfall)
        else:
            result["outcome"] = "unresolved"
        observation = observed.get(deadline)
        if observation:
            shortfall = max(0, objective.target_mwh - observation.stored_mwh)
            result.update(outcome="missed" if shortfall else "fulfilled", shortfall_mwh=shortfall,
                          fulfilment_basis="observed_stored_energy")
    elif deadline <= at_ms:
        result["outcome"] = "forecast_complete" if objective.kind != "stored_energy" else "unresolved"
    return result


def effective_objective(previous, offered, admitted_at_ms):
    """Keep expired targets authoritative while retaining the offered contract.

    Generation and delivery can cross an objective's deadline. Its proposed
    amendment stays in the audit, but cannot revise the target already owed.
    This does not prevent accepting the reference's remaining instructions.
    """
    if (previous is not None and admitted_at_ms >= previous.deadline_ms
            and previous.target_mwh != offered.target_mwh):
        return previous
    return offered


def objective_history(account, at_ms):
    """Planner dispositions and measured outcomes remain distinct and replayable."""
    if '_evidence' in account.__dict__:
        return tuple(account._evidence.objective_history(account,at_ms))
    records, latest = {}, {}
    for admission in account.admissions:
        if admission.at_ms > at_ms:
            continue
        for objective in admission.contract.objectives:
            version = asdict(objective)
            row = records.get(objective.id)
            if row is None:
                row = records[objective.id] = {"objective": version, "origin_contract_id": admission.contract.id,
                                               "versions": [], "dispositions": []}
            row["versions"].append({"objective": version, "contract_id": admission.contract.id, "at_ms": admission.at_ms})
            effective = effective_objective(latest.get(objective.id), objective, admission.at_ms)
            row["objective"] = asdict(effective)
            latest[objective.id] = effective
        for disposition in admission.contract.dispositions:
            records[disposition.objective_id]["dispositions"].append({**asdict(disposition),
                "contract_id": admission.contract.id, "at_ms": admission.at_ms})
    observed = _measured_observations(account)
    for objective_id, row in records.items():
        closed = next((d for d in row["dispositions"] if d["outcome"] in ("incorporated", "retired")), None)
        row.update(_objective_outcome(account, latest[objective_id], closed["at_ms"] if closed else None, at_ms, observed))
        last = row["dispositions"][-1] if row["dispositions"] else None
        row["responsibility"] = last["outcome"] if last else "outstanding"
        # Historical measured success/miss is never replaced by 'incorporated'.
    return tuple(records.values())


def stored_target_outcomes(account, since_ms, at_ms):
    """Measured outcomes of stored-energy targets due in [since_ms, at_ms]."""
    if '_evidence' in account.__dict__:
        return account._evidence.stored_target_outcomes(account, since_ms, at_ms)
    latest, closed_at, _ = _objective_catalog(account, at_ms)
    observed = _measured_observations(account)
    return [(objective, _objective_outcome(account, objective, closed_at.get(objective.id), at_ms, observed))
            for objective in latest.values()
            if objective.kind == "stored_energy" and since_ms <= objective.deadline_ms <= at_ms]


def storage_ratios(account, since_ms, at_ms):
    """Measured stored energy per battery-terminal energy, by direction.

    Each span joins the measured state observations at or before consecutive
    quarter boundaries and meters exactly that span, so both readings share
    their endpoints. Only spans that move energy one way count. Charging is
    stored/terminal; discharging is terminal/stored. Energies are summed, so
    state-of-charge resolution averages out rather than biasing the ratio.
    """
    if '_evidence' in account.__dict__:
        with account._evidence.storage_ratio_snapshot():
            return _storage_ratios(account, since_ms, at_ms)
    return _storage_ratios(account, since_ms, at_ms)


def _storage_ratios(account, since_ms, at_ms):
    quarter = 900000
    boundaries = range(-(-since_ms // quarter) * quarter, at_ms + 1, quarter)
    rows = account.observations
    if hasattr(rows, 'at_or_before_boundaries'):
        observations = rows.at_or_before_boundaries(boundaries)
    else:
        ordered = sorted((r for r in rows if r.at_ms <= at_ms), key=lambda r: r.at_ms)
        times = [r.at_ms for r in ordered]
        observations = (ordered[i - 1] if (i := bisect_right(times, t)) else None for t in boundaries)
    totals = {"charge": [0, 0, 0], "discharge": [0, 0, 0]}
    previous = None
    for current in observations:
        if previous and current and previous.measured and current.measured and current.at_ms > previous.at_ms:
            charged = measured(account.meter_index, "charge", previous.at_ms, current.at_ms)
            discharged = measured(account.meter_index, "discharge", previous.at_ms, current.at_ms)
            stored = current.stored_mwh - previous.stored_mwh
            if charged.exact and discharged.exact:
                if charged.low > 0 and discharged.low == 0:
                    row = totals["charge"]; row[0] += charged.low; row[1] += stored; row[2] += 1
                elif discharged.low > 0 and charged.low == 0:
                    row = totals["discharge"]; row[0] += discharged.low; row[1] += -stored; row[2] += 1
        previous = current
    result = {}
    for direction, (terminal, stored, spans) in totals.items():
        evidence = {"spans": spans, "terminal_kwh": terminal / 1e6, "stored_kwh": stored / 1e6}
        ratio = (stored / terminal if direction == "charge" else terminal / stored) if terminal > 0 and stored > 0 else None
        if spans < MIN_FIT_WINDOWS or terminal < MIN_FIT_INPUT_WH * 1000 or ratio is None:
            result[direction] = {**evidence, "state": "insufficient_evidence"}
        elif not 0 < ratio <= 1:
            result[direction] = {**evidence, "state": "inconsistent", "ratio": ratio}
        else:
            result[direction] = {**evidence, "state": "measured", "ratio": ratio}
    return result


def _live_objectives(account, at_ms):
    """Live responsibilities by reference: each admitted objective is visited once, only live rows copied."""
    if '_evidence' in account.__dict__:
        return account._evidence.live_objectives(account,at_ms)
    latest, closed_at, responsibility = _objective_catalog(account, at_ms)
    observed = _measured_observations(account)
    rows = []
    for objective_id, objective in latest.items():
        owner = responsibility.get(objective_id, "outstanding")
        if owner not in ("outstanding", "retained"):
            continue
        outcome = _objective_outcome(account, objective, closed_at.get(objective_id), at_ms, observed)
        if outcome["outcome"] in ("fulfilled", "forecast_complete"):
            continue
        rows.append({"objective": asdict(objective), "responsibility": owner, "outcome": outcome["outcome"],
                     "shortfall_mwh": outcome["shortfall_mwh"], "fulfilment_basis": outcome["fulfilment_basis"]})
    return rows, len(latest)


def _objective_catalog(account, at_ms):
    current = not account.admissions or at_ms >= account.admissions[-1].at_ms
    if current and '_live_catalog' in account.__dict__:
        return account.__dict__['_live_catalog']
    latest, closed_at, responsibility = {}, {}, {}
    for admission in account.admissions:
        if admission.at_ms > at_ms:
            continue
        for objective in admission.contract.objectives:
            latest[objective.id] = effective_objective(latest.get(objective.id), objective, admission.at_ms)
        for disposition in admission.contract.dispositions:
            if disposition.objective_id not in latest:
                raise KeyError(disposition.objective_id)
            responsibility[disposition.objective_id] = disposition.outcome
            if disposition.outcome in ("incorporated", "retired"):
                closed_at.setdefault(disposition.objective_id, admission.at_ms)
    result = latest, closed_at, responsibility
    if current:
        account.__dict__['_live_catalog'] = result
    return result


def feedback(account, at_ms):
    return {"generation": account.requested_generation, "source_receipt": account.receipt,
            "previous_contract_id": account.contract.id if account.contract else None,
            "observed": asdict(account.observed) if account.observed else None,
            "state_reconciliations": [asdict(r) for r in account.reconciliations],
            "balance": asdict(balance(account, at_ms)) if account.contract else None,
            "objectives": list(objective_history(account, at_ms)) if account.contract else []}


def _receipt_summary(account):
    """Receipts since the accepted reference, including late evidence for earlier source times."""
    if '_evidence' in account.__dict__:
        return account._evidence.receipt_summary(account)
    acknowledged=account.contract.source_receipt if account.contract else 0
    if '_summary' not in account.__dict__:
        prior_times={}
        for row in account.meters:
            if row.receipt<=acknowledged:
                prior_times[row.stream]=max(prior_times.get(row.stream,0),row.source_at_ms)
        late=[r for r in account.meters if r.receipt>acknowledged and r.source_at_ms<=prior_times.get(r.stream,-1)]
        account.__dict__['_summary'] = (acknowledged, prior_times, len(late),
            min((r.source_at_ms for r in late),default=None))
    _, _, count, earliest = account.__dict__['_summary']
    return {'through_receipt':account.receipt,'previously_acknowledged_receipt':acknowledged,
        'late_evidence_count':count, 'earliest_amended_source_ms':earliest}


def planner_feedback(account,at_ms):
    """Bound planning input to live responsibilities; archive the complete audit."""
    if '_evidence' in account.__dict__:
        return account._evidence.planner_feedback(account,at_ms)
    value=feedback(account,at_ms)
    history=value['objectives']
    value['objectives']=[{key:row[key] for key in ('objective','responsibility','outcome','shortfall_mwh','fulfilment_basis')}
        for row in history if row['responsibility'] in ('outstanding','retained')
        and row['outcome'] not in ('fulfilled','forecast_complete')]
    value['state_reconciliations']=value['state_reconciliations'][-1:]
    value['settled_history']={'objective_count':len(history),
        'sha256':sha256(json.dumps(history,sort_keys=True,separators=(',',':')).encode()).hexdigest(),
        **_receipt_summary(account)}
    return value


def live_feedback(account,at_ms):
    """planner_feedback for display: the same live view without rebuilding or hashing settled history.

    The digest of every historical objective version belongs to replan requests.
    Here each admitted objective is read by reference, so the cost does not
    include copying every version of every accepted plan's objectives.
    """
    contract=account.contract
    rows,count=_live_objectives(account,at_ms) if contract else ([],0)
    return {"generation": account.requested_generation, "source_receipt": account.receipt,
            "previous_contract_id": contract.id if contract else None,
            "observed": asdict(account.observed) if account.observed else None,
            "state_reconciliations": [asdict(r) for r in account.reconciliations[-1:]],
            "balance": asdict(balance(account, at_ms)) if contract else None,
            "objectives": rows,
            "settled_history": {'objective_count': count, **_receipt_summary(account)}}


def capture_replan(account, at_ms):
    """Capture generation and its complete evidence payload in one transition.

    The host persists the returned account and sends this already captured
    payload as an effect. Later receipts cannot change the request's prefix.
    """
    updated = request_replan(account)
    return updated, planner_feedback(updated, at_ms)


@dataclass(frozen=True)
class LiveState:
    at_ms: int
    stored_mwh: int
    house_w: float
    pv_w: float
    eligible_load_w: float
    charge_max_dc_w: int
    discharge_max_dc_w: int
    import_limit_w: float
    export_limit_w: float
    pending_import_w: float = 0
    available: bool = True
    grid_charge_allowed: bool = True
    export_allowed: bool = False
    export_reserve_mwh: int = 0
    minimum_mwh: int = 0

    def __post_init__(self):
        for value in (self.at_ms, self.stored_mwh, self.charge_max_dc_w, self.discharge_max_dc_w, self.export_reserve_mwh, self.minimum_mwh):
            _integer(value, minimum=0)
        for value in (self.house_w, self.pv_w, self.eligible_load_w, self.import_limit_w,
                      self.export_limit_w, self.pending_import_w):
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                raise ValueError("live power/capability must be finite and nonnegative")
        if self.eligible_load_w > self.house_w:
            raise ValueError("eligible gross demand exceeds measured household demand")
        if any(type(v) is not bool for v in (self.available, self.grid_charge_allowed, self.export_allowed)):
            raise ValueError("live permissions must be explicit")


@dataclass(frozen=True)
class Assessment:
    operation: str
    charge_dc_w: int
    discharge_dc_w: int
    nominal_charge_dc_w: int
    recovery_dc_w: int
    reason: str
    recovery_state: str
    recovery_remaining_mwh: Optional[int]
    replan_reason: Optional[str]
    valid_until_ms: int


def _remaining_charge_capacity(contract, objective, live, conversion):
    """Upper bound on permitted delivery, not a promise of future sunlight.

    Automatic surplus absorption is permitted up to its power ceiling. Its
    forecast energy is neither a ceiling nor extra grid-recovery authority.
    Sized grid requests retain their nominal allocation and explicit recipes.
    """
    capacity = 0
    for row in contract.intervals:
        start = max(live.at_ms, row.start_ms)
        end = min(row.end_ms, objective.deadline_ms, contract.valid_until_ms)
        if end <= start:
            continue
        if row.operation in ('solar_charge', 'hold', 'supply_house'):
            watts = min(live.charge_max_dc_w, int(conversion.surplus_charge.output(row.charge_ac_limit_w)))
            capacity += round(watts * contract.storage.charge_efficiency * (end - start) / 3600)
        else:
            capacity += max(0, row.stored_at(end) - row.stored_at(start))
    return capacity


def assess_execution(account: Account, live: LiveState, conversion: Conversion, *, responsibilities=True) -> Assessment:
    """Follow the accepted role; delegate no price comparison to the executor.

    Physical send checks need the identical power binding and validity window.
    Historical objective responsibilities affect only the replan diagnostic;
    explicit decisions and presentation include them.
    """
    contract, now = account.contract, live.at_ms
    if contract is None or (row := contract.interval(now)) is None:
        return Assessment("idle", 0, 0, 0, 0, "no_current_plan", "unavailable", None, "plan_required", now)
    until = min(row.end_ms, contract.valid_until_ms)
    charge_efficiency = contract.storage.charge_efficiency
    discharge_efficiency = contract.storage.discharge_efficiency
    if not live.available:
        return Assessment("idle", 0, 0, 0, 0, "equipment_unavailable", "unavailable", None, "equipment_unavailable", until)
    if not 0 <= live.stored_mwh <= contract.capacity_mwh:
        return Assessment("idle", 0, 0, 0, 0, "storage_limit", "unavailable", None, "state_outside_capacity", until)
    nominal = extra = charge = discharge = 0
    operation, reason, recovery_state, replan, remaining = row.operation, "following_plan", "not_needed", None, None
    surplus = max(0.0, live.pv_w - live.house_w)
    if operation in ("grid_charge", "solar_charge"):
        objectives = [o for o in contract.objectives
                      if o.kind == "stored_energy" and o.start_ms <= now < o.deadline_ms]
        target = min([contract.maximum_mwh, *(o.target_mwh for o in objectives)])
        spare_ceiling = 0
        if operation == "grid_charge" and not (row.grid_charge_allowed and live.grid_charge_allowed):
            operation, reason, replan = "solar_charge", "grid_source_restricted", "source_permission_changed"
        if operation == "solar_charge":
            nominal = min(live.charge_max_dc_w, int(conversion.solar_capacity(live.pv_w, live.house_w)),
                          int(conversion.surplus_charge.output(row.charge_ac_limit_w)))
        else:
            # Nominal energy defines a constant AC request. It is converted with
            # the retained empirical model, rather than mistaking AC watts for
            # terminal watts or applying a nominal 95% to actual DC counters.
            interval_ms = row.end_ms - row.start_ms
            ac_w = row.charge_ac_mwh * 3600 / interval_ms
            nominal = min(live.charge_max_dc_w, int(conversion.charge_dc(ac_w, live.pv_w, live.house_w)))
            if ac_w > 0 and objectives and live.stored_mwh < target:
                budget = row.load_mwh * 3600 / interval_ms
                spare = max(0, budget - live.house_w - live.pending_import_w)
                spare_ceiling = int(conversion.charge_dc(ac_w + spare, live.pv_w, live.house_w))
        b = balance(account, now)
        # A state-only discrepancy never fabricates flow debt. Only a proven
        # common positive shortfall can consume discretionary recovery authority.
        state_debt = row.stored_at(now) - live.stored_mwh
        debt = max(0, min(state_debt, b.flow_debt_low_mwh)) if b.flow_debt_low_mwh is not None else None
        remaining = debt
        recipes = sorted((r for r in contract.recovery if r.start_ms <= now < r.end_ms), key=lambda r: r.order)
        if debt:
            recovery_state = "authorised" if recipes else "needs_replan"
            if recipes:
                recipe = recipes[0]
                target = next(o.target_mwh for o in contract.objectives if o.id == recipe.objective_id)
                charged = measured(account.meter_index, "charge", recipe.start_ms, now)
                planned = max(0, contract.stored_at(now) - contract.stored_at(recipe.start_ms))
                used = None if charged.high is None else max(0, round(charged.high * charge_efficiency) - planned)
                quantity = 0 if used is None else min(debt, max(0, recipe.max_correction_mwh - used), max(0, target - live.stored_mwh))
                extra = min(recipe.extra_charge_dc_w, max(0, live.charge_max_dc_w - nominal)) if quantity else 0
                if extra:
                    until = min(until, recipe.end_ms, now + ceil(quantity * 3600 / (extra * charge_efficiency)))
                recovery_state = "projected_feasible" if quantity else "waiting_for_measurements"
            elif operation == 'solar_charge':
                recovery_state = 'waiting_for_solar'
            else:
                replan = "shortfall_without_recovery_authority"
        elif debt is None and state_debt > 0:
            recovery_state = "waiting_for_measurements"
        # Respect the instantaneous physical import budget, including possible
        # effects of real commands to other devices. Forecast error is no gate.
        scheduled = min(live.charge_max_dc_w, nominal + extra)
        desired = min(live.charge_max_dc_w, max(scheduled, spare_ceiling))
        lo, hi = 0, desired
        while lo < hi:
            mid = (lo + hi + 1) // 2
            net = conversion.net_grid(mid, 0, live.pv_w, live.house_w) + live.pending_import_w
            # Native admission reserves the entire charging envelope against
            # gross demand, with no discretionary solar credit. Size the target
            # to that same budget instead of proposing a net-feasible command
            # that the runtime and final native checks can never admit.
            if operation == 'grid_charge':
                reserved = live.house_w + live.pending_import_w + conversion.grid_charge.input(mid)
                net = max(net, reserved)
            if net <= live.import_limit_w:
                lo = mid
            else:
                hi = mid - 1
        charge = lo
        opportunistic = max(0, charge - scheduled)
        for objective in objectives:
            permitted_remaining = _remaining_charge_capacity(contract, objective, live, conversion)
            delegated = sum(min(r.max_correction_mwh, int(r.extra_charge_dc_w * charge_efficiency * max(0, r.end_ms - max(now, r.start_ms)) / 3600))
                            for r in contract.recovery if r.objective_id == objective.id and r.end_ms > now)
            spare_now = int(opportunistic * charge_efficiency * (min(until, objective.deadline_ms) - now) / 3600)
            if objective.target_mwh - live.stored_mwh > permitted_remaining + delegated + spare_now:
                recovery_state, replan = "insufficient_capacity", "observed_state_cannot_meet_target"
        if live.stored_mwh >= contract.maximum_mwh:
            charge, reason = 0, "battery_full"
        elif live.stored_mwh >= target:
            charge, reason = 0, "stored_target_reached"
        elif charge < scheduled:
            reason = "import_headroom_reduced"
        elif opportunistic:
            reason = "using_spare_house_capacity"
        if charge:
            until=min(until,now+max(1,ceil((target-live.stored_mwh)*3600/(charge * charge_efficiency))))
        if extra:
            extra = min(extra, max(0, charge - nominal))
            recovery_state = "executing" if extra else "temporarily_limited"
        # Corrections cannot be advertised as feasible once their remaining
        # delegated capacity cannot cover the known debt before its deadline.
        if debt and recipes:
            recipe = recipes[0]
            capacity, known = 0, True
            for r in contract.recovery:
                if r.objective_id != recipe.objective_id or r.end_ms <= now:
                    continue
                used = 0
                if r.start_ms < now:
                    delivered = measured(account.meter_index, "charge", r.start_ms, now)
                    if delivered.high is None:
                        known = False
                        continue
                    used = max(0, round(delivered.high * charge_efficiency) - max(0, contract.stored_at(now) - contract.stored_at(r.start_ms)))
                capacity += min(max(0, r.max_correction_mwh - used),
                                int(r.extra_charge_dc_w * charge_efficiency * max(0, r.end_ms - max(now, r.start_ms)) / 3600))
            if known and capacity < debt:
                recovery_state, replan = "insufficient_capacity", "recovery_cannot_meet_deadline"
    elif operation in ("supply_house", "export"):
        scope = proportional_supply(live.house_w, live.pv_w, live.eligible_load_w).house_supply_bound_w
        if operation == "export" and not (row.export_allowed and live.export_allowed):
            operation, reason, replan = "hold", "export_restricted", "export_permission_changed"
        else:
            if operation == "supply_house":
                ac = min(row.discharge_ac_limit_w, supply_request_ac_w(row.supply_mode, eligible_bound_w=scope,
                    discharge_ac_w=row.discharge_ac_w, import_target_w=row.import_target_w,
                    house_w=live.house_w, pv_w=live.pv_w, pending_import_w=live.pending_import_w))
                if row.supply_mode == "fixed" and ac > row.discharge_ac_w:
                    reason = "import_limit_support"
            else:
                ac = min(scope, row.discharge_ac_limit_w)
            if operation == "export":
                # The native export ceiling includes house supply. PV export
                # already present consumes the physical export limit first.
                ac = min(row.discharge_ac_limit_w, scope + max(0, live.export_limit_w - surplus))
                if scope < max(0, live.house_w - live.pv_w) and ac > scope:
                    ac, reason, replan = scope, "supply_scope_restricted", "export_cannot_respect_supply_scope"
            discharge = min(live.discharge_max_dc_w, int(conversion.discharge.input(ac)))
            reserve = max(contract.minimum_mwh, live.minimum_mwh, contract.export_reserve_mwh, live.export_reserve_mwh) if operation == "export" else max(contract.minimum_mwh,live.minimum_mwh)
            if live.stored_mwh <= reserve:
                discharge, reason = 0, "battery_reserve"
                if live.minimum_mwh>contract.minimum_mwh:
                    replan="local_storage_reserve_changed"
            elif discharge:
                until = min(until, now + ceil((live.stored_mwh - reserve) * discharge_efficiency * 3600 / discharge))
    # Falling to zero power is a decision about stored energy, not a decision to
    # let surplus reach the grid: only the plan's own `idle` forgoes that.
    if not charge and not discharge and operation != "idle":
        operation = "hold"
    # Replan from the same live responsibilities sent to the planner. Completed
    # forecasts/fulfilled objectives remain in the audit, but cannot demand a
    # disposition that planner_feedback deliberately no longer asks for.
    outstanding, _ = _live_objectives(account, now) if responsibilities else ((), {})
    if any(r["outcome"] == "missed" and r["responsibility"] in ("outstanding", "retained") for r in outstanding):
        replan = replan or "objective_missed"
    active_ids = {o.id for o in contract.objectives}
    if any(r["objective"]["id"] not in active_ids and r["responsibility"] in ("outstanding", "retained") for r in outstanding):
        replan = replan or "handover_disposition_missing"
    return Assessment(operation, charge, discharge, nominal, extra, reason, recovery_state, remaining, replan, until)


def explain_execution(account: Account, live: LiveState, assessment: Assessment, *, mode, measured_battery_dc_w=None):
    """Content for the existing battery card, separate from its layout.

    Native requests never become statements of delivered power. The UI formats
    the explicit deadline in the home's timezone, using its existing date helper.
    """
    contract = account.contract
    row = contract.interval(live.at_ms) if contract else None
    plans = {"hold": "The plan is to keep energy in the battery for later.",
             "idle": "The plan is to keep the stored energy and send spare solar to the grid.",
             "grid_charge": "The plan is to charge the battery now for later use.",
             "solar_charge": "The plan is to store spare solar energy.",
             "supply_house": "The plan is to use the battery to help power your home.",
             "export": "The plan is to sell energy from the battery to the grid."}
    status = "Following the plan"
    if mode == "control_verification":
        status = "Testing the plan; battery settings are not being changed"
    elif assessment.replan_reason:
        status = "A revised plan is needed"
    elif assessment.reason == "battery_full":
        status = "The battery is full"
    elif assessment.reason == "stored_target_reached":
        status = "The planned charge level has been reached"
    elif assessment.reason == "import_headroom_reduced":
        status = "Charging is reduced to leave enough power for your home"
    elif assessment.reason == "using_spare_house_capacity":
        status = "Charging faster with unused house capacity"
    elif assessment.reason == "import_limit_support":
        status = "Supplying more than planned to keep the house within its import limit"
    now = f"Your home is using {live.house_w / 1000:.2f} kW. Solar is providing {live.pv_w / 1000:.2f} kW."
    if measured_battery_dc_w is None:
        now += " Waiting for a battery power reading."
    elif not isinstance(measured_battery_dc_w, (int, float)) or not isfinite(measured_battery_dc_w):
        raise ValueError("card needs a real finite battery measurement")
    elif measured_battery_dc_w > 0:
        now += f" The battery is charging at {measured_battery_dc_w / 1000:.2f} kW."
    elif measured_battery_dc_w < 0:
        now += f" The battery is supplying {-measured_battery_dc_w / 1000:.2f} kW."
    else:
        now += " The battery is neither charging nor supplying power."
    difference = "Waiting for an accepted plan to compare with."
    if row:
        delta = row.stored_at(live.at_ms) - live.stored_mwh
        difference = (f"The battery has {abs(delta) / 1e6:.2f} kWh {'less' if delta > 0 else 'more'} stored than the plan expected."
                      if delta else "The stored energy matches the plan.")
    next_action = "Continue with the current plan."
    deadline = None
    if assessment.replan_reason:
        next_action = "Ask the planner to account for the remaining energy need."
    elif assessment.recovery_state == "executing":
        next_action = ("In control mode, SHS would request extra charging to catch up."
                       if mode == "control_verification" else
                       "Extra charging is being requested to catch up. Energy readings will confirm the result.")
    elif assessment.recovery_state in ("authorised", "projected_feasible", "temporarily_limited"):
        next_action = "The plan allows extra charging to catch up when enough power is available."
    elif assessment.recovery_state == "waiting_for_measurements":
        next_action = "Waiting for energy readings to confirm how much charging is still needed."
    elif assessment.recovery_state == 'waiting_for_solar':
        next_action = "Continue storing available spare solar. Energy readings will confirm progress toward the target."
    elif assessment.reason in ("battery_full", "stored_target_reached"):
        next_action = "Keep this energy for the next planned use."
    if contract:
        objective = next((o for o in contract.objectives if o.kind == "stored_energy" and o.start_ms <= live.at_ms < o.deadline_ms), None)
        deadline = objective.deadline_ms if objective else None
    plan = plans[row.operation] if row else "Waiting for a current battery plan."
    if row and row.supply_mode == "import_target":
        plan = f"The plan is to cover demand above {row.import_target_w / 1000:.2f} kW of grid import from the battery."
    elif row and row.supply_mode == "fixed":
        plan = f"The plan is to supply {row.discharge_ac_w / 1000:.2f} kW from the battery"
        plan += (f", more if needed to keep grid import within {row.import_target_w / 1000:.2f} kW."
                 if row.import_target_w is not None else ".")
    return {"status": status, "plan": plan,
            "now": now, "difference": difference, "next": next_action, "deadline_ms": deadline}
