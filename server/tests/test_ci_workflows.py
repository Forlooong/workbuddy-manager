"""发布标签只作数据传入，受限于发布目录与镜像标签共同支持的格式。"""
from __future__ import annotations

import os
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml


_WORKFLOWS = Path(__file__).resolve().parents[2] / '.github' / 'workflows'


class WorkflowTest(unittest.TestCase):
    def test_fork_has_one_release_owner(self) -> None:
        # Fork tags point at an already verified archive. The upstream release
        # and image workflows must never create a second draft or promote it.
        for name, job in [('release', 'release'), ('publish-images', 'promote')]:
            workflow = yaml.safe_load((_WORKFLOWS / f'{name}.yml').read_text(encoding='utf-8'))
            self.assertIn("github.repository == 'ithtelab/workbuddy-manager'",
                          workflow['jobs'][job].get('if', ''), name)
        stable = yaml.safe_load((_WORKFLOWS / 'fork-stable.yml').read_text(encoding='utf-8'))
        jobs = stable['jobs']
        self.assertIn('check', jobs['publish']['needs'])
        self.assertIn('!inputs.verify_only', jobs['publish']['if'])
        self.assertIn("github.ref == 'refs/heads/main'", jobs['publish']['if'])
        self.assertIn("inputs.verify_only && startsWith(github.ref, 'refs/heads/codex/resolve-')",
                      jobs['prepare']['if'])
        self.assertTrue(any('unittest discover -s server/tests -t .' in s.get('run', '')
                            for s in jobs['check']['steps']))

    def test_rehearsal_matches_integrated_source_even_before_first_fork_tag(self) -> None:
        select = runpy.run_path(str(_WORKFLOWS.parents[1] / 'fork-ci/plan.py'))['verification_base']
        for tags, expected in [('v2.16.1.2', 0), ('v2.19.2.1\nv2.19.2.11\nv2.19.2.8', 11)]:
            with patch.dict(select.__globals__, git=unittest.mock.Mock(
                    side_effect=["    version='2.19.2',", tags])):
                self.assertEqual(select(), ('v2.19.2', expected))

    def test_checkouts_do_not_persist_credentials(self) -> None:
        for path in _WORKFLOWS.glob('*.yml'):
            workflow = yaml.safe_load(path.read_text(encoding='utf-8'))
            for job in workflow['jobs'].values():
                for step in job.get('steps', []):
                    if step.get('uses', '').startswith('actions/checkout@'):
                        self.assertIs(step.get('with', {}).get('persist-credentials'), False, path)

    @unittest.skipUnless(shutil.which('bash'), '需要 Bash 执行标签解析步骤')
    def test_release_and_image_workflows_validate_before_writing_outputs(self) -> None:
        for name, job in [('release', 'release'), ('publish-images', 'promote')]:
            workflow = yaml.safe_load((_WORKFLOWS / f'{name}.yml').read_text(encoding='utf-8'))
            steps = workflow['jobs'][job]['steps']
            step = next(s for s in steps if s.get('id') == 'vars')
            self.assertIn('TAG', step['env'])
            self.assertNotIn('${{', step['run'], '外部输入只能通过环境变量传入脚本')
            for tag in ('v2.12.13', 'v2.13.0-rc.1', 'v2.16.1.2', '', 'main', 'v1/2/3', 'v2.0.0\nextra=1',
                        'v1.0.0-' + 'x' * 115):
                with self.subTest(workflow=name, tag=tag), tempfile.TemporaryDirectory() as tmp:
                    result = subprocess.run(
                        ['bash', '-eu', '-c', step['run']], cwd=tmp, timeout=10,
                        env={**os.environ, 'TAG': tag, 'GITHUB_OUTPUT': 'result.txt',
                             'GITHUB_REPOSITORY_OWNER': 'TestOwner'},
                        capture_output=True, encoding='utf-8',
                    )
                    output = Path(tmp) / 'result.txt'
                    if tag in ('v2.12.13', 'v2.13.0-rc.1'):
                        self.assertEqual(result.returncode, 0, result.stderr)
                        lines = output.read_text(encoding='utf-8').splitlines()
                        self.assertIn(f'tag={tag}', lines)
                        self.assertIn(f'version={tag[1:]}', lines)
                    else:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertFalse(output.exists())
