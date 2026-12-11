import importlib.util
import http.client
import json
import os
import pathlib
import subprocess
import urllib.error
from unittest.mock import MagicMock

import pytest

SRC = pathlib.Path(__file__).resolve().parents[1] / 'src'
spec = importlib.util.spec_from_file_location('resolver', SRC / 'resolve.py')
r = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r)
A, B, C = ('a' * 40, 'b' * 40, 'c' * 40)
REPO = {'full_name': 'org/repo', 'default_branch': 'main'}

def pr(number, commit, fork=False):
    return {'number': number, 'state': 'closed', 'merged': True, 'merge_commit_sha': commit,
            'base': {'ref': 'main', 'repo': {'full_name': 'org/repo'}},
            'head': {'repo': {'full_name': 'fork/repo' if fork else 'org/repo'}, 'sha': B, 'ref': 'feature'},
            'labels': [{'name': 'backport-to-v1'}], 'body': 'hello'}

class FakeAPI:
    repo = 'org/repo'
    def __init__(self):
        self.pull = {1: pr(1, B, True), 2: pr(2, C)}
        self.recent = []
        self.calls = []
        self.comparisons = {'/compare/%s...%s' % (commit, A): 'behind' for commit in (B, C)}
    def get(self, path):
        self.calls.append(path)
        if path == '': return REPO
        if path.startswith('/compare/'):
            return {'commits': [{'sha': B}, {'sha': C}], 'status': self.comparisons.get(path, 'ahead')}
        if path.startswith('/commits/'):
            commit = path.split('/')[2]
            return [self.pull[1]] if commit == B else [self.pull[2], self.pull[1]]
        if path.startswith('/pulls/'): return self.pull[int(path.split('/')[-1])]
        if path.startswith('/pulls?'):
            if isinstance(self.recent, Exception): raise self.recent
            return self.recent
        raise AssertionError(path)

@pytest.fixture(autouse=True)
def context(monkeypatch):
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_WORKFLOW_REF', 'org/repo/.github/workflows/backport.yml@refs/heads/main')

def push():
    return {'repository': REPO, 'ref': 'refs/heads/main', 'before': A, 'after': C, 'deleted': False, 'forced': False}

def test_multi_commit_and_fork_merged_deduplicated():
    api = FakeAPI()
    events = r.resolve(api, push(), 'push')
    assert [x['number'] for x in events] == [1, 2]
    assert all(x['action'] == 'closed' for x in events)
    assert '/pulls/1' in api.calls and '/pulls/2' in api.calls

def test_nonmatching_and_unmerged_pr_skipped():
    api = FakeAPI()
    api.pull[1]['merged'] = False
    api.pull[2]['base']['repo']['full_name'] = 'other/repo'
    assert r.resolve(api, push(), 'push') == []

@pytest.mark.parametrize('field,value', [('ref', 'refs/heads/other'), ('forced', True), ('deleted', True), ('before', '0'*40)])
def test_invalid_push_does_not_query_range(field, value):
    api = FakeAPI(); payload = push(); payload[field] = value
    with pytest.raises(r.Reject): r.resolve(api, payload, 'push')
    assert len(api.calls) == 1

def test_untrusted_context_rejected(monkeypatch):
    api = FakeAPI(); payload = push(); payload['repository'] = {'full_name': 'other/repo'}
    with pytest.raises(r.Reject): r.resolve(api, payload, 'push')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/branch')
    with pytest.raises(r.Reject): r.resolve(api, push(), 'push')
    monkeypatch.setenv('GITHUB_REF', 'refs/heads/main')
    monkeypatch.setenv('GITHUB_WORKFLOW_REF', 'org/repo/.github/workflows/test.yml@refs/heads/branch')
    with pytest.raises(r.Reject): r.resolve(api, push(), 'push')

class SignalAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.signal = {'id': 12, 'run_attempt': 1, 'event': 'pull_request', 'status': 'completed',
                       'conclusion': 'success', 'path': '.github/workflows/pull-request-events.yaml',
                       'workflow_id': 99, 'repository': REPO, 'head_branch': 'feature', 'head_sha': B,
                       'head_repository': {'full_name': 'fork/repo'},
                       'pull_requests': [{'number': 1}]}
    def get(self, path):
        if path.startswith('/actions/runs/'): return self.signal
        if path.startswith('/actions/workflows/'):
            return {'id': 99, 'path': '.github/workflows/pull-request-events.yaml'}
        return super().get(path)

