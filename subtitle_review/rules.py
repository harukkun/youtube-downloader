"""Deterministic channel conventions applied after the LLM pass, so results stay consistent."""
import re
import unicodedata
from functools import lru_cache

# CapCut text size → em size in pixels on a 1080-wide canvas. Calibrated on 2026-11-18 with
# 카페24 단정해: "고등어 자체는 지금 익었어요" at size 16 renders 960px wide on one line.
EM_PX_PER_SIZE = 5.2817
REFERENCE_WIDTH = 1080

NATIVE = {'한두': '1~2', '두세': '2~3', '서너': '3~4', '대여섯': '5~6',
          '한': '1', '하나': '1', '두': '2', '둘': '2', '세': '3', '셋': '3', '석': '3', '네': '4', '넷': '4', '넉': '4',
          '다섯': '5', '여섯': '6', '일곱': '7', '여덟': '8', '아홉': '9', '열': '10'}
UNITS = ('숟가락', '숟갈', '스푼', '큰술', '작은술', '티스푼', '컵', '개', '장', '봉지', '봉', '알', '쪽', '꼬집', '줌',
         '리터', '그램', '마리', '토막', '조각', '통', '모', '대', '병', '캔', '팩', '방울')
_UNIT = '|'.join(sorted(UNITS, key=len, reverse=True))
_NATIVE = '|'.join(sorted(NATIVE, key=len, reverse=True))
NATIVE_UNIT = re.compile(rf'(?<![가-힣0-9])({_NATIVE})\s*({_UNIT})(?![가-힣])|(?<![가-힣0-9])({_NATIVE})\s*({_UNIT})(?=[가-힣])')
DIGIT_SPACE_UNIT = re.compile(rf'(?<![0-9])([0-9]+(?:~[0-9]+)?)\s+({_UNIT})')
TRAILING_ONE = re.compile(r'(?<=[가-힣] )하나$')
AUX_VERB = re.compile(r'([가-힣]*[아어여워와해])\s(주|줘|줬|드|보|봐|봤|놓|둬|두)(?=[가-힣])')


SENTENCE_END = re.compile(r'(다|요|죠|네|까|래|지)[?!~]*$')
# Mishearings CapCut makes constantly in cooking videos; safe to fix without the LLM.
SPELLING = [(re.compile(r'(?<![가-힣])(중|강|약)풀(?=[로에은이을]|$|\s)'), r'\1불'),
            (re.compile(r'(?<![가-힣])불\s?(키고|키세요|키면|키시고|킨)'), lambda m: '불 ' + {'키고': '켜고', '키세요': '켜세요', '키면': '켜면', '키시고': '켜시고', '킨': '켠'}[m.group(1)])]
FRACTION = re.compile(r'(?<![가-힣])(삼|사|오|육|칠|팔)분의\s*(일|1)(?![0-9])')
SINO = {'삼': '3', '사': '4', '오': '5', '육': '6', '칠': '7', '팔': '8'}
SPACED_RANGE = re.compile(rf'(?<![가-힣0-9])(한|두|서)\s+(두|세|너)(?=\s*(?:{_UNIT}))')
TRAILING_PUNCT = re.compile(r'[.,。]+$')
DEFAULT_FILLERS = '네, 자, 예, 어, 음, 에'
# CapCut UI stroke thickness 0~100 is stored as 0~0.2 (60 → 0.12).
STROKE_PER_UI = 0.2 / 100


def filler_words(spec):
    return tuple(w for w in re.split(r'[\s,]+', str(spec or '')) if w)


def strip_fillers(text, fillers):
    """Drop leading interjections ("자 자 불 넣으면" → "불 넣으면"). '' when nothing else is said.

    A filler that starts a counted amount ("네 개", "세 숟가락") is a number, not an interjection.
    """
    tokens = text.split()
    k = 0
    while k < len(tokens) and tokens[k].rstrip('.,!~') in fillers:
        nxt = tokens[k + 1] if k + 1 < len(tokens) else ''
        if re.match(rf'(?:{_UNIT})', nxt):
            break
        k += 1
    return ' '.join(tokens[k:]) if k else text


def numerals(text, attach=True):
    def native(m):
        word, unit = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        return NATIVE[word] + ('' if attach else ' ') + unit
    # "한 두 숟가락" is one range ("한두"), not "한" + "2숟가락".
    out = SPACED_RANGE.sub(lambda m: m.group(1) + m.group(2) if m.group(1) + m.group(2) in NATIVE else m.group(0), text)
    out = NATIVE_UNIT.sub(native, out)
    out = FRACTION.sub(lambda m: SINO[m.group(1)] + '분의 1', out)
    out = TRAILING_ONE.sub('1개', out)
    if attach:
        out = DIGIT_SPACE_UNIT.sub(lambda m: m.group(1) + m.group(2), out)
    return out


