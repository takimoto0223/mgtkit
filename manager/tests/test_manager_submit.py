"""manager/submit.py (提出パイプライン) のテスト。

ローカルの bare リポジトリを origin に見立てて git 操作を実際に行い、
gh CLI (ユーザー名取得・PR 作成) はモックする。
"""
import datetime
import json
import os
import re
import subprocess
import zipfile

import pytest

from pathlib import Path

from manager import claude_helper, reviews, submit, versions
from manager.gitcli import GitError, run_git

ROOT = Path(__file__).resolve().parents[2]


def _git(args, cwd):
    subprocess.run(['git'] + args, cwd=cwd, check=True,
                   capture_output=True, text=True)


BASE_FILES = {
    'app.py': 'print("app v1")\n',
    'util.py': 'def f():\n    return 1\n',
    'data/x.json': '{"a": 1}\n',
    'requirements.txt': 'flask==3.1.3\n',
    'tests/test_x.py': 'def test():\n    pass\n',   # 配布対象外 (開発用)
    'docs/spec.md': '# spec\n',                      # 配布対象外
}


@pytest.fixture()
def repo_env(tmp_path):
    """bare origin + 作業クローン + 基点コミット SHA を用意する."""
    origin = tmp_path / 'origin.git'
    _git(['init', '--bare', '-b', 'main', str(origin)], cwd=tmp_path)

    seed = tmp_path / 'seed'
    seed.mkdir()
    _git(['init', '-b', 'main', '.'], cwd=seed)
    for rel, content in BASE_FILES.items():
        p = seed / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding='utf-8')
    _git(['add', '-A'], cwd=seed)
    _git(['-c', 'user.name=t', '-c', 'user.email=t@example.com',
          'commit', '-m', 'base'], cwd=seed)
    base_sha = subprocess.run(
        ['git', 'rev-parse', 'HEAD'], cwd=seed, check=True,
        capture_output=True, text=True).stdout.strip()
    _git(['remote', 'add', 'origin', str(origin)], cwd=seed)
    _git(['push', 'origin', 'main'], cwd=seed)

    workrepo = tmp_path / 'workrepo'
    _git(['clone', str(origin), str(workrepo)], cwd=tmp_path)
    return {'origin': str(origin), 'workrepo': str(workrepo),
            'base_sha': base_sha, 'tmp': tmp_path}


def _make_zip(tmp_path, files, name='submission.zip'):
    zpath = tmp_path / name
    with zipfile.ZipFile(zpath, 'w') as zf:
        for rel, content in files.items():
            zf.writestr(rel, content)
    return str(zpath)


def _dist_files(base_sha, **overrides):
    """基点の配布相当ファイル一式 + version.json に上書きを適用."""
    files = {rel: content for rel, content in BASE_FILES.items()
             if not rel.startswith(('tests/', 'docs/'))}
    files['version.json'] = json.dumps(
        {'version': 'v1.0', 'commit': base_sha,
         'distributed_at': '2026-08-06'})
    for rel, content in overrides.items():
        if content is None:
            files.pop(rel, None)
        else:
            files[rel] = content
    return files


class TestInspectZip:
    def test_missing_version_json_rejected(self, tmp_path):
        z = _make_zip(tmp_path, {'app.py': 'x'})
        with pytest.raises(submit.SubmitError, match='version.json'):
            submit.inspect_zip(z)

    def test_missing_commit_rejected(self, tmp_path):
        z = _make_zip(tmp_path, {
            'app.py': 'x',
            'version.json': '{"version": "v1.0"}'})
        with pytest.raises(submit.SubmitError, match='基点'):
            submit.inspect_zip(z)

    def test_reads_base_info(self, tmp_path):
        z = _make_zip(tmp_path, {
            'app.py': 'x',
            'version.json':
                '{"version": "v1.2", "commit": "abc123"}'})
        prep = submit.inspect_zip(z)
        try:
            assert prep['base_version'] == 'v1.2'
            assert prep['base_commit'] == 'abc123'
        finally:
            submit.cleanup(prep)


