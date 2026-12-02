import importlib.util
from datetime import timedelta
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from labagent.engine import diagnose


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('b_evaluator', ROOT / 'scripts/evaluate_b.py')
b = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(b)


class BEvaluationTests(unittest.TestCase):
    def test_explicit_env_uses_only_its_model_settings_without_copying(self):
        path = Mock()
        overrides = {'LABAGENT_LLM_URL': 'https://example.invalid/chat', 'LABAGENT_LLM_MODEL': 'demo-model',
                     'LABAGENT_LLM_KEY': 'test-value', 'PORT': '9999'}
        with patch.dict(os.environ, {'LABAGENT_LLM_KEY': 'old', 'LABAGENT_LLM_THINKING': 'old', 'PORT': '8120'}, clear=True), \
                patch.object(b.model, 'read_env', return_value=overrides):
            b.load_model_settings(path)
            self.assertEqual(os.environ['LABAGENT_LLM_KEY'], 'test-value')
            self.assertEqual(os.environ['PORT'], '8120')
            self.assertNotIn('LABAGENT_LLM_THINKING', os.environ)
        with patch.object(b.model, 'read_env', return_value={'LABAGENT_LLM_MODEL': 'demo-model'}):
            with self.assertRaisesRegex(ValueError, 'LABAGENT_LLM_KEY'):
                b.load_model_settings(path)

    def test_single_model_probe_excludes_content_and_benchmark_data(self):
        completion = Mock(return_value={'content': 'unused provider text', '_meta': {
            'provider': 'DeepSeek', 'model': 'deepseek-flash', 'elapsed_ms': 19, 'usage': {'total_tokens': 9}}})
        result = b.probe_model(completion)
        self.assertEqual(result, {'status': 'ok', 'provider': 'DeepSeek', 'model': 'deepseek-flash',
                                  'elapsed_ms': 19, 'usage': {'total_tokens': 9}})
        completion.assert_called_once_with([{'role': 'user', 'content': 'Connectivity check. Reply only: OK'}], max_tokens=128)

    def test_knowledge_uses_per_case_materials_with_same_base_prompt(self):
        inputs = {'b001': {'question': '检查地址', 'configs': {'R1': 'interface GE0/0/0\n ip address 10.1.1.1 24'}},
                  'b002': {'question': '检查区域', 'configs': {'R2': 'ospf 1\n area 1\n authentication cipher dont-index'}}}
        query = Mock(return_value={'results': []})
        with patch.object(b.knowledge, 'search', query):
            direct = list(b.model_requests(inputs, 'model-direct'))
            enhanced = list(b.model_requests(inputs, 'model-knowledge'))
        queries = [call.args[0] for call in query.call_args_list]
        self.assertIn('10.1.1.1', queries[0])
        self.assertIn('area 1', queries[1])
        self.assertNotIn('dont-index', queries[1])
        for a, k in zip(direct, enhanced):
            self.assertEqual(b.make_messages(a)[0], b.make_messages(k)[0])
            self.assertEqual(a['input'], k['input'])
            self.assertNotIn('retrieval_query', b.make_messages(k)[1]['content'])

    def test_parsed_link_evidence_uses_endpoint_configuration_and_preserves_the_base_request(self):
        data = b.read(b.DATA / 'cases/15_multiarea.json')
        cases = {'case': {key: data[key] for key in ('configs', 'topology', 'requirements')}}
        base, = b.model_requests(cases, 'model-direct')
        enriched, = b.model_requests(cases, 'model-direct', link_evidence='parsed')
        evidence = json.loads(b.make_messages(enriched)[1]['content'])['parsed_links']
        self.assertEqual({key: enriched[key] for key in base}, base)
        self.assertNotIn('parsed_links', json.loads(b.make_messages(base)[1]['content']))
        checked, = b.model_requests(cases, 'model-direct', link_evidence='checked')
        self.assertEqual(b.make_messages(checked)[1], b.make_messages(enriched)[1])
        self.assertEqual(checked['instruction'], base['instruction'] + b.LINK_EVIDENCE_CHECKS)
        self.assertEqual([link.get('expected_ospf_area') for link in evidence], [None, '0.0.0.1'])
        policy, = b.parsed_link_evidence(b.read(b.DATA / 'cases/12_policy.json'))
        self.assertEqual(policy['expected_ospf_area'], '0.0.0.0')
        self.assertEqual([end['ospf_bindings'][0]['area'] for end in evidence[1]['endpoints']],
                         ['0.0.0.1', '0.0.0.1'])
        for end in evidence[1]['endpoints']:
            for row in end['config_lines'] + end['ospf_bindings'][0]['config_lines']:
                self.assertEqual(data['configs'][row['device']].splitlines()[row['line'] - 1].strip(), row['text'])

        unsupported = b.read(b.DATA / 'cases/11_unsupported.json')
        unknown = b.parsed_link_evidence(unsupported)[0]['endpoints'][1]
        self.assertEqual(len(unknown['unparsed_ospf_line_numbers']), 1)
        self.assertNotIn('DEMO_ONLY', json.dumps(unknown))
        missing = b.parsed_link_evidence(b.read(b.DATA / 'cases/10_missing.json'))[0]['endpoints'][1]
        self.assertEqual(missing['config_coverage'], 'device_config_missing')

    def test_model_row_and_missing_usage(self):
        record = {'case_id': 'b001', 'instruction': 'JSON', 'input': {}}
        raw = '{"case_id":"b001","status":"fault_found","findings":[],"unknowns":[]}'
        call = Mock(return_value={'content': '```json\n' + raw + '\n```', '_meta': {'usage': {'total_tokens': 122}}})
        row = b.predict(record, 800, call)
        self.assertEqual(row['status'], 'fault_found')
        self.assertEqual(call.call_args.kwargs, {'max_tokens': 800})
        bad = b.predict(record, 800, Mock(return_value={'content': raw.replace('b001', 'b002')}))
        self.assertEqual(bad['request_error'], 'invalid_json_or_case_id')
        stats = b.summarize_runtime({str(i): {'result': r, 'elapsed_ms': r['elapsed_ms']} for i, r in enumerate((row, bad))})
        self.assertEqual(stats['usage']['total_tokens'], {'total': 122, 'reported_calls': 1})

    def test_comparison_keeps_unrun_modes_pending_and_rejects_mixed_labels(self):
        fields = ('state_agreement', 'strict_case_agreement', 'fault_location', 'normal_false_alarm', 'unknown_handling')
        rule = {'mode': 'rules', 'version': 'v1', 'manifest_sha256': 'inputs', 'labels_sha256': 'labels',
                'candidate_count': 60, 'metrics': {key: b.score(1, 2) for key in fields}}
        model = {**rule, 'mode': 'model-direct'}
        self.assertIn('| 状态吻合 | 1/2（50.0%） | 待运行 | 待运行 |', b.comparison([rule]))
        self.assertIn('| 状态吻合 | 1/2（50.0%） | 1/2（50.0%） | 待运行 |', b.comparison([rule, model]))
        with self.assertRaisesRegex(ValueError, '标签版本'):
            b.comparison([rule, {**model, 'labels_sha256': 'other'}])
        old_evidence = {'origin': 'configured_chat_completion', 'parsed_links': True}
        saved_model = {**model, 'external_prediction_source': old_evidence}
        knowledge_model = {**saved_model, 'mode': 'model-knowledge',
                           'external_prediction_source': {**old_evidence, 'link_evidence': 'parsed'}}
        self.assertIn('状态吻合', b.comparison([saved_model, knowledge_model]))
        knowledge_model['external_prediction_source']['link_evidence'] = 'checked'
        with self.assertRaisesRegex(ValueError, '链路证据选项'):
            b.comparison([saved_model, knowledge_model])

    def test_paired_comparison_reports_swapped_results_by_case_id(self):
        metrics = {key: b.score(1, 3) for key in (
            'state_agreement', 'strict_case_agreement', 'fault_location', 'normal_false_alarm', 'unknown_handling')}
        expected = {'status': 'awaiting_verification', 'findings': [], 'unknowns': [],
                    'family': 'test', 'condition': 'healthy', 'case_type': 'normal'}
        wrong = {**expected, 'status': 'fault_found'}
        def row(case_id, answer):
            return {'case_id': case_id, 'case_type': 'normal', **b.assess(expected, answer)}
        model = {'origin': 'configured_chat_completion', 'provider': 'test', 'model': 'test-model',
                 'base_inputs_sha256': 'cases', 'temperature': 0.1, 'max_tokens_per_call': 800}
        baseline = {'mode': 'model-knowledge', 'version': 'v1', 'manifest_sha256': 'inputs',
                    'labels_sha256': 'labels', 'candidate_count': 3, 'metrics': metrics,
                    'external_prediction_source': {**model, 'parsed_links': True},
                    'records': [row('b001', wrong), row('b002', expected), row('b003', None)]}
        variant = {**baseline, 'external_prediction_source': {**model, 'link_evidence': 'checked', 'claim_review': True},
                   'records': [row('b003', None), row('b002', wrong), row('b001', expected)]}
        text = b.paired_comparison(baseline, variant)
        self.assertIn('| 严格匹配 | 1/3（33.3%） | 1/3（33.3%） |', text)
        self.assertIn('由错变对 1 例，由对变错 1 例，均匹配 0 例，均未匹配 1 例', text)
        self.assertIn('| b001 | 正常 | 发现故障（状态不符） | 严格匹配 | 由错变对 |', text)
        self.assertIn('| b002 | 正常 | 严格匹配 | 发现故障（状态不符） | 由对变错 |', text)
        self.assertIn('| b003 | 正常 | 无有效预测 | 无有效预测 | 均未匹配 |', text)
        self.assertIn('| 链路证据 | 解析后的链路证据 | 链路证据与核对提示 |', text)
        self.assertIn('| 复核 | 无 | 回复复核 |', text)
        with self.assertRaisesRegex(ValueError, '输入子集'):
            b.paired_comparison(baseline, {**variant, 'external_prediction_source': {**model, 'base_inputs_sha256': 'other'}})
        with self.assertRaisesRegex(ValueError, '标签版本'):
            b.paired_comparison(baseline, {**variant, 'labels_sha256': 'other'})
        with self.assertRaisesRegex(ValueError, '相同模式'):
            b.paired_comparison(baseline, {**variant, 'mode': 'model-direct'})
        with self.assertRaisesRegex(ValueError, '重复'):
            b.paired_comparison(baseline, {**variant, 'records': [variant['records'][0]] * 3})
        with self.assertRaisesRegex(ValueError, '题号'):
            b.paired_comparison(baseline, {**variant, 'records': [row('b004', None), *variant['records'][1:]]})

    @unittest.skipUnless((b.PRIVATE / 'diagnosis_labels.json').is_file(), 'Private B benchmark not distributed')
    def test_benchmark_fixed_split_and_no_answer_fields(self):
        from collections import Counter
        manifest, inputs = b.load_candidate_inputs()
        labels = b.read(b.PRIVATE / 'diagnosis_labels.json')['cases']
        self.assertEqual(set(inputs), set(labels))
        self.assertEqual(manifest['device_verified'], 0)
        self.assertEqual(Counter(row['case_type'] for row in labels.values()), {'fault': 30, 'normal': 18, 'unknown': 12})
        self.assertEqual(Counter(row['family'] for row in labels.values()), {name: 10 for name in {row['family'] for row in labels.values()}})
        self.assertEqual(len({row['family'] for row in labels.values()}), 6)
        for case in inputs.values():
            self.assertEqual(set(case), b.REQUEST_FIELDS)
            self.assertNotIn('observations', case)

    def test_independent_manifest_prepares_requests_and_scores_with_separate_labels(self):
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=runtime) as directory:
            folder = Path(directory)
            pack = folder / 'input-pack'
            (pack / 'inputs').mkdir(parents=True)
            case_path = pack / 'inputs/b001.json'
            source = b.read(b.DATA / 'cases/02_static_ok.json')
            payload = {**{key: source[key] for key in b.REQUEST_FIELDS if key != 'use_llm'}, 'use_llm': False}
            b.write(case_path, payload)
            b.write(pack / 'manifest.json', {
                'version': 'separate-v1', 'origin': 'public configuration fixture',
                'device_verified': 0, 'review_status': 'unittest',
                'cases': [{'id': 'b001', 'file': 'inputs/b001.json', 'sha256': b.digest(case_path)}],
            })
            requests = folder / 'requests.jsonl'
            b.prepare_model(requests, 'model-direct', benchmark_dir=pack)
            request = json.loads(requests.read_text(encoding='utf-8'))
            self.assertEqual(request['input'], payload)
            self.assertEqual(request['case_id'], 'b001')
            labels = folder / 'labels.json'
            label = {'status': 'awaiting_verification', 'findings': [], 'unknowns': [],
                     'family': 'linear', 'condition': 'healthy', 'case_type': 'normal'}
            output = folder / 'report'
            with self.assertRaisesRegex(ValueError, '--labels'):
                b.benchmark(output, 'rules', benchmark_dir=pack)
            b.write(labels, {'version': 'different', 'cases': {'b001': label}})
            with self.assertRaisesRegex(ValueError, '标签版本'):
                b.benchmark(output, 'rules', benchmark_dir=pack, labels_path=labels)
            self.assertFalse(output.exists())
            b.write(labels, {'version': 'separate-v1', 'cases': {'b001': label}})
            b.benchmark(output, 'rules', benchmark_dir=pack, labels_path=labels)
            report = b.read(output / 'evaluation.json')
            self.assertEqual(report['candidate_count'], 1)
            self.assertEqual(report['metrics']['strict_case_agreement'], b.score(1, 1))
            self.assertEqual(report['manifest_sha256'], b.digest(pack / 'manifest.json'))
            self.assertEqual(report['labels_sha256'], b.digest(labels))
            self.assertEqual(report['device_endpoint_counts']['findings'], dict.fromkeys(b.ENDPOINT_LABELS, 0))
            self.assertIn('| 故障 · 设备端点命中 | 0 |', (output / '报告.md').read_text(encoding='utf8'))

            predictions = json.dumps({'case_id': 'b001', **label}) + '\n'
            direct, knowledge = folder / 'direct.jsonl', folder / 'knowledge.jsonl'
            direct.write_text(predictions, encoding='utf-8')
            knowledge.write_text(predictions, encoding='utf-8')
            reproduced = folder / 'reproduced'
            with patch.object(b.model, 'chat_completion', side_effect=AssertionError('unexpected model call')):
                summary = b.reproduce(reproduced, direct, knowledge, benchmark_dir=pack, labels_path=labels)
            self.assertIn('共 1 个候选案例', summary.read_text(encoding='utf-8'))
            self.assertEqual({b.read(reproduced / mode / 'evaluation.json')['labels_sha256'] for mode in b.EVALUATION_MODES},
                             {b.digest(labels)})
            with self.assertRaises(FileExistsError):
                b.reproduce(reproduced, direct, knowledge, benchmark_dir=pack, labels_path=labels)

            knowledge.write_text(predictions * 2, encoding='utf-8')
            incomplete = folder / 'incomplete'
            with self.assertRaisesRegex(ValueError, '重复编号'):
                b.reproduce(incomplete, direct, knowledge, benchmark_dir=pack, labels_path=labels)
            self.assertFalse(incomplete.exists())

    def test_request_audit_checks_original_prompts_passages_and_responses(self):
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        with TemporaryDirectory(dir=runtime) as directory:
            folder = Path(directory)
            benchmark_dir = folder / 'pack'
            (benchmark_dir / 'inputs').mkdir(parents=True)
            payload = b.read(b.DATA / 'cases/02_static_ok.json')
            case_path = benchmark_dir / 'inputs/b001.json'
            b.write(case_path, {key: payload[key] for key in b.REQUEST_FIELDS if key != 'use_llm'} | {'use_llm': False})
            b.write(benchmark_dir / 'manifest.json', {
                'version': 'audit-v1', 'origin': 'public test fixture', 'device_verified': 0,
                'review_status': 'unittest',
                'cases': [{'id': 'b001', 'file': 'inputs/b001.json', 'sha256': b.digest(case_path)}],
            })
            labels = folder / 'labels.json'
            expected = {'status': 'awaiting_verification', 'findings': [], 'unknowns': [],
                        'family': 'linear', 'condition': 'healthy', 'case_type': 'normal'}
            b.write(labels, {'version': 'audit-v1', 'cases': {'b001': expected}})
            direct, enhanced = folder / 'direct.jsonl', folder / 'knowledge.jsonl'
            passage = next(b.knowledge.chunks(b.knowledge.bundled_documents()[0]))
            settings = {'model': 'test-model', 'provider': 'test-provider'}
            response = {'content': json.dumps({'case_id': 'b001', **expected}), '_meta': settings}
            with (patch.object(b.model, 'configured', return_value=True),
                  patch.object(b.model, 'public_config', return_value=settings),
                  patch.object(b.knowledge, 'search', return_value={'results': [passage]})):
                for path, mode in zip((direct, enhanced), b.EVALUATION_MODES[1:]):
                    b.run_model(path, mode, limit=1, max_tokens=256, execute=True, benchmark_dir=benchmark_dir,
                                link_evidence='checked', completion=Mock(return_value=response))
            result = folder / 'valid'
            b.reproduce(result, direct, enhanced, benchmark_dir=benchmark_dir, labels_path=labels, audit_requests=True)
            audit = b.read(result / 'request-audit.json')
            self.assertEqual(audit['case_count'], 1)
            self.assertEqual(audit['checked_link_cases'], 1)
            self.assertEqual(audit['knowledge']['checked_passages'], 1)
            self.assertEqual(audit['receipts']['model-direct']['raw_predictions_verified'], 1)
            with patch.object(b, 'parsed_link_evidence', return_value=[]):
                with self.assertRaisesRegex(ValueError, '链路核对证据与固定配置不一致'):
                    b.audit_model_requests(benchmark_dir, direct, enhanced)

            requests = enhanced.with_suffix('.requests.jsonl')
            metadata_file = enhanced.with_suffix('.meta.json')
            original, metadata = b.read(requests), b.read(metadata_file)
            tampered = {**original, 'retrieved_context': [{**original['retrieved_context'][0], 'content': '替换后的正文'}]}
            requests.write_text(json.dumps(tampered, ensure_ascii=False) + '\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '运行时校验值'):
                b.audit_model_requests(benchmark_dir, direct, enhanced)
            b.write(metadata_file, {**metadata, 'requests_sha256': b.digest(requests)})
            with self.assertRaisesRegex(ValueError, '所引用行的原文'):
                b.reproduce(folder / 'invalid', direct, enhanced, benchmark_dir=benchmark_dir,
                            labels_path=labels, audit_requests=True)
            self.assertFalse((folder / 'invalid').exists())

            requests.write_text(json.dumps(original, ensure_ascii=False) + '\n', encoding='utf-8')
            b.write(metadata_file, {**metadata, 'requests_sha256': b.digest(requests)})
            prediction = b.read(direct)
            direct.write_text(json.dumps({**prediction, 'status': 'fault_found'}) + '\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, '评分字段与模型原始回复不符'):
                b.audit_model_requests(benchmark_dir, direct, enhanced)

    def test_repair_trials_scores_the_selected_action_and_keeps_missing_evidence_visible(self):
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        sample = b.DATA / 'examples/frr_repair_run.json'
        with TemporaryDirectory(dir=runtime) as directory:
            folder = Path(directory)
            trials = []
            selected = (('fix', 'ospf'), ('partial', 'static'), ('missing', 'ospf'), ('healthy', 'ospf'), ('link', 'ospf'))
            for case_id, candidate in selected:
                record = b.read(sample)
                record['run_id'] = case_id
                phase = next(row for row in record['phases'] if row['id'] == candidate)
                if case_id == 'missing':
                    goal = next(item for item in record['goals'] if item['kind'] == 'ping')
                    phase['observations'][goal['device']]['pings'][goal['id']] = 'PING output clipped'
                if case_id == 'healthy':
                    record['phases'][0]['observations'] = phase['observations']
                if case_id == 'link':
                    phase['commands'] = {'R3': ['ip link set dev eth0 up']}
                    before = record['phases'][0]['observations']['R3']
                    after = phase['observations']['R3']
                    after['config'] = before['config']
                    before['interfaces'] = {'eth0': '2: eth0: <BROADCAST> mtu 1500 state DOWN'}
                    after['interfaces'] = {'eth0': '2: eth0: <BROADCAST,UP> mtu 1500 state UP'}
                filename = f'{case_id}.json'
                b.write(folder / filename, record)
                trials.append({'case_id': case_id, 'run': filename, 'candidate': candidate})
            manifest = folder / 'trials.json'
            b.write(manifest, {'trials': trials})
            report = b.repair_trials(manifest)
            self.assertEqual(report['counts'], {'effective': 2, 'ineffective': 1, 'needs_evidence': 1, 'already_passed': 1})
            self.assertEqual(report['repair_effectiveness'], b.score(2, 3))
            fixed, incomplete, missing, healthy, link = report['cases']
            self.assertEqual(link['executed_devices'], ['R3'])
            self.assertEqual((fixed['baseline'], fixed['retest'], fixed['goals']), (1, 3, 3))
            self.assertEqual((incomplete['retest'], incomplete['goals']), (1, 3))
            self.assertTrue(incomplete['unmet_goals'])
            self.assertIn('Ping 收发统计', missing['detail'])
            self.assertEqual(healthy['baseline'], healthy['goals'])

            same_run = {**trials[0], 'case_id': 'duplicate', 'candidate': 'static'}
            b.write(manifest, {'trials': [trials[0], same_run]})
            with self.assertRaisesRegex(ValueError, '实验运行记录重复'):
                b.repair_trials(manifest)

    def test_registered_repair_trials_check_original_choices_and_time_order(self):
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        sample = b.DATA / 'examples/frr_repair_run.json'
        with TemporaryDirectory(dir=runtime) as directory:
            folder = Path(directory)
            trials = []
            for case_id in ('registered', 'late', 'changed', 'archive'):
                run = b.read(sample)
                run['run_id'] = case_id
                candidate = 'static' if case_id == 'archive' else 'ospf'
                chosen = next(phase for phase in run['phases'] if phase['id'] == candidate)
                trial = {'case_id': case_id, 'run': f'{case_id}.json', 'candidate': candidate}
                if case_id != 'archive':
                    plan = {'registered_at': '2000-01-01T00:00:00+00:00', 'commands': chosen['commands']}
                    if case_id == 'late':
                        plan['registered_at'] = run['phases'][0]['captured_at']
                    if case_id == 'changed':
                        plan['commands'] = {'R3': ['interface lo']}
                    trial['plan'] = plan
                b.write(folder / trial['run'], run)
                trials.append(trial)
            manifest = folder / 'trials.json'
            b.write(manifest, {'trials': trials})
            result = b.repair_trials(manifest)
            self.assertEqual(result['repair_effectiveness'], b.score(1, 2))
            self.assertEqual(result['registered_trials']['repair_effectiveness'], b.score(1, 1))
            self.assertEqual(result['registered_trials']['counts'], {'effective': 1, 'needs_evidence': 2})
            self.assertIn('顺序', result['cases'][1]['detail'])
            self.assertIn('与事先登记的方案不同', result['cases'][2]['detail'])

    def test_repair_inputs_exclude_answers_and_bind_the_current_baseline_and_goals(self):
        runtime = ROOT / 'runtime'
        runtime.mkdir(exist_ok=True)
        sample = b.DATA / 'examples/frr_repair_run.json'
        with TemporaryDirectory(dir=runtime) as directory:
            folder = Path(directory)
            record = b.read(sample)
            before, after = record['phases'][0], record['phases'][-1]
            record['goals'][0]['answer'] = 'reference answer'
            before['observations']['R1']['reference_repair'] = 'unavailable to the diagnostician'
            baseline_file = folder / 'observation.json'
            manifest = folder / 'cases.json'
            trial = {'case_id': 'case-01', 'run': baseline_file.name}
            b.write(baseline_file, {**record, 'phases': [before]})
            b.write(manifest, {'trials': [trial]})
            request, = b.prepare_repair_inputs(manifest)
            self.assertEqual(set(request), {'case_id', 'baseline_fingerprint', 'input'})
            self.assertEqual(set(request['input']), {'goals', 'observations'})
            self.assertNotIn('answer', request['input']['goals'][0])
            self.assertNotIn('reference_repair', request['input']['observations']['R1'])
            self.assertNotIn('commands', request['input'])
            self.assertEqual(request['input']['observations']['R1']['config'], before['observations']['R1']['config'])

            checked, = b.prepare_repair_inputs(manifest, checked_goals=True)
            self.assertEqual(checked['baseline_fingerprint'], request['baseline_fingerprint'])
            goal_checks = checked['input'].pop('goal_checks')
            self.assertEqual(checked, request)
            self.assertEqual({row['id'] for row in goal_checks}, {goal['id'] for goal in record['goals']})
            self.assertTrue(all(set(row) == {'id', 'status', 'detail'} for row in goal_checks))
            self.assertEqual(sum(row['status'] == 'passed' for row in goal_checks), 1)

            after['execution_started_at'] = before['captured_at']
            b.write(baseline_file, record)
            self.assertEqual(b.prepare_repair_inputs(manifest), [request])
            plan = {'registered_at': before['captured_at'], 'commands': after['commands'],
                    'baseline_fingerprint': request['baseline_fingerprint']}
            b.write(manifest, {'trials': [{**trial, 'candidate': after['id'], 'plan': plan}]})
            report = b.repair_trials(manifest)
            self.assertEqual(report['registered_trials']['repair_effectiveness'], b.score(1, 1))

            suggestions = folder / 'suggestions.jsonl'
            proposal = {**plan, 'case_id': trial['case_id'], 'received_at': before['captured_at']}
            for updated, match in (({}, 'matched'), ({'commands': {'R1': ['other']}}, 'different'),
                                   ({'received_at': after['captured_at']}, 'out_of_order'),
                                   ({'request_error': 'timeout'}, 'unavailable'), ({'case_id': 'other'}, 'missing')):
                suggestions.write_text(json.dumps({**proposal, **updated}) + '\n', encoding='utf-8')
                linked = b.repair_trials(manifest, suggestions)['model_suggestions']
                self.assertEqual(linked['match_counts'], {match: 1})
                self.assertEqual(linked['without_trial'], int(match == 'missing'))
                self.assertEqual(linked['repair_effectiveness'], b.score(1, 1) if match == 'matched' else b.score(0, 0))

            for change in ('goal', 'baseline', 'execution_time'):
                edited = b.read(baseline_file)
                if change == 'goal':
                    edited['goals'][0]['count'] = 99
                elif change == 'baseline':
                    edited['phases'][0]['observations']['R1']['config'] += '\n! replaced baseline'
                else:
                    edited['phases'][-1]['execution_started_at'] = record['started_at']
                b.write(folder / 'edited.json', edited)
                b.write(manifest, {'trials': [{**trial, 'run': 'edited.json', 'candidate': after['id'], 'plan': plan}]})
                failed, = b.repair_trials(manifest)['cases']
                self.assertEqual(failed['status'], 'needs_evidence')
                self.assertIn('顺序' if change == 'execution_time' else '目标或故障基线', failed['detail'])

    def test_frr_actions_require_correlated_interface_and_peer_captures(self):
        def router(router_id, area, address, flags='BROADCAST,UP'):
            return {'config': f'frr version 10.2\ninterface transit\n ip ospf area {area}\nexit\n'
                              f'router ospf\n ospf router-id {router_id}\nexit\nend',
                    'interfaces': {'transit': f'2: transit: <{flags}> state DOWN'},
                    'kernel_route_output': f'10.12.0.0/24 dev transit proto kernel scope link src {address}'}

        goals = [{'id': 'n1', 'kind': 'ospf_neighbor', 'device': 'R1', 'target': '2.2.2.2', 'peer_address': '10.12.0.2'},
                 {'id': 'n2', 'kind': 'ospf_neighbor', 'device': 'R2', 'target': '1.1.1.1', 'peer_address': '10.12.0.1'}]
        observations = {'R1': router('1.1.1.1', '0', '10.12.0.1'),
                        'R2': router('2.2.2.2', '1', '10.12.0.2')}
        payload = {'observations': observations, 'goals': goals,
                   'goal_checks': [{'id': goal['id'], 'status': 'failed'} for goal in goals]}
        self.assertEqual(b.action_context(payload)['actions'], [])
        requirement = {'id': 'area1', 'kind': 'ospf_interface_area', 'device': 'R1', 'target': 'transit', 'expected': '0'}
        goals.append(requirement)
        context = b.action_context(payload)
        action, = context['actions']
        self.assertEqual((action['device'], action['target_area']), ('R2', '0.0.0.0'))
        self.assertEqual(b.action_commands(action), {'R2': ['configure terminal', 'interface transit',
                                                           'no ip ospf area 0.0.0.1', 'ip ospf area 0.0.0.0', 'end']})
        self.assertEqual(set(context), {'interface_facts', 'actions', 'goal_checks'})
        conflicting = {**requirement, 'id': 'area2', 'device': 'R2', 'expected': '1'}
        goals.append(conflicting)
        self.assertEqual(b.action_context(payload)['actions'], [])
        goals.pop()

        observations['R1'] = router('1.1.1.1', '3', '10.12.0.1')
        observations['R2'] = router('2.2.2.2', '2', '10.12.0.2')
        requirement['expected'] = '0.0.0.2'
        inverse, = b.action_context(payload)['actions']
        self.assertEqual((inverse['device'], inverse['current_area'], inverse['target_area']), ('R1', '0.0.0.3', '0.0.0.2'))

        observations['R1'] = router('1.1.1.1', '0', '10.12.0.1')
        requirement['expected'] = '0'
        observations['R2'] = router('2.2.2.2', '1', '10.12.0.9')
        self.assertEqual(b.action_context(payload)['actions'], [])
        observations['R2'] = router('2.2.2.2', '1', '10.12.0.2', flags='BROADCAST')
        self.assertEqual(b.action_context(payload)['actions'], [])
        goals.append({'id': 'up', 'kind': 'interface_admin_up', 'device': 'R2', 'target': 'transit'})
        payload['goal_checks'].append({'id': 'up', 'status': 'failed'})
        link, = b.action_context(payload)['actions']
        self.assertEqual(b.action_commands(link), {'R2': ['ip link set dev transit up']})

    def test_frr_action_choice_only_compiles_an_offered_action(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            baseline = {'case_id': 'repair-1', 'baseline_fingerprint': 'frozen', 'input': {}}
            supported = {'action_id': 'action-1', 'device': 'R2', 'interface': 'transit', 'kind': 'enable_interface'}
            context = {'actions': [supported], 'interface_facts': {}, 'goal_checks': []}
            for index, (choice, expected) in enumerate((('action-1', None), ('missing-action', 'invalid_repair_suggestion'))):
                response = {'case_id': 'repair-1', 'diagnosis': '接口被管理关闭', 'action_id': choice,
                            'commands': {'R1': ['model-supplied-command']}, 'missing_evidence': []}
                completion = Mock(return_value={'content': json.dumps(response)})
                output = folder / f'actions-{index}.jsonl'
                with (patch.object(b, 'prepare_repair_inputs', return_value=[dict(baseline)]),
                      patch.object(b, 'action_context', return_value=context),
                      patch.object(b.model, 'configured', return_value=True)):
                    b.run_repair_model(folder / 'trials.json', output, limit=1, max_tokens=256, execute=True,
                                       frr_actions=True, completion=completion)
                result = b.read(output)
                self.assertEqual(result.get('request_error'), expected)
                self.assertEqual(result['prompt_mode'], 'frr_actions')
                self.assertEqual(result.get('commands'), None if expected else {'R2': ['ip link set dev transit up']})

    def test_frr_actions_return_local_evidence_request_without_model_call(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            baseline = {'case_id': 'area', 'baseline_fingerprint': 'frozen', 'input': {}}
            output = folder / 'no-action.jsonl'
            completion = Mock()
            context = {'actions': [], 'evidence_request': '补充实验指定的区域。'}
            with (patch.object(b, 'prepare_repair_inputs', return_value=[baseline]),
                  patch.object(b, 'action_context', return_value=context),
                  patch.object(b.model, 'configured', return_value=False)):
                b.run_repair_model(folder / 'trials.json', output, limit=1, max_tokens=256, execute=True,
                                   frr_actions=True, completion=completion)
            result = b.read(output)
            completion.assert_not_called()
            self.assertEqual(result['case_id'], 'area')
            self.assertEqual(result['decision_source'], 'baseline_checks')
            self.assertEqual(result['action_id'], 'needs_information')
            self.assertEqual(result['commands'], {})

    def test_repair_trials_reports_model_output_when_no_candidate_is_executed(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            trials = folder / 'trials.json'
            suggestions = folder / 'model.jsonl'
            b.write(trials, {'trials': []})
            rows = [{'case_id': 'one', 'commands': {'R2': ['interface transit']}},
                    {'case_id': 'two', 'request_error': 'invalid_repair_suggestion'},
                    {'case_id': 'three', 'commands': {}, 'missing_evidence': ['接口状态']}]
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in rows), encoding='utf-8')
            with self.assertRaises(ValueError):
                b.repair_trials(trials)
            report = b.repair_trials(trials, suggestions)
            model = report['model_suggestions']
            self.assertEqual(report['cases'], [])
            self.assertEqual(model['without_trial'], 3)
            self.assertEqual(model['suggestion_counts'],
                             {'with_commands': 1, 'invalid_repair_suggestion': 1, 'needs_information': 1})
            self.assertEqual(model['repair_effectiveness'], b.score(0, 0))

    def test_register_repair_binds_a_reviewed_suggestion_before_retest(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            source = folder / 'run.json'
            cases = folder / 'cases.json'
            output = folder / 'plans' / 'plan.json'
            suggestions = folder / 'suggestions.jsonl'
            run = b.read(b.DATA / 'examples/frr_repair_run.json')
            baseline, retest = run['phases'][0], run['phases'][-1]
            b.write(source, {**run, 'phases': [baseline]})
            b.write(cases, {'trials': [{'case_id': 'live-01', 'run': source.name}]})
            request, = b.prepare_repair_inputs(cases)
            proposal = {'case_id': 'live-01', 'baseline_fingerprint': request['baseline_fingerprint'],
                        'received_at': baseline['captured_at'], 'commands': retest['commands']}
            for changes, error in (({'baseline_fingerprint': 'other'}, '基线或实验目标'),
                                   ({'received_at': '2000-01-01T00:00:00+00:00'}, '接收时间'),
                                   ({'commands': {'R4': ['configure terminal']}}, '可登记命令'),
                                   ({'request_error': 'timeout'}, '可登记命令')):
                suggestions.write_text(json.dumps({**proposal, **changes}) + '\n', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, error):
                    b.register_repair(cases, suggestions, output, 'live-01')
            suggestions.write_text(json.dumps(proposal) + '\n', encoding='utf-8')
            registered = b.register_repair(cases, suggestions, output, 'live-01')
            trial, = registered['trials']
            self.assertEqual((output.parent / trial['run']).resolve(), source)
            self.assertEqual(trial['plan']['commands'], proposal['commands'])
            self.assertEqual(trial['candidate'], 'model-retest')
            self.assertEqual(trial['plan']['baseline_fingerprint'], proposal['baseline_fingerprint'])
            self.assertFalse(output.exists())
            b.write(source, run)
            with self.assertRaisesRegex(ValueError, '尚未复测'):
                b.register_repair(cases, suggestions, output, 'live-01')

    def test_repair_sequence_binds_each_plan_to_the_previous_capture(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            run_path, manifest, suggestions = (folder / name for name in ('run.json', 'trials.json', 'model.jsonl'))
            run = b.read(b.DATA / 'examples/frr_lab02_partial.json')
            baseline, link, restored = run['phases']
            phases = [(baseline, link), (link, restored)]
            trials, responses = [], []
            for index, (before, after) in enumerate(phases, 1):
                captured = b.datetime.fromisoformat(before['captured_at'])
                after['execution_started_at'] = (captured + timedelta(seconds=2)).isoformat()
                trial = {'case_id': f'case-{index}', 'run': run_path.name, 'baseline_phase': before['id'],
                         'candidate': after['id'], 'plan': {'registered_at': (captured + timedelta(seconds=1)).isoformat(),
                         'baseline_fingerprint': b._repair_baseline_fingerprint(run['goals'], before),
                         'commands': after['commands']}}
                trials.append(trial)
                responses.append({**trial['plan'], 'case_id': trial['case_id'], 'received_at': before['captured_at']})
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in responses), encoding='utf-8')
            b.write(run_path, {**run, 'phases': [baseline, link]})
            b.write(manifest, {'trials': [trials[1]]})
            request, = b.prepare_repair_inputs(manifest)
            self.assertEqual(request['baseline_fingerprint'], trials[1]['plan']['baseline_fingerprint'])
            self.assertEqual(request['input']['observations'], link['observations'])
            registered = b.register_repair(manifest, suggestions, folder / 'plan.json', 'case-2')['trials'][0]
            self.assertEqual((registered['baseline_phase'], registered['candidate']), ('partial', 'restore'))
            b.write(run_path, run)
            b.write(manifest, {'trials': trials})
            report = b.repair_trials(manifest, suggestions, sequence=True)
            self.assertEqual(report['sequence']['goal_progress'], [0, 2, 8])
            self.assertEqual(report['sequence']['suggestion_match'], 'matched')
            self.assertEqual(report['sequence']['repair_effectiveness'], b.score(1, 1))
            self.assertEqual(report['repair_effectiveness'], b.score(1, 2))
            with self.assertRaisesRegex(ValueError, '同一实验运行记录重复'):
                b.repair_trials(manifest)
            trials[1]['plan']['baseline_fingerprint'] = trials[0]['plan']['baseline_fingerprint']
            b.write(manifest, {'trials': trials})
            rejected = b.repair_trials(manifest, suggestions, sequence=True)
            self.assertEqual(rejected['sequence']['status'], 'needs_evidence')
            self.assertEqual(rejected['sequence']['repair_effectiveness'], b.score(0, 0))
            trials[1]['baseline_phase'] = 'baseline'
            b.write(manifest, {'trials': trials})
            with self.assertRaisesRegex(ValueError, '上一步的复测作为基线'):
                b.repair_trials(manifest, suggestions, sequence=True)

    def test_repair_batch_keeps_partial_and_unexecuted_cases_in_fixed_roster(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            manifest, roster, suggestions = (folder / name for name in ('plans.json', 'roster.json', 'model.jsonl'))
            entries, plans, responses = [], [], []
            for number, size in enumerate((3, 2, 1), 1):
                case_id = f'case-{number}'
                run = b.read(b.DATA / 'examples/frr_lab02_partial.json')
                run['run_id'] = f'run-{number}'
                run['phases'] = run['phases'][:size]
                for phase in run['phases']:
                    old = b.datetime.fromisoformat(phase['captured_at'])
                    phase['captured_at'] = (old + timedelta(minutes=number)).isoformat()
                path = f'{case_id}.json'
                for index, (before, after) in enumerate(zip(run['phases'], run['phases'][1:]), 1):
                    source = b.datetime.fromisoformat(before['captured_at'])
                    after['execution_started_at'] = (source + timedelta(seconds=2)).isoformat()
                    plan = {'baseline_fingerprint': b._repair_baseline_fingerprint(run['goals'], before),
                            'registered_at': (source + timedelta(seconds=1)).isoformat(), 'commands': after['commands']}
                    step_id = f'{case_id}-step-{index}'
                    plans.append({'case_id': step_id, 'run': path, 'baseline_phase': before['id'],
                                  'candidate': after['id'], 'plan': plan})
                    responses.append({**plan, 'case_id': step_id, 'received_at': before['captured_at']})
                if size < 3:
                    latest = run['phases'][-1]
                    responses.append({'case_id': f'{case_id}-pending', 'commands': {}, 'missing_evidence': ['实验目标'],
                                      'baseline_fingerprint': b._repair_baseline_fingerprint(run['goals'], latest),
                                      'received_at': latest['captured_at']})
                b.write(folder / path, run)
                entries.append({'case_id': case_id, 'run': path})
            entries.append({'case_id': 'case-4', 'run': 'missing.json'})
            b.write(roster, {'trials': entries})
            b.write(manifest, {'trials': plans})
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in responses), encoding='utf-8')
            report = b.repair_batch(manifest, roster, suggestions)
            self.assertEqual([row['status'] for row in report['runs']],
                             ['effective', 'ineffective', 'needs_information', 'needs_evidence'])
            self.assertEqual(report['repair_effectiveness'], b.score(1, 2))
            self.assertEqual(report['model_suggestions']['repair_effectiveness'], b.score(1, 2))
            self.assertEqual(report['execution_coverage'], b.score(2, 4))
            self.assertEqual(report['goal_completion'], b.score(1, 4))
            self.assertEqual(report['partial_progress'], 1)
            self.assertEqual(report['runs'][1]['pending']['case_id'], 'case-2-pending')
            self.assertEqual(report['next_step_counts'], {'needs_information': 2})
            self.assertEqual(report['runs'][0]['goal_progress'], [0, 2, 8])

            followup_dir = folder / 'next'
            followup_dir.mkdir()
            self.assertEqual(b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir), {'trials': []})
            existing = [row for row in responses if row['case_id'] != 'case-2-pending']
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in existing), encoding='utf-8')
            followup = b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir)
            trial, = followup['trials']
            self.assertEqual(trial['case_id'], 'case-2-step-2')
            prior_run = folder / 'case-2.json'
            self.assertEqual((followup_dir / trial['run']).resolve(), prior_run.resolve())
            run = b.read(prior_run)
            phase = run['phases'][-1]
            self.assertEqual(trial['baseline_phase'], phase['id'])
            self.assertEqual(trial['baseline_fingerprint'], b._repair_baseline_fingerprint(run['goals'], phase))
            followup_path = followup_dir / 'cases.json'
            b.write(followup_path, followup)
            prepared, = b.prepare_repair_inputs(followup_path)
            self.assertEqual(prepared['baseline_fingerprint'], trial['baseline_fingerprint'])
            failed = {'case_id': 'case-2-timed-out', 'request_error': 'timeout',
                      'baseline_fingerprint': trial['baseline_fingerprint'], 'received_at': phase['captured_at']}
            existing.append(failed)
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in existing), encoding='utf-8')
            outcome = b.repair_batch(manifest, roster, suggestions)
            self.assertEqual(outcome['runs'][1]['next_step'],
                             {'status': 'request_failed', 'case_id': 'case-2-timed-out', 'error_code': 'timeout'})
            self.assertEqual(b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir), {'trials': []})
            retried, = b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir,
                                      retry_failed=True)['trials']
            self.assertEqual(retried, {**trial, 'case_id': 'case-2-step-2-retry-1'})
            failed['request_error'] = 'authentication_failed'
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in existing), encoding='utf-8')
            self.assertEqual(b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir,
                                            retry_failed=True), {'trials': []})

            ready = {'case_id': trial['case_id'], 'commands': {'R2': ['reviewed area correction']},
                     'missing_evidence': [], 'baseline_fingerprint': trial['baseline_fingerprint'],
                     'received_at': phase['captured_at']}
            existing.append(ready)
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in existing), encoding='utf-8')
            outcome = b.repair_batch(manifest, roster, suggestions)
            self.assertEqual(outcome['runs'][1]['next_step'], {'status': 'awaiting_review', 'case_id': trial['case_id']})
            self.assertEqual(outcome['next_step_counts'], {'awaiting_review': 1, 'needs_information': 1})
            self.assertEqual(b.repair_batch(manifest, roster, suggestions, followup_dir=followup_dir,
                                            retry_failed=True), {'trials': []})

            existing.append({**ready, 'case_id': 'case-2-other-suggestion'})
            suggestions.write_text(''.join(json.dumps(row) + '\n' for row in existing), encoding='utf-8')
            outcome = b.repair_batch(manifest, roster, suggestions)
            self.assertEqual(outcome['runs'][1]['next_step'], {'status': 'multiple_suggestions',
                             'case_ids': [trial['case_id'], 'case-2-other-suggestion']})
            self.assertEqual(outcome['repair_effectiveness'], report['repair_effectiveness'])

            phase['captured_at'] = (b.datetime.fromisoformat(phase['captured_at']) + timedelta(seconds=1)).isoformat()
            b.write(prior_run, run)
            with self.assertRaisesRegex(ValueError, '后续诊断基线已更新'):
                b.prepare_repair_inputs(followup_path)

            b.write(manifest, {'trials': [{**plans[0], 'run': 'not-on-roster.json'}]})
            with self.assertRaisesRegex(ValueError, '未在批次名单'):
                b.repair_batch(manifest, roster, suggestions)

    def test_reviewed_capture_cannot_append_data_from_a_different_run(self):
        from scripts.export_b_frr_lab import export_reviewed_capture

        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            (folder / 'case.txt').write_text('reviewed\n', encoding='utf-8')
            (folder / 'reviewed-profile.txt').write_text('combined\n', encoding='utf-8')
            (folder / 'reviewed-id.txt').write_text('actual-run\n', encoding='utf-8')
            (folder / 'started-at.txt').write_text('2026-11-29T10:00:00+00:00\n', encoding='utf-8')
            output = folder / 'run.json'
            original = {'kind': b.RUN_KIND, 'schema_version': 1, 'run_id': 'other-run'}
            b.write(output, original)
            with self.assertRaisesRegex(ValueError, '同一实验'):
                export_reviewed_capture(folder, output, 'link-restored')
            self.assertEqual(b.read(output), original)

    def test_repair_model_sends_only_fault_material_and_retains_invalid_or_missing_suggestions(self):
        with TemporaryDirectory(dir=ROOT / 'runtime') as directory:
            folder = Path(directory)
            manifest = folder / 'cases.json'
            record_path = folder / 'run.json'
            record = b.read(b.DATA / 'examples/frr_repair_run.json')
            b.write(record_path, record)
            b.write(manifest, {'trials': [{'case_id': 'repair-1', 'run': record_path.name}]})
            base = {'case_id': 'repair-1', 'diagnosis': '依据故障观测判断', 'missing_evidence': []}
            for i, (commands, missing, expected) in enumerate((
                    ({'R3': ['configure terminal']}, [], None),
                    ({}, ['接口状态'], None),
                    ({'other': ['configure terminal']}, [], 'invalid_repair_suggestion'),
                    ({'R3': ['one\ntwo']}, [], 'invalid_repair_suggestion'))):
                completion = Mock(return_value={'content': json.dumps({**base, 'commands': commands,
                                                                        'missing_evidence': missing})})
                output = folder / f'model-{i}.jsonl'
                with patch.object(b.model, 'configured', return_value=True):
                    b.run_repair_model(manifest, output, limit=1, max_tokens=640, execute=True, completion=completion)
                sent = json.loads(completion.call_args.args[0][1]['content'])
                self.assertEqual(set(sent), {'case_id', 'input'})
                self.assertEqual(set(sent['input']), {'goals', 'observations'})
                row = b.read(output)
                self.assertEqual(row.get('request_error'), expected)
                self.assertEqual(row['baseline_fingerprint'], b.prepare_repair_inputs(manifest)[0]['baseline_fingerprint'])
                self.assertIn('received_at', row)
                self.assertEqual(row.get('commands'), commands if expected is None else None)

            record['phases'][0]['observations']['R1']['config'] += '\n! api_key example-sensitive'
            b.write(record_path, record)
            with patch.object(b.model, 'configured', return_value=True):
                with self.assertRaisesRegex(ValueError, '疑似凭据'):
                    b.run_repair_model(manifest, folder / 'sensitive.jsonl', limit=1, max_tokens=640, execute=True,
                                       completion=completion)

    def test_strict_judgment_detects_wrong_side_missing_answer_and_extra_finding(self):
        expected = {'status': 'fault_found', 'findings': [{'code': 'AREA_POLICY_VIOLATION', 'link_id': 'L1', 'devices': ['R2']}], 'unknowns': []}
        bad = {**expected, 'findings': [{**expected['findings'][0], 'devices': ['R1']}]}
        self.assertTrue(b.assess(expected, bad)['state_match'])
        self.assertFalse(b.assess(expected, bad)['strict_match'])
        self.assertFalse(b.assess(expected, None)['strict_match'])
        extra = {**expected, 'findings': expected['findings'] + [{**expected['findings'][0], 'link_id': 'L2'}]}
        self.assertFalse(b.assess(expected, extra)['strict_match'])

    def test_device_endpoint_counts_separate_link_scope_and_grouping(self):
        left = {'code': 'AREA_POLICY_VIOLATION', 'link_id': 'L1', 'devices': ['R1']}
        right = {**left, 'devices': ['R2']}
        subnet = {'code': 'SUBNET_MISMATCH', 'link_id': 'L2', 'devices': ['R2', 'R3']}
        partial = {**subnet, 'devices': ['R3']}
        missing = {'code': 'MISSING_IP', 'link_id': 'L3', 'devices': ['R3']}

        def result(findings, unknowns=(), *, status='fault_found'):
            return {'status': status, 'findings': list(findings), 'unknowns': list(unknowns)}

        rows = [
            b.assess(result([left, right]), result([{**left, 'devices': ['R1', 'R2']}], status='awaiting_verification')),
            b.assess(result([subnet]), result([partial, {**partial, 'link_id': 'L4'}])),
            b.assess(result([subnet], [missing]), None),
            b.assess(result([], [missing]), result([], [{**missing, 'link_id': 'L4'}])),
        ]
        counts = b.count_device_endpoints(rows)
        self.assertTrue(all(not row['strict_match'] for row in rows))
        self.assertEqual(counts, {
            'findings': {'matched': 3, 'missing': 3, 'extra': 1, 'grouping_only': 1},
            'unknowns': {'matched': 0, 'missing': 2, 'extra': 1, 'grouping_only': 0},
        })
        rendered = b.device_endpoint_rows([{'records': rows}, {'device_endpoint_counts': counts}, {}, None])
        self.assertIn('| 故障 · 设备相同但分组不同 | 1 | 1 | 未记录 | 待运行 |', rendered)
        self.assertEqual(b.device_endpoint_rows([{}, None]), [])

    def test_mismatch_details_distinguish_status_and_issue_locations(self):
        expected = {'status': 'needs_information', 'findings': [
                        {'code': 'SUBNET_MISMATCH', 'link_id': 'L1', 'devices': ['R2', 'R1']},
                        {'code': 'AREA_POLICY_VIOLATION', 'link_id': 'L2', 'devices': ['R1']},
                        {'code': 'AREA_POLICY_VIOLATION', 'link_id': 'L2', 'devices': ['R2']}],
                    'unknowns': [{'code': 'MISSING_IP', 'link_id': 'L3', 'devices': ['R3']}]}
        actual = {'status': 'fault_found', 'findings': [
                      {**expected['findings'][0], 'devices': ['R2']},
                      {**expected['findings'][1], 'devices': ['R1', 'R2']},
                      {'code': 'INTERFACE_SHUTDOWN', 'link_id': 'L4', 'devices': ['R4']}],
                  'unknowns': []}
        details = b.describe_mismatch(b.assess(expected, actual), actual)
        self.assertEqual(details, [
            '状态预期为待补证，实际为发现故障。',
            '故障 `AREA_POLICY_VIOLATION` · 链路 `L2` 的设备范围不符。预期 （`R1`） / （`R2`），实际 `R1`、`R2`。',
            '多报故障 `INTERFACE_SHUTDOWN` · 链路 `L4`，涉及 `R4`。',
            '故障 `SUBNET_MISMATCH` · 链路 `L1` 的设备范围不符。预期 `R1`、`R2`，实际 `R2`。',
            '漏报补证项 `MISSING_IP` · 链路 `L3`，涉及 `R3`。',
        ])
        self.assertEqual(b.describe_mismatch(b.assess(expected, None), None), ['无预测记录。'])
        invalid = {'request_error': 'invalid_json_or_case_id'}
        self.assertEqual(b.describe_mismatch(b.assess(expected, invalid), invalid),
                         ['预测无法评分（`invalid_json_or_case_id`）。'])

    def test_first_five_and_repaired_configs(self):
        folders = sorted((b.DATA / 'team_cases').glob('lab_*'))
        self.assertEqual(len(folders), 5)
        for folder in folders:
            with self.subTest(case=folder.name):
                case = b.read(folder / 'input.json')
                self.assertNotIn('expected', case)
                self.assertTrue(b.assess(b.read(folder / 'expected.json'), diagnose(case))['strict_match'])
                repaired = diagnose(b.read(folder / 'repaired.json'))
                self.assertEqual(repaired['status'], 'awaiting_verification')
                self.assertEqual(repaired['findings'], [])

    def test_area_case_changes_interlink_only(self):
        from labagent.parser import ospf_bindings, parse_config
        case = b.read(b.DATA / 'team_cases/lab_02/input.json')
        device = parse_config('R2', case['configs']['R2'])
        self.assertEqual(ospf_bindings(device, device.interfaces['ge0/0/0'])[0][1], '0.0.0.1')
        self.assertEqual(ospf_bindings(device, device.interfaces['ge0/0/2'])[0][1], '0.0.0.0')
