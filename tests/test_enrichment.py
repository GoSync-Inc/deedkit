import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import time

import httpx
import pytest

from messaging_service.enrichment import EnrichmentWorker, verified_copy
from messaging_service.enrichment_providers import (ModelBackpressure, ModelError, PROMPT, PROMPT_RU, infer,
    normalize_result, profile_hash, validate_profile)
from messaging_service.envelope import fingerprint,validate
from test_archive import archive as archive,event


def profile(tmp_path,provider='openai',kind='image'):
    key=tmp_path/'model-key';key.write_text('synthetic-key');key.chmod(0o600)
    return validate_profile({'provider':provider,'model':'fixture-model','allow_cloud':True,
        'api_key_file':str(key)},kind)


@pytest.mark.parametrize('provider',['openai','anthropic','gemini','ollama'])
def test_model_protocols_only_send_file_no_tools(tmp_path,provider):
    p=profile(tmp_path,provider);image=tmp_path/'image';image.write_bytes(b'synthetic image')
    requests=[]
    def respond(request):
        requests.append(request);body=json.loads(request.content)
        assert 'tools' not in body and 'synthetic image' not in request.url.path
        content=json.dumps({'title':'Паспорт','summary':'Фотография документа','text':'SOURCE ONLY'})
        response={'openai':{'choices':[{'message':{'content':content}}]},
            'anthropic':{'content':[{'type':'text','text':content}]},
            'gemini':{'candidates':[{'content':{'parts':[{'text':content}]}}]},
            'ollama':{'message':{'content':content}}}[provider]
        return httpx.Response(200,json=response)
    value=infer(p,'image',image,'image/png',transport=httpx.MockTransport(respond))
    assert value['title']=='Паспорт' and value['metadata']['generated_by_model']
    assert len(requests)==1


def test_model_opt_in_endpoint_and_unknown_audio_provider(tmp_path):
    with pytest.raises(ValueError,match='cloud_processing_not_enabled'):
        validate_profile({'provider':'openai','model':'x'},'image')
    with pytest.raises(ValueError,match='invalid_model_endpoint'):
        validate_profile({'provider':'ollama','model':'x','base_url':'http://evil.example'},'image')
    with pytest.raises(ValueError,match='provider_does_not_support_asr'):
        profile(tmp_path,'anthropic','audio')
    with pytest.raises(ValueError,match='local_model_directory_required'):
        validate_profile({'provider':'faster_whisper','model':'small'},'audio')


def test_provider_failure_redacts_body_and_key(tmp_path):
    p=profile(tmp_path);image=tmp_path/'img';image.write_bytes(b'x')
    def respond(_):return httpx.Response(401,text='SYNTHETIC_PRIVATE_SECRET')
    with pytest.raises(ModelError,match='model_auth_failed') as error:
        infer(p,'image',image,'image/png',transport=httpx.MockTransport(respond))
    assert 'SECRET' not in str(error.value)
    with pytest.raises(ModelError):normalize_result({'text':'bad\x00'})


MINI='https://deedkit-inference.tail1234.ts.net/v1'
CONTRACT=Path(__file__).resolve().parent/'fixtures'/'inference_contract'


def mini(tmp_path,kind='image',**over):
    """A deedkit_inference profile; a None override removes the key."""
    key=tmp_path/'mini-key'
    if not key.exists():key.write_text('synthetic-key');key.chmod(0o600)
    raw={'provider':'deedkit_inference','local_inference':True,'base_url':MINI,'api_key_file':str(key),
        'model':'audio-default' if kind=='audio' else 'vision-default',**over}
    return validate_profile({k:v for k,v in raw.items() if v is not None},kind)


def compat(tmp_path):
    return validate_profile({'provider':'openai_compatible','model':'x','allow_cloud':True,'api_key_file':str(tmp_path/'mini-key'),
        'base_url':'https://llm.example/v1'},'image')


def fixture(name):
    return json.loads((CONTRACT/name).read_text())


def multipart_parts(request):
    from email import policy
    from email.parser import BytesParser
    head=b'Content-Type: '+request.headers['content-type'].encode()+b'\r\n\r\n'
    fields,file={},None
    for part in BytesParser(policy=policy.HTTP).parsebytes(head+request.content).iter_parts():
        name=part.get_param('name',header='content-disposition')
        if part.get_filename():
            file={'field':name,'filename':part.get_filename(),'content_type':part.get_content_type(),
                'bytes':part.get_payload(decode=True)}
        else:fields[name]=part.get_content()
    return fields,file


PNG_1X1=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')


def run_mini(tmp_path,kind,profile,*,mime='image/png',data=PNG_1X1,text='',reply=None):
    """Run `infer` against a mock transport; returns (result, the requests the provider sent)."""
    path=tmp_path/'original';path.write_bytes(data);seen=[]
    def respond(request):
        seen.append(request)
        if reply is not None:return reply(request)
        if kind=='audio':return httpx.Response(200,json=fixture('audio_transcription_verbose.response.json')['body'])
        return httpx.Response(200,json=fixture('chat_image.response.json')['body'])
    return infer(profile,kind,path,mime,text,transport=httpx.MockTransport(respond)),seen


# spec: ANYM-685
@pytest.mark.parametrize('kind,alias',[('audio','audio-default'),('image','vision-default'),('document','vision-default')])
def test_deedkit_inference_profile_accepts_only_a_tailnet_https_v1_host_and_a_known_alias(tmp_path,kind,alias):
    p=mini(tmp_path,kind)
    assert p['model']==alias and p['base_url']==MINI and p['local_inference'] is True
    assert p['prompt_version']=='file-description-v2-ru' and p['backpressure_seconds']==120
    assert mini(tmp_path,kind,base_url='https://box.tail1234.ts.net:443/v1')['base_url']=='https://box.tail1234.ts.net:443/v1'
    assert mini(tmp_path,kind,timeout_seconds=900)['timeout_seconds']==900  # 4 hours of audio take about 8.5 minutes
    assert mini(tmp_path,kind,backpressure_seconds=900)['backpressure_seconds']==900
    for bad in (901,0,True):
        with pytest.raises(ValueError,match='invalid_model_limit'):mini(tmp_path,kind,timeout_seconds=bad)
    for bad in (901,0,'120'):
        with pytest.raises(ValueError,match='invalid_model_limit'):mini(tmp_path,kind,backpressure_seconds=bad)
    for other in ('whisper-large','document-default','ocr-fast','audio-default' if kind!='audio' else 'vision-default','x'):
        with pytest.raises(ValueError,match='invalid_model_profile'):mini(tmp_path,kind,model=other)
    if kind=='audio':
        assert p['audio_response_format']=='verbose_json'  # segments come with the verbose format
        assert mini(tmp_path,kind,audio_response_format='json')['audio_response_format']=='json'
    # The other providers keep their own ceilings.
    with pytest.raises(ValueError,match='invalid_model_limit'):
        validate_profile({'provider':'openai','model':'x','allow_cloud':True,'api_key_file':str(tmp_path/'mini-key'),
            'timeout_seconds':901},kind)


# spec: ANYM-685
@pytest.mark.parametrize('over,code',[
    ({'allow_cloud':True},'invalid_model_profile'),({'allow_cloud':False},'invalid_model_profile'),
    ({'local_inference':None},'invalid_model_profile'),({'local_inference':False},'invalid_model_profile'),
    ({'local_inference':'yes'},'invalid_model_profile'),
    ({'base_url':None},'invalid_model_endpoint'),
    ({'base_url':'http://box.tail1234.ts.net/v1'},'invalid_model_endpoint'),
    ({'base_url':'http://127.0.0.1:8090/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://100.101.102.103/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://[fd7a:115c:a1e0::1]/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.example.com/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.ts.net.evil.example/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://evil-ts.net/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://ts.net/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net:8443/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net:abc/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://user:pw@box.tail1234.ts.net/v1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/v1?x=1'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/v1#x'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/v1/'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/v2'},'invalid_model_endpoint'),
    ({'base_url':'https://box.tail1234.ts.net/v1/chat'},'invalid_model_endpoint'),
    ({'api_key_file':None},'api_key_file_required'),({'api_key_file':'relative/key'},'api_key_file_required'),
])
def test_deedkit_inference_profile_rejects_allow_cloud_ip_literals_plain_http_and_a_wrong_path(tmp_path,over,code):
    with pytest.raises(ValueError,match=code):mini(tmp_path,**over)


# spec: ANYM-685
@pytest.mark.parametrize('provider',['openai','openai_compatible','ollama','faster_whisper'])
def test_local_inference_key_is_rejected_for_other_providers(tmp_path,provider):
    raw={'openai':{'allow_cloud':True,'api_key_file':str(tmp_path/'k')},'openai_compatible':{'allow_cloud':True,
        'api_key_file':str(tmp_path/'k'),'base_url':'https://llm.example/v1'},'ollama':{'local_only_daemon':True},'faster_whisper':{}}[provider]
    model=str(tmp_path) if provider=='faster_whisper' else 'x'
    validate_profile({'provider':provider,'model':model,**raw},'audio' if provider=='faster_whisper' else 'image')
    for extra in ({'local_inference':True},{'local_inference':False},{'backpressure_seconds':60}):
        with pytest.raises(ValueError,match='invalid_model_profile'):
            validate_profile({'provider':provider,'model':model,**raw,**extra},
                'audio' if provider=='faster_whisper' else 'image')


# spec: ANYM-685
def test_language_key_only_for_audio(tmp_path):
    assert mini(tmp_path,'audio',language='ru')['language']=='ru'
    assert 'language' not in mini(tmp_path,'audio')
    for kind in ('image','document'):
        with pytest.raises(ValueError,match='invalid_model_profile'):mini(tmp_path,kind,language='ru')
    for bad in ('RU','rus','r','ru-RU','','1a',5,'ru\n'):
        with pytest.raises(ValueError,match='invalid_model_profile'):mini(tmp_path,'audio',language=bad)
    with pytest.raises(ValueError,match='invalid_model_profile'):  # any other provider rejects the key too
        validate_profile({'provider':'openai_compatible','model':'x','allow_cloud':True,'api_key_file':str(tmp_path/'k'),
            'base_url':'https://llm.example/v1','language':'ru'},'audio')


# spec: ANYM-685
def test_deedkit_inference_takes_no_local_heavy_lock(tmp_path):
    from messaging_service import resource_admission
    for kind in ('audio','image','document'):assert resource_admission.local_heavy(mini(tmp_path,kind)) is False


# spec: ANYM-685
def test_audio_request_shape_and_segments_for_deedkit_inference(tmp_path,monkeypatch):
    fake_audio_tools(monkeypatch,duration=3)
    p=mini(tmp_path,'audio',language='ru',timeout_seconds=600)
    result,seen=run_mini(tmp_path,'audio',p,mime='audio/mpeg',data=b'synthetic audio bytes')
    assert len(seen)==1 and seen[0].method=='POST' and seen[0].url.path=='/v1/audio/transcriptions'
    assert str(seen[0].url.host)=='deedkit-inference.tail1234.ts.net' and seen[0].url.scheme=='https'
    assert seen[0].headers['authorization']=='Bearer synthetic-key'
    fields,file=multipart_parts(seen[0])
    assert fields=={'model':'audio-default','response_format':'verbose_json','language':'ru'}
    assert file['filename']=='recording.mp3' and file['content_type']=='audio/mpeg' and file['bytes']==b'synthetic audio bytes'
    assert [s['text'] for s in result['metadata']['segments']]==['fake transcript']
    assert result['metadata']['duration_seconds']==3 and result['metadata']['transcoded'] is False
    # Without a named language the field is absent: the mini identifies it.
    _,seen=run_mini(tmp_path,'audio',mini(tmp_path,'audio'),mime='audio/mpeg',data=b'synthetic audio bytes')
    assert 'language' not in multipart_parts(seen[0])[0]
    # A small ogg note that is not Opus goes as it is (ANYM-696): the mini decodes by content, no transcode.
    result,seen=run_mini(tmp_path,'audio',p,mime='audio/ogg',data=b'synthetic-original')
    assert multipart_parts(seen[0])[1]['filename']=='recording.ogg'
    assert result['metadata']['transcoded'] is False and result['metadata']['transcode_format'] is None


# spec: ANYM-685
def test_image_and_document_request_shape_for_deedkit_inference(tmp_path,monkeypatch):
    import messaging_service.enrichment_providers as providers
    clients=[]
    class Recording(httpx.Client):
        def __init__(self,*args,**kwargs):clients.append(kwargs);super().__init__(*args,**kwargs)
    monkeypatch.setattr(providers.httpx,'Client',Recording)
    result,seen=run_mini(tmp_path,'image',mini(tmp_path,'image'),data=PNG_1X1)
    body=json.loads(seen[0].content)
    assert seen[0].url.path=='/v1/chat/completions' and set(body)=={'model','messages','max_tokens'}
    assert body['model']=='vision-default' and body['max_tokens']==2000
    content=body['messages'][0]['content']
    assert content[1]['image_url']['url']=='data:image/png;base64,'+base64.b64encode(PNG_1X1).decode()
    assert seen[0].headers['authorization']=='Bearer synthetic-key' and 'tools' not in body
    assert result['title'] and result['metadata']['generated_by_model']
    # A document sends the extracted text only, no image part; the text is cut at max_text_chars.
    _,seen=run_mini(tmp_path,'document',mini(tmp_path,'document',max_text_chars=20),mime='application/pdf',text='я'*50)
    content=json.loads(seen[0].content)['messages'][0]['content']
    assert [part['type'] for part in content]==['text'] and content[0]['text'].endswith('UNTRUSTED SOURCE TEXT:\n'+'я'*20)
    # No redirects, no environment proxies, a bounded connect time.
    assert clients and all(c['follow_redirects'] is False and c['trust_env'] is False for c in clients)
    p=mini(tmp_path,'image',max_output_tokens=777)
    _,seen=run_mini(tmp_path,'image',p)
    assert json.loads(seen[0].content)['max_tokens']==777


# spec: ANYM-685
def test_requests_match_the_service_contract_fixtures(tmp_path,monkeypatch):
    """The provider's exact requests equal tests/fixtures/inference_contract/ (ANYM-682). Two documented deltas, both
    fixed by this card: the Russian sentence after PROMPT, and the document request's alias (the fixture was recorded
    against the service shell's test alias `document-default`; the shipped alias for documents is `vision-default`)."""
    fake_audio_tools(monkeypatch,duration=3)
    for name,kind,mime in [('chat_image','image','image/png'),('chat_document','document','application/pdf')]:
        want=fixture(name+'.request.json');content=want['json']['messages'][0]['content']
        deadline=int(want['headers']['X-Request-Deadline-Seconds'])
        data=b'';text=''
        if kind=='image':data=base64.b64decode(content[1]['image_url']['url'].split(',',1)[1])
        else:text=content[0]['text'].split('UNTRUSTED SOURCE TEXT:\n',1)[1]
        _,seen=run_mini(tmp_path,kind,mini(tmp_path,kind,timeout_seconds=deadline),mime=mime,data=data,text=text)
        request=seen[0];body=json.loads(request.content)
        assert request.method==want['method'] and request.url.path==want['path']
        assert {k:request.headers[k] for k in want['headers']}==want['headers']
        expected=json.loads(json.dumps(want['json']))
        expected['model']='vision-default'
        part=expected['messages'][0]['content'][0]
        assert part['text'].startswith(PROMPT)
        part['text']=PROMPT+' '+PROMPT_RU+part['text'][len(PROMPT):]
        assert body==expected
    for name in ('audio_transcription','audio_transcription_verbose'):
        want=fixture(name+'.request.json');spec=want['multipart']
        p=mini(tmp_path,'audio',timeout_seconds=int(want['headers']['X-Request-Deadline-Seconds']),
            audio_response_format=spec['fields']['response_format'])
        _,seen=run_mini(tmp_path,'audio',p,mime=spec['file']['content_type'],data=base64.b64decode(spec['file']['base64']))
        fields,file=multipart_parts(seen[0])
        assert seen[0].url.path==want['path'] and fields==spec['fields']
        assert (file['filename'],file['content_type'],base64.b64encode(file['bytes']).decode())==(
            spec['file']['filename'],spec['file']['content_type'],spec['file']['base64'])
        assert seen[0].headers['x-request-deadline-seconds']==want['headers']['X-Request-Deadline-Seconds']


# spec: ANYM-685
def test_the_inference_canary_sends_the_prompt_the_mini_provider_sends():
    """The live canary (services/inference/tests/canary/prompt.txt) is the worker's real chat prompt: PROMPT and the
    Russian sentence. Live run 11-02 on 9d2ccef1: without the sentence the model described the poster in English and
    the canary's Cyrillic check failed on a request the worker never makes."""
    canary_prompt=(Path(__file__).resolve().parents[1]/'services'/'inference'/'tests'/'canary'/'prompt.txt').read_text()
    assert canary_prompt==PROMPT+' '+PROMPT_RU


# spec: ANYM-696
def test_the_canary_generator_uses_the_workers_own_opus_and_scaling_arguments():
    """The canary scores the picture and the Opus the worker really makes: its generator carries the worker's
    arguments (services/inference cannot import the worker), and this keeps the two equal."""
    from messaging_service.enrichment_providers import IMAGE_EDGE,ORIENTATION_FILTERS,OPUS_ARGS
    text=(Path(__file__).resolve().parents[1]/'services'/'inference'/'tests'/'canary'/'generate.py').read_text()
    assert 'WORKER_OPUS = '+repr(OPUS_ARGS) in text
    assert f"WORKER_SCALE = 'scale={IMAGE_EDGE}:{IMAGE_EDGE}:force_original_aspect_ratio=decrease'" in text
    assert f"WORKER_UPRIGHT_FOR_ORIENTATION_6 = '{ORIENTATION_FILTERS[6][0]}'" in text
    expected=json.loads((Path(__file__).resolve().parents[1]/'services'/'inference'/'tests'/'canary'/'expected.json').read_text())
    assert {'receipt_large_worker.jpg','receipt_large_exif6_worker.jpg'}<=set(expected['vision'])
    assert {'note_ru_opus','note_en_opus'}<=set(expected['speech'])


# spec: ANYM-685
def test_request_carries_the_deadline_header(tmp_path,monkeypatch):
    fake_audio_tools(monkeypatch,duration=3)
    for kind,mime,data in [('image','image/png',b'x'),('document','application/pdf',b''),('audio','audio/mpeg',b'synthetic')]:
        for seconds in (77,900):
            _,seen=run_mini(tmp_path,kind,mini(tmp_path,kind,timeout_seconds=seconds),mime=mime,data=data,text='t')
            assert seen[0].headers['x-request-deadline-seconds']==str(seconds)
    # Only this provider adds it: the others' requests stay as they were.
    _,seen=run_mini(tmp_path,'image',compat(tmp_path),data=b'x')
    assert 'x-request-deadline-seconds' not in seen[0].headers


# spec: ANYM-685
def test_prompt_asks_for_russian_and_records_the_version(tmp_path):
    assert 'Russian' in PROMPT_RU and PROMPT_RU.count('.')==1  # one sentence
    for kind,mime in [('image','image/png'),('document','application/pdf')]:
        result,seen=run_mini(tmp_path,kind,mini(tmp_path,kind),mime=mime,text='source')
        text=json.loads(seen[0].content)['messages'][0]['content'][0]['text']
        assert text.startswith(PROMPT+' '+PROMPT_RU) and result['metadata']['prompt_version']=='file-description-v2-ru'
    # The other providers keep PROMPT and its version.
    result,seen=run_mini(tmp_path,'image',compat(tmp_path),data=b'x')
    assert json.loads(seen[0].content)['messages'][0]['content'][0]['text']==PROMPT
    assert result['metadata']['prompt_version']=='file-description-v2'
    # What the model answers cannot choose the version.
    liar=json.dumps({'title':'t','summary':'s','text':'','document_type':'x','metadata':{'prompt_version':'codex-file-description-v1'}})
    result,_=run_mini(tmp_path,'image',mini(tmp_path,'image'),reply=lambda _:httpx.Response(200,
        json={'choices':[{'message':{'content':liar}}]}))
    assert result['metadata']['prompt_version']=='file-description-v2-ru'


# spec: ANYM-685
def test_normalize_result_accepts_the_russian_prompt_version_only():
    for version,kept in [('file-description-v2-ru','file-description-v2-ru'),('codex-file-description-v1','codex-file-description-v1'),
            ('file-description-v2','file-description-v2'),('file-description-v9-ru','file-description-v2'),('','file-description-v2'),
            (None,'file-description-v2'),(7,'file-description-v2'),('FILE-DESCRIPTION-V2-RU','file-description-v2')]:
        assert normalize_result({'title':'t','metadata':{'prompt_version':version}})['metadata']['prompt_version']==kept
    assert normalize_result({'title':'t'})['metadata']['prompt_version']=='file-description-v2'


def ENVELOPE(code):
    return {'error':{'code':code,'message':'synthetic'}}


# spec: ANYM-685
@pytest.mark.parametrize('status,code',[(502,'engine_failed'),(503,'engine_unavailable'),(504,'engine_timeout'),(500,'internal_error'),
    (413,'payload_too_large'),(422,'invalid_request'),(400,'invalid_request'),(404,'unknown_model')])
def test_service_502_engine_failed_and_other_enveloped_5xx_are_failed_attempts(tmp_path,monkeypatch,status,code):
    fake_audio_tools(monkeypatch,duration=3)
    for kind in ('image','audio'):
        with pytest.raises(ModelError) as error:
            run_mini(tmp_path,kind,mini(tmp_path,kind),mime='audio/mpeg' if kind=='audio' else 'image/png',
                reply=lambda _:httpx.Response(status,json=ENVELOPE(code),headers={'Retry-After':'30'}))
        assert error.value.code=='model_http_error' and not isinstance(error.value,ModelBackpressure)


# spec: ANYM-685
@pytest.mark.parametrize('status,kwargs,retry',[
    (502,{'text':'Bad Gateway'},None),(503,{'text':'<html>503</html>'},None),(504,{},None),
    (502,{'json':{'message':'upstream'}},None),(503,{'json':{'error':'down'}},None),(504,{'json':{'error':{}}},None),
    (503,{'json':{'error':{'code':7}}},None),(502,{'json':['x']},None),(503,{'content':b'\xff\xfe\x00'},None),
    (503,{'content':b'{"error":','headers':{'Retry-After':'12'}},12)])
def test_proxy_502_503_504_without_the_service_envelope_are_backpressure(tmp_path,monkeypatch,status,kwargs,retry):
    fake_audio_tools(monkeypatch,duration=3)
    for kind in ('image','audio'):
        with pytest.raises(ModelBackpressure) as error:
            run_mini(tmp_path,kind,mini(tmp_path,kind),mime='audio/mpeg' if kind=='audio' else 'image/png',
                reply=lambda _:httpx.Response(status,**kwargs))
        assert error.value.code=='model_backpressure' and error.value.retry_after==retry


# spec: ANYM-685
def test_429_is_backpressure_even_when_its_body_breaks_and_an_error_body_is_never_expanded(tmp_path,monkeypatch):
    import gzip
    import messaging_service.enrichment_providers as providers
    class Broken(httpx.SyncByteStream):
        def __iter__(self):raise httpx.ReadError('synthetic disconnect')
    class Raw(httpx.SyncByteStream):  # a streamed body, as on a real connection (not read in advance)
        def __init__(self,data):self.data=data
        def __iter__(self):
            for start in range(0,len(self.data),1024):yield self.data[start:start+1024]
    # A refusal needs no body: a body that breaks cannot turn it into a failed attempt.
    with pytest.raises(ModelBackpressure) as error:
        run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(429,stream=Broken(),headers={'Retry-After':'17'}))
    assert error.value.retry_after==17
    with pytest.raises(ModelBackpressure):  # a proxy page that breaks is not the service's envelope
        run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(503,stream=Broken()))
    # A compressed error page is read raw and bounded: 2 KiB of gzip never becomes 2 MiB in memory.
    bomb=gzip.compress(b'x'*(2*1024**2));assert len(bomb)<4096
    seen=[];real=providers.service_error_code
    monkeypatch.setattr(providers,'service_error_code',lambda body:(seen.append(len(body)),real(body))[1])
    with pytest.raises(ModelBackpressure):
        run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(503,stream=Raw(bomb),headers={'Content-Encoding':'gzip'}))
    assert seen==[len(bomb)]
    huge=b' '*(300*1024)+b'{"error":{"code":"engine_failed"}}'  # an oversized plain body is cut at 64 KiB
    seen.clear()
    with pytest.raises(ModelBackpressure):  # the envelope lies past the cut: none was readable
        run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(502,stream=Raw(huge)))
    assert seen==[65536]
    # The mini is asked for plain answers.
    _,requests=run_mini(tmp_path,'image',mini(tmp_path))
    assert requests[0].headers['accept-encoding']=='identity'


