#!/usr/bin/env python3
"""Game profiles of the PRIVATE source repository (its docs/GAME-UPDATE-RESILIENCE-1113.md §4.2, §5.5).

The private repository keeps a single workflow, so both pipelines run here:

  retarget   cron (no inputs): find the newest official build with the private `apk_range.py discover`,
             stop before any checkout when it was already handled; or by hand (mode/version/URLs).
             Then read the official APKs, run the private retarget scripts against private main,
             cache the measured inputs in a private draft release, open a data-only pull request
             into private main and an alert issue. No GitHub token of anyone else is involved.
  detect     cron: the newest private main commit under agent/profiles/ that has no publish record.
  publish    (environment game-profile-signing) re-check that commit came from a merged pull request
             whose sabo-lab-build/pr-check is green and that only touched profile data, verify every
             profile independently, sign, and send them to the license worker.

Nothing private reaches this public repository: stdout carries a one-line state; every command's
output, the audit and the report go to a private draft release of the source repository. No
Actions artifact is uploaded. The token reaches git and the API through this process only.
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
import urllib.error
import urllib.parse
import urllib.request

import build_runtime
import builder
import private_pr_check as check
import signed_release as signed

PROFILES = 'apps/desktop/src-tauri/agent/profiles'
RENAMES = 'apps/desktop/src-tauri/agent/renames'
ABIS = {'arm64-v8a': ('LITE', 'arm64'), 'x86_64': ('LD9', 'x64')}
CODE = re.compile(r'[1-9][0-9]{4,5}')
NAME = re.compile(r'[0-9]{1,3}(\.[0-9]{1,4}){1,3}')
APK_URL = re.compile(r'https://((www|cdn|cdnv2)\.)?kiemhieptinh1\.vn/[A-Za-z0-9/_.-]{1,200}\.apk')
HEAD = re.compile(r'[0-9a-f]{40}')
DIAGNOSTIC_NAME = 'Game profile '
PUBLISHED = 'game-profiles-publish-'
IDENTITY = ('sabo-game-profile', 'sabo-game-profile@users.noreply.github.com')
ASSET_HOSTS = ('.githubusercontent.com',)
SIGNING = ('GAME_PROFILE_SIGNING_KEY', 'GAME_PROFILE_SIGNING_KID')
MAX_ATTEMPTS = 4
RETRY_AFTER = datetime.timedelta(hours=6)
WORKFLOW = 'game-profile-retarget.yml'
AGENT = 'apps/desktop/src-tauri/agent'


def inputs(env=None):
    """Watcher/hand inputs, validated before anything uses them."""
    env = os.environ if env is None else env
    value = {key: (env.get(key) or '').strip() for key in ('MODE', 'CODE', 'NAME', 'LITE', 'LD9')}
    if value['MODE'] not in ('retarget', 'seed') or not CODE.fullmatch(value['CODE']) or not NAME.fullmatch(value['NAME']):
        raise builder.SafeError('GAME_RETARGET_INPUT_INVALID')
    for key in ('LITE', 'LD9'):
        if value[key] and not APK_URL.fullmatch(value[key]):
            raise builder.SafeError('GAME_RETARGET_URL_FORBIDDEN')
    if not value['LITE'] and not value['LD9']:
        raise builder.SafeError('GAME_RETARGET_NO_APK')
    return value


class Work:
    """A private workspace: source checkout, scratch files and the private detail log."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.source, self.scratch = self.root / 'source', self.root / 'scratch'
        self.out = self.root / 'private-output'
        for path in (self.scratch, self.out):
            path.mkdir(parents=True, exist_ok=True)
        self.detail = (self.out / 'detail.txt').open('ab')
        # git gets the token header; the private scripts get neither the token nor the signing key
        # (only the signing step does, explicitly).
        self.git_env = {k: v for k, v in check.git_environment(self.root).items() if k not in SIGNING}
        self.env = {k: v for k, v in self.git_env.items() if not k.startswith('GIT_CONFIG')}

    def note(self, text):
        self.detail.write((text.rstrip() + '\n').encode())
        self.detail.flush()

    def run(self, args, failure, cwd=None, stdin=None, timeout=3600, capture=False, env=None):
        """A command whose output only ever goes to the private log (or back to the caller)."""
        self.note('\n$ ' + ' '.join(args[:3]) + ' …')
        result = subprocess.run(args, cwd=cwd or self.source, env=env or self.env, input=stdin, timeout=timeout,
                                stdout=subprocess.PIPE if capture else self.detail, stderr=self.detail)
        if result.returncode:
            raise builder.SafeError(failure)
        return result.stdout if capture else b''

    def git(self, *args, failure='GAME_PROFILE_GIT_FAILED'):
        return self.run(check.git_arguments(*args), failure, timeout=900, env=self.git_env)

    def checkout(self, sha):
        self.source.mkdir(parents=True)
        self.git('init', '--quiet')
        self.git('remote', 'add', 'origin', check.PRIVATE_URL)
        self.git('fetch', '--quiet', '--no-tags', '--depth', '1', 'origin', sha)
        self.git('checkout', '--quiet', '--detach', sha)

    def python(self, *args, failure, stdin=None, capture=False, env=None):
        return self.run([sys.executable, '-I', *args], failure, stdin=stdin, capture=capture, env=env)


