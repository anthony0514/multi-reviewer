"""
Build a defect deck (.pptx) from the review tool's output - only frames where boxes were drawn.

  python make_ppt.py 20261115                 # crack GT (Space)
  python make_ppt.py 20261115 --cat special   # unusual defects (Q)

Reads   F:\\인도네시아 데이터\\<date>\\GT_main_c1  (or special_defects)
Writes  F:\\인도네시아 데이터\\<date>\\<date>_<label>_<N>건.pptx
Only reads the GT folders; writes one new .pptx.
"""
import argparse, json, re, sys
from datetime import datetime
from pathlib import Path

from PIL import Image
from pptx import Presentation
from pptx.chart.data import XyChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_AXIS_CROSSES, XL_CHART_TYPE, XL_MARKER_STYLE
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
from pptx.util import Inches, Pt, Emu

BASE = Path(r'F:\인도네시아 데이터')
CATS = {'crack': ('GT_main_c1', '크랙 GT', 'C62828'), 'special': ('special_defects', '특이 불량', '7B1FA2')}
FONT = 'Malgun Gothic'
INK, MUTED, PANEL, DARK, WHITE = '263238', '607D8B', 'F1F4F6', '1C2529', 'FFFFFF'
W, H = Inches(13.333), Inches(7.5)


def rgb(h):
    return RGBColor.from_string(h)


def text(slide, x, y, w, h, runs, size=14, color=INK, bold=False, align=PP_ALIGN.LEFT,
         anchor=MSO_ANCHOR.TOP, name=None):
    """runs: str, or list of paragraphs; a paragraph is str or list of (text, {opts})."""
    tb = slide.shapes.add_textbox(x, y, w, h)
    if name:
        tb.name = name
    tf = tb.text_frame
    tf.word_wrap = True
    tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
    tf.vertical_anchor = anchor
    paras = runs if isinstance(runs, list) else [runs]
    for i, para in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        for t, o in ([(para, {})] if isinstance(para, str) else para):
            r = p.add_run()
            r.text = t
            f = r.font
            f.name = FONT
            f.size = Pt(o.get('size', size))
            f.bold = o.get('bold', bold)
            f.color.rgb = rgb(o.get('color', color))
        if 'space' in (para[0][1] if not isinstance(para, str) and para else {}):
            p.space_after = Pt(para[0][1]['space'])
    return tb


def rect(slide, x, y, w, h, fill, shape=MSO_SHAPE.RECTANGLE, name=None):
    s = slide.shapes.add_shape(shape, x, y, w, h)
    s.fill.solid()
    s.fill.fore_color.rgb = rgb(fill)
    s.line.fill.background()
    s.shadow.inherit = False
    if name:
        s.name = name
    return s


