"""manager/reviews.py・conflicts.py のテスト (gh はモック、git は実操作)。"""
import json
import os
import subprocess

import pytest

from manager import conflicts, reviews
from manager.gitcli import run_git


class TestApprovalSummary:
    def test_latest_state_per_reviewer(self):
        reviews_data = [
            {'author': {'login': 'a'}, 'state': 'CHANGES_REQUESTED',
             'body': 'だめ'},
            {'author': {'login': 'a'}, 'state': 'APPROVED', 'body': ''},
            {'author': {'login': 'b'}, 'state': 'APPROVED', 'body': ''},
            {'author': {'login': 'c'}, 'state': 'COMMENTED',
             'body': 'メモ'},
        ]
        s = reviews.approval_summary(reviews_data)
        assert s['approved'] == ['a', 'b']
        assert s['rejected'] == []

    def test_rejection_blocks(self):
        s = reviews.approval_summary([
            {'author': {'login': 'a'}, 'state': 'APPROVED', 'body': ''},
            {'author': {'login': 'b'}, 'state': 'CHANGES_REQUESTED',
             'body': '検定比の丸めが違います',
             'submittedAt': '2026-08-10T09:00:00Z'},
        ])
        assert s['approved'] == ['a']
        assert s['rejected'] == [
            {'name': 'b', 'comment': '検定比の丸めが違います',
             'at': '2026-08-10T09:00:00Z'}]

    def test_dismissed_returns_to_neutral(self):
        # 承認・却下の後に取り消し (DISMISSED) されたらどちらにも数えない
        s = reviews.approval_summary([
            {'author': {'login': 'a'}, 'state': 'APPROVED', 'body': ''},
            {'author': {'login': 'a'}, 'state': 'DISMISSED', 'body': ''},
            {'author': {'login': 'b'}, 'state': 'CHANGES_REQUESTED',
             'body': 'x'},
            {'author': {'login': 'b'}, 'state': 'DISMISSED', 'body': ''},
        ])
        assert s['approved'] == []
        assert s['rejected'] == []

    def test_empty(self):
        s = reviews.approval_summary([])
        assert s == {'approved': [], 'rejected': []}

    def test_members_filter_excludes_outsiders(self):
        # public リポジトリでは第三者もレビューできるため、
        # collaborator 以外の承認・却下はカウントしない
        s = reviews.approval_summary([
            {'author': {'login': 'member-a'}, 'state': 'APPROVED',
             'body': ''},
            {'author': {'login': 'stranger'}, 'state': 'APPROVED',
             'body': ''},
            {'author': {'login': 'troll'}, 'state': 'CHANGES_REQUESTED',
             'body': 'いたずら却下'},
        ], members={'member-a', 'member-b'})
        assert s['approved'] == ['member-a']
        assert s['rejected'] == []

    def test_members_none_counts_everyone(self):
        s = reviews.approval_summary(
            [{'author': {'login': 'anyone'}, 'state': 'APPROVED',
              'body': ''}], members=None)
        assert s['approved'] == ['anyone']


class TestCollaborators:
    def test_returns_push_members(self, monkeypatch):
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            lambda args, timeout=60: '["yamada", "sato"]')
        assert reviews.collaborators({'repo': 'o/r'}) == {'yamada', 'sato'}

    def test_none_on_gh_error(self, monkeypatch):
        def boom(args, timeout=60):
            raise reviews.ghcli.GhError('通信エラー')
        monkeypatch.setattr(reviews.ghcli, 'run_gh', boom)
        assert reviews.collaborators({'repo': 'o/r'}) is None

    def test_none_on_empty(self, monkeypatch):
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: '[]')
        assert reviews.collaborators({'repo': 'o/r'}) is None


class TestReleaseRunStatus:
    """公開待ちが長引いたとき、処理中か失敗かを見分ける (案内文の分岐)."""

    def _patch(self, monkeypatch, out):
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: out)

    def test_running_while_not_completed(self, monkeypatch):
        self._patch(monkeypatch,
                    '[{"status": "in_progress", "conclusion": null}]')
        assert reviews.release_run_status({'repo': 'o/r'}) == 'running'

    def test_failed_conclusion(self, monkeypatch):
        self._patch(monkeypatch,
                    '[{"status": "completed", "conclusion": "failure"}]')
        assert reviews.release_run_status({'repo': 'o/r'}) == 'failed'

    def test_done_on_success(self, monkeypatch):
        self._patch(monkeypatch,
                    '[{"status": "completed", "conclusion": "success"}]')
        assert reviews.release_run_status({'repo': 'o/r'}) == 'done'

    def test_none_when_unavailable(self, monkeypatch):
        self._patch(monkeypatch, '[]')
        assert reviews.release_run_status({'repo': 'o/r'}) is None

        def boom(args, timeout=60):
            raise reviews.ghcli.GhError('通信エラー')
        monkeypatch.setattr(reviews.ghcli, 'run_gh', boom)
        assert reviews.release_run_status({'repo': 'o/r'}) is None


class TestSessionCache:
    """起動中ほぼ変わらない情報のキャッシュ (往復削減)."""

    def test_current_user_fetched_once(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            lambda args, timeout=60: calls.append(args) or 'yamada\n')
        assert reviews.current_user() == 'yamada'
        assert reviews.current_user() == 'yamada'
        assert len(calls) == 1

    def test_collaborators_cached(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            lambda args, timeout=60: calls.append(args)
            or '["yamada", "sato"]')
        assert reviews.collaborators({'repo': 'o/r'}) == {'yamada', 'sato'}
        assert reviews.collaborators({'repo': 'o/r'}) == {'yamada', 'sato'}
        assert len(calls) == 1

    def test_failure_is_not_cached(self, monkeypatch):
        def boom(args, timeout=60):
            raise reviews.ghcli.GhError('通信エラー')
        monkeypatch.setattr(reviews.ghcli, 'run_gh', boom)
        assert reviews.collaborators({'repo': 'o/r'}) is None
        # 復旧後は取得できる (失敗した結果を覚えていない)
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: '["yamada"]')
        assert reviews.collaborators({'repo': 'o/r'}) == {'yamada'}

    def test_clear_cache(self, monkeypatch):
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: 'yamada\n')
        assert reviews.current_user() == 'yamada'
        reviews.clear_cache()
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: 'sato\n')
        assert reviews.current_user() == 'sato'


class TestApprove:
    def test_self_approval_blocked_without_refetch(self, monkeypatch):
        """一覧取得済みの提出者名を渡せば PR 情報を取り直さない."""
        calls = []
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            lambda args, timeout=60: calls.append(args) or 'fujitaka\n')
        with pytest.raises(reviews.ReviewError, match='自分の提出'):
            reviews.approve(33, {'repo': 'o/r'}, author='fujitaka')
        # 呼んだのは自分のログイン名の取得のみ (pr view しない)
        assert [c[:2] for c in calls] == [['api', 'user']]

    def test_approves_with_known_author(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            lambda args, timeout=60: calls.append(args) or 'yamada\n')
        reviews.approve(33, {'repo': 'o/r'}, author='fujitaka')
        review = next(c for c in calls if c[:2] == ['pr', 'review'])
        assert review[2] == '33' and '--approve' in review
        assert not any(c[:2] == ['pr', 'view'] for c in calls)

    def test_author_omitted_falls_back_to_fetch(self, monkeypatch):
        """author 未指定なら従来どおり PR 情報から提出者を確認する."""
        import json as _json
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['pr', 'view']:
                return _json.dumps({'author': {'login': 'fujitaka'}})
            if args[:2] == ['api', 'user']:
                return 'fujitaka\n'
            return ''

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        with pytest.raises(reviews.ReviewError, match='自分の提出'):
            reviews.approve(33, {'repo': 'o/r'})
        assert any(c[:2] == ['pr', 'view'] for c in calls)


