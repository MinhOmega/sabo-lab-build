"""Game profile retarget/publish orchestration (public part): inputs, review gates, what reaches the
public log and the workflows. No private access: the GitHub API and the private checkout are faked."""
import contextlib
import io
import pathlib
import re
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import builder  # noqa: E402
import game_profile as gp  # noqa: E402

WORKFLOWS = ROOT / '.github/workflows'
SHA = 'a' * 40
HEAD = 'b' * 40
LD9 = 'https://cdnv2.kiemhieptinh1.vn/jxbqplayer/APKs/261215/KHT1M_LD9.apk'


def env(**change):
    value = {'MODE': 'retarget', 'CODE': '10562', 'NAME': '1.5.62', 'LITE': '', 'LD9': LD9}
    value.update(change)
    return value


class InputTests(unittest.TestCase):
    def test_watcher_inputs_are_validated_before_use(self):
        self.assertEqual(gp.inputs(env())['LD9'], LD9)
        self.assertEqual(gp.inputs(env(MODE='seed', CODE='10561', NAME='1.5.61'))['MODE'], 'seed')
        for bad in (env(MODE='build'), env(CODE='1056'), env(CODE='10562; rm -rf /'), env(NAME='1.5.62 x'),
                    env(LD9='http://cdnv2.kiemhieptinh1.vn/a.apk'), env(LD9='https://evil.example/KHT1M_LD9.apk'),
                    env(LD9='https://kiemhieptinh1.vn.evil.example/a.apk'), env(LD9='https://cdnv2.kiemhieptinh1.vn/a.apk?x=$(id)'),
                    env(LD9='')):
            with self.assertRaises(builder.SafeError, msg=bad):
                gp.inputs(bad)

    def test_asset_downloads_follow_only_githubs_asset_host(self):
        self.assertTrue(gp.asset_location_ok('https://objects.githubusercontent.com/x?sig=1'))
        self.assertTrue(gp.asset_location_ok('https://release-assets.githubusercontent.com/x'))
        for bad in ('http://objects.githubusercontent.com/x', 'https://githubusercontent.com.evil.example/x',
                    'https://u:p@objects.githubusercontent.com/x', 'https://objects.githubusercontent.com:8443/x', 'no url'):
            self.assertFalse(gp.asset_location_ok(bad), bad)


class FakeApi:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, path, method='GET', data=None, **_):
        self.calls.append((method, path))
        for pattern, value in self.routes.items():
            if re.search(pattern, path):
                if isinstance(value, Exception):
                    raise value
                return value
        raise AssertionError('unexpected API call ' + path)


def patched(routes, releases=None):
    stack = contextlib.ExitStack()
    api = FakeApi(routes)
    stack.enter_context(mock.patch.object(builder, 'api', api))
    stack.enter_context(mock.patch.object(builder, 'ensure_private', lambda: None))
    stack.enter_context(mock.patch.object(builder, 'release_for', lambda tag: (releases or {}).get(tag)))
    return stack, api