# ---- private releases (drafts) --------------------------------------------------------------------
def draft(tag, title, body, target):
    release = builder.release_for(tag)
    if release is None:
        release = builder.api('/repos/' + builder.REPOSITORY + '/releases', method='POST', data={
            'tag_name': tag, 'target_commitish': target, 'name': DIAGNOSTIC_NAME + title, 'body': body,
            'draft': True, 'prerelease': True})
    if not release.get('draft') or not str(release.get('name') or '').startswith(DIAGNOSTIC_NAME):
        raise builder.SafeError('GAME_PROFILE_RELEASE_POLICY')
    return release


def upload(release, files):
    old = {str(asset.get('name')): asset for asset in release.get('assets', [])}
    for path in files:
        if path.name in old:
            builder.api('/repos/' + builder.REPOSITORY + '/releases/assets/' + str(old[path.name]['id']), method='DELETE')
        builder.upload_asset(release['id'], path)


def asset_location_ok(location):
    """The signed asset URL GitHub redirects to: https on its asset host, nothing else."""
    try:
        url = urllib.parse.urlsplit(location)
        port = url.port
    except ValueError:
        return False
    return (url.scheme == 'https' and (url.hostname or '').endswith(ASSET_HOSTS) and not url.username
            and not url.password and port is None)


def download(release, name, target):
    """A private release asset, following the signed redirect WITHOUT the Authorization header."""
    asset = next((a for a in release.get('assets', []) if a.get('name') == name), None)
    if asset is None:
        raise builder.SafeError('GAME_RETARGET_FROM_INPUTS_MISSING')
    request = urllib.request.Request(builder.API + '/repos/' + builder.REPOSITORY + '/releases/assets/' + str(asset['id']),
                                     headers={'Authorization': 'Bearer ' + builder.token(), 'Accept': 'application/octet-stream',
                                              'User-Agent': 'sabo-game-profile', 'X-GitHub-Api-Version': '2026-03-10'})
    try:
        urllib.request.build_opener(builder.NoRedirect()).open(request, timeout=60)
        raise builder.SafeError('GAME_RETARGET_ASSET_REDIRECT')
    except urllib.error.HTTPError as error:
        if error.code not in (302, 307):
            raise builder.SafeError('GAME_RETARGET_ASSET_HTTP_%s' % error.code) from None
        location = error.headers.get('Location', '')
    if not asset_location_ok(location):
        raise builder.SafeError('GAME_RETARGET_ASSET_REDIRECT')
    target.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.build_opener(builder.NoRedirect()).open(
            urllib.request.Request(location, headers={'User-Agent': 'sabo-game-profile'}), timeout=300) as response, \
            target.open('xb') as output:
        while chunk := response.read(1 << 20):
            output.write(chunk)


def save_diagnostics(work, tag, title, target, info):
    builder.save_json(work.out / 'info.json', info)
    work.detail.flush()
    release = draft(tag, title, 'Private detailed output of the game profile pipeline.', target)
    upload(release, [work.out / 'detail.txt', work.out / 'info.json'])