class TestSubmissionFilter:
    """承認タブはマネージャー経由の提出 (feature/) のみを対象とする."""

    def test_is_submission(self):
        assert reviews._is_submission({'headRefName': 'feature/yamada-1'})
        assert not reviews._is_submission({'headRefName': 'claude/x'})
        assert not reviews._is_submission({'headRefName': 'main'})
        assert not reviews._is_submission({})

    def test_list_pending_excludes_manager_updates(self, monkeypatch):
        import json as _json

        def fake_run_gh(args, timeout=60):
            if args[:2] == ['pr', 'list']:
                return _json.dumps([
                    {'number': 33, 'title': '組立断面', 'url': 'u',
                     'author': {'login': 'fujitaka'},
                     'headRefName': 'feature/fujitaka-20260808-1',
                     'reviews': [], 'statusCheckRollup': [],
                     'mergeable': 'MERGEABLE', 'comments': []},
                    {'number': 35, 'title': 'マネージャー更新', 'url': 'u',
                     'author': {'login': 'takimoto0223'},
                     'headRefName': 'claude/app-manager-phase-1',
                     'reviews': [], 'statusCheckRollup': [],
                     'mergeable': 'MERGEABLE', 'comments': []},
                ])
            return '[]'

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake_run_gh)
        pending = reviews.list_pending({'repo': 'o/r'})
        assert [p['number'] for p in pending] == [33]

    def test_list_pending_fetches_in_one_call(self, monkeypatch):
        """PR ごとの pr view を繰り返さない (往復回数 = 体感速度).

        gh 呼び出しは pr list 1 回 + collaborators 1 回のみで、
        レビュー・検証・コメントも pr list の結果から組み立てる。
        """
        import json as _json
        calls = []

        def fake_run_gh(args, timeout=60):
            calls.append(args)
            if args[:2] == ['pr', 'list']:
                return _json.dumps([
                    {'number': 33, 'title': '組立断面', 'url': 'u',
                     'author': {'login': 'fujitaka'},
                     'headRefName': 'feature/fujitaka-20260808-1',
                     'reviews': [
                         {'author': {'login': 'yamada'},
                          'state': 'APPROVED', 'body': ''}],
                     'statusCheckRollup': [],
                     'mergeable': 'CONFLICTING',
                     'comments': [
                         {'body': 'β版 v1.1-beta.1 のフィードバック '
                                  '(山田太郎):\n\n良い感じ',
                          'createdAt': '2026-08-05T12:34:56Z',
                          'author': {'login': 'yamada'},
                          'url': 'https://github.com/o/r/pull/33'
                                 '#issuecomment-987'}],
                     },
                    {'number': 40, 'title': '別提出', 'url': 'u',
                     'author': {'login': 'sato'},
                     'headRefName': 'feature/sato-20260810-1',
                     'reviews': [], 'statusCheckRollup': [],
                     'mergeable': 'MERGEABLE', 'comments': []},
                ])
            if args[0] == 'api' and 'collaborators' in args[1]:
                return '["yamada", "sato", "fujitaka"]'
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake_run_gh)
        pending = reviews.list_pending({'repo': 'o/r'})
        # PR が複数あっても gh は 2 回のみ (pr view なし)
        assert [c[:2] for c in calls] == [['pr', 'list'],
                                          ['api', 'repos/o/r/'
                                           'collaborators?per_page=100']]
        assert not any(c[:2] == ['pr', 'view'] for c in calls)
        # pr list の結果から承認・フィードバック・競合が組み立つ
        assert pending[0]['approved'] == ['yamada']
        assert pending[0]['conflicting'] is True
        assert pending[0]['feedback'][0]['name'] == '山田太郎'
        assert pending[1]['approved'] == []


_GRAPHQL_SNAPSHOT = {
    'data': {
        'viewer': {'login': 'yamada'},
        # ブランチ名で提出だけを絞り込んだ検索 (最近の取り込み 40 件から
        # 押し出された古い提出をここで拾う)
        'submissions': {'nodes': [
            {'number': 21, 'title': '木材の断面性能を追加',
             'headRefName': 'feature/fujitaka-20260720-1',
             'headRefOid': 'headsha21',
             'createdAt': '2026-07-20T09:00:00Z',
             'mergedAt': '2026-07-25T10:00:00Z',
             'author': {'login': 'fujitaka'}},
            # merged と重複する分 (二重に出さない)
            {'number': 29, 'title': '合成梁の検討を追加',
             'headRefName': 'feature/yamada-20260801-1',
             'headRefOid': 'headsha29',
             'createdAt': '2026-08-01T09:00:00Z',
             'mergedAt': '2026-08-04T10:00:00Z',
             'author': {'login': 'yamada'}},
            {},  # PullRequest 以外の検索結果 (無視する)
        ]},
        'repository': {
            'pullRequests': {'nodes': [
                {'number': 33, 'title': '組立断面', 'url': 'u',
                 'headRefName': 'feature/fujitaka-20260808-1',
                 'headRefOid': 'headsha33',
                 'mergeable': 'MERGEABLE',
                 'body': '## 変更ファイルの説明\n- s.py — 断面算定\n',
                 'author': {'login': 'fujitaka'},
                 'reviews': {'nodes': [
                     {'state': 'APPROVED', 'body': '',
                      'submittedAt': '2026-08-10T09:00:00Z',
                      'author': {'login': 'yamada'}}]},
                 'comments': {'nodes': [
                     {'body': 'β版 v1.1-beta.1 のフィードバック '
                              '(山田太郎):\n\n良い感じ',
                      'createdAt': '2026-08-05T12:34:56Z',
                      'url': 'https://github.com/o/r/pull/33'
                             '#issuecomment-987',
                      'author': {'login': 'yamada'}}]},
                 'commits': {'nodes': [{'commit': {'statusCheckRollup': {
                     'contexts': {'nodes': [
                         {'__typename': 'CheckRun', 'status': 'COMPLETED',
                          'conclusion': 'SUCCESS'}]}}}}]}},
                {'number': 35, 'title': 'マネージャー更新', 'url': 'u',
                 'headRefName': 'claude/app-manager-x',
                 'mergeable': 'MERGEABLE', 'author': {'login': 't'},
                 'reviews': {'nodes': []}, 'comments': {'nodes': []},
                 'commits': {'nodes': []}},
            ]},
            'merged': {'nodes': [
                {'number': 29, 'title': '合成梁の検討を追加',
                 'headRefName': 'feature/yamada-20260801-1',
                 'headRefOid': 'headsha29',
                 'createdAt': '2026-08-01T09:00:00Z',
                 'mergedAt': '2026-08-04T10:00:00Z',
                 'body': '<!-- mgtkit-base version=v1.3 commit=c13 -->\n'
                         '## 更新内容\n- 合成梁\n',
                 'author': {'login': 'yamada'}},
                {'number': 30, 'title': 'マネージャー修正',
                 'headRefName': 'claude/app-manager-y',
                 'createdAt': '2026-08-02T09:00:00Z',
                 'mergedAt': '2026-08-03T10:00:00Z',
                 'author': {'login': 't'}},
            ]},
            'releases': {'nodes': [
                {'tagName': 'v1.1-beta.1', 'name': 'v1.1-beta.1',
                 'isPrerelease': True, 'isDraft': False,
                 'description': '提出 #33 の検証通過版です。',
                 'publishedAt': '2026-08-05T00:00:00Z',
                 'tagCommit': {'oid': 'tagsha-beta1',
                               'associatedPullRequests': {'nodes': [
                                   {'number': 30,
                                    'headRefName': 'claude/app-manager-y'},
                                   {'number': 29,
                                    'headRefName':
                                        'feature/yamada-20260801-1'}]}},
                 'releaseAssets': {'nodes': [
                     {'name': 'mgtkit.zip', 'downloadUrl': 'http://x/z'}]}},
                {'tagName': 'v1.0', 'name': 'v1.0', 'isPrerelease': False,
                 'isDraft': True, 'description': '', 'publishedAt': '',
                 'releaseAssets': {'nodes': []}},
            ]},
        },
    },
}


