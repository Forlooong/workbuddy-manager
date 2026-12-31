"""Exercise workflow protection with a real unmerged index."""
from contextlib import chdir
from pathlib import Path
import subprocess
import tempfile
import unittest

from plan import git, restore_fork_workflows


class WorkflowProtectionTest(unittest.TestCase):
    def test_upstream_edit_of_deleted_workflow_leaves_only_code_conflicts(self):
        with tempfile.TemporaryDirectory() as tmp, chdir(tmp):
            git('init', '-q', '-b', 'main')
            git('config', 'user.name', 'Test')
            git('config', 'user.email', 'test@example.invalid')
            workflows = Path('.github/workflows')
            workflows.mkdir(parents=True)
            deleted = workflows / 'upstream-tests.yml'
            kept = workflows / 'fork-stable.yml'
            code = Path('accounts.py')
            for path in (deleted, kept, code):
                path.write_text('base\n')
            git('add', '.')
            git('commit', '-qm', 'base')
            git('branch', 'upstream')
            deleted.unlink()
            kept.write_text('fork\n')
            code.write_text('fork\n')
            git('commit', '-qam', 'fork')
            git('switch', '-q', 'upstream')
            for path in (deleted, kept, workflows / 'new.yml', code):
                path.write_text('incoming\n')
            git('add', '.')
            git('commit', '-qm', 'upstream')
            git('switch', '-q', 'main')
            with self.assertRaises(subprocess.CalledProcessError):
                git('merge', '--no-commit', 'upstream')
            self.assertIn(deleted.as_posix(), git('diff', '--name-only', '--diff-filter=U'))
            markers = code.read_bytes()
            restore_fork_workflows()
            self.assertEqual(git('diff', '--name-only', '--diff-filter=U'), 'accounts.py')
            self.assertEqual(code.read_bytes(), markers)
            self.assertEqual(git('status', '--porcelain', '--', '.github/workflows'), '')
            self.assertEqual(list(workflows.iterdir()), [kept])
            self.assertEqual(kept.read_text(), 'fork\n')


if __name__ == '__main__':
    unittest.main()