def signal_payload():
    return {'repository': REPO, 'action': 'completed', 'workflow_run': {'id': 12, 'run_attempt': 1, 'head_sha': B}}

SOURCE = '.github/workflows/pull-request-events.yaml'

def test_signal_fork_pr_and_fallback():
    api = SignalAPI()
    assert [e['number'] for e in r.resolve(api, signal_payload(), 'workflow_run', SOURCE)] == [1]
    api.signal['pull_requests'] = []
    assert [e['number'] for e in r.resolve(api, signal_payload(), 'workflow_run', SOURCE)] == [1]
    assert not any('artifacts' in call for call in api.calls)

def test_signal_also_checks_commit_associations_when_head_branch_is_reused():
    api = SignalAPI()
    api.signal['pull_requests'] = [{'number': 2}]
    api.pull[2]['merged'] = False
    assert [e['number'] for e in r.resolve(api, signal_payload(), 'workflow_run', SOURCE)] == [1]

@pytest.mark.parametrize('associations', [[], [{'number': 1}]])
@pytest.mark.parametrize('original_fork', [False, True])
def test_signal_cannot_replay_merged_pr_from_another_repository(associations, original_fork):
    api = SignalAPI()
    api.pull[1] = pr(1, B, original_fork)
    api.signal['pull_requests'] = associations
    api.signal['head_repository'] = {'full_name': 'attacker/repo'}
    assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE) == []
    assert not any(call.startswith('/compare/') for call in api.calls)

@pytest.mark.parametrize('head_repository', [None, {}, {'full_name': ''}])
def test_signal_without_source_repository_is_skipped(head_repository):
    api = SignalAPI()
    api.signal['head_repository'] = head_repository
    assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE) == []

def test_signal_source_repository_comparison_is_case_insensitive():
    api = SignalAPI()
    api.signal['pull_requests'] = []
    api.signal['head_repository'] = {'full_name': 'Fork/Repo'}
    assert [e['number'] for e in r.resolve(api, signal_payload(), 'workflow_run', SOURCE)] == [1]

@pytest.mark.parametrize('field,value', [('conclusion', 'failure'), ('path', '.github/workflows/other.yaml'),
                                        ('head_branch', 'other'), ('head_sha', C), ('event', 'push'),
                                        ('repository', {'full_name': 'other/repo'})])
def test_invalid_signal(field, value):
    api = SignalAPI(); api.signal[field] = value
    try:
        assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE) == []
    except r.Reject:
        pass

def test_unmerged_and_unrelated_signal_skipped():
    api = SignalAPI(); api.pull[1]['merged'] = False
    assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE) == []
    api.pull[1] = pr(1, C); api.pull[1]['head']['sha'] = C
    assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE) == []

def test_other_events_rejected():
    for name in ('pull_request', 'workflow_dispatch', 'schedule'):
        with pytest.raises(r.Reject): r.resolve(FakeAPI(), {'repository': REPO}, name)

def test_incomplete_range_fails():
    api = FakeAPI()
    payload = push(); payload['after'] = 'd'*40
    with pytest.raises(RuntimeError, match='incomplete push range'): r.resolve(api, payload, 'push')

def test_outputs_escape_injection_and_node_preload(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    event = {'action': 'closed', 'number': 1, 'pull_request': pr(1, B), 'repository': REPO}
    event['pull_request']['body'] = 'hello\n::set-output name=x::bad\n<!-- secret -->'
    r.write_outputs([event])
    output = (tmp_path / 'out').read_text()
    assert 'events-json<<ghadelimiter_' in output
    assert 'set-output' not in output
    event_file = next(tmp_path.glob('pr-event-*.json'))
    env = dict(os.environ, GITHUB_REPOSITORY='org/repo', RESOLVED_PR_EVENT_PATH=str(event_file))
    result = subprocess.run(['node', '--require', str(SRC / 'event-bootstrap.cjs'), '-e',
                             "console.log(JSON.stringify([process.env.GITHUB_EVENT_NAME, JSON.parse(require('fs').readFileSync(process.env.GITHUB_EVENT_PATH)).number]))"],
                            env=env, text=True, capture_output=True, check=True)
    assert json.loads(result.stdout) == ['pull_request', 1]

def test_restore_rejected_on_untrusted_event(tmp_path, monkeypatch):
    event_file = tmp_path / 'payload.json'; event_file.write_text(json.dumps({'repository': REPO}))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
    monkeypatch.setenv('INPUT_GITHUB_TOKEN', 'unused')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'pull_request')
    monkeypatch.setenv('INPUT_EVENT_JSON', json.dumps({'number': 1}))
    monkeypatch.setattr(r, 'API', lambda *args: FakeAPI())
    assert r.main() == 0
    assert 'false' in (tmp_path / 'out').read_text()

