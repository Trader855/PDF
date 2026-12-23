"""Reconstruct conservative, bounded editing units from horizontal PDF runs."""
import re
import unicodedata
from bisect import bisect_left, bisect_right

import fitz

if __package__:
    from .native_text import NativeEditError
else:
    from native_text import NativeEditError


def _same_style(a, b):
    return (a["source"] == b["source"] and a["font"] == b["font"]
            and a.get("font_resource") == b.get("font_resource")
            and a["color"] == b["color"] and abs(a["size"] - b["size"]) <= .08)


def _eligible(span):
    return (span["source"] in ("native", "outline") and span.get("horizontal", True)
            and 4 <= span["size"] <= 150 and len(span["text"]) <= 2000
            and not any(unicodedata.bidirectional(c) in ("R", "AL", "AN") for c in span["text"]))


def _separators(page):
    # A thin rule between two otherwise compatible runs often marks a cell.
    vertical, horizontal = [], []
    budget = 50000
    for path in page.get_cdrawings():
        budget -= len(path["items"]) + 1
        if budget < 0:
            return None
        for item in path["items"]:
            if item[0] == "l":
                x, y = item[1]
                u, v = item[2]
                if abs(x-u) < 1 and abs(y-v) > 3:
                    vertical.append((x, min(y, v), max(y, v)))
                if abs(y-v) < 1 and abs(x-u) > 3:
                    horizontal.append((y, min(x, u), max(x, u)))
            elif item[0] == "re":
                x, y, u, v = item[1]
                if v-y > 3 and (path["type"] != "f" or u-x < 2):
                    vertical.extend([(x, y, v), (u, y, v)])
                if u-x > 3 and (path["type"] != "f" or v-y < 2):
                    horizontal.extend([(y, x, u), (v, x, u)])
            if len(vertical) + len(horizontal) > 2048:
                return None
    return sorted(vertical), sorted(horizontal)


def _between(rules, low, high):
    # Only inspect separators whose axis falls inside this small gap.
    start = bisect_left(rules, (low,))
    end = bisect_right(rules, (high, float("inf")))
    return rules[start:end]


def _joinable(a, b, rules):
    size = a["size"]
    gap = b["bbox"][0] - a["bbox"][2]
    if not _same_style(a, b) or not -.05*size <= gap <= 1.05*size:
        return False
    if abs(a["origin"][1] - b["origin"][1]) > .09*size:
        return False
    if a["text"].rstrip().endswith(":") or (
            gap > .5*size and re.fullmatch(r"[\d.,%+€$/-]+", b["text"].strip())):
        return False
    mid = a["origin"][1] - .35*size
    return not any(a["bbox"][2] <= x <= b["bbox"][0] and y <= mid <= bottom
                   for x, y, bottom in _between(rules, a["bbox"][2], b["bbox"][0]))


def _split_isolated_gaps(run, spans):
    # Wide spacing also occurs in justified prose. Require a second,
    # comparable gap immediately next to it, not just a common baseline.
    gaps = [(spans[b]["bbox"][0] - spans[a]["bbox"][2]) / spans[a]["size"]
            for a, b in zip(run, run[1:])]
    start = 0
    for i, gap in enumerate(gaps):
        if gap > .5 and not any(0 <= j < len(gaps) and abs(gap-gaps[j]) <= .15
                                for j in (i-1, i+1)):
            yield run[start:i+1]
            start = i+1
    yield run[start:]


def _row(indices, spans):
    first = spans[indices[0]]
    text = first["text"]
    for left, right in zip(indices, indices[1:]):
        a, b = spans[left], spans[right]
        if (not a["text"][-1].isspace() and not b["text"][0].isspace()
                and b["bbox"][0] - a["bbox"][2] > .13*first["size"]):
            text += " "
        text += b["text"]
    return {"indices": indices, "text": text}


def _continues(previous, row, spans, horizontal):
    a = spans[previous["indices"][0]]
    b = spans[row["indices"][0]]
    size = a["size"]
    left = min(a["bbox"][0], b["bbox"][0])
    right = max(spans[r["indices"][-1]]["bbox"][2] for r in (previous, row))
    if any(a["origin"][1] - .35*size < y < b["origin"][1] - .35*size
           and start < right and end > left for y, start, end in
           _between(horizontal, a["origin"][1]-size, b["origin"][1])):
        return False
    return (_same_style(a, b) and .95*size <= b["origin"][1]-a["origin"][1] <= 1.58*size
            and abs(a["origin"][0]-b["origin"][0]) < .4*size
            and len(previous["text"].split()) >= 4
            and not re.match(r"^(?:[•–-]|\d+[.)])\s", row["text"]))


