"""The Windows-only build error is still caught at the pull request.

The private repository used to pin this in its own quality gate
(`scripts/tests/test_pr_quality_gate_windows_job_114.py`). That gate moved
here, so the guarantee moves with it: the desktop job links and runs exactly
the builder's `desktop-tests` + `license-tests` stages, and nothing private
(source, output, token) leaks into this public repository.
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import private_pr_check as check

WORKFLOW = ROOT / '.github' / 'workflows' / 'private-pr-check.yml'
CHECKOUT = '3d3c42e5aac5ba805825da76410c181273ba90b1'
DESKTOP = 'windows-desktop-check'
LICENSE = 'license-service-tests'
LICENSE_RUN = 'private_pr_check.py run --root "$RUNNER_TEMP/sabo-pr-check" --job license-service-tests'
SETUP_NODE = 'actions/setup-node@949feb2413d6458794dcd2491c4babbbce0c15c1'
RUN = 'private_pr_check.py run --root "$RUNNER_TEMP/sabo-signed-windows" --job windows-desktop-check'
FETCH = 'private_pr_check.py fetch'
CACHE = 'private_cache.py restore'
TOKEN_LINE = '          SABO_PRIVATE_REPO_TOKEN: ${{ secrets.SABO_PRIVATE_REPO_TOKEN }}\n'
SOURCE_ORDER = 'the private source must be fetched and the cache restored before the tests run'
CLEANUP = 'a failed job may keep the private source'


def pinned_channel():
    """The toolchain every release workflow of this repository pins."""
    found = set()
    for name in ('signed-desktop.yml', 'verify-delivery.yml'):
        match = re.search(r'(?m)^\s+toolchain:\s*(\S+)\s*$',
                          WORKFLOW.with_name(name).read_text(encoding='utf-8'))
        assert match, name + ' does not pin a toolchain'
        found.add(match.group(1))
    assert len(found) == 1, 'release workflows pin different toolchains'
    return found.pop()


def job(text, name):
    """Body of job `name` in `text`, up to the next job; None when the job is gone."""
    start = re.search(r'(?m)^  ' + re.escape(name) + r':[ \t]*$', text)
    if not start:
        return None
    rest = text[start.end():]
    end = re.search(r'(?m)^  [A-Za-z0-9_-]+:[ \t]*$', rest)
    return rest[:end.start()] if end else rest


def steps(body):
    """Each step of a job body as its own text; the job header is not a step."""
    return [part for part in re.split(r'(?m)(?=^      - (?:uses|name):)', body)
            if part.lstrip().startswith('- ')]


def weakened(text, name, old, new):
    """`text` with `old` replaced by `new` inside job `name` only."""
    body = job(text, name)
    changed = body.replace(old, new, 1)
    assert changed != body, 'a mutation must change the workflow'
    return text.replace(body, changed, 1)


def plan_problems(plan):
    """Why the desktop job's commands would let a Windows-only build error through."""
    found = []
    # Python is the interpreter of this process; every other command is spelled out in full.
    runs = [args[1:] if args and args[0] == sys.executable else args for _, args, _ in plan]
    prepared = [index for index, run in enumerate(runs) if run == ['scripts/prepare-assets.py']]
    cargo = [index for index, run in enumerate(runs) if run[:1] == ['cargo']]
    if not prepared:
        found.append('prepare-assets.py is not run')
    elif cargo and prepared[0] > min(cargo):
        found.append('prepare-assets.py does not run before cargo')
    if any(runs[index][1:2] == ['check'] for index in cargo):
        found.append('cargo check does not link')
    if check.LIB_TESTS not in runs:
        found.append('desktop lib tests are not linked and run')
    if check.LICENSE_TESTS not in runs:
        found.append('license tests with commercial-license are not run')
    return found


def cleanup_problems(name, body):
    folder = 'sabo-signed-windows' if name == DESKTOP else 'sabo-pr-check'
    for step in steps(body):
        if 'rmtree(' in step:
            found = [] if folder in step else [name + ' removes another directory']
            return found + ([] if 'if: always()' in step else [CLEANUP])
    return [CLEANUP]