class PublishGateTests(unittest.TestCase):
    def test_detect_returns_the_newest_profile_commit_without_a_publish_record(self):
        stack, _ = patched({r'/commits\?sha=main': [{'sha': SHA}]})
        with stack:
            self.assertEqual(gp.detect(), SHA)
        stack, _ = patched({r'/commits\?sha=main': [{'sha': SHA}]}, {gp.PUBLISHED + SHA[:12]: {'draft': True}})
        with stack:
            self.assertEqual(gp.detect(), '')
        stack, _ = patched({r'/commits\?sha=main': []})
        with stack:
            self.assertEqual(gp.detect(), '')
            self.assertEqual(gp.detect(HEAD), HEAD, 'a hand re-run names the commit')
            with self.assertRaises(builder.SafeError):
                gp.detect('main')

    def test_only_a_merged_pull_request_with_a_green_pr_check_is_published(self):
        merged = [{'number': 7, 'merged_at': '2026-12-17T00:00:00Z', 'base': {'ref': 'main'}, 'head': {'sha': HEAD}}]
        files = [{'filename': 'apps/desktop/src-tauri/agent/profiles/1.5.62/x64.json'}]
        green = {'statuses': [{'context': 'sabo-lab-build/pr-check', 'state': 'success'}]}
        stack, _ = patched({r'/commits/a+/pulls$': merged, r'/commits/b+/status$': green, r'/pulls/7/files': files})
        with stack:
            pull, names = gp.reviewed_pull_request(SHA)
        self.assertEqual((pull['number'], names), (7, [files[0]['filename']]))
        for routes in (
                {r'/commits/a+/pulls$': [dict(merged[0], merged_at=None)]},
                {r'/commits/a+/pulls$': [dict(merged[0], base={'ref': 'release/1.1.13'})]},
                {r'/commits/a+/pulls$': [], },
                {r'/commits/a+/pulls$': merged, r'/commits/b+/status$': {'statuses': [{'context': 'sabo-lab-build/pr-check', 'state': 'pending'}]}},
                {r'/commits/a+/pulls$': merged, r'/commits/b+/status$': {'statuses': [{'context': 'other', 'state': 'success'}]}}):
            stack, _ = patched(routes)
            with stack, self.assertRaises(builder.SafeError):
                gp.reviewed_pull_request(SHA)

    def test_publish_runs_the_private_checks_and_hands_the_key_to_the_signing_step_only(self):
        calls = []

        def python(self, *args, failure, stdin=None, capture=False, env=None):
            calls.append((args[0], args[1] if len(args) > 1 else '', stdin, env))
            if args[:2] == ('scripts/game_profile_publish.py', 'sign'):
                pathlib.Path(args[3]).write_text('[]')
            return b''

        secrets = {'GAME_PROFILE_SIGNING_KEY': 'PEM-TEST', 'GAME_PROFILE_SIGNING_KID': 'game-profile-test',
                   'GAME_PROFILE_WORKER_URL': 'https://license.example.com', 'SABO_PRIVATE_REPO_TOKEN': 'token-test'}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict('os.environ', secrets), \
                mock.patch.object(builder, 'ensure_private', lambda: None), \
                mock.patch.object(gp, 'reviewed_pull_request', lambda sha: ({'number': 7}, ['apps/desktop/src-tauri/agent/profiles/a.json'])), \
                mock.patch.object(gp.Work, 'checkout', lambda self, sha: None), \
                mock.patch.object(gp.Work, 'python', python), \
                mock.patch.object(gp, 'save_diagnostics', lambda *a: None), \
                mock.patch.object(gp, 'close_issues', lambda files: []):
            info = gp.publish(pathlib.Path(tmp), SHA)
        self.assertEqual(info['state'], 'published', info)
        self.assertEqual([(script, sub) for script, sub, _, _ in calls], [
            ('scripts/check-game-profile-pr.py', ''), ('scripts/game_profile_publish.py', 'verify'),
            ('scripts/game_profile_publish.py', 'sign'), ('scripts/game_profile_publish.py', 'publish')])
        self.assertEqual(calls[0][2], b'apps/desktop/src-tauri/agent/profiles/a.json\n', 'the merged PR files go through the allowlist')
        for script, sub, _, child in calls:
            has_key = (child or {}).get('GAME_PROFILE_SIGNING_KEY') == 'PEM-TEST'
            self.assertEqual(has_key, sub == 'sign', (script, sub))
            self.assertNotIn('token-test', ' '.join((child or {}).values()), 'no private script gets the token')

    def test_alert_issues_of_published_builds_are_closed(self):
        issues = [{'number': 3, 'title': 'Game 1.5.62 (10562)'}, {'number': 4, 'title': 'Game 1.5.63 (10563)'},
                  {'number': 5, 'title': 'Game 1.5.62 (10562)', 'pull_request': {}}]
        stack, api = patched({r'/issues\?state=open': issues, r'/issues/3/comments': {}, r'/issues/3$': {}})
        with stack:
            closed = gp.close_issues(['apps/desktop/src-tauri/agent/profiles/1.5.62/x86_64.0123456789ab.json',
                                      'apps/desktop/src-tauri/agent/profiles/1.5.63/REPORT.md'])
        self.assertEqual(closed, [3])
        self.assertIn(('PATCH', '/repos/MinhOmega/sabo-lab-next/issues/3'), api.calls)
        stack, api = patched({})
        with stack:
            self.assertEqual(gp.close_issues(['apps/desktop/src-tauri/agent/renames/10562.json']), [])
        self.assertEqual(api.calls, [])

    def test_public_output_is_one_line_without_private_detail(self):
        info = {'state': 'needs-code', 'stage': 'done', 'pullRequest': 9, 'source': SHA, 'versionCode': 10562}
        out = io.StringIO()
        with mock.patch.object(gp, 'retarget', lambda root: info), mock.patch.dict('os.environ', {'CODE': '10562'}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gp.main(['retarget', '--root', 'x']), 0)
        self.assertEqual(out.getvalue(), 'Game profile retarget: needs-code (done).\n')
        out = io.StringIO()
        with mock.patch.object(gp, 'publish', lambda root, sha: {'state': 'failed', 'stage': 'review', 'error': 'GAME_PUBLISH_PR_CHECK_NOT_GREEN'}), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gp.main(['publish', '--root', 'x', '--sha', SHA]), 1)
        self.assertEqual(out.getvalue(), 'Game profile publish: failed (review, GAME_PUBLISH_PR_CHECK_NOT_GREEN).\n')


