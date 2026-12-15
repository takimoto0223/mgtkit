# -*- coding: utf-8 -*-
"""衝突解決フロー (提出と最新版が同一箇所を変更した場合の統合、UI 非依存).

基点より main が先行し、同一箇所が変更されていた場合:
  1. マネージャーが merge を試行し、衝突を検出
  2. 衝突箇所を Claude が「機能レベルの説明」に翻訳
  3. ユーザーが方針を選択 (両方残す[推奨] / 自分優先 / 最新版優先)
  4. 方針を指示として統合を実行 → commit → push (PR が更新される)

ラジオボタンは Git を直接操作するものではなく Claude への指示書 (spec)。
ただし「自分優先」「最新版優先」は機械的に確定できるため git で直接解決し、
「両方残す」のみ Claude によるコードレベル統合を行う。
"""
import logging
import os
import re
import subprocess
import sys

from . import claude_helper, ghcli, mergehunks, paths
from .autofix import _PROTECTED_PREFIXES
from .gitcli import (GitError, ensure_work_repo,
                     reset_work_tree, run_git)
from .submit import workrepo_dir

log = logging.getLogger(__name__)

POLICIES = {
    'both': '両方の機能を残す (提出者の変更と最新版の変更を矛盾なく共存させる)',
    'ours': '提出者の機能を優先する (重なるファイルは丸ごと提出者の版にする)',
    'theirs': '最新版を優先する (重なるファイルは丸ごと最新版にする)',
}


# 「両方の機能を残す」が自動ではできないときの案内 (押し直しても同じ結果)。
# 画面のダイアログと、押す前の注意書きの両方に使う
TOO_LARGE_GUIDE = ('「あなたの機能を優先」「最新版を優先」は選べます。両方の'
                   '機能を残したいときは、この提出を取り下げ、最新版を取得して'
                   'から自分の変更を入れ直した ZIP で出し直してください。')


class ConflictError(Exception):
    """衝突処理の中断。str() はユーザー向けの平易な日本語メッセージ."""


def _git_raw(args, cwd):
    kw = {}
    if sys.platform == 'win32':
        kw['creationflags'] = 0x08000000
    return subprocess.run(['git'] + list(args), cwd=cwd, capture_output=True,
                          text=True, encoding='utf-8', errors='replace',
                          **kw)


def _cleanup_merge(workrepo):
    """中断した merge の後始末 (**元の例外を握り潰さない**).

    後始末そのものが失敗しても、呼び出し元が投げようとしている例外の方が
    利用者にとって意味がある。作業フォルダが消えていると _git_raw が
    OSError になり、それが送出中の例外を置き換えて画面が
    「統合を進めています...」のまま固まっていた。
    """
    try:
        _git_raw(['merge', '--abort'], cwd=workrepo)
    except OSError:
        log.warning('統合の後始末ができませんでした: %s', workrepo,
                    exc_info=True)


def _start_merge(workrepo, branch, base):
    """branch に origin/base の merge を試行する.

    戻り値: 衝突ファイルの相対パスリスト (空 = 衝突なしで取り込み完了、
    コミットは未実施)。
    """
    reset_work_tree(workrepo)   # 前回の強制終了の残骸で checkout が拒否されないように
    run_git(['fetch', 'origin', branch, base], cwd=workrepo, timeout=300)
    run_git(['checkout', '-B', branch, 'origin/%s' % branch], cwd=workrepo)
    # git 個人設定が無い環境でも動くよう merge 時の識別情報を明示する
    # (統合コミット自体は resolve() が gh のログイン名で記録する)
    # diff3: 衝突の塊に「分かれる前の元の版」も入れる。塊だけを Claude に
    # 渡すので、各側が何を変えたかを塊の中で読めるようにする
    proc = _git_raw(['-c', 'user.name=mgtkit-manager',
                     '-c', 'user.email=manager@users.noreply.github.com',
                     '-c', 'merge.conflictStyle=diff3',
                     'merge', '--no-commit', '--no-ff',
                     'origin/%s' % base], cwd=workrepo)
    conflicted = [p for p in run_git(
        ['diff', '--name-only', '--diff-filter=U'],
        cwd=workrepo).splitlines() if p.strip()]
    if proc.returncode != 0 and not conflicted:
        _cleanup_merge(workrepo)
        log.error('merge failed: %s', proc.stderr)
        raise ConflictError('最新版の取り込みに失敗しました。'
                            '時間をおいて再試行してください。')
    return conflicted


