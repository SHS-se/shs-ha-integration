"""Tell the household that no new plan could be made (docs/notifications.md).

Devices keep following the accepted plan until it ends, so nothing in the house
shows that planning has stopped. It only reads: no plan, command or control
decision depends on it.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

_LOGGER = logging.getLogger(__name__)

KIND = 'planning_failed'
# A plan is made every day when the next day's prices are published. A server that
# stops answering, or retries without end, reports no failure; the missing plan does.
OVERDUE = timedelta(hours=26)
CHECK_SECONDS = 10


def utcnow():
    return datetime.now(timezone.utc)


def planning_status(plan, attention):
    """What the app tells Home Assistant: the accepted plan and the server's planning failure, if any."""
    failure = next((item['detail'] for item in attention if item['key'] == 'pipeline:planning'), None)
    return dict(failure=failure, **{key: (plan or {}).get(key) for key in ('plan_id', 'issued_at', 'valid_until')})


class PlanningAlert:
    """`status` gives the last `planning_status` from the app, `post` sends the notice."""

    def __init__(self, *, status, zone, wanted, post, now=utcnow):
        self.status, self.zone, self.wanted, self.post, self.now = status, zone, wanted, post, now
        self.wake = asyncio.Event()
        self.closed = False

    async def evaluate(self):
        """Send the alert if planning has failed. Returns whether it was sent."""
        status, now = self.status(), self.now()
        if status is None or not self.wanted():
            return False
        issued, ends = (datetime.fromisoformat(status[key]) if status[key] else None for key in ('issued_at', 'valid_until'))
        if status['failure'] is None and (issued is None or now - issued < OVERDUE):
            return False
        zone = self.zone()
        at = lambda moment:f'{moment.astimezone(zone):%a} {moment.astimezone(zone).day} {moment.astimezone(zone):%b %H:%M}'
        reason = (f"The server could not create a plan: {status['failure']}." if status['failure'] is not None else
                  f'The last plan was made {at(issued)}, and no new one has arrived since.')
        effect = (f'SHS keeps following the current plan until {at(ends)} ({zone}).' if ends is not None and now < ends else
                  'There is no current plan. Devices hold the last settings SHS sent.')
        # One alert until a new plan is accepted, however many attempts fail before that.
        return await self.post(KIND, f"{KIND}:{status['plan_id']}", KIND, 'SHS could not make a new plan',
                               f'{reason} {effect} Open SHS Energy for details.', shown=False)

    async def run(self):
        while not self.closed:
            try:
                await self.evaluate()
            except Exception:
                _LOGGER.exception('The planning alert could not be checked; control continues')
            try:
                await asyncio.wait_for(self.wake.wait(), CHECK_SECONDS)
            except TimeoutError:
                pass

    def close(self):
        self.closed = True
        self.wake.set()