class CronTests(unittest.TestCase):
    def test_a_handled_build_stops_before_any_checkout(self):
        value = gp.inputs(env())
        now = gp.datetime.datetime(2026, 12, 17, 12, 0, tzinfo=gp.datetime.timezone.utc)
        def run(releases, branches, attempts):
            routes = {r'/branches/': {} if branches else builder.SafeError('GitHub API request failed (HTTP 404); x'),
                      r'/releases\?per_page': attempts}
            stack, _ = patched(routes, releases)
            with stack:
                return gp.handled(value, now)
        self.assertEqual(run({'game-inputs-10562': {'draft': True}}, False, []), 'inputs cached')
        self.assertEqual(run({}, True, []), 'branch exists')
        old = [{'tag_name': 'game-retarget-10562-%s' % i, 'created_at': '2026-12-16T00:00:00Z'} for i in range(4)]
        self.assertEqual(run({}, False, old), 'attempts exhausted')
        self.assertEqual(run({}, False, [{'tag_name': 'game-retarget-10562-9', 'created_at': '2026-12-17T08:00:00Z'}]), 'recent attempt')
        self.assertEqual(run({}, False, [{'tag_name': 'game-retarget-10562-9', 'created_at': '2026-12-17T05:00:00Z'},
                                         {'tag_name': 'game-retarget-10561-9', 'created_at': '2026-12-17T11:00:00Z'}]), '')

    def test_discover_runs_the_private_script_without_secrets_and_validates_its_answer(self):
        seen = {}
        def run(args, cwd, env, capture_output, timeout):
            seen['args'], seen['env'] = args, env
            return mock.Mock(returncode=0, stdout=b'{"versionName": "1.5.62", "versionCode": 10562, "lite": "", "ld9": "%s"}' % LD9.encode())
        content = {'type': 'file', 'encoding': 'base64', 'content': gp.base64.b64encode(b'print(1)').decode()}
        secrets = {'SABO_PRIVATE_REPO_TOKEN': 'token-test', 'GAME_PROFILE_SIGNING_KEY': 'PEM-TEST'}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict('os.environ', secrets):
            stack, _ = patched({r'/contents/scripts/apk_range.py\?ref=a+$': content})
            with stack:
                value = gp.discover(tmp, SHA, run)
            self.assertEqual((pathlib.Path(tmp) / 'discover/apk_range.py').read_bytes(), b'print(1)')
        self.assertEqual((value['CODE'], value['LD9'], value['LITE']), ('10562', LD9, ''))
        self.assertEqual(seen['args'][-1], 'discover')
        self.assertNotIn('token-test', ' '.join(seen['env'].values()))
        self.assertNotIn('GAME_PROFILE_SIGNING_KEY', seen['env'])
        bad = lambda *a, **k: mock.Mock(returncode=0, stdout=b'{"versionName": "1.5.62", "versionCode": 10562, "ld9": "https://evil.example/a.apk"}')
        with tempfile.TemporaryDirectory() as tmp:
            stack, _ = patched({r'/contents/': content})
            with stack, self.assertRaises(builder.SafeError):
                gp.discover(tmp, SHA, bad)

    def test_a_cron_pass_with_nothing_new_touches_no_checkout_and_no_release(self):
        out = io.StringIO()
        with mock.patch.dict('os.environ', {'CODE': '', 'MODE': '', 'EVENT': 'schedule'}), \
                mock.patch.object(builder, 'ensure_private', lambda: None), \
                mock.patch.object(builder, 'select_commit', lambda value: SHA), \
                mock.patch.object(gp, 'discover', lambda root, sha: gp.inputs(env())), \
                mock.patch.object(gp, 'handled', lambda value, sha='': 'inputs cached'), \
                mock.patch.object(gp, 'backing_off', lambda: False), \
                mock.patch.object(gp, 'Work', side_effect=AssertionError('no checkout')), \
                mock.patch.object(gp, 'save_diagnostics', side_effect=AssertionError('no release')), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gp.main(['retarget', '--root', 'x']), 0)
        self.assertEqual(out.getvalue(), 'Game profile retarget: nothing new (inputs cached).\n')


