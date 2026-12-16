"""Notices to the household (docs/notifications.md).

A notice is saved before it is sent and kept until every chosen phone has it,
so a restart or an unreachable push service delays it but does not lose it.
Sending is never awaited by control.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import logging

_LOGGER = logging.getLogger(__name__)

RETRY_MINUTES = (1, 5, 15)
GIVE_UP = timedelta(hours=24)
# Identities kept so one event is never announced twice.
REMEMBERED = 50


def utcnow():
    return datetime.now(timezone.utc)


def phones(options, kind):
    """The phones the user chose for this kind of notice."""
    return list(options.get(f'notify_phones_{kind}') or ())


class Notifications:
    """`show` puts a notice in Home Assistant; `push` sends it to one notify entity.

    `targets` gives the notify entities a kind of notice is pushed to.
    """

    def __init__(self, store, *, targets, show, push, now=utcnow):
        self.store, self.targets, self.show, self.push, self.now = store, targets, show, push, now
        self.value = {'pending': [], 'seen': []}
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()
        self.closed = False

    async def load(self):
        saved = await self.store.async_load()
        if saved is not None:
            self.value = saved

    async def post(self, kind, identity, key, title, message, *, until=None, shown=True):
        """Save one event and send it. An event already announced is ignored.

        After `until` the notice is no longer useful and is dropped unsent.
        `shown` also puts it in Home Assistant.
        """
        async with self.lock:
            if self.closed or identity in self.value['seen']:
                return False
            new = deepcopy(self.value)
            new['seen'] = [*new['seen'], identity][-REMEMBERED:]
            new['pending'].append(dict(id=identity, key=key, title=title, message=message, at=self.now().isoformat(),
                                       until=until.isoformat() if until else None,
                                       targets=[*([''] if shown else []), *self.targets(kind)],
                                       attempts=0, next_at=self.now().isoformat()))
            await self.store.async_save(new)
            self.value = new
        self.wake.set()
        return True

    async def deliver(self):
        """Send what is due. Returns the seconds until the next attempt, or None."""
        async with self.lock:
            now, pending = self.now(), []
            for notice in deepcopy(self.value['pending']):
                if notice.get('until') and now >= datetime.fromisoformat(notice['until']):
                    _LOGGER.warning('Notification was not delivered in time and is dropped: %s', notice['title'])
                    continue
                if now < datetime.fromisoformat(notice['next_at']):
                    pending.append(notice)
                    continue
                left = []
                for target in notice['targets']:
                    try:
                        if target:
                            await self.push(target, notice['title'], notice['message'])
                        else:
                            await self.show(notice['key'], notice['title'], notice['message'])
                    except Exception as error:
                        _LOGGER.warning('Notification could not be sent to %s: %s', target or 'Home Assistant', error)
                        left.append(target)
                if not left:
                    continue
                if now - datetime.fromisoformat(notice['at']) >= GIVE_UP:
                    _LOGGER.error('Notification was not delivered to %s within 24 hours: %s',
                                  ', '.join(target or 'Home Assistant' for target in left), notice['message'])
                    continue
                wait = RETRY_MINUTES[min(notice['attempts'], len(RETRY_MINUTES) - 1)]
                notice.update(targets=left, attempts=notice['attempts'] + 1,
                              next_at=(now + timedelta(minutes=wait)).isoformat())
                pending.append(notice)
            if pending != self.value['pending']:
                new = {**self.value, 'pending': pending}
                await self.store.async_save(new)
                self.value = new
            if not pending:
                return None
            return max(0.0, min((datetime.fromisoformat(notice['next_at']) - now).total_seconds() for notice in pending))

    async def run(self):
        while not self.closed:
            self.wake.clear()
            try:
                wait = await self.deliver()
            except Exception:
                _LOGGER.exception('Notifications could not be processed; control continues')
                wait = 60
            try:
                await asyncio.wait_for(self.wake.wait(), wait)
            except TimeoutError:
                pass

    def close(self):
        self.closed = True
        self.wake.set()
