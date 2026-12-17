"""Execute the actual HA endpoint error boundary without an HA installation."""
import ast
import asyncio
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
import sys
sys.path.append(str(Path(__file__).parents[1]/'custom_components/shs_energy'))
from shs_core.household_ports import HouseholdReadError, ConfigurationChanged
from shs_core.gateway_journal import AdmissionPending, ConfigurationPending, GatewayConflict

class SourceErrorTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_source_read_failure_has_unavailable_wire_identity(self):
        path=Path(__file__).parents[1]/'custom_components/shs_energy/gateway.py'
        node=next(n for n in ast.parse(path.read_text()).body if isinstance(n,ast.AsyncFunctionDef) and n.name=='websocket_gateway')
        node.decorator_list=[]
        scope=dict(SOCKETS='sockets',HouseholdReadError=HouseholdReadError,
                   ConfigurationChanged=ConfigurationChanged,GatewayConflict=GatewayConflict,
                   AdmissionPending=AdmissionPending, ConfigurationPending=ConfigurationPending)
        exec(compile(ast.Module(body=[node],type_ignores=[]),str(path),'exec'),scope)
        for error,code in ((HouseholdReadError('recorder failed'),'shs_source_unavailable'),
                           (ValueError('programming error'),'shs_gateway_rejected'),
                           (GatewayConflict('Interrupted device operation'),'shs_gateway_rejected'),
                           (AdmissionPending('Waiting for device admission'),'shs_gateway_admission'),
                           (ConfigurationPending('Device intention belongs to an older configuration or policy'),
                            'shs_gateway_configuration_pending')):
            connection=Mock();peer=SimpleNamespace(request=AsyncMock(side_effect=error),closed=False)
            peer.service=SimpleNamespace(connection=peer,closed=False)
            hass=SimpleNamespace(data={'sockets':{connection:peer}})
            await scope['websocket_gateway'](hass,connection,dict(id=7,operation='source',body={}))
            connection.send_error.assert_called_once_with(7,code,str(error))
            if isinstance(error,HouseholdReadError):
                continue
            # While HA stops, the same error means that the session ended.
            peer.service.closed=True
            connection.send_error.reset_mock()
            await scope['websocket_gateway'](hass,connection,dict(id=7,operation='battery_step',body={}))
            connection.send_error.assert_called_once_with(7,'shs_gateway_stale',str(error))
        for error in (ConfigurationChanged('remapped'),asyncio.CancelledError()):
            peer.request=AsyncMock(side_effect=error)
            with self.assertRaises(type(error)):
                await scope['websocket_gateway'](hass,connection,dict(id=8,operation='source',body={}))
