"""
Reading the UID log kept while encoding chips in-house (or a supplier's return file).

A CSV with a header row and a `uid` column. Each row says which placard the chip went on by
its short code (`short_code` column), its /p/<id> link (any column), or both — so a copy of
the batch's export.csv with a uid column works, and so should an encoder's own export.
What may be saved is decided in pairing.import_chips.
"""
import csv
import io
import re

from .models import Placard

MAX_ROWS = 2000

UID_COLUMNS  = ('uid', 'chipuid', 'taguid', 'nfcuid')
CODE_COLUMNS = ('shortcode', 'code')

UID_RE  = re.compile(r'04[0-9A-F]{12}')      # 7 bytes; 04 = NXP, who make every NTAG213
LINK_RE = re.compile(r'/p/([0-9a-f-]{36})(?![0-9a-f-])', re.I)


class ChipFileError(ValueError):
    """The file as a whole can't be read."""


def clean_uid(value):
    """'04:a2:2b…' → '04A22B…'. Raises ValueError with what to tell staff."""
    uid = re.sub(r'[\s:.-]', '', value).upper()
    if UID_RE.fullmatch(uid):
        return uid
    if re.fullmatch(r'[\d.]+E\+?\d+', value.strip(), re.I) or re.fullmatch(r'4\d{12}', uid):
        raise ValueError('The spreadsheet turned this UID into a number. Format the column as text and enter it again.')
    raise ValueError('Not a chip UID: it should be 14 characters (0–9, A–F) starting with 04.')


def read_chip_file(text):
    """[{line, short_code, placard_ids, uid, error}] for each row that isn't empty."""
    text = (text or '').lstrip('\ufeff')
    if text.startswith('PK'):
        raise ChipFileError('That’s an Excel workbook. Save it as CSV and choose that file.')
    header = text.split('\n', 1)[0]
    reader = csv.reader(io.StringIO(text), delimiter=max(',;\t', key=header.count))
    try:
        rows = [(reader.line_num, row) for row in reader]
    except csv.Error:
        raise ChipFileError('That file isn’t a CSV.')

    names = [re.sub(r'[^a-z]', '', name.lower()) for name in rows[0][1]] if rows else []
    find  = lambda wanted: [i for i, name in enumerate(names) if name in wanted]
    uids, codes = find(UID_COLUMNS), find(CODE_COLUMNS)
    if not uids:
        raise ChipFileError('The first row needs a “uid” column, and a “short_code” or “url” column.')
    if len(rows) > MAX_ROWS + 1:
        raise ChipFileError(f'That file has more than {MAX_ROWS} rows.')

    def cell(row, columns):
        return next((row[i].strip() for i in columns if i < len(row) and row[i].strip()), '')

    result = []
    for line, row in rows[1:]:
        if not any(value.strip() for value in row):
            continue
        entry = {'line': line, 'short_code': Placard.normalize_code(cell(row, codes)),
                 'placard_ids': {i.lower() for value in row for i in LINK_RE.findall(value)},
                 'uid': '', 'error': ''}
        value = cell(row, uids)
        if value:
            try:
                entry['uid'] = clean_uid(value)
            except ValueError as e:
                entry['uid'], entry['error'] = value[:40], str(e)
        result.append(entry)
    if not result:
        raise ChipFileError('That file has no rows under its header.')
    return result
