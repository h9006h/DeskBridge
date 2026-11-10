import base64
import hashlib
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from transport import Service, safe_name


class TransferTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.service = Service(self.temp.name, '127.0.0.1', 0, discover=False)
        self.service.start()
        self.device = str(uuid.uuid4())
        self.token = self.pair(self.device)['token']

    def tearDown(self):
        self.service.close()
        self.service.store.db.close()
        self.temp.cleanup()

    def request(self, method, path, body=None, headers=None, token=True):
        h = dict(headers or {})
        if token:
            h['Authorization'] = 'Bearer ' + self.token
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        c = http.client.HTTPConnection('127.0.0.1', self.service.port, timeout=5)
        c.request(method, path, body=body, headers=h)
        response = c.getresponse()
        data = response.read()
        status = response.status
        c.close()
        return status, json.loads(data) if response.getheader('Content-Type','').startswith('application/json') else data

    def pair(self, device):
        code, body = self.request('POST','/pair', {'device':device,'name':'测试手机','code':self.service.store.code}, token=False)
        self.assertEqual(code,200)
        return body

    def test_pairing_and_authorization(self):
        self.assertEqual(self.request('GET','/messages',token=False)[0],401)
        self.assertEqual(self.request('POST','/pair', {'device':self.device,'code':'not-a-code'}, token=False)[0],401)
        self.assertEqual(self.pair(self.device)['token'],self.token)
        self.assertEqual(self.request('GET','/info',token=False)[1]['server'],self.service.store.id)

    def test_pair_rate_limit(self):
        for _ in range(4):
            self.request('POST','/pair', {'device':self.device,'code':'wrong'}, token=False)
        self.assertEqual(self.request('POST','/pair', {'device':self.device,'code':'wrong'}, token=False)[0],400)

    def test_text_retry_and_device_isolation(self):
        mid = str(uuid.uuid4())
        body = {'id':mid,'text':'中文、换行\nhello <script> 和 emoji 📷'}
        first = self.request('POST','/text',body)
        second = self.request('POST','/text',body)
        self.assertEqual(first,second)
        self.assertEqual(len(self.service.store.messages(self.device)),1)
        other = str(uuid.uuid4())
        other_token = self.pair(other)['token']
        result = self.request('GET','/messages',headers={'Authorization':'Bearer '+other_token},token=False)
        self.assertEqual(result[1]['messages'],[])
        self.assertEqual(self.request('POST','/text',body,headers={'Authorization':'Bearer '+other_token},token=False)[0],401)
        self.assertEqual(self.request('GET','/messages?after='+str(first[1]['seq']))[1]['messages'],[])

    def upload(self, data, mid=None, filename='照片.png', sha=None):
        return self.request('POST','/file',data,{'X-Message-Id':mid or str(uuid.uuid4()),
            'X-Filename':base64.b64encode(filename.encode()).decode(), 'X-Mime':'image/png',
            'X-SHA256':sha or hashlib.sha256(data).hexdigest()})

    def test_binary_original_name_collision_and_dedup(self):
        original = bytes(range(256))*8192
        mid = str(uuid.uuid4())
        a = self.upload(original,mid)
        b = self.upload(original,mid)
        self.assertEqual(a,b)
        self.assertNotIn('path',a[1])
        self.assertEqual(self.request('GET','/file/'+mid)[1],original)
        c = self.upload(b'other',filename='照片.png')
        self.assertNotEqual(a[1]['id'],c[1]['id'])
        self.assertEqual(len(self.service.store.messages(self.device)),2)
        self.assertEqual(list(Path(self.temp.name).rglob('*.part')),[])

    def test_integrity_and_invalid_path(self):
        self.assertEqual(self.upload(b'incomplete',sha='0'*64)[0],400)
        self.assertEqual(len(self.service.store.messages(self.device)),0)
        code, row = self.upload(b'valid',filename='../../CON.txt')
        self.assertEqual(code,200)
        saved = self.service.store.message(row['id'],self.device)
        self.assertTrue(Path(saved['path']).resolve().is_relative_to(Path(self.temp.name).resolve()))
        self.assertNotIn('/',row['name'])
        self.assertEqual(safe_name('CON'),'_CON')
        self.assertEqual(self.request('POST','/text', {'id':str(uuid.uuid4()),'text':'x'*65537})[0],400)

    def test_desktop_to_phone_and_restart(self):
        self.service.store.send_text(self.device,'电脑发往手机')
        source = Path(self.temp.name)/'sample.bin'
        source.write_bytes(b'\x00\xff\n'*30000)
        row = self.service.store.send_file(self.device,source)
        source.unlink()
        rows = self.request('GET','/messages')[1]['messages']
        self.assertEqual([r['direction'] for r in rows],['out','out'])
        self.assertEqual(self.request('GET','/file/'+row['id'])[1],b'\x00\xff\n'*30000)
        from transport import Store
        again = Store(self.temp.name)
        self.assertEqual(again.id,self.service.store.id)
        self.assertEqual(again.devices()[0]['id'],self.device)
        self.assertEqual(len(again.messages(self.device)),2)
        again.db.close()

    def test_pagination_and_route(self):
        for _ in range(15):
            self.service.store.send_text(self.device, '文'*18000)
        status, page = self.request('GET','/messages',headers={'X-Transport':'Wi-Fi'})
        self.assertEqual(status,200)
        self.assertLess(len(page['messages']),15)
        self.assertEqual(self.service.store.devices()[0]['route'],'Wi-Fi')
        rest = self.request('GET','/messages?after='+str(page['messages'][-1]['seq']))[1]
        self.assertEqual(len(page['messages'])+len(rest['messages']),15)

    def test_concurrent_duplicate_upload(self):
        mid = str(uuid.uuid4())
        results = []
        threads = [threading.Thread(target=lambda:results.append(self.upload(b'data'*100000,mid))) for _ in range(3)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual([r[0] for r in results],[200]*3)
        self.assertEqual(len(self.service.store.messages(self.device)),1)
        self.assertEqual(list(Path(self.temp.name).rglob('*.part')),[])

if __name__ == '__main__':
    unittest.main()
