"""Production battery owner under the household coordinator.

The cloud supplies the energy plan. This owner supplies physical observations,
durable command execution and the exclusive local writer. No schedule fallback.
"""
from __future__ import annotations

from . import execution_replan as execution_evidence

import asyncio
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from math import floor, isfinite

from .command_journal import Command, NativeAction
from .command_transport import CommandNotSent
from .gateway_journal import AdmissionPending
from . import home_runtime as rt
from .home_host import HomeHost, HostPorts, DispatchRejected
from .battery_native_adapter import SigenAdapter
from .battery_conversion import CONVERSION_EVIDENCE_MS, Conversion, planning_physics, conversion_model, windows_from_statistics
from .battery_physical import ExecutionConditions, BatteryOperation, ContextIdentity, Permissions, BatteryPlant
from . import plan_execution as execution
from .runtime_json import Records, runtime_digest as digest
from .native_configuration import native_options
from .resource_profiling import ResourceProfiler
from .battery_live import native_surface, source_revision, planned_power_bindings
from .battery_supply import SupplyScope, observe_supply, required_power_keys
from .device_power import planned_switch_bindings
from .configuration_schema import METADATA_KEYS
from .configuration_values import resolve_battery_quantities
from .planning_warnings import planning_warning
from .operational_attention import execution_issue, pipeline_issue
from .energy_ledger import MeterSpec, CounterSample, create_ledger, mark_retained_actuals
from .device_controls import battery_measurement_errors, BatteryMeasurementConfigurationError
from .device_operations import OBSERVATION_GRACE_SECONDS
from .operating_modes import device_mode
from .presentation import battery_status_text

from .native_readings import stamp, power, BatteryObservationGap, BatteryPowerReadingError
CAPTURE_LIFETIME_MS=30000
# Entities, the mode select and controller status all read one refresh's account.
ACCOUNTING_REUSE_MS=1000
# Journal/lock waits share the local capture lifetime. Capture validity and
# authority are still checked after the lock, immediately before each write.
# Route admission is one of those waits: through the app it is a round trip to
# HA's durable journal, and its proposal is unusable once the observation expires.
RUNTIME_LIMITS=rt.Limits(CAPTURE_LIFETIME_MS,1000,30000,CAPTURE_LIFETIME_MS)
ADAPTER_REVISION='sigen-ess-dc-v2'
OWNER='shs-household-battery'
_LOGGER=logging.getLogger(__name__)

class NativeReadbackPending(Exception):
    """The provider has not published its configured controls during startup."""


# Only `idle` is inert: it neither spends stored energy nor absorbs surplus.
# `hold` also declines to spend, but stays in the automatic mode so real surplus
# is still absorbed rather than exported.
MODES={'idle':'Standby','grid_charge':'Command Charging (PV First)',
       'export':'Command Discharging (PV First)','supply_house':'Maximum Self Consumption',
       'solar_charge':'Maximum Self Consumption','self_consumption':'Maximum Self Consumption',
       'hold':'Maximum Self Consumption'}


def plan_scope(options):
    """The local setup a battery plan is captured for, without writer authority.

    Verification and Controlling change only who may write, never the plan, so a
    plan or reference captured under one mode stays valid under the other. The
    review timestamp and other metadata describe no equipment either.
    """
    return digest({k:v for k,v in options.items() if k!='device_modes' and k not in METADATA_KEYS})

def v1_supply_scope(plan, slot):
    """A v1 plan's separate scope, with its hot-water permission applied."""
    scope_wire = plan['battery_supply_scope']
    if plan.get('capabilities', {}).get('boiler'):
        allowed = slot['boiler_battery_allowed']
        if type(allowed) is not bool:
            raise ValueError('Hot-water battery permission is required')
        if not allowed:
            water_keys = {d['key'] for d in plan['device_models'] if d.get('category') == 'hot_water'}
            if scope_wire['kind'] != 'selected':
                raise ValueError('Hot water requires an explicit battery supply partition')
            scope_wire = {**scope_wire, 'planned_device_keys': [key for key in scope_wire['planned_device_keys'] if key not in water_keys]}
    return SupplyScope.read(scope_wire)


def plan_contract(plan):
    """Read this plan's battery reference without granting command authority."""
    if plan.get('schema_version', 0) >= 11:
        if plan['battery_execution'].get('schema') != execution.SCHEMA_V3:
            raise ValueError('Refined battery planning requires an execution v3 reference')
        battery=plan.get('battery')
        if not isinstance(battery,dict):
            raise ValueError('Refined battery physical model is missing')
        Conversion.read(battery.get('conversion'))
        if any(type(battery.get(key)) not in (int,float) or not 0 < battery[key] <= 1
               for key in ('charge_efficiency','discharge_efficiency')):
            raise ValueError('Refined battery terminal/stored ratios are missing')
    contract = execution.read_contract(plan['battery_execution'])
    if contract.plan_id != plan.get('plan_id'):
        raise ValueError('Battery execution belongs to another plan')
    if plan.get('schema_version', 0) >= 11 and contract.storage != execution.StorageRatios(
            battery['charge_efficiency'], battery['discharge_efficiency']):
        raise ValueError('Battery execution storage basis differs from its physical model')
    return contract


def exact_start(slot):
    return stamp(slot['start'])+900000-round(slot['duration_hours']*3600000)

