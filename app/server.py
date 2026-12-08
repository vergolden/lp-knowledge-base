import csv
import io
import json
import os
import re
import ssl
import urllib.parse
import sqlite3
import time
import urllib.request
import urllib.error
import socket
import uuid
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
DB = os.environ.get('KB_DB', str(ROOT.parent / 'knowledge.db'))
MAX_BODY = 10 * 1024 * 1024
MAX_TEXT = 1_000_000

def load_local_env():
    path = ROOT.parent / '.env'
    if not path.exists(): return
    for line in path.read_text(encoding='utf-8').splitlines():
        line=line.strip()
        if not line or line.startswith('#') or '=' not in line: continue
        name, value=line.split('=',1)
        name=name.strip()
        if name not in ('GIGACHAT_CREDENTIALS','GIGACHAT_SCOPE','GIGACHAT_MODEL','GIGACHAT_CA_FILE'): continue
        value=value.strip()
        if len(value)>=2 and value[0]==value[-1] and value[0] in ("'", '"'): value=value[1:-1]
        if value: os.environ.setdefault(name,value)

load_local_env()

def now(): return datetime.now(timezone.utc).isoformat()
def ident(): return uuid.uuid4().hex

def connect():
    db = sqlite3.connect(DB)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    return db

def init():
    with connect() as db:
        db.executescript('''
        CREATE TABLE IF NOT EXISTS documents(id TEXT PRIMARY KEY, created_at TEXT, title TEXT, text TEXT, source_type TEXT, source_date TEXT, external_url TEXT);
        CREATE TABLE IF NOT EXISTS snippets(id TEXT PRIMARY KEY, created_at TEXT, document_id TEXT REFERENCES documents(id), snippet_text TEXT, position INTEGER);
        CREATE TABLE IF NOT EXISTS qa_runs(id TEXT PRIMARY KEY, created_at TEXT, question TEXT, answer TEXT, sources_json TEXT, needs_review INTEGER, error TEXT, cases_json TEXT);
        CREATE TABLE IF NOT EXISTS audit_runs(id TEXT PRIMARY KEY, created_at TEXT, action TEXT, input TEXT, output TEXT, status TEXT, error TEXT, duration_ms INTEGER);
        ''')

def audit(action, inp, out, status, error, start):
    with connect() as db:
        db.execute('INSERT INTO audit_runs VALUES (?,?,?,?,?,?,?,?)', (ident(), now(), action, json.dumps(inp, ensure_ascii=False), json.dumps(out, ensure_ascii=False), status, error, int((time.monotonic()-start)*1000)))

def add_document(data):
    title, text = data.get('title'), data.get('text')
    if not isinstance(title, str) or not title.strip() or len(title) > 300 or not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise ValueError('Укажите название до 300 символов и текст до 1 000 000 символов.')
    for key in ('source_type', 'source_date', 'external_url'):
        if data.get(key) is not None and (not isinstance(data[key], str) or len(data[key]) > 2000): raise ValueError('Неверные метаданные документа.')
    doc_id = ident()
    parts = [p.strip() for p in re.split(r'\n\s*\n', text) if p.strip()]
    chunks = []
    for part in parts:
        chunks.extend(part[i:i+1800] for i in range(0, len(part), 1800))
    with connect() as db:
        db.execute('INSERT INTO documents VALUES (?,?,?,?,?,?,?)', (doc_id, now(), title.strip(), text, data.get('source_type') or 'иной', data.get('source_date'), data.get('external_url')))
        db.executemany('INSERT INTO snippets VALUES (?,?,?,?,?)', [(ident(), now(), doc_id, part, n) for n, part in enumerate(chunks)])
    return {'status':'ok', 'document_id':doc_id}

