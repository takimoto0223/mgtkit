# -*- coding: utf-8 -*-
"""統合ダイアログの「押したらどうなるか」の図と説明 (承認タブ).

「両方の機能を残す」「あなたの機能を優先」「最新版を優先」の言葉だけでは、
押したあと何が残り何が入らないかが想像できない (管理者 2026-12)。選んだ
方針ごとに、最新版の流れ・元にした版・提出・取り込む向きを図で描き、
その下に、最新版の更新 (#215 など) と提出のそれぞれが「生きる」か
「古い形に書き戻される / 入らない」かを、同じ型の 2 行で添える
(衝突とは同じ所を両方が変えたこと。知りたいのはどちらが生きるか)。

材料は conflicts.merge_facts (統合の調査のときに git から取る)。
線の描き方は docs/図の作法.md (縦横と丸い角・線の終点と矢先の根元を
一致させる)。位置は描く座標で決め、重ならないことはテストで確かめる。
色: 橙は「入らないもの」だけに使う。統合した版はどの方針でも青。
"""
import flet as ft
import flet.canvas as cv

from .historyview import _arrow_head, _est_w, _fill, _stroke

WIDTH = 560
RAIL_Y = 40          # 最新版の線
BRANCH_Y = 112       # 提出の線
RAIL_X0 = 52         # 線の左端 (左に「最新版」「提出」の文字)
BASE_X = 76          # 元にした版の点
NODE_R = 7
MERGE_R = 9
CORNER_R = 12        # 分かれる線の角の丸み
CHIP_H = 28
ARROW_LEN = 9        # 矢先の長さ (historyview._arrow_head と同じ)
MAX_HIT_NODES = 3
HIT_TITLE_MAX = 16   # 図の札に出す最新版の題の字数

INK = '#1f2937'
SUB = '#4b5563'
GREEN = '#15803d'
BLUE = '#2563eb'
CHIP_BG = '#dbeafe'
LOSS = '#c2410c'
LOSS_BG = '#fff7ed'
MUTED = '#9ca3af'

# 図の札: 衝突とは「同じ所を両方が変えた」こと。方針ごとに、最新版の更新
# (#215 など) と提出のそれぞれが生きるか・古い形に戻る / 入らないかを言う。
# 「重なるファイルでは」は「重なった所だけ」と狭く読めたので、相手の番号を
# 出して「#215 と重なるファイルは」と書く (管理者 2026-12)
KEEP = '✓ 生きる'
# 黒い道 (最新版) は切れない。青い道 (提出) は ① で最新版を合わせ、② 承認が
# そろうと黒い道に戻って、そこから先が新しい最新版になる (管理者 2026-12:
# 「黒と青の道の先を示す」)
JOIN_NOTE = '② 承認がそろうと、青い道が黒い道に戻り、そこから先が新しい最新版'
NO_POLICY_LABEL = '方針を選ぶと、ここに結果を描きます'


def _short(title, limit=HIT_TITLE_MAX):
    return title if len(title) <= limit else title[:limit] + '…'


def _hit_status(facts, policy, pr_label):
    if policy == 'ours':
        return 'loss', '× %s と重なるファイルは古い形に戻る' % _mine(pr_label)
    return 'keep', KEEP


def _chip_status(facts, policy):
    if policy == 'theirs':
        return 'loss', '× %s と重なるファイルは入らない' % _hit_names(facts)
    return 'keep', KEEP


def _box(x, y, text, size):
    return (x, y, x + _est_w(text, size), y + size + 4, text)