class TestFetchSnapshot:
    """一括スナップショット取得 (GraphQL 1 回 + 従来経路フォールバック)."""

    def test_graphql_single_roundtrip(self, monkeypatch):
        import json as _json
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'graphql']:
                return _json.dumps(_GRAPHQL_SNAPSHOT)
            if args[0] == 'api' and 'collaborators' in args[1]:
                return '["yamada", "fujitaka"]'
            if args[0] == 'api' and '/commits?' in args[1]:
                return 'forksha-%s\n' % args[1].split('/')[4]
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        snap = reviews.fetch_snapshot({'repo': 'o/r'})
        # gh は GraphQL 1 回 + collaborators 1 回 + 分岐点 (提出ごと)。
        # 分岐点は並列のため順不同で比較する
        assert [c[:2] for c in calls[:2]] == [
            ['api', 'graphql'],
            ['api', 'repos/o/r/collaborators?per_page=100']]
        # 分岐点は「提出のいちばん古いコミットの親」= 本線を取り込む
        # マージが積まれても動かない値 (compare の merge-base は動く)
        assert sorted(c[1] for c in calls[2:]) == [
            'repos/o/r/pulls/21/commits?per_page=1',
            'repos/o/r/pulls/29/commits?per_page=1',
            'repos/o/r/pulls/33/commits?per_page=1']
        # 提出の検索クエリも同じ GraphQL 1 回で渡している (往復を増やさない)
        assert 'submissions=repo:o/r is:pr is:merged head:feature/' \
            in calls[0]
        assert snap['me'] == 'yamada'
        # ログイン名はこの 1 回でキャッシュされ、追加の gh 呼び出しなし
        assert reviews.current_user() == 'yamada'
        assert len(calls) == 5
        # 承認待ち一覧は list_pending と同じ形 (feature/ のみ)
        pr = snap['pending'][0]
        assert [p['number'] for p in snap['pending']] == [33]
        assert pr['author'] == 'fujitaka'
        assert pr['approved'] == ['yamada']
        # 説明文 (PR 本文) が同乗している (差分表示のクリック時往復ゼロ用)
        assert pr['body'] == '## 変更ファイルの説明\n- s.py — 断面算定\n'
        assert pr['checks'] == 'success'
        assert pr['conflicting'] is False
        assert pr['feedback'][0] == {
            'tag': 'v1.1-beta.1', 'name': '山田太郎', 'date': '2026-08-05',
            'text': '良い感じ', 'author': 'yamada', 'comment_id': '987'}
        # リリース一覧は fetch_releases と同じ形 (draft は除外)
        assert snap['releases'] == [
            {'tag': 'v1.1-beta.1', 'name': 'v1.1-beta.1',
             'prerelease': True, 'notes': '提出 #33 の検証通過版です。',
             'published_at': '2026-08-05',
             'published_at_full': '2026-08-05T00:00:00Z',
             'tag_sha': 'tagsha-beta1',
             # タグのコミットに紐づく「提出」の番号 (管理者 PR #30 は
             # 提出ではないので数えず、feature/ の #29 を採る)
             'pr_number': 29,
             'assets': [{'name': 'mgtkit.zip', 'url': 'http://x/z'}]}]
        # 済み提出は feature/ ブランチのみ・図に必要な要約だけ。
        # 直近の取り込み (#29) と検索で拾った古い提出 (#21) の両方が入り、
        # 両方に出てくる #29 は 1 件にまとまる
        assert snap['merged'] == [
            {'number': 29, 'title': '合成梁の検討を追加',
             'author': 'yamada', 'created_at': '2026-08-01',
             'created_at_full': '2026-08-01T09:00:00Z',
             'merged_at': '2026-08-04',
             'merged_at_full': '2026-08-04T10:00:00Z',
             'head_sha': 'headsha29',
             'base_version': 'v1.3', 'base_commit': 'c13',
             'fork_sha': 'forksha-29', 'fork_kind': 'first-parent'},
            {'number': 21, 'title': '木材の断面性能を追加',
             'author': 'fujitaka', 'created_at': '2026-07-20',
             'created_at_full': '2026-07-20T09:00:00Z',
             'merged_at': '2026-07-25',
             'merged_at_full': '2026-07-25T10:00:00Z',
             'head_sha': 'headsha21',
             'base_version': '', 'base_commit': '',
             'fork_sha': 'forksha-21', 'fork_kind': 'first-parent'}]
        # 承認待ちにも提出日が入る (図の帯の左端に使う)
        assert 'created_at' in pr
        # 分岐点コミットが付く (履歴図の基点の事実)
        assert pr['fork_sha'] == 'forksha-33'

    def test_known_forks_skip_refetch(self, monkeypatch):
        import json as _json
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'graphql']:
                return _json.dumps(_GRAPHQL_SNAPSHOT)
            if args[0] == 'api' and 'collaborators' in args[1]:
                return '["yamada", "fujitaka"]'
            if args[0] == 'api' and '/commits' in args[1]:
                raise AssertionError('既知の分岐点を取り直している')
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        snap = reviews.fetch_snapshot(
            {'repo': 'o/r'},
            known_forks={'33:headsha33': 'memo-33',
                         '29:headsha29': 'memo-29',
                         '21:headsha21': 'memo-21'})
        assert snap['pending'][0]['fork_sha'] == 'memo-33'
        assert snap['merged'][0]['fork_sha'] == 'memo-29'
        assert snap['merged'][1]['fork_sha'] == 'memo-21'

    def test_falls_back_to_rest_on_graphql_error(self, monkeypatch):
        import json as _json
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'graphql']:
                raise reviews.ghcli.GhError('通信エラー')
            if args[:2] == ['pr', 'list']:
                return _json.dumps([
                    {'number': 33, 'title': '組立断面', 'url': 'u',
                     'author': {'login': 'fujitaka'},
                     'headRefName': 'feature/fujitaka-20260808-1',
                     'reviews': [], 'statusCheckRollup': [],
                     'mergeable': 'MERGEABLE', 'comments': []}])
            if args[:2] == ['api', 'user']:
                return 'yamada\n'
            if args[0] == 'api' and 'collaborators' in args[1]:
                return '[]'
            if args[0] == 'api' and 'releases' in args[1]:
                return '[]'
            if args[0] == 'api' and 'matching-refs' in args[1]:
                return '[]'
            if args[0] == 'api' and '/commits' in args[1]:
                return 'forksha-33\n'
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        progress = []
        snap = reviews.fetch_snapshot({'repo': 'o/r'},
                                      on_progress=progress.append)
        assert snap['me'] == 'yamada'
        assert [p['number'] for p in snap['pending']] == [33]
        assert snap['releases'] == []
        # 進行状況が言語化される (最初の取得 → 方法を変えて再取得)
        assert len(progress) == 2
        assert '確認しています' in progress[0]
        assert '方法を変えて' in progress[1]

    def test_falls_back_on_unexpected_shape(self, monkeypatch):
        import json as _json

        def fake(args, timeout=60):
            if args[:2] == ['api', 'graphql']:
                return _json.dumps({'data': None})  # 想定外の応答
            if args[:2] == ['pr', 'list']:
                return '[]'
            if args[:2] == ['api', 'user']:
                return 'yamada\n'
            if args[0] == 'api':
                return '[]'
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        snap = reviews.fetch_snapshot({'repo': 'o/r'})
        assert snap == {'pending': [], 'releases': [], 'me': 'yamada',
                        'merged': []}


