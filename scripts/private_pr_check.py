#!/usr/bin/env python3
"""Pull request checks for the PRIVATE source repository.

The private repository does not run its own checks. Every pull request event is
dispatched here and the three jobs of its former quality gate run against the
private pull request merged with its base, on an ephemeral runner.

Nothing private is published: the token reaches git through the environment
only and is never written to disk, the private source is removed when the job
ends, and detailed output goes only to a private draft release.
"""
import argparse
import base64
import datetime
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time

import builder
import build_runtime
import signed_release as signed

JOBS = ('contracts-and-paths', 'windows-scripts-tests', 'windows-desktop-check', 'license-service-tests')
SUFFIX = {'contracts-and-paths': 'CONTRACTS', 'windows-scripts-tests': 'SCRIPTS',
          'windows-desktop-check': 'DESKTOP', 'license-service-tests': 'LICENSE'}
PLATFORM = {'contracts-and-paths': 'linux', 'windows-scripts-tests': 'windows',
            'windows-desktop-check': 'windows', 'license-service-tests': 'linux'}
CONTEXT = 'sabo-lab-build/pr-check'
COMMENT_MARKER = '<!-- sabo-lab-build/pr-check -->'
DIAGNOSTIC_NAME = 'Pull request check '
# Present in a git checkout, absent from the builder snapshot, and read by the
# dependency cache key: removed so a check can reuse the release dependency cache.
UNSHIPPED = ('spikes',)
TAG = re.compile(r'pr-check-ci-[0-9a-f]{12}')
DIAGNOSTIC_DAYS = 3
DIAGNOSTIC_PRUNE_LIMIT = 30
GATE_SCRIPT_TESTS = ('scripts/tests/test_test_contracts.py',
                     'scripts/tests/test_test_contract_paths.py',
                     'scripts/tests/test_test_contracts_append_only_113.py',
                     'scripts/tests/test_check_shipped_paths_113.py',
                     'scripts/tests/test_test_contracts_reviewed_changes_114.py')
DESKTOP = 'apps/desktop/src-tauri/Cargo.toml'
LIB_TESTS = ['cargo', 'test', '--locked', '--lib', '--manifest-path', DESKTOP]
LICENSE_TESTS = ['cargo', 'test', '--locked', '--lib', '--features', 'commercial-license',
                 '--manifest-path', DESKTOP, 'license::tests']
# The released app is a non-test `--release --features commercial-license` build of a crate with
# `#![deny(warnings)]`: an item used only from cfg(test) is dead code there and fails Verify, while
# every test stage above compiles cfg(test) and cannot see it (seen in the 1.1.12 release verification).
# Same profile, target and features as the release build (signed_release), so it reuses the release
# dependency cache and links like the release; only the bundling step is left out.
RELEASE_BUILD = ['cargo', 'build', '--locked', '--release', '--target', signed.TARGETS['windows'][0],
                 '--features', 'commercial-license', '--manifest-path', DESKTOP]
# The license Worker (Miniflare `node --test`) and its admin CLIs (Python unittest). The builder
# never packages services/license, so no release stage ran these before the pull request check did.
LICENSE_SERVICE = 'services/license'
LICENSE_NPM_INSTALL = ['npm', 'ci', '--prefix', LICENSE_SERVICE, '--no-audit', '--no-fund', '--ignore-scripts']
LICENSE_WORKER_TESTS = ['npm', '--prefix', LICENSE_SERVICE, 'test']
PRIVATE_URL = 'https://github.com/' + builder.REPOSITORY + '.git'
HEAD = re.compile(r'[0-9a-f]{40}')
REF = re.compile(r'main|release/[0-9A-Za-z._/-]+')
# Only to satisfy `git merge --no-commit`; the check never makes a commit.
MERGE_IDENTITY = ('sabo-pr-check', 'sabo-pr-check@localhost')
REVIEWED_CHANGE = re.compile(r'(?m)^Reviewed-Test-Change: *(docs/TEST-CONTRACT-CHANGES\.md#[^ \t\r\n]+)')
STAGE = re.compile(r'[a-z0-9-]{1,40}')


def payload(env=None):
    env = os.environ if env is None else env
    return {'pr_number': (env.get('PR_NUMBER') or '').strip(),
            'head_sha': (env.get('HEAD_SHA') or '').strip().lower(),
            'base_ref': (env.get('BASE_REF') or '').strip()}