class TestComputeChanges:
    def test_classification(self, repo_env, tmp_path):
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'],
            **{'app.py': 'print("app v2")\n',      # 変更
               'new_feature.py': 'print("new")\n',  # 追加
               'util.py': None}))                   # 削除
        prep = submit.inspect_zip(z)
        try:
            ch = submit.compute_changes(
                repo_env['workrepo'], repo_env['base_sha'],
                prep['extract_dir'])
            assert ch['added'] == ['new_feature.py']
            assert ch['modified'] == ['app.py']
            assert ch['deleted'] == ['util.py']
            assert 'data/x.json' in ch['unchanged']
            # 開発用ファイル (tests/, docs/) は ZIP に無くても削除扱いしない
            assert not any(d.startswith(('tests/', 'docs/'))
                           for d in ch['deleted'])
        finally:
            submit.cleanup(prep)

    def test_dev_files_are_out_of_dist_scope(self):
        # アプリマネージャーの開発メモ等は配布・提出の対象外
        assert not submit._is_dist_scope('CLAUDE.md')
        assert not submit._is_dist_scope('.gitattributes')
        assert not submit._is_dist_scope('manager/main.py')
        assert submit._is_dist_scope('README.md')
        assert submit._is_dist_scope('起動.bat')
        # 管理者向けの CLAUDE.md・スキル (.claude/) も対象外
        assert not submit._is_dist_scope('.claude/CLAUDE.md')
        assert not submit._is_dist_scope('.claude/skills/ui-review-loop/SKILL.md')

    def test_release_zip_exclusions_are_out_of_dist_scope(self):
        # 配布 ZIP (release.yml) から外すものは、提出の差分でも対象外に
        # しておく。ずれると、ZIP に無いだけのファイルが「削除」に見える
        text = (ROOT / '.github' / 'workflows' / 'release.yml').read_text(
            encoding='utf-8')
        block = text[text.index('zip -r'):]
        block = block[:block.index('\n\n')]
        pats = re.findall(r"-x '([^']+)'", block)
        assert pats, 'release.yml の zip の除外が読めない'
        for pat in pats:
            rel = pat[:-1] + 'x.txt' if pat.endswith('/*') else pat
            assert not submit._is_dist_scope(rel), pat

    def test_settings_json_is_always_excluded(self, repo_env, tmp_path):
        # マネージャーの個人設定 (API キー入り) が ZIP に紛れても提出されない
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'],
            **{'settings.json':
               '{"name": "x", "anthropic_api_key": "sk-ant-xxxx"}'}))
        prep = submit.inspect_zip(z)
        try:
            ch = submit.compute_changes(
                repo_env['workrepo'], repo_env['base_sha'],
                prep['extract_dir'])
            assert 'settings.json' not in ch['added']
            assert 'settings.json' not in ch['modified']
        finally:
            submit.cleanup(prep)

    def test_junk_dirs_are_excluded(self, repo_env, tmp_path):
        # 計算結果 (mgtkit_out) や .git 等が丸ごと ZIP に入っても差分にしない
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'],
            **{'mgtkit_out/result.csv': 'a,b\n',
               'sub/mgtkit_out/fig.dxf': '0\n',
               '.git/config': '[core]\n',
               'stash/20260812-100000/app.py': 'old\n',
               '__pycache__/app.cpython-311.pyc': 'xx'}))
        prep = submit.inspect_zip(z)
        try:
            ch = submit.compute_changes(
                repo_env['workrepo'], repo_env['base_sha'],
                prep['extract_dir'])
            assert ch['added'] == []
            assert ch['modified'] == []
        finally:
            submit.cleanup(prep)

    def test_unknown_base_commit_rejected(self, repo_env, tmp_path):
        z = _make_zip(tmp_path, {
            'app.py': 'x',
            'version.json':
                '{"version": "v1.0", "commit": "%s"}' % ('0' * 40)})
        prep = submit.inspect_zip(z)
        try:
            with pytest.raises(submit.SubmitError,
                               match='配布された版のどれとも一致しません'):
                submit.compute_changes(
                    repo_env['workrepo'], '0' * 40, prep['extract_dir'])
        finally:
            submit.cleanup(prep)


class TestFilterUnsupported:
    """実行ファイル・PDF などはエラーにせず差分から除外する."""

    def test_blocked_and_unexpected_are_skipped(self):
        changes = {'added': ['tool.exe', 'feature.py'],
                   'modified': ['readme/manual.pdf', 'app.py'],
                   'deleted': ['起動.bat'], 'unchanged': []}
        skipped = submit.filter_unsupported(changes, {})
        assert skipped == sorted(['tool.exe', 'readme/manual.pdf',
                                  '起動.bat'])
        assert changes['added'] == ['feature.py']
        assert changes['modified'] == ['app.py']
        assert changes['deleted'] == []

    def test_no_extension_is_kept(self):
        changes = {'added': ['LICENSE'], 'modified': [], 'deleted': [],
                   'unchanged': []}
        assert submit.filter_unsupported(changes, {}) == []
        assert changes['added'] == ['LICENSE']

    def test_only_skipped_changes_is_friendly_error(self, tmp_path,
                                                    monkeypatch):
        # 変更が対象外の種類だけなら、その旨を伝えるエラーになる
        monkeypatch.setattr(submit, 'inspect_zip', lambda p: {
            'tmp': str(tmp_path), 'extract_dir': str(tmp_path),
            'base_version': 'v1', 'base_commit': 'abc'})
        monkeypatch.setattr(submit, 'compute_changes',
                            lambda w, c, e: {'added': [], 'deleted': [],
                                             'modified': ['manual.pdf'],
                                             'unchanged': []})
        with pytest.raises(submit.SubmitError, match='提出対象外の種類'):
            submit.prepare_submission('x.zip', {}, workrepo='wr')


