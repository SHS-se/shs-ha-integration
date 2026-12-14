"""Produce native HA entity descriptors and compact, already calculated values."""
from types import SimpleNamespace
from shs_core import entity_views as views
from shs_core.native_readings import BatteryPowerReadingError, power
from shs_core.presentation import controller_explanation
from shs_core.operating_modes import device_mode

METADATA = ('name','translation_key','device_class','state_class','native_unit_of_measurement','entity_category','suggested_display_precision')

class EntityContext:
    # Several sensors consume the same derived prices and invoice rows. Share
    # these calculations within this synchronous projection; the next pass
    # creates a fresh context and reads current household inputs again.
    _shared_display_values = frozenset(('grid_prices','total_price_forecast','latest_display_components'))
    def __init__(self,engine):
        self.household=engine.household
        self.entry=SimpleNamespace(entry_id=engine.identity['entry_id'],data=engine.backends.credentials())
        self.mirror=engine.mirror
        self._options=None
    def resolved_options(self):
        # This context lives for one synchronous projection, with no awaits.
        if self._options is None:
            self._options=self.household.resolved_options()
        return self._options
    def __getattr__(self,name):
        value=getattr(self.household,name)
        if name in self._shared_display_values:
            setattr(self,name,value)
        return value
    def read_state(self,entity):
        row=self.mirror.report(entity)
        return SimpleNamespace(**row) if row else None


def project_entities(engine,devices):
    context=EntityContext(engine)
    sensors=[cls(context) for cls in (views.ShsSubscriptionSensor,views.ShsTariffStatusSensor,views.ShsGridOperatorSensor,
        views.ShsCurrentGridCostSensor,views.ShsVariableElectricityCostSensor,views.ShsLastPushSensor,views.ShsOptimisationStatusSensor,views.ShsReactiveSurplusSensor)]
    sensors += [cls(context,direction) for cls in (views.ShsGridPriceSensor,views.ShsTotalPriceSensor) for direction in ('import','export')]
    sensors += [views.ShsPlanRequestSensor(context,device) for device in ('boiler','pool','ev')]
    sensors += [views.ShsEvPlanCurrentSensor(context)]
    sensors += [views.ShsControllerSensor(context,device) for device in ('battery','ev','pool','devices')]
    sensors += [views.ShsTariffComponentSensor(context,key,definition) for key,definition in context.tariff_components.items()]
    catalogue=[];values={}
    for sensor in sensors:
        key=sensor._attr_unique_id
        catalogue.append(dict(unique_id=key,**{name:getattr(sensor,'_attr_'+name,None) for name in METADATA}))
        attributes=getattr(sensor,'extra_state_attributes',{})
        # Controller histories and complete runtime documents belong to app downloads.
        attributes={k:v for k,v in attributes.items() if k not in ('battery_runtime','traces','accounting_journal','fault_history')}
        values[key]=dict(value=sensor.native_value,attributes=attributes,available=sensor.available)
    history_repair_sensor(engine,context,catalogue,values)
    for device in devices:
        if not device['planned'] or device['permission']['controller_id'] != 'pool':
            continue
        key = f"{context.entry.entry_id}_pool_member_power:{device['key']}"
        source = device['mapping'].get('power')
        catalogue.append(dict(unique_id=key, name=f"{device['name']} power", equipment_owner='pool',
            device_class='power', native_unit_of_measurement='W', entity_category='diagnostic'))
        reading = None
        if isinstance(source, str):
            try:
                reading, _ = power(context.mirror.report(source), source=source)
            except BatteryPowerReadingError:
                pass
        values[key] = dict(value=reading, available=reading is not None,
            attributes={'power_source': source if isinstance(source, str) else None,
                        'energy_source': device.get('meter_entity_id') or device['statistic_id']})
    return dict(schema=1,sensors=catalogue,values=values,modes=project_modes(context,devices))


def history_repair_sensor(engine,context,catalogue,values):
    """How much retained history a repair still has to check and send, per backend (history_repair.py)."""
    key=f"{context.entry.entry_id}_history_repair"
    catalogue.append(dict(unique_id=key,name='History repair outstanding',device_class='duration',
        native_unit_of_measurement='d',entity_category='diagnostic',suggested_display_precision=1))
    backends={environment:dict(getattr(household,'history_repair',None) or {})
              for environment,household in (getattr(engine,'households',None) or {}).items()}
    known=[row for row in backends.values() if row]
    value=max((row['outstanding_days']+row['baseline_outstanding_days'] for row in known),default=None)
    values[key]=dict(value=value,available=value is not None,
        attributes={'backends':backends,'controlling_backend':getattr(engine,'environment',None)})


def project_modes(context,devices):
    modes={}
    options=context.resolved_options()
    for device in devices:
        owner=device['permission']['controller_id'];status=context.controller.status.get(owner,{})
        if owner=='battery':status={**status,'battery_runtime':context.battery_runtime.snapshot()}
        _,slot=context.binding_plan_for(owner,options)
        mode=device_mode(options,owner)
        modes[device['key']]=dict(mode=mode,attributes={'device_key':device['key'],
            'controlling_blocked_reason':device['permission']['reason'],**controller_explanation(owner,mode,status,slot)})
    return modes