def _read_conflicts(workrepo, conflicted):
    files = {}
    for rel in conflicted:
        full = os.path.join(workrepo, rel.replace('/', os.sep))
        try:
            with open(full, encoding='utf-8', errors='replace') as f:
                files[rel] = f.read()
        except OSError:
            files[rel] = '(読み取り不可)'
    return files


def analyze(branch, config=None, on_progress=None):
    """衝突を検出し、機能レベルの説明を返す.

    戻り値: dict(conflicted=[paths], explanation, merged_clean=bool,
    both_blocked=「両方の機能を残す」を押させない理由 or None)
    merged_clean=True は衝突なしで取り込めた状態 (resolve('clean') で確定)。
    merge は中断状態のまま返す (resolve か abort を呼ぶこと)。
    """
    def progress(msg):
        log.info('%s', msg)
        if on_progress:
            on_progress(msg)

    base = (config or {}).get('base_branch', 'main')
    workrepo = ensure_work_repo(paths.repo_slug(config),
                                workrepo_dir(config))
    progress('最新版との違いを調べています...')
    conflicted = _start_merge(workrepo, branch, base)
    if not conflicted:
        return {'workrepo': workrepo, 'branch': branch, 'conflicted': [],
                'explanation': '最新版とぶつかる変更はありませんでした。'
                               'そのまま取り込めます。',
                'merged_clean': True}
    progress('ぶつかっている箇所を分析しています...')
    files = _read_conflicts(workrepo, conflicted)
    explanation = claude_helper.generate_conflict_explanation(
        mergehunks.explain_excerpt(files))
    return {'workrepo': workrepo, 'branch': branch, 'conflicted': conflicted,
            'explanation': explanation, 'merged_clean': False,
            'both_blocked': both_blocked(files),
            'facts': merge_facts(workrepo, base, files)}


_PR_NO_RE = re.compile(r'\s*\(#(\d+)\)\s*$')


def _short_title(subject):
    """「題 (#215)」→「#215 題」(図に番号を先に出す)."""
    m = _PR_NO_RE.search(subject)
    if not m:
        return subject.strip()
    return '#%s %s' % (m.group(1), subject[:m.start()].strip())


def merge_facts(workrepo, base, files):
    """方針ごとの図 (承認タブの統合ダイアログ) の材料.

    戻り値: dict(base_tag, main_hits=[重なるファイルを変えた最新版の更新の題],
    main_other=それ以外の最新版の更新の数,
    places=[(path, 重なる箇所の数, [所属の関数名…])], hunks=箇所の合計,
    mine_files=[提出が変えたファイル], main_files=[最新版が変えたファイル])
    取れなかった項目は空のまま返す (図は描ける範囲で描く)。
    """
    facts = {'base_tag': '', 'main_hits': [], 'main_other': 0,
             'places': [], 'hunks': 0, 'mine_files': [], 'main_files': []}
    try:
        mb = run_git(['merge-base', 'HEAD', 'origin/%s' % base],
                     cwd=workrepo).strip()
        tag = _git_raw(['describe', '--tags', '--abbrev=0', mb],
                       cwd=workrepo)
        facts['base_tag'] = tag.stdout.strip() if tag.returncode == 0 \
            else mb[:7]
        rng = '%s..origin/%s' % (mb, base)
        allsub = [ln for ln in run_git(
            ['log', '--first-parent', '--format=%s', rng],
            cwd=workrepo).splitlines() if ln.strip()]
        hits = [ln for ln in run_git(
            ['log', '--first-parent', '--format=%s', rng, '--']
            + list(files), cwd=workrepo).splitlines() if ln.strip()]
        # 古い順に並べる (図の左から右へ)
        facts['main_hits'] = [_short_title(h) for h in reversed(hits)]
        facts['main_other'] = max(0, len(allsub) - len(hits))
        # 入るファイル / 入らないファイルの表の材料 (元にした版からの差)
        for key, tip in (('mine_files', 'HEAD'),
                         ('main_files', 'origin/%s' % base)):
            facts[key] = [ln for ln in run_git(
                ['diff', '--name-only', mb, tip],
                cwd=workrepo).splitlines() if ln.strip()]
    except (GitError, OSError):
        log.warning('統合の図の材料を取れませんでした', exc_info=True)
    try:
        plan = mergehunks.build(files)
    except mergehunks.HunkParseError:
        return facts
    for rel in files:
        hs = [h for h in plan['hunks'] if h['path'] == rel]
        names = []
        for h in hs:
            if h['scope']:
                nm = re.sub(r'^(async\s+def|def|class|function)\s+', '',
                            h['scope'][-1]).split('(')[0].rstrip(':').strip()
                if nm and nm not in names:
                    names.append(nm)
        facts['places'].append((rel, len(hs), names))
    facts['hunks'] = len(plan['hunks'])
    return facts