def test_restore_rehydrates_current_labels_and_rejects_forged_sha(tmp_path, monkeypatch):
    event_file = tmp_path / 'payload.json'; event_file.write_text(json.dumps(push()))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
    monkeypatch.setenv('INPUT_GITHUB_TOKEN', 'unused')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    original = {'number': 1, 'action': 'closed', 'repository': REPO, 'pull_request': pr(1, B, True)}
    original['pull_request']['labels'] = []
    monkeypatch.setenv('INPUT_EVENT_JSON', json.dumps(original))
    monkeypatch.setattr(r, 'API', lambda *args: FakeAPI())
    assert r.main() == 0
    restored = json.loads(next(tmp_path.glob('pr-event-*.json')).read_text())
    assert restored['pull_request']['labels'] == [{'name': 'backport-to-v1'}]
    original['pull_request']['merge_commit_sha'] = A
    monkeypatch.setenv('INPUT_EVENT_JSON', json.dumps(original))
    (tmp_path / 'out').write_text('')
    assert r.main() == 0
    assert 'false' in (tmp_path / 'out').read_text()

@pytest.mark.parametrize('commit_count', [1, 60, 200])
def test_push_restore_uses_constant_api_calls(tmp_path, monkeypatch, commit_count):
    class ManyCommits(FakeAPI):
        def get(self, path):
            if path.startswith('/compare/%s...%s?' % (A, C)):
                self.calls.append(path)
                return {'commits': [{'sha': '%040x' % n} for n in range(1, commit_count)] + [{'sha': C}]}
            return super().get(path)

    api = ManyCommits()
    event_file = tmp_path / 'payload.json'; event_file.write_text(json.dumps(push()))
    original = r.compact({'number': 1, 'action': 'closed', 'repository': REPO, 'pull_request': api.pull[1]})
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
    monkeypatch.setenv('INPUT_GITHUB_TOKEN', 'unused')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    monkeypatch.setenv('INPUT_EVENT_JSON', json.dumps(original))
    monkeypatch.setattr(r, 'API', lambda *args: api)

    assert r.main() == 0
    assert 'eligible<<' in (tmp_path / 'out').read_text()
    restored = json.loads(next(tmp_path.glob('pr-event-*.json')).read_text())
    assert restored['number'] == 1
    assert api.calls == ['', '/pulls/1', '/compare/%s...main' % B,
                         '/compare/%s...%s' % (B, A), '/compare/%s...%s' % (B, C)]

@pytest.mark.parametrize('boundary,status', [('before', 'ahead'), ('before', 'identical'), ('before', 'unknown'),
                                            ('after', 'behind'), ('after', 'diverged'), ('after', 'unknown')])
def test_push_restore_rejects_merge_outside_push_range(boundary, status):
    api = FakeAPI()
    endpoint = '/compare/%s...%s' % (B, A if boundary == 'before' else C)
    api.comparisons[endpoint] = status
    with pytest.raises(r.Reject, match='not in the pushed range'):
        r.resolve(api, push(), 'push', requested_number=1)
    assert endpoint in api.calls
    assert not any(call.startswith('/commits/') for call in api.calls)

@pytest.mark.parametrize('before_status', ['behind', 'diverged'])
@pytest.mark.parametrize('after_status', ['ahead', 'identical'])
def test_push_restore_accepts_newly_reachable_merge(before_status, after_status):
    api = FakeAPI()
    api.comparisons['/compare/%s...%s' % (B, A)] = before_status
    api.comparisons['/compare/%s...%s' % (B, C)] = after_status
    assert [event['number'] for event in r.resolve(api, push(), 'push', requested_number=1)] == [1]
    assert len(api.calls) == 5

