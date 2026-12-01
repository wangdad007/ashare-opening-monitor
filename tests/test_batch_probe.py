import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

path=Path(__file__).resolve().parent.parent/'scripts'/'verify_kaipanla_batches.py'
spec=importlib.util.spec_from_file_location('batch_probe',path)
batch=importlib.util.module_from_spec(spec);spec.loader.exec_module(batch)

class BatchProbeTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.root=Path(self.temp.name)
        self.universe=self.root/'universe.json'
        self.universe.write_text(json.dumps({'complete':True,'source_expected':100,'received':100,'items':[
            {'f12':str(i).zfill(6),'f13':0,'f14':'sample'} for i in range(100)]}))
    def tearDown(self):self.temp.cleanup()
    def response(self,items):
        result=MagicMock();result.__enter__.return_value=result
        result.status=200;result.read.return_value=json.dumps({'errcode':'0','StockList':items}).encode()
        return result
    def test_complete_sample(self):
        data=[{'StockID':str(i).zfill(6),'last_px':1} for i in range(100)]
        with patch.object(batch.urllib.request,'urlopen',return_value=self.response(data)) as http,patch.object(batch.time,'sleep'):
            result=batch.run(self.universe,self.root/'out')
        self.assertEqual(http.call_count,1)
        self.assertEqual(result['tiers'][0]['matched_unique'],100)
        self.assertEqual(result['tiers'][0]['match_rate'],1)
        self.assertIsNone(result['stopped_reason'])
    def test_truncation_stops_further_requests(self):
        data=[{'StockID':str(i).zfill(6),'last_px':1} for i in range(30)]
        with patch.object(batch.urllib.request,'urlopen',return_value=self.response(data)) as http,patch.object(batch.time,'sleep'):
            result=batch.run(self.universe,self.root/'out')
        self.assertEqual(http.call_count,1)
        self.assertIsNotNone(result['stopped_reason'])
        self.assertEqual(result['tiers'][0]['matched_unique'],30)
    def test_duplicate_and_blank_rows_not_counted_as_matches(self):
        data=[{'StockID':str(i).zfill(6),'last_px':1} for i in range(98)]
        data += [{'StockID':'000000','last_px':1},{'StockID':'','last_px':0}]
        with patch.object(batch.urllib.request,'urlopen',return_value=self.response(data)),patch.object(batch.time,'sleep'):
            result=batch.run(self.universe,self.root/'out')
        row=result['tiers'][0]
        self.assertEqual(row['returned_rows'],100)
        self.assertEqual(row['matched_unique'],98)
        self.assertEqual(row['blank_or_missing_code_rows'],1)
        self.assertEqual(row['duplicate_code_rows'],1)

    def test_incomplete_universe_rejected_before_network(self):
        self.universe.write_text('{"complete":false}')
        with patch.object(batch.urllib.request,'urlopen') as http:
            with self.assertRaises(ValueError):batch.run(self.universe,self.root/'out')
            http.assert_not_called()

if __name__=='__main__':unittest.main()