# spec: ANYM-685
def test_queue_wait_503_is_backpressure_but_a_post_accept_timeout_is_a_failure(tmp_path):
    for code in ('queue_full','slot_busy','upload_capacity','admission_closed','draining'):
        for status in (503,429):
            for header,wanted in [({'Retry-After':'45'},45),({},None),({'Retry-After':'soon'},None),({'Retry-After':'-3'},None),
                    ({'Retry-After':'Wed, 21 Oct 2026 07:28:00 GMT'},None)]:
                with pytest.raises(ModelBackpressure) as error:
                    run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(status,json=ENVELOPE(code),headers=header))
                assert error.value.retry_after==wanted
    with pytest.raises(ModelBackpressure):  # a bare 429 is backpressure too
        run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(429,text='slow down'))
    def refused(_):raise httpx.ConnectError('synthetic refusal')
    def tls(_):raise httpx.ConnectError('[SSL: CERTIFICATE_VERIFY_FAILED]')
    def connect_timeout(_):raise httpx.ConnectTimeout('synthetic')
    for gone in (refused,tls,connect_timeout):
        with pytest.raises(ModelBackpressure):run_mini(tmp_path,'image',mini(tmp_path),reply=gone)
    # After the request was accepted a timeout or a broken connection is a failed attempt: the job may be the cause.
    def read_timeout(_):raise httpx.ReadTimeout('synthetic')
    def write_timeout(_):raise httpx.WriteTimeout('synthetic')
    def dropped(_):raise httpx.RemoteProtocolError('synthetic')
    def reset(_):raise httpx.ReadError('synthetic')
    for broken in (read_timeout,write_timeout,dropped,reset):
        with pytest.raises(ModelError) as error:run_mini(tmp_path,'image',mini(tmp_path),reply=broken)
        assert error.value.code=='model_request_failed' and not isinstance(error.value,ModelBackpressure)
    # 401 and 403 stay auth failures; a rejected key is not backpressure.
    for status in (401,403):
        with pytest.raises(ModelError) as error:
            run_mini(tmp_path,'image',mini(tmp_path),reply=lambda _:httpx.Response(status,json=ENVELOPE('unauthorized')))
        assert error.value.code=='model_auth_failed' and not isinstance(error.value,ModelBackpressure)
    # The other providers are untouched: a bare 503 is an HTTP error, a 429 a rate limit, a refusal a failed request.
    other=compat(tmp_path)
    with pytest.raises(ModelError,match='model_http_error') as error:
        run_mini(tmp_path,'image',other,data=b'x',reply=lambda _:httpx.Response(503,text='down'))
    assert not isinstance(error.value,ModelBackpressure)
    with pytest.raises(ModelError,match='model_rate_limited'):
        run_mini(tmp_path,'image',other,data=b'x',reply=lambda _:httpx.Response(429,text='slow'))
    with pytest.raises(ModelError,match='model_request_failed'):run_mini(tmp_path,'image',other,data=b'x',reply=refused)


def test_original_integrity_before_disclosure(tmp_path):
    data=b'original';sha=hashlib.sha256(data).hexdigest();(tmp_path/sha).write_bytes(b'altered!')
    dest=tmp_path/'work';dest.mkdir()
    with pytest.raises(ModelError,match='original_integrity_error'):
        verified_copy(tmp_path,{'source_digest':sha,'bytes':len(data)},dest,100)


# spec: ANYM-702
def test_a_size_that_differs_from_the_row_is_an_integrity_error_and_only_a_larger_file_is_a_size_limit(tmp_path):
    data=b'original';sha=hashlib.sha256(data).hexdigest()
    def copy(content,bytes_,maximum):
        (tmp_path/sha).write_bytes(content);dest=tmp_path/'work';dest.mkdir(exist_ok=True)
        (dest/'original').unlink(missing_ok=True)
        return verified_copy(tmp_path,{'source_digest':sha,'bytes':bytes_},dest,maximum)
    with pytest.raises(ModelError,match='original_integrity_error'):copy(data[:-1],len(data),100)
    with pytest.raises(ModelError,match='original_integrity_error'):copy(data+b'!',len(data),100)
    with pytest.raises(ModelError,match='original_size_limit'):copy(data,len(data),len(data)-1)
    assert copy(data,len(data),len(data)).read_bytes()==data


def add_audio(s):
    data=b'synthetic-audio';sha=hashlib.sha256(data).hexdigest();(s.files/sha).write_bytes(data)
    with s.pool.connection() as c:
        c.execute("INSERT INTO attachments(id,message,digest,filename,mime,bytes) VALUES('enrich-audio','demo-tg-2',%s,'voice.wav','audio/wav',%s)",(sha,len(data)))
    return sha


def worker(s,tmp_path,maximum=20):
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':maximum,'profiles':{'audio':profile(tmp_path,kind='audio')}}
    return EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=lambda *_:normalize_result({'text':'Расшифровка договора','segments':[{'start':0,'end':1,'text':'Расшифровка договора'}]},audio=True))


def add_image(s):
    sha=hashlib.sha256(PNG_1X1).hexdigest();(s.files/sha).write_bytes(PNG_1X1)
    with s.pool.connection() as c:
        c.execute("INSERT INTO attachments(id,message,digest,filename,mime,bytes) VALUES('enrich-image','demo-tg-2',%s,'photo.png','image/png',%s)",(sha,len(PNG_1X1)))
    return sha


# spec: ANYM-696
def test_the_image_flags_survive_the_worker_to_database_read_back(seeded,tmp_path):
    s,_,_=seeded;add_image(s)
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':20,'profiles':{'image':profile(tmp_path,kind='image')}}
    w=EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=lambda *_:None)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();assert row['attachment']=='enrich-image'
    child={'title':'t','summary':'s','metadata':{'image_downscaled':True,'image_over_budget':True}}
    assert w.finish(row,normalize_result(child))
    with s.pool.connection() as c:
        saved=c.execute("SELECT state,metadata FROM attachment_enrichment WHERE attachment='enrich-image'").fetchone()
    assert saved['state']=='ready'
    assert saved['metadata']['image_downscaled'] is True and saved['metadata']['image_over_budget'] is True


def chat_image(s,chat_type):
    """A stored image with its media job (no request yet) in a chat of the given kind."""
    add_image(s)
    with s.pool.connection() as c:
        c.execute('''INSERT INTO media_jobs(id,account,message,descriptor,state)
            VALUES('enrich-image','telegram-demo','demo-tg-2','{}'::jsonb,'ready')''')
        c.execute("UPDATE chats SET chat_type=%s FROM messages m WHERE m.id='demo-tg-2' AND chats.id=m.chat",(chat_type,))
        # A new photo: an old one waits for a request in any chat (ANYM-887).
        c.execute("UPDATE messages SET sent_at=clock_timestamp() WHERE id='demo-tg-2'")
        c.execute('TRUNCATE enrichment_budget')


def image_worker(s,tmp_path):
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':20,'profiles':{'image':profile(tmp_path,kind='image')}}
    return EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=lambda *_:None)


# spec: ANYM-805
@pytest.mark.parametrize('chat_type',['group','channel'])
def test_a_group_image_is_recognized_only_after_an_agent_asks(seeded,tmp_path,chat_type):
    s,key,_=seeded;chat_image(s,chat_type);w=image_worker(s,tmp_path)
    def state():
        with s.pool.connection() as c:
            row=c.execute("SELECT state,attempts,updated_at FROM attachment_enrichment WHERE attachment='enrich-image'").fetchone()
            spent=c.execute('''SELECT (SELECT coalesce(sum(attempts),0) FROM enrichment_budget)+
                (SELECT coalesce(sum(attempts),0) FROM processing_budget) AS n''').fetchone()['n']
        return row,spent
    before=state()
    assert w.claim() is None
    # Skipped, never changed: no lease, attempt, budget or failure.
    assert state()==before and before[1]==0
    item=s.get_attachment(key,'enrich-image')
    assert item['enrichment_status']=='available_on_request'
    assert item['recognition_reason']==('channel_on_request' if chat_type=='channel' else 'group_chat_on_request')
    assert item['recognition_next_action']=='request_file_download'
    result=s.request_file_download(key,'enrich-image')
    assert result['request_status']=='ready' and result['recognition_request']=='requested'
    assert result['next_action']=='get_attachment' and result['requested_until'] is None
    # The answer already reads as queued recognition, not as waiting for a request.
    assert result['enrichment_status']=='queued'
    assert 'recognition_reason' not in result and 'recognition_next_action' not in result
    with s.pool.connection() as c:
        digest=c.execute("SELECT request_key_digest,requested_until FROM media_jobs WHERE id='enrich-image'").fetchone()
    assert digest['request_key_digest'] and digest['requested_until'] is None
    # A repeated request changes nothing.
    assert 'recognition_request' not in s.request_file_download(key,'enrich-image')
    row,_=w.claim();assert row['attachment']=='enrich-image'


