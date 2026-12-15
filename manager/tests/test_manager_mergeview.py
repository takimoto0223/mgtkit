"""manager/mergeview.py のテスト (方針ごとの図の座標と説明)。"""
import pytest

from manager import mergeview

FACTS = {
    'base_tag': 'v2.14',
    'main_hits': ['#215 RC柱・壁の断面算定で、原典(MATLAB)どおりに移して'
                  'いた計算の誤りを7点直した。'],
    'main_other': 0,
    'places': [('ratio_pipeline.py', 2, ['run_steel_check']),
               ('rc_check.py', 14, ['E_RC_AIJ', 'SA_RW4_HMD', '_mcolon'])],
    'hunks': 16,
    'mine_files': ['app.py', 'rc_check.py', 'ratio_pipeline.py',
                   'static/app.js'],
    'main_files': ['rc_check.py', 'ratio_pipeline.py'],
}
PR = '#218 検定比クリックで検定詳細を表示に'
POLICIES = ['both', 'ours', 'theirs', None]


def _overlap(a, b):
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


@pytest.mark.parametrize('policy', POLICIES)
@pytest.mark.parametrize('hits', [0, 1, 3])
@pytest.mark.parametrize('width', [530, 560])
def test_labels_do_not_overlap_and_fit(policy, hits, width):
    facts = dict(FACTS, main_hits=['#%d 更新' % i for i in range(hits)])
    g = mergeview.geometry(facts, PR, policy, width)
    boxes = [lb[:4] for lb in g['labels'].values()] + [g['chip']]
    for i, a in enumerate(boxes):
        assert 0 <= a[0] and a[2] <= width + 0.5, a
        for b in boxes[i + 1:]:
            assert not _overlap(a, b), (a, b)
    # 文字は線 (最新版・提出) に掛からない
    for x0, y0, x1, y1, _ in g['labels'].values():
        assert not (y0 < mergeview.RAIL_Y + 2 and y1 > mergeview.RAIL_Y - 2)
        assert not (y0 < mergeview.BRANCH_Y + 2
                    and y1 > mergeview.BRANCH_Y - 2) or x0 > g['merge'][0]
    assert g['height'] >= max(lb[3] for lb in g['labels'].values())
    # 生きる / 戻る・入らないの札は、方針を選んだときだけ出る
    assert ('chip_status' in g['labels']) == (policy is not None)
    assert ('hit_status' in g['labels']) == (policy is not None
                                             and hits > 0)


def test_lines_connect():
    g = mergeview.geometry(FACTS, PR, 'both')
    p = g['branch_path']
    assert p[0] == (g['base'][0], g['base'][1] + mergeview.NODE_R)
    assert p[-1] == (g['chip'][0], mergeview.BRANCH_Y)     # 箱の左に横から入る
    assert p[1][0] == p[0][0] and p[2][1] == p[3][1]          # 縦 → 横
    ax, _, tip = g['arrow']
    assert ax == g['merge'][0]
    assert tip == g['merge'][1] - mergeview.MERGE_R - 1      # 矢先は点の手前
    assert g['chip'][2] < g['merge'][0] - mergeview.MERGE_R  # 箱と点が離れる
    # ② 青い道は ① の点から右へ進み、縦に上がって黒い道の ② の点に入る
    q = g['join_path']
    assert q[0] == (g['merge'][0] + mergeview.MERGE_R, mergeview.BRANCH_Y)
    assert q[1][1] == q[0][1] and q[2][0] == q[3][0]          # 横 → 縦
    assert q[-1] == (g['join'][0], g['join'][1] + mergeview.NODE_R)
    assert g['merge'][0] < g['join'][0]
    # 合わせる線の札は、戻る縦の線にも合わせる線にも掛からない
    a = g['labels']['arrow']
    assert a[2] < ax


def test_explain_says_which_change_survives():
    # 衝突 = 同じ所を両方が変えた。方針ごとに、最新版の更新と提出の
    # それぞれが生きるか・戻る / 入らないかを 1 行ずつ
    def rows(policy):
        return [(k, who, what) for k, who, what, _ in
                mergeview.explain(FACTS, policy, PR)]
    assert rows('both') == [('keep', '#215 (最新版の変更)', '生きる'),
                            ('keep', '#218 (あなたの変更)', '生きる')]
    # 「重なるファイルでは」は狭く読めるので、相手の番号で「#215 と重なる
    # ファイルは」と言う (管理者 2026-12)
    assert rows('ours') == [('loss', '#215 (最新版の変更)',
                             '#218 と重なるファイルは古い形に戻る'),
                            ('keep', '#218 (あなたの変更)', '生きる')]
    assert rows('theirs') == [('keep', '#215 (最新版の変更)', '生きる'),
                              ('loss', '#218 (あなたの変更)',
                               '#215 と重なるファイルは入らない')]
    assert '#215 と重ならないファイルは入る' in \
        mergeview.explain(FACTS, 'theirs', PR)[1][3]
    ours_note = mergeview.explain(FACTS, 'ours', PR)[0][3]
    assert 'rc_check.py' in ours_note and '#215 が入る前' in ours_note
    assert '16 か所' in mergeview.explain(FACTS, 'both', PR)[0][3]
    assert mergeview.explain(FACTS, None, PR)[0][0] == 'none'


@pytest.mark.parametrize('policy, hit, chip', [
    ('both', 'keep', 'keep'), ('ours', 'loss', 'keep'),
    ('theirs', 'keep', 'loss')])
def test_figure_marks_match_the_rows(policy, hit, chip):
    g = mergeview.geometry(FACTS, PR, policy)
    assert g['status'] == {'hit_status': hit, 'chip_status': chip}


def test_arrow_label_says_what_ours_leaves_out():
    assert '重なるファイルを除く' in \
        mergeview.geometry(FACTS, PR, 'ours')['labels']['arrow'][4]
    assert '除く' not in \
        mergeview.geometry(FACTS, PR, 'both')['labels']['arrow'][4]


@pytest.mark.parametrize('policy', POLICIES)
def test_build_with_missing_facts(policy):
    # 材料が取れなかったときも図は描ける
    assert mergeview.build({}, PR, policy) is not None
    assert mergeview.build(FACTS, PR, policy, width=530) is not None


def test_file_table_splits_by_overlap():
    t = mergeview.file_table(FACTS, 'theirs', PR)
    assert t == [('#215 (最新版の変更)', ['rc_check.py', 'ratio_pipeline.py'],
                  []),
                 ('#218 (あなたの変更)', ['app.py', 'static/app.js'],
                  ['rc_check.py', 'ratio_pipeline.py'])]
    t = mergeview.file_table(FACTS, 'ours', PR)
    assert t[0] == ('#215 (最新版の変更)', [],
                    ['rc_check.py', 'ratio_pipeline.py'])
    assert t[1][2] == []
    assert all(not lose for _, _, lose in
               mergeview.file_table(FACTS, 'both', PR))
    assert mergeview.file_table(FACTS, None, PR) == []
    assert mergeview.file_table({}, 'theirs', PR) == []   # 材料なし → 表なし


def test_theirs_with_every_file_overlapping_says_nothing_changes():
    # 提出の変更が全部重なるファイルの中なら、押しても中身は最新版のまま
    facts = dict(FACTS, mine_files=['rc_check.py', 'ratio_pipeline.py'])
    assert '中身は最新版のまま' in mergeview.explain(facts, 'theirs', PR)[1][3]