class TestListMerged:
    """取り込み済みの提出一覧 (過去の更新ログの図の提出者・帯の元データ).

    提出 (feature/) 以外の PR が大量にあるリポジトリでも、古い提出が
    「直近の取り込み n 件」から押し出されて消えないこと。
    """

    _OLD = {'number': 31, 'title': '二丁溝形鋼の対応',
            'author': {'login': 'fujitaka'},
            'headRefName': 'feature/fujitaka-20260807-1',
            'headRefOid': 'headsha31',
            'createdAt': '2026-08-07T10:31:32Z',
            'mergedAt': '2026-08-14T07:17:33Z'}

    def _fake(self, calls, search_result):
        import json as _json

        def fake(args, timeout=60):
            calls.append(args)
            if '--search' in args:
                if isinstance(search_result, Exception):
                    raise search_result
                return _json.dumps(search_result)
            # 直近の取り込みは提出以外の PR で埋まっている
            return _json.dumps([
                {'number': 100 + i, 'title': 'マネージャー修正',
                 'author': {'login': 't'},
                 'headRefName': 'claude/app-manager-x',
                 'headRefOid': 'sha%d' % i,
                 'createdAt': '2026-08-16T00:00:00Z',
                 'mergedAt': '2026-08-16T01:00:00Z'} for i in range(40)])
        return fake

    def test_old_submission_survives_recent_prs(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            self._fake(calls, [self._OLD]))
        merged = reviews.list_merged({'repo': 'o/r'})
        assert [m['number'] for m in merged] == [31]
        assert merged[0]['author'] == 'fujitaka'
        assert merged[0]['merged_at'] == '2026-08-14'
        # 直近の取り込みと、ブランチ名で絞った検索の 2 本立て
        assert ['--search', 'head:feature/'] == calls[1][-2:]

    def test_search_failure_keeps_recent(self, monkeypatch):
        calls = []
        monkeypatch.setattr(
            reviews.ghcli, 'run_gh',
            self._fake(calls, reviews.ghcli.GhError('検索できません')))
        # 検索が使えなくても図は描ける (古い提出だけが出ない)
        assert reviews.list_merged({'repo': 'o/r'}) == []


class TestRejectedFinal:
    """却下が必要数そろった提出の判定と確定時刻."""

    def test_rejected_since(self):
        summary = {'rejected': [
            {'name': 'a', 'comment': '', 'at': '2026-08-11T00:00:00Z'},
            {'name': 'b', 'comment': '', 'at': '2026-08-10T00:00:00Z'},
        ]}
        # 2 人目 (時刻順で後の方) の却下時刻が確定時刻
        assert reviews.rejected_since(summary, 2) == '2026-08-11T00:00:00Z'

    def test_not_final(self):
        summary = {'rejected': [{'name': 'a', 'comment': '', 'at': 'x'}]}
        assert reviews.rejected_since(summary, 2) is None

    def test_cleanup_days_default_and_config(self):
        assert reviews.rejected_cleanup_days({}) == 3
        assert reviews.rejected_cleanup_days(
            {'manager': {'rejected_cleanup_days': 7}}) == 7


class TestCancelMyReview:
    def _fake_gh(self, calls):
        import json as _json

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'user']:
                return 'yamada\n'
            if args[0] == 'api' and '/reviews?' in args[1]:
                return _json.dumps([
                    {'id': 10, 'user': {'login': 'yamada'},
                     'state': 'CHANGES_REQUESTED'},
                    {'id': 11, 'user': {'login': 'sato'},
                     'state': 'APPROVED'},
                    {'id': 12, 'user': {'login': 'yamada'},
                     'state': 'APPROVED'},
                ])
            return ''
        return fake

    def test_dismisses_own_latest_review(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reviews.ghcli, 'run_gh', self._fake_gh(calls))
        reviews.cancel_my_review(33, {'repo': 'o/r'})
        dismiss = calls[-1]
        assert dismiss[:3] == ['api', '-X', 'PUT']
        # 自分 (yamada) の最新レビュー id=12 を取り消す (他人の 11 ではない)
        assert dismiss[3] == 'repos/o/r/pulls/33/reviews/12/dismissals'

    def test_nothing_to_cancel(self, monkeypatch):
        import json as _json

        def fake(args, timeout=60):
            if args[:2] == ['api', 'user']:
                return 'yamada\n'
            if args[0] == 'api' and '/reviews?' in args[1]:
                return _json.dumps([
                    {'id': 11, 'user': {'login': 'sato'},
                     'state': 'APPROVED'}])
            return ''

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        with pytest.raises(reviews.ReviewError, match='取り消せる'):
            reviews.cancel_my_review(33, {'repo': 'o/r'})


class TestDeleteBetasFor:
    def test_deletes_only_matching_beta(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            lambda args, timeout=60: calls.append(args)
                            or '')
        monkeypatch.setattr(
            reviews.ghcli, 'fetch_releases',
            lambda repo, limit=30: [
                {'tag': 'v1.1-beta.2', 'prerelease': True,
                 'notes': '提出 #33 の検証通過版です。'},
                {'tag': 'v1.1-beta.1', 'prerelease': True,
                 'notes': '提出 #31 の検証通過版です。'},
                {'tag': 'v1.1', 'prerelease': False, 'notes': '#33'},
            ])
        reviews.delete_betas_for(33, {'repo': 'o/r'})
        deletes = [a for a in calls if a[:2] == ['release', 'delete']]
        assert [d[2] for d in deletes] == ['v1.1-beta.2']

    def test_fetch_failure_is_silent(self, monkeypatch):
        def boom(repo, limit=30):
            raise reviews.ghcli.GhError('通信エラー')
        monkeypatch.setattr(reviews.ghcli, 'fetch_releases', boom)
        reviews.delete_betas_for(33, {'repo': 'o/r'})  # 例外にならない


class TestResetAllReviews:
    def test_dismisses_latest_review_of_each_member(self, monkeypatch):
        import json as _json
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[0] == 'api' and '/reviews?' in args[1]:
                return _json.dumps([
                    {'id': 10, 'user': {'login': 'yamada'},
                     'state': 'CHANGES_REQUESTED'},
                    {'id': 11, 'user': {'login': 'yamada'},
                     'state': 'APPROVED'},
                    {'id': 12, 'user': {'login': 'sato'},
                     'state': 'APPROVED'},
                    {'id': 13, 'user': {'login': 'suzuki'},
                     'state': 'COMMENTED'},
                ])
            return ''

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        count = reviews.reset_all_reviews(33, {'repo': 'o/r'})
        assert count == 2
        dismissed = sorted(a[3] for a in calls if a[:3] == ['api', '-X',
                                                            'PUT'])
        # 各メンバーの最新レビューのみ (yamada は 11、sato は 12)
        assert dismissed == [
            'repos/o/r/pulls/33/reviews/11/dismissals',
            'repos/o/r/pulls/33/reviews/12/dismissals']

    def test_partial_failure_continues(self, monkeypatch):
        import json as _json

        def fake(args, timeout=60):
            if args[0] == 'api' and '/reviews?' in args[1]:
                return _json.dumps([
                    {'id': 11, 'user': {'login': 'yamada'},
                     'state': 'APPROVED'},
                    {'id': 12, 'user': {'login': 'sato'},
                     'state': 'APPROVED'},
                ])
            if '/reviews/11/' in (args[3] if len(args) > 3 else ''):
                raise reviews.ghcli.GhError('通信エラー')
            return ''

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        assert reviews.reset_all_reviews(33, {'repo': 'o/r'}) == 1