@pytest.mark.parametrize('status', ['behind', 'diverged'])
def test_push_restore_rejects_merge_outside_default_branch(status):
    class Unrelated(FakeAPI):
        def get(self, path):
            result = super().get(path)
            if path.startswith('/compare/'):
                result['status'] = status
            return result
    api = Unrelated()
    with pytest.raises(r.Reject, match='not on the default branch'):
        r.resolve(api, push(), 'push', requested_number=1)
    assert api.calls == ['', '/pulls/1', '/compare/%s...main' % B]

@pytest.mark.parametrize('field,value', [('merged', False), ('state', 'open'), ('merge_commit_sha', 'invalid')])
def test_push_restore_rechecks_merged_pr(field, value):
    api = FakeAPI(); api.pull[1][field] = value
    assert r.resolve(api, push(), 'push', requested_number=1) == []
    assert api.calls == ['', '/pulls/1']

@pytest.mark.parametrize('field,value', [('ref', 'refs/heads/other'), ('forced', True), ('deleted', True), ('before', '0'*40)])
def test_push_restore_rejects_invalid_push_before_fetching_pr(field, value):
    api = FakeAPI(); payload = push(); payload[field] = value
    with pytest.raises(r.Reject):
        r.resolve(api, payload, 'push', requested_number=1)
    assert api.calls == ['']

def test_signal_restore_keeps_source_repository_check():
    api = SignalAPI()
    api.signal['head_repository'] = {'full_name': 'attacker/repo'}
    assert r.resolve(api, signal_payload(), 'workflow_run', SOURCE, requested_number=1) == []

def test_page_cap_fails_closed():
    class FullPages:
        def get(self, path): return [None] * 100
    with pytest.raises(RuntimeError, match='pagination limit exceeded'): r.paged(FullPages(), '/commits/x/pulls')

def test_large_bodies_do_not_inflate_matrix_output(tmp_path, monkeypatch):
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    events = []
    for n in range(1, 257):
        item = pr(n, B); item['body'] = 'x' * 65536
        events.append({'action': 'closed', 'number': n, 'repository': REPO, 'pull_request': item})
    r.write_outputs(events)
    assert (tmp_path / 'out').stat().st_size < 300000
    assert 'xxxxxx' not in (tmp_path / 'out').read_text()

def test_257_events_exceed_matrix_cap():
    class Many(FakeAPI):
        def get(self, path):
            if path.startswith('/commits/'):
                return [{'number': n, 'merge_commit_sha': B} for n in range(1, 258)]
            if path.startswith('/pulls/'):
                return pr(int(path.split('/')[-1]), B)
            return super().get(path)
    # A full page is not a valid API page, so use smaller batches.
    class ManyPaged(Many):
        def get(self, path):
            if path.startswith('/commits/'):
                page = int(path.rsplit('=', 1)[1])
                return [{'number': n, 'merge_commit_sha': B} for n in range((page-1)*100+1, min(page*100, 257)+1)]
            return super().get(path)
    with pytest.raises(RuntimeError): r.resolve(ManyPaged(), push(), 'push')


class DirectCommitAPI(FakeAPI):
    """Commit B is a direct push with no PR; commit C merges PR 2."""
    def get(self, path):
        if path.startswith('/commits/%s/' % B):
            self.calls.append(path)
            return []
        return super().get(path)

def test_unassociated_commits_retry_as_one_batch_then_skip(monkeypatch):
    class EmptyAPI(FakeAPI):
        def get(self, path):
            if path.startswith('/commits/'):
                self.calls.append(path)
                return []
            return super().get(path)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    api, unassociated = EmptyAPI(), []
    assert r.resolve(api, push(), 'push', unassociated=unassociated) == []
    assert unassociated == [B, C]
    assert len([c for c in api.calls if c.startswith('/commits/')]) == 10
    # One wait per retry round, not per commit.
    assert sleeps == [2, 4, 8, 16]

def test_direct_commit_keeps_pr_merged_in_same_push(monkeypatch):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api, unassociated = DirectCommitAPI(), []
    assert [e['number'] for e in r.resolve(api, push(), 'push', unassociated=unassociated)] == [2]
    assert unassociated == [B]
    # Only the unassociated commit is retried.
    assert len([c for c in api.calls if c.startswith('/commits/%s/' % C)]) == 1