# 出力の見積もりがこれを超えたら押させない (上限 MERGE_MAX_TOKENS に対し、
# 見積もりの誤差の分を空ける)
MERGE_BUDGET_TOKENS = int(claude_helper.MERGE_MAX_TOKENS * 0.8)


def both_blocked(files):
    """「両方の機能を残す」を押す前に止める理由。押せるなら None.

    出力の見積もりが上限を超えるなら、押しても途中で切れて料金だけかかる
    (提出 #218 で 1 回約 2 ドル、7〜8 分)。押す前に分かるものは押させない。
    """
    guarded = [rel for rel in files
               if any(rel.startswith(p) for p in _PROTECTED_PREFIXES)]
    if guarded:
        # 自動修正と同じく、テスト・管理の仕組みは Claude に書かせない
        return ('テストや管理用のファイル (%s) が最新版と重なっているため、'
                '「両方の機能を残す」は使えません。' % '、'.join(guarded))
    try:
        plan = mergehunks.build(files)
    except mergehunks.HunkParseError:
        log.warning('衝突の印を読めませんでした', exc_info=True)
        return ('最新版と重なる箇所を読み取れないため、「両方の機能を'
                '残す」は使えません。')
    with_hunks = {h['path'] for h in plan['hunks']}
    odd = [rel for rel in files if rel not in with_hunks]
    if odd:
        # 片方で削除・読めない種類 (画像・Excel など) のぶつかりは印が無く、
        # 塊ごとの統合では扱えない (そのまま書き戻すと中身を壊す)
        return ('削除や画像・Excel など、行ごとに組み合わせられない'
                'ファイル (%s) が最新版と重なっているため、「両方の機能を'
                '残す」は使えません。' % '、'.join(odd))
    est = mergehunks.estimate_output_tokens(plan['hunks'])
    log.info('統合の出力見積もり: %d トークン (塊 %d 個)', est,
             len(plan['hunks']))
    if est > MERGE_BUDGET_TOKENS:
        return ('最新版と重なる変更が %d か所あり、「両方の機能を残す」で'
                '自動で組み合わせられる大きさを超えています。'
                % len(plan['hunks']))
    return None