# ---- retarget -------------------------------------------------------------------------------------
def branch_exists(name):
    try:
        builder.api('/repos/' + builder.REPOSITORY + '/branches/' + urllib.parse.quote(name, safe=''))
        return True
    except builder.SafeError as error:
        if 'HTTP 404' in str(error):
            return False
        raise


def extract(work, value):
    """Official APKs → <scratch>/<abi>/{to/, inputs.json}; returns the ABIs read."""
    read = []
    for abi, (key, _short) in ABIS.items():
        if not value[key]:
            continue
        folder = work.scratch / abi
        (folder / 'to').mkdir(parents=True, exist_ok=True)
        record = json.loads(work.python('scripts/apk_range.py', 'extract', value[key], '--abi', abi, '--out',
                                        str(folder / 'to'), '--apk-sha256', failure='GAME_RETARGET_APK_FAILED', capture=True))
        if (record.get('versionCode'), record.get('versionName')) != (int(value['CODE']), value['NAME']):
            raise builder.SafeError('GAME_RETARGET_APK_VERSION_MISMATCH')
        builder.save_json(folder / 'inputs.json', record)
        read.append(abi)
    return read


def cache_inputs(work, value, abis, target):
    release = draft('game-inputs-' + value['CODE'], 'inputs ' + value['CODE'], 'Measured native + metadata of this build '
                    '(input of the next retarget).', target)
    files = []
    for abi in abis:
        folder, stage = work.scratch / abi, work.scratch / 'assets'
        stage.mkdir(exist_ok=True)
        for source, name in ((folder / 'to/lib' / abi / 'libil2cpp.so', abi + '-libil2cpp.so'),
                             (folder / 'to/assets/bin/Data/Managed/Metadata/global-metadata.dat', abi + '-global-metadata.dat'),
                             (folder / 'inputs.json', abi + '-inputs.json')):
            shutil.copyfile(source, stage / name)
            files.append(stage / name)
    upload(release, files)


def seed_matches(work, value, abis):
    for abi in abis:
        table = json.loads((work.source / 'apps/desktop/src-tauri/agent' / ('%s-%s.json' % (ABIS[abi][1], value['NAME']))).read_text())
        record = json.loads((work.scratch / abi / 'inputs.json').read_text())
        if (table.get('gameBuild'), table.get('nativeSha256'), table.get('metadataSha256')) != (
                int(value['CODE']), record['nativeSha256'], record['metadataSha256']):
            raise builder.SafeError('GAME_SEED_HASH_MISMATCH')


def retarget_abis(work, value, plan, abis):
    for abi in abis:
        if abi not in plan['abis']:
            (work.scratch / abi / 'inputs.json').unlink()
            continue
        source = plan['abis'][abi]
        release = builder.release_for('game-inputs-%s' % source['fromCode'])
        if release is None:
            raise builder.SafeError('GAME_RETARGET_FROM_INPUTS_MISSING')
        root = work.scratch / abi / 'from'
        download(release, abi + '-libil2cpp.so', root / 'lib' / abi / 'libil2cpp.so')
        download(release, abi + '-global-metadata.dat', root / 'assets/bin/Data/Managed/Metadata/global-metadata.dat')
        download(release, abi + '-inputs.json', work.scratch / abi / 'from-inputs.json')
        old = json.loads((work.scratch / abi / 'from-inputs.json').read_text())
        new = json.loads((work.scratch / abi / 'inputs.json').read_text())
        folder = work.scratch / abi
        work.python('scripts/retarget.py', '--abi', abi, '--from-table', source['fromTable'], '--from-root', str(root),
                    '--to-root', str(folder / 'to'), '--to-version', value['NAME'], '--to-build', value['CODE'],
                    '--from-unity', old['unityVersion'], '--to-unity', new['unityVersion'],
                    '--table-out', str(folder / 'table.json'), '--profile-out', str(folder / 'profile.json'),
                    '--report-out', str(folder / 'report.json'), failure='GAME_RETARGET_FAILED')
    result = work.python('scripts/game_profile_retarget_job.py', 'assemble', '--version-code', value['CODE'],
                         '--version-name', value['NAME'], '--work', str(work.scratch), failure='GAME_RETARGET_ASSEMBLE_FAILED',
                         capture=True)
    return json.loads(result)['status']