def picture_fit(slide, path, x, y, w, h, name=None):
    """Insert an image scaled to fit (x,y,w,h), centred; returns the picture."""
    iw, ih = Image.open(path).size
    s = min(w / iw, h / ih)
    pw, ph = int(iw * s), int(ih * s)
    pic = slide.shapes.add_picture(str(path), x + (w - pw) // 2, y + (h - ph) // 2, pw, ph)
    if name:
        pic.name = name
    return pic


def hhmmss(name):
    return f'{name[0:2]}:{name[2:4]}:{name[4:6]}.{name[7:10]}'


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('date', help='e.g. 20261115')
    ap.add_argument('--cat', choices=list(CATS), default='crack')
    ap.add_argument('--base', default=str(BASE))
    a = ap.parse_args()
    try:
        out = build(Path(a.base) / a.date, a.cat, a.date)
    except ValueError as e:
        sys.exit(str(e))
    print(f'saved: {out}')


def build(result_dir, cat='crack', date=None):
    """result_dir holds GT_main_c1 / special_defects. Returns the saved .pptx path."""
    result_dir = Path(result_dir)
    sub, label, accent = CATS[cat]
    root = result_dir / sub
    date = date if date and re.fullmatch(r'\d{8}', date) else (
        result_dir.name if re.fullmatch(r'\d{8}', result_dir.name) else datetime.now().strftime('%Y%m%d'))
    try:
        marks = json.load(open(root / 'marks.json', encoding='utf-8'))
    except FileNotFoundError:
        raise ValueError(f'아직 저장한 {label}이(가) 없습니다.')
    items = []
    for k in sorted(marks):
        m = marks[k]
        ann = root / m['folder'] / 'annot' / 'annotated.jpg'
        if m.get('n_boxes') and ann.is_file():
            crops = sorted((root / m['folder'] / 'annot').glob('crop_*.jpg'))
            items.append((m, ann, crops))
    if not items:
        raise ValueError(f'박스를 그린 {label}이(가) 없습니다. 사진에 마우스로 불량 영역을 표시한 것만 PPT에 들어갑니다.')
    day = datetime.strptime(date, '%Y%m%d')
    day_txt = f'{day.year}.{day.month:02d}.{day.day:02d}'
    print(f'{len(items)} of {len(marks)} marks have boxes')

    prs = Presentation()
    prs.slide_width, prs.slide_height = W, H
    blank = prs.slide_layouts[6]

    # ---- cover ----
    s = prs.slides.add_slide(blank)
    rect(s, 0, 0, W, H, DARK, name='background')
    first = items[0][1].parent.parent / 'subcam' / items[0][0]['c1']
    text(s, Inches(0.8), Inches(2.2), Inches(11.5), Inches(1.0),
         f'{label} 불량 영역 정리', size=44, color=WHITE, bold=True, name='title')
    text(s, Inches(0.8), Inches(3.35), Inches(11.5), Inches(0.6),
         f'{day_txt} · 인도네시아 도로 촬영 · 서브카메라(c1) 전방', size=20, color='B0BEC5', name='subtitle')
    tag = rect(s, Inches(0.8), Inches(4.4), Inches(2.6), Inches(0.9), accent, MSO_SHAPE.ROUNDED_RECTANGLE, name='count tag')
    tf = tag.text_frame
    tf.margin_left = tf.margin_right = 0
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    r = p.add_run(); r.text = f'{len(items)}건'
    r.font.name, r.font.size, r.font.bold, r.font.color.rgb = FONT, Pt(32), True, rgb(WHITE)

    # ---- summary ----
    s = prs.slides.add_slide(blank)
    text(s, Inches(0.6), Inches(0.45), Inches(12), Inches(0.8), '한눈에 보기', size=36, bold=True, name='title')
    t0, t1 = items[0][0]['c1'], items[-1][0]['c1']
    speeds = [m['speed_kmh'] for m, _, _ in items if m.get('speed_kmh') is not None]
    nbox = sum(m['n_boxes'] for m, _, _ in items)
    stats = [(f'{len(items)}', '표시한 사진'), (f'{nbox}', '불량 영역(박스)'),
             (f'{hhmmss(t0)[:5]}–{hhmmss(t1)[:5]}', '촬영 시간대'),
             (f'{min(speeds):.0f}–{max(speeds):.0f}' if speeds else '-', '주행 속도 (km/h)')]
    for i, (big, small) in enumerate(stats):
        y = Inches(1.55 + i * 1.35)
        rect(s, Inches(0.6), y, Inches(4.2), Inches(1.15), PANEL, MSO_SHAPE.ROUNDED_RECTANGLE, name=f'stat card {i+1}')
        text(s, Inches(0.9), y + Inches(0.12), Inches(3.7), Inches(0.6), big, size=30, bold=True, color=accent, name=f'stat {i+1}')
        text(s, Inches(0.9), y + Inches(0.72), Inches(3.7), Inches(0.35), small, size=12, color=MUTED, name=f'stat label {i+1}')
    pts = [(m['lon'], m['lat']) for m, _, _ in items if m.get('lat') is not None]
    if pts:
        cd = XyChartData()
        ser = cd.add_series('불량 위치')
        for lon, lat in pts:
            ser.add_data_point(lon, lat)
        gf = s.shapes.add_chart(XL_CHART_TYPE.XY_SCATTER, Inches(5.3), Inches(1.45), Inches(7.4), Inches(5.6), cd)
        gf.name = 'location chart'
        ch = gf.chart
        ch.has_legend = False
        ch.has_title = True
        ch.chart_title.text_frame.text = 'GPS 위치 (경도 × 위도)'
        tr = ch.chart_title.text_frame.paragraphs[0].runs[0].font
        tr.name, tr.size, tr.bold, tr.color.rgb = FONT, Pt(14), True, rgb(INK)
        sr = ch.series[0]
        sr.marker.style = XL_MARKER_STYLE.CIRCLE
        sr.marker.size = 9
        sr.marker.format.fill.solid(); sr.marker.format.fill.fore_color.rgb = rgb(accent)
        sr.marker.format.line.fill.background()
        sr.format.line.fill.background()
        lons, lats = [p[0] for p in pts], [p[1] for p in pts]
        pad_x, pad_y = (max(lons) - min(lons)) * 0.08 or 0.001, (max(lats) - min(lats)) * 0.08 or 0.001
        for ax, lo, hi, pad in ((ch.category_axis, min(lons), max(lons), pad_x),
                                (ch.value_axis, min(lats), max(lats), pad_y)):
            ax.minimum_scale, ax.maximum_scale = lo - pad, hi + pad
            ax.crosses = XL_AXIS_CROSSES.MINIMUM  # keep the other axis at the bottom/left edge
            ax.has_major_gridlines = ax is ch.value_axis
            if ax.has_major_gridlines:
                ax.major_gridlines.format.line.color.rgb = rgb('E0E6EA')
            ax.tick_labels.font.size = Pt(10)
            ax.tick_labels.font.color.rgb = rgb(MUTED)
            ax.tick_labels.font.name = FONT
            ax.tick_labels.number_format = '0.000'
            ax.tick_labels.number_format_is_linked = False
            ax.format.line.color.rgb = rgb('CFD8DC')

    # ---- one slide per marked frame ----
    for i, (m, ann, crops) in enumerate(items, 1):
        s = prs.slides.add_slide(blank)
        text(s, Inches(0.5), Inches(0.35), Inches(9.2), Inches(0.7),
             [[(f'#{i:02d}  ', {'color': accent}), (hhmmss(m['c1']), {})]], size=30, bold=True, name='title')
        memo = (m.get('memo') or '').strip()
        if memo:
            text(s, Inches(0.5), Inches(0.98), Inches(9.2), Inches(0.4), memo, size=16, color=MUTED, name='memo')
        picture_fit(s, ann, Inches(0.5), Inches(1.3), Inches(9.1), Inches(5.12), name='annotated image')
        # right panel: zoomed crops, then facts directly under them
        px, pw = Inches(9.95), Inches(2.9)
        rect(s, px, Inches(0.35), pw, Inches(6.8), PANEL, MSO_SHAPE.ROUNDED_RECTANGLE, name='side panel')
        ix, iw = px + Inches(0.2), pw - Inches(0.4)
        text(s, ix, Inches(0.6), iw, Inches(0.3), '확대', size=12, bold=True, color=MUTED, name='crop label')
        show = crops[:2]
        ch_ = Inches(2.6) if len(show) == 1 else Inches(1.6) if len(crops) == 2 else Inches(1.4)
        y = Inches(0.98)
        for j, c in enumerate(show):
            pic = picture_fit(s, c, ix, y, iw, ch_, name=f'crop {j+1}')
            b = rect(s, pic.left, pic.top, Inches(0.3), Inches(0.3), 'FF1744', name=f'crop {j+1} number')
            btf = b.text_frame
            btf.margin_left = btf.margin_right = btf.margin_top = btf.margin_bottom = 0
            btf.vertical_anchor = MSO_ANCHOR.MIDDLE
            bp = btf.paragraphs[0]; bp.alignment = PP_ALIGN.CENTER
            br = bp.add_run(); br.text = str(j + 1)
            br.font.name, br.font.size, br.font.bold, br.font.color.rgb = FONT, Pt(12), True, rgb(WHITE)
            y = pic.top + pic.height + Inches(0.15)
        if len(crops) > 2:
            text(s, ix, y, iw, Inches(0.3), f'+ 박스 {len(crops) - 2}개 더 (annot 폴더)', size=10, color=MUTED, name='more crops')
            y += Inches(0.35)
        y += Inches(0.2)
        facts = [('박스', f"{m['n_boxes']}개"),
                 ('속도', f"{m['speed_kmh']:.0f} km/h" if m.get('speed_kmh') is not None else '-'),
                 ('위도', f"{m['lat']:.6f}" if m.get('lat') is not None else '-'),
                 ('경도', f"{m['lon']:.6f}" if m.get('lon') is not None else '-'),
                 ('Main', f"{m.get('n_main', '-')}장 저장")]
        row = Inches(0.33)
        for r_, (k, v) in enumerate(facts):
            text(s, ix, y + r_ * row, Inches(0.7), row, k, size=11, color=MUTED, name=f'fact key {r_+1}')
            text(s, ix + Inches(0.75), y + r_ * row, iw - Inches(0.75), row, v, size=12, bold=True, name=f'fact {r_+1}')
        text(s, ix, Inches(6.62), iw, Inches(0.35), m['c1'], size=10, color=MUTED, name='file name')
        text(s, Inches(0.5), Inches(6.62), Inches(9.1), Inches(0.35),
             f'{day_txt} · {label} · {i}/{len(items)}', size=10, color=MUTED, name='footer')
        s.notes_slide.notes_text_frame.text = (  # noqa
            f"폴더: {root / m['folder']}\nMain 기준 프레임: {m.get('main_center')}\n"
            f"박스(px x,y,w,h): " + ' / '.join(f"{b['x']},{b['y']},{b['w']},{b['h']}" for b in m.get('boxes') or []))

    out = result_dir / f'{date}_{label.replace(" ", "")}_{len(items)}건.pptx'
    try:
        prs.save(out)
    except PermissionError:
        raise ValueError(f'{out.name} 파일이 PowerPoint에서 열려 있어 저장할 수 없습니다. 닫고 다시 눌러주세요.')
    return out


if __name__ == '__main__':
    main()