class TestWithdraw:
    """提出者本人による取り下げ (PR クローズ + ブランチ・β版の削除)."""

    def _fake_gh(self, calls, pr_author='fujitaka'):
        import json as _json

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'user']:
                return 'fujitaka\n'
            if args[:2] == ['pr', 'view']:
                return _json.dumps({'author': {'login': pr_author},
                                    'reviews': [], 'statusCheckRollup': [],
                                    'mergeable': 'MERGEABLE',
                                    'headRefName': 'feature/x',
                                    'title': 'x', 'body': '',
                                    'comments': []})
            return ''
        return fake

    def test_only_author_can_withdraw(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reviews.ghcli, 'run_gh',
                            self._fake_gh(calls, pr_author='yamada'))
        with pytest.raises(reviews.ReviewError, match='本人'):
            reviews.withdraw(33, '', {'repo': 'o/r'})
        assert not any(a[:2] == ['pr', 'close'] for a in calls)

    def test_closes_pr_and_deletes_beta(self, monkeypatch):
        calls = []
        monkeypatch.setattr(reviews.ghcli, 'run_gh', self._fake_gh(calls))
        monkeypatch.setattr(
            reviews.ghcli, 'fetch_releases',
            lambda repo, limit=30: [
                {'tag': 'v1.1-beta.2', 'prerelease': True,
                 'notes': '提出 #33 の検証通過版です。'},
                {'tag': 'v1.1-beta.1', 'prerelease': True,
                 'notes': '提出 #31 の検証通過版です。'},
            ])
        reviews.withdraw(33, '実装をやり直したい', {'repo': 'o/r'})
        comment = next(a for a in calls if a[:2] == ['pr', 'comment'])
        assert '取り下げ' in comment[comment.index('--body') + 1]
        close = next(a for a in calls if a[:2] == ['pr', 'close'])
        assert close[2] == '33' and '--delete-branch' in close
        # 対応するβ版 (v1.1-beta.2) だけが削除される
        deletes = [a for a in calls if a[:2] == ['release', 'delete']]
        assert [d[2] for d in deletes] == ['v1.1-beta.2']

    def test_beta_cleanup_failure_is_not_fatal(self, monkeypatch):
        calls = []

        def fake(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'user']:
                return 'fujitaka\n'
            if args[:2] == ['pr', 'view']:
                return json.dumps({'author': {'login': 'fujitaka'},
                                    'comments': []})
            if args[:2] == ['release', 'delete']:
                raise reviews.ghcli.GhError('通信エラー')
            return ''

        monkeypatch.setattr(reviews.ghcli, 'run_gh', fake)
        monkeypatch.setattr(
            reviews.ghcli, 'fetch_releases',
            lambda repo, limit=30: [
                {'tag': 'v1.1-beta.2', 'prerelease': True,
                 'notes': '提出 #33 の検証通過版です。'}])
        reviews.withdraw(33, '', {'repo': 'o/r'})  # 例外にならない
        assert any(a[:2] == ['pr', 'close'] for a in calls)


class TestParseFeedback:
    def test_extracts_feedback_comments_only(self):
        comments = [
            {'body': 'β版 v1.1-beta.2 のフィードバック (山田太郎):\n\n'
                     '検定比の表示が見やすくなった',
             'createdAt': '2026-08-05T12:34:56Z',
             'author': {'login': 'yamada'},
             'url': 'https://github.com/o/r/pull/12#issuecomment-987'},
            {'body': '検証に失敗したため自動修正を行いました。',
             'createdAt': '2026-08-05T13:00:00Z'},
        ]
        assert reviews.parse_feedback(comments) == [
            {'tag': 'v1.1-beta.2', 'name': '山田太郎',
             'date': '2026-08-05', 'text': '検定比の表示が見やすくなった',
             'author': 'yamada', 'comment_id': '987'}]

    def test_roundtrip_with_post_feedback_format(self):
        # feedback.post_feedback が組み立てる本文と同一形式を確実に拾う
        from manager import feedback as fb_mod
        rel = {'tag': 'v2.0-beta.1', 'notes': '提出 #34 の検証通過版です。'}
        body = fb_mod._comment_body(rel['tag'], '佐藤次郎',
                                    '複数行の\n感想も保持される')
        assert fb_mod.pr_number_from_release(rel) == 34
        fb = reviews.parse_feedback(
            [{'body': body, 'createdAt': '2026-08-06T00:00:00Z'}])
        assert fb == [{'tag': 'v2.0-beta.1', 'name': '佐藤次郎',
                       'date': '2026-08-06',
                       'text': '複数行の\n感想も保持される',
                       'author': '', 'comment_id': None}]

    def test_empty(self):
        assert reviews.parse_feedback(None) == []
        assert reviews.parse_feedback([]) == []


class TestReleaseRules:
    def _pr(self, **kw):
        pr = {'approved': ['a', 'b', 'c'], 'rejected': [],
              'checks': 'success', 'conflicting': False}
        pr.update(kw)
        return pr

    CFG = {'repo': 'o/r',
           'branch_protection': {'required_approvals': 3},
           'manager': {'admins': ['boss']}}

    def test_release_allowed_for_admin(self):
        assert reviews.can_release(self._pr(), self.CFG, me='boss')

    def test_not_admin(self):
        assert not reviews.can_release(self._pr(), self.CFG, me='member')

    def test_not_enough_approvals(self):
        assert not reviews.can_release(self._pr(approved=['a', 'b']),
                                       self.CFG, me='boss')

    def test_rejection_blocks(self):
        pr = self._pr(rejected=[{'name': 'x', 'comment': 'ng'}])
        assert not reviews.can_release(pr, self.CFG, me='boss')

    def test_failing_checks_block(self):
        assert not reviews.can_release(self._pr(checks='failure'),
                                       self.CFG, me='boss')

    def test_conflict_blocks(self):
        assert not reviews.can_release(self._pr(conflicting=True),
                                       self.CFG, me='boss')

    def test_empty_admins_means_everyone_can_release(self):
        # 管理者リストが空 (既定) = 必要数の承認がそろえば誰でもリリース可
        cfg = {'repo': 'o/r',
               'branch_protection': {'required_approvals': 3},
               'manager': {'admins': []}}
        assert reviews.admins(cfg) == []
        assert reviews.can_operate_release('anyone', cfg)
        assert reviews.can_release(self._pr(), cfg, me='member')

    def test_admins_unset_means_everyone(self):
        assert reviews.can_operate_release('anyone', {'repo': 'o/r'})


class TestNextStableVersion:
    def _patch(self, monkeypatch, releases):
        monkeypatch.setattr(reviews.ghcli, 'fetch_releases',
                            lambda repo, limit=30: releases)

    def test_increments_minor(self, monkeypatch):
        self._patch(monkeypatch, [
            {'tag': 'v1.3-beta.2', 'prerelease': True},
            {'tag': 'v1.2', 'prerelease': False},
            {'tag': 'v1.1', 'prerelease': False},
        ])
        assert reviews.next_stable_version({'repo': 'o/r'}) == 'v1.3'

    def test_no_releases(self, monkeypatch):
        self._patch(monkeypatch, [])
        assert reviews.next_stable_version({'repo': 'o/r'}) == 'v1.0'