def test_direct_commit_push_writes_outputs_then_warns(tmp_path, monkeypatch, capsys):
    event_file = tmp_path / 'payload.json'; event_file.write_text(json.dumps(push()))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
    monkeypatch.setenv('INPUT_GITHUB_TOKEN', 'unused')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    monkeypatch.delenv('INPUT_EVENT_JSON', raising=False)
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    monkeypatch.setattr(r, 'API', lambda *args: DirectCommitAPI())
    assert r.main() == 0
    output = (tmp_path / 'out').read_text()
    events = json.loads(output.split('events-json<<', 1)[1].split('\n')[1])
    assert [e['number'] for e in events] == [2]
    assert 'eligible<<' in output and '\ntrue\n' in output
    out = capsys.readouterr().out
    assert out.startswith('::warning::') and B in out and C not in out and 'backport-to-' in out

def test_unassociated_warning_bounds_listed_commits():
    commits = ['%040x' % n for n in range(1, 13)]
    message = r.unassociated_warning(commits)
    assert '12 pushed commit(s)' in message and commits[9] in message and commits[10] not in message
    assert 'and 2 more' in message and '\n' not in message


def test_commit_association_retry_succeeds(monkeypatch):
    class DelayedAPI(FakeAPI):
        def get(self, path):
            if path.startswith('/commits/') and not hasattr(self, 'retried'):
                self.retried = True
                return []
            return super().get(path)
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    assert [e['number'] for e in r.resolve(DelayedAPI(), push(), 'push')] == [1, 2]

def test_commit_association_can_arrive_on_last_retry(monkeypatch):
    class DelayedAPI(FakeAPI):
        attempts = 0
        def get(self, path):
            if path.startswith('/commits/'):
                self.attempts += 1
                if self.attempts <= 4:
                    return []
            return super().get(path)
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    assert r.associated_numbers(DelayedAPI(), [B]) == ({1}, [])

@pytest.mark.parametrize('error', [
    urllib.error.HTTPError('https://api.github.com', 500, 'error', {}, None),
    urllib.error.HTTPError('https://api.github.com', 429, 'error', {}, None),
    urllib.error.URLError('network error'),
    TimeoutError('timeout'),
    http.client.IncompleteRead(b'partial'),
])
def test_api_retries_transient_errors(monkeypatch, error):
    response = MagicMock()
    response.__enter__.return_value.read.return_value = b'{"ok": true}'
    opener = MagicMock()
    opener.open.side_effect = [error, response]
    monkeypatch.setattr(r.urllib.request, 'build_opener', lambda *args: opener)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    assert r.API('token', 'org/repo').get('') == {'ok': True}
    assert opener.open.call_count == 2
    assert sleeps == [1]

@pytest.mark.parametrize('code,attempts', [(403, 1), (404, 1), (422, 1), (429, 4), (499, 1),
                                           (500, 4), (502, 4), (503, 4), (504, 4), (599, 4), (600, 1)])
def test_api_fails_after_bounded_retries_or_permanent_error(monkeypatch, code, attempts):
    opener = MagicMock()
    opener.open.side_effect = urllib.error.HTTPError('https://api.github.com', code, 'error', {}, None)
    monkeypatch.setattr(r.urllib.request, 'build_opener', lambda *args: opener)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    with pytest.raises(RuntimeError, match='HTTP %d' % code):
        r.API('token', 'org/repo').get('')
    assert opener.open.call_count == attempts
    assert sleeps == [1, 2, 4][:attempts - 1]

@pytest.mark.parametrize('error', [urllib.error.URLError('network error'), http.client.IncompleteRead(b'partial')])
def test_api_network_retry_exhaustion_fails(monkeypatch, error):
    opener = MagicMock()
    opener.open.side_effect = error
    monkeypatch.setattr(r.urllib.request, 'build_opener', lambda *args: opener)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    with pytest.raises(RuntimeError, match='failed after retries'):
        r.API('token', 'org/repo').get('')
    assert opener.open.call_count == 4
    assert sleeps == [1, 2, 4]

def test_api_retries_incomplete_response_body(monkeypatch):
    response = MagicMock()
    response.__enter__.return_value.read.side_effect = [http.client.IncompleteRead(b'partial'), b'{"ok": true}']
    opener = MagicMock()
    opener.open.return_value = response
    monkeypatch.setattr(r.urllib.request, 'build_opener', lambda *args: opener)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    assert r.API('token', 'org/repo').get('') == {'ok': True}
    assert opener.open.call_count == 2
    assert sleeps == [1]