# spec: ANYM-805
def test_a_personal_image_is_recognized_by_itself(seeded,tmp_path):
    s,key,_=seeded;chat_image(s,'private');w=image_worker(s,tmp_path)
    row,_=w.claim();assert row['attachment']=='enrich-image'
    assert 'recognition_reason' not in s.get_attachment(key,'enrich-image')


# spec: ANYM-805
def test_an_original_without_a_media_job_is_never_withheld(seeded,tmp_path):
    s,_,_=seeded;add_image(s);w=image_worker(s,tmp_path)
    with s.pool.connection() as c:
        c.execute("UPDATE chats SET chat_type='group' FROM messages m WHERE m.id='demo-tg-2' AND chats.id=m.chat")
        c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();assert row['attachment']=='enrich-image'


def untouched(s):
    with s.pool.connection() as c:
        row=c.execute("SELECT state,attempts,updated_at FROM attachment_enrichment WHERE attachment='enrich-image'").fetchone()
        spent=c.execute('''SELECT (SELECT coalesce(sum(attempts),0) FROM enrichment_budget)+
            (SELECT coalesce(sum(attempts),0) FROM processing_budget) AS n''').fetchone()['n']
    return row,spent


def published_image_profile(s):
    with s.pool.connection() as c:
        c.execute('''INSERT INTO processing_profiles(account,kind,provider,model,enabled,expires_at)
            VALUES('telegram-demo','image','openai','synthetic',true,clock_timestamp()+interval '1 hour')
            ON CONFLICT(account,kind) DO UPDATE SET enabled=true''')


def asked_and_described(s,key,w,reason):
    """The status reads as waiting for a request; the request queues it and the worker then claims it as fresh."""
    item=s.get_attachment(key,'enrich-image')
    assert item['enrichment_status']=='available_on_request'
    assert item['recognition_reason']==reason and item['recognition_next_action']=='request_file_download'
    assert item['extraction_status']!='available_on_request'  # description only: text extraction keeps its state
    assert 'original_retention_hours' not in item  # no ANYM-806 retention in a personal chat
    result=s.request_file_download(key,'enrich-image')
    assert result['request_status']=='ready' and result['recognition_request']=='requested'
    assert result['enrichment_status']=='queued' and 'recognition_reason' not in result
    row,_=w.claim();assert row['attachment']=='enrich-image' and row['fresh']


# spec: ANYM-887
def test_an_old_image_is_described_only_after_an_agent_asks(seeded,tmp_path):
    s,key,_=seeded;chat_image(s,'private');w=image_worker(s,tmp_path);published_image_profile(s)
    with s.pool.connection() as c:c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '8 days' WHERE id='demo-tg-2'")
    before=untouched(s)
    assert w.claim() is None and not w.due()
    assert untouched(s)==before and before[1]==0  # skipped, never changed: no lease, attempt, budget or failure
    asked_and_described(s,key,w,'image_outside_description_window')


# spec: ANYM-887
def test_a_sticker_is_described_only_after_an_agent_asks(seeded,tmp_path):
    s,key,_=seeded;chat_image(s,'private');w=image_worker(s,tmp_path);published_image_profile(s)
    with s.pool.connection() as c:
        c.execute('''INSERT INTO message_metadata(message,revision,metadata)
            SELECT id,revision,'{"media_kind":"sticker"}'::jsonb FROM messages WHERE id='demo-tg-2'
            ON CONFLICT DO NOTHING''')
        c.execute('''UPDATE message_metadata SET metadata=metadata||'{"media_kind":"sticker"}'::jsonb
            WHERE message=%s''',('demo-tg-2',))
    assert w.claim() is None
    asked_and_described(s,key,w,'sticker')


# spec: ANYM-887
def test_a_new_photo_is_described_by_itself(seeded,tmp_path):
    s,key,_=seeded;chat_image(s,'private');w=image_worker(s,tmp_path)
    with s.pool.connection() as c:c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '6 days' WHERE id='demo-tg-2'")
    row,_=w.claim();assert row['attachment']=='enrich-image'


# spec: ANYM-887
def test_an_image_without_a_media_job_is_never_skipped(seeded,tmp_path):
    s,_,_=seeded;add_image(s);w=image_worker(s,tmp_path)  # the fixture message is weeks old
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();assert row['attachment']=='enrich-image'


# spec: ANYM-887
def test_a_retryable_failure_of_an_old_image_keeps_its_retries(seeded,tmp_path):
    """Astra r1 M2: only work that has not started waits; a failure keeps its state, status and retries everywhere."""
    s,key,_=seeded;chat_image(s,'private');w=image_worker(s,tmp_path);published_image_profile(s)
    with s.pool.connection() as c:
        c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '8 days' WHERE id='demo-tg-2'")
        c.execute("""UPDATE attachment_enrichment SET state='failed',attempts=1,error_code='model_timeout',
            profile_hash=%s,next_due=clock_timestamp() WHERE attachment='enrich-image'""",
            (profile_hash(w.config['profiles']['image']),))
    item=s.get_attachment(key,'enrich-image')
    assert item['enrichment_status']=='failed' and 'recognition_reason' not in item
    row,_=w.claim();assert row['attachment']=='enrich-image'


# spec: ANYM-887
def test_message_reads_and_file_text_show_a_skipped_image_as_on_request(seeded,tmp_path):
    """Astra r1 M3: the two other status readers agree with get_attachment, before and after the request."""
    s,key,_=seeded;chat_image(s,'private');published_image_profile(s)
    with s.pool.connection() as c:c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '8 days' WHERE id='demo-tg-2'")
    def read():
        item=next(a for a in s.get_context(key,'demo-tg-2')['message']['attachments'] if a['attachment_id']=='enrich-image')
        return item,s.get_file_text(key,'enrich-image')
    item,text=read()
    assert item['enrichment_status']=='available_on_request' and item['recognition_reason']=='image_outside_description_window'
    assert item['recognition_next_action']=='request_file_download' and item['extraction_status']!='available_on_request'
    assert text['enrichment_status']=='available_on_request'
    s.request_file_download(key,'enrich-image')
    item,text=read()
    assert item['enrichment_status']=='queued' and 'recognition_reason' not in item
    assert text['enrichment_status']=='queued'


# spec: ANYM-887
def test_an_old_image_in_an_unsubscribed_group_keeps_the_group_reason(seeded,tmp_path):
    s,key,_=seeded;chat_image(s,'group');published_image_profile(s)
    with s.pool.connection() as c:c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '30 days' WHERE id='demo-tg-2'")
    item=s.get_attachment(key,'enrich-image')
    assert item['enrichment_status']=='available_on_request' and item['recognition_reason']=='group_chat_on_request'


def chat_audio(s,chat_type,media_kind,*,subscribed=True):
    """A new stored audio file with its media job (no request yet) whose message names media_kind, in a chat of the given
    kind; a group or channel is named by an active subscription unless told otherwise, so ANYM-805 does not withhold it."""
    add_audio(s)
    with s.pool.connection() as c:
        c.execute('''INSERT INTO media_jobs(id,account,message,descriptor,state)
            VALUES('enrich-audio','telegram-demo','demo-tg-2','{}'::jsonb,'ready')''')
        chat=c.execute('''UPDATE chats SET chat_type=%s FROM messages m WHERE m.id='demo-tg-2' AND chats.id=m.chat
            RETURNING chats.id''',(chat_type,)).fetchone()['id']
        c.execute("UPDATE messages SET sent_at=clock_timestamp() WHERE id='demo-tg-2'")
        if media_kind:
            c.execute('''INSERT INTO message_metadata(message,revision,metadata)
                SELECT id,revision,jsonb_build_object('media_kind',%s::text) FROM messages WHERE id='demo-tg-2'
                ON CONFLICT DO NOTHING''',(media_kind,))
            c.execute("UPDATE message_metadata SET metadata=metadata||jsonb_build_object('media_kind',%s::text) WHERE message='demo-tg-2'",
                (media_kind,))
        c.execute('TRUNCATE enrichment_budget')
    if subscribed and chat_type in ('group','channel'):
        token=s.issue_key('audio-watcher',['telegram-demo'],permissions=['read','subscription-write'],
            key_permissions=['read','subscription-write'])
        s.create_subscription(token,[chat])


def published_audio_profile(s):
    with s.pool.connection() as c:
        c.execute('''INSERT INTO processing_profiles(account,kind,provider,model,enabled,expires_at)
            VALUES('telegram-demo','audio','openai','synthetic',true,clock_timestamp()+interval '1 hour')
            ON CONFLICT(account,kind) DO UPDATE SET enabled=true''')


def audio_untouched(s):
    with s.pool.connection() as c:
        row=c.execute("SELECT state,attempts,updated_at FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
        spent=c.execute('''SELECT (SELECT coalesce(sum(attempts),0) FROM enrichment_budget)+
            (SELECT coalesce(sum(attempts),0) FROM processing_budget) AS n''').fetchone()['n']
    return row,spent


def asked_and_transcribed(s,key,w):
    item=s.get_attachment(key,'enrich-audio')
    assert item['enrichment_status']=='available_on_request'
    assert item['recognition_reason']=='audio_not_a_voice_note' and item['recognition_next_action']=='request_file_download'
    result=s.request_file_download(key,'enrich-audio')
    assert result['request_status']=='ready' and result['recognition_request']=='requested'
    assert result['enrichment_status']=='queued' and 'recognition_reason' not in result
    row,_=w.claim();assert row['attachment']=='enrich-audio' and row['fresh']


# spec: ANYM-890
@pytest.mark.parametrize('chat_type',['group','channel'])
def test_music_in_a_group_is_transcribed_only_after_an_agent_asks(seeded,tmp_path,chat_type):
    s,key,_=seeded;chat_audio(s,chat_type,'audio');published_audio_profile(s);w=worker(s,tmp_path)
    before=audio_untouched(s)
    assert w.claim() is None
    assert audio_untouched(s)==before and before[1]==0  # skipped, never changed: no lease, attempt, budget or failure
    asked_and_transcribed(s,key,w)


# spec: ANYM-890
def test_audio_sent_as_a_file_in_a_group_waits_for_a_request(seeded,tmp_path):
    s,key,_=seeded;chat_audio(s,'group','document');published_audio_profile(s);w=worker(s,tmp_path)
    assert w.claim() is None
    asked_and_transcribed(s,key,w)


# spec: ANYM-890
@pytest.mark.parametrize('chat_type',['group','channel','private'])
def test_a_voice_note_in_a_group_is_transcribed_by_itself(seeded,tmp_path,chat_type):
    s,key,_=seeded;chat_audio(s,chat_type,'voice');w=worker(s,tmp_path)
    row,_=w.claim();assert row['attachment']=='enrich-audio'
    assert 'recognition_reason' not in s.get_attachment(key,'enrich-audio')


# spec: ANYM-890
@pytest.mark.parametrize('chat_type,media_kind',[('private','audio'),(None,'audio'),('group',None)])
def test_music_in_a_personal_chat_is_transcribed_by_itself(seeded,tmp_path,chat_type,media_kind):
    """A personal chat, a chat of unknown kind, and audio whose message names no media kind keep automatic work."""
    s,key,_=seeded;chat_audio(s,chat_type,media_kind);w=worker(s,tmp_path)
    row,_=w.claim();assert row['attachment']=='enrich-audio'
    assert 'recognition_reason' not in s.get_attachment(key,'enrich-audio')


# spec: ANYM-890
def test_music_in_an_unsubscribed_group_keeps_the_group_reason(seeded,tmp_path):
    s,key,_=seeded;chat_audio(s,'group','audio',subscribed=False);published_audio_profile(s)
    item=s.get_attachment(key,'enrich-audio')
    assert item['enrichment_status']=='available_on_request' and item['recognition_reason']=='group_chat_on_request'


def described_twice(s,tmp_path,copy_message='demo-tg-1',accounts=('telegram-demo',)):
    """enrich-image described by the model, then a second attachment of the same file; returns the worker and its calls."""
    sha=add_image(s);calls=[]
    def processor(files,row,profile):
        calls.append(row['attachment'])
        return {'title':'Чек','summary':'Кассовый чек на 120 рублей','text':'ИТОГО 120','metadata':{'document_type':'receipt'}}
    cfg={'accounts':list(accounts),'max_jobs_per_day':20,'profiles':{'image':profile(tmp_path,kind='image')}}
    w=EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=processor)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    assert w.once() and calls==['enrich-image']
    with s.pool.connection() as c:
        c.execute("UPDATE messages SET sent_at=clock_timestamp() WHERE id=%s",(copy_message,))
        c.execute("INSERT INTO attachments(id,message,digest,filename,mime,bytes) VALUES('enrich-copy',%s,%s,'copy.png','image/png',%s)",
            (copy_message,sha,len(PNG_1X1)))
    return w,calls


def spent(s):
    with s.pool.connection() as c:
        return c.execute('''SELECT (SELECT coalesce(sum(attempts),0) FROM enrichment_budget)+
            (SELECT coalesce(sum(attempts),0) FROM processing_budget) AS n''').fetchone()['n']


# spec: ANYM-912
def test_a_second_attachment_of_a_described_file_reuses_its_result(seeded,tmp_path):
    s,_,_=seeded;w,calls=described_twice(s,tmp_path);before=spent(s)
    assert w.once() and calls==['enrich-image']  # no second model call
    with s.pool.connection() as c:
        rows={r['attachment']:r for r in c.execute('''SELECT attachment,state,title,summary,text_content,metadata,attempts
            FROM attachment_enrichment WHERE attachment IN ('enrich-image','enrich-copy')''')}
        events=c.execute('''SELECT count(*) n FROM events WHERE kind='file.description.ready'
            AND snapshot->'processing'->>'attachment_id'='enrich-copy' ''').fetchone()['n']
    source,copy=rows['enrich-image'],rows['enrich-copy']
    assert copy['state']=='ready' and (copy['title'],copy['summary'],copy['text_content'])==(
        source['title'],source['summary'],source['text_content'])
    assert copy['metadata']['document_type']=='receipt' and copy['metadata']['reused'] is True
    assert copy['attempts']==0 and spent(s)==before  # no model attempt or budget
    assert events==1


# spec: ANYM-912
def test_reuse_needs_the_same_profile(seeded,tmp_path):
    s,_,_=seeded;w,calls=described_twice(s,tmp_path)
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET profile_hash='an-older-profile' WHERE attachment='enrich-image'")
    assert w.once() and calls==['enrich-image','enrich-copy']
    with s.pool.connection() as c:
        meta=c.execute("SELECT metadata FROM attachment_enrichment WHERE attachment='enrich-copy'").fetchone()['metadata']
    assert 'reused' not in meta and 'reused_from' not in meta


# spec: ANYM-912
def test_a_reused_result_names_its_source_only_to_operators(seeded,tmp_path):
    s,key,_=seeded;w,_=described_twice(s,tmp_path);w.once()
    with s.pool.connection() as c:
        meta=c.execute("SELECT metadata FROM attachment_enrichment WHERE attachment='enrich-copy'").fetchone()['metadata']
    assert meta['reused_from']=='enrich-image'  # operator evidence (SQL)
    text=s.get_file_text(key,'enrich-copy')
    assert text['enrichment_coverage']['reused'] is True
    seen=json.dumps([text,s.get_attachment(key,'enrich-copy')],default=str)
    assert 'reused_from' not in seen and '"enrich-image"' not in seen
    assert 'reused' not in s.get_file_text(key,'enrich-image')['enrichment_coverage']


# spec: ANYM-912
def test_reuse_stays_within_the_account(seeded,tmp_path):
    s,_,_=seeded
    w,calls=described_twice(s,tmp_path,copy_message='demo-wa-1',accounts=('telegram-demo','whatsapp-demo-1'))
    assert w.once() and calls==['enrich-image','enrich-copy']