def open_pull_request(work, value, status):
    branch = 'bot/game-profile-' + value['CODE']
    work.git('switch', '--quiet', '-c', branch)
    work.git('add', '--', PROFILES, RENAMES)
    staged = work.run(check.git_arguments('diff', '--cached', '--name-only'), 'GAME_PROFILE_GIT_FAILED', capture=True,
                      env=work.git_env)
    work.python('scripts/check-game-profile-pr.py', failure='GAME_PROFILE_PR_PATH_FORBIDDEN', stdin=staged)
    dirty = work.run(check.git_arguments('status', '--porcelain', '--untracked-files=no'), 'GAME_PROFILE_GIT_FAILED',
                     capture=True, env=work.git_env)
    if any(not line.startswith(b'A ') for line in dirty.splitlines()):
        raise builder.SafeError('GAME_PROFILE_PR_PATH_FORBIDDEN')
    work.git('-c', 'user.name=' + IDENTITY[0], '-c', 'user.email=' + IDENTITY[1], 'commit', '--quiet', '-m',
             'game profile %s (%s): %s' % (value['NAME'], value['CODE'], status))
    work.git('push', '--quiet', 'origin', 'HEAD:refs/heads/' + branch)
    report = (work.source / PROFILES / value['NAME'] / 'REPORT.md').read_text(encoding='utf-8')
    ready = status == 'ready'
    title = ('' if ready else '[CẦN SỬA CODE] ') + 'Game profile %s (%s)' % (value['NAME'], value['CODE'])
    pull = builder.api('/repos/' + builder.REPOSITORY + '/pulls', method='POST', data={
        'title': title, 'head': branch, 'base': 'main', 'body': report, 'draft': not ready})
    labels = ['game-profile'] + ([] if ready else ['needs-code'])
    for label in labels:
        try:
            builder.api('/repos/' + builder.REPOSITORY + '/labels', method='POST', data={'name': label})
        except builder.SafeError as error:
            if 'HTTP 422' not in str(error):
                raise
    builder.api('/repos/' + builder.REPOSITORY + '/issues/%s/labels' % pull['number'], method='POST', data={'labels': labels})
    return pull


def upsert_issue(value, status, pull_url):
    title = 'Game %s (%s)' % (value['NAME'], value['CODE'])
    body = 'Trạng thái: **%s**\nPR: %s\nRun: %s\n' % (status, pull_url, check.run_url())
    rows = builder.api('/repos/' + builder.REPOSITORY + '/issues?state=open&labels=game-profile&per_page=100')
    found = next((row for row in rows if row.get('title') == title and 'pull_request' not in row), None)
    if found:
        builder.api('/repos/' + builder.REPOSITORY + '/issues/%s/comments' % found['number'], method='POST', data={'body': body})
    else:
        builder.api('/repos/' + builder.REPOSITORY + '/issues', method='POST',
                    data={'title': title, 'body': body, 'labels': ['game-profile']})


def releases_with_prefix(prefix):
    found = []
    for page in range(1, 11):
        rows = builder.api('/repos/' + builder.REPOSITORY + '/releases?per_page=100&page=' + str(page))
        found += [row for row in rows if str(row.get('tag_name') or '').startswith(prefix)]
        if len(rows) < 100:
            return found
    raise builder.SafeError('GAME_RETARGET_RELEASE_LOOKUP_BOUND')


def backing_off(now=None):
    """True after MAX_ATTEMPTS failed runs of this workflow within RETRY_AFTER (public API, no private
    access): a pass that cannot even record its attempt in the private repository (token without the
    needed permission, HTTP 403) must not retry every 30 minutes."""
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    since = (moment - RETRY_AFTER).strftime('%Y-%m-%dT%H:%M:%SZ')
    rows = signed.public_api('/repos/' + signed.PUBLIC + '/actions/workflows/' + WORKFLOW + '/runs?status=failure&per_page=20')
    return sum(1 for run in rows.get('workflow_runs', []) if str(run.get('created_at') or '') > since) >= MAX_ATTEMPTS