def validate(value):
    if not re.fullmatch(r'[1-9][0-9]{0,8}', value['pr_number']):
        raise builder.SafeError('PR_NUMBER_INVALID')
    if value['head_sha'] and not HEAD.fullmatch(value['head_sha']):
        raise builder.SafeError('PR_HEAD_INVALID')
    if value['base_ref'] and not REF.fullmatch(value['base_ref']):
        raise builder.SafeError('PR_BASE_INVALID')


def reviewed_change(body):
    """First `Reviewed-Test-Change: docs/TEST-CONTRACT-CHANGES.md#...` line, as the private gate read it."""
    match = REVIEWED_CHANGE.search(body or '')
    return match.group(1) if match else ''


def resolve(value):
    """(request, state): the pull request as it is now, or why nothing is checked."""
    validate(value)
    builder.ensure_private()
    pull = builder.api('/repos/' + builder.REPOSITORY + '/pulls/' + value['pr_number'])
    head = str((pull.get('head') or {}).get('sha') or '').lower()
    base = pull.get('base') or {}
    base_ref = str(base.get('ref') or '')
    if (pull.get('state') != 'open' or pull.get('merged') or not HEAD.fullmatch(head)
            or not REF.fullmatch(base_ref)):
        return None, 'closed'
    request = {'prNumber': int(value['pr_number']), 'headSha': head, 'baseRef': base_ref,
               'baseSha': str(base.get('sha') or '').lower(),
               'reviewedChange': reviewed_change(pull.get('body'))}
    if value['head_sha'] and value['head_sha'] != head:
        return request, 'superseded'
    if value['base_ref'] and value['base_ref'] != base_ref:
        raise builder.SafeError('PR_BASE_CHANGED')
    return request, 'ready'


def run_url():
    return 'https://github.com/' + signed.PUBLIC + '/actions/runs/' + str(os.environ.get('GITHUB_RUN_ID') or '')


def post_status(head, state, description):
    builder.api('/repos/' + builder.REPOSITORY + '/commits/' + head + '/statuses', method='POST',
                data={'context': CONTEXT, 'state': state, 'description': description,
                      'target_url': run_url()})
    return 'commit status'


def upsert_comment(pr_number, state, description):
    """One rolling comment per pull request, for a token that may comment but not post statuses."""
    body = (COMMENT_MARKER + '\n**' + CONTEXT + '**: **' + state + '** — ' + description
            + '\n\n' + run_url())
    path = '/repos/' + builder.REPOSITORY + '/issues/' + str(pr_number) + '/comments'
    for page in range(1, 6):
        rows = builder.api(path + '?per_page=100&page=' + str(page))
        found = next((row for row in rows if str(row.get('body') or '').startswith(COMMENT_MARKER)), None)
        if found:
            builder.api('/repos/' + builder.REPOSITORY + '/issues/comments/' + str(found['id']),
                        method='PATCH', data={'body': body})
            return 'pull request comment'
        if len(rows) < 100:
            break
    builder.api(path, method='POST', data={'body': body})
    return 'pull request comment'


def report_result(results):
    """(state, description) for {job: (result, failed stage)}; None when a newer run replaced this one.
    Only short lowercase tokens reach the description: it is public and quoted on the pull request."""
    stages = {}
    for job in JOBS:
        result, stage = results.get(job, ('missing', ''))
        result, stage = str(result or '').strip(), str(stage or '').strip()
        stages[job] = (result if STAGE.fullmatch(result) else 'unknown',
                       stage if STAGE.fullmatch(stage) else '')
    if any(stage == 'superseded' for _, stage in stages.values()):
        return None
    failed = [(job, stages[job]) for job in JOBS if stages[job][0] != 'success']
    if not failed:
        return 'success', ('All 4 jobs passed: contracts, Windows scripts tests, Windows desktop tests, '
                           'license service tests.')
    return 'failure', 'Failed: ' + '; '.join(
        job + ' (' + (stage or result) + ')' for job, (result, stage) in failed)


