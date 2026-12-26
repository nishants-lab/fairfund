"""Data commits to main must survive a concurrent push.

On 20 Dec 2026 Heal NAV Gaps filled nine missing NAV points, then lost them: a
daily refresh pushed while the heal ran, the heal's plain `git push` was
rejected (fetch first) and nothing retried. These guards keep every writer on
scripts/ci/push_main.sh, each in its own concurrency group, check that refresh
deploys converge on the newest main, and run the helper against real git
repositories, including the shallow clone actions/checkout makes.
"""
from pathlib import Path
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / '.github/workflows'
HELPER = ROOT / 'scripts/ci/push_main.sh'
WRITERS = {'refresh-data.yml': 'refresh-data', 'heal-nav-gaps.yml': 'heal-nav', 'weekly-analytics.yml': 'weekly-analytics'}


def text(name):
    return (WORKFLOWS / name).read_text(encoding='utf-8')


def top_concurrency(src):
    m = re.search(r'^concurrency:\n((?:[ #].*\n)+)', src, re.M)
    return m.group(1) if m else ''


class WorkflowPushRules(unittest.TestCase):
    def test_no_workflow_pushes_main_directly(self):
        for wf in sorted(WORKFLOWS.glob('*.yml')):
            for line in wf.read_text(encoding='utf-8').splitlines():
                if re.search(r'\bgit push\b', line):
                    # Only the discovery PR branch push is allowed; it never targets main.
                    self.assertIn('origin "$BRANCH"', line, f'{wf.name}: {line.strip()}')

    def test_every_writer_uses_the_helper_with_its_own_file(self):
        for name in WRITERS:
            src = text(name)
            calls = re.findall(r'bash scripts/ci/push_main\.sh (\S+)', src)
            self.assertTrue(calls, name)
            self.assertEqual(set(calls), {name}, name)

    def test_helper_steps_can_restart_their_workflow(self):
        for name in WRITERS:
            src = text(name)
            self.assertRegex(src, r'actions:\s*write', name)
            dispatch = src.split('workflow_dispatch:', 1)[1].split('\npermissions:', 1)[0]
            self.assertRegex(dispatch, r'\n      redo:\n(?:        .*\n)*?        type: boolean', name)
            for m in re.finditer(r'bash scripts/ci/push_main\.sh', src):
                step = src[:m.start()].rsplit('      - name:', 1)[1]
                self.assertIn('GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}', step, name)
                self.assertIn('FF_REDO: ${{ inputs.redo || false }}', step, name)

    def test_each_writer_has_its_own_group_and_never_cancels(self):
        # GitHub keeps one queued run per group: in a shared group a scheduled run
        # of one workflow could cancel a queued redo of another.
        for name, group in WRITERS.items():
            block = top_concurrency(text(name))
            self.assertRegex(block, rf'group:\s*{group}\s*\n', name)
            self.assertRegex(block, r'cancel-in-progress:\s*false', name)
        self.assertEqual(len(set(WRITERS.values())), len(WRITERS))

    def test_a_daily_redo_keeps_the_monthly_flag(self):
        refresh = text('refresh-data.yml')
        self.assertIn("push_main.sh refresh-data.yml -f full_refresh=${{ inputs.full_refresh || false }} "
                      "-f run_monthly=${{ inputs.run_monthly || github.event.schedule == '30 3 6-31 * *' }}", refresh)
        self.assertIn('cron: "30 3 6-31 * *"', refresh.split('jobs:', 1)[0])

    def test_refresh_deploys_converge_on_the_newest_main(self):
        refresh = text('refresh-data.yml')
        for job, source in (('deploy-pages', 'daily-nav'), ('deploy-holdings', 'monthly-holdings')):
            body = re.split(r'^  [a-zA-Z0-9_-]+:\s*$', re.split(rf'^  {job}:\s*$', refresh, flags=re.M)[1], flags=re.M)[0]
            deploy, check = body.index('uses: actions/deploy-pages@'), body.index('- name: Redeploy if main moved on')
            self.assertLess(deploy, check, job)
            tail = body[check:]
            self.assertNotIn('\n        if:', tail.split('\n      - ', 1)[0], f'{job}: the check must always run')
            self.assertIn(f'BUILT: ${{{{ needs.{source}.outputs.built }}}}', tail, job)
            self.assertIn('gh workflow run deploy.yml', tail, job)
            src_body = re.split(r'^  [a-zA-Z0-9_-]+:\s*$', re.split(rf'^  {source}:\s*$', refresh, flags=re.M)[1], flags=re.M)[0]
            self.assertRegex(src_body, r'built: \$\{\{ steps\.[a-z-]+\.outputs\.built \}\}', source)
            self.assertIn('echo "built=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"', src_body, source)

    def test_pages_deploys_never_cancel_each_other(self):
        self.assertRegex(top_concurrency(text('deploy.yml')), r'group:\s*pages\b')
        self.assertRegex(top_concurrency(text('deploy.yml')), r'cancel-in-progress:\s*false')
        refresh = text('refresh-data.yml')
        for job in ('deploy-pages', 'deploy-holdings'):
            after = re.split(rf'^  {job}:\s*$', refresh, flags=re.M)[1]
            body = re.split(r'^  [a-zA-Z0-9_-]+:\s*$', after, flags=re.M)[0]
            self.assertRegex(body, r'concurrency:\s*\n\s+group:\s*pages\s*\n\s+cancel-in-progress:\s*false', job)
        for wf in sorted(WORKFLOWS.glob('*.yml')):
            src = wf.read_text(encoding='utf-8')
            for m in re.finditer(r'group:\s*(pages|refresh-data|heal-nav|weekly-analytics)\s*\n\s*cancel-in-progress:\s*(\w+)', src):
                self.assertEqual(m.group(2), 'false', f'{wf.name} cancels in group {m.group(1)}')

    def test_heal_is_scheduled_clear_of_the_monthly_run(self):
        crons = re.findall(r'cron:\s*"([^"]+)"', text('heal-nav-gaps.yml'))
        self.assertEqual(len(crons), 1)
        minute, hour = crons[0].split()[:2]
        # The monthly holdings run starts 03:30 UTC and may take 2.5 hours.
        self.assertFalse(3 <= int(hour) <= 6, crons[0])