class CronGuardTests(unittest.TestCase):
    def test_a_build_the_app_already_ships_stops_as_bundled_before_any_checkout(self):
        value = gp.inputs(env(CODE='10561', NAME='1.5.61'))
        listing = [{'name': 'FridaScript-arm64.js'}, {'name': 'arm64-1.5.61.json'}, {'name': 'x64-1.5.61.json'}, {'name': 'profiles'}]
        stack, api = patched({r'/contents/apps/desktop/src-tauri/agent\?ref=a+$': listing})
        with stack:
            self.assertEqual(gp.handled(value, sha=SHA), 'bundled')
        self.assertEqual(len(api.calls), 1, 'no release or branch lookup, no checkout')
        newer = gp.inputs(env())
        stack, _ = patched({r'/agent\?ref=': listing, r'/agent/profiles/1\.5\.62\?ref=': [{'name': 'x64.json'}]})
        with stack:
            self.assertEqual(gp.handled(newer, sha=SHA), 'profile exists')
        missing = builder.SafeError('GitHub API request failed (HTTP 404); verify token scope/access.')
        stack, _ = patched({r'/agent\?ref=': listing, r'/agent/profiles/': missing, r'/branches/': missing,
                            r'/releases\?per_page': []})
        with stack:
            self.assertEqual(gp.handled(newer, sha=SHA), '')
        forbidden = builder.SafeError('GitHub API request failed (HTTP 403); verify token scope/access.')
        stack, _ = patched({r'/agent\?ref=': forbidden})
        with stack, self.assertRaises(builder.SafeError):
            gp.handled(newer, sha=SHA)

    def test_failed_runs_back_off_four_per_six_hours(self):
        now = gp.datetime.datetime(2026, 12, 17, 12, 0, tzinfo=gp.datetime.timezone.utc)
        def runs(*times):
            return {'workflow_runs': [{'created_at': '2026-12-17T%s:00:00Z' % t} for t in times]}
        for times, expected in ((('11', '10', '09', '08'), True), (('11', '10', '09'), False),
                                (('11', '10', '09', '05'), False)):
            with mock.patch.object(gp.signed, 'public_api', lambda path, value=runs(*times): value):
                self.assertEqual(gp.backing_off(now), expected, times)

    def test_a_token_without_permission_ends_in_one_line_and_counts_as_a_failed_run(self):
        out = io.StringIO()
        forbidden = builder.SafeError('GitHub API request failed (HTTP 403); verify token scope/access.')
        def deny():
            raise forbidden
        with mock.patch.dict('os.environ', {'CODE': '', 'MODE': '', 'EVENT': 'schedule'}), \
                mock.patch.object(gp, 'backing_off', lambda: False), \
                mock.patch.object(builder, 'ensure_private', deny), contextlib.redirect_stdout(out):
            self.assertEqual(gp.main(['retarget', '--root', 'x']), 1, 'a failed run is what backing_off counts')
        self.assertEqual(out.getvalue(), 'Game profile retarget: failed (GitHub API request failed (HTTP 403); verify token scope/access.).\n')
        out = io.StringIO()
        with mock.patch.dict('os.environ', {'CODE': '', 'MODE': '', 'EVENT': 'schedule'}), \
                mock.patch.object(gp, 'backing_off', lambda: True), \
                mock.patch.object(builder, 'ensure_private', side_effect=AssertionError('no private call while backing off')), \
                contextlib.redirect_stdout(out):
            self.assertEqual(gp.main(['retarget', '--root', 'x']), 0)
        self.assertEqual(out.getvalue(), 'Game profile retarget: nothing new (backing off after failures).\n')

    def test_an_unexpected_error_never_prints_a_traceback(self):
        out, err = io.StringIO(), io.StringIO()
        def boom(root):
            raise ValueError('/home/runner/private/path secret-ish detail')
        with mock.patch.dict('os.environ', {'CODE': '10562'}), mock.patch.object(gp, 'retarget', boom), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(gp.main(['retarget', '--root', 'x']), 1)
        self.assertEqual(out.getvalue(), 'Game profile retarget: failed (ValueError).\n')
        self.assertEqual(err.getvalue(), '')


