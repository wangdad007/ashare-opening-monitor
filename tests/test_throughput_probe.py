"""Offline checks for the bounded external-data probe; no outbound requests."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import urllib.error
import urllib.parse
from unittest.mock import MagicMock, patch

MODULE = Path(__file__).resolve().parent.parent/'scripts'/'kaipanla_throughput.py'
spec = importlib.util.spec_from_file_location('kaipanla_throughput_test_target',MODULE)
probe_module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe_module)


class ThroughputProbeTests(unittest.TestCase):
    def test_percentile_interpolates(self):
        self.assertEqual(probe_module.percentile([4,1,3,2],.5),2.5)
        self.assertEqual(probe_module.percentile([1],.95),1)
        self.assertIsNone(probe_module.percentile([],.95))

    def test_fixed_small_request_budget(self):
        self.assertEqual(sum(count for _,_,count in probe_module.TIERS)+2,152)
        self.assertLessEqual(max(rps for rps,_,_ in probe_module.TIERS),8)
        self.assertLessEqual(max(concurrency for _,concurrency,_ in probe_module.TIERS),8)

    def test_hold_duration_cannot_exceed_one_minute(self):
        with tempfile.TemporaryDirectory() as folder, patch('sys.argv',['probe','--output',str(Path(folder)/'new'),'--hold-rps','8','--hold-seconds','61']), patch('sys.stderr'):
            with self.assertRaises(SystemExit) as exc:
                probe_module.main()
            self.assertEqual(exc.exception.code,2)
            self.assertFalse((Path(folder)/'new').exists())

    def test_cannot_request_higher_rate_than_eight(self):
        with tempfile.TemporaryDirectory() as folder, patch('sys.argv',['probe','--output',str(Path(folder)/'new'),'--hold-rps','100']), patch('sys.stderr'):
            with self.assertRaises(SystemExit) as exc:
                probe_module.main()
            self.assertEqual(exc.exception.code,2)
            self.assertFalse((Path(folder)/'new').exists())

    def test_anonymous_valid_response_no_token_or_cookie(self):
        payload={'errcode':'0','day':'20261127','code':'600000','trend':[['09:30',10,10,100,0],['09:31',10.1,10,200,0]]}
        with tempfile.TemporaryDirectory() as folder:
            probe=probe_module.Probe(Path(folder))
            response=MagicMock()
            response.__enter__.return_value=response
            response.status=200
            response.read.return_value=json.dumps(payload).encode()
            opener=MagicMock();opener.open.return_value=response
            with patch.object(probe_module.urllib.request,'build_opener',return_value=opener):
                result=probe.fetch('600000','offline_test')
            self.assertTrue(result['valid_data'])
            self.assertFalse(probe.stop.is_set())
            request=opener.open.call_args.args[0]
            body=urllib.parse.parse_qs(request.data.decode())
            self.assertNotIn('Token',body)
            self.assertNotIn('UserID',body)
            self.assertNotIn('Cookie',request.headers)
            self.assertNotIn('Authorization',request.headers)
            self.assertEqual(result['trend_field_counts'],[5])
            self.assertEqual(len((Path(folder)/'requests.jsonl').read_text().splitlines()),1)

    def test_rate_limit_stops_without_retry(self):
        with tempfile.TemporaryDirectory() as folder:
            probe=probe_module.Probe(Path(folder))
            opener=MagicMock()
            opener.open.side_effect=urllib.error.HTTPError('https://example.invalid',429,'limited',{'Retry-After':'30'},None)
            with patch.object(probe_module.urllib.request,'build_opener',return_value=opener):
                result=probe.fetch('600000','offline_test')
            self.assertTrue(probe.stop.is_set())
            self.assertFalse(result['valid_data'])
            self.assertEqual(opener.open.call_count,1)
            self.assertEqual(result['http_status'],429)

    def test_business_failure_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            probe=probe_module.Probe(Path(folder))
            response=MagicMock();response.__enter__.return_value=response
            response.status=200;response.read.return_value=b'{"errcode":"401","trend":[]}'
            opener=MagicMock();opener.open.return_value=response
            with patch.object(probe_module.urllib.request,'build_opener',return_value=opener):
                result=probe.fetch('600000','offline_test')
            self.assertTrue(probe.stop.is_set())
            self.assertEqual(result['error'],'business_error')

    def test_empty_response_not_a_success(self):
        with tempfile.TemporaryDirectory() as folder:
            probe=probe_module.Probe(Path(folder))
            response=MagicMock();response.__enter__.return_value=response
            response.status=200;response.read.return_value=b'{"errcode":"0","day":"20261127","trend":[]}'
            opener=MagicMock();opener.open.return_value=response
            with patch.object(probe_module.urllib.request,'build_opener',return_value=opener):
                result=probe.fetch('600000','offline_test')
            self.assertFalse(result['valid_data'])
            self.assertTrue(probe.stop.is_set())


if __name__=='__main__':unittest.main()