class LaggingAPI(FakeAPI):
    """GitHub has not linked any pushed commit to its PR yet (DEVOPS-2221)."""
    def get(self, path):
        if path.startswith('/commits/'):
            self.calls.append(path)
            return []
        return super().get(path)

def listed(number, commit, merged=True, base='main'):
    return {'number': number, 'merge_commit_sha': commit, 'merged_at': '2026-12-02T16:38:03Z' if merged else None,
            'base': {'ref': base}}

def test_lagging_association_is_recovered_from_merged_pr_list(monkeypatch):
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    api, unassociated, recovered = LaggingAPI(), [], {}
    api.recent = [listed(7, A), listed(2, C), listed(1, B)]
    events = r.resolve(api, push(), 'push', unassociated=unassociated, recovered=recovered)
    assert [e['number'] for e in events] == [1, 2]
    assert unassociated == [] and recovered == {1: B, 2: C}
    # Found on the first round, so no retry wait.
    assert sleeps == []
    listing = [c for c in api.calls if c.startswith('/pulls?')]
    assert listing == ['/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=30']

def test_merged_pr_list_skips_unmerged_other_base_and_unpushed(monkeypatch):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api, unassociated, recovered = LaggingAPI(), [], {}
    api.recent = [listed(1, B, merged=False), listed(2, C, base='release-1.0'), listed(3, A), 'junk', listed(0, B)]
    assert r.resolve(api, push(), 'push', unassociated=unassociated, recovered=recovered) == []
    assert unassociated == [B, C] and recovered == {}

def test_direct_commit_still_waits_while_lagging_pr_is_recovered(monkeypatch):
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    api, unassociated, recovered = LaggingAPI(), [], {}
    api.recent = [listed(2, C)]
    assert [e['number'] for e in r.resolve(api, push(), 'push', unassociated=unassociated, recovered=recovered)] == [2]
    assert unassociated == [B] and recovered == {2: C}
    assert sleeps == [2, 4, 8, 16]
    # The list is read once per round, and C leaves the retry batch once found.
    assert len([c for c in api.calls if c.startswith('/pulls?')]) == 5
    assert len([c for c in api.calls if c.startswith('/commits/%s/' % C)]) == 1

def test_merged_pr_list_is_read_only_for_unlinked_commits(monkeypatch):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api = FakeAPI()
    assert [e['number'] for e in r.resolve(api, push(), 'push')] == [1, 2]
    assert not any(c.startswith('/pulls?') for c in api.calls)

def test_default_branch_is_quoted_in_merged_pr_list_query():
    api = LaggingAPI()
    assert r.recently_merged(api, 'release/1.0', [B]) == {}
    assert api.calls[-1] == '/pulls?state=closed&base=release%2F1.0&sort=updated&direction=desc&per_page=30'

@pytest.mark.parametrize('response', [{'items': []}, [listed(n, B) for n in range(1, 32)],
                                      r.Reject('API response too large')])
def test_unusable_merged_pr_list_falls_back_to_retries(response, capsys):
    api = LaggingAPI(); api.recent = response
    assert r.recently_merged(api, 'main', [B]) == {}
    out = capsys.readouterr().out
    assert out.startswith('::warning::Merged pull request list unavailable') and 'retries' in out

def test_unusable_merged_pr_list_keeps_prs_found_by_association(monkeypatch, capsys):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api, unassociated = DirectCommitAPI(), []
    api.recent = r.Reject('API response too large')
    assert [e['number'] for e in r.resolve(api, push(), 'push', unassociated=unassociated)] == [2]
    assert unassociated == [B]
    assert '::warning::Merged pull request list unavailable' in capsys.readouterr().out

@pytest.mark.parametrize('field,value', [('merged', False), ('merge_commit_sha', A), ('base', {'ref': 'other', 'repo': {'full_name': 'org/repo'}})])
def test_listed_merge_that_github_does_not_confirm_fails_visibly(monkeypatch, field, value):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api = LaggingAPI()
    api.recent = [listed(2, C), listed(1, B)]
    api.pull[2][field] = value
    with pytest.raises(RuntimeError, match=r'#2 lists pushed commit c{40} .* Rerun this workflow'):
        r.resolve(api, push(), 'push')

