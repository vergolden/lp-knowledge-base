import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import server

class CoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); server.DB=str(Path(self.tmp.name)/'test.db'); server.init()
    def tearDown(self): self.tmp.cleanup()
    def test_document_search_and_safe_response(self):
        doc=server.add_document({'title':'Учебный случай', 'text':'Оператор уничтожил документы. Суд назначил штраф.'})
        self.assertEqual(server.search('Какой штраф за уничтожение документов?')[0]['document_id'],doc['document_id'])
        old=server.model
        try:
            server.model=lambda *a: (_ for _ in ()).throw(RuntimeError('нет модели'))
            result=server.ask('Какой штраф за уничтожение документов?')
        finally: server.model=old
        self.assertTrue(result['needs_review']); self.assertEqual(result['sources'],[])
        with server.connect() as db: self.assertEqual(db.execute('SELECT count(*) FROM qa_runs').fetchone()[0],1)
    def test_search_groups_document_snippets_in_original_order(self):
        first=server.add_document({'title':'Первый','text':'Анкеты уничтожены.\n\nУчебный суд вынес предупреждение.\n\nДополнительные обстоятельства.'})['document_id']
        second=server.add_document({'title':'Второй','text':'Анкеты переданы подрядчику.\n\nУчебный регулятор вынес решение.'})['document_id']
        rows=server.search('Анкеты и учебный суд')
        ids=[x['document_id'] for x in rows]
        self.assertIn(first,ids); self.assertIn(second,ids)
        for doc_id in (first,second):
            positions=[r['position'] for r in rows if r['document_id']==doc_id]
            self.assertEqual(positions,sorted(positions))
            indices=[i for i,x in enumerate(ids) if x==doc_id]
            self.assertEqual(indices,list(range(min(indices),max(indices)+1)))

    def test_quote_and_cases(self):
        context=[{'document_id':'1','snippet_text':'Суд назначил штраф.'}]
        data={'answer':'Суд назначил штраф.', 'confidence':'high','needs_review':False,'sources':[{'document_id':'1','quote':'Суд назначил штраф.'}],'cases':[{'document_id':'1','situation':'Случай','position':'Штраф','outcome':None,'quotes':['Суд назначил штраф.']}]}
        self.assertFalse(server.validate(data,context)['needs_review'])
        data['sources'][0]['quote']='Выдуманная цитата'
        with self.assertRaises(ValueError): server.validate(data,context)
    def test_retry_model_only_for_transient_failures(self):
        from unittest.mock import patch
        with patch.object(server,'_model_once',side_effect=[RuntimeError('Некорректный формат ответа GigaChat.'), {'ok':True}]) as call:
            self.assertEqual(server.model('q','c'),{'ok':True})
            self.assertEqual(call.call_count,2)
        with patch.object(server,'_model_once',side_effect=RuntimeError('GigaChat вернул HTTP 401.')) as call:
            with self.assertRaises(RuntimeError): server.model('q','c')
            self.assertEqual(call.call_count,1)

    def test_quote_case_is_restored_without_accepting_paraphrase(self):
        context=[{'document_id':'1','snippet_text':'Суд вынес предупреждение.', 'title':'Учебный','source_type':'иной'}]
        data={'answer':'Предупреждение.', 'confidence':'high', 'needs_review':False,'sources':[{'document_id':'1','quote':'суд вынес предупреждение.'}], 'cases':[]}
        self.assertEqual(server.validate(data,context)['sources'][0]['quote'],'Суд вынес предупреждение.')
        data['sources'][0]['quote']='суд не вынес предупреждение.'
        with self.assertRaises(ValueError): server.validate(data,context)

    def test_ambiguous_quote(self):
        context=[{'document_id':'1','snippet_text':'Одинаковая цитата'},{'document_id':'2','snippet_text':'Одинаковая цитата'}]
        data={'answer':'x','confidence':'high','needs_review':False,'sources':[{'document_id':'1','quote':'Одинаковая цитата'}]}
        with self.assertRaises(ValueError): server.validate(data,context)

    def test_shared_quote_requires_document_evidence_and_situation(self):
        context=[{'document_id':'1','snippet_text':'Ситуация: анкеты уничтожены.'}, {'document_id':'1','snippet_text':'Позиция: нужен акт.'}, {'document_id':'1','snippet_text':'Итог: учебная мера.'}, {'document_id':'2','snippet_text':'Ситуация: документы переданы.'}, {'document_id':'2','snippet_text':'Итог: учебная мера.'}]
        model={'answer':'Учебный случай','confidence':'high','needs_review':False,'sources':[{'document_id':'1','quote':'Позиция: нужен акт.'},{'document_id':'1','quote':'Итог: учебная мера.'}], 'cases':[]}
        result=server.validate(model,context)
        self.assertEqual(result['cases'][0]['situation'],'Ситуация: анкеты уничтожены.')
        self.assertEqual(result['cases'][0]['outcome'],'Итог: учебная мера.')
        model['sources'][0]['document_id']='2'
        with self.assertRaisesRegex(ValueError,'отсутствует в указанном источнике'): server.validate(model,context)
        model['sources']=[{'document_id':'1','quote':'Итог: учебная мера.'}]
        with self.assertRaisesRegex(ValueError,'Повторяющаяся цитата'): server.validate(model,context)
        model['sources']=[{'document_id':'1','quote':'Позиция: нужен выдуманный акт.'}]
        with self.assertRaisesRegex(ValueError,'отсутствует в указанном источнике'): server.validate(model,context)
    def test_docx_and_empty(self):
        data=io.BytesIO()
        with ZipFile(data,'w') as z:z.writestr('word/document.xml','<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>Учебный текст</w:t></w:r></w:p></w:body></w:document>')
        self.assertEqual(server.extract('case.docx',data.getvalue()),'Учебный текст')
        with self.assertRaises(ValueError): server.add_document({'title':'x','text':' '})
    def test_recover_unique_labelled_fragments(self):
        context=[{'document_id':'1','snippet_text':s,'title':'Учебный','source_type':'иной'} for s in ('Ситуация: учебные анкеты уничтожены.', 'Позиция: нужен учебный акт.', 'Итог: учебное предупреждение.')]
        model={'answer':'Нужен учебный акт.', 'confidence':'high', 'needs_review':False, 'sources':[{'document_id':'1','quote':'Позиция: нужен учебный акт.'}], 'cases':[]}
        result=server.validate(model,context)
        case=result['cases'][0]
        self.assertEqual(case['situation'],context[0]['snippet_text'])
        self.assertEqual(case['outcome'],context[2]['snippet_text'])
        self.assertEqual(len(result['sources']),3)
        context.append({'document_id':'1','snippet_text':'Итог: другая учебная мера.','title':'Учебный','source_type':'иной'})
        self.assertIsNone(server.validate(model,context)['cases'][0]['outcome'])

    def test_model_fields_are_verified_and_unique_labels_recovered(self):
        for situation,position in (('Бумажные анкеты уничтожены подрядчиком.','Суд указал на недостаточность подтверждений уничтожения.'), ('Сотрудник получил доступ к закрытому архиву.','Суд указал на необходимость разграничения доступа.')):
            context=[{'document_id':'1','snippet_text':s,'title':'Учебный','source_type':'иной'} for s in ('Ситуация: '+situation, 'Позиция: '+position, 'Итог: учебная мера.')]
            model={'answer':situation,'confidence':'high','needs_review':False,'sources':[{'document_id':'1','quote':context[0]['snippet_text']}], 'cases':[{'document_id':'1','situation':situation,'position':'2','outcome':None,'quotes':[context[0]['snippet_text']]}]}
            case=server.validate(model,context)['cases'][0]
            self.assertEqual(case['position'],context[1]['snippet_text'])
            self.assertEqual(case['outcome'],context[2]['snippet_text'])
            self.assertEqual(len(case['sources']),3)

    def test_search_includes_distant_labelled_fields_and_ambiguity(self):
        doc=server.add_document({'title':'Учебный','text':'Ситуация: анкеты уничтожены.\n\nОбстоятельство: учебное.\n\nПозиция: нужен акт.\n\nИтог: предупреждение.\n\nИтог: иная мера.'})['document_id']
        rows=server.search('анкеты уничтожены')
        snippets=[r['snippet_text'] for r in rows if r['document_id']==doc]
        self.assertIn('Позиция: нужен акт.',snippets)
        self.assertEqual(sum(s.startswith('Итог:') for s in snippets),2)

    def test_unconfirmed_or_ambiguous_fields_not_shown(self):
        context=[{'document_id':'1','snippet_text':'Суд рассмотрел учебный случай.'}, {'document_id':'2','snippet_text':'Позиция: чужой документ.'}]
        model={'answer':'Учебный случай.','confidence':'high','needs_review':False,'sources':[{'document_id':'1','quote':context[0]['snippet_text']}], 'cases':[{'document_id':'1','situation':'Суд рассмотрел учебный случай.','position':'2','outcome':'Выдуманный итог','quotes':[context[0]['snippet_text']]}]}
        case=server.validate(model,context)['cases'][0]
        self.assertEqual(case['situation'],context[0]['snippet_text'])
        self.assertEqual(case['position'],'См. цитаты из документа.')
        self.assertIsNone(case['outcome'])
        context.extend([{'document_id':'1','snippet_text':'Позиция: первое.'},{'document_id':'1','snippet_text':'Позиция: второе.'}])
        self.assertEqual(server.validate(model,context)['cases'][0]['position'],'См. цитаты из документа.')

    def test_unconfirmed_quote_retry_remains_strict(self):
        from unittest.mock import patch
        server.add_document({'title':'Учебный','text':'Учебный суд вынес предупреждение.'})
        invalid={'answer':'x','confidence':'high','needs_review':False,'sources':[{'document_id':'fake','quote':'выдуманная цитата'}],'cases':[]}
        with patch.object(server,'model',return_value=invalid) as call:
            result=server.ask('Что вынес учебный суд?')
        self.assertTrue(result['needs_review']);self.assertEqual(result['sources'],[]);self.assertEqual(call.call_count,2)

    def test_missing_source(self):
        result=server.ask('Несуществующий квазикристалл')
        self.assertTrue(result['needs_review']);self.assertIn('не найдены',result['review_reason'])

if __name__=='__main__': unittest.main()