def geometry(facts, pr_label, policy, width=WIDTH):
    """図の部品の座標 (描画とテストで共用).

    戻り値: dict(height, base, hits, merge, join, chip, chip_label,
    branch_path, join_path, arrow=(x, y_from, y_tip),
    labels={名前: (x0, y0, x1, y1, 文字)}, status={名前: 'keep'/'loss'})
    """
    merge_x = width - 170     # ① 最新版を合わせる点 (提出の道の上)
    join_x = width - 50       # ② 承認後に黒い道へ戻る点
    hits = facts.get('main_hits') or []
    n = min(len(hits), MAX_HIT_NODES)
    lo, hi = BASE_X + 150, merge_x - 40
    if n == 1:
        hit_xs = [(lo + hi) / 2]
    else:
        hit_xs = [lo + (hi - lo) * i / max(1, n - 1) for i in range(n)]
    chip_x0 = BASE_X + 34
    chip_x1 = merge_x - MERGE_R - 30
    chip = (chip_x0, BRANCH_Y - CHIP_H / 2, chip_x1, BRANCH_Y + CHIP_H / 2)
    tip_y = BRANCH_Y - MERGE_R - 1
    labels = {}

    tag = facts.get('base_tag') or ''
    base = _box(RAIL_X0, RAIL_Y - 30,
                ('%s (元にした版)' % tag) if tag else '元にした版', 11.5)
    if hit_xs:
        # 元にした版の札は、最新版の更新の札の手前で切る
        base = base[:2] + (min(base[2], hit_xs[0] - 18),) + base[3:]
    labels['base'] = base
    if hit_xs:
        more = len(hits) - 1
        text = _short(hits[-1]) + (' ほか %d 件' % more if more > 0 else '')
        hit = _box(hit_xs[0] - 6, RAIL_Y - 30, text, 11.5)
        # ② の札の手前で切る
        labels['hit'] = hit[:2] + (min(hit[2], join_x - 14),) + hit[3:]
    labels['join'] = _box(join_x - 6, RAIL_Y - 30, '②', 11.5)
    arrow_text = ('① 最新版をここで合わせる (重なるファイルを除く)'
                  if policy == 'ours' else '① 最新版をここで合わせる')
    aw = _est_w(arrow_text, 11)
    # 札は合わせる線の左、矢先の近くに置き、最新版の線の下を
    # 「生きる / 戻る」の札に空ける
    ay = tip_y - 20
    labels['arrow'] = (merge_x - 8 - aw, ay, merge_x - 8, ay + 15, arrow_text)
    status = {}
    if policy and hit_xs:
        # 最新版の更新 (#215 など) が生きるか、古い形に書き戻されるか
        kind, text = _hit_status(facts, policy, pr_label)
        w = _est_w(text, 11)
        x0 = max(RAIL_X0, hit_xs[-1] - w / 2)
        labels['hit_status'] = (x0, RAIL_Y + NODE_R + 4, x0 + w,
                                RAIL_Y + NODE_R + 19, text)
        status['hit_status'] = kind
    if policy:
        # 提出 (あなたの変更) が生きるか、入らないか。箱の下の左に置く
        kind, text = _chip_status(facts, policy)
        w = _est_w(text, 11)
        labels['chip_status'] = (chip_x0, chip[3] + 3, chip_x0 + w,
                                 chip[3] + 18, text)
        status['chip_status'] = kind
    note = JOIN_NOTE if policy else NO_POLICY_LABEL
    # 箱の下の札 (生きる / 入らない) の次の段に置く (幅 530 で並べると重なる)
    ry = chip[3] + 22
    nw = min(_est_w(note, 11), width - RAIL_X0)
    labels['join_note'] = (RAIL_X0, ry, RAIL_X0 + nw, ry + 14, note)
    return {
        'height': ry + 20,
        'base': (BASE_X, RAIL_Y),
        'hits': [(x, RAIL_Y) for x in hit_xs],
        'merge': (merge_x, BRANCH_Y),
        'join': (join_x, RAIL_Y),
        'chip': chip,
        'chip_label': pr_label,
        # 元にした版から縦に下り、丸い角で右へ曲がって提出の箱の左に入る
        'branch_path': [(BASE_X, RAIL_Y + NODE_R),
                        (BASE_X, BRANCH_Y - CORNER_R),
                        (BASE_X + CORNER_R, BRANCH_Y),
                        (chip_x0, BRANCH_Y)],
        # ① の点から右へ進み、丸い角で上へ曲がって ② で黒い道に戻る
        'join_path': [(merge_x + MERGE_R, BRANCH_Y),
                      (join_x - CORNER_R, BRANCH_Y),
                      (join_x, BRANCH_Y - CORNER_R),
                      (join_x, RAIL_Y + NODE_R)],
        'arrow': (merge_x, RAIL_Y + 2, tip_y),
        'labels': labels,
        'status': status,
    }