class TestReleaseNotesFromPr:
    """リリースノートは提出時の PR 本文から機械抽出する (API 不使用)."""

    BODY = ('## 更新内容\n\n'
            '### 1. 組立断面への対応\n'
            '- 2C・2L 断面を読み込みから計算書まで扱えます。\n\n'
            '## ご利用にあたっての制限事項\n\n'
            '- 2L は等辺山形鋼のみ対応です。\n\n'
            '## 影響範囲\n\n- section.py ほか\n\n'
            '## 変更ファイルの説明\n\n- section.py — 読み込みの追加\n\n'
            '# 提出時の警告 (承認時に確認)\n- eval の使用')

    def test_reuses_user_facing_sections_only(self):
        notes = reviews.release_notes_from_pr(self.BODY, 'v1.2')
        assert notes.startswith('# mgtkit v1.2 リリースノート')
        assert '### 1. 組立断面への対応' in notes
        assert '## ご利用にあたっての制限事項' in notes
        assert '- 2L は等辺山形鋼のみ対応です。' in notes
        # レビュー担当者向けの節と提出時の警告は転載しない
        assert '影響範囲' not in notes
        assert '変更ファイルの説明' not in notes
        assert '提出時の警告' not in notes

    def test_limitations_none_is_omitted(self):
        body = ('## 更新内容\n\n- 出力の改善。\n\n'
                '## ご利用にあたっての制限事項\n\n- なし\n\n'
                '## 影響範囲\n\n- output.py')
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '- 出力の改善。' in notes
        assert '制限事項' not in notes

    def test_limitations_heading_variants(self):
        body = ('## 更新内容\n\n- 改善。\n\n'
                '## 制限事項\n\n- 大きなファイルは未対応です。')
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '## ご利用にあたっての制限事項' in notes
        assert '- 大きなファイルは未対応です。' in notes

    def test_crlf_body(self):
        body = ('## 更新内容\r\n\r\n- 改善。\r\n\r\n'
                '## 影響範囲\r\n\r\n- a.py')
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '- 改善。' in notes
        assert '影響範囲' not in notes

    def test_title_becomes_the_headline(self):
        # 提出のタイトルが先頭の見出しになる (起動タブの 1 行目)
        notes = reviews.release_notes_from_pr(
            self.BODY, 'v1.2', '組立断面 (2C・2L) に対応')
        assert notes.startswith('# 組立断面 (2C・2L) に対応\n')
        assert 'リリースノート' not in notes
        assert '### 1. 組立断面への対応' in notes

    def test_without_a_title_keeps_the_version_headline(self):
        # タイトルの無い古い提出は従来どおり版名の見出し
        notes = reviews.release_notes_from_pr(self.BODY, 'v1.2', '  ')
        assert notes.startswith('# mgtkit v1.2 リリースノート')

    def test_no_update_section_returns_none(self):
        # 様式に沿わない本文 (手書き等) は呼び出し側の定型文に任せる
        assert reviews.release_notes_from_pr('自由記述の本文', 'v1.2') is None
        assert reviews.release_notes_from_pr('', 'v1.2') is None
        assert reviews.release_notes_from_pr(None, 'v1.2') is None


def _git(args, cwd):
    subprocess.run(['git'] + args, cwd=cwd, check=True,
                   capture_output=True, text=True)


@pytest.fixture()
def conflict_env(tmp_path, monkeypatch):
    """main が先行して同一行を変更している衝突状態を作る."""
    origin = tmp_path / 'origin.git'
    _git(['init', '--bare', '-b', 'main', str(origin)], cwd=tmp_path)
    seed = tmp_path / 'seed'
    seed.mkdir()
    _git(['init', '-b', 'main', '.'], cwd=seed)
    (seed / 'app.py').write_text('value = 1\n')
    _git(['add', '-A'], cwd=seed)
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-m', 'base'], cwd=seed)
    # 提出ブランチ: value を 2 に
    _git(['checkout', '-b', 'feature/x-1'], cwd=seed)
    (seed / 'app.py').write_text('value = 2  # 提出者の変更\n')
    _git(['add', '-A'], cwd=seed)
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-m', 'feature'], cwd=seed)
    # main 先行: 同じ行を 3 に
    _git(['checkout', 'main'], cwd=seed)
    (seed / 'app.py').write_text('value = 3  # 最新版の変更\n')
    _git(['add', '-A'], cwd=seed)
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-m', 'main advance'], cwd=seed)
    _git(['remote', 'add', 'origin', str(origin)], cwd=seed)
    _git(['push', 'origin', 'main', 'feature/x-1'], cwd=seed)

    workrepo = tmp_path / 'workrepo'
    _git(['clone', str(origin), str(workrepo)], cwd=tmp_path)

    monkeypatch.setattr(conflicts, 'ensure_work_repo',
                        lambda slug, d: str(workrepo))
    monkeypatch.setattr(
        conflicts.ghcli, 'run_gh',
        lambda args, timeout=60: 'resolver\n'
        if args[:2] == ['api', 'user'] else (_ for _ in ()).throw(
            AssertionError('unexpected gh call: %r' % args)))
    monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
    return {'origin': str(origin), 'workrepo': str(workrepo)}