def commands(job, request):
    """(label, argv, timeout) of one job, in order; every command runs from the private source root."""
    python = sys.executable
    if job == 'contracts-and-paths':
        append_only = [python, 'scripts/check-test-contracts.py', '--verify-append-only',
                       'origin/' + request['baseRef']]
        if request.get('reviewedChange'):
            append_only += ['--reviewed-change', request['reviewedChange']]
        return [
            ('test-contracts', [python, 'scripts/check-test-contracts.py'], 600),
            ('baseline-append-only', append_only, 600),
            ('shipped-paths', [python, 'scripts/check-shipped-paths.py'], 300),
            ('gate-script-tests', [python, '-m', 'unittest', *GATE_SCRIPT_TESTS], 900)]
    if job == 'windows-scripts-tests':
        return [
            ('test-contracts', [python, 'scripts/check-test-contracts.py'], 600),
            ('shipped-paths', [python, 'scripts/check-shipped-paths.py'], 300),
            ('scripts-tests', [python, '-B', '-m', 'unittest', 'discover', '-s', 'scripts/tests',
                               '-p', 'test_*.py'], 1800)]
    if job == 'windows-desktop-check':
        return [
            ('assets', [python, 'scripts/prepare-assets.py'], 1200),
            ('desktop-tests', LIB_TESTS, 4500),
            ('license-tests', LICENSE_TESTS, 4500),
            ('release-build', RELEASE_BUILD, 3600)]
    if job == 'license-service-tests':
        return [
            ('license-npm-install', LICENSE_NPM_INSTALL, 900),
            ('license-worker-tests', LICENSE_WORKER_TESTS, 1800),
            ('license-cli-tests', [python, '-B', '-m', 'unittest', 'discover', '-s', LICENSE_SERVICE + '/tests',
                                   '-p', '*_test.py'], 900)]
    raise builder.SafeError('PR_JOB_UNKNOWN')


def diagnostic_tag(request):
    head = str(request.get('headSha') or '')
    if not HEAD.fullmatch(head):
        raise builder.SafeError('PR_REQUEST_INVALID')
    return 'pr-check-ci-' + head[:12]


def git_environment(root):
    """The token is an HTTP header of this process tree only; nothing is stored on disk."""
    env = build_runtime.environment(root, 'linux')
    for key in [k for k in env if k.upper().startswith('GIT_')]:
        del env[key]
    identity = base64.b64encode(('x-access-token:' + builder.token()).encode()).decode()
    # `git merge --no-commit` reads an identity although it makes no commit, and a
    # runner account without a full name (GitHub ubuntu) refuses the merge.
    env.update({'GIT_CONFIG_COUNT': '3', 'GIT_CONFIG_KEY_0': 'http.extraheader',
                'GIT_CONFIG_VALUE_0': 'AUTHORIZATION: basic ' + identity,
                'GIT_CONFIG_KEY_1': 'user.name', 'GIT_CONFIG_VALUE_1': MERGE_IDENTITY[0],
                'GIT_CONFIG_KEY_2': 'user.email', 'GIT_CONFIG_VALUE_2': MERGE_IDENTITY[1],
                'GIT_TERMINAL_PROMPT': '0'})
    return env


def git_arguments(*args):
    # Same bytes as the builder tarball on every runner; no credential helper is consulted.
    return ['git', '-c', 'core.autocrlf=false', '-c', 'credential.helper=', *args]


def merge_pull_request(source, url, head, base_ref, env, log, trim=False):
    """Clone the private repository and merge the base branch into the head, like the test merge."""
    source.mkdir(parents=True)

    def git(*args, failure):
        code = subprocess.run(git_arguments(*args), cwd=source, env=env, stdout=log,
                              stderr=subprocess.STDOUT, timeout=900).returncode
        if code:
            raise builder.SafeError(failure)

    git('init', '--quiet', failure='PR_GIT_FAILED')
    git('remote', 'add', 'origin', url, failure='PR_GIT_FAILED')
    git('fetch', '--quiet', '--no-tags', '--prune', 'origin', '+refs/heads/*:refs/remotes/origin/*',
        failure='PR_FETCH_FAILED')
    git('checkout', '--quiet', '--detach', head, failure='PR_HEAD_UNAVAILABLE')
    if subprocess.run(git_arguments('merge', '--no-commit', '--no-ff', 'origin/' + base_ref), cwd=source,
                      env=env, stdout=log, stderr=subprocess.STDOUT, timeout=900).returncode:
        unmerged = subprocess.run(git_arguments('diff', '--name-only', '--diff-filter=U'), cwd=source,
                                  env=env, capture_output=True, text=True, timeout=60)
        return 'conflict' if unmerged.stdout.strip() else 'merge-failed'
    if trim:
        for name in UNSHIPPED:
            shutil.rmtree(source / name, ignore_errors=True)
    return 'ready'


