# -*- coding: utf-8 -*-
"""衝突の塊 (hunk) ごとに統合するための部品 (UI・API 非依存).

「両方の機能を残す」は、以前は衝突マーカー付きのファイル全文を Claude に
渡し、統合後の全文を書き直させていた。rc_check.py (約 24 万バイト) の
ような大きいファイルでは出力が上限で必ず切れ、7〜8 分と約 2 ドルを使って
失敗していた (提出 #218, 2026-12)。

ここでは衝突の塊だけを前後の数行と所属の関数名つきで取り出し、
塊ごとの解決を受け取って元のファイルへコードで差し戻す。出力は衝突の
量に比例するので、ファイルの大きさには左右されない。

マーカーは diff3 形式 (conflicts._start_merge が merge.conflictStyle=diff3
で merge する)::

    <<<<<<< HEAD          (提出者)
    ||||||| <元の版>       (共通の祖先。diff3 のときだけ)
    =======
    >>>>>>> origin/main   (最新版)
"""
import ast
import json
import re

CONTEXT_LINES = 12          # 塊の前後に添える行数 (片側)
EXPLAIN_CONTEXT_LINES = 4   # 説明用の抜粋の前後の行数
MAX_SCOPE_DEPTH = 3         # 所属として添える def/class の段数

# 出力の見積もり: UTF-8 のバイト数 / 3 (英数字は 1 トークン≒4 字なので
# 多めに見積もる。日本語は 1 字≒3 バイト≒1 トークン)。JSON の文字列化で
# 改行・引用符が増える分と、塊ごとの枠の分を足す
_BYTES_PER_TOKEN = 3
_JSON_OVERHEAD = 1.15
_PER_HUNK_TOKENS = 60
_SUMMARY_TOKENS = 600

_START = '<' * 7
_BASE = '|' * 7
_MID = '=' * 7
_END = '>' * 7
_MARKER_RE = re.compile(r'^(<{7}|\|{7}|={7}|>{7})(?: |$)', re.M)
_SCOPE_RE = re.compile(r'^(\s*)(?:async\s+def|def|class|function)\b')


class HunkParseError(ValueError):
    """マーカーの並びが読めない (入れ子・閉じ忘れなど)."""


def _is(line, marker):
    s = line.rstrip('\r\n')
    return s == marker or s.startswith(marker + ' ')


def parse(text):
    """衝突マーカー付きの全文を、地の文 (str) と塊 (dict) の並びに分ける.

    塊は dict(ours, base, theirs, start) 。start は塊の 1 行目 (<<<<<<<)
    の行番号 (0 始まり)。base は diff3 でなければ None。
    """
    lines = text.splitlines(keepends=True)
    segs = []
    plain = []
    i = 0
    while i < len(lines):
        if not _is(lines[i], _START):
            plain.append(lines[i])
            i += 1
            continue
        if plain:
            segs.append(''.join(plain))
            plain = []
        start = i
        part = {'ours': [], 'base': None, 'theirs': []}
        cur = 'ours'
        i += 1
        while True:
            if i >= len(lines):
                raise HunkParseError('衝突の印が閉じていません (%d 行目から)'
                                     % (start + 1))
            ln = lines[i]
            if _is(ln, _START):
                raise HunkParseError('衝突の印が入れ子になっています '
                                     '(%d 行目)' % (i + 1))
            if _is(ln, _BASE) and cur == 'ours':
                cur = 'base'
                part['base'] = []
            elif _is(ln, _MID) and cur in ('ours', 'base'):
                cur = 'theirs'
            elif _is(ln, _END) and cur == 'theirs':
                break
            else:
                part[cur].append(ln)
            i += 1
        i += 1
        segs.append({'ours': ''.join(part['ours']),
                     'base': (None if part['base'] is None
                              else ''.join(part['base'])),
                     'theirs': ''.join(part['theirs']),
                     'start': start, 'end': i})
    if plain:
        segs.append(''.join(plain))
    return segs


def _scope(lines, start):
    """start 行より前で、この塊を含む def/class/function の見出し (外側から)."""
    found = []
    limit = None    # これより浅い字下げの見出しだけを拾う
    for j in range(start - 1, -1, -1):
        m = _SCOPE_RE.match(lines[j])
        if not m:
            continue
        indent = len(m.group(1).expandtabs())
        if limit is None or indent < limit:
            found.append(lines[j].strip())
            limit = indent
            if indent == 0 or len(found) >= MAX_SCOPE_DEPTH:
                break
    return list(reversed(found))


