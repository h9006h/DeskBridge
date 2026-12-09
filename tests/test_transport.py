import base64
import hashlib
import http.client
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import unittest
import uuid
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from transport import Service, Store, safe_name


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

    def test_device_alias_survives_pairing_and_restart(self):
        store = self.service.store
        other = str(uuid.uuid4())
        self.pair(other)
        message = store.send_text(self.device, '原来的聊天记录')
        store.set_device_alias(self.device, '  工作手机 📱  ')
        status, reply = self.request('POST', '/pair', {
            'device': self.device, 'code': store.code, 'name': '手机上报的新名称'
        }, token=False)
        self.assertEqual(status, 200)
        self.assertEqual(reply['token'], self.token)

        again = Store(self.temp.name)
        try:
            names = {row['id']: row['name'] for row in again.devices()}
            self.assertEqual(names, {self.device: '工作手机 📱', other: '测试手机'})
            self.assertEqual(again.message(message['id'], self.device)['text'], '原来的聊天记录')
            with self.assertRaises(ValueError):
                again.set_device_alias(self.device, '字' * 81)
            again.set_device_alias(self.device, ' ')
            names = {row['id']: row['name'] for row in again.devices()}
            self.assertEqual(names[self.device], '手机上报的新名称')
        finally:
            again.db.close()

    def test_unpaired_queue_persists_and_goes_only_to_first_phone(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / '离线文件.txt'
            source.write_bytes(b'offline attachment')
            store = Store(root)
            queued = store.send_text('', '配对前排队')
            file = store.send_file('', source)
            store.db.close()

            store = Store(root)
            try:
                self.assertEqual([row['id'] for row in store.recent_messages('')], [queued['id'], file['id']])
                second = str(uuid.uuid4())
                for device, name in ((self.device, '末尾手机'), (second, '开头手机')):
                    store.pair('127.0.0.1', {'device': device, 'name': name, 'code': store.code})
                self.assertEqual(store.recent_messages(''), [])
                self.assertEqual(store.recent_messages(second), [])
                offline = store.send_text(self.device, '已配对的离线手机')
                late = store.send_file('', source)
                rows = store.messages(self.device)
                self.assertEqual([row['id'] for row in rows], [queued['id'], file['id'], offline['id'], late['id']])
                self.assertEqual(Path(rows[1]['path']).read_bytes(), b'offline attachment')
                self.assertEqual(store.messages(second), [])
            finally:
                store.db.close()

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

    def test_rich_text_survives_retry_and_sync(self):
        text = '第一行\n\n查看详情'
        html = '<p><b>第一行</b></p><p><br></p><p><a href="https://example.com">查看详情</a></p>'
        body = {'id': str(uuid.uuid4()), 'text': text, 'html': html}
        status, receipt = self.request('POST', '/text', body)
        self.assertEqual(status, 200)
        self.assertEqual(self.request('POST', '/text', body), (status, receipt))
        self.service.store.send_text(self.device, text, html)
        plain = self.service.store.send_text(self.device, '旧版正文')
        rows = self.request('GET', '/messages')[1]['messages']
        self.assertEqual([(row['text'], row['html']) for row in rows[:2]], [(text, html)] * 2)
        self.assertEqual(rows[2]['id'], plain['id'])
        self.assertNotIn('html', rows[2])
        self.assertEqual(self.request('POST', '/text', dict(body, html='x' * 65537))[0], 400)

    def test_legacy_history_migrates_without_losing_plain_text(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / 'history.sqlite3'
            old = sqlite3.connect(path)
            with old:
                old.execute('CREATE TABLE devices(id TEXT PRIMARY KEY, name TEXT NOT NULL, '
                            "token TEXT UNIQUE NOT NULL, seen REAL DEFAULT 0, route TEXT DEFAULT '')")
                old.execute('INSERT INTO devices(id,name,token) VALUES (?,?,?)',
                            (self.device, '旧版配对手机', 'test-token'))
                old.execute('CREATE TABLE messages(seq INTEGER PRIMARY KEY, device TEXT, text TEXT)')
                old.execute('INSERT INTO messages VALUES (1, ?, ?)', (self.device, '旧消息\nhttps://example.com'))
            old.close()
            migrated = Store(root)
            try:
                row, = migrated.messages(self.device)
                self.assertEqual(row['text'], '旧消息\nhttps://example.com')
                self.assertEqual(row['html'], '')
                self.assertEqual(migrated.devices()[0]['name'], '旧版配对手机')
                self.assertEqual(migrated.authenticate('test-token', 'ADB'), self.device)
                migrated.set_device_alias(self.device, '迁移后的名称')
                self.assertEqual(migrated.devices()[0]['name'], '迁移后的名称')
            finally:
                migrated.db.close()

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