def groups(page, spans):
    """Return lists of rows, indexing the original spans. Never group OCR."""
    if page.rotation or not 2 <= len(spans) <= 5000:
        return []
    bands = []
    for i in sorted((i for i, s in enumerate(spans) if _eligible(s)),
                    key=lambda i: spans[i]["origin"][1]):
        s = spans[i]
        if not bands or s["origin"][1] - spans[bands[-1][0]]["origin"][1] > .09*s["size"]:
            bands.append([])
        bands[-1].append(i)
    if sum(map(len, bands)) < 2:
        return []
    rules = _separators(page)
    if rules is None:
        return []
    vertical, horizontal = rules
    result = []
    paragraph = []
    count = length = 0
    for band in bands:
        runs = []
        for i in sorted(band, key=lambda i: spans[i]["bbox"][0]):
            if not runs or not _joinable(spans[runs[-1][-1]], spans[i], vertical):
                runs.append([])
            runs[-1].append(i)
        runs = [part for run in runs for part in _split_isolated_gaps(run, spans)]
        for run in runs:
            row = _row(run, spans)
            if len(run) > 128 or len(row["text"]) > 2000:
                paragraph = []
                continue
            if (not paragraph or len(runs) != 1 or count + len(run) > 128
                    or length + 1 + len(row["text"]) > 2000 or len(paragraph) >= 24
                    or not _continues(paragraph[-1], row, spans, horizontal)):
                paragraph = []
                result.append(paragraph)
                count = length = 0
            paragraph.append(row)
            count += len(run)
            length += len(row["text"]) + 1
            if len(runs) != 1:
                paragraph = []
    return [p for p in result if len(p) > 1 or len(p[0]["indices"]) > 1]


def selected_rows(page, spans, request):
    # Rebuild from the document, not a client-provided list of rectangles.
    matches = []
    for paragraph in groups(page, spans):
        rows = [paragraph] if request.scope == "paragraph" else [[r] for r in paragraph]
        for selection in rows:
            if len(selection) == 1 and len(selection[0]["indices"]) == 1:
                continue
            first = spans[selection[0]["indices"][0]]
            if (first["source"] == request.source
                    and max(abs(a-b) for a,b in zip(first["bbox"], request.bbox)) < .05
                    and max(abs(a-b) for a,b in zip(first["origin"], request.origin)) < .05
                    and request.original_text == "\n".join(r["text"] for r in selection)):
                matches.append([[spans[i] for i in r["indices"]] for r in selection])
    if len(matches) != 1:
        raise NativeEditError("Il gruppo di testo è cambiato o non è univoco. Selezionalo di nuovo.")
    for row in matches[0]:
        # A superscript, rotated run or different script may not participate in
        # baseline grouping. It must still be a barrier to a replacement.
        members = {id(s) for s in row}
        x, y = row[0]["origin"]
        size = row[0]["size"]
        band = fitz.Rect(x+.1, y-size*.72, row[-1]["bbox"][2]-.1, y+size*.12)
        if (not page.rect.contains(band)
                or any(id(s) not in members and fitz.Rect(s["bbox"]).intersects(band)
                       and abs(s["origin"][1]-y) < size*.9 for s in spans)
                or any(band.intersects(link["from"]) for link in page.get_links())
                or any(band.intersects(widget.rect) for widget in page.widgets() or ())):
            raise NativeEditError("Un altro elemento attraversa la riga. Modifica un singolo frammento.")
    return matches[0]


def layout(rows, text, font, size, unchanged=None):
    """Preserve hard breaks where possible; wrap only within the selected lines."""
    if len(text) > 2000 or any(c != "\n" and ord(c) < 32 for c in text):
        raise NativeEditError("Testo troppo lungo o con caratteri di controllo.")
    if text and not text.strip():
        raise NativeEditError("Per eliminare il testo, svuota il campo senza lasciare spazi.")
    if not text:
        return [], size
    widths = [r[-1]["bbox"][2] - r[0]["origin"][0] for r in rows]
    if min(widths) <= 0:
        raise NativeEditError("Larghezza del testo non verificabile.")
    lines = text.split("\n")
    measure = lambda s: font.text_length(s, fontsize=size)
    if len(lines) == 1 and len(rows) > 1:
        lines = [""]
        for i, word in enumerate(text.split(" ")):
            trial = lines[-1] + (" " if i else "") + word
            if i and lines[-1] and measure(trial) > widths[len(lines)-1] + .1:
                if len(lines) == len(rows):
                    raise NativeEditError("La frase supera le righe selezionate. Accorciala o riduci la dimensione.")
                lines.append(word)
            else:
                lines[-1] = trial
    if len(lines) > len(rows):
        raise NativeEditError("Troppi ritorni a capo per il testo selezionato.")
    fitted = min([size] + [size*w/max(.01, measure(s)) for i, (w, s) in enumerate(zip(widths, lines))
                           if unchanged is None or s != unchanged[i]])
    if fitted < max(4, .85*size):
        raise NativeEditError("La frase non entra senza ridurre troppo il carattere. Accorciala o riduci la dimensione.")
    return lines, fitted