def build(files):
    """衝突ファイル {path: 全文} から、塊の一覧と差し戻し用の分解を作る.

    戻り値: dict(hunks=[...], segments={path: segs})
    hunks の各要素: id ('<path>#<n>'), path, scope (所属の見出しのリスト),
    line (塊の 1 行目の行番号, 1 始まり), before, ours, base, theirs, after
    """
    hunks = []
    segments = {}
    for path, text in files.items():
        segs = parse(text)
        segments[path] = segs
        lines = text.splitlines(keepends=True)
        n = 0
        for seg in segs:
            if isinstance(seg, str):
                continue
            n += 1
            seg['id'] = '%s#%d' % (path, n)
            s, e = seg['start'], seg['end']
            hunks.append({
                'id': seg['id'], 'path': path,
                'scope': _scope(lines, s), 'line': s + 1,
                'before': ''.join(lines[max(0, s - CONTEXT_LINES):s]),
                'ours': seg['ours'], 'base': seg['base'],
                'theirs': seg['theirs'],
                'after': ''.join(lines[e:e + CONTEXT_LINES]),
            })
    return {'hunks': hunks, 'segments': segments}


def estimate_output_tokens(hunks):
    """統合の出力の見積もり (トークン)。両側を残す最悪の長さで数える."""
    total = 0
    for h in hunks:
        b = len((h['ours'] + h['theirs']).encode('utf-8'))
        total += b / _BYTES_PER_TOKEN * _JSON_OVERHEAD + _PER_HUNK_TOKENS
    return int(total) + _SUMMARY_TOKENS


def explain_excerpt(files, limit_chars=60000):
    """衝突の説明用の抜粋 {path: 抜粋} (全文の代わりに渡す).

    大きいファイルの全文は説明の入力上限に収まらず、以前は「(省略)」に
    なって何も説明できなかった。塊と前後の数行だけを並べる。
    """
    out = {}
    total = 0
    for path, text in files.items():
        lines = text.splitlines(keepends=True)
        try:
            segs = parse(text)
        except HunkParseError:
            segs = []
        parts = []
        for seg in segs:
            if isinstance(seg, str):
                continue
            s, e = seg['start'], seg['end']
            scope = _scope(lines, s)
            head = '--- %d 行目付近%s ---\n' % (
                s + 1, (' (%s)' % ' > '.join(scope)) if scope else '')
            body = ''.join(lines[max(0, s - EXPLAIN_CONTEXT_LINES):
                                 e + EXPLAIN_CONTEXT_LINES])
            parts.append(head + body)
        excerpt = '\n'.join(parts) or text
        if total + len(excerpt) > limit_chars:
            excerpt = excerpt[:max(0, limit_chars - total)] + '\n(以下省略)'
        total += len(excerpt)
        out[path] = excerpt
    return out


def has_markers(text):
    return bool(_MARKER_RE.search(text))


def splice(segments, resolved):
    """塊ごとの解決 {id: 置き換える文} を差し戻した全文 {path: 全文} を返す.

    resolved に足りない塊・余分な塊があれば ValueError (どれかを書き残して
    中途半端なファイルを作らない)。
    """
    expected = {seg['id'] for segs in segments.values()
                for seg in segs if not isinstance(seg, str)}
    got = set(resolved)
    if got != expected:
        missing = sorted(expected - got)
        extra = sorted(got - expected)
        raise ValueError('missing=%s extra=%s' % (missing, extra))
    out = {}
    for path, segs in segments.items():
        buf = []
        for k, seg in enumerate(segs):
            if isinstance(seg, str):
                buf.append(seg)
                continue
            text = resolved[seg['id']]
            # 後ろに地の文が続くのに改行で終わっていないと、次の行と
            # くっついてしまう
            if text and not text.endswith('\n') and k + 1 < len(segs):
                text += '\n'
            buf.append(text)
        out[path] = ''.join(buf)
    return out


def syntax_error(path, text):
    """差し戻した全文の文法の誤り (読める種類だけ)。無ければ None."""
    if path.endswith('.py'):
        try:
            ast.parse(text, filename=path)
        except SyntaxError as e:
            return '%s 行目: %s' % (e.lineno, e.msg)
    elif path.endswith('.json'):
        try:
            json.loads(text)
        except ValueError as e:
            return str(e)
    return None
