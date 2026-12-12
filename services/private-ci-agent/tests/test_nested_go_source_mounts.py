"""Preserve repository-local Go dependencies without exposing checkout parents."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from private_ci_agent.podman import PodmanRunner


class NestedGoSourceMountTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.root = self.tmp / 'job' / 'source'
        self.module = self.root / 'public-poc' / 'account-issuer'
        self.module.mkdir(parents=True)

    def test_nested_go_keeps_exact_repo_and_writable_module(self):
        args = PodmanRunner._source_mounts(str(self.module), str(self.root), True)
        self.assertEqual(args, ['-v', f'{self.root}:/repo:ro', '-v',
                               f'{self.module}:/repo/public-poc/account-issuer:Z',
                               '--workdir', '/repo/public-poc/account-issuer'])

    def test_root_and_other_stack_keep_workdir(self):
        self.assertEqual(PodmanRunner._source_mounts(str(self.root), str(self.root), True),
                         ['-v', f'{self.root}:/repo:ro', '-v', f'{self.root}:/workspace:Z', '--workdir', '/workspace'])
        self.assertEqual(PodmanRunner._source_mounts(str(self.module), str(self.root)),
                         ['-v', f'{self.root}:/repo:ro', '-v', f'{self.module}:/workspace:Z', '--workdir', '/workspace'])

    def test_default_never_mounts_ancestor_and_read_only_preserved(self):
        self.assertEqual(PodmanRunner._source_mounts(str(self.root), source_read_only=True),
                         ['-v', f'{self.root}:/repo:ro', '-v', f'{self.root}:/workspace:ro,Z', '--workdir', '/workspace'])

    def test_reject_outside_or_symlink_workspace(self):
        outside = self.tmp / 'job-other' / 'source'
        outside.mkdir(parents=True)
        link = self.root / 'escape'
        link.symlink_to(outside, target_is_directory=True)
        for module in (outside, link):
            with self.assertRaisesRegex(ValueError, 'outside the job repository'):
                PodmanRunner._source_mounts(str(module), str(self.root), True)

    def test_actual_runner_command_keeps_sandbox_and_offline_checks(self):
        runner = PodmanRunner('podman')
        with patch.object(runner, '_run_process', return_value={'exit_code': 0}) as launch:
            runner.run_command('docker.io/library/golang:1.26.8', 'watt-layout-test',
                               str(self.module), {}, 'go test ./...', 30,
                               repository_root=str(self.root), repository_workdir=True)
        command = launch.call_args.args[0]
        self.assertIn(f'{self.root}:/repo:ro', command)
        self.assertIn(f'{self.module}:/repo/public-poc/account-issuer:Z', command)
        self.assertEqual(command[command.index('--workdir') + 1], '/repo/public-poc/account-issuer')
        for flag in ('--read-only', '--network=none', '--cap-drop=ALL', '--security-opt=no-new-privileges'):
            self.assertIn(flag, command)
        self.assertNotIn('--privileged', command)
        self.assertNotIn('--env-host', command)


if __name__ == '__main__':
    unittest.main()