def bundled_or_profiled(value, sha):
    """'bundled' when private main ships a reviewed table for this game version (REVIEWED_BUILDS),
    'profile exists' when it already has agent/profiles/<version>/; '' otherwise. One API call."""
    names = {str(row.get('name') or '') for row in builder.api('/repos/' + builder.REPOSITORY + '/contents/' + AGENT + '?ref=' + sha)}
    if {'arm64-%s.json' % value['NAME'], 'x64-%s.json' % value['NAME']} & names:
        return 'bundled'
    try:
        builder.api('/repos/' + builder.REPOSITORY + '/contents/' + AGENT + '/profiles/' + value['NAME'] + '?ref=' + sha)
        return 'profile exists'
    except builder.SafeError as error:
        if 'HTTP 404' in str(error):
            return ''
        raise


def handled(value, now=None, sha=''):
    """Why a cron pass has nothing to do for this build ('' = go). API calls only, before any checkout."""
    code = value['CODE']
    if sha:
        reason = bundled_or_profiled(value, sha)
        if reason:
            return reason
    if builder.release_for('game-inputs-' + code) is not None:
        return 'inputs cached'
    if branch_exists('bot/game-profile-' + code):
        return 'branch exists'
    attempts = releases_with_prefix('game-retarget-%s-' % code)
    if len(attempts) >= MAX_ATTEMPTS:
        return 'attempts exhausted'
    moment = now or datetime.datetime.now(datetime.timezone.utc)
    newest = max((str(row.get('created_at') or '') for row in attempts), default='')
    if newest and newest > (moment - RETRY_AFTER).strftime('%Y-%m-%dT%H:%M:%SZ'):
        return 'recent attempt'
    return ''


def private_file(sha, path, target):
    """One small file of private main through the contents API (no checkout)."""
    row = builder.api('/repos/' + builder.REPOSITORY + '/contents/' + path + '?ref=' + sha)
    if row.get('encoding') != 'base64' or row.get('type') != 'file':
        raise builder.SafeError('GAME_RETARGET_DISCOVER_UNAVAILABLE')
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(base64.b64decode(row.get('content') or ''))


def discover(root, sha, run=subprocess.run):
    """The newest official build, read by the private `apk_range.py discover` (stdlib only)."""
    script = pathlib.Path(root) / 'discover' / 'apk_range.py'
    private_file(sha, 'scripts/apk_range.py', script)
    env = {k: v for k, v in build_runtime.environment(pathlib.Path(root), 'linux').items() if k not in SIGNING}
    result = run([sys.executable, '-I', str(script), 'discover'], cwd=script.parent, env=env, capture_output=True, timeout=600)
    if result.returncode:
        raise builder.SafeError('GAME_RETARGET_DISCOVER_FAILED')
    try:
        found = json.loads(result.stdout)
    except ValueError:
        raise builder.SafeError('GAME_RETARGET_DISCOVER_FAILED') from None
    return inputs({'MODE': 'retarget', 'CODE': str(found.get('versionCode')), 'NAME': str(found.get('versionName')),
                   'LITE': str(found.get('lite') or ''), 'LD9': str(found.get('ld9') or '')})


def scheduled(root, cron=True):
    if cron and backing_off():
        return {'state': 'nothing new', 'stage': 'backing off after failures'}
    builder.ensure_private()
    sha = builder.select_commit('')
    value = discover(root, sha)
    reason = handled(value, sha=sha)
    if reason:
        return {'state': 'nothing new', 'stage': reason}
    return retarget(root, value)


