"""Reads the spreadsheets with the test data that the DGII gives to be certified.

Each row is a document and each column a field, named as in the XML and with the position of the repeated ones in
brackets, such as ``NombreItem[2]`` or ``TipoCodigo[2][1]``. Every document must have exactly the fields of its row, so
any value that cannot be placed is reported instead of ignored. The order and nesting come from the official schemas.
"""
import re
from collections import Counter, namedtuple
from datetime import datetime
from decimal import Decimal
from io import BytesIO
from zipfile import BadZipFile

from lxml import etree
from openpyxl import load_workbook
from openpyxl.utils import get_column_letter

XS = '{http://www.w3.org/2001/XMLSchema}'
EMPTY = ('', '#e')
METADATA = ('casoprueba',)  # about the test, not part of the document
SIGNED_ON = 'FechaHoraFirma'
MAX_REPETITIONS = 10000

Cell = namedtuple('Cell', ['column', 'header', 'value'])  # column: letter, to find it in the file


class TestSetError(Exception):
    """The file cannot be read."""


# ---- Spreadsheet ----

def _to_text(cell):
    """The values are normally texts, but the file may have been saved with another program."""
    value = cell.value
    if value is None:
        return ''
    if isinstance(value, datetime):
        return value.strftime('%d-%m-%Y %H:%M:%S' if value.time() != datetime.min.time() else '%d-%m-%Y')
    if isinstance(value, float):
        decimals = re.fullmatch(r'[#,0]*0\.(0+)', cell.number_format or '')
        return f'{value:.{len(decimals[1])}f}' if decimals else format(Decimal(repr(value)), 'f')
    return str(value).strip()


def read_workbook(content):
    """Return the sheets as tuples of name, headers and rows. Headers and rows are lists of Cell."""
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (BadZipFile, KeyError, ValueError, OSError) as error:
        raise TestSetError(str(error)) from error
    sheets = []
    for sheet in workbook.worksheets:
        lines = [[_to_text(cell) for cell in line] for line in sheet.iter_rows()]
        if not lines:
            continue
        headers = [Cell(get_column_letter(i), name, None) for i, name in enumerate(lines[0], start=1)]
        rows = [
            [Cell(header.column, header.header, value) for header, value in zip(headers, line) if value not in EMPTY]
            for line in lines[1:]
        ]
        sheets.append((sheet.title, [header for header in headers if header.header], [row for row in rows if row]))
    return sheets


# ---- Schemas ----

class Node:

    def __init__(self, element, parent=None):
        self.name = element.get('name')
        self.parent = parent
        self.is_repeated = element.get('maxOccurs', '1') != '1'
        self.children = [
            Node(child, self) for child in element.iterfind(f'{XS}complexType/{XS}sequence/{XS}element')]

    @property
    def path(self):
        return [*(self.parent.path if self.parent else []), self]

    @property
    def repetitions(self):
        return sum(node.is_repeated for node in self.path)

    @property
    def section(self):
        """Tells apart the fields with the same name: Totales, DetallesItems, DescuentosORecargos..."""
        path = self.path
        return path[2 if len(path) > 3 and path[1].name == 'Encabezado' else 1]

    def get_leaves(self):
        return [leaf for child in self.children for leaf in child.get_leaves()] if self.children else [self]


def read_schema(schema):
    """
    :param schema: parsed XSD
    :return: its root Node
    """
    return Node(schema.getroot().find(f'{XS}element'))


# ---- Documents ----

def _parse_header(header):
    match = re.fullmatch(r'\s*(\w+)\s*((?:\[\s*\d+\s*\]\s*)*)', header)
    if not match:
        return header.lower(), []
    return match[1].lower(), [int(number) for number in re.findall(r'\d+', match[2])]


def _normalize(header):
    return re.sub(r'\s', '', header).lower()


