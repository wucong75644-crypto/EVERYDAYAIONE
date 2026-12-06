import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('oss_internal', Path(__file__).parents[1] / 'enable-oss-internal.py')
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)

class OSSInternalTest(unittest.TestCase):
    def test_activation_patch_matches_environment_writer_contract(self):
        spec = importlib.util.spec_from_file_location('env_patch', Path(m.__file__).with_name('env-patch.py'))
        writer = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(writer)
        payload = m.configuration_patch({'NO_PROXY': 'custom.internal'}, {})
        writer.validate_patch(payload)
        self.assertIn('custom.internal', payload['NO_PROXY'])
        self.assertIn(m.HOST, payload['NO_PROXY'])
        with self.assertRaises(RuntimeError):
            m.configuration_patch({}, {'no_proxy': 'somewhere'})

    def test_only_exact_established_response_is_allowed(self):
        rule = m.rule('100.118.28.45')
        self.assertIn('100.118.28.45/32', rule)
        self.assertEqual(rule[rule.index('--ctstate') + 1], 'ESTABLISHED')
        self.assertEqual(rule[rule.index('--sports') + 1], '80,443')
        self.assertIn('eth0', rule)
        self.assertNotIn('NEW', rule)

    def test_unexpected_dns_fails_before_mutation(self):
        with patch.object(m.socket, 'getaddrinfo', return_value=[(None,None,None,None,('8.8.8.8',443))]), patch.object(m.subprocess, 'run') as run:
            with self.assertRaises(RuntimeError): m.refresh()
            run.assert_not_called()

    def test_existing_rule_not_duplicated(self):
        with patch.object(m, 'addresses', return_value=['100.118.28.45']), patch.object(m.subprocess, 'run') as run:
            run.return_value.returncode = 0
            m.refresh()
            self.assertEqual(run.call_count, 1)
            self.assertIn('-C',run.call_args.args[0])

    def test_new_rule_precedes_tailscale_filter(self):
        with patch.object(m, 'addresses', return_value=['100.118.28.45']), patch.object(m.subprocess, 'run') as run:
            run.return_value.returncode = 1
            m.refresh()
            self.assertEqual(run.call_args.args[0][3:7], ['-I','INPUT','1','-i'])

if __name__ == '__main__': unittest.main()
