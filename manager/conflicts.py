# -*- coding: utf-8 -*-
"""衝突解決フロー (提出と最新版が同一箇所を変更した場合の統合、UI 非依存).

基点より main が先行し、同一箇所が変更されていた場合:
  1. マネージャーが merge を試行し、衝突を検出
  2. 衝突箇所を Claude が「機能レベルの説明」に翻訳
  3. ユーザーが「最新版と合わせる」を押す (方針の選択肢は無い)
  4. 重なる所だけ Claude が両方の変更を組み合わせる → commit → push
     (PR が更新される)

自動で合わせられない提出 (both_blocked) は押させず、取り下げて最新版から
出し直してもらう。重なるファイルを丸ごと片方の版にする「自分優先」
「最新版優先」は 2026-12 にやめた (docs/decisions.md)。
"""
import logging
import os
import subprocess
import sys

from . import claude_helper, ghcli, mergehunks, paths
from .autofix import _PROTECTED_PREFIXES
from .gitcli import (GitError, ensure_work_repo,
                     reset_work_tree, run_git)
from .submit import workrepo_dir

log = logging.getLogger(__name__)

# Claude への統合の指示 (方針は 1 つだけ)
MERGE_INSTRUCTION = '両方の機能を残す (提出者の変更と最新版の変更を矛盾なく共存させる)'


# 最新版と自動では合わせられないときの案内 (押し直しても同じ結果)。
# 押す前の画面 (both_blocked) と、押してから分かった場合の両方に使う
TOO_LARGE_GUIDE = ('この提出を取り下げ、最新版を取得してから自分の変更を'
                   '入れ直した ZIP で出し直してください。')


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
    both_blocked=「最新版と合わせる」を出さない理由 or None)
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
    files = _read_conflicts(workrepo, conflicted)
    blocked = both_blocked(files)
    explanation = ''
    if not blocked:
        # 合わせられない提出は説明を出さない (画面は理由と出し直しの案内
        # だけ)。説明の生成の料金も使わない
        progress('ぶつかっている箇所を分析しています...')
        explanation = claude_helper.generate_conflict_explanation(
            mergehunks.explain_excerpt(files))
    return {'workrepo': workrepo, 'branch': branch, 'conflicted': conflicted,
            'explanation': explanation, 'merged_clean': False,
            'both_blocked': blocked}


# 出力の見積もりがこれを超えたら押させない (上限 MERGE_MAX_TOKENS に対し、
# 見積もりの誤差の分を空ける)
MERGE_BUDGET_TOKENS = int(claude_helper.MERGE_MAX_TOKENS * 0.8)


def both_blocked(files):
    """「最新版と合わせる」を出さない理由。合わせられるなら None.

    出力の見積もりが上限を超えるなら、押しても途中で切れて料金だけかかる
    (提出 #218 で 1 回約 2 ドル、7〜8 分)。押す前に分かるものは押させない。
    """
    guarded = [rel for rel in files
               if any(rel.startswith(p) for p in _PROTECTED_PREFIXES)]
    if guarded:
        # 自動修正と同じく、テスト・管理の仕組みは Claude に書かせない
        return ('テストや管理用のファイル (%s) が最新版と重なっているため、'
                '自動では合わせられません。' % '、'.join(guarded))
    try:
        plan = mergehunks.build(files)
    except mergehunks.HunkParseError:
        log.warning('衝突の印を読めませんでした', exc_info=True)
        return ('最新版と重なる箇所を読み取れないため、自動では'
                '合わせられません。')
    with_hunks = {h['path'] for h in plan['hunks']}
    odd = [rel for rel in files if rel not in with_hunks]
    if odd:
        # 片方で削除・読めない種類 (画像・Excel など) のぶつかりは印が無く、
        # 塊ごとの統合では扱えない (そのまま書き戻すと中身を壊す)
        return ('削除や画像・Excel など、行ごとに組み合わせられない'
                'ファイル (%s) が最新版と重なっているため、自動では'
                '合わせられません。' % '、'.join(odd))
    est = mergehunks.estimate_output_tokens(plan['hunks'])
    log.info('統合の出力見積もり: %d トークン (塊 %d 個)', est,
             len(plan['hunks']))
    if est > MERGE_BUDGET_TOKENS:
        return ('最新版と重なる変更が %d か所あり、自動で組み合わせ'
                'られる大きさを超えています。'
                % len(plan['hunks']))
    return None



def _merge_both(workrepo, conflicted, progress):
    """最新版と合わせる: 衝突の塊ごとに Claude に統合させて差し戻す.

    戻り値: 統合内容の説明。失敗は ConflictError (何も書き込まない)。
    """
    files = _read_conflicts(workrepo, conflicted)
    blocked = both_blocked(files)
    if blocked:
        raise ConflictError(blocked + TOO_LARGE_GUIDE)
    plan = mergehunks.build(files)
    progress('最新版と合わせています (重なる %d か所を組み合わせ中。数分かかる'
             'ことがあります)...' % len(plan['hunks']))
    try:
        merged = claude_helper.generate_merge(plan['hunks'],
                                              MERGE_INSTRUCTION)
    except claude_helper.ClaudeError as e:
        if getattr(e, 'too_large', False):
            raise ConflictError(str(e) + TOO_LARGE_GUIDE)
        raise ConflictError('自動統合ができませんでした。%s' % e)
    resolved = {}
    for item in (merged or {}).get('hunks') or []:
        resolved[str(item.get('id', ''))] = str(item.get('resolved', ''))
    if any(mergehunks.has_markers(t) for t in resolved.values()):
        raise ConflictError('統合結果に未解決の箇所が残ったため中断しました '
                            '(何も変えていません)。もう一度「最新版と合わせる」'
                            'を押してください。')
    try:
        out = mergehunks.splice(plan['segments'], resolved)
    except ValueError as e:
        log.warning('統合結果の塊がそろいません: %s', e)
        raise ConflictError('統合結果に抜けている箇所があったため中断しました '
                            '(何も変えていません)。もう一度「最新版と合わせる」'
                            'を押してください。')
    for rel, text in out.items():
        err = mergehunks.syntax_error(rel, text)
        if err or mergehunks.has_markers(text):
            log.warning('統合結果の検査で不合格: %s %s', rel, err)
            raise ConflictError('統合結果の %s に書き間違い (%s) が出たため'
                                '中断しました (何も変えていません)。もう一度'
                                '「最新版と合わせる」を押してください。'
                                % (rel, err or '衝突の印の残り'))
    for rel, text in out.items():
        full = os.path.join(workrepo, rel.replace('/', os.sep))
        with open(full, 'w', encoding='utf-8', newline='') as f:
            f.write(text)
        run_git(['add', '--', rel], cwd=workrepo)
    return (merged.get('summary') or '').strip() or \
        '両方の機能を残して最新版と合わせました。'


def abort(analysis):
    """merge を取り消して元の状態に戻す."""
    _cleanup_merge(analysis['workrepo'])


def resolve(analysis, config=None, on_progress=None):
    """最新版と合わせて (衝突なしならそのまま) 確定し push する.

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
            summary = _merge_both(workrepo, conflicted, progress)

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