def find_bash():
    if os.environ.get('FF_BASH'):
        return os.environ['FF_BASH']
    if os.name == 'nt':
        git = shutil.which('git')
        if git:
            for up in Path(git).resolve().parents:
                cand = up / 'bin' / 'bash.exe'
                if cand.exists():
                    return str(cand)
        return None  # System32 bash is WSL, which cannot see these paths reliably
    return shutil.which('bash')


BASH = find_bash()


@unittest.skipUnless(BASH and shutil.which('git'), 'needs bash and git')
class PushHelperBehaviour(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='ff-push-'))
        self.remote = self.tmp / 'remote.git'
        self.git('init', '-q', '--bare', '-b', 'main', str(self.remote), cwd=self.tmp)
        seed = self.clone('seed')
        (seed / 'funds.json').write_text('{"v": 0}\n')
        (seed / 'other.txt').write_text('a\n')
        self.git('add', '.', cwd=seed)
        self.git('commit', '-qm', 'seed', cwd=seed)
        self.git('push', '-q', 'origin', 'HEAD:main', cwd=seed)
        self.calls = self.tmp / 'gh-calls.txt'
        stub = self.tmp / 'bin'
        stub.mkdir()
        (stub / 'gh').write_text('#!/usr/bin/env bash\necho "$@" >> "$GH_CALLS"\n', newline='\n')
        os.chmod(stub / 'gh', 0o755)
        self.stub = stub

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def git(self, *args, cwd):
        env = dict(os.environ, GIT_TERMINAL_PROMPT='0')
        return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout

    def clone(self, name, depth=None):
        path = self.tmp / name
        extra = ['--depth', str(depth), '--no-local'] if depth else []
        self.git('clone', '-q', *extra, self.remote.as_uri(), str(path), cwd=self.tmp)
        self.git('config', 'user.name', 'fairfund-bot', cwd=path)
        self.git('config', 'user.email', '52659071+nishants-lab@users.noreply.github.com', cwd=path)
        self.git('config', 'core.autocrlf', 'false', cwd=path)
        return path

    def commit(self, repo, name, body, msg):
        (repo / name).write_text(body)
        self.git('commit', '-qam', msg, cwd=repo)

    def run_helper(self, repo, *args, redo='false'):
        env = dict(os.environ, GH_CALLS=self.calls.as_posix(), GITHUB_REPOSITORY='o/r', FF_REDO=redo,
                   FF_PUSH_SLEEP='0', GIT_TERMINAL_PROMPT='0')
        path_prefix = self.stub.as_posix()
        cmd = f'export PATH="$(cygpath -u "{path_prefix}" 2>/dev/null || echo "{path_prefix}"):$PATH"; ' \
              f'bash "{HELPER.as_posix()}" ' + ' '.join(f'"{a}"' for a in args)
        return subprocess.run([BASH, '-c', cmd], cwd=repo, env=env, capture_output=True, text=True)

    def remote_log(self):
        return self.git('log', '--format=%s', 'main', cwd=self.remote).split()

    def gh_calls(self):
        return self.calls.read_text().strip().splitlines() if self.calls.exists() else []

    def test_plain_push(self):
        a = self.clone('a')
        self.commit(a, 'funds.json', '{"v": 1}\n', 'heal')
        r = self.run_helper(a, 'heal-nav-gaps.yml')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.remote_log(), ['heal', 'seed'])
        self.assertEqual(self.gh_calls(), [])

    def test_race_without_conflict_rebases_and_pushes(self):
        a, b = self.clone('a', depth=1), self.clone('b')
        self.commit(b, 'other.txt', 'b\n', 'refresh')
        self.git('push', '-q', 'origin', 'HEAD:main', cwd=b)
        self.commit(a, 'funds.json', '{"v": 1}\n', 'heal')
        r = self.run_helper(a, 'heal-nav-gaps.yml')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.remote_log(), ['heal', 'refresh', 'seed'])
        self.assertEqual(self.gh_calls(), [])

    def test_conflict_keeps_main_and_restarts_the_workflow(self):
        a, b = self.clone('a', depth=1), self.clone('b')
        self.commit(b, 'funds.json', '{"v": 2}\n', 'refresh')
        self.git('push', '-q', 'origin', 'HEAD:main', cwd=b)
        self.commit(a, 'funds.json', '{"v": 1}\n', 'monthly')
        r = self.run_helper(a, 'refresh-data.yml', '-f', 'run_monthly=true')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('Started a fresh run of refresh-data.yml', r.stdout)
        self.assertEqual(self.remote_log(), ['refresh', 'seed'])
        self.assertEqual(self.gh_calls(), ['workflow run refresh-data.yml --repo o/r --ref main -f redo=true -f run_monthly=true'])
        self.assertFalse((a / '.git' / 'rebase-merge').exists(), 'rebase left half-done')
        self.assertEqual(self.git('status', '--porcelain', cwd=a), '')

    def test_a_redo_run_does_not_start_another(self):
        a, b = self.clone('a'), self.clone('b')
        self.commit(b, 'funds.json', '{"v": 2}\n', 'refresh')
        self.git('push', '-q', 'origin', 'HEAD:main', cwd=b)
        self.commit(a, 'funds.json', '{"v": 1}\n', 'heal')
        r = self.run_helper(a, 'heal-nav-gaps.yml', redo='true')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('already a redo', r.stdout)
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(self.remote_log(), ['refresh', 'seed'])


    def test_gives_up_after_the_last_try_without_a_half_done_rebase(self):
        a = self.clone('a')
        self.commit(a, 'funds.json', '{"v": 1}\n', 'heal')
        self.git('remote', 'set-url', '--push', 'origin', (self.tmp / 'missing.git').as_uri(), cwd=a)
        r = self.run_helper(a, 'heal-nav-gaps.yml')
        self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
        self.assertIn('still rejected after 5 tries', r.stdout)
        self.assertEqual(self.gh_calls(), [])
        self.assertFalse((a / '.git' / 'rebase-merge').exists())


if __name__ == '__main__':
    unittest.main()