def problems(text):
    found = []
    for trigger in ('repository_dispatch:', 'workflow_dispatch:'):
        if trigger not in text:
            found.append('the workflow cannot be started by ' + trigger.rstrip(':'))
    if 'types: [private-pr-check]' not in text:
        found.append('the private dispatcher event is not accepted')
    if re.search(r'(?m)^\s+pull_request(?:_target)?:', text):
        found.append('the workflow runs on its own pull requests')
    for leak in ('actions/upload-artifact', 'actions/download-artifact', 'actions/cache@'):
        if leak in text:
            found.append('private output may become a public artifact or cache')
    if (text.count('uses: actions/checkout@' + CHECKOUT) != len(re.findall(r'uses: actions/checkout@', text))
            or text.count('persist-credentials: false') != len(re.findall(r'uses: actions/checkout@', text))):
        found.append('checkout must not store credentials')
    if not re.search(r'(?m)^concurrency:\n  group: [^\n]*\n  cancel-in-progress: true$', text):
        found.append('a newer push must replace the older run')
    if '\njobs:\n' not in text:
        return found + ['job missing']
    jobs = text.split('\njobs:\n', 1)[1]
    names = re.findall(r'(?m)^  ([a-z0-9-]+):[ \t]*$', jobs)
    if sorted(names) != sorted(('start', 'report', *check.JOBS)):
        found.append('a job is missing')
    for name in names:
        body = job(text, name)
        if body is None:
            continue
        if not re.search(r'(?m)^    environment: private-build$', body):
            found.append(name + ' runs without the private-build environment')
        if name in check.JOBS:
            found += cleanup_problems(name, body)
            for step in steps(body):
                if 'private_pr_check.py diagnostics' in step and 'if: always()' not in step:
                    found.append('a failed check leaves no private log')
    report = job(text, 'report') or ''
    for name in check.JOBS:
        if 'RESULT_' + check.SUFFIX[name] + ': ${{ needs.' + name + '.result }}' not in report:
            found.append('the report does not read the result of ' + name)
    body = job(text, LICENSE)
    if body is None:
        return found + ['job missing']
    if not re.search(r'(?m)^    runs-on: ubuntu-24\.04[ \t]*$', body):
        found.append(LICENSE + ' does not run on ubuntu-24.04')
    if SETUP_NODE not in body or 'node-version: 24' not in body or 'package-manager-cache: false' not in body:
        found.append(LICENSE + ' does not pin Node 24 without a public cache')
    if re.search(r'(?m)^\s+continue-on-error:', body):
        found.append(LICENSE + ' may fail silently')
    if LICENSE_RUN not in body:
        found.append('the job does not run the license service tests')
    for step in steps(body):
        if 'private_pr_check.py run' in step and 'secrets.' in step:
            found.append('the step that runs private tests holds the token')
    places = [body.find(needle) for needle in (SETUP_NODE, FETCH, LICENSE_RUN)]
    if -1 in places or places != sorted(places):
        found.append(LICENSE + ' must set up Node and fetch the source before the tests run')
    body = job(text, DESKTOP)
    if body is None:
        return found + ['job missing']
    if not re.search(r'(?m)^    runs-on: windows-2022[ \t]*$', body):
        found.append('job does not run on windows-2022')
    pinned = re.search(r'(?m)^\s+toolchain:\s*(\S+)\s*$', body)
    if pinned is None or pinned.group(1) != pinned_channel():
        found.append('toolchain is not the pinned one')
    if re.search(r'(?m)^\s+continue-on-error:', body):
        found.append('the job may fail silently')
    if RUN not in body:
        found.append('the job does not run the Windows desktop tests')
    for step in steps(body):
        if 'private_pr_check.py run' in step and 'secrets.' in step:
            found.append('the step that runs private tests holds the token')
    places = [body.find(needle) for needle in (FETCH, CACHE, RUN)]
    if -1 in places or places != sorted(places) or len(set(places)) != len(places):
        found.append(SOURCE_ORDER)
    if not re.search(r'(?m)^  report:\n(?:    [^\n]*\n)*?    if: always\(\)$', text):
        found.append('a failed check must still be reported')
    needs = re.search(r'(?m)^  report:\n(?:    [^\n]*\n)*?    needs: \[([^\]\n]*)\][ \t]*$', text)
    if not needs or sorted(part.strip() for part in needs.group(1).split(',')) != sorted(('start', *check.JOBS)):
        found.append('the report must wait for every job')
    return found


