#!/usr/bin/env python3
"""Evaluate synthetic fixtures in a temporary database; never read the user's database."""
import argparse
import json
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
import server


def load_lines(path):
    return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]


def main():
    parser=argparse.ArgumentParser(description='Проверка на синтетическом наборе в отдельной временной БД.')
    parser.add_argument('--output',type=Path,help='Новый файл JSON с результатами; существующий файл не перезаписывается.')
    args=parser.parse_args()
    if args.output and args.output.exists(): parser.error('Файл результатов уже существует; выберите новое имя.')
    docs=load_lines(ROOT/'tests_data/kb_documents.jsonl')
    questions=load_lines(ROOT/'tests_data/kb_questions.jsonl')
    if len({d['title'] for d in docs})!=len(docs): raise ValueError('Названия учебных документов должны быть уникальными.')
    started=time.monotonic()
    with tempfile.TemporaryDirectory(prefix='homework_kb_eval_') as tmp:
        server.DB=str(Path(tmp)/'eval.db');server.init()
        ids={server.add_document(d)['document_id']:d['title'] for d in docs}
        rows=[]
        for n,q in enumerate(questions,1):
            before=time.monotonic();result=server.ask(q['question']);seconds=round(time.monotonic()-before,2)
            found=sorted({ids[s['document_id']] for s in result['sources']})
            expected=[q['expected_document']] if q.get('expected_document') else []
            passed=found==expected and result['needs_review']==q['expected_needs_review']
            row={'number':n,'question':q['question'],'expected_documents':expected,'found_documents':found,'expected_needs_review':q['expected_needs_review'],'actual_needs_review':result['needs_review'],'missing_documents':sorted(set(expected)-set(found)),'extra_documents':sorted(set(found)-set(expected)),'review_reason':result.get('review_reason'),'seconds':seconds,'passed':passed}
            rows.append(row)
            print(f"{n}: {'OK' if passed else 'FAIL'}; документов={len(found)}; проверка={result['needs_review']}; секунд={seconds}; причина={result.get('review_reason') or 'нет'}",flush=True)
        report={'model':os.getenv('GIGACHAT_MODEL','GigaChat-2'),'documents':len(docs),'questions':len(questions),'passed':sum(x['passed'] for x in rows),'average_seconds':round(statistics.mean(x['seconds'] for x in rows),2) if rows else None,'total_seconds':round(time.monotonic()-started,2),'results':rows}
    print(f"Строгий результат: {report['passed']}/{report['questions']}; среднее время {report['average_seconds']} с",flush=True)
    if args.output:
        with args.output.open('x',encoding='utf-8') as f:json.dump(report,f,ensure_ascii=False,indent=2)
        print('Результат сохранён:',args.output,flush=True)
    return 0 if report['passed']==report['questions'] else 1

if __name__=='__main__':sys.exit(main())
