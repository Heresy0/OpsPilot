"""A failed monitoring endpoint alone must not establish a service outage."""
from datetime import datetime,timedelta,timezone
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
from api.auth import Principal
from evidence.contracts import MetricsArgs
from providers.fixtures import ProviderError
from providers.registry import ServiceBinding, ServiceRegistry
from workflow.v2.outcome import only_scrape_failure


class SignalTests(TestCase):
    def test_repeated_scrapes_or_old_worker_values_are_not_independent(self):
        rows={'a':SimpleNamespace(payload={'metric':'worker_up','value':0}),
              'b':SimpleNamespace(payload={'metric':'worker_up','value':0}),
              'c':SimpleNamespace(payload={'metric':'workers_active','value':8}),
              'd':SimpleNamespace(payload={'metric':'request_error_rate','value':1})}
        def limited(ids):
            claim=SimpleNamespace(level='mechanism',refs=[SimpleNamespace(evidence_id=i) for i in ids])
            return only_scrape_failure(claim,rows)
        self.assertTrue(limited('ab'))
        self.assertTrue(limited('abc'))
        self.assertFalse(limited('ad'))
        self.assertFalse(limited('c'))
        rows['a'].payload['metric'] = 'index_worker_up'
        self.assertTrue(limited('ac'))
        self.assertFalse(limited('ad'))

    def test_no_future_or_stale_point_as_current_evidence(self):
        owner=Principal('team','user')
        now=datetime.now(timezone.utc)
        binding=ServiceBinding('team',('user',),'worker','staging','v1',observations={
            'prometheus':{'url':'http://localhost'},
            'metrics':{'worker_up':{'query':'max(up)','unit':'targets','freshness_query':'time()-max(timestamp(up))'}}})
        snapshot=dict(id='test',title='probe',symptoms='failed',service='worker',environment='staging',
            service_version='v1',start=(now-timedelta(minutes=5)).isoformat(),end=(now+timedelta(minutes=15)).isoformat())
        provider=ServiceRegistry([binding]).provider(snapshot,owner)
        scope=provider.ticket().scope
        args=MetricsArgs(start=scope.start,end=scope.end,metrics=['worker_up'])
        result={'status':'success','data':{'resultType':'matrix','result':[{'values':[[now.timestamp(),'0']]}]}}
        fresh={'status':'success','data':{'resultType':'vector','result':[{'value':[now.timestamp(),'3600']}]}}
        with patch.object(provider,'_read',side_effect=[result,fresh]) as read:
            with self.assertRaises(ProviderError) as e:
                provider.query('get_service_metrics',args,scope)
            self.assertEqual(e.exception.code,'METRIC_SAMPLE_STALE')
            self.assertLessEqual(read.call_args_list[0].args[2]['end'],datetime.now(timezone.utc).timestamp())
        for invalid in [None, {'status': 'success', 'data': None}, result]:
            with patch.object(provider, '_read', side_effect=[result, invalid]):
                with self.assertRaises(ProviderError) as e:
                    provider.query('get_service_metrics', args, scope)
                self.assertEqual(e.exception.code, 'METRIC_FRESHNESS_UNKNOWN')
        with patch.object(provider,'_read',return_value={'status':'success','data':{'resultType':'matrix','result':[]}}):
            self.assertEqual(provider.query('get_service_metrics',args,scope),([],False))