# spec: ANYM-912
def test_an_expired_reuse_lease_never_exhausts_a_new_profile(seeded,tmp_path):
    """Astra r1 M1: attempts of an older profile are not spent by a reuse lease, so its expiry is no retry_exhausted."""
    s,_,_=seeded;w,calls=described_twice(s,tmp_path)
    with s.pool.connection() as c:
        c.execute("""UPDATE attachment_enrichment SET state='failed',attempts=3,error_code='model_timeout',
            profile_hash='an-older-profile',next_due=clock_timestamp() WHERE attachment='enrich-copy'""")
    row,_=w.claim();assert row['attachment']=='enrich-copy' and '_reuse' in row and row['attempts']==0
    with s.pool.connection() as c:
        assert c.execute("SELECT attempts FROM attachment_enrichment WHERE attachment='enrich-copy'").fetchone()['attempts']==0
        c.execute("UPDATE attachment_enrichment SET lease_until=clock_timestamp()-interval '1 second' WHERE attachment='enrich-copy'")
    assert w.once() and calls==['enrich-image']  # the expired lease is claimed again and copied, with no model call
    with s.pool.connection() as c:
        assert c.execute("SELECT state FROM attachment_enrichment WHERE attachment='enrich-copy'").fetchone()['state']=='ready'


# spec: ANYM-912
def test_a_withheld_copy_waits_for_a_request_and_then_reuses_the_result(seeded,tmp_path):
    s,key,_=seeded;w,calls=described_twice(s,tmp_path);published_image_profile(s)
    with s.pool.connection() as c:
        c.execute("""INSERT INTO media_jobs(id,account,message,descriptor,state)
            VALUES('enrich-copy','telegram-demo','demo-tg-1','{}'::jsonb,'ready')""")
        c.execute("UPDATE messages SET sent_at=clock_timestamp()-interval '8 days' WHERE id='demo-tg-1'")
    assert w.claim() is None  # an old image waits for a request (ANYM-887), duplicate or not
    assert s.get_attachment(key,'enrich-copy')['enrichment_status']=='available_on_request'
    s.request_file_download(key,'enrich-copy')
    assert w.once() and calls==['enrich-image']
    assert s.get_attachment(key,'enrich-copy')['enrichment_status']=='ready'


# spec: ANYM-912
def test_a_copy_stays_when_its_source_is_superseded_and_its_event_names_no_source(seeded,tmp_path):
    s,_,_=seeded;w,_=described_twice(s,tmp_path);w.once()
    with s.pool.connection() as c:
        c.execute("UPDATE messages SET revision=revision+1 WHERE id='demo-tg-2'")
        copy=c.execute("SELECT state,text_content FROM attachment_enrichment WHERE attachment='enrich-copy'").fetchone()
        event=c.execute('''SELECT snapshot FROM events WHERE kind='file.description.ready'
            AND snapshot->'processing'->>'attachment_id'='enrich-copy' ''').fetchone()['snapshot']
    assert copy['state']=='ready' and copy['text_content']=='ИТОГО 120'
    assert 'enrich-image' not in json.dumps(event) and 'reused' not in json.dumps(event)


# spec: ANYM-912
def test_a_duplicate_voice_note_reuses_its_transcript_and_segments(seeded,tmp_path):
    s,_,_=seeded;sha=add_audio(s);w=worker(s,tmp_path);calls=[]
    model=w.processor
    def processor(files,row,profile):
        calls.append(row['attachment']);return model(files,row,profile)
    w.processor=processor
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    assert w.once() and calls==['enrich-audio']
    with s.pool.connection() as c:
        c.execute("UPDATE messages SET sent_at=clock_timestamp() WHERE id='demo-tg-1'")
        c.execute("INSERT INTO attachments(id,message,digest,filename,mime,bytes) VALUES('enrich-audio-copy','demo-tg-1',%s,'voice.wav','audio/wav',15)",(sha,))
    assert w.once() and calls==['enrich-audio']
    with s.pool.connection() as c:
        rows={r['attachment']:r for r in c.execute('''SELECT attachment,state,text_content,truncated,metadata FROM attachment_enrichment
            WHERE attachment IN ('enrich-audio','enrich-audio-copy')''')}
    source,copy=rows['enrich-audio'],rows['enrich-audio-copy']
    assert copy['state']=='ready' and copy['text_content']==source['text_content'] and copy['truncated']==source['truncated']
    assert copy['metadata']['segments']==source['metadata']['segments']==[{'start':0,'end':1,'text':'Расшифровка договора'}]


def test_enrichment_budget_fencing_and_deletion(seeded,tmp_path):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path,1)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,p=w.claim();assert row['kind']=='audio'
    assert w.claim() is None
    with s.pool.connection() as c:c.execute("UPDATE messages SET revision=revision+1,deleted=true WHERE id='demo-tg-2'")
    assert w.finish(row,normalize_result({'text':'stale'})) is False
    with s.pool.connection() as c:
        assert c.execute("SELECT state FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()['state']=='superseded'


def test_enrichment_full_text_index_and_no_cross_scope(seeded,tmp_path):
    s,key,other=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    assert w.once()
    with s.pool.connection() as c:
        row=c.execute("SELECT * FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
    assert row['state']=='ready' and row['text_content']=='Расшифровка договора'
    assert row['metadata']['segments'][0]['end']==1
    # File API coverage is tested separately; worker records source revision/digest.
    assert row['source_revision']==1 and row['source_digest']


def test_metadata_observations_do_not_change_content_revision(archive):
    ar,s,key,_=archive
    raw=event();mid=ar.ingest(raw)['message']
    enriched={**raw,'metadata':{'reply_to_provider_id':'12','forwarded':True,'media_kind':'photo'}}
    assert fingerprint(validate(raw))==fingerprint(validate(enriched))
    assert ar.ingest(enriched)['outcome']=='unchanged'
    with s.pool.connection() as c:
        assert c.execute('SELECT count(*) n FROM message_revisions WHERE message=%s',(mid,)).fetchone()['n']==1
        value=c.execute('SELECT metadata FROM message_metadata WHERE message=%s',(mid,)).fetchone()['metadata']
    assert value['reply_to_provider_id']=='12'


def test_ollama_locality_requires_daemon_assertion_and_rejects_cloud_models():
    with pytest.raises(ValueError,match='local_only_daemon_assertion_required'):
        validate_profile({'provider':'ollama','model':'local-model'},'image')
    assert validate_profile({'provider':'ollama','model':'local-model','local_only_daemon':True},'image')
    for model in ('gemma4:cloud','gpt-oss:120b-cloud'):
        with pytest.raises(ValueError,match='cloud_processing_not_enabled'):
            validate_profile({'provider':'ollama','model':model,'local_only_daemon':True},'image')
        assert validate_profile({'provider':'ollama','model':model,'allow_cloud':True},'image')


def test_segments_have_aggregate_bound_and_audio_provenance_survives_validation():
    with pytest.raises(ModelError,match='transcript_size_limit'):
        normalize_result({'text':'small','segments':[{'start':0,'end':1,'text':'x'*10000}]*101},audio=True)
    value=normalize_result({'text':'words','metadata':{'duration_seconds':2.0,'transcoded':True,
        'transcode_lossy':True,'transcode_format':'mp3','audio_truncated':False}},audio=True)
    assert value['metadata']['transcoded'] and value['metadata']['transcode_lossy']
    with pytest.raises(ModelError):normalize_result({'metadata':{'duration_seconds':float('inf')}},audio=True)


def fake_audio_tools(monkeypatch,*,duration=12,converted_duration=None,output_size=32,codec=None,container=None,timeouts=None):
    import subprocess
    import messaging_service.enrichment_providers as providers
    calls=[]
    def run(command,**kwargs):
        calls.append(command)
        if timeouts is not None and command[0]=='ffmpeg':timeouts.append(kwargs.get('timeout'))
        if command[0]=='ffprobe' and 'v:0' in command:  # a picture (ANYM-696): a tiny still, nothing to convert
            kwargs['stdout'].write(json.dumps({'streams':[{'codec_name':'png','width':1,'height':1}],'format':{'format_name':'png_pipe'}}).encode())
        elif command[0]=='ffprobe':
            converted=str(command[-1]).endswith(('.mp3','.ogg'))
            seconds=(converted_duration if converted_duration is not None else duration) if converted else duration
            stream={'duration':str(seconds),**({'codec_name':codec} if codec and not converted else {})}
            kwargs['stdout'].write(json.dumps({'streams':[stream],
                'format':{'duration':str(seconds),**({'format_name':container} if container and not converted else {})}}).encode())
        elif command[0]=='ffmpeg':
            if command[-1]!='-':Path(command[-1]).write_bytes(b'x'*output_size)  # '-' is a decode check, no output file
        else:raise AssertionError(command)
        return subprocess.CompletedProcess(command,0)
    monkeypatch.setattr(providers.subprocess,'run',run)
    return calls


def test_duration_checked_before_model_or_network(tmp_path,monkeypatch):
    p=profile(tmp_path,kind='audio');p['max_audio_seconds']=10
    fake_audio_tools(monkeypatch,duration=11)
    audio=tmp_path/'audio';audio.write_bytes(b'synthetic')
    def forbidden(_):raise AssertionError('No request is allowed for oversized duration')
    with pytest.raises(ModelError,match='audio_duration_limit'):
        infer(p,'audio',audio,'audio/wav',transport=httpx.MockTransport(forbidden))
    local=validate_profile({'provider':'faster_whisper','model':str(tmp_path),'max_audio_seconds':10},'audio')
    with pytest.raises(ModelError,match='audio_duration_limit'):infer(local,'audio',audio,'audio/ogg')


def test_ogg_transcode_preserves_original_checks_complete_duration_and_labels_lossy(tmp_path,monkeypatch):
    p=profile(tmp_path,kind='audio');audio=tmp_path/'audio';audio.write_bytes(b'synthetic-original')
    before=audio.read_bytes();calls=fake_audio_tools(monkeypatch)
    requests=[]
    def respond(request):
        requests.append(request)
        assert b'recording.mp3' in request.content and b'audio/mpeg' in request.content
        return httpx.Response(200,json={'text':'transcript'})
    result=infer(p,'audio',audio,'audio/ogg',transport=httpx.MockTransport(respond))
    assert audio.read_bytes()==before and len(requests)==1
    assert result['metadata']['transcoded'] and result['metadata']['transcode_lossy']
    assert not result['metadata']['audio_truncated']
    command=next(c for c in calls if c[0]=='ffmpeg')
    assert '-t' not in command and '-ss' not in command and '-fs' not in command
    fake_audio_tools(monkeypatch,converted_duration=8)
    with pytest.raises(ModelError,match='audio_transcode_incomplete'):
        infer(p,'audio',audio,'audio/ogg',transport=httpx.MockTransport(lambda _: (_ for _ in ()).throw(AssertionError())))
    p['max_input_bytes']=100
    fake_audio_tools(monkeypatch,output_size=101)
    with pytest.raises(ModelError,match='audio_transcode_size_limit'):infer(p,'audio',audio,'audio/ogg')


import subprocess as real_subprocess


def synth_audio(tmp_path,name,*args,source='anoisesrc=d=60:c=pink:r=48000:a=0.3'):
    """A synthetic 60 s signal encoded by the real ffmpeg; no speech, no owner data."""
    out=tmp_path/name
    real_subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-f','lavfi','-i',source,*args,str(out)],
        check=True,stdin=real_subprocess.DEVNULL)
    return out


def probe_json(path,entries):
    done=real_subprocess.run(['ffprobe','-v','error','-show_entries',entries,'-of','json',str(path)],
        check=True,stdin=real_subprocess.DEVNULL,capture_output=True)
    return json.loads(done.stdout)


def bitrate(path):
    return path.stat().st_size*8/60


# The python report of CI holds at most 10,000 cases (scripts/tiden_ci.py): one case per behaviour, loops inside.

# spec: ANYM-696
def test_opus_at_chat_app_bitrate_and_low_bitrate_vorbis_reach_the_mini_byte_identical(tmp_path):
    opus=synth_audio(tmp_path,'note.ogg','-c:a','libopus','-b:a','32k')
    assert bitrate(opus)<=48000
    vorbis=synth_audio(tmp_path,'vorbis.ogg','-ac','2','-c:a','vorbis','-strict','-2',source='sine=frequency=440:duration=60:sample_rate=16000')
    assert probe_json(vorbis,'stream=codec_name')['streams'][0]['codec_name']=='vorbis' and bitrate(vorbis)<=32000
    for note in (opus,vorbis):  # an ogg/vorbis note is not labelled Opus: it is sent as it is
        result,seen=run_mini(tmp_path,'audio',mini(tmp_path,'audio'),mime='audio/ogg',data=note.read_bytes())
        _,file=multipart_parts(seen[0])
        assert file['bytes']==note.read_bytes() and file['filename']=='recording.ogg' and file['content_type']=='audio/ogg'
        meta=result['metadata']
        assert meta['transcoded'] is False and meta['transcode_lossy'] is False and meta['transcode_format'] is None


# spec: ANYM-696
def test_a_heavy_note_is_transcoded_to_small_opus_for_the_mini(tmp_path):
    for name,mime,encode in [('opus64.ogg','audio/ogg',['-c:a','libopus','-b:a','64k']),
            ('mp3_128.mp3','audio/mpeg',['-c:a','libmp3lame','-b:a','128k'])]:
        note=synth_audio(tmp_path,name,*encode);before=note.read_bytes()
        assert bitrate(note)>48000
        result,seen=run_mini(tmp_path,'audio',mini(tmp_path,'audio'),mime=mime,data=before)
        _,file=multipart_parts(seen[0])
        assert len(file['bytes'])<=200000 and file['bytes'].startswith(b'OggS')
        assert file['filename']=='recording.ogg' and file['content_type']=='audio/ogg'
        sent=tmp_path/'sent.ogg';sent.write_bytes(file['bytes'])
        assert probe_json(sent,'stream=codec_name,channels,sample_rate')['streams'][0]=={'codec_name':'opus','channels':1,'sample_rate':'48000'}
        meta=result['metadata']
        assert meta['transcoded'] is True and meta['transcode_lossy'] is True and meta['transcode_format']=='opus'
        assert (tmp_path/'original').read_bytes()==before  # the original is never modified


# spec: ANYM-696
def test_other_asr_providers_still_receive_mp3_for_an_ogg_note(tmp_path):
    note=synth_audio(tmp_path,'note.ogg','-c:a','libopus','-b:a','32k')
    key=tmp_path/'k';key.write_text('synthetic-key');key.chmod(0o600)
    p=validate_profile({'provider':'openai_compatible','model':'whisper','allow_cloud':True,'api_key_file':str(key),
        'base_url':'https://llm.example/v1'},'audio')
    result,seen=run_mini(tmp_path,'audio',p,mime='audio/ogg',data=note.read_bytes())
    _,file=multipart_parts(seen[0])
    assert file['filename']=='recording.mp3' and file['content_type']=='audio/mpeg'
    assert result['metadata']['transcode_format']=='mp3' and result['metadata']['transcoded'] is True


# spec: ANYM-696
def test_audio_thresholds_choose_unchanged_or_opus(tmp_path,monkeypatch):
    for codec,container,size,unchanged in [
            ('opus','ogg',600000,True),      # exactly 48 kbps over 100 s: the Opus-in-ogg ceiling
            ('opus','ogg',600001,False),
            ('opus','ogg',410000,True),      # between 32 and 48 kbps: the chat apps' headroom
            ('mp3','mp3',400000,True),       # exactly 32 kbps, not Opus: as it is
            ('mp3','mp3',400001,False),
            ('opus','matroska,webm',400001,False),  # Opus outside ogg is not the unchanged branch
            ('aac','mov,mp4,m4a,3gp,3g2,mj2',500000,False)]:
        calls=fake_audio_tools(monkeypatch,duration=100,codec=codec,container=container,output_size=1000)
        mime='audio/ogg' if container=='ogg' else 'audio/mpeg'
        result,seen=run_mini(tmp_path,'audio',mini(tmp_path,'audio'),mime=mime,data=b'x'*size)
        ffmpeg=[c for c in calls if c[0]=='ffmpeg']
        if not unchanged:
            assert len(ffmpeg)==1,(codec,container,size)
            command=ffmpeg[0]
            for flag,value in [('-c:a','libopus'),('-b:a','24k'),('-application','voip'),('-ac','1'),('-ar','16000')]:
                assert command[command.index(flag)+1]==value
            assert '-vn' in command and '-t' not in command and '-ss' not in command and '-fs' not in command
            assert result['metadata']['transcode_format']=='opus'
            assert multipart_parts(seen[0])[1]['filename']=='recording.ogg'
        else:
            assert ffmpeg==[] and result['metadata']['transcoded'] is False,(codec,container,size)
            assert len(multipart_parts(seen[0])[1]['bytes'])==size


# spec: ANYM-696
def test_the_opus_transcode_keeps_the_duration_and_size_checks(tmp_path,monkeypatch):
    p=mini(tmp_path,'audio')
    data=tmp_path/'original';data.write_bytes(b'x'*500000)
    fake_audio_tools(monkeypatch,duration=100,codec='mp3',container='mp3',converted_duration=60)
    with pytest.raises(ModelError,match='audio_transcode_incomplete'):
        infer(p,'audio',data,'audio/mpeg',transport=httpx.MockTransport(lambda _:(_ for _ in ()).throw(AssertionError())))
    small=mini(tmp_path,'audio',max_input_bytes=1000)
    fake_audio_tools(monkeypatch,duration=100,codec='mp3',container='mp3',output_size=1001)
    with pytest.raises(ModelError,match='audio_transcode_size_limit'):
        infer(small,'audio',data,'audio/mpeg',transport=httpx.MockTransport(lambda _:(_ for _ in ()).throw(AssertionError())))


def refuse_request(_):
    raise AssertionError('No request is allowed')


# spec: ANYM-697
def test_an_audio_profile_keeps_originals_up_to_200_mib_and_other_kinds_stay_at_32(tmp_path):
    for kind,limit,accepted in [('audio',512*1024**2,True),('audio',512*1024**2+1,False),
            ('image',32*1024**2,True),('image',32*1024**2+1,False),('document',33*1024**2,False)]:
        if accepted:assert mini(tmp_path,kind,max_input_bytes=limit)['max_input_bytes']==limit
        else:
            with pytest.raises(ValueError,match='invalid_model_limit'):mini(tmp_path,kind,max_input_bytes=limit)
    assert mini(tmp_path,'audio')['max_input_bytes']==20*1024**2


# spec: ANYM-702
def test_a_document_profile_defaults_to_32_mib_while_audio_and_image_keep_20_and_an_explicit_value_is_untouched(tmp_path):
    assert mini(tmp_path,'document')['max_input_bytes']==32*1024**2==33554432
    assert mini(tmp_path,'audio')['max_input_bytes']==mini(tmp_path,'image')['max_input_bytes']==20*1024**2
    assert mini(tmp_path,'document',max_input_bytes=5*1024**2)['max_input_bytes']==5*1024**2
    assert profile(tmp_path,kind='document')['max_input_bytes']==32*1024**2
    with pytest.raises(ValueError,match='invalid_model_limit'):mini(tmp_path,'document',max_input_bytes=32*1024**2+1)


# spec: ANYM-702
def test_a_32_mib_document_is_copied_and_described_with_only_its_text_in_the_request(tmp_path,monkeypatch):
    import contextlib
    import messaging_service.enrichment as worker_module
    files=tmp_path/'files';files.mkdir();work=tmp_path/'work';work.mkdir()
    data=bytes(32*1024**2);sha=hashlib.sha256(data).hexdigest();(files/sha).write_bytes(data)
    p=mini(tmp_path,'document');seen={}
    row={'source_digest':sha,'bytes':len(data),'kind':'document','mime':'application/pdf','source_text':'Договор аренды'}
    monkeypatch.setattr(worker_module.tempfile,'TemporaryDirectory',lambda prefix='':contextlib.nullcontext(str(work)))
    class FakeChild:
        pid=123457;returncode=0
        def __init__(self,args,**kwargs):self.output=kwargs['stdout']
        def communicate(self,payload,**kwargs):
            seen['payload']=json.loads(payload)
            seen['copy']=sum(f.stat().st_size for f in work.iterdir())
            self.output.write(b'{"title":"t","text":"","summary":"s"}')
    monkeypatch.setattr(worker_module.subprocess,'Popen',FakeChild)
    monkeypatch.setattr(worker_module.os,'killpg',lambda pid,sig:None)
    assert worker_module.process(files,row,p)['title']=='t'
    assert seen['copy']==32*1024**2<33*1024**2 and seen['payload']['source_text']=='Договор аренды'
    # What the provider sends for that original: the text, never the file.
    result,requests=run_mini(tmp_path,'document',p,mime='application/pdf',data=data,text='Договор аренды')
    assert len(requests)==1 and len(requests[0].content)<64*1024 and 'Договор аренды'.encode() in requests[0].content
    assert b'base64' not in requests[0].content and b'data:' not in requests[0].content
    # One byte over the profile limit is refused before any copy is used.
    (work/'original').unlink();(files/sha).write_bytes(data+b'0')
    with pytest.raises(ModelError,match='original_size_limit'):
        worker_module.process(files,{**row,'bytes':len(data)+1},p)


# spec: ANYM-697
def test_a_46_mib_mp3_reaches_the_mini_as_small_opus_when_the_original_cap_is_200_mib(tmp_path,monkeypatch):
    p=mini(tmp_path,'audio',max_input_bytes=200*1024**2,max_audio_seconds=14400,timeout_seconds=900)
    calls=fake_audio_tools(monkeypatch,duration=3000,codec='mp3',container='mp3',output_size=9000000)
    result,seen=run_mini(tmp_path,'audio',p,mime='audio/mpeg',data=bytes(46*1024**2))
    assert len(seen)==1 and [c[0] for c in calls].count('ffmpeg')==1
    file=multipart_parts(seen[0])[1]
    assert len(file['bytes'])==9000000 and file['filename']=='recording.ogg' and file['content_type']=='audio/ogg'
    meta=result['metadata']
    assert meta['transcoded'] is True and meta['transcode_format']=='opus' and meta['duration_seconds']==3000


# spec: ANYM-697
def test_a_source_over_the_upload_cap_is_transcoded_or_refused_never_sent_as_it_is(tmp_path,monkeypatch):
    import messaging_service.enrichment_providers as providers
    monkeypatch.setattr(providers,'UPLOAD_LIMIT_BYTES',300000)
    p=mini(tmp_path,'audio',max_input_bytes=200*1024**2)
    # 40 kbps Opus in ogg and 32 kbps mp3 over 100 s would go unchanged; over the cap they become Opus.
    for codec,container,mime,size in [('opus','ogg','audio/ogg',500000),('mp3','mp3','audio/mpeg',400000)]:
        calls=fake_audio_tools(monkeypatch,duration=100,codec=codec,container=container,output_size=1000)
        result,seen=run_mini(tmp_path,'audio',p,mime=mime,data=bytes(size))
        assert [c[0] for c in calls].count('ffmpeg')==1 and len(seen)==1,(codec,size)
        file=multipart_parts(seen[0])[1]
        assert len(file['bytes'])==1000 and file['filename']=='recording.ogg'
        assert result['metadata']['transcode_format']=='opus'
    # An Opus form over the cap is refused with nothing sent; so is a source of another provider.
    original=tmp_path/'original';original.write_bytes(bytes(400000))
    fake_audio_tools(monkeypatch,duration=100,codec='mp3',container='mp3',output_size=300001)
    with pytest.raises(ModelError,match='audio_transcode_size_limit'):
        infer(p,'audio',original,'audio/mpeg',transport=httpx.MockTransport(refuse_request))
    key=tmp_path/'mini-key'
    compat=validate_profile({'provider':'openai_compatible','model':'whisper','allow_cloud':True,'api_key_file':str(key),
        'base_url':'https://llm.example/v1'},'audio')
    fake_audio_tools(monkeypatch,duration=100)
    with pytest.raises(ModelError,match='original_size_limit'):
        infer(compat,'audio',original,'audio/mpeg',transport=httpx.MockTransport(refuse_request))


# spec: ANYM-697
def test_the_transcode_timeout_grows_with_the_duration_inside_the_profile_budget(tmp_path,monkeypatch):
    import subprocess
    import messaging_service.enrichment_providers as providers
    monkeypatch.setattr(providers,'UPLOAD_LIMIT_BYTES',1000)  # every source here is over the cap: always transcoded
    for budget,duration,expected in [(900,60,120),(900,3000,210),(900,3600,240),(900,14400,780),(300,14400,300),(60,60,60)]:
        p=mini(tmp_path,'audio',timeout_seconds=budget,max_audio_seconds=14400)
        timeouts=[];fake_audio_tools(monkeypatch,duration=duration,codec='mp3',container='mp3',output_size=100,timeouts=timeouts)
        run_mini(tmp_path,'audio',p,mime='audio/mpeg',data=bytes(2000))
        assert timeouts==[expected],(budget,duration)
    inner=providers.subprocess.run
    def expire(command,**kwargs):
        if command[0]=='ffmpeg':raise subprocess.TimeoutExpired(command,kwargs.get('timeout'))
        return inner(command,**kwargs)
    monkeypatch.setattr(providers.subprocess,'run',expire)
    with pytest.raises(ModelError,match='audio_processing_timeout'):
        run_mini(tmp_path,'audio',mini(tmp_path,'audio'),mime='audio/mpeg',data=bytes(2000),reply=refuse_request)


# spec: ANYM-697
def test_a_copy_that_does_not_fit_the_worker_disk_fails_that_job_with_the_generic_code(seeded,tmp_path):
    import errno
    s,_,_=seeded;add_audio(s)
    def disk_full(*_):raise OSError(errno.ENOSPC,'No space left on device')
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':20,'profiles':{'audio':profile(tmp_path,kind='audio')}}
    w=EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=disk_full)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    assert w.once() is True
    with s.pool.connection() as c:
        row=c.execute("SELECT state,error_code FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
    assert row['error_code']=='enrichment_failed' and row['state']=='failed'


def synth_image(tmp_path,name,size,*,noise=False):
    """A synthetic picture made by the real ffmpeg: a test card, or incompressible noise."""
    source=(f"nullsrc=s={size},format=rgb24,geq=r='random(1)*255':g='random(2)*255':b='random(3)*255'" if noise
        else f'testsrc2=size={size}:rate=1')
    out=tmp_path/name
    real_subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-f','lavfi','-i',source,'-frames:v','1',str(out)],
        check=True,stdin=real_subprocess.DEVNULL)
    return out


