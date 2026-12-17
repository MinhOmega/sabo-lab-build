import base64
import datetime
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import builder
import private_pr_check as check

HEAD = 'a' * 40
OTHER = 'b' * 40
TOKEN = 'fixture-token-not-a-secret'
DENIED = builder.SafeError('GitHub API request failed (HTTP 403); verify token scope/access.')


def pull(state='open', head=HEAD, base='release/1.1.6', merged=False, body=''):
    return {'state': state, 'merged': merged, 'body': body,
            'head': {'sha': head}, 'base': {'ref': base, 'sha': OTHER}}


def results(**overrides):
    return {job: overrides.get(job, ('success', '')) for job in check.JOBS}


def moment(text):
    return datetime.datetime.strptime(text, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc)


def git(root, *args):
    # Tests must not sign, run hooks or take an identity from the developer machine.
    quiet = ['-c', 'commit.gpgsign=false', '-c', 'user.name=fixture', '-c', 'user.email=fixture@example.invalid',
             '-c', 'core.hooksPath=' + str(root) + '/no-hooks']
    return subprocess.run(['git', '-C', str(root), *quiet, *args], check=True, capture_output=True,
                          text=True).stdout.strip()


class PrivatePullRequestCheckTests(unittest.TestCase):
    def test_payload_takes_only_a_number_a_commit_and_a_branch(self):
        for value, code in (({'pr_number': 'abc', 'head_sha': '', 'base_ref': ''}, 'PR_NUMBER_INVALID'),
                            ({'pr_number': '0', 'head_sha': '', 'base_ref': ''}, 'PR_NUMBER_INVALID'),
                            ({'pr_number': '12;rm', 'head_sha': '', 'base_ref': ''}, 'PR_NUMBER_INVALID'),
                            ({'pr_number': '12', 'head_sha': 'HEAD', 'base_ref': ''}, 'PR_HEAD_INVALID'),
                            ({'pr_number': '12', 'head_sha': 'a' * 39, 'base_ref': ''}, 'PR_HEAD_INVALID'),
                            ({'pr_number': '12', 'head_sha': '', 'base_ref': 'main;ls'}, 'PR_BASE_INVALID'),
                            ({'pr_number': '12', 'head_sha': '', 'base_ref': 'feature/x'}, 'PR_BASE_INVALID')):
            with self.subTest(value=value), self.assertRaises(builder.SafeError) as raised:
                check.validate(value)
            self.assertEqual(str(raised.exception), code)
        check.validate({'pr_number': '349', 'head_sha': HEAD, 'base_ref': 'release/1.1.6'})
        check.validate({'pr_number': '349', 'head_sha': '', 'base_ref': 'main'})

    def test_reviewed_change_reads_the_first_trailer_line_like_the_private_gate(self):
        trailer = 'Reviewed-Test-Change: docs/TEST-CONTRACT-CHANGES.md#05122026--reviewed'
        self.assertEqual(check.reviewed_change('Summary\r\n' + trailer + ' extra words\r\n' + trailer + '-2\r\n'),
                         'docs/TEST-CONTRACT-CHANGES.md#05122026--reviewed')
        self.assertEqual(check.reviewed_change('  ' + trailer + '\n'), '')
        self.assertEqual(check.reviewed_change('Reviewed-Test-Change: docs/OTHER.md#a\n'), '')
        self.assertEqual(check.reviewed_change(None), '')

    def test_resolve_reports_ready_superseded_or_closed(self):
        with mock.patch.object(builder, 'ensure_private'), mock.patch.object(builder, 'api') as api:
            api.return_value = pull(body='Reviewed-Test-Change: docs/TEST-CONTRACT-CHANGES.md#r1\n')
            request, state = check.resolve({'pr_number': '349', 'head_sha': HEAD, 'base_ref': 'release/1.1.6'})
            self.assertEqual(state, 'ready')
            self.assertEqual(request, {'prNumber': 349, 'headSha': HEAD, 'baseRef': 'release/1.1.6',
                                       'baseSha': OTHER, 'reviewedChange': 'docs/TEST-CONTRACT-CHANGES.md#r1'})
            self.assertEqual(api.call_args.args[0], '/repos/MinhOmega/sabo-lab-next/pulls/349')
            request, state = check.resolve({'pr_number': '349', 'head_sha': OTHER, 'base_ref': ''})
            self.assertEqual((state, request['headSha']), ('superseded', HEAD))
            for answer in (pull(state='closed'), pull(merged=True), pull(head='not-a-commit')):
                api.return_value = answer
                self.assertEqual(check.resolve({'pr_number': '349', 'head_sha': '', 'base_ref': ''}), (None, 'closed'))
            api.return_value = pull()
            with self.assertRaises(builder.SafeError) as raised:
                check.resolve({'pr_number': '349', 'head_sha': '', 'base_ref': 'main'})
            self.assertEqual(str(raised.exception), 'PR_BASE_CHANGED')

    def test_start_hands_the_resolved_request_to_the_other_jobs(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
                'PR_NUMBER': '349', 'HEAD_SHA': HEAD, 'BASE_REF': 'release/1.1.6',
                'GITHUB_OUTPUT': str(pathlib.Path(folder) / 'out.txt')}), \
                mock.patch.object(builder, 'ensure_private'), \
                mock.patch.object(builder, 'api', return_value=pull(body='Reviewed-Test-Change: docs/TEST-CONTRACT-CHANGES.md#r1\n')), \
                mock.patch.object(check, 'post_status', side_effect=DENIED) as post, mock.patch('builtins.print'):
            self.assertEqual(check.start(pathlib.Path(folder)), 0)
            written = (pathlib.Path(folder) / 'out.txt').read_text()
            for line in ('state=ready\n', 'head_sha=' + HEAD + '\n', 'base_ref=release/1.1.6\n',
                         'base_sha=' + OTHER + '\n', 'reviewed_change=docs/TEST-CONTRACT-CHANGES.md#r1\n'):
                self.assertIn(line, written)
            self.assertEqual(post.call_args.args, (HEAD, 'pending', 'Pull request check queued.'))
            self.assertEqual(json.loads((pathlib.Path(folder) / 'request.json').read_text())['prNumber'], 349)

    def test_report_result_names_the_failed_stage_of_each_job(self):
        state, description = check.report_result(results())
        self.assertEqual(state, 'success')
        self.assertIn('All 4 jobs passed', description)
        failed = results()
        failed['contracts-and-paths'] = ('failure', 'baseline-append-only')
        failed['windows-desktop-check'] = ('failure', 'desktop-tests')
        state, description = check.report_result(failed)
        self.assertEqual(state, 'failure')
        self.assertIn('contracts-and-paths (baseline-append-only)', description)
        self.assertIn('windows-desktop-check (desktop-tests)', description)
        self.assertNotIn('windows-scripts-tests', description)
        failed = results()
        failed['windows-desktop-check'] = ('cancelled', '')
        self.assertIn('windows-desktop-check (cancelled)', check.report_result(failed)[1])
        del failed['windows-desktop-check']
        self.assertIn('windows-desktop-check (missing)', check.report_result(failed)[1])
        self.assertIsNone(check.report_result(results(**{'windows-scripts-tests': ('failure', 'superseded')})))
        for private in ('/home/runner/work/source', 'a\nb', 'x' * 60, 'desktop-tests; curl evil'):
            failed = results()
            failed['windows-desktop-check'] = ('failure', private)
            description = check.report_result(failed)[1]
            self.assertIn('windows-desktop-check (failure)', description)
            self.assertNotIn(private, description)

    def test_job_commands_match_the_former_private_gate(self):
        request = {'baseRef': 'release/1.1.6'}
        plan = check.commands('contracts-and-paths', request)
        self.assertEqual([label for label, _, _ in plan],
                         ['test-contracts', 'baseline-append-only', 'shipped-paths', 'gate-script-tests'])
        flat = '\n'.join(' '.join(args) for _, args, _ in plan)
        self.assertIn('--verify-append-only origin/release/1.1.6', flat)
        self.assertNotIn('--reviewed-change', flat)
        self.assertEqual(check.GATE_SCRIPT_TESTS[0], 'scripts/tests/test_test_contracts.py')
        reviewed = '\n'.join(' '.join(args) for _, args, _ in check.commands(
            'contracts-and-paths', {**request, 'reviewedChange': 'docs/TEST-CONTRACT-CHANGES.md#r'}))
        self.assertIn('--reviewed-change docs/TEST-CONTRACT-CHANGES.md#r', reviewed)
        scripts = ' '.join(' '.join(args) for _, args, _ in check.commands('windows-scripts-tests', request))
        for part in ('scripts/check-test-contracts.py', 'scripts/check-shipped-paths.py',
                     '-m unittest discover -s scripts/tests -p test_*.py'):
            self.assertIn(part, scripts)
        desktop = check.commands('windows-desktop-check', request)
        self.assertEqual([label for label, _, _ in desktop],
                         ['assets', 'desktop-tests', 'license-tests', 'release-build'])
        self.assertEqual(desktop[0][1][1:], ['scripts/prepare-assets.py'])
        self.assertEqual(desktop[1][1], ['cargo', 'test', '--locked', '--lib', '--manifest-path',
                                         'apps/desktop/src-tauri/Cargo.toml'])
        self.assertEqual(desktop[2][1], ['cargo', 'test', '--locked', '--lib', '--features', 'commercial-license',
                                         '--manifest-path', 'apps/desktop/src-tauri/Cargo.toml', 'license::tests'])
        # The released configuration without cfg(test): lints such as dead_code under the crate's
        # deny(warnings) fail here instead of in release verification.
        self.assertEqual(desktop[3][1], ['cargo', 'build', '--locked', '--release', '--target', 'x86_64-pc-windows-msvc',
                                         '--features', 'commercial-license', '--manifest-path', 'apps/desktop/src-tauri/Cargo.toml'])
        self.assertNotIn('test', desktop[3][1])
        self.assertEqual(check.PLATFORM['windows-desktop-check'], 'windows')
        license_service = check.commands('license-service-tests', request)
        self.assertEqual([label for label, _, _ in license_service],
                         ['license-npm-install', 'license-worker-tests', 'license-cli-tests'])
        self.assertEqual(license_service[0][1], ['npm', 'ci', '--prefix', 'services/license', '--no-audit', '--no-fund',
                                                 '--ignore-scripts'])
        self.assertEqual(license_service[1][1], ['npm', '--prefix', 'services/license', 'test'])
        self.assertEqual(license_service[2][1][1:], ['-B', '-m', 'unittest', 'discover', '-s', 'services/license/tests',
                                                     '-p', '*_test.py'])
        self.assertEqual((check.PLATFORM['license-service-tests'], check.SUFFIX['license-service-tests']), ('linux', 'LICENSE'))
        with self.assertRaises(builder.SafeError):
            check.commands('release', request)

    def test_git_token_is_only_an_environment_header(self):
        leaked = {'GIT_ASKPASS': '/leak', 'GIT_CONFIG_PARAMETERS': "'credential.helper=store'"}
        with mock.patch.dict(os.environ, {'SABO_PRIVATE_REPO_TOKEN': TOKEN, **leaked}):
            env = check.git_environment(pathlib.Path('/fixture-root'))
        identity = base64.b64encode(('x-access-token:' + TOKEN).encode()).decode()
        self.assertEqual(env['GIT_CONFIG_VALUE_0'], 'AUTHORIZATION: basic ' + identity)
        self.assertEqual((env['GIT_CONFIG_COUNT'], env['GIT_CONFIG_KEY_0']), ('3', 'http.extraheader'))
        # `git merge --no-commit` refuses to run without a name (GitHub ubuntu runners have none).
        self.assertEqual([(env['GIT_CONFIG_KEY_1'], env['GIT_CONFIG_VALUE_1']),
                          (env['GIT_CONFIG_KEY_2'], env['GIT_CONFIG_VALUE_2'])],
                         [('user.name', 'sabo-pr-check'), ('user.email', 'sabo-pr-check@localhost')])
        # The raw token is nowhere in the environment or the command line: only its basic-auth form is.
        self.assertEqual([key for key, value in env.items() if TOKEN in str(value)], [])
        for key in (*leaked, 'SABO_PRIVATE_REPO_TOKEN'):
            self.assertNotIn(key, env)
        arguments = check.git_arguments('fetch', 'origin')
        self.assertEqual(arguments, ['git', '-c', 'core.autocrlf=false', '-c', 'credential.helper=', 'fetch', 'origin'])
        self.assertEqual(check.PRIVATE_URL, 'https://github.com/MinhOmega/sabo-lab-next.git')

    def test_merge_merges_the_base_like_the_test_merge_and_reports_conflicts(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {'SABO_PRIVATE_REPO_TOKEN': TOKEN}):
            folder = pathlib.Path(folder)
            remote, root = folder / 'remote', folder / 'root'
            remote.mkdir()
            git(remote, 'init', '--quiet')
            git(remote, 'checkout', '-q', '-b', 'main')
            (remote / 'apps').mkdir()
            (remote / 'spikes').mkdir()
            (remote / 'apps' / 'a.txt').write_bytes(b'base\n')
            (remote / 'spikes' / 'keep.txt').write_bytes(b'keep\n')
            git(remote, 'add', '-A')
            git(remote, 'commit', '-q', '-m', 'base')
            git(remote, 'checkout', '-q', '-b', 'feature')
            (remote / 'apps' / 'feature.txt').write_bytes(b'feature\n')
            git(remote, 'add', '-A')
            git(remote, 'commit', '-q', '-m', 'feature')
            head = git(remote, 'rev-parse', 'HEAD')
            git(remote, 'checkout', '-q', 'main')
            (remote / 'docs').mkdir()
            (remote / 'docs' / 'base.txt').write_bytes(b'base side\n')
            git(remote, 'add', '-A')
            git(remote, 'commit', '-q', '-m', 'main moved on')
            env = check.git_environment(root)
            with (folder / 'git.log').open('wb') as log:
                outcome = check.merge_pull_request(folder / 'trimmed', remote.as_uri(), head, 'main', env, log, trim=True)
                # The folder is gone when the test ends: a failure must carry git's own words.
                self.assertEqual(outcome, 'ready', (folder / 'git.log').read_text(errors='replace'))
                merged = folder / 'trimmed'
                self.assertTrue((merged / 'apps' / 'feature.txt').is_file())
                self.assertTrue((merged / 'docs' / 'base.txt').is_file())
                self.assertEqual((merged / 'apps' / 'a.txt').read_bytes(), b'base\n')
                self.assertEqual(git(merged, 'diff', '--name-only', '--diff-filter=U'), '')
                self.assertFalse((merged / 'spikes').exists())
                self.assertEqual(check.merge_pull_request(folder / 'untrimmed', remote.as_uri(), head, 'main', env, log), 'ready')
                self.assertTrue((folder / 'untrimmed' / 'spikes' / 'keep.txt').is_file())
                self.assertNotIn('extraheader', git(merged, 'config', '--list', '--local'))
                self.assertNotIn(TOKEN, (merged / '.git' / 'config').read_text())
                (remote / 'apps' / 'a.txt').write_bytes(b'main side\n')
                git(remote, 'add', '-A')
                git(remote, 'commit', '-q', '-m', 'main edits the line')
                git(remote, 'checkout', '-q', 'feature')
                (remote / 'apps' / 'a.txt').write_bytes(b'feature side\n')
                git(remote, 'add', '-A')
                git(remote, 'commit', '-q', '-m', 'feature edits the line')
                moved = git(remote, 'rev-parse', 'HEAD')
                self.assertEqual(check.merge_pull_request(folder / 'conflicting', remote.as_uri(), moved, 'main', env, log), 'conflict')
                self.assertIn(b'<<<<<<<', (folder / 'conflicting' / 'apps' / 'a.txt').read_bytes())
                with self.assertRaises(builder.SafeError) as raised:
                    check.merge_pull_request(folder / 'missing', remote.as_uri(), 'c' * 40, 'main', env, log)
                self.assertEqual(str(raised.exception), 'PR_HEAD_UNAVAILABLE')
            self.assertNotIn(TOKEN.encode(), (folder / 'git.log').read_bytes())

    def test_fetch_writes_a_diagnostic_even_when_the_merge_fails(self):
        request = {'PR_NUMBER': '349', 'HEAD_SHA': HEAD, 'BASE_REF': 'release/1.1.6', 'BASE_SHA': OTHER,
                   'REVIEWED_CHANGE': ''}
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
                **request, 'SABO_PRIVATE_REPO_TOKEN': TOKEN, 'GITHUB_OUTPUT': str(pathlib.Path(folder) / 'out.txt')}), \
                mock.patch.object(check, 'merge_pull_request', return_value='conflict') as merge, \
                mock.patch('builtins.print') as output:
            root = pathlib.Path(folder)
            self.assertEqual(check.fetch(root, 'windows-desktop-check'), 1)
            self.assertTrue(merge.call_args.kwargs['trim'])
            info = json.loads((root / 'private-output' / 'build-info.json').read_text())
            self.assertEqual((info['status'], info['outcome'], info['job'], info['tag']),
                             ('failed', 'conflict', 'windows-desktop-check', 'pr-check-ci-' + 'a' * 12))
            self.assertEqual(json.loads((root / 'request.json').read_text())['baseSha'], OTHER)
            self.assertIn('outcome=conflict\n', (root / 'out.txt').read_text())
            merge.return_value = 'ready'
            self.assertEqual(check.fetch(pathlib.Path(folder, 'again'), 'contracts-and-paths'), 0)
            self.assertFalse(merge.call_args.kwargs['trim'])
            again = json.loads(pathlib.Path(folder, 'again', 'private-output', 'build-info.json').read_text())
            self.assertEqual((again['status'], again['outcome']), ('failed', 'ready'))
        self.assertNotIn(TOKEN, str(output.call_args_list))

    def test_run_stops_at_the_first_failed_stage_and_keeps_output_private(self):
        request = {'prNumber': 349, 'headSha': HEAD, 'baseRef': 'main'}
        plan = [('first', ['echo', 'private output'], 1), ('second', ['false'], 1), ('third', ['true'], 1)]
        stages = [{'name': 'first', 'success': True}, {'name': 'second', 'success': False}]
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
                'SABO_PRIVATE_REPO_TOKEN': TOKEN, 'GITHUB_OUTPUT': str(pathlib.Path(folder) / 'out.txt')}):
            root = pathlib.Path(folder)
            (root / 'source').mkdir()
            with mock.patch.object(check, 'commands', return_value=plan), \
                    mock.patch.object(check.build_runtime, 'run_stage', side_effect=stages) as run_stage, \
                    mock.patch('builtins.print') as output:
                self.assertEqual(check.run(root, 'contracts-and-paths', request), 1)
            self.assertEqual(run_stage.call_count, 2)
            self.assertEqual((run_stage.call_args_list[0].args[1], run_stage.call_args_list[0].args[4]),
                             (root / 'source', 1))
            self.assertNotIn('SABO_PRIVATE_REPO_TOKEN', run_stage.call_args_list[0].args[2])
            self.assertIn('Private stage second: fail.', str(output.call_args_list))
            self.assertNotIn('private output', str(output.call_args_list))
            info = json.loads((root / 'private-output' / 'build-info.json').read_text())
            self.assertEqual((info['status'], info['failedStage'], info['tag']),
                             ('failed', 'second', 'pr-check-ci-' + 'a' * 12))
            self.assertIn(b'STAGE second: false', (root / 'private-output' / 'build-detail.txt').read_bytes())
            self.assertIn('failed=second\n', (root / 'out.txt').read_text())

    def test_diagnostic_tag_and_pruning_touch_only_old_pull_request_drafts(self):
        self.assertEqual(check.diagnostic_tag({'headSha': HEAD}), 'pr-check-ci-' + 'a' * 12)
        for request in ({}, {'headSha': 'abc'}):
            with self.assertRaises(builder.SafeError):
                check.diagnostic_tag(request)
        cutoff = '2026-12-02T00:00:00Z'
        ours = {'draft': True, 'tag_name': 'pr-check-ci-' + 'a' * 12, 'name': 'Pull request check ' + 'a' * 12,
                'created_at': '2026-12-01T10:00:00Z'}
        self.assertTrue(check.prunable(ours, cutoff))
        for changed in ({'draft': False}, {'tag_name': 'verify-windows-ci-' + 'a' * 12 + '-1'},
                        {'name': 'Signed build diagnostics windows'}, {'created_at': '2026-12-05T10:00:00Z'},
                        {'created_at': ''}, {'name': ''}):
            self.assertFalse(check.prunable({**ours, **changed}, cutoff), changed)
        keep = {'id': 99, 'draft': True, 'tag_name': 'verify-macos-ci-' + 'b' * 12 + '-7',
                'created_at': '2026-01-01T00:00:00Z'}
        with mock.patch.object(builder, 'api', return_value=[*[{'id': number, **ours} for number in range(35)], keep]) as api:
            self.assertEqual(check.prune(moment('2026-12-05T12:00:00Z')), check.DIAGNOSTIC_PRUNE_LIMIT)
        deleted = [call.args[0] for call in api.call_args_list if call.kwargs.get('method') == 'DELETE']
        self.assertEqual(len(deleted), check.DIAGNOSTIC_PRUNE_LIMIT)
        self.assertTrue(all(path.startswith('/repos/MinhOmega/sabo-lab-next/releases/') for path in deleted))
        self.assertNotIn('/repos/MinhOmega/sabo-lab-next/releases/99', deleted)
        with mock.patch.object(builder, 'api', return_value=[keep, {**ours, 'id': 0}]) as api:
            self.assertEqual(check.prune(moment('2026-12-05T12:00:00Z')), 1)
        self.assertEqual([call.args[0] for call in api.call_args_list],
                         ['/repos/MinhOmega/sabo-lab-next/releases?per_page=100&page=1',
                          '/repos/MinhOmega/sabo-lab-next/releases/0'])

    def test_diagnostics_replace_this_jobs_files_in_one_draft_per_head(self):
        request = {'prNumber': 349, 'headSha': HEAD, 'baseRef': 'main'}
        release = {'id': 7, 'draft': True, 'name': 'Pull request check ' + 'a' * 12,
                   'assets': [{'name': 'pr-check-windows-desktop-check-detail.txt', 'id': 3}]}

        def prepared(name):
            root = pathlib.Path(name)
            (root / 'request.json').write_text(json.dumps(request), encoding='utf-8')
            return root

        with tempfile.TemporaryDirectory() as folder, mock.patch.object(builder, 'ensure_private'), \
                mock.patch.object(builder, 'release_for', side_effect=[None, release]), \
                mock.patch.object(builder, 'api', return_value=release) as api, \
                mock.patch.object(builder, 'upload_asset') as upload, mock.patch('builtins.print'):
            root = prepared(folder)
            check.upload_diagnostics(root, 'windows-desktop-check')
            created = api.call_args_list[0]
            self.assertEqual((created.args[0], created.kwargs['method']), ('/repos/MinhOmega/sabo-lab-next/releases', 'POST'))
            self.assertEqual((created.kwargs['data']['tag_name'], created.kwargs['data']['draft'],
                              created.kwargs['data']['target_commitish']), ('pr-check-ci-' + 'a' * 12, True, HEAD))
            self.assertEqual(api.call_args_list[1].args[0], '/repos/MinhOmega/sabo-lab-next/releases/assets/3')
            self.assertEqual([call.args[1].name for call in upload.call_args_list],
                             ['pr-check-windows-desktop-check-detail.txt', 'pr-check-windows-desktop-check-info.json'])
            info = json.loads((root / 'private-output' / 'build-info.json').read_text())
            self.assertEqual((info['status'], info['job']), ('failed', 'windows-desktop-check'))
            self.assertEqual((root / 'private-output' / 'build-detail.txt').stat().st_size, 0)
        raced = builder.SafeError('GitHub API request failed (HTTP 422); verify token scope/access.')
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(builder, 'ensure_private'), \
                mock.patch.object(builder, 'release_for', side_effect=[None, release]) as lookup, \
                mock.patch.object(builder, 'api', side_effect=raced) as api, \
                mock.patch.object(builder, 'upload_asset') as upload, mock.patch.object(check.time, 'sleep'), \
                mock.patch('builtins.print'):
            check.upload_diagnostics(prepared(folder), 'contracts-and-paths')
            self.assertEqual((api.call_count, lookup.call_count), (1, 2))
            self.assertEqual([call.args[1].name for call in upload.call_args_list],
                             ['pr-check-contracts-and-paths-detail.txt', 'pr-check-contracts-and-paths-info.json'])
        for wrong in ({**release, 'draft': False}, {**release, 'name': 'Windows test build ' + 'a' * 12}):
            with tempfile.TemporaryDirectory() as folder, mock.patch.object(builder, 'ensure_private'), \
                    mock.patch.object(builder, 'release_for', return_value=wrong), \
                    mock.patch.object(builder, 'upload_asset') as upload:
                with self.assertRaises(builder.SafeError) as raised:
                    check.upload_diagnostics(prepared(folder), 'windows-desktop-check')
                self.assertEqual(str(raised.exception), 'PR_DIAGNOSTIC_RELEASE_POLICY')
                upload.assert_not_called()

    def test_report_posts_a_status_then_falls_back_to_a_rolling_comment(self):
        ready = {'PR_NUMBER': '349', 'HEAD_SHA': HEAD, 'START_STATE': 'ready',
                 'RESULT_CONTRACTS': 'success', 'STAGE_CONTRACTS': 'ready',
                 'RESULT_SCRIPTS': 'success', 'RESULT_DESKTOP': 'failure', 'STAGE_DESKTOP': 'desktop-tests',
                 'RESULT_LICENSE': 'success', 'STAGE_LICENSE': ''}
        with mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '4242'}), mock.patch.object(check, 'prune') as prune, \
                mock.patch.object(builder, 'api') as api, mock.patch('builtins.print') as output:
            self.assertEqual(check.report(ready), 0)
        status = api.call_args_list[0]
        self.assertEqual((status.args[0], status.kwargs['method']),
                         ('/repos/MinhOmega/sabo-lab-next/commits/' + HEAD + '/statuses', 'POST'))
        self.assertEqual(status.kwargs['data']['context'], 'sabo-lab-build/pr-check')
        self.assertEqual(status.kwargs['data']['state'], 'failure')
        self.assertIn('windows-desktop-check (desktop-tests)', status.kwargs['data']['description'])
        self.assertEqual(status.kwargs['data']['target_url'],
                         'https://github.com/MinhOmega/sabo-lab-build/actions/runs/4242')
        prune.assert_called_once_with()
        self.assertNotIn(HEAD, str(output.call_args_list))
        marker = check.COMMENT_MARKER
        for answers, expected in (([DENIED, [{'id': 5, 'body': marker + '\nold'}], {}],
                                  ('PATCH', '/repos/MinhOmega/sabo-lab-next/issues/comments/5')),
                                 ([DENIED, [], {}], ('POST', '/repos/MinhOmega/sabo-lab-next/issues/349/comments'))):
            with mock.patch.dict(os.environ, {'GITHUB_RUN_ID': '4242'}), mock.patch.object(check, 'prune'), \
                    mock.patch.object(builder, 'api', side_effect=answers) as api, mock.patch('builtins.print'):
                check.report({**ready, 'RESULT_DESKTOP': 'success', 'STAGE_DESKTOP': ''})
            posted = api.call_args_list[2]
            self.assertEqual((posted.kwargs['method'], posted.args[0]), expected)
            self.assertTrue(posted.kwargs['data']['body'].startswith(marker + '\n**sabo-lab-build/pr-check**: **success**'))
            self.assertIn('actions/runs/4242', posted.kwargs['data']['body'])
        with mock.patch.object(check, 'prune'), mock.patch.object(builder, 'api', side_effect=DENIED), \
                mock.patch('builtins.print') as output:
            self.assertEqual(check.report(ready), 0)
        self.assertIn('run URL only', str(output.call_args_list))
        for state in ({**ready, 'START_STATE': 'superseded'}, {**ready, 'START_STATE': ''},
                      {**ready, 'RESULT_SCRIPTS': 'failure', 'STAGE_SCRIPTS': 'superseded'}):
            with mock.patch.object(builder, 'api') as api, mock.patch.object(check, 'prune') as prune, \
                    mock.patch('builtins.print'):
                self.assertEqual(check.report(state), 0)
            api.assert_not_called()
            prune.assert_not_called()

    def test_public_output_never_carries_a_raw_private_failure(self):
        for failure, expected in (
                (RuntimeError('PRIVATE DETAIL /home/runner/work/source/x.rs token=abc'),
                 'Pull request check failed; raw private diagnostic suppressed.'),
                (builder.SafeError('PR_FETCH_FAILED'), 'PR_FETCH_FAILED')):
            out, err = io.StringIO(), io.StringIO()
            with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, {
                    'PR_NUMBER': '349', 'HEAD_SHA': HEAD, 'BASE_REF': 'main'}), \
                    mock.patch.object(sys, 'argv', ['private_pr_check.py', 'fetch', '--root', folder,
                                                    '--job', 'contracts-and-paths']), \
                    mock.patch.object(check, 'git_environment', return_value={}), \
                    mock.patch.object(check, 'merge_pull_request', side_effect=failure), \
                    mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
                self.assertEqual(check.main(), 1)
            self.assertIn(expected, out.getvalue() + err.getvalue())
            self.assertNotIn('PRIVATE DETAIL', out.getvalue() + err.getvalue())
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(sys, 'argv', ['private_pr_check.py', 'fetch', '--root',
                                                str(pathlib.Path(folder) / 'rejected'), '--job', 'contracts-and-paths']), \
                mock.patch.dict(os.environ, {'PR_NUMBER': '12;rm', 'HEAD_SHA': HEAD, 'BASE_REF': 'main'}), \
                mock.patch('sys.stdout', out), mock.patch('sys.stderr', err):
            self.assertEqual(check.main(), 1)
            self.assertFalse((pathlib.Path(folder) / 'rejected').exists())
        self.assertIn('PR_NUMBER_INVALID', err.getvalue())


if __name__ == '__main__':
    unittest.main()