def build_figure(facts, pr_label, policy, width=WIDTH, font_family=None):
    """方針ごとの図 (cv.Canvas)."""
    g = geometry(facts, pr_label, policy, width)
    lb = g['labels']

    def text(box, size, col, weight=None, strike=False):
        x0, y0, x1, _, value = box
        return cv.Text(x0, y0, value, style=ft.TextStyle(
            size=size, color=col, weight=weight, font_family=font_family,
            decoration=(ft.TextDecoration.LINE_THROUGH if strike
                        else None), decoration_color=LOSS),
            max_lines=1, max_width=x1 - x0 + 2, ellipsis='…')

    s = [cv.Text(0, RAIL_Y - 8, '最新版', style=ft.TextStyle(
             size=12, color=INK, weight=ft.FontWeight.BOLD,
             font_family=font_family)),
         cv.Text(0, BRANCH_Y - 8, '提出', style=ft.TextStyle(
             size=12, color=BLUE, weight=ft.FontWeight.BOLD,
             font_family=font_family)),
         cv.Line(RAIL_X0, RAIL_Y, width - 8, RAIL_Y, paint=_stroke(INK, 4))]
    bx, by = g['base']
    s.append(cv.Circle(bx, by, NODE_R, paint=_fill(INK)))
    s.append(text(lb['base'], 11.5, SUB))
    lost_main = policy == 'ours'
    for (hx, hy) in g['hits']:
        if lost_main:
            # 入らない更新: 白抜きの丸に × (点の色だけでは読めない)
            s.append(cv.Circle(hx, hy, NODE_R + 1, paint=_fill('#ffffff')))
            s.append(cv.Circle(hx, hy, NODE_R + 1, paint=_stroke(LOSS, 2)))
            d = NODE_R - 3
            s.append(cv.Line(hx - d, hy - d, hx + d, hy + d,
                             paint=_stroke(LOSS, 2)))
            s.append(cv.Line(hx - d, hy + d, hx + d, hy - d,
                             paint=_stroke(LOSS, 2)))
        else:
            s.append(cv.Circle(hx, hy, NODE_R, paint=_fill(GREEN)))
    if 'hit' in lb:
        s.append(text(lb['hit'], 11.5, LOSS if lost_main else GREEN,
                      ft.FontWeight.BOLD, strike=lost_main))
    # 提出の線 (縦 → 丸い角 → 横)
    p = g['branch_path']
    s.append(cv.Path([
        cv.Path.MoveTo(*p[0]), cv.Path.LineTo(*p[1]),
        cv.Path.ArcTo(p[2][0], p[2][1], radius=CORNER_R, clockwise=False),
        cv.Path.LineTo(*p[3])], paint=_stroke(BLUE, 3)))
    # 提出の箱 (最新版を優先なら、入らないことを破線と取り消し線で示す)
    cx0, cy0, cx1, cy1 = g['chip']
    lost_sub = policy == 'theirs'
    s.append(cv.Rect(cx0, cy0, cx1 - cx0, cy1 - cy0, border_radius=7,
                     paint=_fill('#f3f4f6' if lost_sub else CHIP_BG)))
    s.append(cv.Rect(cx0, cy0, cx1 - cx0, cy1 - cy0, border_radius=7,
                     paint=_stroke(LOSS if lost_sub else BLUE, 1.6,
                                   dash=[5, 4] if lost_sub else None)))
    s.append(text((cx0 + 10, BRANCH_Y - 8, cx1 - 10, 0, g['chip_label']),
                  12, SUB if lost_sub else '#1e3a8a', ft.FontWeight.BOLD,
                  strike=lost_sub))
    for key, kind in g['status'].items():
        s.append(text(lb[key], 11, LOSS if kind == 'loss' else GREEN,
                      ft.FontWeight.BOLD))
    # 箱 → 統合の点 (どの方針でも青。橙は入らないものだけ)
    mx, my = g['merge']
    s.append(cv.Line(cx1, BRANCH_Y, mx - MERGE_R, BRANCH_Y,
                     paint=_stroke(BLUE, 3)))
    s.append(cv.Circle(mx, my, MERGE_R,
                       paint=_fill(BLUE if policy else MUTED)))
    # ① 最新版 → 合わせる点 (最新版の中身を提出の道へ持ってくる)。
    # 線の終点 = 矢先の根元
    ax, ay0, tip = g['arrow']
    s.append(cv.Line(ax, ay0, ax, tip - ARROW_LEN,
                     paint=_stroke(GREEN, 2.4)))
    s.append(_arrow_head(ax, tip, 1.5707963, GREEN))
    s.append(text(lb['arrow'], 11, GREEN, ft.FontWeight.BOLD))
    # ② 承認後に黒い道へ戻る (まだ先のことなので破線)
    q = g['join_path']
    s.append(cv.Path([
        cv.Path.MoveTo(*q[0]), cv.Path.LineTo(*q[1]),
        cv.Path.ArcTo(q[2][0], q[2][1], radius=CORNER_R, clockwise=False),
        cv.Path.LineTo(*q[3])],
        paint=_stroke(BLUE if policy else MUTED, 3, dash=[7, 5])))
    jx, jy = g['join']
    s.append(cv.Circle(jx, jy, NODE_R, paint=_fill('#ffffff')))
    s.append(cv.Circle(jx, jy, NODE_R, paint=_stroke(INK, 2.4)))
    s.append(text(lb['join'], 11.5, INK, ft.FontWeight.BOLD))
    s.append(text(lb['join_note'], 11, BLUE if policy else MUTED,
                  ft.FontWeight.BOLD if policy else None))
    return cv.Canvas(shapes=s, width=width, height=g['height'])