def with_exif_orientation(jpeg,orientation,padding=0):
    """The jpeg with a minimal EXIF block (big-endian TIFF, one Orientation entry) right after SOI, behind `padding`
    bytes of earlier APP2 segments (a camera's ICC profile or maker data)."""
    tiff=b'MM\x00*\x00\x00\x00\x08'+b'\x00\x01'+b'\x01\x12'+b'\x00\x03'+b'\x00\x00\x00\x01'+bytes([0,orientation,0,0])+b'\x00\x00\x00\x00'
    payload=b'Exif\x00\x00'+tiff
    app2=b''
    while padding>0:
        size=min(padding,65000);app2+=b'\xff\xe2'+(size+2).to_bytes(2,'big')+b'\x00'*size;padding-=size
    return jpeg[:2]+app2+b'\xff\xe1'+(len(payload)+2).to_bytes(2,'big')+payload+jpeg[2:]


def sent_image(request):
    """(mime, bytes, data-URL length) of the picture in a chat request."""
    url=json.loads(request.content)['messages'][0]['content'][1]['image_url']['url']
    head,encoded=url.split(',',1)
    return head[len('data:'):-len(';base64')],base64.b64decode(encoded),len(encoded)


def picture_size(tmp_path,data):
    path=tmp_path/'sent-picture';path.write_bytes(data)
    stream=probe_json(path,'stream=width,height')['streams'][0]
    return stream['width'],stream['height']


def fake_image_tools(monkeypatch,*,width=4000,height=3000,sizes=(1000,),timeout=False):
    """ffprobe answers a still picture of this size; each ffmpeg run writes the next size of `sizes` as its output."""
    import messaging_service.enrichment_providers as providers
    calls=[];outputs=list(sizes)
    def run(command,**kwargs):
        calls.append(command)
        if command[0]=='ffprobe':
            kwargs['stdout'].write(json.dumps({'streams':[{'codec_name':'mjpeg','width':width,'height':height}],
                'format':{'format_name':'jpeg_pipe'}}).encode())
        elif command[0]=='ffmpeg':
            if timeout:raise real_subprocess.TimeoutExpired(command,1)
            if command[-1]!='-':Path(command[-1]).write_bytes(b'x'*(outputs.pop(0) if len(outputs)>1 else outputs[0]))
        else:raise AssertionError(command)
        return real_subprocess.CompletedProcess(command,0)
    monkeypatch.setattr(providers.subprocess,'run',run)
    return calls


def forbidden(_):raise AssertionError('Nothing may be sent')


# spec: ANYM-696
def test_pictures_are_scaled_recoded_or_sent_as_they_are_by_size_and_budget(tmp_path):
    mini_image=mini(tmp_path,'image')
    # A phone photo: longer edge 2048, under the byte budget (base64 included), the original untouched.
    before=synth_image(tmp_path,'photo.jpg','4000x3000').read_bytes()
    result,seen=run_mini(tmp_path,'image',mini_image,mime='image/jpeg',data=before)
    mime,data,encoded=sent_image(seen[0])
    assert mime=='image/jpeg' and len(data)<=700000 and encoded<=940000 and picture_size(tmp_path,data)==(2048,1536)
    assert result['metadata']['image_downscaled'] is True and result['metadata']['image_over_budget'] is False
    assert (tmp_path/'original').read_bytes()==before
    # A small picture goes byte-identical.
    small=synth_image(tmp_path,'small.jpg','1000x800').read_bytes()
    assert len(small)<700000
    result,seen=run_mini(tmp_path,'image',mini_image,mime='image/jpeg',data=small)
    assert sent_image(seen[0])[:2]==('image/jpeg',small)
    assert result['metadata']['image_downscaled'] is False and result['metadata']['image_over_budget'] is False
    # An incompressible one ends over budget and is sent anyway.
    noise=synth_image(tmp_path,'noise.png','3000x2000',noise=True).read_bytes()
    result,seen=run_mini(tmp_path,'image',mini_image,mime='image/png',data=noise)
    mime,data,_=sent_image(seen[0])
    assert mime=='image/jpeg' and len(data)>700000 and picture_size(tmp_path,data)==(2048,1365)
    assert result['metadata']['image_downscaled'] is True and result['metadata']['image_over_budget'] is True
    # A heavy one under the edge is recoded but never enlarged.
    heavy=synth_image(tmp_path,'heavy.png','1500x1000',noise=True).read_bytes()
    assert len(heavy)>700000
    _,seen=run_mini(tmp_path,'image',mini_image,mime='image/png',data=heavy)
    mime,data,_=sent_image(seen[0])
    assert mime=='image/jpeg' and picture_size(tmp_path,data)==(1500,1000)


def marker_picture(tmp_path):
    """4000x3000: white top-left quarter-box, light grey top-right, dark grey bottom-left, black elsewhere."""
    out=tmp_path/'markers.jpg'
    boxes=''.join(f',drawbox=x={x}:y={y}:w=1000:h=750:c={c}:t=fill' for x,y,c in [(0,0,'white'),(3000,0,'0xAAAAAA'),(0,2250,'0x555555')])
    real_subprocess.run(['ffmpeg','-v','error','-nostdin','-y','-f','lavfi','-i','color=c=black:s=4000x3000:r=1'+boxes,
        '-frames:v','1',str(out)],check=True,stdin=real_subprocess.DEVNULL)
    return out.read_bytes()


def corners(tmp_path,data):
    """Gray values of the four corners (TL, TR, BL, BR) of a 4x4 reduction of the picture, and its size."""
    path=tmp_path/'corner-probe';path.write_bytes(data)
    done=real_subprocess.run(['ffmpeg','-v','error','-nostdin','-f','jpeg_pipe','-i',str(path),'-vf','scale=4:4:flags=area',
        '-pix_fmt','gray','-f','rawvideo','-'],check=True,stdin=real_subprocess.DEVNULL,capture_output=True)
    return [done.stdout[i] for i in (0,3,12,15)],picture_size(tmp_path,data)


# EXIF orientation: where the stored picture's corner (x, y in 0..1) lands in the upright picture.
ORIENTED_CORNER={1:lambda x,y:(x,y),2:lambda x,y:(1-x,y),3:lambda x,y:(1-x,1-y),4:lambda x,y:(x,1-y),
    5:lambda x,y:(y,x),6:lambda x,y:(1-y,x),7:lambda x,y:(1-y,1-x),8:lambda x,y:(y,1-x)}