def extract(filename, content):
    suffix = Path(filename).suffix.lower()
    if suffix == '.docx':
        try:
            with ZipFile(io.BytesIO(content)) as z:
                if z.getinfo('word/document.xml').file_size > MAX_TEXT * 10: raise ValueError('Документ слишком велик.')
                xml = ElementTree.fromstring(z.read('word/document.xml'))
            ns = {'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
            text = '\n\n'.join(''.join(t.text or '' for t in p.findall('.//w:t', ns)) for p in xml.findall('.//w:p', ns))
        except Exception as exc: raise ValueError('Не удалось прочитать DOCX.') from exc
    elif suffix == '.pdf':
        try:
            from pypdf import PdfReader
            text = '\n\n'.join(p.extract_text() or '' for p in PdfReader(io.BytesIO(content)).pages)
        except ImportError as exc: raise ValueError('Для PDF установите зависимость pypdf.') from exc
        except Exception as exc: raise ValueError('Не удалось прочитать PDF.') from exc
    else: raise ValueError('Поддерживаются только DOCX и PDF.')
    if not text.strip(): raise ValueError('Текст не извлечён. Возможно, PDF является сканом; OCR пока не поддерживается.')
    return text

def terms(s):
    stop = {'какой','какие','какая','когда','если','нужно','нужен','этого','данных','ситуация','случай','либо','были','было','есть','для','при','как','что','это','или','надо','также','которые','этой','своих','персональных'}
    words = re.findall(r'[а-яёa-z0-9]+', s.lower())
    return {w[:6] if len(w)>6 else w for w in words if len(w)>2 and w not in stop}

def search(question):
    q = terms(question)
    with connect() as db: rows = db.execute('SELECT s.document_id,s.snippet_text,s.position,d.title,d.source_type FROM snippets s JOIN documents d ON d.id=s.document_id').fetchall()
    ranked=[]
    for row in rows:
        overlap = q & terms(row['snippet_text'])
        if overlap: ranked.append((len(overlap), dict(row)))
    ranked.sort(key=lambda x:x[0], reverse=True)
    selected = [r for _,r in ranked[:8]]
    # Include neighbours so a position and outcome remain alongside the situation.
    keys={(r['document_id'],r['position']) for r in selected}
    for row in rows:
        item=dict(row)
        if len(selected)>=16: break
        if (item['document_id'],item['position']) not in keys and any(item['document_id']==r['document_id'] and abs(item['position']-r['position'])==1 for r in selected[:8]):
            selected.append(item); keys.add((item['document_id'],item['position']))
    # Include labelled fields for matched documents; two matches expose ambiguity.
    matched_ids={r['document_id'] for r in selected[:8]}
    for doc_id in matched_ids:
        for label in ('ситуация:', 'позиция:', 'итог:'):
            labelled=[dict(r) for r in rows if r['document_id']==doc_id and r['snippet_text'].lower().startswith(label)]
            for item in labelled[:2]:
                key=(doc_id,item['position'])
                if key not in keys: selected.append(item); keys.add(key)
    # Keep snippets of each document together and in their original order.
    order={doc_id:i for i,doc_id in enumerate(dict.fromkeys(r['document_id'] for r in selected))}
    return sorted(selected,key=lambda r:(order[r['document_id']],r['position']))

def _model_once(question, context):
    credentials = os.getenv('GIGACHAT_CREDENTIALS')
    if not credentials: raise RuntimeError('GigaChat не настроен; требуется ручная проверка.')
    prompt = ('Ответь только JSON: answer (строка), sources (массив объектов quote и document_id), confidence (high/medium/low), needs_review (boolean), cases (массив объектов document_id, situation, position, outcome, quotes). Используй только контекст. Включай источник только если описанные в нём обстоятельства соответствуют вопросу, а не просто содержат похожие слова. Не смешивай разные действия: передача документов и их уничтожение — разные ситуации. Фрагменты одного document_id относятся только к одному документу и упорядочены. Перед выбором цитаты прочитай окружающие фрагменты того же документа: сначала определи действие и обстоятельства, затем сравни их с вопросом. Если документ относится к другой ситуации, не включай его, даже если в нём есть нужное слово. Для каждого случая цитируй обстоятельства и позицию или итог, если они найдены. Цитаты должны точно совпадать с ним. Не додумывай. Если сведений недостаточно, needs_review=true. Если найден хоть один подходящий случай, обязательно заполни cases хотя бы одним элементом: укажи document_id, situation, position, outcome (если не указан, null), quotes (массив точных цитат из sources). Не оставляй cases пустым, если ответ основан на документе. Каждое утверждение случая должно подтверждаться цитатами. Выведи именно синтаксически корректный JSON-объект: имена всех полей и строки в двойных кавычках, между элементами запятые, не YAML. Пример формата: {"answer":"ответ","sources":[{"quote":"точная цитата","document_id":"id"}],"confidence":"high","needs_review":false,"cases":[{"document_id":"id","situation":"текст","position":"текст","outcome":null,"quotes":["точная цитата"]}]}. Пример формата не является источником.')
    payload={'model':os.getenv('GIGACHAT_MODEL','GigaChat-2'), 'temperature':0, 'messages':[{'role':'system','content':prompt},{'role':'user','content':json.dumps({'question':question,'context':context},ensure_ascii=False)}]}
    try:
        ca_file=os.getenv('GIGACHAT_CA_FILE') or str(ROOT.parent / 'certs' / 'russian_trusted_root_ca_pem.crt')
        tls=ssl.create_default_context()
        tls.load_verify_locations(cafile=ca_file)
        auth=urllib.request.Request('https://ngw.devices.sberbank.ru:9443/api/v2/oauth', data=urllib.parse.urlencode({'scope':os.getenv('GIGACHAT_SCOPE','GIGACHAT_API_PERS')}).encode(), headers={'Content-Type':'application/x-www-form-urlencoded','Authorization':'Basic '+credentials,'RqUID':str(uuid.uuid4())}, method='POST')
        with urllib.request.urlopen(auth,timeout=30,context=tls) as response: token=json.loads(response.read(100000))['access_token']
        req=urllib.request.Request('https://gigachat.devices.sberbank.ru/api/v1/chat/completions', data=json.dumps(payload,ensure_ascii=False).encode(), headers={'Content-Type':'application/json','Authorization':'Bearer '+token}, method='POST')
        with urllib.request.urlopen(req,timeout=60,context=tls) as response: result=json.loads(response.read(2_000_000))
        content=result['choices'][0]['message']['content'].strip()
        if content.startswith('```') and content.endswith('```'):
            content=content.split('\n',1)[1].rsplit('```',1)[0].strip()
        return json.loads(content)
    except urllib.error.HTTPError as exc: raise RuntimeError(f'GigaChat вернул HTTP {exc.code}.') from exc
    except (TimeoutError, socket.timeout) as exc: raise RuntimeError('Истекло время ожидания GigaChat.') from exc
    except (json.JSONDecodeError, KeyError, IndexError) as exc: raise RuntimeError('Некорректный формат ответа GigaChat.') from exc
    except Exception as exc: raise RuntimeError('Ошибка подключения к GigaChat; проверьте настройки и сертификат.') from exc

def model(question, context):
    for attempt in range(2):
        try:
            return _model_once(question, context)
        except RuntimeError as exc:
            retryable = str(exc) in ('Некорректный формат ответа GigaChat.', 'Истекло время ожидания GigaChat.', 'GigaChat вернул HTTP 429.', 'GigaChat вернул HTTP 500.', 'GigaChat вернул HTTP 502.', 'GigaChat вернул HTTP 503.', 'GigaChat вернул HTTP 504.')
            if not retryable or attempt: raise


def validate(result, context, direct=False):
    if not isinstance(result,dict) or not isinstance(result.get('answer'),str) or result.get('confidence') not in ('high','medium','low') or not isinstance(result.get('needs_review'),bool) or not isinstance(result.get('sources'),list): raise ValueError('Неверная схема ответа модели.')
    sources=[]
    shared_docs=set()
    unique_docs=set()
    for s in result['sources']:
        if not isinstance(s,dict) or not isinstance(s.get('quote'),str) or not s['quote'].strip(): raise ValueError('Некорректная цитата.')
        if direct:
            if s['quote'] not in context: raise ValueError('Цитата отсутствует в контексте.')
            sources.append({'quote':s['quote']})
        else:
            # Ignore letter case only; recover exact original characters for display.
            matches=[]
            for row in context:
                text=row['snippet_text']; quote=s['quote']
                match=re.search(re.escape(quote),text,re.IGNORECASE)
                if match: matches.append((row,text[match.start():match.end()]))
            ids={row['document_id'] for row,_ in matches}
            if s.get('document_id') not in ids: raise ValueError('Цитата отсутствует в указанном источнике.')
            originals={quote for row,quote in matches if row['document_id']==s['document_id']}
            if len(originals)!=1: raise ValueError('Цитата неоднозначна внутри документа.')
            sources.append({'document_id':s['document_id'],'quote':originals.pop()})
            (unique_docs if len(ids)==1 else shared_docs).add(s['document_id'])
    for doc_id in shared_docs:
        situations=[r for r in context if r['document_id']==doc_id and r['snippet_text'].lower().startswith('ситуация:')]
        if doc_id not in unique_docs or len(situations)!=1: raise ValueError('Повторяющаяся цитата: недостаточно подтверждений обстоятельств в указанном документе.')
    if not sources or result['confidence']=='low' or result['needs_review']: raise ValueError('Недостаточно подтверждённых данных или модель запросила проверку.')
    cases=result.get('cases',[])
    if not isinstance(cases,list): raise ValueError('Неверный формат случаев.')
    checked=[]
    if not direct:
        for case in cases:
            if not isinstance(case,dict): continue
            doc_id=case.get('document_id')
            quotes=case.get('quotes')
            if not isinstance(quotes,list) or not quotes: continue
            quotes=[q.get('quote') if isinstance(q,dict) and q.get('document_id',doc_id)==doc_id else q for q in quotes]
            cs=[source for source in sources if source['document_id']==doc_id and any(isinstance(q,str) and source['quote'].lower()==q.lower() for q in quotes)]
            if len(cs)!=len(quotes) or not isinstance(case.get('situation'),str) or not isinstance(case.get('position'),str) or (case.get('outcome') is not None and not isinstance(case['outcome'],str)): continue
            meta=next(r for r in context if r['document_id']==doc_id)
            checked.append({'document_id':doc_id, 'situation':case['situation'], 'position':case['position'], 'outcome':case.get('outcome'), 'sources':cs,'title':meta.get('title',''),'source_type':meta.get('source_type','иной')})
        for source in sources:
            doc_id=source['document_id']
            if any(c['document_id']==doc_id for c in checked): continue
            meta=next(r for r in context if r['document_id']==doc_id)
            doc_sources=[x for x in sources if x['document_id']==doc_id]
            # Only recover explicitly labelled, unique fragments; never infer missing values.
            parts=[r['snippet_text'] for r in context if r['document_id']==doc_id]
            def labelled(label):
                found=[x for x in parts if x.lower().startswith(label.lower()+':')]
                return found[0] if len(found)==1 else None
            situation=labelled('Ситуация'); position=labelled('Позиция'); outcome=labelled('Итог')
            extra=[{'document_id':doc_id,'quote':x} for x in (situation,position,outcome) if x and not any(y['quote']==x for y in doc_sources)]
            sources.extend(extra)
            checked.append({'document_id':doc_id, 'situation':situation or 'Обстоятельства уточните в документе.', 'position':position or 'См. цитаты из документа.', 'outcome':outcome, 'sources':doc_sources+extra, 'title':meta.get('title',''), 'source_type':meta.get('source_type','иной')})
        # A verified quote does not by itself verify the model's individual fields.
        for case in checked:
            doc_id=case['document_id']
            parts=[r['snippet_text'] for r in context if r['document_id']==doc_id]
            for key,label,fallback in (('situation','Ситуация','Обстоятельства уточните в документе.'), ('position','Позиция','См. цитаты из документа.'), ('outcome','Итог',None)):
                found=[p for p in parts if p.lower().startswith(label.lower()+':')]
                if len(found)==1:
                    value=found[0]
                    source={'document_id':doc_id,'quote':value}
                    if source not in case['sources']: case['sources'].append(source)
                    if source not in sources: sources.append(source)
                    case[key]=value
                else:
                    value=case.get(key)
                    confirmed=(len(found)==0 and isinstance(value,str) and len(value.strip())>=3 and any(value.strip().lower() in s['quote'].lower() for s in case['sources']))
                    if not confirmed: case[key]=fallback
        if not checked: raise ValueError('Нет подтверждённых случаев.')
    return {'answer':result['answer'],'sources':sources,'confidence':result['confidence'],'needs_review':False,'cases':checked}

def safe(reason): return {'answer':'Недостаточно подтверждённых данных. Требуется ручная проверка.','sources':[],'confidence':'low','needs_review':True,'cases':[],'review_reason':reason}

def ask(question):
    if not isinstance(question,str) or not question.strip() or len(question)>10000: raise ValueError('Укажите вопрос до 10 000 символов.')
    context=search(question)
    try:
        if not context: raise ValueError('Подходящие фрагменты не найдены.')
        try:
            answer=validate(model(question,context),context)
        except ValueError as exc:
            if str(exc) not in ('Цитата отсутствует в указанном источнике.', 'Цитата неоднозначна внутри документа.', 'Повторяющаяся цитата: недостаточно подтверждений обстоятельств в указанном документе.'): raise
            # One additional attempt; the same strict validation still applies.
            answer=validate(model(question,context),context)
    except (ValueError,RuntimeError) as exc: answer=safe(str(exc))
    answer['run_id']=ident()
    with connect() as db: db.execute('INSERT INTO qa_runs VALUES (?,?,?,?,?,?,?,?)',(answer['run_id'],now(),question,answer['answer'],json.dumps(answer['sources'],ensure_ascii=False),int(answer['needs_review']),answer.get('review_reason'),json.dumps(answer['cases'],ensure_ascii=False)))
    return answer

class Handler(BaseHTTPRequestHandler):
    def respond(self, code, data, content_type='application/json; charset=utf-8'):
        b=(json.dumps(data,ensure_ascii=False).encode() if content_type.startswith('application/json') else data)
        self.send_response(code); self.send_header('Content-Type',content_type); self.send_header('Content-Length',str(len(b))); self.end_headers(); self.wfile.write(b)
    def process(self):
        start=time.monotonic(); inp={}; out={}; error=None; code=200
        path=self.path.split('?')[0]; action=self.command+' '+path
        try:
            if self.command=='GET' and path=='/': return self.respond(200,(ROOT/'index.html').read_bytes(),'text/html; charset=utf-8')
            if self.command=='POST':
                length=int(self.headers.get('Content-Length','0'))
                if length<=0 or length>MAX_BODY: raise ValueError('Неверный размер запроса.')
                raw=self.rfile.read(length)
                if path=='/kb/upload':
                    msg=BytesParser(policy=default).parsebytes(('Content-Type: '+self.headers.get('Content-Type','')+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+raw)
                    if not msg.is_multipart(): raise ValueError('Ожидается загрузка файла.')
                    fields={}; filepart=None
                    for p in msg.iter_parts():
                        name=p.get_param('name',header='content-disposition')
                        if name=='file': filepart=p
                        elif name: fields[name]=p.get_content()
                    if filepart is None: raise ValueError('Выберите файл.')
                    filename=filepart.get_filename() or ''
                    inp={'filename':Path(filename).name}
                    fields['title']=fields.get('title') or Path(filename).name
                    fields['text']=extract(filename,filepart.get_payload(decode=True))
                    out=add_document(fields)
                else:
                    try: inp=json.loads(raw)
                    except (ValueError,UnicodeDecodeError): raise ValueError('Ожидается корректный JSON.')
                    if not isinstance(inp,dict): raise ValueError('Ожидается JSON-объект.')
                    if path=='/kb/documents': out=add_document(inp)
                    elif path=='/kb/ask': out=ask(inp.get('question'))
                    elif path=='/ai/answer_with_sources':
                        q,c=inp.get('question'),inp.get('context')
                        if not isinstance(q,str) or not q.strip() or not isinstance(c,str) or not c.strip(): raise ValueError('Нужны question и context.')
                        try: out=validate(model(q,c),c,True)
                        except (ValueError,RuntimeError) as exc: out=safe(str(exc))
                    else: code=404; out={'error':'Не найдено.'}
            elif self.command=='GET':
                with connect() as db:
                    if path=='/kb/documents': out=[dict(r) for r in db.execute('SELECT id,title,created_at,source_type,source_date,external_url FROM documents ORDER BY created_at DESC')]
                    elif path.startswith('/kb/documents/'):
                        row=db.execute('SELECT * FROM documents WHERE id=?',(path.rsplit('/',1)[-1],)).fetchone()
                        if row is None: code=404; out={'error':'Документ не найден.'}
                        else: out=dict(row)
                    elif path=='/kb/history': out=[dict(r) for r in db.execute('SELECT * FROM qa_runs ORDER BY created_at DESC LIMIT 100')]
                    elif path=='/kb/audit': out=[dict(r) for r in db.execute('SELECT * FROM audit_runs ORDER BY created_at DESC LIMIT 100')]
                    elif path=='/kb/export': out=[dict(r) for r in db.execute('SELECT * FROM qa_runs ORDER BY created_at DESC')]
                    else: code=404; out={'error':'Не найдено.'}
            else: code=405; out={'error':'Метод не поддерживается.'}
        except (ValueError,TypeError) as exc: code=400; error=str(exc); out={'error':error}
        except Exception: code=500; error='Внутренняя ошибка.'; out={'error':error}
        review=out.get('review_reason') if isinstance(out,dict) else None
        audit(action, inp, out, 'error' if code>=400 else ('needs_review' if review else 'ok'), error or review, start)
        self.respond(code,out)
    do_GET=process
    do_POST=process
    def log_message(self, format, *args): pass

if __name__=='__main__':
    init(); ThreadingHTTPServer((os.getenv('KB_HOST','127.0.0.1'), int(os.getenv('PORT','8000'))),Handler).serve_forever()
