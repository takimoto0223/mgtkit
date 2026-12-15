"""manager/mergehunks.py のテスト (衝突の塊の取り出しと差し戻し)。"""
import pytest

from manager import claude_helper, mergehunks

DIFF3 = (
    'import os\n'
    'class A:\n'
    '    def f(self, x):\n'
    '        a = 1\n'
    '<<<<<<< HEAD\n'
    '        b = x * 2\n'
    '||||||| merged common ancestors\n'
    '        b = x\n'
    '=======\n'
    '        b = x + 1\n'
    '>>>>>>> origin/main\n'
    '        return b\n'
    '\n'
    'def g():\n'
    '<<<<<<< HEAD\n'
    '    return 1\n'
    '=======\n'
    '    return 2\n'
    '>>>>>>> origin/main\n'
)


def test_parse_and_scope():
    plan = mergehunks.build({'m.py': DIFF3})
    h1, h2 = plan['hunks']
    assert h1['id'] == 'm.py#1' and h2['id'] == 'm.py#2'
    assert h1['ours'] == '        b = x * 2\n'
    assert h1['base'] == '        b = x\n'
    assert h1['theirs'] == '        b = x + 1\n'
    assert h1['scope'] == ['class A:', 'def f(self, x):']
    assert h1['line'] == 5
    assert 'a = 1' in h1['before'] and 'return b' in h1['after']
    assert h2['base'] is None and h2['scope'] == ['def g():']


def test_splice_rebuilds_the_file():
    plan = mergehunks.build({'m.py': DIFF3})
    out = mergehunks.splice(plan['segments'], {
        'm.py#1': '        b = x * 2 + 1',     # 改行なしでも次の行とくっつかない
        'm.py#2': '    return 3\n'})
    text = out['m.py']
    assert text.startswith('import os\nclass A:')
    assert '        b = x * 2 + 1\n        return b\n' in text
    assert text.endswith('def g():\n    return 3\n')
    assert not mergehunks.has_markers(text)
    assert mergehunks.syntax_error('m.py', text) is None


def test_splice_refuses_missing_or_extra():
    plan = mergehunks.build({'m.py': DIFF3})
    with pytest.raises(ValueError):
        mergehunks.splice(plan['segments'], {'m.py#1': 'x\n'})
    with pytest.raises(ValueError):
        mergehunks.splice(plan['segments'], {'m.py#1': '', 'm.py#2': '',
                                             'm.py#9': ''})


def test_unclosed_marker_is_an_error():
    with pytest.raises(mergehunks.HunkParseError):
        mergehunks.parse('<<<<<<< HEAD\na\n=======\nb\n')


def test_estimate_grows_with_conflicts_not_file_size():
    # #218: 24 万バイトのファイルでも、衝突が小さければ出力は小さい
    big = 'x = 1\n' * 40000 + DIFF3
    est = mergehunks.estimate_output_tokens(
        mergehunks.build({'big.py': big})['hunks'])
    assert est < 2000
    assert est < claude_helper.MERGE_MAX_TOKENS


def test_explain_excerpt_is_short_for_big_files():
    big = 'x = 1\n' * 40000 + DIFF3
    ex = mergehunks.explain_excerpt({'big.py': big})['big.py']
    assert len(ex) < 2000 and '<<<<<<< HEAD' in ex


class TestGenerateMergeFailures:
    """generate_merge の失敗は理由つきの ClaudeError (None を返さない)."""

    def _fake(self, monkeypatch, stop_reason, text):
        class _Text:
            type = 'text'

        class _Resp:
            usage = None
        _Text.text = text
        _Resp.stop_reason = stop_reason
        _Resp.content = [_Text()]

        class _Stream:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def get_final_message(self):
                return _Resp()

        class _Messages:
            def stream(self, **k):
                return _Stream()

        class _Client:
            messages = _Messages()
        monkeypatch.setattr(claude_helper, '_client',
                            lambda strict=False: _Client())

    HUNKS = mergehunks.build({'m.py': DIFF3})['hunks']

    def test_cut_off_is_too_large(self, monkeypatch):
        pytest.importorskip('anthropic')
        self._fake(monkeypatch, 'max_tokens', '{"summary": "途')
        with pytest.raises(claude_helper.ClaudeError) as e:
            claude_helper.generate_merge(self.HUNKS, '両方')
        assert e.value.too_large and '最後まで終わりません' in str(e.value)

    def test_ok(self, monkeypatch):
        pytest.importorskip('anthropic')
        self._fake(monkeypatch, 'end_turn',
                   '{"summary": "s", "hunks": [{"id": "m.py#1", '
                   '"resolved": "x\\n"}]}')
        got = claude_helper.generate_merge(self.HUNKS, '両方')
        assert got['hunks'][0]['id'] == 'm.py#1'

    def test_no_key_says_so(self, monkeypatch):
        monkeypatch.setattr(claude_helper.settings, 'api_key', lambda: '')
        with pytest.raises(claude_helper.ClaudeError, match='API キー'):
            claude_helper.generate_merge(self.HUNKS, '両方')