def _merge_both(workrepo, conflicted, progress):
    """「両方の機能を残す」: 衝突の塊ごとに Claude に統合させて差し戻す.

    戻り値: 統合内容の説明。失敗は ConflictError (何も書き込まない)。
    """
    files = _read_conflicts(workrepo, conflicted)
    blocked = both_blocked(files)
    if blocked:
        raise ConflictError(blocked + TOO_LARGE_GUIDE)
    plan = mergehunks.build(files)
    progress('両方の機能を残す形で統合しています (%d か所。数分かかる'
             'ことがあります)...' % len(plan['hunks']))
    try:
        merged = claude_helper.generate_merge(plan['hunks'],
                                              POLICIES['both'])
    except claude_helper.ClaudeError as e:
        if getattr(e, 'too_large', False):
            raise ConflictError(str(e) + TOO_LARGE_GUIDE)
        raise ConflictError('自動統合ができませんでした。%s' % e)
    resolved = {}
    for item in (merged or {}).get('hunks') or []:
        resolved[str(item.get('id', ''))] = str(item.get('resolved', ''))
    if any(mergehunks.has_markers(t) for t in resolved.values()):
        raise ConflictError('統合結果に未解決の箇所が残ったため中断しました '
                            '(何も変えていません)。もう一度「統合を実行」を'
                            '押すか、別の方針を選んでください。')
    try:
        out = mergehunks.splice(plan['segments'], resolved)
    except ValueError as e:
        log.warning('統合結果の塊がそろいません: %s', e)
        raise ConflictError('統合結果に抜けている箇所があったため中断しました '
                            '(何も変えていません)。もう一度「統合を実行」を'
                            '押すか、別の方針を選んでください。')
    for rel, text in out.items():
        err = mergehunks.syntax_error(rel, text)
        if err or mergehunks.has_markers(text):
            log.warning('統合結果の検査で不合格: %s %s', rel, err)
            raise ConflictError('統合結果の %s に書き間違い (%s) が出たため'
                                '中断しました (何も変えていません)。もう一度'
                                '「統合を実行」を押すか、別の方針を選んで'
                                'ください。' % (rel, err or '衝突の印の残り'))
    for rel, text in out.items():
        full = os.path.join(workrepo, rel.replace('/', os.sep))
        with open(full, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        run_git(['add', '--', rel], cwd=workrepo)
    return (merged.get('summary') or '').strip() or \
        '両方の機能を残して統合しました。'


def abort(analysis):
    """merge を取り消して元の状態に戻す."""
    _cleanup_merge(analysis['workrepo'])


def resolve(analysis, policy, config=None, on_progress=None):
    """選択された方針で統合を確定し push する.

    policy: 'both' | 'ours' | 'theirs' (merged_clean の場合は無視)
    戻り値: 統合内容の説明。
    """
    def progress(msg):
        log.info('%s', msg)
        if on_progress:
            on_progress(msg)

    workrepo = analysis['workrepo']
    branch = analysis['branch']
    conflicted = analysis['conflicted']
    base = (config or {}).get('base_branch', 'main')

    summary = '最新版を取り込みました。'
    try:
        if conflicted:
            if policy == 'ours':
                for rel in conflicted:
                    run_git(['checkout', '--ours', '--', rel], cwd=workrepo)
                    run_git(['add', '--', rel], cwd=workrepo)
                # 重なるファイルは丸ごと提出者の版 (重ならない所の最新版の
                # 変更も消える)。統合ダイアログの図 (mergeview) もそう描く
                summary = ('あなたの変更を優先して最新版を取り込みました '
                           '(重なるファイルは丸ごとあなたの版。そのファイル'
                           'への最新版の変更は破棄)。')
            elif policy == 'theirs':
                for rel in conflicted:
                    run_git(['checkout', '--theirs', '--', rel],
                            cwd=workrepo)
                    run_git(['add', '--', rel], cwd=workrepo)
                summary = ('最新版を優先して取り込みました '
                           '(重なるファイルは丸ごと最新版。そのファイル'
                           'へのあなたの変更は破棄)。')
            elif policy == 'both':
                summary = _merge_both(workrepo, conflicted, progress)
            else:
                raise ConflictError('統合方針が選択されていません。')

        progress('統合結果を記録しています...')
        user = ghcli.run_gh(['api', 'user', '--jq', '.login']).strip()
        run_git(['-c', 'user.name=%s' % user,
                 '-c', 'user.email=%s@users.noreply.github.com' % user,
                 'commit', '--no-edit', '-m',
                 '最新版 (%s) を取り込み: %s' % (base,
                                                 summary.splitlines()[0])],
                cwd=workrepo)
        run_git(['push', 'origin', branch], cwd=workrepo, timeout=300)
        return summary
    except (GitError, ghcli.GhError, ConflictError):
        _cleanup_merge(workrepo)
        raise