class PrivatePullRequestCheckWorkflowTests(unittest.TestCase):
    def test_the_windows_job_links_and_runs_what_the_builder_runs(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        self.assertEqual(problems(text), [])
        self.assertEqual(plan_problems(check.commands(DESKTOP, {'baseRef': 'main'})), [])
        self.assertEqual(text.count('uses: actions/checkout@' + CHECKOUT), 6)

    def test_each_way_of_weaking_the_job_is_reported(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        for old, new, reason in (
                ('runs-on: windows-2022', 'runs-on: macos-latest', 'job does not run on windows-2022'),
                ('toolchain: ' + pinned_channel(), 'toolchain: stable', 'toolchain is not the pinned one'),
                (RUN, RUN.replace('windows-desktop-check', 'windows-scripts-tests'),
                 'the job does not run the Windows desktop tests'),
                (FETCH, 'echo fetched', SOURCE_ORDER),
                (CACHE, 'echo cache', SOURCE_ORDER),
                ('\n', '\n    continue-on-error: true\n', 'the job may fail silently'),
                ('        run: python scripts/' + RUN, TOKEN_LINE + '        run: python scripts/' + RUN,
                 'the step that runs private tests holds the token'),
                ('Remove private source\n        if: always()', 'Remove private source', CLEANUP),
                ('os.environ["RUNNER_TEMP"],"sabo-signed-windows"', 'os.environ["RUNNER_TEMP"],"sabo-pr-check"',
                 DESKTOP + ' removes another directory'),
                ('    environment: private-build\n    timeout-minutes: 75', '    timeout-minutes: 75',
                 DESKTOP + ' runs without the private-build environment'),
                ('\n', '\n      - uses: actions/upload-artifact@v4\n',
                 'private output may become a public artifact or cache'),
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, problems(weakened(text, DESKTOP, old, new)))
        renamed = text.replace('  ' + DESKTOP + ':\n', '  ' + DESKTOP + '-renamed:\n', 1)
        self.assertIn('job missing', problems(renamed))

    def test_each_way_of_weakening_the_license_service_job_is_reported(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        for old, new, reason in (
                ('runs-on: ubuntu-24.04', 'runs-on: ubuntu-latest', LICENSE + ' does not run on ubuntu-24.04'),
                ('node-version: 24', 'node-version: 20', LICENSE + ' does not pin Node 24 without a public cache'),
                ('package-manager-cache: false', 'package-manager-cache: true', LICENSE + ' does not pin Node 24 without a public cache'),
                ('\n', '\n    continue-on-error: true\n', LICENSE + ' may fail silently'),
                (LICENSE_RUN, LICENSE_RUN.replace(LICENSE, 'contracts-and-paths'), 'the job does not run the license service tests'),
                ('        run: python scripts/' + LICENSE_RUN, TOKEN_LINE + '        run: python scripts/' + LICENSE_RUN,
                 'the step that runs private tests holds the token'),
                (FETCH, 'echo fetched', LICENSE + ' must set up Node and fetch the source before the tests run'),
                ('    environment: private-build\n    timeout-minutes: 30', '    timeout-minutes: 30',
                 LICENSE + ' runs without the private-build environment'),
                ('Remove private source\n        if: always()', 'Remove private source', CLEANUP),
                ('Save private diagnostic log\n        if: always()\n', 'Save private diagnostic log\n',
                 'a failed check leaves no private log'),
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, problems(weakened(text, LICENSE, old, new)))
        renamed = text.replace('  ' + LICENSE + ':\n', '  ' + LICENSE + '-renamed:\n', 1)
        self.assertIn('job missing', problems(renamed))

    def test_each_way_of_weaking_the_dispatch_or_the_report_is_reported(self):
        text = WORKFLOW.read_text(encoding='utf-8')
        for old, new, reason in (
                ('types: [private-pr-check]', 'types: [other]', 'the private dispatcher event is not accepted'),
                ('cancel-in-progress: true', 'cancel-in-progress: false', 'a newer push must replace the older run'),
                ('persist-credentials: false', 'persist-credentials: true', 'checkout must not store credentials'),
                ('on:\n  repository_dispatch:\n', 'on:\n  push:\n',
                 'the workflow cannot be started by repository_dispatch'),
                ('    if: always()\n    runs-on: ubuntu-24.04\n    environment: private-build\n    timeout-minutes: 10',
                 '    runs-on: ubuntu-24.04\n    environment: private-build\n    timeout-minutes: 10',
                 'a failed check must still be reported'),
                ('Save private diagnostic log\n        if: always()\n', 'Save private diagnostic log\n',
                 'a failed check leaves no private log'),
                ('needs: [start, contracts-and-paths, windows-scripts-tests, windows-desktop-check, license-service-tests]',
                 'needs: [start]', 'the report must wait for every job'),
                (', windows-desktop-check, license-service-tests]', ', windows-desktop-check]',
                 'the report must wait for every job'),
                ('          RESULT_LICENSE: ${{ needs.license-service-tests.result }}\n', '',
                 'the report does not read the result of license-service-tests'),
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, problems(text.replace(old, new, 1)))
        for name, old, new, reason in (
                ('contracts-and-paths', '    environment: private-build\n', '',
                 'contracts-and-paths runs without the private-build environment'),
                ('windows-scripts-tests', 'Remove private source\n        if: always()', 'Remove private source', CLEANUP),
                ('contracts-and-paths', 'os.environ["RUNNER_TEMP"],"sabo-pr-check"', 'os.environ["RUNNER_TEMP"],"elsewhere"',
                 'contracts-and-paths removes another directory'),
                ('report', '    environment: private-build\n', '',
                 'report runs without the private-build environment'),
        ):
            with self.subTest(job=name, reason=reason):
                self.assertIn(reason, problems(weakened(text, name, old, new)))
        self.assertEqual(problems(text), [])

    def test_each_way_of_weakening_the_commands_is_reported(self):
        source = 'apps/desktop/src-tauri/Cargo.toml'
        assets, lib, license_tests = [sys.executable, 'scripts/prepare-assets.py'], check.LIB_TESTS, check.LICENSE_TESTS
        for plan, reason in (
                ([('desktop-tests', lib, 1), ('license-tests', license_tests, 1)], 'prepare-assets.py is not run'),
                ([('desktop-tests', lib, 1), ('assets', assets, 1), ('license-tests', license_tests, 1)],
                 'prepare-assets.py does not run before cargo'),
                ([('assets', assets, 1), ('desktop-tests', ['cargo', 'check', '--locked', '--lib', '--manifest-path', source], 1),
                  ('license-tests', license_tests, 1)], 'cargo check does not link'),
                ([('assets', assets, 1), ('desktop-tests', ['echo', 'skipped'], 1), ('license-tests', license_tests, 1)],
                 'desktop lib tests are not linked and run'),
                ([('assets', assets, 1), ('desktop-tests', ['cargo', 'test', '--lib', '--manifest-path', source], 1),
                  ('license-tests', license_tests, 1)], 'desktop lib tests are not linked and run'),
                ([('assets', assets, 1), ('desktop-tests', lib, 1)],
                 'license tests with commercial-license are not run'),
                ([('assets', assets, 1), ('desktop-tests', lib, 1),
                  ('license-tests', ['cargo', 'test', '--locked', '--lib', '--manifest-path', source], 1)],
                 'license tests with commercial-license are not run'),
                ([], 'prepare-assets.py is not run'),
        ):
            with self.subTest(reason=reason):
                self.assertIn(reason, plan_problems(plan))


if __name__ == '__main__':
    unittest.main()