def retarget(root, value=None):
    value = value or inputs()
    builder.ensure_private()
    work = Work(root)
    sha = builder.select_commit('')
    info = {'mode': value['MODE'], 'versionCode': int(value['CODE']), 'versionName': value['NAME'], 'source': sha,
            'state': 'failed', 'stage': 'start'}
    tag = 'game-retarget-%s-%s' % (value['CODE'], os.environ.get('GITHUB_RUN_ID') or '0')
    try:
        if value['MODE'] == 'retarget' and branch_exists('bot/game-profile-' + value['CODE']):
            info.update(state='skipped', stage='branch exists')
            return info
        info['stage'] = 'checkout'
        work.checkout(sha)
        plan = None
        if value['MODE'] == 'retarget':
            info['stage'] = 'plan'
            plan = json.loads(work.python('scripts/game_profile_retarget_job.py', 'plan', '--version-code', value['CODE'],
                                          '--version-name', value['NAME'], failure='GAME_RETARGET_PLAN_FAILED', capture=True))
            if 'skip' in plan:
                work.note('skip: ' + plan['skip'])
                info.update(state='skipped', stage='plan')
                return info
        info['stage'] = 'apk'
        abis = extract(work, value)
        if value['MODE'] == 'seed':
            info['stage'] = 'seed'
            seed_matches(work, value, abis)
            cache_inputs(work, value, abis, sha)
            info.update(state='seeded', stage='done')
            return info
        info['stage'] = 'retarget'
        status = retarget_abis(work, value, plan, abis)
        info['stage'] = 'cache'
        cache_inputs(work, value, [abi for abi in abis if (work.scratch / abi / 'inputs.json').exists()], sha)
        info['stage'] = 'pull-request'
        pull = open_pull_request(work, value, status)
        upsert_issue(value, status, pull['html_url'])
        info.update(state=status, stage='done', pullRequest=pull['number'])
        return info
    except builder.SafeError as error:
        info['error'] = str(error)
        work.note('error: ' + str(error))
        return info
    finally:
        try:
            save_diagnostics(work, tag, 'retarget %s' % value['CODE'], sha, info)
        except builder.SafeError as error:
            print('Private diagnostics could not be saved (%s).' % error)


# ---- publish --------------------------------------------------------------------------------------
def newest_profile_commit():
    rows = builder.api('/repos/' + builder.REPOSITORY + '/commits?sha=main&per_page=1&path=' + urllib.parse.quote(PROFILES))
    sha = str(rows[0].get('sha') or '') if rows else ''
    return sha if HEAD.fullmatch(sha) else ''


def detect(requested=''):
    """The commit to publish, or '' when the newest one already has a publish record."""
    builder.ensure_private()
    if requested:
        if not HEAD.fullmatch(requested):
            raise builder.SafeError('GAME_PUBLISH_SHA_INVALID')
        return requested
    sha = newest_profile_commit()
    if not sha or builder.release_for(PUBLISHED + sha[:12]) is not None:
        return ''
    return sha


def reviewed_pull_request(sha):
    """The merged pull request (into main) that brought `sha`, with a green pr-check on its head."""
    rows = builder.api('/repos/' + builder.REPOSITORY + '/commits/' + sha + '/pulls')
    pull = next((row for row in rows if row.get('merged_at') and (row.get('base') or {}).get('ref') == 'main'), None)
    if pull is None:
        raise builder.SafeError('GAME_PUBLISH_NOT_FROM_PULL_REQUEST')
    head = str((pull.get('head') or {}).get('sha') or '')
    if not HEAD.fullmatch(head):
        raise builder.SafeError('GAME_PUBLISH_NOT_FROM_PULL_REQUEST')
    statuses = builder.api('/repos/' + builder.REPOSITORY + '/commits/' + head + '/status').get('statuses', [])
    state = next((row.get('state') for row in statuses if row.get('context') == check.CONTEXT), 'missing')
    if state != 'success':
        raise builder.SafeError('GAME_PUBLISH_PR_CHECK_NOT_GREEN')
    files = []
    for page in range(1, 11):
        batch = builder.api('/repos/' + builder.REPOSITORY + '/pulls/%s/files?per_page=100&page=%s' % (pull['number'], page))
        files += [str(row.get('filename') or '') for row in batch]
        if len(batch) < 100:
            break
    return pull, files


def close_issues(files):
    """Close the open alert issues `Game <ver> (<code>)` of the builds whose profiles were published."""
    versions = {match.group(1) for name in files
                if (match := re.fullmatch(re.escape(PROFILES) + r'/([0-9.]{1,32})/(arm64-v8a|x86_64)\.[0-9a-f]{12}\.json', name))}
    if not versions:
        return []
    closed = []
    rows = builder.api('/repos/' + builder.REPOSITORY + '/issues?state=open&labels=game-profile&per_page=100')
    for row in rows:
        title = str(row.get('title') or '')
        if 'pull_request' in row or not any(title.startswith('Game %s (' % version) for version in versions):
            continue
        builder.api('/repos/' + builder.REPOSITORY + '/issues/%s/comments' % row['number'], method='POST',
                    data={'body': 'Profile đã ký và đẩy lên worker. Run: ' + check.run_url()})
        builder.api('/repos/' + builder.REPOSITORY + '/issues/%s' % row['number'], method='PATCH', data={'state': 'closed'})
        closed.append(row['number'])
    return closed