class TestConflicts:
    def test_analyze_detects_conflict(self, conflict_env):
        analysis = conflicts.analyze('feature/x-1', {})
        try:
            assert analysis['conflicted'] == ['app.py']
            assert not analysis['merged_clean']
            assert 'app.py' in analysis['explanation']
        finally:
            conflicts.abort(analysis)

    def test_resolve_theirs(self, conflict_env):
        analysis = conflicts.analyze('feature/x-1', {})
        summary = conflicts.resolve(analysis, 'theirs', {})
        assert '最新版を優先' in summary
        content = run_git(['show', 'origin/feature/x-1:app.py'],
                          cwd=conflict_env['workrepo'])
        assert 'value = 3' in content

    def test_resolve_ours(self, conflict_env):
        analysis = conflicts.analyze('feature/x-1', {})
        summary = conflicts.resolve(analysis, 'ours', {})
        assert 'あなたの変更を優先' in summary
        content = run_git(['show', 'origin/feature/x-1:app.py'],
                          cwd=conflict_env['workrepo'])
        assert 'value = 2' in content

    def test_analyze_gives_base_version_in_hunks(self, conflict_env):
        # diff3: 塊に分かれる前の元の版も入る (塊だけを渡すため)
        analysis = conflicts.analyze('feature/x-1', {})
        try:
            with open(os.path.join(conflict_env['workrepo'], 'app.py'),
                      encoding='utf-8', errors='replace') as f:
                text = f.read()
            assert '|||||||' in text and 'value = 1' in text
            assert analysis['both_blocked'] is None
        finally:
            conflicts.abort(analysis)

    def test_resolve_both_via_claude(self, conflict_env, monkeypatch):
        seen = {}

        def fake(hunks, policy):
            seen['hunks'] = hunks
            return {'summary': '両方の値を保持する形に統合',
                    'hunks': [{'id': 'app.py#1',
                               'resolved': 'value = 2\nlatest = 3\n'}]}
        monkeypatch.setattr(conflicts.claude_helper, 'generate_merge', fake)
        analysis = conflicts.analyze('feature/x-1', {})
        summary = conflicts.resolve(analysis, 'both', {})
        assert '統合' in summary
        # 渡すのは塊だけ (提出者・元の版・最新版)
        h, = seen['hunks']
        assert h['ours'].startswith('value = 2')
        assert h['base'] == 'value = 1\n'
        assert h['theirs'].startswith('value = 3')
        content = run_git(['show', 'origin/feature/x-1:app.py'],
                          cwd=conflict_env['workrepo'])
        assert content == 'value = 2\nlatest = 3\n'

    def test_resolve_both_without_key_aborts(self, conflict_env,
                                             monkeypatch):
        def no_key(hunks, policy):
            raise conflicts.claude_helper.ClaudeError(
                'Claude の API キーが登録されていません。', needs_key=True)
        monkeypatch.setattr(conflicts.claude_helper, 'generate_merge',
                            no_key)
        analysis = conflicts.analyze('feature/x-1', {})
        with pytest.raises(conflicts.ConflictError, match='API キー'):
            conflicts.resolve(analysis, 'both', {})
        # merge は取り消されている (作業ツリーが衝突状態のまま残らない)
        status = run_git(['status', '--porcelain'],
                         cwd=conflict_env['workrepo'])
        assert 'UU' not in status

    def test_cut_off_merge_says_too_large_not_api_key(self, conflict_env,
                                                      monkeypatch):
        # #218: 上限で切れたのに「API キーとネットワークを確認」と出ていた
        def cut(hunks, policy):
            raise conflicts.claude_helper.ClaudeError(
                '最新版と重なる変更が大きく、組み合わせが最後まで終わりません'
                'でした。',
                'stop_reason=max_tokens', too_large=True)
        monkeypatch.setattr(conflicts.claude_helper, 'generate_merge', cut)
        analysis = conflicts.analyze('feature/x-1', {})
        with pytest.raises(conflicts.ConflictError) as e:
            conflicts.resolve(analysis, 'both', {})
        assert 'API キー' not in str(e.value)
        assert '取り下げ' in str(e.value)

    def test_too_large_is_stopped_before_calling_claude(self, conflict_env,
                                                        monkeypatch):
        # 押しても切れると分かっているものは、料金を使う前に止める
        monkeypatch.setattr(conflicts, 'MERGE_BUDGET_TOKENS', 10)
        monkeypatch.setattr(
            conflicts.claude_helper, 'generate_merge',
            lambda *a: pytest.fail('Claude を呼んではいけない'))
        analysis = conflicts.analyze('feature/x-1', {})
        assert '大きさを超えて' in analysis['both_blocked']
        with pytest.raises(conflicts.ConflictError, match='取り下げ'):
            conflicts.resolve(analysis, 'both', {})

    @pytest.mark.parametrize('reply, words', [
        ({'summary': '', 'hunks': []}, '抜けて'),
        ({'summary': '', 'hunks': [{'id': 'app.py#1',
                                     'resolved': 'value = (2\n'}]},
         '書き間違い'),
        ({'summary': '', 'hunks': [{'id': 'app.py#1',
                                     'resolved': '<<<<<<< HEAD\nv = 2\n'}]},
         '未解決'),
    ])
    def test_bad_merge_reply_writes_nothing(self, conflict_env, monkeypatch,
                                            reply, words):
        monkeypatch.setattr(conflicts.claude_helper, 'generate_merge',
                            lambda hunks, policy: reply)
        analysis = conflicts.analyze('feature/x-1', {})
        with pytest.raises(conflicts.ConflictError, match=words):
            conflicts.resolve(analysis, 'both', {})
        content = run_git(['show', 'origin/feature/x-1:app.py'],
                          cwd=conflict_env['workrepo'])
        assert content.startswith('value = 2  #')   # 提出は元のまま


class TestMergeFacts:
    """方針ごとの図の材料 (conflicts.merge_facts)."""

    def test_facts_of_simple_conflict(self, conflict_env):
        analysis = conflicts.analyze('feature/x-1', {})
        try:
            f = analysis['facts']
            assert f['main_hits'] == ['main advance']
            assert f['main_other'] == 0
            assert f['hunks'] == 1
            assert f['places'] == [('app.py', 1, [])]
            assert 'app.py' in f['mine_files']     # 入る / 入らないの表の材料
            assert 'app.py' in f['main_files']
            assert f['base_tag']          # タグが無ければ元の版の短い番号
        finally:
            conflicts.abort(analysis)

    def test_short_title_puts_number_first(self):
        assert conflicts._short_title('RC柱の修正 (#215)') == '#215 RC柱の修正'
        assert conflicts._short_title('題だけ') == '題だけ'


def test_ours_takes_the_whole_file(tmp_path, monkeypatch):
    """「自分の機能を優先」は重なるファイルを丸ごと提出者の版にする.

    重ならない所の最新版の変更も消える (現状の動作を固定する。統合
    ダイアログの図と説明はこの動作どおりに描く)。
    """
    origin = tmp_path / 'origin.git'
    _git(['init', '--bare', '-b', 'main', str(origin)], cwd=tmp_path)
    seed = tmp_path / 'seed'
    seed.mkdir()
    _git(['init', '-b', 'main', '.'], cwd=seed)
    lines = ['a = 1\n'] + ['# pad\n'] * 10 + ['b = 1\n']
    (seed / 'm.py').write_text(''.join(lines))
    _git(['add', '-A'], cwd=seed)
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-m', 'base'], cwd=seed)
    _git(['checkout', '-b', 'feature/x-1'], cwd=seed)
    (seed / 'm.py').write_text(''.join(['a = 2\n'] + lines[1:]))
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-am', 'feature'], cwd=seed)
    _git(['checkout', 'main'], cwd=seed)
    (seed / 'm.py').write_text(''.join(['a = 3\n'] + lines[1:-1]
                                       + ['b = 3\n']))
    _git(['-c', 'user.name=t', '-c', 'user.email=t@e.com',
          'commit', '-am', 'main advance'], cwd=seed)
    _git(['remote', 'add', 'origin', str(origin)], cwd=seed)
    _git(['push', 'origin', 'main', 'feature/x-1'], cwd=seed)
    workrepo = tmp_path / 'workrepo'
    _git(['clone', str(origin), str(workrepo)], cwd=tmp_path)
    monkeypatch.setattr(conflicts, 'ensure_work_repo',
                        lambda slug, d: str(workrepo))
    monkeypatch.setattr(conflicts.ghcli, 'run_gh',
                        lambda args, timeout=60: 'resolver\n')
    monkeypatch.setattr(conflicts.claude_helper,
                        'generate_conflict_explanation', lambda f: '説明')
    analysis = conflicts.analyze('feature/x-1', {})
    conflicts.resolve(analysis, 'ours', {})
    content = run_git(['show', 'origin/feature/x-1:m.py'], cwd=str(workrepo))
    assert content.startswith('a = 2\n')
    assert content.endswith('b = 1\n')      # 重ならない b = 3 も消える


class TestConflictAfterKilledCheckout:
    """強制終了の残骸が残った作業クローンでも統合を始められること."""

    def test_analyze_recovers_from_residue(self, conflict_env):
        wr = conflict_env['workrepo']
        # チェックアウト中に落ちた残骸: index.lock + 未追跡扱いの半端なファイル
        _git(['rm', '--cached', 'app.py'], cwd=wr)
        with open(os.path.join(wr, 'app.py'), 'w', encoding='utf-8') as f:
            f.write('half checked out\n')
        open(os.path.join(wr, '.git', 'index.lock'), 'w').close()

        analysis = conflicts.analyze('feature/x-1', {})
        assert analysis['conflicted'] == ['app.py']   # 本来の衝突が見える
        conflicts.abort(analysis)