def iso(ms):
    return datetime.fromtimestamp(ms/1000,timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')






class BatteryRuntime:
    """All commands use HomeHost and one durable writer fence.

    Construction receives the coordinator/controller and transactional execution storage.
    History/calibration reads are ports on the coordinator; tests use the same
    composition with an in-memory state table and real fake service boundary.
    """
    def __init__(self,coordinator,controller,store,now_ms, *, physical=None):
        self.coordinator,self.controller,self.store,self.now=coordinator,controller,store,now_ms
        self.physical = physical
        self.profiler=ResourceProfiler()
        self.host=None;self.adapter=None;self._grant=None;self._identity=None
        self._lock=asyncio.Lock();self._observe_lock=asyncio.Lock();self._model_lock=asyncio.Lock();self._closed=False;self._closing=False
        self._options=None;self._devices=[];self._model=None;self._fits={};self._model_sources=None
        self._model_at=0;self._surface=None;self._source_cut=None;self._seeded=False
        self._mode_revision=0;self._mode=None;self._capture_revision=0;self._last_capture=None
        self._verification_revision=-1
        self._installed_verification_revision=-1
        self._status={'state':'pending','reason':'Waiting for the battery plan'}
        self._last_error=None;self._external_pending={};self._frame_pending={};self._releasing=False
        self._native_capacity=None
        self._release_revision=0
        self._bootstrap=execution.Account();self._replan_task=None;self._replan_pending=False
        self._execution_observations=[]
        self._execution_condition=object()  # First real observation reconciles persisted household availability.
        self._execution_had_work=False
        self._execution_gap_check_ms=None
        self._observation_gap_since_ms=None
        self._planning_reason=None
        self._publish_runtime_pending=False
        self._bootstrap_rejection=None;self._bootstrap_captured=None
        self._fault_history=[]
        self._observation_error=None
        self._counter_errors={};self._replan_error=None
        self._live_accounting=None
        self._loaded=None;self._started=False;self._processing=None
        self.receipt_driven=False
        controller.battery_runtime=self

    async def open(self):
        if self._loaded is None and not self._started:
            await self.load()
        self.reconcile()
        await self.start()

    async def load(self):
        """Hydrate persisted state without observations, timers, grants or writes."""
        if self._started or self._loaded is not None:
            raise RuntimeError('Battery state already loaded or started')
        restored=await self.store.load()
        if restored is not None:
            value, session = restored
            self._processing=value.get('gateway_processing')
            self._verification_revision=value.get('verification_revision', -1)
            if type(self._verification_revision) is not int or self._verification_revision < -1:
                raise ValueError('invalid battery Verification revision')
            if value.get('schema') != 'battery-runtime-v4':
                raise ValueError('invalid battery runtime journal')
            from .home_runtime_checkpoint import decode_checkpoint
            if value['checkpoint'] is None:
                self._bootstrap=session.account
                self._bootstrap_rejection=session.plan_rejection
                self._bootstrap_captured=session.captured_feedback
                return
            checkpoint=value['checkpoint'].encode()
            state=replace(decode_checkpoint(checkpoint),execution=session)
            self._options,self._devices=value['options'],value['devices']
            self._model_sources,self._ratings=value['model_sources'],value['ratings']
            group=state.groups[0];authority=state.authority
            if authority is None:
                if group.owned or group.attempts:
                    raise ValueError('owned journal has no native authority')
                self._options=None;self._model_sources=None
                return
            self._mode_revision,self._mode=group.mode_revision,group.mode
            self._model=authority.plant.conversion
            self._scope=authority.supply_scope
            self._loaded=(state,checkpoint)

    def reconcile(self, verification_revision=-1):
        """Read the exact current native surface while remaining dormant."""
        if self._started:
            raise RuntimeError('Battery runtime already started')
        self._installed_verification_revision=max(self._installed_verification_revision, verification_revision)
        if self._loaded is None:
            return
        state,_ = self._loaded
        authority=state.authority
        if (self._installed_verification_revision>self._verification_revision
                or device_mode(self.controller.options(),'battery')=='control_verification'):
            self._seeded=True
            return
        reports={e:self.coordinator.ports.battery_report(e) for e in self._control_entities()}
        if any(not row or row.get('state') in ('unknown','unavailable') for row in reports.values()):
            raise NativeReadbackPending('Waiting for configured Sigen controls to become available')
        self._surface=native_surface(self._options,reports)
        if self._surface['revision']!=authority.catalog.control_surface_revision:
            raise ValueError('journalled Sigen control surface changed')
        self.adapter=SigenAdapter(authority.catalog,self._model)
        self._identity=rt.WriterIdentity(OWNER,authority.config_revision,self._surface['revision'])
        # A restart is no release. Only a handover already asked for is resumed.
        self._releasing=state.groups[0].release_pending;self._seeded=True

    async def start(self):
        if self._started:
            raise RuntimeError('Battery runtime can only start once')
        self._started=True
        if self._loaded is not None:
            state,checkpoint=self._loaded
            authority=state.authority
            await self._open_host(state,checkpoint)
            participants=tuple(p for p in authority.scope.participants if p.owner=='new_runtime') + tuple(
                rt.ScopeParticipant(key,mode,1,'external',(entity,)) for key,entity,mode in self._demand_sources())
            if participants!=authority.scope.participants:
                revision=digest({'previous_scope':authority.scope.revision,'participants':[asdict(p) for p in participants]})
                recovered=replace(authority,identity=replace(authority.identity,scope_revision=revision),
                                  scope=replace(authority.scope,revision=revision,participants=participants))
                await self.host.accept(rt.AuthorityInstalled(recovered,self.host.state.authority_revision+1))
            # Recover local ownership without waiting for a cloud plan. The old
            # configured sources remain available for this exact baseline release.
            try:
                if (self._installed_verification_revision>self._verification_revision
                        or device_mode(self.controller.options(),'battery')=='control_verification'):
                    await self._stop_for_verification(self._installed_verification_revision)
                elif self._releasing:
                    await self._release('Recovering previous battery commands')
            except Exception as error:
                self._status={'state':'fault','reason':f'Battery recovery pending: {error}'}
                self._record_fault('recovery',self._status['reason'])

    async def _open_host(self,state,checkpoint=None):
        ports=HostPorts(self._persist,self._dispatch,self._observe,self._confirm,self._transition,self._renew,self._report,self.now,self._persist_state,self._persist_received)
        # Apply current scheduling limits on restart without extending any
        # previously prepared or issued attempt's persisted effect window.
        self.host=HomeHost(replace(state,limits=RUNTIME_LIMITS),ports,self.profiler)
        await self.host.start(resume=checkpoint is not None)

    def identity(self):
        if self._closed or self._identity is None or (not self._releasing and self.controller.options()!=self._options):
            return None
        try:
            reports={e:self.coordinator.ports.battery_report(e) for e in self._control_entities()}
            if native_surface(self._options,reports)['revision']!=self._surface['revision']:
                return None
        except (ValueError,TypeError,KeyError):
            return None
        return self._identity

    def _charge_run(self):
        """The accepted charging run and what it asks for now, for live priority.

        Home Assistant shares the import budget across the car, this battery
        and eligible heaters from whole-run summaries. None leaves this
        battery's sizing to the measured budget alone.
        """
        summary = getattr(self.coordinator, 'run_summary', None)
        try:
            run = summary('battery', self.controller.options()) if summary is not None else None
            if not run:
                return None
            assessment = self.host.state.execution.assessment if self.host is not None else None
            want = None
            if assessment is not None and assessment.valid_until_ms > self.now() and self._model is not None:
                want = self._model.grid_charge.input(assessment.nominal_charge_dc_w + assessment.recovery_dc_w)
            return {'run': run, 'want_w': want}
        except Exception:  # Advisory input; charging never waits for it.
            _LOGGER.exception('Cannot describe the battery charging run for live priority')
            return None

    def ev_spare_capacity_available(self, start) -> bool | None:
        """Optional EV watts may not displace the accepted battery allocation.

        A settled request already reserves its actual envelope at the gateway.
        Target completion releases that allocation inside the charging slot;
        taper and an unapplied request do not. None means unknown optional
        eligibility: retain existing extra current, subject to live EV limits.
        """
        if (self.host is None or self._last_error is not None or self._observation_error or self.host._fault
                or not self.coordinator.battery_writer.is_current(self._grant, self.identity())):
            return None
        state, now = self.host.state, self.now()
        group, session = state.groups[0], state.execution
        assessment = session.assessment
        contract = session.account.contract
        row = contract.interval(now) if contract is not None else None
        if (not state.conditions or state.conditions.valid_until_ms <= now
                or not assessment or assessment.valid_until_ms <= now):
            return None
        if (group.mode != 'controlling' or group.status != 'adopted' or session.status != 'active' or row is None
                or not stamp(start) <= now < stamp(start) + 900000 or row.operation != 'grid_charge'):
            return False
        return (assessment.reason in ('stored_target_reached', 'battery_full')
                or assessment.charge_dc_w >= assessment.nominal_charge_dc_w + assessment.recovery_dc_w)

    def snapshot(self, *, include_evidence=False):
        """Current status; with evidence, the journals as immutable Records to encode later."""
        value={**self._status,'loss_model':self._model.wire() if self._model else None,'loss_evidence':self._fits,
            'storage_evidence':getattr(self,'_storage',None),
            'input_errors':dict(self._counter_errors),'planning_error':self._replan_error,
            'runtime_reason':getattr(self,'_runtime_reason',None),'measurements':getattr(self,'_measurements',None),
            'planning_warnings':getattr(self,'_measurements',{}).get('planning_warnings', []),
            'writer_current':self.coordinator.battery_writer.is_current(self._grant,self.identity()),
            'fault_history':[dict(row) for row in self._fault_history],
            'fault_history_scope':'Last 64 distinct faults since integration load'}
        if not self.host:
            accounting_at,accounting=self._accounting(self._bootstrap,include_evidence)
            value.update(mode=device_mode(self.controller.options(),'battery'), accounting_at_ms=accounting_at,
                accounting=accounting)
            if include_evidence:
                value.update(accounting_journal=Records(self._bootstrap),
                    captured_replan=json.loads(self._bootstrap_captured) if self._bootstrap_captured else None)
            return self._plan_status(value, self._bootstrap_rejection, self._bootstrap.contract)
        state=self.host.state;group=state.groups[0];session=state.execution
        accounting_at,accounting=self._accounting(session.account,include_evidence)
        value.update(command_state=group.status,mode=group.mode,holding=group.owned,execution_state=session.status,
            accounting_at_ms=accounting_at,
            pending_writes=sum(a.stage!="accepted" for a in group.attempts),native_target=dict(group.desired.target) if group.desired else None,
            accounting=accounting,
            assessment=asdict(session.assessment) if session.assessment else None,
            )
        if include_evidence:
            value.update(accounting_journal=Records(session.account), command_journal=Records(group),
                captured_replan=json.loads(session.captured_feedback) if session.captured_feedback else None,
                execution_traces=Records(session.traces),
                execution_trace_retention={'retained': len(session.traces), 'max_traces': rt.MAX_EXECUTION_TRACES,
                    'removed_together': rt.TRACE_TRIM,
                    'scope': 'Latest execution traces only; the accounting journal keeps the complete history.'},
                execution_input=asdict(session.live) if session.live else None,
                conversion_basis=state.authority.plant.conversion.wire() if state.authority else None)
        value['pending_commands']=[{'entity_id':a.step.key,'value':a.step.value,'stage':a.stage,
            'started_at':iso(a.prepared_at_ms),'confirmation_deadline':iso(a.confirmation_deadline_ms),
            'uncertain_until':iso(a.latest_effect_ms)} for a in group.attempts]
        if group.desired:
            target=dict(group.desired.target)
            value['requested_settings']={'mode':target[self._options['battery_mode_entity']],
                'charge_limit_w':target[self._options['battery_charge_limit_entity']],
                'discharge_limit_w':target[self._options['battery_discharge_limit_entity']]}
            if session.assessment:
                value['decision']={'kind':'battery','operation':session.assessment.operation,
                    'charge_limit_w':value['requested_settings']['charge_limit_w'],
                    'discharge_limit_w':value['requested_settings']['discharge_limit_w']}
        if state.conditions and session.assessment and state.conditions.valid_until_ms>self.now():
            value['explanation']=execution.explain_execution(session.account,rt.execution_live(state,self.now()),
                session.assessment,mode=group.mode,measured_battery_dc_w=getattr(self,'_measurements',{}).get('battery_dc_w'))
            if self._status['state']!='fault':
                value['reason']=value['explanation']['status']
        if self.host._fault:
            value.update(state='fault',reason='Battery control has stopped because its saved execution state could not be updated.',
                technical_error=str(self.host._fault),fix={'kind':'diagnostics'},retry_automatically=False,
                next_step='Download controller diagnostics and report this software error. Restart Home Assistant after installing the fix.')
        elif self._observation_error:
            since = self._observation_gap_since_ms
            pending = since is not None and self.now() - since < OBSERVATION_GRACE_SECONDS * 1000
            value.update(state='pending' if pending else 'fault', reason=self._observation_error)
        elif any(a.stage=='ambiguous' for a in group.attempts):
            reason=next((f['reason'] for f in reversed(self._fault_history) if 'send failed' in f['reason'] or 'Modbus' in f['reason']), 'The battery has not confirmed its settings; waiting for fresh readings')
            value.update(state='fault',reason=reason)
        elif isinstance(group.transition_work,rt.TransitionFailure) and group.transition_work.reason != rt.TRANSITION_INTERRUPTED:
            value.update(state='fault',reason=group.transition_work.reason)
        elif group.mode=='controlling' and session.status=='active' and self._last_error is None:
            if group.status=='adopted':
                value.update(state='controlling',runtime_reason=None)
            elif group.status=='physical_scope_blocked':
                value.update(state='pending',reason='Waiting for capacity to apply the planned battery settings')
            else:
                value.update(state='pending',reason='Applying the planned battery settings')
        if value['state']=='fault' and 'fix' not in value:
            value.update(fix={'kind':'diagnostics'},next_step='Check the reported source or command failure. Download diagnostics if it persists.',retry_automatically=True)
        return self._plan_status(value, session.plan_rejection, session.account.contract)

    def _accounting(self,account,include_evidence):
        """Full evidence on request; otherwise one shared live view per account and refresh.

        Accounts are immutable, so the same object means the same records. The
        shared view is read-only for its callers.
        """
        now=self.now()
        if include_evidence:
            with self.profiler.measure('accounting_view'):
                return now,execution.feedback(account,now)
        cached=self._live_accounting
        if cached is not None and cached[0] is account and 0<=now-cached[1]<ACCOUNTING_REUSE_MS:
            return cached[1],cached[2]
        with self.profiler.measure('accounting_view'):
            self._live_accounting=(account,now,execution.live_feedback(account,now))
        return now,self._live_accounting[2]

    def resource_counts(self):
        """Cheap gauges: never traverse or serialize the retained evidence."""
        session=self.host.state.execution if self.host else None
        account=session.account if session else self._bootstrap
        return {**{name:len(getattr(account,name)) for name in
                   ('meters','observations','admissions','requests','reconciliations')},
                'receipt':account.receipt, 'traces':len(session.traces) if session else 0,
                **self.store.resource_counts(),
                **(self.host.resource_counts() if self.host else {'queued_events':0,'active_effects':0})}

    def _plan_status(self, value, rejection, accepted):
        value.update(plan_status='rejected' if rejection else 'accepted' if accepted else 'awaiting_plan',
            accepted_plan_id=accepted.plan_id if accepted else None,
            accepted_reference_id=accepted.id if accepted else None,
            plan_rejection=asdict(rejection) if rejection else None)
        if rejection:
            # The accepted reference remains authoritative within its existing
            # permissions and lifetime. Rejection never authorises new actions.
            if accepted is None and value['state'] != 'fault':
                value.update(state='fault',reason='A new battery plan could not be accepted.',
                    fix={'kind':'diagnostics'},retry_automatically=True,
                    next_step='Waiting for a corrected plan. Download controller diagnostics if this persists.')
            value.setdefault('fix', {'kind':'diagnostics'})
            value.setdefault('next_step', 'Using the previously accepted plan. Download diagnostics if planning failures persist.')
            if value.get('explanation'):
                value['explanation']={**value['explanation'],
                    'plan':'Previously accepted plan: ' + value['explanation']['plan'],
                    'next':'Waiting for a corrected plan; the rejected update is not being used.'}
        value['display'] = battery_status_text(value)
        if attention := self._execution_attention(value, rejection):
            value['attention'] = attention
        return value

    def _execution_attention(self, value, rejection):
        attention = [
            pipeline_issue('inputs', detail, fix={'kind':'entity', 'entity_id':entity}, key='battery-input:'+entity)
            for entity, detail in self._counter_errors.items()
        ]
        if self._replan_error:
            attention.append(pipeline_issue('failure_report', self._replan_error, key='battery-planning'))
        mode, holding = value['mode'], value.get('holding')
        # Normal capacity adjustments and waits are visible in status. A
        # native guard refusal or exhausted command journal needs investigation.
        failed = (value['state'] == 'fault' or value.get('execution_blocked')
                  or value.get('command_state') in ('native_guard_blocked', 'attempt_limit', 'journal_fault'))
        if mode == 'controlling' or holding:
            if rejection:
                attention.append(execution_issue('battery', value, title='new plan could not be accepted',
                                                 detail=rejection.reason))
            elif failed:
                attention.append(execution_issue('battery', value))
        elif mode == 'control_verification' and (rejection or failed):
            attention.append(execution_issue('battery', value, title='control verification needs attention',
                                             detail=rejection.reason if rejection else None, verification=True))
        return attention

    async def _capture_loss_model(self, options, devices):
        """One model owner serves planning capture and controller refresh."""
        source=source_revision(options,devices)
        async with self._model_lock:
            if self._model is None or source!=self._model_sources or self.now()-self._model_at>=3600000:
                series=await self.coordinator.async_battery_loss_statistics(options)
                at=self.now()
                windows=windows_from_statistics(series,source_revision=source,unit_scale=1,end_ms=at)
                model,fits=conversion_model(windows,charge_efficiency=options['battery_charge_efficiency'],
                    discharge_efficiency=options['battery_discharge_efficiency'],source_revision=source)
                self._model,self._fits,self._model_sources,self._model_at=model,fits,source,at

    async def async_planning_physics(self, options):
        """Capture physical evidence without requiring a plan or actuator write."""
        devices=await self.coordinator.async_battery_planned_devices()
        await self._capture_loss_model(options,devices)
        return deepcopy(self.planning_physics())

    def planning_physics(self):
        """Full conversion model and terminal/stored ratios for every projection.

        Refreshed with the hourly loss model from the same evidence period.
        """
        if self._model is None:
            return None
        account=self.host.state.execution.account if self.host else None
        key=(self._model.revision,self._model_at,account is not None)
        if getattr(self,'_physics_key',None)!=key:
            self._storage=(execution.storage_ratios(account,self._model_at-CONVERSION_EVIDENCE_MS,self._model_at)
                           if account is not None else {})
            self._planning_physics=planning_physics(self._model,self._storage)
            self._physics_key=key
        return self._planning_physics

    def charge_target_outcomes(self,window_ms):
        """Measured charge targets due within the window: [(deadline_ms, shortfall_mwh)].

        Outcomes settle on quarter boundaries, so one evaluation serves each quarter.
        """
        session=self.host.state.execution if self.host else None
        if session is None:
            return []
        now=self.now();key=(now//900000,session.account.contract.id if session.account.contract else None)
        cached=getattr(self,'_target_outcomes',None)
        if cached is None or cached[0]!=key:
            rows=execution.stored_target_outcomes(session.account,now-window_ms,now)
            cached=self._target_outcomes=(key,sorted((objective.deadline_ms,outcome['shortfall_mwh'])
                for objective,outcome in rows if outcome['outcome'] in ('fulfilled','missed')))
        return cached[1]

    def plan_feedback(self):
        """Actual durable admission, independently of the coordinator's plan cache."""
        session=self.host.state.execution if self.host else None
        accepted=session.account.contract if session else self._bootstrap.contract
        rejection=session.plan_rejection if session else self._bootstrap_rejection
        return {'accepted': {'plan_id':accepted.plan_id,'contract_id':accepted.id,
                             'scope_revision':accepted.scope_revision,'generation':accepted.generation} if accepted else None,
                'rejection': {'contract_id':rejection.contract_id,'generation':rejection.generation,
                              'reason':rejection.reason[:1000]} if rejection and rejection.contract_id is not None and rejection.generation is not None else None}

    async def reject_plan_response(self, plan, reason):
        """Publish pre-cache identity/contract rejection through the same journal."""
        wire=plan.get('battery_execution')
        wire=wire if isinstance(wire,dict) else {}
        contract_id=wire.get('id') if isinstance(wire.get('id'),str) else None
        generation=wire.get('generation') if type(wire.get('generation')) is int else None
        rejection=rt.PlanRejection(self.now(),contract_id,generation,reason)
        try:
            async with self._lock:
                if self.host:
                    await self.host.accept(rt.ExecutionPlanRejected(rejection))
                else:
                    session=rt.record_plan_rejection(rt.ExecutionSession(account=self._bootstrap,
                        plan_rejection=self._bootstrap_rejection),rejection)
                    self._bootstrap_rejection=session.plan_rejection
                    await self._persist_bootstrap()
        except Exception as error:
            # A broken battery journal fences that writer, never the other devices.
            self._last_error=f'Battery plan rejection could not be recorded: {error}'
            self._record_fault('plan_rejection',self._last_error)
            self._status={'state':'fault','reason':self._holding(self._last_error),
                          'fix':{'kind':'diagnostics'}}
        self.coordinator.async_update_listeners()

    async def _persist_bootstrap(self):
        session=rt.ExecutionSession(account=self._bootstrap,
            captured_feedback=self._bootstrap_captured,plan_rejection=self._bootstrap_rejection)
        with self.profiler.measure('checkpoint_save'):
            await self.store.save({'schema':'battery-runtime-v4','checkpoint':None,
                'options':None,'devices':[],'model_sources':None,'ratings':None,
                'verification_revision':self._verification_revision,
                **({'gateway_processing':self._processing} if self._processing is not None else {})},session)

    def validate_plan_response(self,plan):
        """Validate battery handover independently of household admission."""
        wire=plan.get('battery_execution')
        if wire is None:
            if plan.get('battery') and device_mode(self.controller.options(),'battery') in ('controlling','control_verification'):
                raise ValueError('The planner did not provide battery execution instructions')
            return
        contract=plan_contract(plan)
        options=self.controller.options()
        account=self.host.state.execution.account if self.host else self._bootstrap
        if account.contract and contract.id==account.contract.id:
            if contract!=account.contract:raise ValueError('Accepted battery reference was changed')
            return
        anchor=next((r for r in account.requests if r.generation==contract.generation),None)
        if contract.generation!=account.requested_generation or anchor is None or anchor.source_receipt!=contract.source_receipt:
            raise ValueError('Battery plan belongs to a superseded request or different actuals prefix')
        if contract.previous_contract_id!=(account.contract.id if account.contract else None):
            raise ValueError('Battery plan does not acknowledge the accepted reference')
        # Check the actual battery handover without changing its journal or
        # commands. A failure belongs to this battery, not the household plan.
        now=self.now()
        ratings=resolve_battery_quantities(options,self.coordinator.ports.battery_report)
        if contract.capacity_mwh != round(ratings['battery_capacity_kwh'] * 1e6):
            raise ValueError('Battery plan differs from current battery capacity')
        soc=self.coordinator.ports.battery_report(options['battery_soc_entity'])
        stored=round(float(soc['state']) / 100 * ratings['battery_capacity_kwh'] * 1e6)
        execution.admit_plan(account,contract,now,execution.StateObservation(now,stored,'live_soc_at_validation',False))

    async def capture_feedback(self, stored_mwh, source, at_ms=None):
        async with self._lock:
            await self._retire_changed_configuration(self.controller.options())
            return await self._capture_feedback(stored_mwh, source, at_ms)

    async def _capture_feedback(self, stored_mwh, source, at_ms=None):
        """Persist the request generation and freeze its evidence before network I/O."""
        if self.host:
            state=await self.host.accept(rt.ReplanRequested(
                execution.StateObservation(at_ms if at_ms is not None else self.now(),stored_mwh,source),plan_scope(self.controller.options())))
            return json.loads(state.execution.captured_feedback)
        else:
            self._bootstrap=execution.observe_state(self._bootstrap,
                execution.StateObservation(at_ms if at_ms is not None else self.now(),stored_mwh,source))
            self._bootstrap=execution.request_replan(self._bootstrap)
            captured=execution.planner_feedback(self._bootstrap,self.now())
            captured.update(scope_revision=plan_scope(self.controller.options()),reason=getattr(self,'_runtime_reason',None),pending_effects=[])
            self._bootstrap_captured=json.dumps(captured)
            await self._persist_bootstrap()
            return captured

    def _control_entities(self):
        return tuple(self._options[k] for k in ('battery_mode_entity','battery_charge_limit_entity','battery_discharge_limit_entity'))

    async def _persist(self,data):
        raise RuntimeError('battery execution requires an atomic archived checkpoint')

    async def _persist_received(self,state,processing):
        await self._save_state(state,processing)
        self._processing=processing

    async def _persist_state(self,state):
        await self._save_state(state,self._processing)

    async def _save_state(self,state,processing):
        from .home_runtime_checkpoint import encode_checkpoint, _check_state
        with self.profiler.measure('checkpoint_encode'):
            _check_state(state)
            shell=replace(state,execution=rt.ExecutionSession())
            checkpoint=encode_checkpoint(shell).decode()
        with self.profiler.measure('checkpoint_save'):
            await self.store.save({'schema':'battery-runtime-v4','checkpoint':checkpoint,
                'options':self._options,'devices':self._devices,
                'model_sources':self._model_sources,'ratings':self._ratings,
                'verification_revision':self._verification_revision,
                **({'gateway_processing':processing} if processing is not None else {})},state.execution)

    def _report(self,group,reason):
        if reason not in ('meter_recorded','duplicate_meter_sample','stale_meter_sample'):
            self._runtime_reason=reason
            self._record_fault('runtime',reason)
            if self.host and self.host.state.execution.account.contract is not None:
                work = self.host.state.groups[0].transition_work
                if (reason == 'transition_timeout' or isinstance(work, rt.TransitionFailure)
                        and work.reason != rt.TRANSITION_INTERRUPTED):
                    self._queue_equipment_fault('battery_transition_failed')

    def _record_fault(self,source,reason):
        """Record a fault; True when it differs from the previous one."""
        now=iso(self.now())
        if self._fault_history and (self._fault_history[-1]['source'],self._fault_history[-1]['reason'])==(source,reason):
            self._fault_history[-1].update(last_at=now,count=self._fault_history[-1]['count']+1)
            return False
        self._fault_history.append({'at':now,'last_at':now,'count':1,'source':source,'reason':reason,
            'source_cut':iso(self._source_cut) if self._source_cut is not None else None})
        del self._fault_history[:-64]
        return True

    async def refresh(self):
        """Advance the battery owner; the coordinator publishes its status afterwards."""
        if self._closed or self._closing or self._lock.locked():
            return
        async with self._lock:
            try:
                with self.profiler.measure('refresh'):
                    await self._refresh()
                self._last_error=None
            except AdmissionPending as error:
                self._last_error=None
                self._status={'state':'pending','reason':str(error),'retry_automatically':True}
            except BatteryObservationGap as error:
                self._last_error=None
                self._status={'state':'pending','reason':str(error),'retry_automatically':True,
                              'fix':error.fix, 'next_step':error.next_step}
            except Exception as error:
                self._last_error=f'{type(error).__name__}: {error}'
                if self._record_fault('refresh',self._last_error):
                    # Once per distinct fault: the diagnostics keep only its message.
                    _LOGGER.warning('Battery refresh failed; retrying automatically: %s',self._last_error,exc_info=True)
                # A fault never releases: the battery keeps the last settings SHS sent.
                self._status={'state':'fault','reason':self._holding(self._last_error)}
                if isinstance(error, (BatteryMeasurementConfigurationError, BatteryPowerReadingError)):
                    self._status.update(reason=str(error), fix=error.fix, next_step=error.next_step, retry_automatically=True)

    async def _record_counters(self, options):
        if self.receipt_driven:
            return
        if self.host:
            # Actual energy is recorded even while plans are expired or the
            # planner is unreachable. Excluded source identities are respected.
            excluded=set(options.get('excluded_device_readings',[]))
            for stream in self.host.state.ledger.streams:
                if stream.spec.stream_id in excluded or '$battery' in excluded:
                    continue
                row=self.coordinator.ports.battery_report(stream.spec.stream_id)
                if row:
                    await self._meter(stream.spec.stream_id,row['state'],row['attributes'],
                        stamp(row['last_reported']),row.get('event_id'))

    def _released(self, options):
        """The explicit settings that hand the battery back, or None.

        The choices that remove the battery from its select (demotion,
        exclusion, a disabled battery) and a manual override configured for the
        purpose. An override that cannot be read holds instead of releasing.
        Verification relinquishes control at the current settings.

        These are the only releases. A restart, a lost app, a settings change,
        a missing or expired plan, stale readings and faults hold the last
        settings. Both halves have been broken before: read
        docs/control-continuity.md before changing either.
        """
        mode=device_mode(options,'battery')
        if mode=='control_verification':
            return None
        if mode!='controlling':
            return 'Battery is not set to Controlling'
        if not options.get('battery_enabled',True) or '$battery' in options.get('excluded_device_readings',[]):
            return 'Battery is excluded from SHS'
        for key in ('control_override_entity','battery_control_override_entity'):
            if options.get(key) and (self.coordinator.ports.battery_report(options[key]) or {}).get('state') not in ('off','unknown','unavailable',None):
                return 'Battery manual override is on'
        return None

    def _holding(self, reason):
        """Say that the battery keeps the last settings SHS sent, when it has some."""
        owned=self.host is not None and self.host.state.groups[0].owned
        return f'{reason}; holding the last settings SHS sent' if owned else reason

    async def _hold(self, reason, mode):
        """No plan, slot or reading is a release: nothing is written."""
        self.coordinator._battery_native_context=None
        self._releasing=False
        group=self.host.state.groups[0] if self.host else None
        if group is not None and group.release_pending and mode=='controlling':
            # Returned to Controlling before the handover finished: it is cancelled.
            self._mode_revision=group.mode_revision+1
            self._mode=mode
            await self.host.accept(rt.AuthorityChanged(group.spec.id,mode,self._mode_revision,None))
        self._status={'state':'idle','reason':self._holding(reason),'execution_blocked':mode=='controlling'}

    async def _retire_changed_configuration(self, options):
        """Bind to changed settings without changing what the battery is doing."""
        if device_mode(options,'battery')=='control_verification':
            await self._stop_for_verification()
        if not self.host or self._options is None or options==self._options:
            return True
        if self._released(options):
            return True  # That handover completes under the settings it was commanded with.
        await self._record_counters(options)
        group=self.host.state.groups[0]
        if group.owned or group.attempts or group.release_pending:
            # SHS holds the battery: rebinding must not change what it is doing.
            keys=tuple(options.get(k) for k in ('battery_mode_entity','battery_charge_limit_entity','battery_discharge_limit_entity'))
            if keys!=group.spec.control_keys:
                if group.mode!='control_verification':
                    raise ValueError('The battery control entities changed while SHS controls the battery. '
                        'Set the battery to Verification, then back to Controlling, to use the new entities')
                await self._reconcile_previous_controls(group)
                if self.host.state.groups[0].attempts:
                    self._status={'state':'pending', 'reason':'Waiting for the previous battery controls to confirm an issued command'}
                    return False
            else:
                specs=self._meter_specs(options)
                mapping=digest([asdict(s) for s in specs])
                if mapping!=self.host.state.ledger.mapping_revision:
                    # Only the meters changed. Keep the command journal while
                    # opening a ledger for the new meters.
                    state=replace(self.host.state,ledger=create_ledger('household-battery-actuals',mapping,specs,max_intervals=256))
                    await self.host.close()
                    self._seeded=False;self._last_capture=None;self._observation_error=None
                    await self._open_host(state,True)
                return True  # The next authority is installed in place.
        await self.host.close()
        session=self.host.state.execution
        self._bootstrap=session.account
        self._bootstrap_rejection=session.plan_rejection
        self._bootstrap_captured=session.captured_feedback
        self.host=None;self._seeded=False;self._mode=None;self._model=None
        self._identity=None;self._last_capture=None;self._observation_error=None
        await self._persist_bootstrap()
        return True

    async def _reconcile_previous_controls(self, group):
        reports={key:self.coordinator.ports.battery_report(key) for key in group.spec.control_keys}
        catalog=self.host.state.authority.catalog
        try:
            surface=native_surface(self._options,reports)
        except (ValueError, KeyError, TypeError):
            return
        if surface['revision']!=catalog.control_surface_revision:
            return
        readback=surface['readback']
        controls=tuple(zip(group.spec.control_keys,
            (readback['mode'], readback['charge_limit_w'], readback['discharge_limit_w'])))
        now=self.now()
        self._capture_revision=max(self._capture_revision,group.observation_revision)+1
        adapter=SigenAdapter(catalog,self.host.state.authority.plant.conversion)
        await self.host.accept(rt.Observed(group.spec.id,rt.Observation(
            self._capture_revision,now,now+CAPTURE_LIFETIME_MS,controls,(),adapter.envelope(controls))))

    def _verification_event(self, revision):
        self._verification_revision=max(self._verification_revision, revision)
        self._releasing=False
        self._grant=None
        self.coordinator._battery_native_context=None
        if self.host is not None:
            group=self.host.state.groups[0]
            if group.mode!='control_verification' or group.release_pending or group.owned or group.desired is not None:
                self._mode_revision=group.mode_revision+1
                self._mode='control_verification'
                return rt.AuthorityChanged(group.spec.id,self._mode,self._mode_revision,None)
        return None

    async def _stop_for_verification(self, revision=-1):
        event=self._verification_event(revision)
        if 'battery' in self.controller.ownership.records and self.controller.devices is None:
            async with self.controller.lock:
                await self.controller.ownership.abandon({'battery'})
        if event is not None:
            await self.host.accept(event)

    async def _refresh(self):
        options=self.controller.options()
        if not await self._retire_changed_configuration(options):
            return
        await self._record_counters(options)
        mode=device_mode(options,'battery')
        plan,slot=self.coordinator.binding_plan_for('battery',options)
        if released:=self._released(options):
            self.coordinator._battery_native_context=None
            await self._release(released)
            return
        if any(options.get(k) and (self.coordinator.ports.battery_report(options[k]) or {}).get('state')!='off'
               for k in ('control_override_entity','battery_control_override_entity')):
            await self._hold('The battery manual override cannot be read',mode)
            return
        if not slot:
            await self._hold('No current battery schedule is available',mode)
            return
        self._releasing=False
        self._options=options
        if battery_measurement_errors(options):
            raise BatteryMeasurementConfigurationError(options)
        self._devices=await self.coordinator.async_battery_planned_devices()
        read=self.coordinator.ports.battery_report
        reports={e:read(e) for e in self._control_entities()}
        self._surface=native_surface(options,reports)
        surface=self._surface
        if any(surface['limits'][k]['quantum_w']!=1 or surface['limits'][k]['minimum_w']!=0 for k in ('charge','discharge')):
            raise ValueError('Sigen ESS runtime requires zero-based one-watt control resolution')
        if not set(MODES.values())<=set(surface['mode_options']):
            raise ValueError('Sigen PV First modes are not configured on this control entity')
        ratings=resolve_battery_quantities(options,read)
        self._ratings=ratings
        await self._capture_loss_model(options,self._devices)
        # Statistics and membership reads may cross a quarter or plan replacement.
        # Select the current captured slot after those awaits, preserving its timestamp.
        plan,slot=self.coordinator.binding_plan_for('battery',options)
        if not slot or self.controller.options()!=options:
            self.coordinator._battery_native_context=None
            raise ValueError('Battery plan changed while readings were collected')
        contract_wire=plan.get('battery_execution')
        if contract_wire is None:
            left_out=next((issue for issue in plan.get('measurement_issues') or []
                           if isinstance(issue,dict) and issue.get('device')=='battery'),None)
            if left_out:
                # The plan left the battery out for its readings. A replan cannot
                # include it until they are real; the server recommends one then.
                await self._hold(f"The current plan leaves the battery out: {left_out.get('reason')}",mode)
                return
            await self._hold('Waiting for the planner to provide battery execution instructions',mode)
            self._notify_planning('execution_contract_required')
            return
        contract=plan_contract(plan)
        planned_scope=contract.supply_scope(contract.interval(self.now()))
        if planned_scope is not None:
            # Contract v2: the plan states the demand and each interval's
            # profile. HA neither reads its own inventory nor rewrites hot water.
            scope=planned_scope[0]
        elif contract.demand is not None:
            # A v2 interval that does not supply names no profile.
            scope=SupplyScope('none')
        else:
            scope=v1_supply_scope(plan,slot)
        capacity=ratings['battery_capacity_kwh']

        cc=min(ratings['battery_charge_max_w'],surface['limits']['charge']['maximum_w'])
        dc=min(ratings['battery_discharge_max_w'],surface['limits']['discharge']['maximum_w'])
        if (cc,dc)!=(ratings['battery_charge_max_w'],ratings['battery_discharge_max_w']):
            raise ValueError('native register range is below configured battery rating')
        cc,dc=floor(cc),floor(dc)
        operations=[BatteryOperation('idle','idle',0,0),BatteryOperation('hold','hold',cc,0),
            BatteryOperation('solar','solar_charge',cc,0),BatteryOperation('supply','supply_house',cc,dc),
            BatteryOperation('charge','grid_charge',cc,0),BatteryOperation('export','export',0,dc)]
        config=digest(native_options(options))
        if self._mode!=mode:
            self._mode_revision+=1
            self._mode=mode
        catalog_revision=digest({'mode_revision':self._mode_revision,'surface':surface['revision'],
            'conversion':self._model.revision,'operations':[asdict(o) for o in operations]})
        identity=ContextIdentity('battery',contract.plan_id,str(capacity),config,config,
            contract.model_revision,'pv-first-dc-v2',catalog_revision)
        permissions=Permissions(True,True,True,
            contract.export_reserve_mwh/1e6,True,0,contract.model_revision)
        physical=self.planning_physics()
        import_limit=self.coordinator.house_import_limit_w()
        self._limit_warnings=[]
        if import_limit is None:
            # The website tariff has not arrived since the app started, or the
            # cloud is unreachable. The accepted plan was built under the house
            # limit current when it was planned; the gateway still bounds every
            # native increase by the last limit it admitted.
            import_limit=plan['grid']['import_limit_w']
            self._limit_warnings=[planning_warning('house_limit_from_plan','battery_execution',
                'The house import limit has not arrived from the website yet.',
                "Execution uses the limit the accepted plan was made with until it does.",
                severity='info',evidence={'import_limit_w':import_limit})]
        plant=BatteryPlant(ratings['battery_min_soc']*capacity,capacity,cc,dc,
            physical['charge_efficiency'],physical['discharge_efficiency'],
            import_limit,plan['grid']['export_limit_w'],
            'discharged_storage',0,self._model)
        cut=contract.intervals[0].start_ms
        keys=self._control_entities()
        bindings=tuple(rt.OperationBinding(o,tuple(zip(keys,(MODES[o.operation],o.charge_limit_w,o.discharge_limit_w))),
                          'pv-first-dc-v2','sigen-modbus-v2.9-ess-pv-first',()) for o in operations)
        catalog=rt.NativeCatalog(catalog_revision,ADAPTER_REVISION,surface['revision'],*keys,tuple(surface['mode_options']),1,cc,dc,bindings)
        self.adapter=SigenAdapter(catalog,self._model)
        self._scope=scope
        self._source_cut=cut
        specs=self._meter_specs(options)
        if self.host is None:
            maximum=rt.Envelope(1000000,1000000)
            state=rt.create_home((rt.GroupSpec('battery',ADAPTER_REVISION,keys,maximum),),RUNTIME_LIMITS,
                    ledger=create_ledger('household-battery-actuals',digest([asdict(s) for s in specs]),specs,max_intervals=256))
            state=replace(state,execution=rt.ExecutionSession(account=self._bootstrap,
                plan_rejection=self._bootstrap_rejection,captured_feedback=self._bootstrap_captured))
            await self._open_host(state)
            if self.host.state.groups[0].spec.control_keys!=keys or self.host.state.ledger.mapping_revision!=state.ledger.mapping_revision:
                raise ValueError('saved battery journal belongs to different control or meter bindings')
        group=self.host.state.groups[0]
        participants=[rt.ScopeParticipant(group.spec.id,mode,self._mode_revision,'new_runtime',keys)]
        for key,entity,participant_mode in self._demand_sources():
            if not entity:
                raise ValueError(f'{key}: Planned power sensor is not configured')
            participants.append(rt.ScopeParticipant(key,participant_mode,1,'external',(entity,)))
        scope_revision=digest({'configuration':config,'participants':[asdict(p) for p in participants]})
        identity=replace(identity,scope_revision=scope_revision)
        authority=rt.ExecutionAuthority(config,identity,permissions,plant,
            rt.ExecutionScope(scope_revision,group.spec.id,tuple(participants)),catalog,OWNER,scope)
        if authority!=self.host.state.authority:
            await self.host.accept(rt.AuthorityInstalled(authority,self.host.state.authority_revision+1))
        # Meter receipts persist the restored account. Install its physical
        # authority first so every checkpoint already names the battery owner.
        if not self._seeded:
            await self._seed_meters(cut,specs)
            self._seeded=True
        release=self._release_request(group,tuple(zip(keys,('Maximum Self Consumption',cc,dc))))
        await self.host.accept(rt.AuthorityChanged(group.spec.id,mode,self._mode_revision,release))
        self._identity=rt.WriterIdentity(OWNER,config,surface['revision'])
        # Admission/takeover is outside the controller lock. The fence acquires
        # it, drains old work and retains the fence through crashes.
        if mode=='controlling' and (not self.coordinator.battery_writer.is_current(self._grant,self.identity()) or self._grant.expires_at_ms-self.now()<60000):
            self._grant=await self.coordinator.battery_writer.take_over(self._identity,self.now()+900000)
        if self._grant and self.coordinator.battery_writer.is_current(self._grant,self.identity()):
            await self.host.accept(rt.GrantConfirmed(group.spec.id,self._grant))
        self._native_capacity=await self.physical.import_capacity(self._charge_run()) if self.physical is not None else None
        for event in await self._observe(group.spec.id):
            await self.host.accept(event)
        account=self.host.state.execution.account
        current=account.contract
        if (current is None or current.id!=contract.id) and contract.generation==account.requested_generation:
            await self.host.accept(rt.ExecutionPlanOffered(contract))
            if self.host.state.execution.account.contract==contract:
                self._notify_planning(None)  # Publish actual admission without requesting another plan.
        await self.host.accept(rt.Tick())
        if self.host._fault:
            raise ValueError('battery command journal is unavailable')
        current_group=next(g for g in self.host.state.groups if g.spec.id==group.spec.id)
        if self.physical is not None and current_group.status=='adopted' and current_group.desired is not None:
            await self.physical.publish_target(current_group.desired)
        if getattr(self.physical,'publish_cover',None) is not None:
            await self.physical.publish_cover(self._cover_offer())
        session=self.host.state.execution
        self._status=({'state':'controlling' if mode=='controlling' else 'verified',
            'reason':'Following the battery plan' if mode=='controlling' else 'Testing the plan; battery settings are not being changed'}
            if session.status in ('active','diagnostic_only') else
            {'state':'limited','reason':self._holding('Waiting for a current battery plan and measurements')})

    def _demand_sources(self):
        # Grid headroom always uses the house meter, which already includes
        # Planned and Monitored devices. Supply permission is accounted
        # separately without requiring unrelated appliance reports.
        return (('household-load',self._options['house_consumption_power_entity'],'monitoring'),)

    def _meter_specs(self,options):
        specs=[]
        for category,direction,boundary in (('grid_import','import','grid_ac'),('grid_export','export','grid_ac'),
                ('battery_charge','charge','battery_dc'),('battery_discharge','discharge','battery_dc')):
            entities=options.get('entities_'+category,[])
            if not entities:
                raise ValueError(f'{category}: cumulative energy sensor required')
            for entity in entities:
                specs.append(MeterSpec(entity,entity,boundary,direction,None))
        return tuple(specs)

    async def _seed_meters(self,cut,specs):
        start=datetime.fromtimestamp((cut-300000)/1000,timezone.utc)
        history=await self.coordinator._state_history([s.stream_id for s in specs],start,datetime.fromtimestamp(self.now()/1000,timezone.utc),with_attributes=True)
        for spec in specs:
            for at,value,attributes in history.get(spec.stream_id,[]):
                await self._meter(spec.stream_id,value,attributes,round(at.timestamp()*1000))
        # Missing anchors remain uncertain in the execution account.

    async def _meter(self,entity,value,attrs,at,event_id=None,*,processing=None,receiver=None):
        # HA records outages in history too. They contain no counter evidence;
        # leave delivery uncertain, just as for a missing live counter report.
        if value in ('unknown','unavailable',None):
            return
        stream=next(s for s in self.host.state.ledger.streams if s.spec.stream_id==entity)
        unit=(attrs or {}).get('unit_of_measurement')
        if unit not in ('Wh','kWh','MWh') or (attrs or {}).get('state_class') not in ('total','total_increasing'):
            raise ValueError(f'{entity}: cumulative energy reading required')
        value=float(value)*{'Wh':1000,'kWh':1000000,'MWh':1000000000}[unit]
        if not isfinite(value) or value<0:
            raise ValueError(f'{entity}: invalid cumulative energy reading')
        total=round(value)
        # Same-time changes are corrections; older source time is valid evidence.
        # A forward-time counter decrease marks a physical reset, not negative use.
        same,last=self.host.state.execution.account.meter_index.neighbours(entity,at)
        epoch=(int(last.epoch)+int(at>last.source_at_ms and total<last.total_mwh)) if last else 0
        if same and same.total_mwh==total:
            return
        event_id=digest({'entity':entity,'at':at,'total':total,'source_event':event_id})
        sample=execution.MeterReceipt(event_id,entity,stream.spec.direction,stream.spec.boundary_id,
            same.epoch if same else str(epoch),at,total,0,entity)
        if processing is None:
            await self.host.accept(rt.CounterReceived(sample))
        else:
            await receiver(rt.CounterReceived(sample),processing)
        return True

    async def consume_receipt(self,identity,receipt):
        """Apply a fact with a deterministic counter/measurement sub-event order.

        The host carries each cursor on its queue item. Internal timers and
        service completions preserve the last committed cursor.
        """
        async def receive(event, checkpoint):
            if self.host is None:
                await self._bootstrap_received(checkpoint)
            else:
                await self.host.accept_received(event,checkpoint)
        return await self._consume_receipt(identity, receipt, receive, lambda:self._processing)

    async def _bootstrap_received(self,checkpoint):
        session=rt.ExecutionSession(account=self._bootstrap,captured_feedback=self._bootstrap_captured,
                                    plan_rejection=self._bootstrap_rejection)
        await self.store.save({'schema':'battery-runtime-v4','checkpoint':None,'options':None,
            'devices':[],'model_sources':None,'ratings':None,'gateway_processing':checkpoint,
            'verification_revision':self._verification_revision},session)
        self._processing=checkpoint

    async def _consume_receipt(self,identity,receipt,receiver,progress):
        from .receipt_inbox import processing_checkpoint
        async with self._lock:
            previous=progress()
            ordinal=receipt['ordinal']
            if previous is not None:
                expected=processing_checkpoint(identity,previous['receipt'],previous['sub_event'],complete=previous['complete'])
                if previous != expected:
                    raise ValueError('Execution receipt checkpoint belongs to a different gateway')
            next_receipt=(previous['receipt']+int(previous['complete'])) if previous else 1
            if ordinal>next_receipt:
                raise ValueError('Execution receipt prefix has a gap')
            if previous and (previous['receipt']>ordinal or (previous['receipt']==ordinal and previous['complete'])):
                return previous
            if receipt['kind']=='configuration':
                authority=receipt['payload'].get('configuration_authority', {})
                revision=authority.get('verification_revisions', {}).get('$battery', -1)
                event=self._verification_event(revision) if revision>self._verification_revision else None
                checkpoint=processing_checkpoint(identity,ordinal,0,complete=True)
                await receiver(event,checkpoint)
                return checkpoint
            if self.host is None:
                checkpoint=processing_checkpoint(identity,ordinal,0,complete=True)
                if self._loaded is not None:
                    raise RuntimeError('Start the reconciled battery host before consuming observation receipts')
                else:
                    # Bootstrap account has no HomeHost yet; the same execution
                    # store remains the sole atomic domain/checkpoint owner.
                    await receiver(None,checkpoint)
                return checkpoint
            if receipt['kind']!='observation':
                checkpoint=processing_checkpoint(identity,ordinal,0,complete=True)
                await receiver(None,checkpoint)
                return checkpoint
            row=receipt['payload']
            # Every observation has exactly two logical positions, even when
            # it has no counter sample or cannot form a usable measurement set.
            if not previous or previous['receipt']!=ordinal or previous['sub_event']<0:
                checkpoint=processing_checkpoint(identity,ordinal,0,complete=False)
                streams={stream.spec.stream_id for stream in self.host.state.ledger.streams}
                accepted=False
                if row['entity_id'] in streams and row.get('state') not in (None,'unknown','unavailable'):
                    try:
                        accepted=await self._meter(row['entity_id'],row['state'],row['attributes'],stamp(row['last_reported']),
                                          str(ordinal),processing=checkpoint,receiver=receiver)
                    except (ValueError,KeyError,TypeError) as error:
                        self._record_fault('receipt_counter',str(error))
                        self._counter_errors[row['entity_id']]=f"{row['entity_id']}: {error}"
                    else:
                        self._counter_errors.pop(row['entity_id'],None)
                elif row['entity_id'] in streams:
                    self._counter_errors[row['entity_id']]=f"{row['entity_id']}: energy counter is unavailable"
                if not accepted:
                    await receiver(None,checkpoint)
            checkpoint=processing_checkpoint(identity,ordinal,1,complete=True)
            try:
                events=await self._receipt_observation(row)
            except (ValueError,KeyError,TypeError) as error:
                self._record_fault('receipt_observation',str(error))
                events=()
            if len(events)>1:
                raise RuntimeError('Battery observation must be one atomic measurement event')
            await receiver(events[0] if events else None,checkpoint)
            return checkpoint

    async def _receipt_observation(self,row):
        return await self._observe(self.host.state.groups[0].spec.id)

    async def _observe(self,group_id):
        async with self._observe_lock:
            try:
                events=await self._observe_batch(group_id)
            except BatteryObservationGap as error:
                if self._observation_gap_since_ms is None:
                    self._observation_gap_since_ms = self.now()
                self._observation_error = str(error)
                if self.host and self.host.state.execution.account.contract is not None:
                    self._queue_execution({'status': 'observation_gap', 'cause': 'battery_observation_unavailable',
                                           'entities': error.entities})
                raise
            except Exception as error:
                self._observation_gap_since_ms = None
                self._observation_error=f'{type(error).__name__}: {error}'
                self._record_fault('observation',self._observation_error)
                raise
            self._observation_gap_since_ms = None
            self._observation_error=None
            if self.host and self.host.state.execution.account.contract is not None:
                group=self.host.state.groups[0]
                if group.status == 'adopted' and not any(a.stage == 'ambiguous' for a in group.attempts):
                    self._queue_execution(None)
            return events

    async def _observe_batch(self,group_id):
        if self._closed or self.host is None or self.host.state.authority is None:
            return ()
        if self.controller.options()!=self._options and not self._releasing:
            # Any settings change, such as another device entering Verification,
            # is rebound by the next refresh. Until then nothing is measured and
            # the battery holds; it is not a fault.
            return ()
        options=self._options
        read=self.coordinator.ports.battery_report
        now=self.now()
        entities=self.capture_entities()
        if None in entities:
            raise ValueError('house, solar, signed grid/battery, SOC and Planned power bindings are required')
        reports={entity:read(entity) for entity in entities}
        required = (*self._control_entities(), *(options[key] for key in (
            'house_consumption_power_entity', 'solar_production_power_entity',
            'battery_power_measurement_entity', 'battery_soc_entity', 'grid_power_entity')))
        missing = {entity for entity in required if (reports.get(entity) or {}).get('state') in (None, 'unknown', 'unavailable')}
        if missing:
            raise BatteryObservationGap(missing)
        # This is a local response window, not a sensor report-age gate. Expiry
        # changes the capture identity even when every source is unchanged.
        self._external_pending={key:until for key,until in self._external_pending.items() if now<until}
        scope,members=self._supply_now(now)
        capture=digest({'reports':reports,'authority':asdict(self.host.state.authority.identity),
            'pending':self._external_pending,'native_capacity':self._native_capacity,
            'supply':[asdict(scope),members]})
        if capture==self._last_capture:
            conditions=self.host.state.conditions
            if conditions and conditions.valid_until_ms>now+CAPTURE_LIFETIME_MS//2:
                return ()
        surface=native_surface(options,reports)
        if surface['revision']!=self._surface['revision']:
            raise ValueError('native control metadata changed')
        source=source_revision(options,self._devices)
        try:
            accounting,evidence=observe_supply(scope,options,self._devices,reports.get,at_ms=now,capture_lifetime_ms=CAPTURE_LIFETIME_MS,
                boundary='configured_household_reported_power',membership_revision=source,expected_membership_revision=self._model_sources,
                members=members, excluded_bounds=(self._native_capacity or {}).get('native_load_bounds', {}))
        except BatteryObservationGap:
            raise
        except ValueError as error:
            raise BatteryPowerReadingError(str(error)) from error
        battery,_=power(reports[options['battery_power_measurement_entity']],source=options['battery_power_measurement_entity'],signed=True)
        grid,_=power(reports[options['grid_power_entity']],source=options['grid_power_entity'],signed=True)
        soc=reports[options['battery_soc_entity']];soc_at=stamp(soc['last_reported'])
        fraction=float(soc['state'])/100
        if soc['attributes'].get('unit_of_measurement')!='%' or not isfinite(fraction) or not 0<=fraction<=1:
            raise ValueError('percentage battery SOC required')
        readback=surface['readback']
        # Setting values remain current until HA reports a change or makes the
        # entity unavailable. Source report ages are diagnostic information only.
        external=[]
        for key,entity,_ in self._demand_sources():
            value,_=power(reports[entity],source=entity)
            external.append(rt.ExternalDemand(key,rt.Envelope(value,0),rt.Envelope(0,0)))
        external_w=sum(e.observed.import_w for e in external)
        warnings = [*accounting.planning_warnings,*getattr(self,'_limit_warnings',())]
        if warnings!=getattr(self,'_measurements',{}).get('planning_warnings', []):
            for warning in warnings:
                _LOGGER.warning('Battery measurement reconciliation: %s', warning)
        controls=tuple(zip(self._control_entities(),(readback['mode'],readback['charge_limit_w'],readback['discharge_limit_w'])))
        native=self.adapter.envelope(controls)
        # HA settings can be optimistic. Preserve actual measured battery flow
        # in the physical reservation until its response catches up.
        measured_charge_ac=self._model.grid_charge.input(max(0,battery))
        envelope=rt.Envelope(max(native.import_w,measured_charge_ac),
                            max(native.export_w,self._model.discharge.output(max(0,-battery))))
        valid=now+CAPTURE_LIFETIME_MS
        if not self.receipt_driven:
            for stream in self.host.state.ledger.streams:
                row=read(stream.spec.stream_id)
                if row:
                    await self._meter(stream.spec.stream_id,row['state'],row['attributes'],stamp(row['last_reported']),row.get('event_id'))
        state=self.host.state
        # Reserve a unique local revision while holding _observe_lock. Captures
        # may queue before either reaches the reducer, and persisted watermarks
        # can exceed this adapter's counter after a restart.
        self._capture_revision=max(self._capture_revision, state.conditions_revision,
            state.groups[0].observation_revision, state.frame.revision if state.frame else 0)+1
        revision=self._capture_revision
        authority=state.authority
        native_demand = 0
        import_limit = authority.plant.import_limit_w
        if self._native_capacity is not None:
            native_demand = self._native_capacity['external_import_w']
            house_basis = self._native_capacity['observed_house_w']
            native_demand += max(0, accounting.house_w - house_basis)
            import_limit = min(import_limit, self._native_capacity['import_limit_w'])
        shared = bool((self._native_capacity or {}).get('priority_shared'))
        # A shared priority budget already holds the house and grid meters and
        # says how much of a reduction is this battery's: a less pressing run
        # may be the one that yields (docs/run-priority.md). House demand
        # added since that budget was read is still followed above.
        external_import = max(0 if shared else max(accounting.house_w, external_w), native_demand,
            authority.plant.import_limit_w if self._external_pending else 0)
        if grid > import_limit and not shared:
            # Back off from actual charging when the grid meter sees a load
            # increase before the gross house measurement reflects it.
            external_import = max(external_import, grid - measured_charge_ac)
        if self._native_capacity is not None and self._native_capacity['grid_charge_hold']:
            import_limit = min(import_limit, external_import)
        observed=rt.Observed(group_id,rt.Observation(revision,now,valid,controls,
            ((rt.DISCHARGE_MEASUREMENT,max(0.0,-battery)),),envelope))
        # Gross nonbattery load is a conservative import frame. PV is included
        # separately as possible export, and never erased by a planned device.
        frame=rt.FrameObserved(rt.Frame(revision,now,valid,
            rt.Envelope(external_import, max(0,accounting.pv_w-accounting.house_w)),
            rt.Envelope(import_limit,authority.plant.export_limit_w),tuple(external)))
        self._frame_pending={frame.frame.revision:digest(self._external_pending)}
        energy=fraction*self._ratings['battery_capacity_kwh']
        conditions=rt.ConditionsObserved(ExecutionConditions(revision,now,valid,energy,
            accounting.pv_w,accounting.house_w,max(0,grid),authority.identity,authority.permissions,accounting.eligible_gross_w,soc_at))
        response=('charging' if battery>100 else 'discharging' if battery < -100 else 'idle')
        requested=('charging' if readback['mode']=='Command Charging (PV First)' and readback['charge_limit_w']>100
                   else 'discharging' if readback['mode']=='Command Discharging (PV First)' and readback['discharge_limit_w']>100 else None)
        self._measurements={'physical_response':response,'requested_direction':requested,
            'response_matches_direction':response==requested if requested else None,**asdict(accounting),'battery_dc_w':battery,'grid_w':grid,'at_ms':now,'valid_until_ms':valid,
            'source_report_ages_ms':{entity:now-stamp(row['last_reported']) for entity,row in reports.items() if row},
            'supply_evidence':[asdict(reading) for reading in evidence], 'planning_warnings':warnings}
        self._last_capture=capture
        return (rt.MeasurementsReceived(observed,frame.frame,conditions.conditions),)

    def _supply_now(self,now):
        """The accepted plan's demand profile at this instant, over its listed loads.

        A v1 contract keeps its plan-level scope and HA's planned inventory.
        """
        contract=self.host.state.execution.account.contract if self.host else None
        if contract is None or contract.demand is None:
            return self._scope,None
        planned=contract.supply_scope(contract.interval(now))
        return planned if planned is not None else (SupplyScope('none'),contract.demand.keys)

    def _cover_offer(self):
        """The capped instruction's promise for the gateway's final admission.

        Only an active v2 execution above its storage reserve promises supply;
        any other state withdraws the promise, which only blocks increases.
        """
        state=self.host.state if self.host else None
        session=state.execution if state else None
        contract=session.account.contract if session else None
        now=self.now()
        row=contract.interval(now) if contract else None
        conditions=state.conditions if state else None
        if (row is None or row.import_target_w is None or contract.demand is None or session.status!='active'
                or conditions is None or conditions.energy_kwh<=state.authority.plant.cutoff_kwh):
            return None
        scope,members=contract.supply_scope(row)
        mappings=self._options.get('device_control_mappings',{})
        meters=[mappings.get(key,{}).get('power') for key in required_power_keys(scope,members)]
        if any(not isinstance(meter,str) for meter in meters):
            return None
        return {'import_target_w':row.import_target_w,'discharge_ac_max_w':row.discharge_ac_limit_w,
                'include_base':scope.include_base,'meters':sorted(set(meters)),
                'valid_until_ms':min(row.end_ms,contract.valid_until_ms)}

    def capture_entities(self):
        """The exact dependencies used by the complete-frame acceptance below."""
        contract=self.host.state.execution.account.contract if self.host else None
        if contract is not None and contract.demand is not None:
            # Every profile's meters: the current interval may change profile.
            mappings=self._options.get('device_control_mappings',{})
            members=contract.demand.keys
            planned={key:mappings.get(key,{}).get('power') for key in members}
            required={key for profile in contract.demand.profiles
                      for key in required_power_keys(contract.demand.scope(profile.id),members)}
        else:
            planned=planned_power_bindings(self._options,self._devices)
            required=required_power_keys(self._scope,planned)
        switches=planned_switch_bindings(self._options,self._devices)
        return set(self._control_entities())|{planned.get(key) for key in required}|{entity for key in required for entity in switches.get(key,())}|{self._options.get(key) for key in
            ('house_consumption_power_entity','solar_production_power_entity','battery_power_measurement_entity','battery_soc_entity','grid_power_entity')}

    def _release_request(self,group,target=None):
        if self.host:
            group=next(g for g in self.host.state.groups if g.spec.id==group.spec.id)
        previous=group.release
        target=target if target is not None else previous.target
        if previous and previous.target==target and not previous.native_guards and previous.valid_until_ms>self.now()+600000:
            return previous
        self._release_revision=max(self._release_revision,previous.revision if previous else 0)+1
        return rt.Request('battery-release',self._release_revision,self.now()+86400000,
            target,())

    async def _confirm(self,group_id):
        events=[]
        group=self.host.state.groups[0]
        if group.release and group.release_pending:
            release=self._release_request(group)
            if release!=group.release:
                events.append(rt.ReleaseApproved(group_id,release))
        if group.release_pending and self.identity() and not self.coordinator.battery_writer.is_current(self._grant,self.identity()):
            self._grant=await self.coordinator.battery_writer.take_over(self.identity(),self.now()+900000)
        if self._grant and self.coordinator.battery_writer.is_current(self._grant,self.identity()):
            events.append(rt.GrantConfirmed(group_id,self._grant))
        return tuple(events)

    async def _transition(self,effect):
        if self.physical is not None and self.host.state.groups[0].mode != 'control_verification':
            try:
                return await self.physical.propose(effect)
            except Exception:
                if self.physical.connected:
                    raise
                return rt.TransitionFailed(effect.group_id, effect.token, 'retryable', rt.TRANSITION_INTERRUPTED)
        return self.adapter.propose(effect)

    def _queue_equipment_fault(self, cause):
        """Report work the battery could not do, unless the connection ended under it.

        A lost Home Assistant session leaves the outcome unknown; it is not
        evidence about the battery. The attempt stays ambiguous, the next session
        reads the actual settings, and a command that then fails is reported. A
        fault reported here would make the planner leave the battery idle.
        """
        if self.physical is None or self.physical.connected:
            self._queue_execution({'status': 'faulted', 'cause': cause})

    def _queue_execution(self, condition):
        # Never wait for the household exchange lock while holding a battery
        # observation/receipt lock: snapshot capture reads this same account.
        account = self.host.state.execution.account if self.host else self._bootstrap
        contract = account.contract
        now = self.now()
        if contract is None or (condition is not None and contract.interval(now) is None):
            return
        # Household acceptance can advance while this native account retains B.
        # Derive only B's actual quarter opportunity; feedback names its exact
        # contract independently of the household envelope's accepted-plan ID.
        start = now // 900000 * 900000
        energy = {'charge': 0.0, 'discharge': 0.0}
        for row in contract.intervals:
            overlap = max(0, min(start + 900000, row.end_ms, contract.valid_until_ms) - max(start, row.start_ms))
            for direction in energy:
                energy[direction] += getattr(row, direction + '_ac_mwh') * overlap / (row.end_ms - row.start_ms)
        slot = {'start': iso(start), 'battery_charge_w': energy['charge'] / 250,
                'battery_discharge_w': energy['discharge'] / 250}
        plan = {'plan_id': contract.plan_id}
        has_work=execution_evidence.requested('$battery',slot)
        check_gap = (condition is not None and condition['status'] == 'observation_gap'
                     and self._execution_gap_check_ms is not None and now >= self._execution_gap_check_ms)
        if not check_gap and condition == self._execution_condition and (condition is None or self._execution_had_work or not has_work):
            if self._replan_pending and (self._replan_task is None or self._replan_task.done()):
                self._notify_planning(self._planning_reason, publish=self._publish_runtime_pending)
            return
        if condition != self._execution_condition:
            self._execution_had_work=False
        self._execution_gap_check_ms = None
        self._execution_condition=condition
        self._execution_had_work=self._execution_had_work or has_work
        self._execution_observations.append((plan,slot,condition))
        self._notify_planning(None, publish=False)

    def _notify_planning(self,reason: str | None, *, publish=True):
        """Report admission/rejection, or publish another planner recommendation."""
        self._runtime_reason=reason
        self._publish_runtime_pending=self._publish_runtime_pending or publish
        if reason is not None or not self._replan_pending:
            self._planning_reason=reason
        self._replan_pending=True
        if self._replan_task is not None and not self._replan_task.done():
            return
        async def run():
            while self._replan_pending and not self._closed and not self._closing:
                self._replan_pending=False
                reason,self._planning_reason=self._planning_reason,None
                publish,self._publish_runtime_pending=self._publish_runtime_pending,False
                try:
                    while self._execution_observations:
                        plan,slot,condition=self._execution_observations[0]
                        deadline = await self.coordinator.async_execution_observed('battery',plan,slot,condition)
                        if condition == self._execution_condition and isinstance(deadline, datetime):
                            self._execution_gap_check_ms = int(deadline.timestamp() * 1000)
                        self._execution_observations.pop(0)
                    if reason not in (None,'plan_handover_rejected',*rt.EXECUTION_SHORTFALLS):
                        # Expiry/configuration remains a recommendation; it is
                        # not a physical execution failure granting hold release.
                        await self.coordinator.async_optimisation_push(force_plan=True,
                            replan_reason=f"Battery controller: {reason}. Consider a manual replan.")
                    if publish:
                        await self.coordinator.async_report_runtime()
                    self._replan_error=None
                except Exception as error:
                    self._replan_error=str(error)
                    self._record_fault('replan',str(error))
                    if self._planning_reason is None:
                        self._planning_reason=reason
                    self._publish_runtime_pending=self._publish_runtime_pending or publish
                    self._replan_pending=True
                    return  # The existing coordinator retry/poll owns transport retry.
        self._replan_task=asyncio.create_task(run())

    async def _renew(self,state,reason):
        self._notify_planning(reason)
        return ()

    def _can_send(self,effect):
        if self._closed or not self.coordinator.battery_writer.is_current(effect.grant,self.identity()):
            return False
        group=self.host.state.groups[0]
        options=self.controller.options()
        if device_mode(options,'battery')=='control_verification':
            return False
        releasing=group.release_pending and group.release and effect.request_id==group.release.id
        if releasing:
            return True
        if self._closing:
            return False
        frame=self.host.state.frame
        if frame is None or self._frame_pending.get(frame.revision)!=digest(self._external_pending):
            attempt=next((a for a in group.attempts if a.id==effect.attempt_id),None)
            if attempt is None or not attempt.step.relief_id:
                return False
        if device_mode(options,'battery')!='controlling' or not options.get('battery_enabled',True) or '$battery' in options.get('excluded_device_readings',[]):
            return False
        for key in ('control_override_entity','battery_control_override_entity'):
            entity=options.get(key)
            if entity and (self.coordinator.ports.battery_report(entity) or {}).get('state')!='off':
                return False
        plan,slot=self.coordinator.binding_plan_for('battery',options)
        accepted=self.host.state.execution.account.contract
        # The execution account owns the accepted battery reference. A newer
        # household plan can be pending or rejected for this battery alone.
        # Its identity cannot revoke the still-valid accepted commands.
        return bool(slot and accepted
                    and options==self._options and self.now()<accepted.valid_until_ms)


    async def _dispatch(self,effect):
        # Share the household command lock. Recheck all authority after waiting;
        # then start the HA call without another intervening await.
        async with self.controller.lock:
            def authorize():
                if self.host._fault or not self._can_send(effect) or not rt.authorize_send(self.host.state,effect,self.now()):
                    raise DispatchRejected('battery writer or request changed')
            authorize()
            if self.physical is not None:
                try:
                    return await self.physical.dispatch(effect, authorize)
                except DispatchRejected:
                    raise
                except Exception:
                    self._queue_equipment_fault('battery_command_failed')
                    raise
            entity,value=effect.key,effect.value
            if entity==self._options['battery_mode_entity']:
                action=NativeAction(entity,'select_option',value)
            else:
                field='charge' if entity==self._options['battery_charge_limit_entity'] else 'discharge'
                limit=self._surface['limits'][field]
                action=NativeAction(entity,'set_value',value/(1000 if limit['unit']=='kW' else 1))
            identity=f'battery:{effect.grant.owner_id}:{effect.grant.epoch}:{effect.group_id}:{effect.attempt_id}'
            request=Command(identity,'battery',effect.group_id,'battery',action)
            try:
                await self.controller.native_executor.execute(request,authorize=authorize,timeout=75)
            except CommandNotSent as error:
                self._queue_execution({'status': 'faulted', 'cause': 'battery_command_not_sent'})
                raise DispatchRejected(str(error)) from error
            except Exception:
                self._queue_execution({'status': 'faulted', 'cause': 'battery_command_failed'})
                raise

    def before_external_command(self,device):
        """Reserve unknown pending demand before another adapter changes a load.

        The reservation is intentionally conservative until a local capture after
        the response window. It never substitutes scheduled watts for actual load.
        Caller holds the shared household lock and retries after battery relief.
        """
        self._external_pending[device]=self.now()+30000
        if self.host is None:
            return True
        group=self.host.state.groups[0]
        if any(a.stage!='prepared' and a.step.possible.import_w>0 for a in group.attempts):
            return False
        from .grid_capacity import battery_released
        return battery_released(self._options, self.coordinator.ports.battery_report)

    async def _release(self,reason):
        if device_mode(self.controller.options(),'battery')=='control_verification':
            await self._stop_for_verification()
            return
        self._releasing=True
        self._status={'state':'idle','reason':reason}
        if self.host is None:
            if 'battery' in self.controller.ownership.records:
                async with self.controller.lock:
                    await self.controller.restore('battery')
            return
        group=self.host.state.groups[0]
        if group.owned or group.attempts or group.release_pending:
            if group.release:
                await self.host.accept(rt.ReleaseApproved(group.spec.id,self._release_request(group)))
        if group.mode!='monitoring':
            self._mode_revision=group.mode_revision+1
            self._mode='monitoring'
            await self.host.accept(rt.AuthorityChanged(group.spec.id,'monitoring',self._mode_revision,None))
        if group.owned or group.attempts or group.release_pending:
            if self.identity() and not self.coordinator.battery_writer.is_current(self._grant,self.identity()):
                self._grant=await self.coordinator.battery_writer.take_over(self.identity(),self.now()+900000)
            if self._grant:
                await self.host.accept(rt.GrantConfirmed(group.spec.id,self._grant))
            for event in await self._observe(group.spec.id):
                await self.host.accept(event)
        await self.host.accept(rt.Tick())

    async def close(self, *, release=False):
        if self._closed or self._closing:
            return
        self._closing=True
        await self.profiler.close()
        async with self._lock:
            await self._close(release=release)

    async def _close(self, *, release):
        if release and self.host:
            try:
                await self._release('Releasing battery control')
                async def finish():
                    while self.host.state.groups[0].owned or self.host.state.groups[0].attempts:
                        await asyncio.sleep(1)
                        await self._release('Releasing battery control')
                await asyncio.wait_for(finish(),360)
            except (Exception,asyncio.CancelledError) as error:
                self._status={'state':'fault','reason':f'Battery release remains journalled: {type(error).__name__}'}
        self._closed=True;self._identity=None
        if self._replan_task and self._replan_task is not asyncio.current_task():
            self._replan_task.cancel()
        if self.host:
            await self.host.close()