class Mapper:
    """Finds which field of a schema each column of a sheet is."""

    def __init__(self, root, headers):
        self.root = root
        self._leaves = {}
        for leaf in root.get_leaves():
            self._leaves.setdefault(leaf.name.lower(), []).append(leaf)
        self._headers = headers
        self._columns = {header.column: i for i, header in enumerate(headers)}
        names = Counter(_normalize(header.header) for header in headers)
        self._repeated_headers = {name for name, count in names.items() if count > 1}

    def _get_candidates(self, header):
        name, positions = _parse_header(header)
        leaves = self._leaves.get(name, [])
        if _normalize(header) in self._repeated_headers:  # the positions do not tell them apart
            return leaves
        exact = [leaf for leaf in leaves if leaf.repetitions == len(positions)]
        return exact or leaves

    def find(self, cell):
        """Return the field and its positions, or None."""
        candidates = self._get_candidates(cell.header)
        leaf = candidates[0] if len(candidates) == 1 else self._choose(cell, candidates)
        if not leaf:
            return None
        positions = _parse_header(cell.header)[1]
        missing = leaf.repetitions - len(positions)
        if missing < 0 and set(positions[missing:]) == {1}:
            positions = positions[:missing]
        elif missing > 0:
            if set(positions) - {1}:
                return None  # it is not clear which position is missing
            positions = positions + [1] * missing
        if len(positions) != leaf.repetitions or not all(0 < position <= MAX_REPETITIONS for position in positions):
            return None
        return leaf, tuple(positions)

    def _choose(self, cell, candidates):
        """The columns follow the order of the XML: look at the section of the nearest ones, first at the right."""
        start = self._columns[cell.column]
        sections = {leaf.section: leaf for leaf in candidates}
        for others in (self._headers[start + 1:], self._headers[:start][::-1]):
            for other in others:
                found = self._get_candidates(other.header)
                if len(found) == 1:
                    if found[0].section in sections:
                        return sections[found[0].section]
                    break
        return None


def build(mapper, row, extra=None):
    """Build the XML of a row.

    :param extra: values of the root's direct children that the row does not have, such as the signature time
    :return: the root element, and the cells that could not be placed, with the reason
    """
    values, problems = {}, []
    for cell in row:
        name = _parse_header(cell.header)[0]
        if name in METADATA or name == SIGNED_ON.lower():
            continue
        found = mapper.find(cell)
        if not found:
            problems.append((cell, 'unknown'))
        elif found in values:
            problems.append((cell, 'repeated'))
        else:
            values[found] = cell.value

    def add(parent, node, entries):
        """Add `node` with the `entries` inside it: lists of path left, positions left and value."""
        groups = {}
        for path, positions, value in entries:
            key = positions[0] if node.is_repeated else 0
            groups.setdefault(key, []).append((path[1:], positions[1:] if node.is_repeated else positions, value))
        for _position, group in sorted(groups.items()):
            element = etree.SubElement(parent, node.name)
            if not node.children:
                element.text = group[0][2]
                continue
            add_children(element, node, group)

    def add_children(element, node, entries):
        for child in node.children:
            if inside := [entry for entry in entries if entry[0][0] is child]:
                add(element, child, inside)

    root = etree.Element(mapper.root.name)
    entries = [(leaf.path[1:], positions, value) for (leaf, positions), value in values.items()]
    for child in mapper.root.children:
        if extra and child.name in extra:
            entries.append(([child], (), extra[child.name]))
    add_children(root, mapper.root, entries)
    return root, problems


def get_value(row, name):
    return next((cell.value for cell in row if _parse_header(cell.header)[0] == name.lower()), None)


def get_kind(name, headers):
    """Kind of the documents of a sheet: ecf, rfce, approval or None."""
    fields = {_parse_header(header.header)[0] for header in headers}
    if 'encf' not in fields:
        return None
    if 'tipoecf' in fields:
        return 'rfce' if 'rfce' in name.lower() or 'resumen' in name.lower() else 'ecf'
    return 'approval' if 'estado' in fields else None
