"""Match subtitle text to recognised speech, by characters, to place what is heard on the timeline."""
import difflib
import re

SYNC_THRESHOLD = 0.25
# Recognisers start words early after silence, so moving a subtitle earlier needs more evidence.
EARLY_THRESHOLD = 0.35
GAP_JOIN = 0.35
END_PAD = 0.1

_KEEP = re.compile(r'[0-9A-Za-z가-힣]')


def chars(text):
    return [c for c in text if _KEEP.match(c)]


def words_in(words, start, end):
    return [w for w in words if (w['start'] + w['end']) / 2 >= start and (w['start'] + w['end']) / 2 < end]


def heard(words):
    return ''.join(w['word'] for w in words).strip()


def match(subs, words):
    """For each subtitle, the recognised words its text lines up with (possibly empty)."""
    sub_chars, sub_owner = [], []
    for i, s in enumerate(subs):
        cs = chars(s['text'])
        sub_chars += cs
        sub_owner += [i] * len(cs)
    asr_chars, asr_owner = [], []
    for j, w in enumerate(words):
        cs = chars(w['word'])
        asr_chars += cs
        asr_owner += [j] * len(cs)
    matched = [set() for _ in subs]
    matcher = difflib.SequenceMatcher(None, sub_chars, asr_chars, autojunk=False)
    for block in matcher.get_matching_blocks():
        for k in range(block.size):
            i, j = sub_owner[block.a + k], asr_owner[block.b + k]
            w = words[j]
            s = subs[i]
            # A character match far from the subtitle is a coincidence (common syllables repeat).
            if w['end'] >= s['start'] - 1.5 and w['start'] <= s['end'] + 1.5:
                matched[i].add(j)
    return [sorted(m) for m in matched]


def uncovered(subs, words):
    """Runs of recognised speech that no subtitle covers (by word midpoint)."""
    def covered(w):
        mid = (w['start'] + w['end']) / 2
        return any(s['start'] <= mid < s['end'] for s in subs)
    runs, current = [], []
    for w in words:
        if not chars(w['word']):
            continue
        if covered(w):
            if current:
                runs.append(current)
            current = []
            continue
        if current and w['start'] - current[-1]['end'] > GAP_JOIN:
            runs.append(current)
            current = []
        current.append(w)
    if current:
        runs.append(current)
    return [{'start': r[0]['start'], 'end': r[-1]['end'], 'text': heard(r), 'words': r} for r in runs]


def _main_cluster(ws, sub, gap=0.6):
    """The run of matched words that overlaps the subtitle most; repeated phrases elsewhere are ignored."""
    ws = sorted(ws, key=lambda w: w['start'])
    clusters = [[ws[0]]]
    for w in ws[1:]:
        if w['start'] - clusters[-1][-1]['end'] > gap:
            clusters.append([])
        clusters[-1].append(w)

    def score(c):
        overlap = max(0.0, min(sub['end'], c[-1]['end']) - max(sub['start'], c[0]['start']))
        return (overlap, sum(len(chars(w['word'])) for w in c))
    return max(clusters, key=score)


def propose_spans(subs, matched, words):
    """New (start, end) per subtitle when speech is clearly off its span; None when fine."""
    out = []
    for s, idx in zip(subs, matched):
        if len(idx) < max(1, len(chars(s['text'])) // 4):
            out.append(None)
            continue
        ws = _main_cluster([words[j] for j in idx], s)
        a, b = min(w['start'] for w in ws), max(w['end'] for w in ws)
        start, end = s['start'], s['end']
        if a - start > SYNC_THRESHOLD or start - a > EARLY_THRESHOLD:
            start = a
        if b + END_PAD > end + SYNC_THRESHOLD:
            end = b + END_PAD
        out.append((start, end) if (start, end) != (s['start'], s['end']) else None)
    return out


def pause_after(text, prefix, words):
    """Silence (s) in ``words`` right after the characters of ``prefix`` within ``text``; 0 if unknown."""
    sub_chars = chars(text)
    cut = len(chars(prefix))
    if not 0 < cut < len(sub_chars) or not words:
        return 0.0
    asr_chars, owner = [], []
    for j, w in enumerate(words):
        cs = chars(w['word'])
        asr_chars += cs
        owner += [j] * len(cs)
    pos = {}
    for block in difflib.SequenceMatcher(None, sub_chars, asr_chars, autojunk=False).get_matching_blocks():
        for k in range(block.size):
            pos[block.a + k] = owner[block.b + k]
    left = next((pos[i] for i in range(cut - 1, -1, -1) if i in pos), None)
    right = next((pos[i] for i in range(cut, len(sub_chars)) if i in pos), None)
    if left is None or right is None or right <= left:
        return 0.0
    return max(0.0, words[right]['start'] - words[left]['end'])


def split_times(text_parts, start, end, words):
    """Boundaries for split parts: at the recognised word that begins each part, else by length."""
    total = sum(len(chars(p)) for p in text_parts) or 1
    bounds, cursor, acc = [start], start, 0
    pool = [w for w in words if start - 0.3 <= w['start'] <= end]
    for part in text_parts[:-1]:
        acc += len(chars(part))
        guess = start + (end - start) * acc / total
        following = chars(text_parts[len(bounds)])
        best = None
        for w in pool:
            wc = chars(w['word'])
            if wc and following and wc[0] == following[0] and cursor < w['start'] < end:
                if best is None or abs(w['start'] - guess) < abs(best - guess):
                    best = w['start']
        cut = best if best is not None and abs(best - guess) < (end - start) / 2 else guess
        cut = min(max(cut, cursor + 0.2), end - 0.2)
        bounds.append(cut)
        cursor = cut
    bounds.append(end)
    return [(bounds[i], bounds[i + 1]) for i in range(len(text_parts))]