def run_main(tmp_path, monkeypatch, api):
    event_file = tmp_path / 'payload.json'; event_file.write_text(json.dumps(push()))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event_file))
    monkeypatch.setenv('GITHUB_OUTPUT', str(tmp_path / 'out'))
    monkeypatch.setenv('RUNNER_TEMP', str(tmp_path))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'org/repo')
    monkeypatch.setenv('INPUT_GITHUB_TOKEN', 'unused')
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'push')
    monkeypatch.delenv('INPUT_EVENT_JSON', raising=False)
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    monkeypatch.setattr(r, 'API', lambda *args: api)
    return r.main()

def test_recovered_pr_runs_and_is_reported_after_outputs(tmp_path, monkeypatch, capsys):
    api = LaggingAPI(); api.recent = [listed(2, C)]
    assert run_main(tmp_path, monkeypatch, api) == 0
    output = (tmp_path / 'out').read_text()
    events = json.loads(output.split('events-json<<', 1)[1].split('\n')[1])
    assert [e['number'] for e in events] == [2]
    out = capsys.readouterr().out.splitlines()
    assert out[0].startswith('::notice::') and '#2' in out[0] and C in out[0]
    assert out[1].startswith('::warning::') and B in out[1] and C not in out[1]

def test_unconfirmed_listed_merge_fails_the_run(tmp_path, monkeypatch, capsys):
    api = LaggingAPI(); api.recent = [listed(2, C)]
    api.pull[2]['merged'] = False
    assert run_main(tmp_path, monkeypatch, api) == 1
    assert not (tmp_path / 'out').exists()
    err = capsys.readouterr().err
    assert err.startswith('::error::') and '#2' in err and 'Rerun this workflow' in err

def test_commit_linked_only_to_another_pr_is_looked_up_without_waiting(monkeypatch):
    """A stacked PR: GitHub links the merge commit to the open PR above it, not yet to the merged one."""
    D = 'd' * 40
    class StackedAPI(FakeAPI):
        def get(self, path):
            if path.startswith('/commits/%s/' % C):
                self.calls.append(path)
                return [{'number': 5, 'merge_commit_sha': D}]
            return super().get(path)
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    api, unassociated, recovered = StackedAPI(), [], {}
    api.recent = [listed(2, C)]
    assert [e['number'] for e in r.resolve(api, push(), 'push', unassociated=unassociated, recovered=recovered)] == [1, 2]
    assert unassociated == [] and recovered == {2: C} and sleeps == []
    assert '/pulls/5' not in api.calls

def test_two_prs_listing_one_merge_commit_are_both_checked(monkeypatch):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api, recovered = LaggingAPI(), {}
    api.pull[3] = pr(3, C)
    api.recent = [listed(2, C), listed(3, C), listed(1, B)]
    assert [e['number'] for e in r.resolve(api, push(), 'push', recovered=recovered)] == [1, 2, 3]
    assert recovered == {1: B, 2: C, 3: C}

def test_listed_merge_confirmed_on_a_later_read_runs(monkeypatch):
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    class SettlingAPI(LaggingAPI):
        reads = 0
        def get(self, path):
            if path == '/pulls/2':
                self.reads += 1
                return dict(self.pull[2], merged=self.reads > 2)
            return super().get(path)
    api, recovered = SettlingAPI(), {}
    api.recent = [listed(2, C), listed(1, B)]
    assert [e['number'] for e in r.resolve(api, push(), 'push', recovered=recovered)] == [1, 2]
    assert recovered == {1: B, 2: C} and api.reads == 3 and sleeps == [2, 4]

def test_unconfirmed_listed_merge_is_reread_before_failing(monkeypatch):
    sleeps = []
    monkeypatch.setattr(r.time, 'sleep', sleeps.append)
    api = LaggingAPI(); api.recent = [listed(2, C)]
    api.pull[2]['merged'] = False
    with pytest.raises(RuntimeError):
        r.resolve(api, push(), 'push')
    assert api.calls.count('/pulls/2') == 4
    assert sleeps[-3:] == list(r.CONFIRM_DELAYS)

def test_detail_naming_another_pushed_commit_runs_without_a_recovery_notice(monkeypatch):
    monkeypatch.setattr(r.time, 'sleep', lambda _: None)
    api, recovered = LaggingAPI(), {}
    api.pull[2]['merge_commit_sha'] = B
    api.recent = [listed(2, C)]
    assert [e['number'] for e in r.resolve(api, push(), 'push', recovered=recovered)] == [2]
    assert recovered == {}