def _files(facts):
    return '・'.join(p for p, _, _ in facts.get('places') or []) or \
        '重なるファイル'


def _hit_names(facts):
    nums = [h.split(' ', 1)[0] for h in facts.get('main_hits') or []
            if h.startswith('#')]
    return '・'.join(nums) if nums else '最新版の更新'


def _mine(pr_label):
    head = (pr_label or '').split(' ', 1)[0]
    return head if head.startswith('#') else 'この提出'


def explain(facts, policy, pr_label=''):
    """図の下の行 [(種類, 誰の変更, どうなる, 補足)…].

    衝突とは、同じ所を最新版の更新 (#215 など) と提出の両方が変えたこと。
    方針ごとに、それぞれの変更が生きるか、古い形に書き戻される / 入らないか
    を 1 行ずつ言う。種類: 'keep' / 'loss' / 'none'。
    """
    n = facts.get('hunks') or 0
    files = _files(facts)
    hn, mn = _hit_names(facts), _mine(pr_label)
    hits = '%s (最新版の変更)' % hn
    mine = '%s (あなたの変更)' % mn
    table = file_table(facts, policy, pr_label)
    if policy == 'both':
        return [('keep', hits, '生きる',
                 '重なる %d か所は、AI が %s の直しの上にあなたの変更を'
                 '組み合わせて書き直す' % (n, hn)),
                ('keep', mine, '生きる', '')]
    if policy == 'ours':
        rest = ('%s と重ならないファイルは無い' % mn
                if table and not table[0][1] else
                '%s と重ならないファイルでは生きる' % mn)
        return [('loss', hits, '%s と重なるファイルは古い形に戻る' % mn,
                 '%s は、%s が入る前の形 (あなたの提出の中の形) に戻る。'
                 'ファイルの中の重ならない所も含む。%s' % (files, hn, rest)),
                ('keep', mine, '生きる', '')]
    if policy == 'theirs':
        if table and not table[1][1]:
            # 提出の変更が全部重なるファイルの中: 押しても中身は最新版のまま
            rest = ('%s と重ならないファイルは無いので、統合しても中身は'
                    '最新版のまま (承認だけやり直しになる)' % hn)
        else:
            rest = '%s と重ならないファイルは入る' % hn
        return [('keep', hits, '生きる', ''),
                ('loss', mine, '%s と重なるファイルは入らない' % hn,
                 '%s へのあなたの変更は、ファイルの中の重ならない所も含めて'
                 '捨てられる。%s' % (files, rest))]
    return [('none', '', '', '方針を選ぶと、押したあとにどうなるかを'
                             'ここに描きます。')]