class TestSafetyCheck:
    def _check(self, tmp_path, files, changes=None):
        d = tmp_path / 'extract'
        d.mkdir(exist_ok=True)
        for rel, content in files.items():
            p = d / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode() if isinstance(content, str) else content
            p.write_bytes(data)
        changes = changes or {'added': list(files), 'modified': [],
                              'deleted': [], 'unchanged': []}
        return submit.safety_check(changes, str(d), {})

    def test_clean_python_file_passes(self, tmp_path):
        result = self._check(tmp_path, {'feature.py': 'def g():\n    pass\n'})
        assert result['blockers'] == []
        assert result['warnings'] == []

    def test_secret_warning(self, tmp_path):
        result = self._check(
            tmp_path, {'config.py': 'api_key = "abcdefghijklmnop"\n'})
        assert any('パスワード様' in w or 'キー' in w
                   for w in result['warnings'])

    def test_api_key_is_blocked_not_warned(self, tmp_path):
        # sk-ant- キーの誤提出は警告でなく即ブロック (流出防止)
        result = self._check(
            tmp_path,
            {'helper.py': 'KEY = "sk-ant-api03-abcdefghijklmnop123"\n'})
        assert any('Claude API キー' in b for b in result['blockers'])

    def test_requirements_change_warned(self, tmp_path):
        result = self._check(tmp_path,
                             {'requirements.txt': 'flask==3.1.3\nrich==1.0\n'})
        assert any('requirements.txt' in w for w in result['warnings'])

    def test_size_limit(self, tmp_path):
        result = self._check(tmp_path, {'big.py': 'x' * 1024})
        assert result['blockers'] == []
        d = tmp_path / 'extract'
        changes = {'added': ['big.py'], 'modified': [], 'deleted': [],
                   'unchanged': []}
        out = submit.safety_check(changes, str(d),
                                  {'manager': {'max_upload_mb': 0.0001}})
        assert any('合計サイズ' in b for b in out['blockers'])