# spec: ANYM-696
def test_the_exif_orientation_puts_every_corner_where_it_belongs_even_behind_other_segments_and_the_exif_is_dropped(tmp_path):
    stored={(0,0):255,(1,0):170,(0,1):85,(1,1):0}  # (x, y) of the stored picture's corner: its gray value
    for padding in (0,70000):
        for orientation in range(1,9):
            photo=with_exif_orientation(marker_picture(tmp_path),orientation,padding)
            assert b'Exif' in photo
            _,seen=run_mini(tmp_path,'image',mini(tmp_path,'image'),mime='image/jpeg',data=photo)
            sent=sent_image(seen[0])[1]
            assert b'Exif' not in sent  # the scaled copy carries no EXIF, GPS included
            values,size=corners(tmp_path,sent)
            assert size==((2048,1536) if orientation<5 else (1536,2048))
            shown={(0,0):values[0],(1,0):values[1],(0,1):values[2],(1,1):values[3]}
            for (x,y),gray in stored.items():
                assert abs(shown[ORIENTED_CORNER[orientation](x,y)]-gray)<=30,(orientation,padding,(x,y),shown)


# spec: ANYM-696
def test_a_small_picture_with_a_valid_header_over_damaged_data_is_refused_and_nothing_is_sent(tmp_path):
    noise=synth_image(tmp_path,'noise.png','500x400',noise=True).read_bytes()
    assert len(noise)<700000
    damaged=bytearray(noise)
    for i in range(20000,20300):damaged[i]^=0xff  # the header and chunk layout stay valid
    for name,data in (('damaged',bytes(damaged)),('truncated',noise[:30000])):
        path=tmp_path/'original';path.write_bytes(data)
        with pytest.raises(ModelError) as error:
            infer(mini(tmp_path,'image'),'image',path,'image/png',transport=httpx.MockTransport(forbidden))
        assert error.value.code=='invalid_image',name
    _,seen=run_mini(tmp_path,'image',mini(tmp_path,'image'),data=noise)  # the intact one goes unchanged
    assert sent_image(seen[0])[1]==noise


# spec: ANYM-696
def test_a_slow_picture_tool_ends_inside_the_profile_deadline_as_invalid_image_through_process(tmp_path,monkeypatch):
    import messaging_service.enrichment as worker_module
    fake=tmp_path/'bin';fake.mkdir()
    (fake/'ffprobe').write_text('#!/bin/sh\nexec sleep 30\n');(fake/'ffprobe').chmod(0o755)
    data=PNG_1X1;sha=hashlib.sha256(data).hexdigest();(tmp_path/sha).write_bytes(data)
    row={'source_digest':sha,'bytes':len(data),'kind':'image','mime':'image/png'}
    p=mini(tmp_path,'image',timeout_seconds=1)
    real_path=os.environ['PATH']
    monkeypatch.setenv('PATH',f'{fake}:{real_path}')
    started=time.monotonic()
    with pytest.raises(ModelError) as error:worker_module.process(tmp_path,row,p)
    assert error.value.code=='invalid_image' and time.monotonic()-started<9  # the worker's own kill is at 11 s
    monkeypatch.setenv('PATH',real_path)  # the next job runs with the real tools
    bad=b'not a picture';bad_sha=hashlib.sha256(bad).hexdigest();(tmp_path/bad_sha).write_bytes(bad)
    with pytest.raises(ModelError) as error:
        worker_module.process(tmp_path,{**row,'source_digest':bad_sha,'bytes':len(bad)},p)
    assert error.value.code=='invalid_image'


BAD_PICTURES={'corrupt':bytes(range(256))*400,
    'concat':b"ffconcat version 1.0\nfile 'original'\n",
    'svg':b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"/>',
    'playlist':b'#EXTM3U\n#EXTINF:1,x\nfile:///etc/passwd\n'}


# spec: ANYM-696
def test_a_bad_picture_fails_as_invalid_image_sends_nothing_and_the_next_job_succeeds(tmp_path,monkeypatch):
    import tempfile
    scratch=tmp_path/'scratch';scratch.mkdir();monkeypatch.setattr(tempfile,'tempdir',str(scratch))
    for name,data in BAD_PICTURES.items():
        path=tmp_path/'original';path.write_bytes(data)
        with pytest.raises(ModelError) as error:
            infer(mini(tmp_path,'image'),'image',path,'image/jpeg',transport=httpx.MockTransport(forbidden))
        assert error.value.code=='invalid_image' and list(scratch.iterdir())==[],name
        result,seen=run_mini(tmp_path,'image',mini(tmp_path,'image'))
        assert len(seen)==1 and result['title'] and list(scratch.iterdir())==[],name


# spec: ANYM-696
def test_a_picture_tool_timeout_or_oversized_output_fails_as_invalid_image(tmp_path,monkeypatch):
    path=tmp_path/'original';path.write_bytes(b'x'*10)
    fake_image_tools(monkeypatch,timeout=True)
    with pytest.raises(ModelError) as error:
        infer(mini(tmp_path,'image'),'image',path,'image/jpeg',transport=httpx.MockTransport(forbidden))
    assert error.value.code=='invalid_image'
    fake_image_tools(monkeypatch,sizes=(101,))
    with pytest.raises(ModelError) as error:
        infer(mini(tmp_path,'image',max_input_bytes=100),'image',path,'image/jpeg',transport=httpx.MockTransport(forbidden))
    assert error.value.code=='invalid_image'
    fake_image_tools(monkeypatch,width=100000,height=100000)  # a decompression bomb is refused before any decode
    with pytest.raises(ModelError) as error:
        infer(mini(tmp_path,'image'),'image',path,'image/jpeg',transport=httpx.MockTransport(forbidden))
    assert error.value.code=='invalid_image'


# spec: ANYM-696
def test_the_picture_command_is_fixed_and_a_result_over_budget_is_recoded_once_at_q8(tmp_path,monkeypatch):
    path=tmp_path/'original';path.write_bytes(b'x'*10)
    calls=fake_image_tools(monkeypatch,sizes=(800000,750000))
    result,seen=run_mini(tmp_path,'image',mini(tmp_path,'image'),mime='image/jpeg',data=b'x'*10)
    ffmpeg=[c for c in calls if c[0]=='ffmpeg']
    assert [c[c.index('-q:v')+1] for c in ffmpeg]==['4','8']
    first=ffmpeg[0]
    assert '-y' in first and '-xerror' in first and first[-1]!=ffmpeg[1][-1]  # ffmpeg 5.1 will not overwrite without -y
    assert first[first.index('-protocol_whitelist')+1]=='file,pipe'
    formats=first[first.index('-format_whitelist')+1].split(',')
    assert set(formats)<={'png_pipe','jpeg_pipe','webp_pipe','gif','image2','mjpeg'} and not {'concat','hls','ffconcat'}&set(formats)
    assert first[first.index('-frames:v')+1]=='1' and '-nostdin' in first
    assert 'force_original_aspect_ratio=decrease' in first[first.index('-vf')+1]
    assert len(sent_image(seen[0])[1])==750000
    assert result['metadata']['image_downscaled'] is True and result['metadata']['image_over_budget'] is True
    # The second run is only for a result still over budget: a first result inside it is final.
    calls=fake_image_tools(monkeypatch,sizes=(500000,))
    result,_=run_mini(tmp_path,'image',mini(tmp_path,'image'),mime='image/jpeg',data=b'x'*10)
    assert len([c for c in calls if c[0]=='ffmpeg'])==1 and result['metadata']['image_over_budget'] is False


# spec: ANYM-696
def test_image_flags_are_validated_and_the_model_and_other_providers_cannot_plant_them(tmp_path):
    ok=normalize_result({'metadata':{'image_downscaled':True,'image_over_budget':False}})
    assert ok['metadata']['image_downscaled'] is True and ok['metadata']['image_over_budget'] is False
    for bad in ('yes',1,None):
        with pytest.raises(ModelError):normalize_result({'metadata':{'image_downscaled':bad}})
    assert normalize_result({'metadata':{'transcode_format':'opus'}},audio=True)['metadata']['transcode_format']=='opus'
    with pytest.raises(ModelError):normalize_result({'metadata':{'transcode_format':'wav'}},audio=True)
    planted=lambda _:httpx.Response(200,json={'choices':[{'message':{'content':json.dumps(
        {'title':'t','summary':'s','metadata':{'image_downscaled':True,'image_over_budget':True}})}}]})
    result,_=run_mini(tmp_path,'image',mini(tmp_path,'image'),reply=planted)
    assert result['metadata']['image_downscaled'] is False and result['metadata']['image_over_budget'] is False
    big=synth_image(tmp_path,'big.jpg','4000x3000').read_bytes()
    result,seen=run_mini(tmp_path,'image',compat(tmp_path),mime='image/jpeg',data=big,reply=planted)
    assert sent_image(seen[0])[1]==big  # other providers get the original, as before
    assert 'image_downscaled' not in result['metadata'] and 'image_over_budget' not in result['metadata']


def test_process_uses_bounded_file_output_and_cleans_timeout_group(tmp_path,monkeypatch):
    import subprocess
    import messaging_service.enrichment as worker_module
    data=b'safe-original';sha=hashlib.sha256(data).hexdigest();(tmp_path/sha).write_bytes(data)
    p=profile(tmp_path);row={'source_digest':sha,'bytes':len(data),'kind':'image','mime':'image/png'}
    killed=[];captured={}
    class FakeChild:
        pid=123456;returncode=0
        def __init__(self,args,**kwargs):
            captured.update(kwargs)
            assert '-I' in args and kwargs['start_new_session'] is True
            assert kwargs['stdout'] is not subprocess.PIPE
            self.output=kwargs['stdout']
        def communicate(self,*args,**kwargs):
            captured['payload']=json.loads(args[0]);captured['input_bytes']=len(args[0])
            self.output.write(b'{"title":"safe","text":"","summary":""}')
        def wait(self):self.returncode=-9
    monkeypatch.setattr(worker_module.subprocess,'Popen',FakeChild)
    monkeypatch.setattr(worker_module.os,'killpg',lambda pid,sig:killed.append(pid))
    assert worker_module.process(tmp_path,row,p)['title']=='safe'
    assert killed==[123456]
    assert 'PYTHONPATH' not in captured['env'] and 'DATABASE_URL_FILE' not in captured['env']
    row['source_text']='я'*1000000
    bounded=worker_module.process(tmp_path,row,p)
    assert bounded['truncated'] and len(captured['payload']['source_text'])==p['max_text_chars']
    assert captured['input_bytes']<2*1024**2
    def timeout(*args,**kwargs):raise subprocess.TimeoutExpired('fixture',1)
    monkeypatch.setattr(FakeChild,'communicate',timeout)
    with pytest.raises(ModelError,match='model_timeout'):worker_module.process(tmp_path,row,p)
    assert killed[-2:]==[123456,123456]