def request_from_env():
    value = payload()
    validate(value)
    if not HEAD.fullmatch(value['head_sha']) or not REF.fullmatch(value['base_ref']):
        raise builder.SafeError('PR_REQUEST_INVALID')
    return {'prNumber': int(value['pr_number']), 'headSha': value['head_sha'], 'baseRef': value['base_ref'],
            'baseSha': (os.environ.get('BASE_SHA') or '').strip().lower(),
            'reviewedChange': (os.environ.get('REVIEWED_CHANGE') or '').strip()}


def start(root):
    request, state = resolve(payload())
    if request is not None:
        builder.save_json(root / 'request.json', request)
        for name, field in (('head_sha', 'headSha'), ('base_ref', 'baseRef'),
                            ('base_sha', 'baseSha'), ('reviewed_change', 'reviewedChange')):
            builder.output_flag(name, str(request[field]))
        if state == 'ready':
            try:
                post_status(request['headSha'], 'pending', 'Pull request check queued.')
            except builder.SafeError:
                print('The token cannot post commit statuses; the result goes to a comment or the run URL only.')
    builder.output_flag('state', state)
    print('Pull request %s: %s.' % (payload()['pr_number'], state))
    return 0


def fetch(root, job):
    request = request_from_env()
    out = root / 'private-output'
    out.mkdir(parents=True, exist_ok=True)
    builder.save_json(root / 'request.json', request)
    status = {**request, 'job': job, 'status': 'failed', 'outcome': None, 'tag': diagnostic_tag(request)}
    builder.save_json(out / 'build-info.json', status)
    with (out / 'build-detail.txt').open('wb') as log:
        try:
            outcome = merge_pull_request(root / 'source', PRIVATE_URL, request['headSha'],
                                         request['baseRef'], git_environment(root), log,
                                         trim=job == 'windows-desktop-check')
        except builder.SafeError as error:
            outcome = str(error)
    status['outcome'] = outcome
    builder.save_json(out / 'build-info.json', status)
    builder.output_flag('outcome', outcome)
    print('Private source for pull request #%s: %s.' % (request['prNumber'], outcome))
    return 0 if outcome == 'ready' else 1


def run(root, job, request):
    if job not in JOBS:
        raise builder.SafeError('PR_JOB_UNKNOWN')
    env = build_runtime.environment(root, PLATFORM[job], request['headSha'])
    out = root / 'private-output'
    out.mkdir(parents=True, exist_ok=True)
    status = {**request, 'job': job, 'status': 'failed', 'stages': [], 'tag': diagnostic_tag(request)}
    failed = None
    with (out / 'build-detail.txt').open('ab') as log:
        for label, args, limit in commands(job, request):
            print('Private stage %s is running.' % label, flush=True)
            log.write(('\nSTAGE %s: %s\n' % (label, ' '.join(args))).encode())
            log.flush()
            stage = build_runtime.run_stage(args, root / 'source', env, log, limit, label)
            status['stages'].append(stage)
            print('Private stage %s: %s.' % (label, 'pass' if stage['success'] else 'fail'), flush=True)
            if not stage['success']:
                failed = label
                break
    if failed is None:
        status['status'] = 'success'
    status['failedStage'] = failed
    builder.save_json(out / 'build-info.json', status)
    builder.output_flag('failed', failed or '')
    return 0 if failed is None else 1


def diagnostic_release(request):
    tag = diagnostic_tag(request)
    release = builder.release_for(tag)
    for attempt in range(3):
        if release is not None:
            break
        try:
            return builder.api('/repos/' + builder.REPOSITORY + '/releases', method='POST', data={
                'tag_name': tag, 'target_commitish': request['headSha'],
                'name': DIAGNOSTIC_NAME + request['headSha'][:12],
                'body': 'Private detailed output of the pull request checks for commit '
                        + request['headSha'] + '.',
                'draft': True, 'prerelease': True})
        except builder.SafeError as error:
            # Another job of the same run created the draft first.
            if 'HTTP 422' not in str(error):
                raise
            time.sleep(2 * (attempt + 1))
            release = builder.release_for(tag)
    if (release is None or not release.get('draft')
            or not str(release.get('name') or '').startswith(DIAGNOSTIC_NAME)):
        raise builder.SafeError('PR_DIAGNOSTIC_RELEASE_POLICY')
    return release