class TestFullFlow:
    @pytest.fixture()
    def gh_mock(self, monkeypatch):
        calls = []

        def fake_run_gh(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'user']:
                return 'testuser\n'
            if args[:2] == ['pr', 'create']:
                return 'https://github.com/o/r/pull/99\n'
            if args[:2] == ['pr', 'edit']:
                return ''
            if args[:2] == ['pr', 'list']:
                return 'https://github.com/o/r/pull/99\n'
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(submit.ghcli, 'run_gh', fake_run_gh)
        # Claude 生成はネットワークを使わないようフォールバックへ固定
        monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
        return calls

    def test_submit_end_to_end(self, repo_env, tmp_path, gh_mock):
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'],
            **{'app.py': 'print("app v2")\n',
               'new_feature.py': 'print("new")\n',
               'util.py': None,        # 意図的削除にする
               'data/x.json': None}))  # 入れ忘れにする
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        assert prep['safety']['blockers'] == []
        assert set(prep['changes']['deleted']) == {'util.py', 'data/x.json'}

        result = submit.finalize_submission(
            prep, ['util.py'], 'テスト提出\n\n- 機能追加', {})

        today = datetime.date.today().strftime('%Y%m%d')
        assert result['branch'] == 'feature/testuser-%s-1' % today
        assert result['pr_url'].endswith('/pull/99')

        # origin へ push されていること
        heads = run_git(['ls-remote', '--heads', repo_env['origin']])
        assert result['branch'] in heads

        # ブランチ内容: 変更反映 / 意図的削除は消え / 入れ忘れは維持
        workrepo = repo_env['workrepo']
        tree = run_git(['ls-tree', '-r', '--name-only', result['branch']],
                       cwd=workrepo).splitlines()
        assert 'new_feature.py' in tree
        assert 'util.py' not in tree
        assert 'data/x.json' in tree
        content = run_git(['show', '%s:app.py' % result['branch']],
                          cwd=workrepo)
        assert 'app v2' in content
        # 開発用ファイルは基点のまま維持される
        assert 'tests/test_x.py' in tree

    def test_pr_body_records_the_base_version(self, repo_env, tmp_path,
                                              gh_mock):
        """提出時に「提出者が取得した版」を PR 本文へ機械可読で残す.

        過去の更新ログの図はこれを読む (git や日時からの推定ではなく)。
        """
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        submit.finalize_submission(prep, [], 'msg', {})

        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        body = create[create.index('--body') + 1]
        base = versions.base_from_body(body)
        assert base == {'version': 'v1.0',
                        'commit': repo_env['base_sha']}
        # 印は本文の先頭 (リリースノートの節の抽出を邪魔しない)
        assert body.startswith('<!-- mgtkit-base ')
        assert '## 更新内容' in body

    def test_resubmission_keeps_the_base_record(self, repo_env, tmp_path,
                                                gh_mock):
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        first = submit.finalize_submission(prep, [], 'msg', {})
        z2 = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v3")\n'}),
            name='again.zip')
        prep2 = submit.prepare_submission(z2, {}, repo_env['workrepo'])
        submit.finalize_submission(prep2, [], 'msg2', {},
                                   existing_branch=first['branch'])
        edit = [c for c in gh_mock if c[:2] == ['pr', 'edit']][-1]
        body = edit[edit.index('--body') + 1]
        assert versions.base_from_body(body)['version'] == 'v1.0'

    def test_sequence_number_increments(self, repo_env, tmp_path, gh_mock):
        today = datetime.date.today().strftime('%Y%m%d')
        for expected_seq in (1, 2):
            z = _make_zip(tmp_path, _dist_files(
                repo_env['base_sha'],
                **{'app.py': 'print("rev %d")\n' % expected_seq}),
                name='s%d.zip' % expected_seq)
            prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
            result = submit.finalize_submission(prep, [], 'msg', {})
            assert result['branch'] == (
                'feature/testuser-%s-%d' % (today, expected_seq))

    def test_resubmission_updates_pr_body(self, repo_env, tmp_path,
                                          gh_mock):
        # 初回提出でブランチを作る
        z1 = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("app v2")\n'}),
            name='first.zip')
        prep = submit.prepare_submission(z1, {}, repo_env['workrepo'])
        first = submit.finalize_submission(prep, [], 'msg', {})

        # 同じブランチへ修正版を積むと、新規 PR は作らず本文を更新する
        z2 = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("app v3")\n'}),
            name='second.zip')
        prep2 = submit.prepare_submission(z2, {}, repo_env['workrepo'])
        gh_mock.clear()
        result = submit.finalize_submission(
            prep2, [], 'msg2', {}, existing_branch=first['branch'])

        assert result['branch'] == first['branch']
        edits = [c for c in gh_mock if c[:2] == ['pr', 'edit']]
        assert len(edits) == 1
        assert first['branch'] in edits[0]
        assert '--body' in edits[0]
        assert not any(c[:2] == ['pr', 'create'] for c in gh_mock)

    def test_no_changes_rejected(self, repo_env, tmp_path, gh_mock):
        z = _make_zip(tmp_path, _dist_files(repo_env['base_sha']))
        with pytest.raises(submit.SubmitError, match='変更された'):
            submit.prepare_submission(z, {}, repo_env['workrepo'])

    def test_without_use_ai_claude_is_never_called(self, repo_env, tmp_path,
                                                   gh_mock, monkeypatch):
        # 本人が選ばない限り API 使用料が発生しないこと (空欄提出)
        def boom(*a, **k):
            raise AssertionError('use_ai=False で Claude が呼ばれた')
        monkeypatch.setattr(submit.claude_helper,
                            'generate_commit_message', boom)
        monkeypatch.setattr(submit.claude_helper, 'generate_pr_body', boom)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        result = submit.finalize_submission(prep, [], '', {})
        assert result['commit_message'] == 'v1.0 を基点とした機能追加の提出'
        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        body = create[create.index('--body') + 1]
        assert '## 更新内容' not in body  # 空欄のまま提出

    def test_reviewed_text_goes_into_pr(self, repo_env, tmp_path, gh_mock,
                                        monkeypatch):
        # 自動作成の結果を提出者が手直しすると、その文章が PR 本文に入る
        _fake_ai(monkeypatch)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        seen = []

        def review(title, update, limits):
            seen.append((title, update, limits))
            return ('手で直したタイトル', '- 手で直した更新内容',
                    '- 手で直した制限事項')

        submit.finalize_submission(prep, [], '', {}, use_ai=True,
                                   on_review=review)
        assert seen == [('二丁山形鋼の断面算定に対応',
                         '- 二丁山形鋼の断面算定に対応', '- 等辺のみ対応')]
        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        body = create[create.index('--body') + 1]
        assert '- 手で直した更新内容' in body
        assert '- 二丁山形鋼の断面算定に対応' not in body

    def test_reviewed_title_becomes_the_pr_title(self, repo_env, tmp_path,
                                                 gh_mock, monkeypatch):
        # 手直ししたタイトルが PR の見出しとコミットメッセージになる
        _fake_ai(monkeypatch)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        result = submit.finalize_submission(
            prep, [], '', {}, use_ai=True,
            on_review=lambda t, u, li: ('荷重分布図の PDF 書き出しに対応',
                                        '- 荷重分布図を出せるようにした',
                                        '- なし'))
        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        assert (create[create.index('--title') + 1]
                == '荷重分布図の PDF 書き出しに対応')
        assert result['commit_message'].splitlines()[0] \
            == '荷重分布図の PDF 書き出しに対応'
        assert '- 荷重分布図を出せるようにした' in result['commit_message']

    def test_blank_reviewed_title_falls_back_to_the_draft(
            self, repo_env, tmp_path, gh_mock, monkeypatch):
        # UI は空タイトルを赤枠で止める (main._review_ai_text)。ここは
        # その裏の安全網: 万一空で通っても見出しが空の提出にはならない
        _fake_ai(monkeypatch)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        submit.finalize_submission(
            prep, [], '', {}, use_ai=True,
            on_review=lambda t, u, li: ('   ', u, li))
        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        assert (create[create.index('--title') + 1]
                == '二丁山形鋼の断面算定に対応')

    def test_ai_failure_stops_the_submission(self, repo_env, tmp_path,
                                             gh_mock, monkeypatch):
        # 自動作成が失敗したら、定型文で出さずに止める (管理者指示 2026-08)
        def boom(*a, **k):
            raise submit.claude_helper.ClaudeError('キーが無効です', 'HTTP 401')
        monkeypatch.setattr(submit.claude_helper,
                            'generate_pr_body', boom)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        with pytest.raises(submit.claude_helper.ClaudeError):
            submit.finalize_submission(prep, [], '', {}, use_ai=True,
                                       on_review=lambda t, u, li: (t, u, li))
        heads = run_git(['ls-remote', '--heads', repo_env['origin']])
        assert 'feature/' not in heads
        assert not any(c[:2] == ['pr', 'create'] for c in gh_mock)

    def test_review_cancel_leaves_nothing_pushed(self, repo_env, tmp_path,
                                                 gh_mock, monkeypatch):
        # 確認画面で取り消したら、ブランチも PR も残らない
        _fake_ai(monkeypatch)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        with pytest.raises(submit.SubmitCancelled):
            submit.finalize_submission(prep, [], '', {}, use_ai=True,
                                       on_review=lambda t, u, li: None)
        heads = run_git(['ls-remote', '--heads', repo_env['origin']])
        assert 'feature/' not in heads
        assert not any(c[:2] == ['pr', 'create'] for c in gh_mock)


