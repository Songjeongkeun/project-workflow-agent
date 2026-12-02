"""Diagnostic-only changes: no provider credentials or network calls."""
import json
import os
import unittest
from unittest.mock import patch

from core.claude_runtime import api_error_diagnostic, classify_api_error
from core.model_runtime import ModelError, RecoveryBudget, run_model_stage
from core.planning_schema import AdvisoryDraft
from tests.test_claude_runtime import StatusError, runtime_for


class ProviderDiagnosticTests(unittest.TestCase):
    def diagnostic(self, message, *, status=400, param=None, native=True):
        exc = StatusError(status, 'invalid_request_error', message, {'request-id':'req_test1853'})
        if param is not None:
            exc.body['error']['param'] = param
        return api_error_diagnostic(exc, native=native, error=classify_api_error(exc, native=native),
                                    contract='AdvisoryDraft', schema=AdvisoryDraft.model_json_schema())

    def test_safe_technical_message_preserved_verbatim(self):
        messages = [
            'output_config.format.schema: The schema has too many optional parameters (maximum 24, found 25).',
            "Invalid schema: property '$defs.SuggestedPatch.properties.previous_value.anyOf' contains unsupported keyword 'minItems'.",
            'Schema is too complex to compile. Please simplify the schema.',
            'Invalid schema: The grammar exceeds the maximum number of states (1024).',
        ]
        for message in messages:
            with self.subTest(message=message):
                d = self.diagnostic(message)
                self.assertEqual(d['provider_message'], message)
                self.assertTrue(d['message_logged'])
                self.assertFalse(d['provider_message_redacted'])
                self.assertEqual(d['provider_message_source'], 'body.error.message')
                self.assertEqual(d['request_id'], 'req_test1853')

    def test_parameter_path_preserved(self):
        path = 'output_config.format.schema.$defs.SuggestedPatch.properties.previous_value.anyOf[0]'
        d = self.diagnostic('Invalid request.', param=path)
        self.assertEqual(d['provider_error_param'], path)
        self.assertFalse(d['provider_error_param_redacted'])

    def test_credentials_and_private_values_masked(self):
        message = ('Invalid request: sk-ant-api03-private123, Bearer privateBearer123, '
                   'https://private.example/record, user@example.com, '
                   'Password: "private words", "x-api-key": "privateHeader123", '
                   'SECRET_CUSTOMER_DATA, 비밀정보, maximum 24, format schema, '
                   'privateEnv123.')
        with patch.dict(os.environ, {'ANTHROPIC_API_KEY':'format schema', 'DB_PASSWORD':'privateEnv123'}):
            d = self.diagnostic(message, param='output_config.format.schema.SECRET_CUSTOMER_DATA')
        wire = json.dumps(d, ensure_ascii=False)
        for secret in ('sk-ant-api03-private123', 'privateBearer123', 'https://private.example/record',
                       'user@example.com', 'private words', 'privateHeader123', 'SECRET_CUSTOMER_DATA',
                       '비밀정보', 'format schema', 'privateEnv123', 'SECRET_NOT_FOR_LOGS'):
            self.assertNotIn(secret, wire)
        self.assertIn('maximum 24', d['provider_message'])
        self.assertTrue(d['provider_message_redacted'])
        self.assertTrue(d['provider_error_param_redacted'])

    def test_missing_and_nonstring_messages(self):
        for body in (None, {}, {'error':None}, {'error':{'message':{'private':'SECRET'}}}):
            exc = StatusError(400)
            exc.body = body
            d = api_error_diagnostic(exc, native=True, error=classify_api_error(exc, native=True), contract='AdvisoryDraft')
            self.assertIsNone(d['provider_message']); self.assertFalse(d['message_logged'])
            self.assertNotIn('SECRET', json.dumps(d))

    def test_flat_and_serialized_body_variants(self):
        for body, source in (({'message':'Invalid request.'}, 'body.message'),
                             ('{"error":{"message":"Invalid request."}}', 'body.error.message'),
                             ('Invalid request.', 'body.text')):
            exc = StatusError(400); exc.body = body
            d = api_error_diagnostic(exc, native=True, error=classify_api_error(exc, native=True), contract='AdvisoryDraft')
            self.assertEqual(d['provider_message'], 'Invalid request.')
            self.assertEqual(d['provider_message_source'], source)

    def test_bounded_and_control_characters_removed(self):
        d = self.diagnostic('Invalid request.\x00\x1b' + ' schema' * 2000 + 'SECRET')
        self.assertTrue(d['provider_message_truncated'])
        self.assertLessEqual(len(d['provider_message']), 2060)
        self.assertNotIn('\x00', d['provider_message']); self.assertNotIn('\x1b', d['provider_message'])
        self.assertNotIn('SECRET', d['provider_message'])

    def test_diagnostic_failure_never_replaces_original_failure(self):
        with patch('core.claude_runtime._provider_message_detail', side_effect=RuntimeError('SECRET')):
            d = self.diagnostic('Invalid request.')
        self.assertEqual(d['kind'], 'request_rejected')
        self.assertTrue(d['provider_message_diagnostic_failed'])
        self.assertIsNone(d['provider_message'])
        self.assertNotIn('SECRET', json.dumps(d))

    def test_advisory_request_and_stop_policy_unchanged_with_trace(self):
        calls = []; events = []; budget = RecoveryBudget(5)
        def handler(**kwargs):
            calls.append(kwargs)
            raise StatusError(400, 'invalid_request_error', 'Invalid request: max_tokens is not supported.')
        runtime = runtime_for(handler)
        for trace in (None, lambda event, data: events.append((event, data))):
            with self.assertRaises(ModelError) as caught:
                run_model_stage(lambda payload:runtime.request(payload,'system','task',AdvisoryDraft,trace=trace),
                                {},AdvisoryDraft,'advisory_proposal',budget=budget)
            self.assertEqual(caught.exception.kind,'request_rejected')
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1]); self.assertEqual(budget.remaining,5)
        d = dict(events)['claude_api_error']
        self.assertEqual(d['provider_message'],'Invalid request: max_tokens is not supported.')
        self.assertEqual(d['kind'],'request_rejected'); self.assertFalse(d['retryable'])
        self.assertIsNone(d['schema_error_marker'])

    def test_existing_classification_unchanged(self):
        for status, message, native, expected in (
            (400,'Unsupported JSON schema',True,'provider_schema_complexity'),
            (400,'Unsupported JSON schema',False,'request_rejected'),
            (400,'Invalid request.',True,'request_rejected'),
            (401,'Unsupported JSON schema',True,'request_rejected'),
            (403,'Invalid request.',True,'request_rejected'),
            (500,'Invalid request.',True,'server_transient'),
        ):
            with self.subTest(status=status,native=native):
                d = self.diagnostic(message,status=status,native=native)
                self.assertEqual(d['kind'],expected)
