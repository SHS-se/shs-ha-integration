"""The permanent Home Assistant ID of every entity the settings name.

Kept beside the settings so a rename made while the app was stopped is still
followed (shs_core.entity_renames). Nothing here is projected to Home Assistant
or read by execution.
"""
import asyncio
from copy import deepcopy
import logging
import os

from shs_core import entity_renames

_LOGGER = logging.getLogger(__name__)


class EntityIdentities:
    def __init__(self, store):
        self.store = store
        self.entities = {}

    def current(self):
        return deepcopy(self.entities)

    async def load(self):
        try:
            saved = await self.store.async_load()
        except Exception as error:
            # The app must start. The record is set aside; IDs are learned again from Home Assistant.
            _LOGGER.error('Entity ID record could not be read and is started again: %s', error)
            saved = None
            try:
                path = self.store.path
                await asyncio.to_thread(os.replace, path, path.with_name(path.name + '.unreadable'))
            except (OSError, AttributeError) as failure:
                _LOGGER.error('Unreadable entity ID record could not be set aside: %s', failure)
        entities = (saved or {}).get('entities') if isinstance(saved, dict) else None
        self.entities = {entity: identity for entity, identity in (entities or {}).items()
                         if isinstance(entity, str) and isinstance(identity, str) and identity}

    async def remember(self, configured, registry_ids):
        """Record the ID of each configured entity Home Assistant names; returns the record."""
        entities = entity_renames.remembered(self.entities, registry_ids, configured)
        if entities != self.entities:
            await self.store.async_save({'schema': 1, 'entities': entities})
            self.entities = entities
        return deepcopy(self.entities)