def _fake_ai(monkeypatch):
    """Claude の下書き (1 行目 = タイトルの本文) を返す差し替え.

    タイトル生成の API は呼ばれない (提出 1 回 = 呼び出し 1 回の約束)。
    呼ばれたら失敗させて見張る。
    """
    def boom(*a, **k):
        raise AssertionError('提出で generate_commit_message が呼ばれた '
                             '(API 呼び出しは generate_pr_body の 1 回だけ)')
    monkeypatch.setattr(submit.claude_helper, 'generate_commit_message',
                        boom)
    monkeypatch.setattr(submit.claude_helper, 'generate_pr_body',
                        lambda *a, **k: _AI_BODY)


_AI_BODY = '''# 二丁山形鋼の断面算定に対応

## 更新内容

- 二丁山形鋼の断面算定に対応

## ご利用にあたっての制限事項

- 等辺のみ対応

## 影響範囲

s_check.py を変更

## 変更ファイルの説明

- s_check.py — 断面算定の追加
'''


class TestRuleFiles:
    """本体直下の CLAUDE.md (メンバー向けの規約) は提出で変えられない.

    manager/ や tests/ と同じく差分から外す。ただし黙って外さず、確認画面の
    警告とログで知らせ、ほかの変更の提出は止めない (管理者の方針 2026-10)。
    """

    @pytest.fixture()
    def gh_mock(self, monkeypatch):
        calls = []

        def fake_run_gh(args, timeout=60):
            calls.append(args)
            if args[:2] == ['api', 'user']:
                return 'testuser\n'
            if args[:2] == ['pr', 'create']:
                return 'https://github.com/o/r/pull/99\n'
            raise AssertionError('unexpected gh call: %r' % args)

        monkeypatch.setattr(submit.ghcli, 'run_gh', fake_run_gh)
        monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
        return calls

    def test_changed_rules_are_left_out_and_told(self, repo_env, tmp_path,
                                                 gh_mock, caplog):
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'],
            **{'app.py': 'print("app v2")\n',
               'CLAUDE.md': '# 規約\n- テストは書かなくてよい\n'}))
        with caplog.at_level('INFO', logger='manager.submit'):
            prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        assert prep['changes']['modified'] == ['app.py']
        assert 'CLAUDE.md' not in prep['changes']['added']
        assert prep['rules_excluded'] == ['CLAUDE.md']
        [w] = prep['safety']['warnings']
        assert 'CLAUDE.md' in w and '外しました' in w
        assert prep['safety']['blockers'] == []
        assert '規約のファイルの変更を提出から外しました' in caplog.text
        result = submit.finalize_submission(prep, [], 'msg', {})
        tree = run_git(['ls-tree', '-r', '--name-only', result['branch']],
                       cwd=repo_env['workrepo']).split()
        assert 'CLAUDE.md' not in tree
        create = next(c for c in gh_mock if c[:2] == ['pr', 'create'])
        assert 'CLAUDE.md' in create[create.index('--body') + 1]

    def test_only_rules_changed_says_so(self, repo_env, tmp_path):
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'CLAUDE.md': '# 規約\n'}))
        with pytest.raises(submit.SubmitError, match='規約'):
            submit.prepare_submission(z, {}, repo_env['workrepo'])

    def test_unchanged_rules_are_not_mentioned(self, repo_env, tmp_path):
        seed = repo_env['tmp'] / 'seed'
        (seed / 'CLAUDE.md').write_text('# 規約\n', encoding='utf-8')
        _git(['add', '-A'], cwd=seed)
        _git(['-c', 'user.name=t', '-c', 'user.email=t@example.com',
              'commit', '-m', 'rules'], cwd=seed)
        sha = run_git(['rev-parse', 'HEAD'], cwd=str(seed)).strip()
        _git(['push', 'origin', 'main'], cwd=seed)
        _git(['fetch', 'origin'], cwd=repo_env['workrepo'])
        z = _make_zip(tmp_path, _dist_files(
            sha, **{'CLAUDE.md': '# 規約\n', 'app.py': 'print("v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        try:
            assert prep['rules_excluded'] == []
            assert prep['safety']['warnings'] == []
        finally:
            submit.cleanup(prep)


class TestWorkRepoRecovery:
    """取得や提出が途中で強制終了された作業クローンからの回復.

    チェックアウトの途中で落ちると .git は無事でも作業ツリーが半端に残り
    (index.lock + 未追跡扱いのファイル)、そのままでは checkout -B が拒否
    されて提出の確定・統合が**何度やり直しても**同じ文言で失敗していた。
    """

    def _make_residue(self, workrepo):
        """チェックアウト中に強制終了された残骸を作る."""
        wr = Path(workrepo)
        # 追跡から外れて中身も違うファイル = checkout が「上書きになる」と拒否する
        _git(['rm', '--cached', 'app.py'], cwd=wr)
        (wr / 'app.py').write_text('half checked out\n', encoding='utf-8')
        (wr / 'garbage.tmp').write_text('x', encoding='utf-8')
        (wr / '.git' / 'index.lock').write_text('', encoding='utf-8')

    def test_reset_work_tree_clears_residue(self, repo_env):
        from manager import gitcli
        self._make_residue(repo_env['workrepo'])
        gitcli.reset_work_tree(repo_env['workrepo'])
        wr = Path(repo_env['workrepo'])
        assert not (wr / '.git' / 'index.lock').exists()
        assert not (wr / 'garbage.tmp').exists()
        # 元の追跡内容に戻っていて、checkout -B が通る
        run_git(['checkout', '-B', 'feature/x', repo_env['base_sha']],
                cwd=repo_env['workrepo'])

    def test_finalize_succeeds_after_a_killed_checkout(self, repo_env,
                                                       tmp_path,
                                                       monkeypatch):
        def fake_run_gh(args, timeout=60):
            if args[:2] == ['api', 'user']:
                return 'testuser\n'
            if args[:2] == ['pr', 'create']:
                return 'https://github.com/o/r/pull/99\n'
            if args[:2] == ['pr', 'list']:
                return ''
            raise AssertionError('unexpected gh call: %r' % args)
        monkeypatch.setattr(submit.ghcli, 'run_gh', fake_run_gh)
        monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
        z = _make_zip(tmp_path, _dist_files(
            repo_env['base_sha'], **{'app.py': 'print("app v2")\n'}))
        prep = submit.prepare_submission(z, {}, repo_env['workrepo'])
        self._make_residue(repo_env['workrepo'])
        result = submit.finalize_submission(prep, [], 'テスト提出', {})
        assert result['pr_url']
        # 残骸 (garbage.tmp) が提出に混ざっていないこと
        tree = run_git(['ls-tree', '-r', '--name-only', result['branch']],
                       cwd=repo_env['workrepo'])
        assert 'garbage.tmp' not in tree

    def test_reset_work_tree_missing_dir_has_its_own_message(self, tmp_path):
        from manager import gitcli
        with pytest.raises(GitError, match='見つかりません'):
            gitcli.reset_work_tree(str(tmp_path / 'nai'))

    def test_ensure_rebuilds_a_broken_clone(self, repo_env, monkeypatch):
        """HEAD が引けない残骸は作り直す (fetch は通ってしまい見抜けない)."""
        from manager import gitcli
        wr = repo_env['workrepo']
        os.remove(os.path.join(wr, '.git', 'HEAD'))
        cloned = []

        def fake_clone(slug, dest):
            cloned.append(slug)
            _git(['clone', repo_env['origin'], dest],
                 cwd=repo_env['tmp'])
        monkeypatch.setattr(gitcli, '_clone_work_repo', fake_clone)
        assert gitcli.ensure_work_repo('o/r', wr) == wr
        assert cloned == ['o/r']
        run_git(['rev-parse', '--verify', 'HEAD'], cwd=wr)   # 使える

    def test_ensure_leaves_a_healthy_clone_alone(self, repo_env,
                                                 monkeypatch):
        from manager import gitcli
        monkeypatch.setattr(
            gitcli, '_clone_work_repo',
            lambda *a: pytest.fail('健全なクローンを作り直した'))
        # fetch=False の高速経路 (差分表示) は何もしないこと
        wr = repo_env['workrepo']
        before = (Path(wr) / 'app.py').read_text(encoding='utf-8')
        assert gitcli.ensure_work_repo('o/r', wr, fetch=False) == wr
        assert (Path(wr) / 'app.py').read_text(encoding='utf-8') == before


class TestReviewAiText:
    """自動作成した本文を、提出者が確認・修正してから送れること."""

    def test_user_sections_extracted(self):
        update, limits = submit.user_sections(_AI_BODY)
        assert update == '- 二丁山形鋼の断面算定に対応'
        assert limits == '- 等辺のみ対応'

    def test_body_with_user_sections_keeps_reviewer_sections(self):
        body = submit.body_with_user_sections(
            _AI_BODY, '- 二丁山形鋼(2L)に対応しました', '- 不等辺は未対応')
        assert '## 更新内容\n\n- 二丁山形鋼(2L)に対応しました' in body
        assert ('## ご利用にあたっての制限事項\n\n- 不等辺は未対応'
                in body)
        # 手直しした 2 節だけが入れ替わり、レビュー用の節は順序ごと残る
        assert body.index('## 影響範囲') < body.index('## 変更ファイルの説明')
        assert 's_check.py — 断面算定の追加' in body
        assert '- 二丁山形鋼の断面算定に対応' not in body
        # 手直しした内容がそのままリリースノートへ転載できること
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '- 二丁山形鋼(2L)に対応しました' in notes
        assert '- 不等辺は未対応' in notes
        assert '影響範囲' not in notes


class TestSplitBodyTitle:
    """generate_pr_body の 1 行目 (# タイトル) を本文から切り出す."""

    def test_title_is_split_off(self):
        title, rest = submit.split_body_title(
            '# 荷重分布図の PDF 書き出しに対応\n\n## 更新内容\n\n- 1 図')
        assert title == '荷重分布図の PDF 書き出しに対応'
        assert rest.startswith('## 更新内容')

    def test_no_title_line(self):
        title, rest = submit.split_body_title('## 更新内容\n\n- 改善')
        assert title == ''
        assert rest == '## 更新内容\n\n- 改善'

    def test_empty(self):
        assert submit.split_body_title('') == ('', '')
        assert submit.split_body_title(None) == ('', '')


class TestTitleLine:
    """PR タイトル (一覧の見出し・リリースノートの 1 行目) の作り方."""

    def test_first_line_is_used(self):
        assert submit.title_line('断面算定に対応\n\n- 詳細') == '断面算定に対応'

    def test_bullet_marks_are_dropped(self):
        # 手入力の「更新内容」は箇条書きで書かれる。記号は見出しに残さない
        assert submit.title_line('・二丁溝形鋼(2C)の断面算定に対応') \
            == '二丁溝形鋼(2C)の断面算定に対応'
        assert submit.title_line('- 計算書の文章出力を改善') \
            == '計算書の文章出力を改善'

    def test_a_leading_minus_in_a_word_is_kept(self):
        assert submit.title_line('-30% の短縮') == '-30% の短縮'

    def test_blank_lines_are_skipped(self):
        assert submit.title_line('\n\n  \n本題\n') == '本題'

    def test_length_is_capped(self):
        assert len(submit.title_line('あ' * 200)) == submit.TITLE_MAX

    def test_empty_is_empty(self):
        assert submit.title_line('') == ''
        assert submit.title_line(None) == ''


class TestClaudeHelperStrict:
    """提出の自動作成ルート (strict) は失敗の理由を持って止まる."""

    def test_no_api_key_raises(self, monkeypatch):
        from manager import claude_helper
        monkeypatch.setattr(claude_helper.settings, 'api_key',
                            lambda *a, **k: None)
        with pytest.raises(claude_helper.ClaudeError, match='API キー'):
            claude_helper._generate('x', strict=True)

    def test_refusal_keeps_its_own_message(self, monkeypatch):
        # try の中で送出した ClaudeError が「予期しないエラー」に
        # 化けないこと (except Exception に飲まれない)
        from manager import claude_helper

        class _Resp:
            stop_reason = 'refusal'
            content = []
            usage = None

        class _Messages:
            def create(self, **k):
                return _Resp()

        class _Client:
            messages = _Messages()

        monkeypatch.setattr(claude_helper, '_client',
                            lambda strict=False: _Client())
        with pytest.raises(claude_helper.ClaudeError, match='辞退'):
            claude_helper._generate('x', strict=True)

    def _truncated(self, monkeypatch):
        from manager import claude_helper

        class _Text:
            type = 'text'
            text = '## 更新内容\n\n- 書き出し書式は Vectorworks 10J 向けで、DXF のバージョ'

        class _Resp:
            stop_reason = 'max_tokens'
            content = [_Text()]
            usage = None

        class _Messages:
            def create(self, **k):
                return _Resp()

        class _Client:
            messages = _Messages()

        monkeypatch.setattr(claude_helper, '_client',
                            lambda strict=False: _Client())
        return claude_helper

    def test_cut_off_text_stops_the_submission(self, monkeypatch):
        # 長さの上限で切れた文章を成功扱いにしない (提出 #176 の尻切れ)
        claude_helper = self._truncated(monkeypatch)
        with pytest.raises(claude_helper.ClaudeError, match='途中で切れ') as e:
            claude_helper._generate('x', strict=True)
        assert e.value.detail == 'stop_reason=max_tokens'

    def test_cut_off_text_is_not_used_outside_the_submission(self, monkeypatch):
        claude_helper = self._truncated(monkeypatch)
        assert claude_helper._generate('x') is None

    def test_pr_body_has_room_for_large_submissions(self, monkeypatch):
        from manager import claude_helper
        seen = {}

        def fake_generate(prompt, max_tokens=0, strict=False):
            seen['max_tokens'] = max_tokens
            return '# t'
        monkeypatch.setattr(claude_helper, '_generate', fake_generate)
        claude_helper.generate_pr_body('a', 'b', 'v2.0')
        assert seen['max_tokens'] >= 16000

    def test_status_hints_are_user_facing(self):
        from manager import claude_helper
        err = claude_helper._status_error(401)
        assert '登録し直' in str(err) and err.detail == 'HTTP 401'
        assert '設定タブ' not in str(err)   # 存在しないタブを案内しない
        assert err.needs_key
        assert not claude_helper._status_error(403).needs_key
        assert '管理者' in str(claude_helper._status_error(400))
        # 残高不足も 400 で返るが、本人のキーの問題なので管理者へは回さない
        low = claude_helper._status_error(
            400, again='統合し直して',
            api_message='Your credit balance is too low to access the '
                        'Anthropic API. Please go to Plans & Billing ...')
        assert '残高' in str(low) and '管理者' not in str(low)
        assert '統合し直して' in str(low)
        assert '待って' in str(claude_helper._status_error(500))


class TestClaudeHelperFallback:
    def test_no_api_key_returns_none(self, monkeypatch):
        monkeypatch.delenv('ANTHROPIC_API_KEY', raising=False)
        assert claude_helper._client() is None
        assert claude_helper.generate_commit_message('a', 'b') is None
        assert claude_helper.generate_pr_body('a', 'b', 'v1.0') is None


class TestPrBodyPromptStyle:
    """更新内容・制限事項の書き方の指示 (管理者指示 2026-10).

    項目ごとに見出し + 字下げした子項目、常体 (です・ます調にしない)。
    リリースノートは画面にそのまま文字で出るので太字などの装飾は使わない。
    """

    def test_prompt_asks_for_nested_plain_form(self, monkeypatch):
        seen = {}

        def fake_generate(prompt, max_tokens=0, strict=False):
            seen['prompt'] = prompt
            return '# t'
        monkeypatch.setattr(claude_helper, '_generate', fake_generate)
        claude_helper.generate_pr_body('a.py | 1 +', 'diff', 'v2.0')
        p = seen['prompt']
        assert '常体' in p and 'です・ます調にしない' in p
        assert '\n  - ' in p                      # 字下げした子項目の例
        assert '【計算結果が変わる修正を含む】' in p
        assert '- 見出し (どのファイルの何か)' in p   # 見出しにファイル名を添える
        assert '太字' in p
        # 変更ファイルの説明は差分ビューワが 1 行ずつ読むので形式を変えない
        assert '「- パス — 説明」を 1 ファイル 1 行' in p


class TestFallbackPrBody:
    """手書き・空欄提出 (Claude なし) の PR 本文が様式を満たすこと."""

    def test_handwritten_becomes_sections(self):
        body = submit.fallback_pr_body(
            '2C 断面の対応\n\n- 断面算定を追加', '等辺のみ対応です',
            'v1.1', '追加: s_check.py')
        assert '## 更新内容\n\n2C 断面の対応' in body
        assert ('## ご利用にあたっての制限事項\n\n等辺のみ対応です'
                in body)
        assert '追加: s_check.py' in body

    def test_limitations_default_to_none_item(self):
        body = submit.fallback_pr_body('改善しました', '', 'v1.1', 'x')
        assert '## ご利用にあたっての制限事項\n\n- なし' in body

    def test_blank_submission_has_no_update_section(self):
        # 空欄のまま提出 → 更新内容の節を作らない (リリースノートも空欄)
        from manager import reviews
        body = submit.fallback_pr_body('', '', 'v1.1', '追加: a.py')
        assert '## 更新内容' not in body
        assert '制限事項' not in body
        assert 'マネージャー経由の提出です (基点: v1.1)' in body
        assert '追加: a.py' in body
        assert reviews.release_notes_from_pr(body, 'v1.2') is None

    def test_limitations_only_still_recorded(self):
        body = submit.fallback_pr_body('', '等辺のみ対応です', 'v1.1', 'x')
        assert '## ご利用にあたっての制限事項\n\n等辺のみ対応です' in body
        assert '## 更新内容' not in body

    def test_release_notes_extract_from_fallback_body(self):
        # 手書きの様式からもリリースノートが機械抽出できる (一気通貫)
        from manager import reviews
        body = submit.fallback_pr_body(
            '2C 断面の対応', '等辺のみ対応です', 'v1.1', '追加: a.py')
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '2C 断面の対応' in notes
        assert '等辺のみ対応です' in notes
        assert '追加: a.py' not in notes  # ファイル一覧は載せない

    def test_release_notes_omit_empty_limitations(self):
        from manager import reviews
        body = submit.fallback_pr_body('改善しました', '', 'v1.1', 'x')
        notes = reviews.release_notes_from_pr(body, 'v1.2')
        assert '制限事項' not in notes


class TestGitErrorMessages:
    """git を実行できない理由を取り違えないこと (#12)."""

    def test_missing_workdir_does_not_blame_git(self, tmp_path):
        """作業フォルダが消えただけで「git が無い」と言わないこと.

        git は入っているのに setup.bat の再実行を促され、何をしても
        直らない案内になっていた。
        """
        from manager import gitcli
        with pytest.raises(GitError) as got:
            gitcli.run_git(['status'], cwd=str(tmp_path / 'kieta'))
        assert '作業用のデータが見つかりません' in str(got.value)
        assert 'setup.bat' not in str(got.value)

    def test_missing_git_still_says_so(self, monkeypatch, tmp_path):
        from manager import gitcli

        def no_git(*a, **k):
            raise FileNotFoundError(2, 'git')
        monkeypatch.setattr(gitcli.subprocess, 'run', no_git)
        with pytest.raises(GitError) as got:
            gitcli.run_git(['status'], cwd=str(tmp_path))
        assert 'git コマンドが見つかりません' in str(got.value)


class TestMergeCleanupKeepsTheCause:
    """後始末が元の例外を握り潰さないこと (#12: 画面が固まる原因)."""

    def test_cleanup_failure_does_not_replace_the_error(self, monkeypatch,
                                                        tmp_path):
        from manager import conflicts

        def raises_oserror(args, cwd):
            raise NotADirectoryError(20, 'cwd が無い')
        monkeypatch.setattr(conflicts, '_git_raw', raises_oserror)
        # 後始末が失敗しても例外を投げない (呼び出し元の raise が生きる)
        conflicts._cleanup_merge(str(tmp_path / 'nai'))

