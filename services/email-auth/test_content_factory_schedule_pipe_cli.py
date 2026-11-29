import io
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import content_factory_schedule_pipe_cli as pipe


class FakeExporter:
    def __init__(self):
        self.stdout = io.BytesIO(b'synthetic data')
        self.killed = False
    def wait(self, timeout): return 0
    def kill(self): self.killed = True


class PipeTests(unittest.TestCase):
    def test_existing_id_never_imports(self):
        with patch.object(pipe, 'metadata', return_value='1'), patch.object(pipe.subprocess, 'Popen') as spawn:
            self.assertEqual(pipe.import_once('cfSchedClaimV01', 'x'*32), 'unknown')
            spawn.assert_not_called()

    def test_private_pipe_uses_fixed_destination_and_verifies_metadata(self):
        with patch.object(pipe, 'metadata', side_effect=['0', '1', '1']) as metadata, \
                patch.object(pipe.subprocess, 'Popen', return_value=FakeExporter()) as spawn, \
                patch.object(pipe.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as run:
            self.assertEqual(pipe.import_once('cfSchedClaimV01', 'x'*32), 'accepted_unconfirmed')
        self.assertEqual(metadata.call_count, 3)
        self.assertIn('wbozon-portal', spawn.call_args.args[0])
        command = run.call_args.args[0]
        self.assertIn('n8n-n8n-1', command)
        self.assertIn('/dev/shm/', command[-1])
        self.assertIn('mkfifo -m 600', command[-1])
        self.assertIn('timeout 40s', command[-1])
        self.assertIn('trap', command[-1])
        self.assertIn('--projectId=Z7rmhEV6TsHAcupb', command[-1])
        self.assertNotIn('synthetic data', repr(command))

    def test_failed_postcheck_is_unknown(self):
        with patch.object(pipe, 'metadata', side_effect=['0', '1', '0']), \
                patch.object(pipe.subprocess, 'Popen', return_value=FakeExporter()), \
                patch.object(pipe.subprocess, 'run', return_value=SimpleNamespace(returncode=0)):
            self.assertEqual(pipe.import_once('cfSchedClaimV01', 'x'*32), 'unknown')

    def test_import_timeout_stops_exporter_and_is_unknown(self):
        exporter = FakeExporter()
        with patch.object(pipe, 'metadata', side_effect=['0', '1']) as metadata, \
                patch.object(pipe.subprocess, 'Popen', return_value=exporter), \
                patch.object(pipe.subprocess, 'run', side_effect=subprocess.TimeoutExpired('docker', 45)):
            self.assertEqual(pipe.import_once('cfSchedClaimV01', 'x'*32), 'unknown')
        self.assertTrue(exporter.killed)
        self.assertEqual(metadata.call_count, 2)


if __name__ == '__main__': unittest.main()
