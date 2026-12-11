"""Outbound, authenticated relay. Beeper credentials never leave this Mac."""
import json
import hashlib
from datetime import datetime, timedelta, timezone
import platform
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from token_store import load_token, save_token, delete_token

CLOUD_SERVICE = b'jp.line-per-sales.cloud'
CONFIG = json.loads((Path(__file__).parent / 'public/cloud-config.json').read_text())


class CloudError(RuntimeError):
    pass


class CloudRelay:
    def __init__(self):
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.credentials = None
        self.session = None
        self.dispatch = None
        self.worker = None
        self.conversation_worker = None
        self.heartbeat = None
        self.push_worker = None
        self.line_push_worker = None
        self.line_events = None
        self.chat_indexes = {}
        self.snapshot_worker = None
        self.published_snapshots = {}
        self.status = {'enabled': False, 'connected': False, 'email': '', 'error': ''}

    def http(self, path, data=None, method='POST', auth=True, headers=None):
        if not path.startswith(('/auth/v1/', '/rest/v1/')) and path!='/functions/v1/line-push':
            raise CloudError('許可されていないクラウド接続先です。')
        request_headers = {'apikey': CONFIG['key'], 'Content-Type': 'application/json', **(headers or {})}
        if auth:
            request_headers['Authorization'] = 'Bearer ' + self.access_token()
        body = None if data is None else json.dumps(data).encode()
        request = Request(CONFIG['url'] + path, data=body, method=method, headers=request_headers)
        try:
            with urlopen(request, timeout=20) as response:
                raw = response.read(250000)
            return json.loads(raw) if raw else None
        except HTTPError as exc:
            # Do not log upstream request bodies, passwords, sessions or conversation content.
            if exc.code in (400, 401, 403) and path.startswith('/auth/v1/'):
                raise CloudError('ログインを確認できません。メール・パスワードとメール確認の完了を確認してください。') from None
            raise CloudError(f'クラウド接続エラー（HTTP {exc.code}）。再接続してください。') from None
        except (URLError, TimeoutError, OSError, ValueError):
            raise CloudError('クラウドに接続できません。インターネット接続を確認してください。') from None

    def access_token(self):
        with self.lock:
            if self.session and self.session['expires_at'] > time.time() + 60:
                return self.session['access_token']
            if not self.credentials:
                raise CloudError('このMacのリモート接続を設定してください。')
            session = self.http('/auth/v1/token?grant_type=refresh_token',
                                {'refresh_token': self.credentials['refresh_token']}, auth=False)
            self.set_session(session)
            return self.session['access_token']

    def set_session(self, session):
        user = session.get('user') or {}
        if user.get('is_anonymous') or not user.get('id') or not session.get('refresh_token'):
            raise CloudError('メールで登録したアカウントでログインしてください。')
        self.session = {**session, 'expires_at': time.time() + session.get('expires_in', 3600)}
        self.credentials.update(refresh_token=session['refresh_token'], user_id=user['id'], email=user.get('email', ''))
        save_token(json.dumps(self.credentials), service=CLOUD_SERVICE)

    def enroll(self, email, password):
        if any(worker and worker.is_alive() for worker in (self.worker, self.heartbeat)):
            raise CloudError('先にこのMacのリモート接続を解除してください。')
        if not isinstance(email, str) or not isinstance(password, str) or len(email) > 320 or len(password) > 1024:
            raise CloudError('ログイン情報を確認してください。')
        session = self.http('/auth/v1/token?grant_type=password', {'email': email, 'password': password}, auth=False)
        with self.lock:
            self.credentials = {'device_id': str(uuid.uuid4())}
            self.set_session(session)
        self.start()
        return self.get_status()

    def restore(self):
        try:
            raw = load_token(service=CLOUD_SERVICE)
            if raw:
                self.credentials = json.loads(raw)
                self.start()
        except Exception:
            self.status['error'] = '保存したリモート接続を復元できません。Mac内の画面で接続し直してください。'

    def start(self):
        self.stop_event.clear()
        self.status.update(enabled=True, connected=False, email=self.credentials.get('email', ''), error='')
        self.heartbeat = threading.Thread(target=self.heartbeats, daemon=True)
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.heartbeat.start()
        self.worker.start()
        self.conversation_worker = threading.Thread(target=self.run, args=(True,), daemon=True)
        self.conversation_worker.start()
        if self.chat_indexes:
            self.snapshot_worker = threading.Thread(target=self.push_chat_snapshots, daemon=True)
            self.snapshot_worker.start()
        self.push_worker=threading.Thread(target=self.push_notifications,daemon=True)
        self.push_worker.start()
        if self.line_events:
            self.line_push_worker=threading.Thread(target=self.push_line_messages,daemon=True)
            self.line_push_worker.start()

    def silenced_line_chats(self):
        silenced = set()
        offset = 0
        while True:
            rows = self.http('/rest/v1/line_chat_preferences'
                             '?select=chat_id&active=eq.true&kind=in.(hide,mute)'
                             f'&order=kind,chat_id&limit=100&offset={offset}', method='GET')
            silenced.update(row['chat_id'] for row in rows)
            if len(rows) < 100:
                return silenced
            offset += len(rows)

    def push_line_messages(self):
        endpoint='/functions/v1/line-push'
        active_since=None
        delivered={}
        while not self.stop_event.is_set():
            now=time.time()
            try:
                if not self.status['connected'] or not self.http(endpoint,{'action':'has'}).get('enabled'):
                    active_since=None
                    delivered.clear()
                elif active_since is None:
                    active_since=now
                else:
                    cutoff=max(active_since, now-120)
                    delivered={event:stamp for event,stamp in delivered.items() if stamp>=cutoff}
                    for event, stamp, sender, preview, chat_type, group in self.line_events(cutoff, self.silenced_line_chats()):
                        if self.stop_event.is_set():
                            return
                        if event in delivered:
                            continue
                        self.http(endpoint,{'action':'publish','kind':'line','event_id':event,'sender':sender,'preview':preview,'chat_type':chat_type,'group':group})
                        delivered[event]=stamp
            except (RuntimeError, ValueError, OSError):
                # Retry on the next pass without interrupting the connector.
                pass
            if self.stop_event.wait(30):
                return


    def push_notifications(self):
        endpoint='/functions/v1/line-push'
        while not self.stop_event.wait(15):
            try:
                if self.status['connected'] and self.dispatch and self.http(endpoint,{'action':'has'}).get('enabled'):
                    offset, events = 0, set()
                    while offset is not None and not self.stop_event.is_set():
                        page=self.dispatch('sales-assist',{'mode':'agenda','offset':offset})
                        for row in page['items']:
                            if row['kind'] in ('today','overdue') and row.get('task'):
                                events.add((row['task']['id'],row['kind']))
                        next_offset=page['next_offset']
                        if next_offset is not None and next_offset<=offset:
                            break
                        offset=next_offset
                    if events and not self.stop_event.is_set():
                        day=datetime.now(timezone(timedelta(hours=9))).date().isoformat()
                        digest=hashlib.sha256(json.dumps([day,sorted(events)]).encode()).hexdigest()
                        self.http(endpoint,{'action':'publish','event_id':digest})
            except Exception:
                # Notification failures must not interrupt LINE or CRM operations.
                pass
            if self.stop_event.wait(285):
                return

    def get_status(self):
        with self.lock:
            return dict(self.status)

    def store_attio(self, result, source):
        """Persist only display fields, under this Mac's authenticated owner."""
        if not self.credentials or self.stop_event.is_set():
            return {'saved':False,'message':'Supabase保存にはMac内の画面でリモート接続へログインしてください。'}
        try:
            if source not in ('deals','companies','people'):
                raise ValueError('source')
            workspace=str(uuid.UUID(result['profile']['workspace_id']))
            records=result.get('deals',[]) if source=='deals' else result['records']
            fields={'name','url','stage_id','stage','stage_since','owner_id','value','currency'} if source=='deals' else {'name','detail','job_title','url'}
            if source=='people':
                fields.update({'emails','phones','description','created_at'})
            self.access_token()
            with self.lock:
                owner=self.credentials['user_id']
            fetched_at=time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime())
            rows=[{'user_id':owner,'workspace_id':workspace,'object_type':source,
                   'record_id':str(uuid.UUID(record['id'])),
                   'data':{key:record[key] for key in fields if key in record},'fetched_at':fetched_at} for record in records]
            if rows:
                self.http('/rest/v1/line_attio_records?on_conflict=user_id,workspace_id,object_type,record_id',rows,
                          headers={'Prefer':'resolution=merge-duplicates,return=minimal'})
            return {'saved':True,'count':len(rows),'fetched_at':fetched_at}
        except Exception:
            return {'saved':False,'message':'Attioの取得は成功しましたがSupabaseへの保存に失敗しました。接続を確認して再取得してください。'}

    def publish_heartbeat(self):
        with self.lock:
            device_id = self.credentials['device_id']
            user_id = self.credentials['user_id']
        result = self.http('/rest/v1/line_remote_devices?on_conflict=id', {
            'id': device_id, 'user_id': user_id, 'name': platform.node()[:100] or 'Mac',
            'capabilities': ['read', 'confirmed-send-v1', 'attio-crm-v1', 'attio-directory-v1', 'attio-contact-v1', 'attio-note-edit-v1', 'sales-assist-v1', 'sales-desk-v1', 'followups-v1', 'paged-line-v1', 'meeting-brief-v1', 'line-list-15-v1', 'later-chats-v1', 'saved-chat-exclusions-v1', 'priority-leads-v1', 'line-groups-v1', 'line-group-tools-v1', 'official-draft-v1', 'official-draft-20-v1', 'official-draft-variants-v1', 'conversation-preview-v1', 'conversation-verify-v1', 'conversation-transcript-v1'],
            'last_seen': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()), 'enabled': True,
        }, headers={'Prefer': 'resolution=merge-duplicates,return=minimal'})
        with self.lock:
            if not self.stop_event.is_set():
                self.status.update(connected=True, error='')
        return result

    def publish_chat_snapshots(self):
        with self.lock:
            credentials = self.credentials
            if not credentials:
                return
            device_id, user_id = credentials['device_id'], credentials['user_id']
        pending = []
        for kind, index in self.chat_indexes.items():
            snapshot = index.latest_metadata()
            if snapshot and self.published_snapshots.get((device_id, kind)) != snapshot[0]:
                pending.append((kind, *snapshot))
        if not pending:
            return

        exclusions = set()
        offset = 0
        while not self.stop_event.is_set():
            preferences = self.http('/rest/v1/line_chat_preferences'
                                    '?select=chat_id&active=eq.true&kind=in.(hide,later,lead)'
                                    f'&order=kind,chat_id&limit=100&offset={offset}', method='GET') or []
            exclusions.update(row['chat_id'] for row in preferences)
            if len(preferences) < 100:
                break
            offset += len(preferences)
        payload = []
        for kind, captured_at, rows in pending:
            prefix = 'group:' if kind == 'group' else ''
            visible = [{'id': row['id'], 'title': str(row['title'])[:200], 'updated': str(row['updated'])[:80]}
                       for row in rows if len(row['id']) <= 512 and prefix+row['id'] not in exclusions][:30]
            payload.append({'device_id':device_id, 'user_id':user_id, 'kind':kind, 'chats':visible,
                            'captured_at':datetime.fromtimestamp(captured_at, timezone.utc).isoformat()})
        if self.stop_event.is_set() or self.credentials is not credentials:
            return
        self.http('/rest/v1/line_chat_snapshots?on_conflict=device_id,kind', payload,
                  headers={'Prefer':'resolution=merge-duplicates,return=minimal'})
        for kind, captured_at, _ in pending:
            self.published_snapshots[(device_id, kind)] = captured_at

    def push_chat_snapshots(self):
        while not self.stop_event.wait(5):
            if self.status['connected']:
                try:
                    self.publish_chat_snapshots()
                except (RuntimeError, ValueError, OSError):
                    pass
                if self.stop_event.wait(10):
                    return

    def heartbeats(self):
        while not self.stop_event.is_set():
            try:
                self.access_token()
                self.publish_heartbeat()
            except Exception as exc:
                with self.lock:
                    self.status.update(connected=False, error=str(exc) if isinstance(exc, CloudError) else 'リモート接続の設定を確認してください。')
            self.stop_event.wait(15)

    def execute_job(self, job):
        action, payload = job.get('action'), job.get('payload')
        if action not in ('chats', 'conversation', 'suggest', 'prepare-send', 'send', 'send-status', 'attio-list', 'attio-linked', 'attio-link', 'attio-unlink', 'attio-create', 'attio-stage', 'attio-task', 'attio-complete','attio-contact','attio-note','sales-assist') or not isinstance(payload, dict):
            raise CloudError('この操作には対応していません。')
        # Do not forward arbitrary URL paths, headers, Beeper tokens or unknown arguments.
        permitted = {'chats': {'query','pins','excluded','count','paged','cursor','saved_exclusions','lead_chat','groups'}, 'conversation': {'chat_id','group','summarize','reply_purpose','preview','verify_chat','transcript_since','transcript_cursor'}, 'suggest': {'chat_id', 'message_id'}, 'prepare-send': {'chat_id','text','conversation_version'}, 'send': {'ticket_id'}, 'send-status': {'ticket_id'}, 'attio-list': {'offset','source'}, 'attio-linked': {'chat_id'}, 'attio-link': {'chat_id','deal_id'}, 'attio-unlink': {'chat_id'}, 'attio-create': {'name','owner_id','stage_id','operation_id','confirmed'}, 'attio-stage': {'deal_id','stage_id','expected_stage_id','operation_id','confirmed'}, 'attio-task': {'deal_id','owner_id','content','deadline','operation_id','confirmed'}, 'attio-complete': {'deal_id','task_id','operation_id','confirmed'}, 'attio-contact': {'chat_id','mode','query','name','person_id','confirmed'}, 'attio-note': {'note_id','person_id','body','title','revision'}, 'sales-assist': {'chat_id','chat_ids','later','mode','style','draft','offset','ticket_id','days','deal_id','owner_id','content','confirmed','history','variants'}}[action]
        if action=='prepare-send' and payload.get('group') is True:
            permitted=permitted|{'group'}
        if set(payload) - permitted or (action in ('prepare-send','send','send-status') and set(payload) != permitted):
            raise CloudError('操作の入力が不正です。')
        if self.stop_event.is_set() or not self.dispatch:
            raise CloudError('Macの接続が停止しています。')
        return self.dispatch(action, payload)

    def run(self, conversation_only=False):
        while not self.stop_event.is_set():
            try:
                if not self.status['connected']:
                    self.stop_event.wait(2)
                    continue
                jobs = self.http('/rest/v1/rpc/line_claim_job', {
                    'p_device_id': self.credentials['device_id'], 'p_conversation_only': conversation_only,
                })
                for job in jobs or []:
                    failed = False
                    try:
                        result = self.execute_job(job)
                    except Exception as exc:
                        failed = True
                        result = {'error': str(exc) if isinstance(exc, (CloudError, RuntimeError)) else 'Mac内の処理に失敗しました。'}
                    if not self.stop_event.is_set():
                        self.http('/rest/v1/rpc/line_finish_job', {
                            'p_job_id': job['id'], 'p_claim_id': job['claim_id'],
                            'p_result': result, 'p_error': failed,
                        })
            except Exception:
                with self.lock:
                    self.status.update(connected=False, error='クラウドへの接続を再試行しています。')
            self.stop_event.wait(0.65 if conversation_only else 3)

    def disconnect(self):
        self.stop_event.set()
        # A request already sent can finish, but its result will never be published after disconnect.
        for worker in (self.heartbeat, self.worker, self.conversation_worker, self.push_worker, self.line_push_worker, self.snapshot_worker):
            if worker:
                worker.join(timeout=1)
        with self.lock:
            if self.credentials:
                device_id = self.credentials['device_id']
                try:
                    self.http('/rest/v1/line_remote_devices?id=eq.' + device_id, method='DELETE')
                except CloudError:
                    # A failed remote delete does not keep this Mac connected; heartbeat expires in 60s.
                    pass
            delete_token(service=CLOUD_SERVICE)
            self.credentials = None
            self.session = None
            self.status = {'enabled': False, 'connected': False, 'email': '', 'error': ''}
        return self.get_status()

    def close(self):
        self.stop_event.set()
