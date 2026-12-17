"""HA's display plan omits per-slot planner diagnostic trees, not plan facts."""
from copy import deepcopy
from uuid import uuid4


def display_plan(plan):
    if plan is None:
        return None
    result = {key: deepcopy(value) for key, value in plan.items() if key not in ('plans', 'execution_plan')}
    if 'plans' in plan:
        result['plans'] = {
            key: {**{field: deepcopy(value) for field, value in scenario.items() if field != 'slots'},
                  **({'slots': [{field: deepcopy(value) for field, value in slot.items() if field != 'decision'}
                                for slot in scenario['slots']]} if 'slots' in scenario else {})}
            for key, scenario in plan['plans'].items()}
    if 'execution_plan' in plan:
        execution = plan['execution_plan']
        result['execution_plan'] = display_plan(execution) if isinstance(execution, dict) else deepcopy(execution)
    return result


class PlanView:
    """One read-only projection per immutable plan and its current status facts."""
    def __init__(self, build):
        self.build = build
        self.source = None
        self.facts = ()
        self.value = None
        self.revision = None

    def get(self, plan, *facts):
        if plan is not self.source or facts != self.facts:
            value = self.build(plan, *facts)
            # A replacement may have the same plan ID, even after restart.
            self.revision = uuid4().hex if value is not None else None
            self.source, self.facts, self.value = plan, facts, value
        return self.value