def spacing(text):
    return AUX_VERB.sub(lambda m: m.group(1) + m.group(2), text)


def normalize(text, attach_units=True):
    """Number and auxiliary-verb conventions; returns (text, categories applied)."""
    cats = []
    text = TRAILING_PUNCT.sub('', text.strip())
    fixed = text
    for pattern, repl in SPELLING:
        fixed = pattern.sub(repl, fixed)
    if fixed != text:
        cats.append('spelling')
        text = fixed
    out = numerals(text, attach_units)
    if out != text:
        cats.append('number')
    spaced = spacing(out)
    if spaced != out:
        cats.append('spacing')
    return spaced, cats


@lru_cache(maxsize=8)
def _font(path):
    from PIL import ImageFont
    return ImageFont.truetype(path, 100)


def width(text, font_path, size, canvas_width=REFERENCE_WIDTH):
    """Rendered single-line width in canvas pixels, or None when the font file is unavailable."""
    try:
        font = _font(font_path)
    except (OSError, ValueError, ImportError):
        return None
    return font.getlength(text) / 100 * size * EM_PX_PER_SIZE * canvas_width / REFERENCE_WIDTH


def split_lines(text, measure, limit, pause=None):
    """Split at spaces into parts that each fit ``limit``. [] if it already fits.

    Prefers the boundary where the speaker pauses longest (``pause(left_text)`` → seconds), then
    the most balanced one, so phrases like "한 번도" or "3분의 1" are not cut in the middle.
    """
    if measure(text) is None or measure(text) <= limit:
        return []
    tokens = text.split(' ')
    if len(tokens) < 2:
        return []
    candidates = []
    for k in range(1, len(tokens)):
        left, right = ' '.join(tokens[:k]), ' '.join(tokens[k:])
        widest = max(measure(left), measure(right))
        gap = round(pause(left), 1) if pause else 0.0
        a, b = tokens[k - 1], tokens[k]
        # Don't strand one-syllable words ("한 / 번도", "어 / …") or cut "3분의 / 1".
        clean = len(a) > 1 and len(b) > 1 and not a.endswith('의') and not a.isdigit()
        sentence_end = len(a) > 1 and bool(SENTENCE_END.search(a))
        candidates.append((widest <= limit, gap, sentence_end, clean, -widest, left, right))
    *_, left, right = max(candidates)
    return (split_lines(left, measure, limit, pause) or [left]) + (split_lines(right, measure, limit, pause) or [right])


def style_of(material, segment, canvas_height):
    import json
    try:
        style = json.loads(material['content'])['styles'][0]
    except (KeyError, IndexError, TypeError, ValueError):
        style = {}
    strokes = style.get('strokes') or []
    return {'size': style.get('size', material.get('font_size')), 'stroke': bool(strokes),
            'stroke_width': round(float(strokes[0].get('width', 0)), 4) if strokes else 0.0,
            'y': round(segment['clip']['transform']['y'] * canvas_height),
            'font': unicodedata.normalize('NFC', material.get('font_title') or ''),
            'box': float(material.get('fixed_width') or -1)}


def box_width(canvas_w, canvas_h):
    """CapCut's text-box width for the full viewport: it lays text out on a 720-short-side frame."""
    return round(canvas_w * 720 / min(canvas_w, canvas_h), 3)


def needs_style(current, target):
    """Only the keys present in ``target`` are enforced."""
    if 'size' in target and current['size'] != target['size']:
        return True
    if 'stroke' in target and current['stroke'] != target['stroke']:
        return True
    if target.get('stroke') and 'stroke_width' in target and abs(current.get('stroke_width', 0) - target['stroke_width']) > 1e-3:
        return True
    if 'y' in target and abs(current['y'] - target['y']) > 1:
        return True
    if target.get('font') and current.get('font') != target['font']:
        return True
    return 'box' in target and abs(current.get('box', -1) - target['box']) > 1


def describe(target):
    out = []
    if target.get('font'):
        out.append(target['font'])
    if 'size' in target:
        out.append(f"크기 {target['size']:g}")
    if 'stroke' in target:
        out.append(f"획 {round(target['stroke_width'] / STROKE_PER_UI) if target['stroke'] else '없음'}")
    if 'y' in target:
        out.append(f"Y {target['y']}")
    if 'box' in target:
        out.append('너비 화면 가득')
    return ', '.join(out)