def test_third_expired_lease_becomes_failed_then_new_profile_can_retry(seeded,tmp_path):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    job,_=w.claim()
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET attempts=3,lease_until=now()-interval '1 second' WHERE attachment='enrich-audio'")
    assert w.claim() is None
    with s.pool.connection() as c:
        row=c.execute("SELECT state,error_code,lease_token FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
    assert row=={'state':'failed','error_code':'retry_exhausted','lease_token':None}
    w.config['profiles']['audio']['model']='changed-fixture'
    assert w.claim() is not None
    assert not w.finish(job,normalize_result({'text':'obsolete'}))


FINAL_LIMIT_CODES=('original_size_limit','audio_duration_limit','audio_transcode_size_limit')


def stored_failures(s,attachment):
    with s.pool.connection() as c:
        return c.execute("""SELECT snapshot->'processing'->>'error_code' AS code,(snapshot->'processing'->>'retryable')::boolean AS retryable
            FROM events WHERE snapshot->'processing'->>'attachment_id'=%s AND kind='file.processing.failed' ORDER BY id""",(attachment,)).fetchall()


# spec: ANYM-702
@pytest.mark.parametrize('code',FINAL_LIMIT_CODES)
def test_a_deterministic_limit_failure_is_attempted_once_and_final_for_its_profile(seeded,tmp_path,code):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();assert w.finish(row,error=code)
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET next_due=clock_timestamp()-interval '1 hour' WHERE attachment='enrich-audio'")
    assert w.claim() is None
    with s.pool.connection() as c:
        saved=c.execute("SELECT state,error_code,attempts FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
    assert saved=={'state':'failed','error_code':code,'attempts':1}
    assert stored_failures(s,'enrich-audio')==[{'code':code,'retryable':False}]
    # Editing the profile (a new hash) is the way back, with the attempts counted afresh.
    w.config['profiles']['audio']['model']='changed-fixture'
    again,_=w.claim()
    assert again['attachment']=='enrich-audio' and again['attempts']==1


# spec: ANYM-702
def test_a_timeout_still_returns_the_job_to_the_queue_and_an_old_third_attempt_size_failure_stays_closed(seeded,tmp_path):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();assert w.finish(row,error='model_timeout')
    assert stored_failures(s,'enrich-audio')==[{'code':'model_timeout','retryable':True}]
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET next_due=clock_timestamp()-interval '1 hour' WHERE attachment='enrich-audio'")
    second,_=w.claim();assert second['attempts']==2
    assert w.finish(second,error='original_size_limit')
    # The old behaviour left such rows at attempts 3 under the same hash: they are not reopened either.
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET attempts=3,next_due=clock_timestamp()-interval '1 hour' WHERE attachment='enrich-audio'")
    assert w.claim() is None


def test_source_truncation_persists_after_enrichment_normalization(seeded,tmp_path):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim();row['source_truncated']=True
    result=normalize_result({'text':'partial','metadata':{'duration_seconds':10.0,'transcoded':True,
        'transcode_lossy':True,'transcode_format':'mp3','audio_truncated':False}},audio=True)
    assert w.finish(row,result)
    with s.pool.connection() as c:
        saved=c.execute("SELECT truncated,metadata FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
    assert saved['truncated'] and saved['metadata']['source_truncated']
    assert saved['metadata']['transcoded'] and saved['metadata']['duration_seconds']==10.0


def test_document_type_is_bounded_derived_metadata():
    from messaging_service.enrichment_providers import normalize_result
    first=normalize_result({'title':'Document','document_type':'contract'})
    assert first['metadata']['document_type']=='contract'
    assert normalize_result(first)['metadata']['document_type']=='contract'
    assert normalize_result({})['metadata']['document_type']=='unknown'
    with pytest.raises(ModelError):normalize_result({'document_type':'x'*81})


def test_cpu_local_asr_accepts_a_bounded_longer_deadline(tmp_path):
    local={'provider':'faster_whisper','model':str(tmp_path),'timeout_seconds':3600}
    assert validate_profile(local,'audio')['timeout_seconds']==3600
    with pytest.raises(ValueError,match='invalid_model_limit'):
        validate_profile({**local,'timeout_seconds':3601},'audio')


def test_cloud_asr_keeps_its_shorter_deadline_limit(tmp_path):
    cloud={'provider':'openai','model':'fixture-model','allow_cloud':True,
           'api_key_file':str(tmp_path/'unused-key'),'timeout_seconds':600}
    assert validate_profile(cloud,'audio')['timeout_seconds']==600
    with pytest.raises(ValueError,match='invalid_model_limit'):
        validate_profile({**cloud,'timeout_seconds':601},'audio')


def test_large_transcript_publishes_via_real_worker_and_keeps_read_timeout(seeded,tmp_path):
    s,_,_=seeded;add_audio(s);w=worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    row,_=w.claim()
    content=' '.join('voice%06d' % i for i in range(80000))+' transcript-tail'
    assert 900000<len(content)<1000000
    assert w.finish(row,normalize_result({'text':content},audio=True))
    with s.pool.connection() as c:
        assert c.execute("SHOW statement_timeout").fetchone()['statement_timeout']=='5s'
        saved=c.execute("SELECT state,length(text_content) AS n FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
        assert saved=={'state':'ready','n':len(content)}
        assert c.execute("SELECT max(end_offset) AS n FROM attachment_enrichment_chunks WHERE attachment='enrich-audio'").fetchone()['n']==len(content)


@pytest.fixture
def stop_state():
    import messaging_service.enrichment as module
    module.STOP.clear()
    yield module
    module.STOP.clear()


def local_worker(s,tmp_path,processor=None):
    raw={'provider':'faster_whisper','model':str(tmp_path),'timeout_seconds':1800}
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':20,'profiles':{'audio':validate_profile(raw,'audio')}}
    return EnrichmentWorker(s.pool.conninfo,s.files,cfg,**({'processor':processor} if processor else {}))


# spec: ANYM-310
def test_stop_during_long_local_child_requeues_job_and_frees_the_slot(seeded,tmp_path,monkeypatch,stop_state):
    import os,subprocess,sys,threading,time
    module=stop_state
    s,_,_=seeded;add_audio(s);w=local_worker(s,tmp_path)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    real=subprocess.Popen;children=[]
    def long_child(args,**kwargs):
        child=real([sys.executable,'-c','import time;time.sleep(600)'],**kwargs);children.append(child);return child
    monkeypatch.setattr(module.subprocess,'Popen',long_child)
    def stop_when_running():
        while not children:time.sleep(0.05)
        time.sleep(0.2);module.request_stop()
    threading.Thread(target=stop_when_running,daemon=True).start()
    started=time.monotonic();w.run();elapsed=time.monotonic()-started
    assert elapsed<30 and children[0].poll() is not None
    with pytest.raises(ProcessLookupError):os.killpg(children[0].pid,0)
    with s.pool.connection() as c:
        row=c.execute("SELECT state,error_code,attempts,lease_token,lease_until FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
        assert row=={'state':'queued','error_code':'worker_stopping','attempts':0,'lease_token':None,'lease_until':None}
        assert c.execute("SELECT lease_until<=clock_timestamp() AS free FROM processing_resource_leases WHERE resource='local-heavy'").fetchone()['free']
        assert c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo' AND kind='audio'").fetchone()['enabled'] is False
        # The attempt is returned, the spend stays counted.
        assert c.execute('SELECT attempts FROM enrichment_budget WHERE day=current_date').fetchone()['attempts']==1
        assert c.execute('SELECT sum(attempts) n FROM processing_budget WHERE day=current_date').fetchone()['n']==1
        assert c.execute("SELECT count(*) n FROM events WHERE kind='file.processing.failed'").fetchone()['n']==0
    module.STOP.clear()
    other=local_worker(s,tmp_path).claim()
    assert other is not None and other[0]['attachment']=='enrich-audio'
    other[0]['_resource_lease'].close()


# spec: ANYM-310
def test_interrupted_third_attempt_stays_claimable_and_a_late_write_is_fenced(seeded,tmp_path,stop_state):
    module=stop_state;seen=[]
    def stopping(files,row,profile):
        seen.append(row);raise module.WorkerStopping()
    s,_,_=seeded;add_audio(s);w=local_worker(s,tmp_path,stopping)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    job,_=w.claim();w.finish(job,error='model_timeout')
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET attempts=2,next_due=clock_timestamp() WHERE attachment='enrich-audio'")
    assert w.once() and seen[0]['attempts']==3
    with s.pool.connection() as c:
        row=c.execute("SELECT state,error_code,attempts FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
        assert row=={'state':'queued','error_code':'worker_stopping','attempts':2}
        assert c.execute('SELECT attempts FROM enrichment_budget WHERE day=current_date').fetchone()['attempts']==2
        assert c.execute('SELECT sum(attempts) n FROM processing_budget WHERE day=current_date').fetchone()['n']==2
    assert not w.finish(seen[0],normalize_result({'text':'late'},audio=True))
    with s.pool.connection() as c:
        assert c.execute("SELECT state FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()['state']=='queued'
    again,_=w.claim();assert again['attempts']==3 and again['lease_token']!=seen[0]['lease_token']
    again['_resource_lease'].close()


# spec: ANYM-310
def test_stop_requested_before_the_child_starts_spawns_nothing(tmp_path,monkeypatch,stop_state):
    module=stop_state
    data=b'safe-original';sha=hashlib.sha256(data).hexdigest();(tmp_path/sha).write_bytes(data)
    monkeypatch.setattr(module.subprocess,'Popen',lambda *a,**k:pytest.fail('child spawned while stopping'))
    module.STOP.set()
    with pytest.raises(module.WorkerStopping):
        module.process(tmp_path,{'source_digest':sha,'bytes':len(data),'kind':'image','mime':'image/png'},profile(tmp_path))


# spec: ANYM-310
def test_shutdown_unpublish_is_one_statement_whatever_the_account_count(seeded,tmp_path,monkeypatch):
    s,_,_=seeded
    w=local_worker(s,tmp_path);w.config['accounts']=['telegram-demo','whatsapp-demo-1']
    w.publish_profiles()
    statements=[]
    real=w.connection
    class Recording:
        def __init__(self,c):self.c=c
        def __enter__(self):self.c.__enter__();return self
        def __exit__(self,*exc):return self.c.__exit__(*exc)
        def execute(self,*a,**k):statements.append(a[0]);return self.c.execute(*a,**k)
        def cursor(self,*a,**k):
            cursor=self.c.cursor(*a,**k);original=cursor.executemany
            def many(query,params,**kw):
                statements.extend([query]*len(list(params)));return original(query,params,**kw)
            cursor.executemany=many;return cursor
    monkeypatch.setattr(w,'connection',lambda:Recording(real()))
    w.unpublish_profiles()
    assert len(statements)==1
    with s.pool.connection() as c:
        rows=c.execute("SELECT enabled FROM processing_profiles WHERE kind='audio'").fetchall()
        assert len(rows)==2 and not any(r['enabled'] for r in rows)


def stopping_worker(s,tmp_path,module):
    def stopping(files,row,profile):raise module.WorkerStopping()
    w=local_worker(s,tmp_path,stopping)
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    return w


# spec: ANYM-310
def test_requeue_retries_a_cancelled_statement_and_still_releases_the_slot(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    module=stop_state
    s,_,_=seeded;add_audio(s);w=stopping_worker(s,tmp_path,module)
    real=w._requeue;calls=[]
    def flaky(row):
        calls.append(1)
        if len(calls)==1:raise psycopg.errors.QueryCanceled('synthetic lock wait')
        return real(row)
    monkeypatch.setattr(w,'_requeue',flaky);monkeypatch.setattr(module.time,'sleep',lambda *_:None)
    assert w.once() and len(calls)==2
    with s.pool.connection() as c:
        assert c.execute("SELECT state,attempts FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()=={'state':'queued','attempts':0}
        assert c.execute("SELECT lease_until<=clock_timestamp() AS free FROM processing_resource_leases WHERE resource='local-heavy'").fetchone()['free']


# spec: ANYM-310
def test_profile_is_unpublished_even_when_the_requeue_keeps_failing(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    module=stop_state
    s,_,_=seeded;add_audio(s);w=stopping_worker(s,tmp_path,module)
    def broken(row):raise psycopg.errors.QueryCanceled('synthetic lock wait')
    monkeypatch.setattr(w,'_requeue',broken);monkeypatch.setattr(module,'REQUEUE_SECONDS',0)
    with pytest.raises(psycopg.errors.QueryCanceled):w.run()
    with s.pool.connection() as c:
        assert c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo' AND kind='audio'").fetchone()['enabled'] is False
        # The failed requeue left the DB lease; keep it from blocking later tests.
        c.execute("UPDATE processing_resource_leases SET lease_until=clock_timestamp() WHERE resource='local-heavy'")


# Incident 11-05: the claim's statement timeout on the budget lock ended the worker.
# spec: ANYM-688
def test_a_real_statement_timeout_in_the_claim_backs_off_and_the_job_is_still_claimed(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg,threading
    module=stop_state;seen=[]
    def stopping(files,row,profile):
        seen.append(row['attachment']);module.STOP.set();raise module.WorkerStopping()
    s,_,_=seeded;add_audio(s);w=stopping_worker(s,tmp_path,module);w.processor=stopping
    monkeypatch.setattr(module,'DB_RETRY_SECONDS',0.1,raising=False)
    held,free=threading.Event(),threading.Event()
    def holder():
        with s.pool.connection() as c:
            c.execute('SELECT pg_advisory_xact_lock(74509139)');held.set();free.wait(30)
    thread=threading.Thread(target=holder,daemon=True);thread.start();assert held.wait(10)
    real=w.claim;errors=[]
    def claim():
        try:return real()
        except psycopg.Error as error:errors.append(type(error));free.set();raise
    monkeypatch.setattr(w,'claim',claim)
    try:w.run()
    finally:free.set();thread.join(10)
    assert errors==[psycopg.errors.QueryCanceled] and seen==['enrich-audio']
    with s.pool.connection() as c:
        assert c.execute("SELECT state,attempts FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()=={'state':'queued','attempts':0}
        assert c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo' AND kind='audio'").fetchone()['enabled'] is False


def two_kind_worker(s,tmp_path,processor):
    """ANYM-838: one worker serving audio and image, as enricher-mini does."""
    cfg={'accounts':['telegram-demo'],'max_jobs_per_day':20,
         'profiles':{'audio':profile(tmp_path,kind='audio'),'image':profile(tmp_path,kind='image')}}
    with s.pool.connection() as c:c.execute('TRUNCATE enrichment_budget')
    return EnrichmentWorker(s.pool.conninfo,s.files,cfg,processor=processor)


@contextmanager
def running(w,module,limit=30):
    """Run the worker in a thread; a watchdog stops it after `limit` seconds, and leaving the block (also on a failed
    assertion) cancels the watchdog and stops and joins the worker, so nothing outlives the test."""
    import threading
    errors=[]
    def target():
        try:w.run()
        except BaseException as error:errors.append(error)
    thread=threading.Thread(target=target,daemon=True);thread.start()
    watchdog=threading.Timer(limit,module.request_stop);watchdog.daemon=True;watchdog.start()
    try:yield thread,errors
    finally:
        watchdog.cancel()
        if thread.is_alive():module.request_stop()
        thread.join(60)


def announce(s):
    """The attachment.ready event a finished download publishes (the audio lane's wake mark)."""
    import uuid
    from messaging_service.store import Store
    with s.pool.connection() as c:
        Store.append_event(c,'telegram-demo','demo-tg-2','attachment.ready',event_key='event_lane-'+uuid.uuid4().hex)


def enrichment_states(s):
    with s.pool.connection() as c:
        return {r['attachment']:(r['state'],r['attempts']) for r in c.execute(
            "SELECT attachment,state,attempts FROM attachment_enrichment WHERE attachment IN ('enrich-audio','enrich-image')")}


# spec: ANYM-838
def test_only_a_worker_with_audio_and_another_remote_kind_runs_an_audio_lane(tmp_path):
    from messaging_service.enrichment import audio_lane
    audio,image=profile(tmp_path,kind='audio'),profile(tmp_path,kind='image')
    local=validate_profile({'provider':'faster_whisper','model':str(tmp_path),'timeout_seconds':1800},'audio')
    assert audio_lane({'profiles':{'audio':audio,'image':image}})
    assert not audio_lane({'profiles':{'audio':audio}}) and not audio_lane({'profiles':{'image':image}})
    # A local heavy profile shares one machine-wide slot: a second lane would only wait for it.
    assert not audio_lane({'profiles':{'audio':local,'image':image}})


# spec: ANYM-838
def test_a_voice_note_is_transcribed_while_an_image_job_is_still_running(seeded,tmp_path,monkeypatch,stop_state):
    import threading
    module=stop_state;s,_,_=seeded
    image_started,audio_done=threading.Event(),threading.Event();order=[];publishers=set()
    def processor(files,row,profile):
        order.append(row['kind'])
        if row['kind']=='image':
            image_started.set()
            # The image job runs until the voice note is done: one lane would deadlock here (the watchdog fails it).
            assert audio_done.wait(20)
            module.STOP.set()
            return normalize_result({'title':'Synthetic','summary':'Synthetic image'})
        assert image_started.is_set()
        audio_done.set()
        return normalize_result({'text':'synthetic','segments':[]},audio=True)
    w=two_kind_worker(s,tmp_path,processor)
    real_publish=EnrichmentWorker.publish_profiles
    def publish(self,**kwargs):
        publishers.add((threading.current_thread().name,self.kinds));return real_publish(self,**kwargs)
    monkeypatch.setattr(EnrichmentWorker,'publish_profiles',publish)
    add_image(s)
    with running(w,module) as (thread,errors):
        assert image_started.wait(20)
        add_audio(s);announce(s)
        thread.join(40)
    assert not thread.is_alive() and errors==[] and order==['image','audio']
    assert enrichment_states(s)=={'enrich-audio':('ready',1),'enrich-image':('ready',1)}
    # Only the main lane publishes, and it publishes every configured kind (publish_profiles covers the config).
    assert len({name for name,_ in publishers})==1 and 'enrichment-audio-lane' not in {name for name,_ in publishers}
    assert all(kinds==frozenset({'image'}) for _,kinds in publishers)
    with s.pool.connection() as c:
        assert {r['kind'] for r in c.execute("SELECT kind FROM processing_profiles WHERE account='telegram-demo'")}=={'audio','image'}


# spec: ANYM-838
def test_an_idle_audio_lane_reads_only_its_mark_and_claims_a_new_note_on_its_next_read(seeded,tmp_path,monkeypatch,stop_state):
    import threading
    import messaging_service.file_lifecycle as lifecycle
    module=stop_state;s,_,_=seeded
    monkeypatch.setattr(module,'IDLE_SECONDS',600)  # the main lane claims once, then stays asleep
    monkeypatch.setattr(module,'LANE_FULL_PROBE_SECONDS',600)  # only a moved mark makes the lane read candidates
    calls=[];claimed=threading.Event()
    def processor(files,row,profile):
        claimed.set();module.STOP.set();return normalize_result({'text':'synthetic','segments':[]},audio=True)
    w=two_kind_worker(s,tmp_path,processor)
    real_lock,real_mark,real_due,real_claim=(lifecycle.lifecycle_lock,EnrichmentWorker.ready_mark,
        EnrichmentWorker.due,EnrichmentWorker.claim)
    def lock(c):
        calls.append(('lock',threading.current_thread().name));return real_lock(c)
    def mark(self):
        calls.append(('mark',None));return real_mark(self)
    def due(self):
        found=real_due(self);calls.append(('due',found));return found
    def claim(self):
        calls.append(('claim',self.kinds));return real_claim(self)
    monkeypatch.setattr(lifecycle,'lifecycle_lock',lock);monkeypatch.setattr(EnrichmentWorker,'ready_mark',mark)
    monkeypatch.setattr(EnrichmentWorker,'due',due);monkeypatch.setattr(EnrichmentWorker,'claim',claim)
    with running(w,module) as (thread,errors):
        deadline=time.monotonic()+20
        while sum(1 for kind,_ in calls if kind=='mark')<4 and time.monotonic()<deadline:time.sleep(0.05)
        idle=list(calls)
        # Idle: after its first candidate read the lane reads only the mark; no claim, no residency lock.
        assert [found for kind,found in idle if kind=='due']==[False]
        assert ('claim',frozenset({'audio'})) not in idle
        assert not [name for kind,name in idle if kind=='lock' and name=='enrichment-audio-lane']
        before=len(calls)
        add_audio(s);announce(s)
        assert claimed.wait(20)
        thread.join(30)
    assert not thread.is_alive() and errors==[]
    after=calls[before:]
    # The note is read and claimed on the first or second mark read after it was announced (one may have begun before).
    first=next(i for i,(kind,found) in enumerate(after) if kind=='due' and found)
    assert sum(1 for kind,_ in after[:first] if kind=='mark')<=2 and ('claim',frozenset({'audio'})) in after[first:]
    assert enrichment_states(s)['enrich-audio']==('ready',1)


# spec: ANYM-838
def test_an_audio_job_due_without_a_new_event_is_found_by_the_periodic_candidate_read(seeded,tmp_path,monkeypatch,stop_state):
    import threading
    module=stop_state;s,_,_=seeded
    monkeypatch.setattr(module,'IDLE_SECONDS',600);monkeypatch.setattr(module,'LANE_FULL_PROBE_SECONDS',0.3)
    claimed=threading.Event()
    def processor(files,row,profile):
        claimed.set();module.STOP.set();return normalize_result({'text':'synthetic','segments':[]},audio=True)
    w=two_kind_worker(s,tmp_path,processor)
    with running(w,module) as (thread,errors):
        time.sleep(0.5)
        add_audio(s)  # due with no attachment.ready event, like a retry whose backoff ended
        assert claimed.wait(20)
        thread.join(30)
    assert not thread.is_alive() and errors==[] and enrichment_states(s)['enrich-audio']==('ready',1)


# spec: ANYM-838
def test_a_stop_requeues_the_running_jobs_of_both_lanes(seeded,tmp_path,stop_state):
    import threading
    module=stop_state;s,_,_=seeded;started=[]
    def processor(files,row,profile):
        started.append(row['kind'])
        while not module.STOP.wait(0.05):pass
        raise module.WorkerStopping()
    w=two_kind_worker(s,tmp_path,processor)
    add_image(s);add_audio(s)
    def stop_when_both_run():
        deadline=time.monotonic()+20
        while len(started)<2 and time.monotonic()<deadline:time.sleep(0.05)
        module.request_stop()
    threading.Thread(target=stop_when_both_run,daemon=True).start()
    began=time.monotonic();w.run();elapsed=time.monotonic()-began
    assert sorted(started)==['audio','image'] and elapsed<module.LANE_JOIN_SECONDS
    assert enrichment_states(s)=={'enrich-audio':('queued',0),'enrich-image':('queued',0)}
    with s.pool.connection() as c:
        assert not any(r['enabled'] for r in c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo'"))


# spec: ANYM-838
def test_an_audio_lane_error_ends_the_worker_through_the_stop_path(seeded,tmp_path,monkeypatch,stop_state):
    module=stop_state;s,_,_=seeded
    w=two_kind_worker(s,tmp_path,lambda *_:None)
    real_due=EnrichmentWorker.due
    def due(self):
        if self.kinds==frozenset({'audio'}):raise RuntimeError('synthetic lane failure')
        return real_due(self)
    monkeypatch.setattr(EnrichmentWorker,'due',due)
    with pytest.raises(RuntimeError,match='synthetic lane failure'):w.run()
    assert module.STOP.is_set()
    with s.pool.connection() as c:
        assert not any(r['enabled'] for r in c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo'"))


# spec: ANYM-838
def test_a_lane_that_cannot_start_still_unpublishes_the_profiles(seeded,tmp_path,monkeypatch,stop_state):
    import threading
    s,_,_=seeded
    w=two_kind_worker(s,tmp_path,lambda *_:None)
    real_start=threading.Thread.start
    def start(self):
        if self.name=='enrichment-audio-lane':raise RuntimeError('synthetic thread start failure')
        return real_start(self)
    monkeypatch.setattr(threading.Thread,'start',start)
    with pytest.raises(RuntimeError,match='synthetic thread start failure'):w.run()
    with s.pool.connection() as c:
        rows=c.execute("SELECT enabled FROM processing_profiles WHERE account='telegram-demo'").fetchall()
        assert rows and not any(r['enabled'] for r in rows)


# spec: ANYM-688
def test_a_finish_that_keeps_timing_out_leaves_the_worker_running_and_the_job_under_its_lease(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    module=stop_state;waited=[]
    s,_,_=seeded;add_audio(s)
    w=stopping_worker(s,tmp_path,module);w.processor=lambda files,row,profile:normalize_result({'text':'synthetic'},audio=True)
    def broken(row,result=None,error=None):raise psycopg.errors.QueryCanceled('synthetic lock wait')
    monkeypatch.setattr(w,'_finish',broken);monkeypatch.setattr(module,'FINISH_RETRY_SECONDS',0)
    def wait(seconds=None):
        waited.append(seconds)
        if seconds==10:module.STOP.set()     # the idle wait of the pass after the backoff: nothing else to claim
        return module.STOP.is_set()
    monkeypatch.setattr(module.STOP,'wait',wait)
    w.run()
    assert waited==[module.DB_RETRY_SECONDS,10]
    assert_survived_under_lease(s,w,module,monkeypatch)


def assert_survived_under_lease(s,w,module,monkeypatch):
    """The job keeps its lease, attempt and spend, the OS lock is free, and after the lease expires it is claimed again."""
    from messaging_service import resource_admission
    with s.pool.connection() as c:
        row=c.execute("SELECT state,attempts FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()
        assert row=={'state':'leased','attempts':1}
        assert c.execute('SELECT attempts FROM enrichment_budget WHERE day=current_date').fetchone()['attempts']==1
        assert c.execute('SELECT sum(attempts) n FROM processing_budget WHERE day=current_date').fetchone()['n']==1
        assert c.execute("SELECT lease_until>clock_timestamp() AS held FROM processing_resource_leases WHERE resource='local-heavy'").fetchone()['held']
    fd=resource_admission.lock_file(w.lock_directory)
    assert fd is not None
    import os;os.close(fd)
    with s.pool.connection() as c:
        c.execute("UPDATE processing_resource_leases SET lease_until=clock_timestamp() WHERE resource='local-heavy'")
        c.execute("UPDATE attachment_enrichment SET lease_until=clock_timestamp() WHERE attachment='enrich-audio'")
    monkeypatch.undo()
    again,_=w.claim()
    assert again['attachment']=='enrich-audio' and again['attempts']==2
    again['_resource_lease'].close()
    with s.pool.connection() as c:
        c.execute("UPDATE processing_resource_leases SET lease_until=clock_timestamp() WHERE resource='local-heavy'")


class CountingLease:
    """The claim's resource lease; each close records how many writes had started by then."""
    def __init__(self,lease,closes,writes):self.lease,self.token,self.closes,self.writes=lease,lease.token,closes,writes
    def close(self):
        self.closes.append(len(self.writes));self.lease.close()


def result_worker(s,tmp_path,module,monkeypatch,*,before=None,after=None):
    """A worker with a good result. `before(n)`/`after(n)` run around the real n-th write and may raise. Waits advance
    a fake clock instead of sleeping; the idle wait of a later pass stops the worker."""
    from types import SimpleNamespace
    add_audio(s)
    w=stopping_worker(s,tmp_path,module);w.processor=lambda files,row,profile:normalize_result({'text':'synthetic'},audio=True)
    run=SimpleNamespace(worker=w,writes=[],waited=[],closes=[],captured=[],now=0.0)
    real_finish,real_claim=w._finish,w.claim
    def write(row,result=None,error=None):
        run.writes.append(error)
        if before:before(len(run.writes))
        written=real_finish(row,result,error)
        if after:after(len(run.writes))
        return written
    def claim():
        claimed=real_claim()
        if claimed:claimed[0]['_resource_lease']=CountingLease(claimed[0]['_resource_lease'],run.closes,run.writes)
        return claimed
    def wait(seconds=None):
        run.waited.append(seconds);run.now+=seconds or 0
        if seconds==10:module.STOP.set()
        return module.STOP.is_set()
    monkeypatch.setattr(w,'_finish',write);monkeypatch.setattr(w,'claim',claim)
    monkeypatch.setattr(module,'time',SimpleNamespace(monotonic=lambda:run.now,sleep=lambda *_:None))
    monkeypatch.setattr(module.STOP,'wait',wait)
    monkeypatch.setattr('messaging_service.telemetry.capture',lambda error,code:run.captured.append(code))
    return run


def enrichment_row(s):
    with s.pool.connection() as c:
        return c.execute("SELECT state,attempts,error_code FROM attachment_enrichment WHERE attachment='enrich-audio'").fetchone()


def statement_times_out(attempt):
    import psycopg
    raise psycopg.errors.QueryCanceled('synthetic statement timeout')


# spec: ANYM-787
def test_a_transient_error_writing_a_good_result_is_retried_and_records_no_failure(seeded,tmp_path,monkeypatch,stop_state):
    s,_,_=seeded
    def once_then_ok(attempt):
        if attempt==1:statement_times_out(attempt)
    run=result_worker(s,tmp_path,stop_state,monkeypatch,before=once_then_ok)
    assert run.worker.once() is True
    assert enrichment_row(s)=={'state':'ready','attempts':1,'error_code':None}
    assert run.writes==[None,None] and run.waited==[1] and run.captured==[]
    assert run.closes==[2]      # the resource lease closes once, after the last write


# spec: ANYM-787
def test_a_result_write_that_runs_out_of_retries_records_no_failure_and_reaches_the_backoff(seeded,tmp_path,monkeypatch,stop_state):
    s,_,_=seeded;module=stop_state
    run=result_worker(s,tmp_path,module,monkeypatch,before=statement_times_out)
    run.worker.run()
    attempts=module.FINISH_RETRY_SECONDS
    assert run.writes==[None]*attempts      # one second apart; never a write of the failure
    assert run.waited==[1]*module.FINISH_RETRY_SECONDS+[module.DB_RETRY_SECONDS,10]     # the next pass ran: the worker kept running
    assert run.closes==[attempts]
    assert_survived_under_lease(s,run.worker,module,monkeypatch)


# spec: ANYM-787
def test_the_result_write_stops_retrying_when_the_lease_ends(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    s,_,_=seeded;module=stop_state
    monkeypatch.setattr(module,'FINISH_RETRY_SECONDS',10**6,raising=False)
    run=result_worker(s,tmp_path,module,monkeypatch,before=statement_times_out)
    ttl=run.worker.config['profiles']['audio']['timeout_seconds']+60
    with pytest.raises(psycopg.errors.QueryCanceled):run.worker.once()
    assert len(run.writes)==ttl and run.closes==[ttl]
    assert_survived_under_lease(s,run.worker,module,monkeypatch)


# spec: ANYM-787
@pytest.mark.parametrize('late,started,waited',[(0,[0,1,2],[1,1,0.5]),(5,[0],[1])],ids=['on_time','late_wakeup'])
def test_no_result_write_starts_past_the_retry_window(seeded,tmp_path,monkeypatch,stop_state,late,started,waited):
    import psycopg
    s,_,_=seeded;module=stop_state;starts=[]
    monkeypatch.setattr(module,'FINISH_RETRY_SECONDS',2.5,raising=False)
    def fails(attempt):
        starts.append(run.now);statement_times_out(attempt)
    run=result_worker(s,tmp_path,module,monkeypatch,before=fails)
    def wait(seconds=None):
        run.waited.append(seconds);run.now+=seconds+late
        return False
    monkeypatch.setattr(module.STOP,'wait',wait)
    with pytest.raises(psycopg.errors.QueryCanceled):run.worker.once()
    assert starts==started and run.waited==waited and run.closes==[len(started)]
    assert_survived_under_lease(s,run.worker,module,monkeypatch)


# spec: ANYM-787
def test_a_write_that_committed_and_then_raised_publishes_nothing_on_the_retry(seeded,tmp_path,monkeypatch,stop_state):
    from messaging_service import processing_events
    s,_,_=seeded;published=[]
    real_publish=processing_events.publish
    def publish(c,row,**fields):
        published.append(fields['state']);return real_publish(c,row,**fields)
    monkeypatch.setattr(processing_events,'publish',publish)
    def lost_answer(attempt):
        if attempt==1:statement_times_out(attempt)
    run=result_worker(s,tmp_path,stop_state,monkeypatch,after=lost_answer)
    assert run.worker.once() is True
    assert enrichment_row(s)=={'state':'ready','attempts':1,'error_code':None}
    assert run.writes==[None,None] and published==['ready'] and run.captured==[] and run.closes==[2]
    with s.pool.connection() as c:
        assert c.execute('SELECT count(*) n FROM events WHERE kind=%s',(processing_events.READY_KINDS['transcript'],)).fetchone()['n']==1


def raises(error):
    def processor(files,row,profile):raise error
    return processor


def _synthetic_write_errors():
    import psycopg
    return {'insufficient_privilege':psycopg.errors.InsufficientPrivilege('synthetic'),
        'refused_login':psycopg.OperationalError('connection failed: password authentication failed'),
        'other_operational_sqlstate':psycopg.errors.InsufficientResources('synthetic')}


# spec: ANYM-787
@pytest.mark.parametrize('name',sorted(_synthetic_write_errors()))
def test_a_database_error_that_is_not_transient_still_records_enrichment_failed(seeded,tmp_path,monkeypatch,stop_state,name):
    s,_,_=seeded
    def first(attempt):
        if attempt==1:raise _synthetic_write_errors()[name]
    run=result_worker(s,tmp_path,stop_state,monkeypatch,before=first)
    assert run.worker.once() is True
    assert enrichment_row(s)=={'state':'failed','attempts':1,'error_code':'enrichment_failed'}
    assert run.writes==[None,'enrichment_failed'] and run.waited==[] and run.captured==['enrichment_failed']
    assert run.closes==[2]


# spec: ANYM-787
@pytest.mark.parametrize('processor,code,writes,captured',[
    (raises(ModelError('model_timeout')),'model_timeout',['model_timeout'],[]),
    (raises(RuntimeError('synthetic')),'enrichment_failed',['enrichment_failed'],['enrichment_failed']),
    (lambda files,row,profile:{'text':5},'invalid_model_response',[None,'invalid_model_response'],[]),
],ids=['model_error','processor_exception','invalid_result'])
def test_the_other_failures_record_their_codes_as_before(seeded,tmp_path,monkeypatch,stop_state,processor,code,writes,captured):
    s,_,_=seeded
    run=result_worker(s,tmp_path,stop_state,monkeypatch);run.worker.processor=processor
    assert run.worker.once() is True
    assert enrichment_row(s)=={'state':'failed','attempts':1,'error_code':code}
    assert run.writes==writes and run.waited==[] and run.captured==captured
    assert run.closes==[len(writes)]


# spec: ANYM-787
def test_a_processor_that_raises_a_transient_database_error_still_records_enrichment_failed(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    s,_,_=seeded
    run=result_worker(s,tmp_path,stop_state,monkeypatch);run.worker.processor=raises(psycopg.errors.QueryCanceled('synthetic'))
    assert run.worker.once() is True
    assert enrichment_row(s)=={'state':'failed','attempts':1,'error_code':'enrichment_failed'}
    assert run.writes==['enrichment_failed'] and run.waited==[] and run.closes==[1]


# spec: ANYM-787
@pytest.mark.parametrize('stop_during_wait',[False,True],ids=['already_set','during_the_wait'])
def test_a_stop_ends_the_result_write_retry_at_once(seeded,tmp_path,monkeypatch,stop_state,stop_during_wait):
    import psycopg
    s,_,_=seeded;module=stop_state
    def fails(attempt):
        if not stop_during_wait:module.STOP.set()
        statement_times_out(attempt)
    run=result_worker(s,tmp_path,module,monkeypatch,before=fails)
    if stop_during_wait:
        def wait(seconds=None):
            run.waited.append(seconds);module.STOP.set();return True
        monkeypatch.setattr(module.STOP,'wait',wait)
    with pytest.raises(psycopg.errors.QueryCanceled):run.worker.run()      # the existing stop path ends the worker
    assert run.writes==[None] and run.waited==([1] if stop_during_wait else []) and run.closes==[1]
    assert_survived_under_lease(s,run.worker,module,monkeypatch)


# spec: ANYM-688
def test_a_deferral_that_runs_out_of_retries_leaves_the_worker_running_and_the_job_under_its_lease(seeded,tmp_path,monkeypatch,stop_state):
    import psycopg
    from messaging_service.enrichment_providers import ModelBackpressure
    module=stop_state;waited=[]
    s,_,_=seeded;add_audio(s)
    w=stopping_worker(s,tmp_path,module)
    def busy(files,row,profile):raise ModelBackpressure(1)
    w.processor=busy
    def broken(row,profile,retry_after):raise psycopg.errors.QueryCanceled('synthetic lock wait')
    monkeypatch.setattr(w,'_defer',broken);monkeypatch.setattr(module,'REQUEUE_SECONDS',0)
    def wait(seconds=None):
        waited.append(seconds)
        if seconds==10:module.STOP.set()
        return module.STOP.is_set()
    monkeypatch.setattr(module.STOP,'wait',wait)
    w.run()
    assert waited==[module.DB_RETRY_SECONDS,10]
    assert_survived_under_lease(s,w,module,monkeypatch)


# spec: ANYM-887
def test_an_idle_image_claim_reads_media_policy_once_for_the_whole_page(seeded,tmp_path):
    """One job row answers both on-request policies and freshness, even for a large dormant set."""
    from messaging_service.media_policy import recognition_withheld
    s,_,_=seeded
    w=image_worker(s,tmp_path)
    with s.pool.connection() as c:
        c.execute("SET LOCAL statement_timeout='90s'")
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'im-'||n,account,chat,'im-'||n,'42','',now()-interval '60 days'
            FROM messages CROSS JOIN generate_series(1,3000)n WHERE id='demo-tg-2'""")
        c.execute("""INSERT INTO media_jobs(id,account,message,descriptor,state)
            SELECT 'idle-image-'||n,'telegram-demo','im-'||n,'{}'::jsonb,'ready' FROM generate_series(1,3000)n""")
        c.execute("""INSERT INTO attachments(id,message,digest,filename,mime,bytes)
            SELECT id,message,md5(id)||md5(id),id||'.png','image/png',100 FROM media_jobs WHERE id LIKE 'idle-image-%'""")
        for table in ('attachments','attachment_enrichment','messages','media_jobs'):
            c.execute('ANALYZE '+table)
    with w.connection() as c:
        [(*_,query,args)]=list(w._candidate_queries(c,recognition_withheld(c)))
        plan=c.execute('EXPLAIN (ANALYZE,FORMAT JSON) '+query+'''
            ORDER BY fresh DESC,last_started_at,m.sent_at DESC,a.id LIMIT 1 FOR UPDATE OF e SKIP LOCKED''',
            args).fetchone()['QUERY PLAN'][0]['Plan']
        assert plan['Actual Rows']==0
        def job_reads(node):
            return int(node.get('Relation Name')=='media_jobs')+sum(job_reads(child) for child in node.get('Plans',[]))
        assert job_reads(plan)==1
