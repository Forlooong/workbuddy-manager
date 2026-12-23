"""Verify large streamed requests against translated dicts and quota middleware. No real credentials."""
import asyncio,os,tempfile,json,sys
from pathlib import Path
import httpx
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

with tempfile.TemporaryDirectory() as tmp:
    d=Path(tmp)
    os.environ.update(WB_DB=str(d/'manager.db'),WB_USERS_FILE=str(d/'users.json'),
        WB_DATA_DIR=tmp,WB_AUTH_DIR=str(d/'auth'),WB_UPSTREAM_CONFIG=str(d/'config.json'),
        WB_GATEWAY_MAX_BODY_MB='32',WB_GATEWAY_RATE_PER_MIN='120',WB_STATIC_DIR=str(d/'static'))
    (d/'users.json').write_text(json.dumps({'secret':'x'*64,'users':[{'username':'admin','role':'admin','pwd_hash':'x'}],'api_keys':[]}))
    from server import config,db,keysvc
    assert config.DB_PATH.parent==d
    db.connect()
    from server.main import app
    from server.routers import anthropic as ant
    key=keysvc.create_key(name='offline-test')['key']
    headers={'x-api-key':key,'anthropic-version':'2023-06-01'}
    count=0
    async def respond(req):
        global count
        assert req.headers['content-type']=='application/json'
        assert json.loads(req.content)==want
        count+=1
        return httpx.Response(200,headers={'Content-Type':'text/event-stream'},content=b'data: {"choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":null}]}\n\ndata: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":1}}\n\ndata: [DONE]\n\n')
    ant.grouppool.upstream_client=lambda *a,**k:httpx.AsyncClient(transport=httpx.MockTransport(respond))
    async def check():
        global want
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://localhost') as c:
            from server.tests.test_gateway_body_limit import _request
            from server.custom import large_payload
            from types import SimpleNamespace
            sample = {'items': ['🙂', 42]}
            state = SimpleNamespace(wb_large_json=True)
            assert large_payload.request_body(sample, state, native=True)['json'] is sample
            assert json.loads(large_payload.request_body(sample, state, native=False)['content']) == sample
            for size in (2**20 - 1, 2**20, 2**20 + 1):
                req = _request(b' ' * (size - 2) + b'{}')
                parsed, error = await ant.gateway._read_json_body(req)
                assert error is None and parsed == {}
                assert getattr(req.state, 'wb_large_json', False) == (size >= 2**20)
            path='/v1/messages'
            for length in [1024,1200000]:
                for trace in [True,False]:
                    db.set_setting('tap_config',{'enabled':trace})
                    body={'system':'中文🧪','model':'deepseek-v4.1-flash','max_tokens':64,'stream':True,'thinking':{'type':'adaptive'},'output_config':{'effort':'high'},'temperature':0.37,
                        'tools':[{'name':'test','input_schema':{'type':'object','properties':{'value':{'type':'string'}}}}],
                        'messages':[{'role':'user','content':[{'type':'text','text':'abc'*(length//3)+'中文🙂'},{'type':'image','source':{'type':'base64','media_type':'image/png','data':'AAAA'}}]},
                        {'role':'assistant','content':[{'type':'thinking','thinking':'test'},{'type':'tool_use','id':'item','name':'test','input':{'value':'测试"🙂'}}]},
                        {'role':'user','content':[{'type':'tool_result','tool_use_id':'item','content':'ok'}]}]}
                    want=ant.to_openai_request(body)
                    want['stream_options']={'include_usage':True}
                    with patch.object(ant.tap_svc,'capture') as cp:
                        r=await c.post(path,json=body,headers=headers)
                        assert r.status_code==200 and 'event: message_stop' in r.text and 'OK' in r.text and 'event: error' not in r.text
                        if trace:
                            assert cp.call_args.kwargs['body']==body and cp.call_args.kwargs['upstream_body']==want
                        else:assert not cp.called
            assert count==4
            for malformed in [b' '*1100000+b'{',b' '*1100000+b'[]', b' '*1100000+b'{"model":"xx"}garbage']:
                r=await c.post(path,headers=headers,content=malformed)
                assert r.status_code==400
            print('PAYLOAD_EQUIVALENCE_OK, tap on/off, SSE, malformed JSON, tools, reasoning, UTF-8 and image blocks')
    asyncio.run(check())
    db._conn.close()