class TestMergeMethod:
    """作者を残す印 (<!-- mgtkit-merge rebase -->) のある提出だけ rebase で取り込む."""

    CFG = {'repo': 'o/r', 'branch_protection': {'required_approvals': 2},
           'manager': {'admins': ['boss']}}
    BASE = '<!-- mgtkit-base version=v1.9 commit=abc -->\n'

    def test_marker_selects_rebase(self):
        assert reviews.merge_method(
            self.BASE + reviews.MERGE_REBASE_MARKER + '\n## 更新内容\n') \
            == 'rebase'
        assert reviews.merge_method('<!--mgtkit-merge   rebase-->') == 'rebase'

    def test_without_marker_is_squash(self):
        assert reviews.merge_method(self.BASE + '## 更新内容\n- x') == 'squash'
        assert reviews.merge_method('') == 'squash'
        assert reviews.merge_method(None) == 'squash'
        # 文中で印の名前に触れただけ・別の値は印と見なさない
        assert reviews.merge_method('mgtkit-merge rebase') == 'squash'
        assert reviews.merge_method('<!-- mgtkit-merge squash -->') == 'squash'

    # ---- release() ----------------------------------------------------
    @pytest.fixture
    def gh(self, monkeypatch):
        calls = []
        state = {'merge_commits': '', 'merge_fails': False}

        def run_gh(args, timeout=60):
            calls.append(list(args))
            if args[:2] == ['pr', 'merge'] and state['merge_fails']:
                raise reviews.ghcli.GhError('取り込めませんでした')
            if args[:2] == ['api', '--paginate']:
                return state['merge_commits']
            return ''
        monkeypatch.setattr(reviews.ghcli, 'run_gh', run_gh)
        monkeypatch.setattr(reviews, 'collaborators', lambda config=None: None)
        monkeypatch.setattr(reviews, 'current_user', lambda: 'boss')
        monkeypatch.setattr(reviews, 'ensure_branch_current',
                            lambda *a, **k: None)
        monkeypatch.setattr(reviews, 'next_stable_version',
                            lambda config=None: 'v2.0')
        monkeypatch.setattr(reviews, 'delete_betas_for',
                            lambda *a, **k: None)
        return calls, state

    def _detail(self, monkeypatch, body):
        monkeypatch.setattr(reviews, '_pr_detail', lambda n, config=None: {
            'reviews': [{'author': {'login': 'a'}, 'state': 'APPROVED'},
                        {'author': {'login': 'b'}, 'state': 'APPROVED'}],
            'body': body, 'title': '新しいタブ: RCスラブの検討書'})

    @staticmethod
    def _merges(calls):
        return [c for c in calls if c[:2] == ['pr', 'merge']]

    @staticmethod
    def _workflow_runs(calls):
        return [c for c in calls if c[:2] == ['workflow', 'run']]

    def test_release_without_marker_squashes(self, monkeypatch, gh):
        calls, _ = gh
        self._detail(monkeypatch, self.BASE + '## 更新内容\n\n- x\n')
        reviews.release(7, self.CFG)
        assert self._merges(calls) == [
            ['pr', 'merge', '7', '--repo', 'o/r', '--squash']]
        assert len(self._workflow_runs(calls)) == 1

    def test_release_with_marker_rebases(self, monkeypatch, gh):
        calls, _ = gh
        self._detail(monkeypatch, self.BASE + reviews.MERGE_REBASE_MARKER
                     + '\n## 更新内容\n\n- x\n')
        msgs = []
        result = reviews.release(7, self.CFG, on_progress=msgs.append)
        assert self._merges(calls) == [
            ['pr', 'merge', '7', '--repo', 'o/r', '--rebase']]
        # 合流の記録が無いかを先に確かめている
        assert any(c[:2] == ['api', '--paginate']
                   and c[2] == 'repos/o/r/pulls/7/commits?per_page=100'
                   for c in calls)
        assert len(self._workflow_runs(calls)) == 1
        assert result['version'] == 'v2.0'
        assert any('作者を残したまま' in m for m in msgs)

    def test_marker_with_merge_commit_stops_without_squash(
            self, monkeypatch, gh):
        calls, state = gh
        state['merge_commits'] = 'deadbeef\n'
        self._detail(monkeypatch, reviews.MERGE_REBASE_MARKER)
        with pytest.raises(reviews.ReviewError) as e:
            reviews.release(7, self.CFG)
        assert '1 つにまとめる取り込み方には切り替えず' in str(e.value)
        assert self._merges(calls) == []          # squash にも落ちない
        assert self._workflow_runs(calls) == []   # 版も出さない

    def test_marker_rebase_refused_stops_without_squash(
            self, monkeypatch, gh):
        calls, state = gh
        state['merge_fails'] = True
        self._detail(monkeypatch, reviews.MERGE_REBASE_MARKER)
        with pytest.raises(reviews.ReviewError) as e:
            reviews.release(7, self.CFG)
        assert '切り替えず' in str(e.value)
        assert self._merges(calls) == [
            ['pr', 'merge', '7', '--repo', 'o/r', '--rebase']]
        assert self._workflow_runs(calls) == []

    # ---- ensure_branch_current (古い提出を最新版に追いつかせる) ----------
    @pytest.fixture
    def behind(self, monkeypatch):
        calls = []
        state = {'body': '', 'fail_graphql': False}

        def run_gh(args, timeout=60):
            calls.append(list(args))
            if args[:2] == ['pr', 'view']:
                return json.dumps({'mergeStateStatus': 'BEHIND',
                                    'body': state['body'],
                                    'id': 'PR_node7', 'headRefOid': 'h7'})
            if args[:2] == ['api', 'graphql'] and state['fail_graphql']:
                raise reviews.ghcli.GhError('ぶつかりました')
            return ''
        monkeypatch.setattr(reviews.ghcli, 'run_gh', run_gh)
        monkeypatch.setattr(reviews.time, 'sleep', lambda s: None)
        monkeypatch.setattr(reviews, '_pr_detail', lambda n, config=None: {
            'statusCheckRollup': [{'conclusion': 'SUCCESS'}]})
        return calls, state

    def test_behind_without_marker_uses_update_branch(self, behind):
        calls, _ = behind
        reviews.ensure_branch_current(7, self.CFG)
        assert ['api', '-X', 'PUT', 'repos/o/r/pulls/7/update-branch'] in calls
        assert not any(c[:2] == ['api', 'graphql'] for c in calls)

    def test_behind_with_marker_is_rebased_not_merged(self, behind):
        calls, state = behind
        state['body'] = reviews.MERGE_REBASE_MARKER
        reviews.ensure_branch_current(7, self.CFG)
        gql = [c for c in calls if c[:2] == ['api', 'graphql']]
        assert len(gql) == 1
        assert 'updateMethod: REBASE' in gql[0][3]
        assert 'id=PR_node7' in gql[0] and 'oid=h7' in gql[0]
        assert not any('update-branch' in ' '.join(c) for c in calls)

    def test_behind_with_marker_rebase_failure_stops(self, behind):
        calls, state = behind
        state['body'] = reviews.MERGE_REBASE_MARKER
        state['fail_graphql'] = True
        with pytest.raises(reviews.ReviewError) as e:
            reviews.ensure_branch_current(7, self.CFG)
        assert '載せ直せませんでした' in str(e.value)
        assert not any('update-branch' in ' '.join(c) for c in calls)
