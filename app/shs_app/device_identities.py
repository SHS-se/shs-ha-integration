"""Home Assistant's permanent ID of each device's energy meter.

Kept beside the settings, so a device keeps its key when its meter is renamed,
also while the app was stopped (shs_core.device_meters). Nothing here is
projected to Home Assistant, sent to the website or read by execution.
"""
import asyncio
from copy import deepcopy
import logging
import os

_LOGGER = logging.getLogger(__name__)


class DeviceIdentities:
    def __init__(self, store):
        self.store = store
        self.devices = {}
        # The Energy Dashboard ID each device has been listed under. The dashboard
        # does not follow a rename, so it can go on listing a name the meter had.
        self.listed = {}
        # Whether the devices known before this record existed were taken over with the keys they had.
        self.adopted = False

    def current(self):
        return deepcopy(self.devices)

    async def load(self):
        try:
            saved = await self.store.async_load()
        except Exception as error:
            # The app must start. The record is set aside; the settings still say which devices are known.
            _LOGGER.error('Device ID record could not be read and is started again: %s', error)
            saved = None
            try:
                path = self.store.path
                await asyncio.to_thread(os.replace, path, path.with_name(path.name + '.unreadable'))
            except (OSError, AttributeError) as failure:
                _LOGGER.error('Unreadable device ID record could not be set aside: %s', failure)
        devices = (saved or {}).get('devices') if isinstance(saved, dict) else None
        self.adopted = isinstance(devices, dict)
        self.devices = {key: identity if isinstance(identity, str) and identity else None
                        for key, identity in (devices or {}).items() if isinstance(key, str)}
        listed = (saved or {}).get('listed') if isinstance(saved, dict) else None
        self.listed = {entity: key for entity, key in (listed or {}).items()
                       if isinstance(entity, str) and isinstance(key, str)} if isinstance(listed, dict) else {}

    async def remember(self, devices, listed):
        """Record the ID of each device's meter and the dashboard ID it is listed under.

        A device is never forgotten: its key stays its own.
        """
        devices = {**self.devices, **{key: identity or self.devices.get(key) for key, identity in devices.items()}}
        listed = {**self.listed, **listed}
        if devices != self.devices or listed != self.listed or not self.adopted:
            await self.store.async_save({'schema': 1, 'devices': devices, 'listed': listed})
            self.devices, self.listed, self.adopted = devices, listed, True
        return deepcopy(self.devices)