class WorkflowTests(unittest.TestCase):
    def read(self, name):
        return (WORKFLOWS / name).read_text(encoding='utf-8')

    def test_no_private_data_can_reach_the_public_run(self):
        for name in ('game-profile-retarget.yml', 'game-profile-publish.yml'):
            text = self.read(name)
            self.assertNotIn('upload-artifact', text, name)
            self.assertNotIn('actions/cache', text, name)
            self.assertNotIn('private-build', text, name)
            self.assertIn("if: github.ref == 'refs/heads/main'", text, name)
            self.assertIn('persist-credentials: false', text, name)
            self.assertIn('if: always()', text if name.endswith('retarget.yml') else text.split('  publish:')[1], name)
            for line in text.splitlines():
                if line.strip().startswith('run:'):
                    self.assertNotIn('${{', line, name + ': expressions reach scripts through env only')

    def test_the_signing_key_is_only_in_the_publish_job_of_its_environment(self):
        text = self.read('game-profile-publish.yml')
        detect, publish = text.split('\n  publish:\n')
        self.assertNotIn('environment:', detect)
        self.assertNotIn('SIGNING', detect)
        self.assertIn('environment: game-profile-signing', publish)
        self.assertEqual(text.count('secrets.GAME_PROFILE_SIGNING_KEY'), 1)
        self.assertIn('schedule:', text)
        retarget = self.read('game-profile-retarget.yml')
        self.assertNotIn('environment:', retarget)
        self.assertEqual(sorted(set(re.findall(r'secrets\.(\w+)', retarget))), ['SABO_PRIVATE_REPO_TOKEN'])
        self.assertIn('workflow_dispatch:', retarget)
        self.assertIn('schedule:', retarget, 'the retarget starts on its own cron: no outside token dispatches it')
        self.assertIn('group: game-profile-retarget\n', retarget)


if __name__ == '__main__':
    unittest.main()