def publish(root, sha):
    if not HEAD.fullmatch(sha or ''):
        raise builder.SafeError('GAME_PUBLISH_SHA_INVALID')
    builder.ensure_private()
    work = Work(root)
    info = {'source': sha, 'state': 'failed', 'stage': 'review'}
    try:
        pull, files = reviewed_pull_request(sha)
        info['pullRequest'] = pull['number']
        info['stage'] = 'checkout'
        work.checkout(sha)
        info['stage'] = 'paths'
        work.python('scripts/check-game-profile-pr.py', failure='GAME_PROFILE_PR_PATH_FORBIDDEN',
                    stdin=('\n'.join(files) + '\n').encode())
        info['stage'] = 'verify'
        work.python('scripts/game_profile_publish.py', 'verify', failure='GAME_PUBLISH_VERIFY_FAILED')
        info['stage'] = 'sign'
        signed = work.scratch / 'signed.json'
        key = {name: os.environ.get(name, '') for name in SIGNING}
        work.python('scripts/game_profile_publish.py', 'sign', '--out', str(signed), failure='GAME_PUBLISH_SIGN_FAILED',
                    env={**work.env, **key})
        info['stage'] = 'publish'
        url = (os.environ.get('GAME_PROFILE_WORKER_URL') or '').strip()
        if not re.fullmatch(r'https://[a-z0-9.-]+(/[A-Za-z0-9._/-]*)?', url):
            raise builder.SafeError('GAME_PUBLISH_WORKER_URL_INVALID')
        work.python('scripts/game_profile_publish.py', 'publish', str(signed), url, failure='GAME_PUBLISH_WORKER_FAILED')
        signed.unlink()
        info['stage'] = 'issues'
        info['closedIssues'] = close_issues(files)
        info.update(state='published', stage='done')
        return info
    except builder.SafeError as error:
        info['error'] = str(error)
        work.note('error: ' + str(error))
        return info
    finally:
        try:
            # The record is also what `detect` looks for: one attempt per commit unless re-run by hand.
            save_diagnostics(work, PUBLISHED + sha[:12], 'publish ' + sha[:12], sha, info)
        except builder.SafeError as error:
            print('Private publish record could not be saved (%s).' % error)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='command', required=True)
    sub.add_parser('retarget').add_argument('--root', type=pathlib.Path, required=True)
    sub.add_parser('detect')
    pub = sub.add_parser('publish')
    pub.add_argument('--root', type=pathlib.Path, required=True)
    pub.add_argument('--sha', required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == 'detect':
            sha = detect((os.environ.get('REQUESTED_SHA') or '').strip().lower())
            builder.output_flag('sha', sha)
            print('Game profiles: %s.' % ('a new commit to publish' if sha else 'nothing new'))
            return 0
        if args.command == 'retarget':
            # Cron, or a hand run without a build: discover the newest official build first.
            cron = not (os.environ.get('CODE') or '').strip()
            info = scheduled(args.root, os.environ.get('EVENT') == 'schedule') if cron else retarget(args.root)
        else:
            info = publish(args.root, args.sha)
    except builder.SafeError as error:
        print('Game profile %s: failed (%s).' % (args.command, error))
        return 1
    except Exception as error:  # noqa: BLE001 — never a traceback (paths, values) in the public log
        print('Game profile %s: failed (%s).' % (args.command, type(error).__name__))
        return 1
    # One public line: state, stage and the error code; details are in the private draft release.
    print('Game profile %s: %s (%s%s).' % (args.command, info['state'], info['stage'],
                                           ', ' + info['error'] if info.get('error') else ''))
    return 0 if info['state'] not in ('failed',) else 1


if __name__ == '__main__':
    sys.exit(main())