def file_table(facts, policy, pr_label=''):
    """入るファイル / 入らないファイルの表 [(誰の変更, [入る], [入らない])…].

    重なるファイル (同じ所を両方が変えた = 衝突したファイル。places) は、
    方針で負けた側の変更がファイルごと入らない。両方が変えても別の所なら
    重ならず、両方入る。材料が無い・方針が未選択なら [] (表を出さない)。
    """
    mine_f = facts.get('mine_files') or []
    main_f = facts.get('main_files') or []
    over = {p for p, _, _ in facts.get('places') or []}
    if not policy or not (mine_f and main_f and over):
        return []
    hn = _hit_names(facts) + (' ほか' if facts.get('main_other') else '')

    def split(files, loses):
        if not loses:
            return (list(files), [])
        return ([f for f in files if f not in over],
                [f for f in files if f in over])
    return [('%s (最新版の変更)' % hn,) + split(main_f, policy == 'ours'),
            ('%s (あなたの変更)' % _mine(pr_label),)
            + split(mine_f, policy == 'theirs')]


def _file_table_view(rows):
    def cell(content, w=None, head=False):
        return ft.Container(content, width=w, expand=w is None,
                            padding=ft.Padding(8, 5, 8, 5),
                            bgcolor='#eef2f7' if head else None)

    def names(files, col):
        if not files:
            return ft.Text('なし', size=12, color=MUTED)
        return ft.Column([ft.Text(f, size=12, color=col, selectable=True)
                          for f in files], spacing=1, tight=True)

    bold = ft.FontWeight.BOLD
    lines = [ft.Row([cell(ft.Text('', size=12), 150, True),
                     cell(ft.Text('✓ 入るファイル', size=12, color=GREEN,
                                  weight=bold), head=True),
                     cell(ft.Text('× 入らないファイル', size=12, color=LOSS,
                                  weight=bold), head=True)], spacing=0)]
    for who, keep, lose in rows:
        lines.append(ft.Row([cell(ft.Text(who, size=12, color=INK,
                                          weight=bold), 150),
                             cell(names(keep, INK)),
                             cell(names(lose, LOSS))],
                            spacing=0,
                            vertical_alignment=ft.CrossAxisAlignment.START))
    return ft.Container(ft.Column(lines, spacing=0, tight=True),
                        border=ft.Border.all(1, '#e5e7eb'), border_radius=6)


COMMON_NOTE = ('どれを選んでも、統合のあと承認はやり直しになり、新しい β版で'
               '確かめ直します。正式版が変わるのは、承認がそろったあとです。')


def build(facts, pr_label, policy, width=WIDTH, font_family=None):
    """図 + 変更ごとの「生きる / 戻る・入らない」の枠 (ダイアログに入れる)."""
    rows = []
    for kind, who, what, note in explain(facts, policy, pr_label):
        if kind == 'none':
            rows.append(ft.Text(note, size=12.5, color=SUB))
            continue
        mark, col = ('✓ ', GREEN) if kind == 'keep' else ('× ', LOSS)
        spans = [ft.TextSpan(mark + who + ' → ',
                             ft.TextStyle(weight=ft.FontWeight.BOLD,
                                          color=INK)),
                 ft.TextSpan(what, ft.TextStyle(weight=ft.FontWeight.BOLD,
                                                color=col))]
        if note:
            spans.append(ft.TextSpan('。' + note, ft.TextStyle(
                color=LOSS if kind == 'loss' else SUB)))
        rows.append(ft.Text(spans=spans, size=12.5))
    table = file_table(facts, policy, pr_label)
    if table:
        rows.append(_file_table_view(table))
    return ft.Container(
        ft.Column([build_figure(facts, pr_label, policy, width,
                                font_family)] + rows,
                  spacing=6, tight=True),
        padding=ft.Padding(12, 10, 12, 10), border_radius=8,
        bgcolor='#f9fafb',
        border=ft.Border.all(1, '#e5e7eb'))
