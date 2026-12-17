import unittest
from unittest.mock import Mock
from shs_app.projection import display_plan, PlanView
from shs_core.app_projection import schedule

class ProjectionTests(unittest.TestCase):
    def test_schedule_cache_tracks_plan_identity_and_current_eligibility(self):
        build = Mock(side_effect=lambda plan,state:schedule(plan,{'state':state}))
        cached = PlanView(build)
        plan = {'plan_id':'same-id','plans':{'priority':{'slots':[{'load_w':100}]}}}
        first = cached.get(plan,'ready')
        revision = cached.revision
        self.assertTrue(revision)
        self.assertIs(cached.get(plan,'ready'),first)
        self.assertEqual(cached.revision, revision)
        build.assert_called_once()
        for state in ('expired','invalid','unavailable'):
            self.assertIsNone(cached.get(plan,state))
        self.assertEqual(cached.get(plan,'advisory_only'),first)
        replacement = {'plan_id':'same-id','plans':{'priority':{'slots':[{'load_w':200}]}}}
        self.assertEqual(cached.get(replacement,'ready')['household'][0]['load_w'],200)
        self.assertNotEqual(cached.revision, revision)
        self.assertEqual(first['household'][0]['load_w'],100)
        self.assertIsNone(cached.get(None,'ready'))
        self.assertIsNone(cached.revision)

    def test_failed_build_does_not_publish_a_cache_key(self):
        build = Mock(side_effect=[RuntimeError('synthetic'), {'ready':True}])
        cached = PlanView(build)
        plan = {}
        with self.assertRaises(RuntimeError):
            cached.get(plan,'ready')
        self.assertEqual(cached.get(plan,'ready'),{'ready':True})
        self.assertEqual(build.call_count,2)

    def test_unchanged_plan_reuses_adaptation_and_never_copies_discarded_diagnostics(self):
        class Expensive:
            def __deepcopy__(self,memo):raise AssertionError('discarded planner diagnostics copied')
        plan={'plans':{'priority':{'slots':[{'start':'a','decision':Expensive()}]}}}
        cached=PlanView(display_plan)
        first=cached.get(plan)
        self.assertIs(cached.get(plan),first)
        self.assertIsNot(cached.get(dict(plan)),first)
    def test_all_scenario_facts_remain_and_app_diagnostics_are_not_mutated(self):
        slot = {'start':'time','battery_command':{'mode':'charge'},'decision':{'why':'large diagnostic tree'}}
        plan = {'plans':{key:{'slots':[slot]} for key in ('baseline','priority','cost')},
                'execution_plan':{'plans':{'priority':{'slots':[slot]}}},'battery_execution':{'contract':'preserved'}}
        result = display_plan(plan)
        self.assertIn('decision',plan['plans']['priority']['slots'][0])
        self.assertEqual(result['battery_execution'],plan['battery_execution'])
        for scenario in result['plans'].values():
            self.assertEqual(scenario['slots'],[{'start':'time','battery_command':{'mode':'charge'}}])
        self.assertNotIn('decision',result['execution_plan']['plans']['priority']['slots'][0])