def upload_diagnostics(root, job):
    out = root / 'private-output'
    request = json.loads((root / 'request.json').read_text(encoding='utf-8'))
    info, detail = out / 'build-info.json', out / 'build-detail.txt'
    if not info.is_file():
        builder.save_json(info, {**request, 'job': job, 'status': 'failed', 'stages': [],
                                 'tag': diagnostic_tag(request)})
    if not detail.is_file():
        detail.write_bytes(b'')
    builder.ensure_private()
    release = diagnostic_release(request)
    old = {str(asset.get('name')): asset for asset in release.get('assets', [])}
    with tempfile.TemporaryDirectory(prefix='sabo-pr-diagnostic-', dir=root) as work:
        for path, name in ((detail, 'pr-check-%s-detail.txt' % job),
                           (info, 'pr-check-%s-info.json' % job)):
            if name in old:
                builder.api('/repos/' + builder.REPOSITORY + '/releases/assets/'
                            + str(old[name]['id']), method='DELETE')
            staged = pathlib.Path(work) / name
            shutil.copyfile(path, staged)
            builder.upload_asset(release['id'], staged)
    print('Private check log uploaded to the PRIVATE source repository.')


def prunable(release, cutoff):
    """Only this workflow's own old drafts: never a published release or another pipeline's draft."""
    created = str(release.get('created_at') or '')
    return bool(release.get('draft') and created and created < cutoff
                and TAG.fullmatch(str(release.get('tag_name') or ''))
                and str(release.get('name') or '').startswith(DIAGNOSTIC_NAME))


def prune(now=None):
    """Keep pull request diagnostics from crowding the release lookups of every other pipeline."""
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    cutoff = (moment - datetime.timedelta(days=DIAGNOSTIC_DAYS)).strftime('%Y-%m-%dT%H:%M:%SZ')
    removed = 0
    for page in range(1, 11):
        rows = builder.api('/repos/' + builder.REPOSITORY + '/releases?per_page=100&page=' + str(page))
        for release in rows:
            if removed >= DIAGNOSTIC_PRUNE_LIMIT:
                return removed
            if prunable(release, cutoff):
                builder.api('/repos/' + builder.REPOSITORY + '/releases/' + str(release['id']), method='DELETE')
                removed += 1
        if len(rows) < 100:
            break
    return removed


def report(env=None):
    env = os.environ if env is None else env
    head = (env.get('HEAD_SHA') or '').strip().lower()
    if (env.get('START_STATE') or '').strip() != 'ready' or not HEAD.fullmatch(head):
        print('The pull request was not resolved; nothing to report.')
        return 0
    results = {job: (env.get('RESULT_' + SUFFIX[job]) or 'missing', env.get('STAGE_' + SUFFIX[job]) or '')
               for job in JOBS}
    outcome = report_result(results)
    if outcome is None:
        print('A newer run replaced this one; nothing to report.')
        return 0
    state, description = outcome
    try:
        posted = post_status(head, state, description)
    except builder.SafeError:
        try:
            posted = upsert_comment(int(env.get('PR_NUMBER') or '0'), state, description)
        except builder.SafeError:
            posted = 'run URL only'
    try:
        prune()
    except builder.SafeError:
        print('Old pull request diagnostics were not pruned.')
    print('Pull request check %s; reported as %s: %s' % (state, posted, description))
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['start', 'fetch', 'run', 'diagnostics', 'report'])
    parser.add_argument('--root', type=pathlib.Path)
    parser.add_argument('--job', choices=JOBS)
    args = parser.parse_args()
    try:
        if args.action == 'start':
            return start(args.root.resolve())
        if args.action == 'report':
            return report()
        root = args.root.resolve()
        # A rejected request creates nothing, not even its own directory.
        if args.action == 'fetch':
            return fetch(root, args.job)
        root.mkdir(parents=True, exist_ok=True)
        if args.action == 'run':
            return run(root, args.job, json.loads((root / 'request.json').read_text(encoding='utf-8')))
        upload_diagnostics(root, args.job)
    except builder.SafeError as error:
        print(str(error), file=sys.stderr)
        return 1
    except Exception:
        # Public output must never include private paths, source, HTTP bodies or tokens.
        print('Pull request check failed; raw private diagnostic suppressed.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
