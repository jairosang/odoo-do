import io
import zipfile
from unittest.mock import patch

import requests
from lxml import etree
from openpyxl import Workbook

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests import Form, HttpCase, tagged
from odoo.tools import BinaryBytes, file_open, mute_logger

from odoo.addons.l10n_do_ecf_direct.models.test_set import ECF_TYPES
from odoo.addons.l10n_do_ecf_direct.tools.exchange import build_approval
from odoo.addons.l10n_do_ecf_direct.tools.test_set import Cell, Mapper, build, read_schema
from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS, verify_xml

from . import fake_dgii
from .common import EcfCase

APPROVAL = '/fe/aprobacioncomercial/api/ecf'
RECEPTION = '/fe/recepcion/api/ecf'
RNC = '131880738'


def make_workbook(sheets):
    """sheets: dict of name to list of rows, dicts of header to value. Empty cells have the marker of the DGII."""
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, rows in sheets.items():
        sheet = workbook.create_sheet(name)
        headers = list(dict.fromkeys(header for row in rows for header in row))
        sheet.append(headers)
        for row in rows:
            sheet.append([row.get(header, '#e') for header in headers])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def make_row(code, number=1, total='118.00', **kwargs):
    """A document with the fields of the type `code`, named as in the file of the DGII."""
    is_exempt = code in ('43', '44', '46', '47')
    row = {
        'CasoPrueba': f'{RNC}E{code}{number:010}',
        'Version': '1.0',
        'TipoeCF': code,
        'ENCF': f'E{code}{number:010}',
    }
    if code not in ('32', '34'):
        row['FechaVencimientoSecuencia'] = '31-12-2028'
    if code == '34':
        row['IndicadorNotaCredito'] = '0'
    if not is_exempt:
        row['IndicadorMontoGravado'] = '0'
    if code not in ('41', '43', '47'):
        row['TipoIngresos'] = '01'
    if code != '43':
        row['TipoPago'] = '1'
    row.update({
        'RNCEmisor': RNC,
        'RazonSocialEmisor': 'DOCUMENTOS ELECTRONICOS DE 02',
        'DireccionEmisor': 'AVE. ISABEL AGUIAR NO. 269',
        'TelefonoEmisor[1]': '809-472-7676',
        'TelefonoEmisor[2]': '809-491-1918',
        'FechaEmision': '01-04-2026',
    })
    if code == '47':
        row.update({'IdentificadorExtranjero': 'X123', 'RazonSocialComprador': 'ACME INC'})
    elif code != '43':
        row.update({'RNCComprador': '131880681', 'RazonSocialComprador': 'DOCUMENTOS ELECTRONICOS DE 03'})
    if is_exempt and code != '46':
        row['MontoExento'] = total
    elif code == '46':
        row.update({'MontoGravadoTotal': total, 'MontoGravadoI3': total, 'ITBIS3': '0', 'TotalITBIS': '0.00', 'TotalITBIS3': '0.00'})
    else:
        base = f'{float(total) / 1.18:.2f}'
        itbis = f'{float(total) - float(base):.2f}'
        row.update({
            'MontoGravadoTotal': base, 'MontoGravadoI1': base, 'ITBIS1': '18', 'TotalITBIS': itbis, 'TotalITBIS1': itbis})
    row['MontoTotal'] = total
    amount = total if is_exempt else base
    if code in ('41', '47'):
        row['TotalISRRetencion'] = '10.00'
    if code == '41':
        row['TotalITBISRetenido'] = '18.00'
    row.update({'NumeroLinea[1]': '1', 'IndicadorFacturacion[1]': {'46': '3'}.get(code, '4' if is_exempt else '1')})
    if code in ('41', '47'):
        row['IndicadorAgenteRetencionoPercepcion[1]'] = '1'
        if code == '41':
            row['MontoITBISRetenido[1]'] = '18.00'
        row['MontoISRRetenido[1]'] = '10.00'
    row.update({
        'NombreItem[1]': 'Mouse & teclado', 'IndicadorBienoServicio[1]': '2' if code == '47' else '1',
        'CantidadItem[1]': '1.00', 'PrecioUnitarioItem[1]': f'{amount}00', 'MontoItem[1]': amount,
    })
    if code in ('33', '34'):
        row.update({'NCFModificado': 'E310000000001', 'FechaNCFModificado': '01-04-2026', 'CodigoModificacion': '3'})
    row.update(kwargs)
    return row


def make_summary(number, total='118.00', **kwargs):
    row = make_row('32', number, total)
    names = (
        'Version', 'TipoeCF', 'ENCF', 'TipoIngresos', 'TipoPago', 'RNCEmisor', 'RazonSocialEmisor', 'FechaEmision',
        'RNCComprador', 'RazonSocialComprador', 'MontoGravadoTotal', 'MontoGravadoI1', 'TotalITBIS', 'TotalITBIS1',
        'MontoTotal')
    return {**{name: row[name] for name in names}, **kwargs}


@tagged('post_install_l10n', 'post_install', '-at_install')
class TestTestSet(EcfCase, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.startClassPatcher(patch('odoo.addons.l10n_do_ecf_direct.models.test_set.sleep'))

    def _create(self, sheets=None, state='ready', content=None):
        test_set = self.env['l10n_do_ecf_direct.test.set'].create({
            'file': BinaryBytes(content or make_workbook(sheets)), 'filename': f'{RNC}.xlsx'})
        test_set.action_check()
        self.assertEqual(test_set.state, state, (test_set.problems, test_set.case_ids.mapped('problems')))
        return test_set

    def _run_cron(self):
        with patch('odoo.addons.base.models.ir_cron.IrCron._commit_progress', lambda *args, **kwargs: 60):
            self.env['l10n_do_ecf_direct.test.set']._cron_process()

    def _full_sheets(self):
        return {
            'ECF': [
                make_row('34', 1), make_row('33', 1), make_row('32', 11), make_row('32', 1, '295000.00'),
                *(make_row(code) for code in ('41', '43', '44', '45', '46', '47', '31')),
            ],
            'RFCE': [make_summary(11)],
        }

    def _sent(self):
        return [document['encf'] for document in self.dgii.received]

    # ---- Reading ----

    def test_every_field_of_every_type(self):
        """Fill all the fields of the official schemas, with repetitions, and find each one in its place."""
        for code in ECF_TYPES:
            with file_open(f'l10n_do_ecf_direct/data/xsd/ecf_{code}.xsd', 'rb') as schema_file:
                document = etree.parse(schema_file)
            root = read_schema(document)
            row = []
            for leaf in root.get_leaves():
                if leaf.name == 'FechaHoraFirma':
                    continue
                for positions in ([1, 1], [1, 2], [2, 1]) if leaf.repetitions == 2 else ([1], [2]):
                    positions = positions if leaf.repetitions else []
                    header = leaf.name + ''.join(f'[{position}]' for position in positions)
                    row.append(Cell(str(len(row)), header, f'{leaf.parent.name}.{header}'))
                    if not leaf.repetitions:
                        break
            headers = [cell._replace(value=None) for cell in row]
            result, problems = build(Mapper(root, headers), row, {'FechaHoraFirma': 'x'})
            self.assertFalse(problems, code)
            texts = [node.text for node in result.iter() if not len(node)]
            self.assertCountEqual(texts, [*(cell.value for cell in row), 'x'])
            for node in result.iter():
                if not len(node) and node.tag != 'FechaHoraFirma':
                    self.assertTrue(node.text.startswith(f'{node.getparent().tag}.{node.tag}'), node.text)
            etree.SubElement(result, f'{{{NS}}}Signature')
            schema = etree.XMLSchema(document)
            schema.validate(result)
            self.assertFalse([e.message for e in schema.error_log if 'not expected' in e.message or 'Missing' in e.message])

    def test_check(self):
        test_set = self._create(self._full_sheets())
        self.assertEqual(test_set.case_count, 11)
        self.assertFalse(self.dgii.requests)
        case = test_set.case_ids.filtered(lambda c: c.encf == 'E310000000001')
        root = etree.fromstring(case.source)
        self.assertEqual([node.text for node in root.iter('TelefonoEmisor')], ['809-472-7676', '809-491-1918'])
        self.assertEqual(root.findtext('.//NombreItem'), 'Mouse & teclado')
        self.assertNotIn('#e', case.source)
        self.assertEqual(test_set.case_ids.filtered(lambda c: c.kind == 'summary').encf, 'E320000000011')

    def test_unplaced_value(self):
        test_set = self._create({'ECF': [make_row('31', Inventado='7')]}, 'error')
        self.assertRegex(test_set.case_ids.problems, r'ECF![A-Z]+ "Inventado" \(7\)')
        with self.assertRaisesRegex(UserError, "correct its errors"):
            test_set.action_send()
        # A code without its item could belong to any of them
        test_set = self._create({'ECF': [make_row('31', **{'TipoCodigo[2]': 'Interna'})]}, 'error')
        self.assertIn('TipoCodigo[2]', test_set.case_ids.problems)

    def test_wrong_files(self):
        with self.assertRaisesRegex(UserError, "not a valid Excel"):
            self._create(content=b'PK nothing')
        for sheets, message in (
            ({'ECF': [make_row('31'), make_row('31')]}, "is repeated"),
            ({'ECF': [make_row('31')], 'Otra': [{'A': 'b'}]}, "Otra"),
            ({'ECF': [make_row('31')], 'RFCE': [make_summary(5)]}, "E320000000005 has no consumer"),
        ):
            self.assertIn(message, self._create(sheets, 'error').problems)
        for sheets, message in (
            ({'ECF': [make_row('32')]}, "no summary"),
            ({'ECF': [make_row('31', RNCEmisor='101850043')]}, "The issuer is 101850043"),
            ({'ECF': [make_row('31', MontoTotal='mil')]}, "does not follow the DGII format"),
            ({'ECF': [make_row('99')]}, "Unknown type"),
        ):
            self.assertIn(message, self._create(sheets, 'error').case_ids.problems)

    def test_replace_file(self):
        test_set = self._create({'ECF': [make_row('99')]}, 'error')
        test_set.file = BinaryBytes(make_workbook({'ECF': [make_row('31')]}))
        self.assertEqual(test_set.state, 'draft')
        test_set.action_check()
        self.assertEqual((test_set.state, len(test_set.case_ids)), ('ready', 1))

    # ---- Sending ----

    def test_send(self):
        self.assertEqual(self.company.l10n_do_ecf_direct_environment, 'testecf')
        test_set = self._create(self._full_sheets())
        test_set.action_send()
        self.assertEqual(test_set.state, 'done', test_set.error)
        sent = self._sent()
        self.assertEqual(len(sent), 11)
        self.assertLess(sent.index('E310000000001'), sent.index('E330000000001'))
        self.assertLess(sent.index('E310000000001'), sent.index('E340000000001'))
        self.assertEqual(sent[-1], 'E320000000011')
        self.assertTrue(all('/certecf/' in path for path in self.dgii.requests))
        summary = test_set.case_ids.filtered(lambda c: c.kind == 'summary')
        content = summary.signed_xml.content
        self.assertTrue(verify_xml(content))
        code = etree.fromstring(content).findtext(f'.//{{{NS}}}SignatureValue')[:6]
        self.assertEqual(self.dgii.received[-1]['code'], code)

        files = self.env['l10n_do_ecf_direct.files'].browse(test_set.action_download_consumer_invoices()['res_id'])
        with zipfile.ZipFile(io.BytesIO(files.file.content)) as archive:
            self.assertEqual(archive.namelist(), [f'{RNC}E320000000011.xml'])
            self.assertEqual(archive.read(archive.namelist()[0]), content)

    def test_original_before_note(self):
        test_set = self._create({'ECF': [
            make_row('34', NCFModificado='E330000000001'), make_row('33', NCFModificado='E320000000001'),
            make_row('32', 1, '295000.00')]})
        test_set.action_send()
        self.assertEqual(self._sent(), ['E320000000001', 'E330000000001', 'E340000000001'])

    def test_rejection_stops(self):
        test_set = self._create({'ECF': [make_row('31', 1), make_row('31', 2)]})
        self.dgii.result = fake_dgii.REJECTED
        test_set.action_send()
        self.assertEqual((test_set.state, self._sent()), ('stopped', ['E310000000001']))
        self.assertIn('El monto total no cuadra', test_set.error)
        with self.assertRaisesRegex(UserError, "Start again"):
            test_set.action_send()
        self.dgii.reset()
        test_set.action_restart()
        test_set.action_send()
        self.assertEqual((test_set.state, len(self._sent())), ('done', 2))

    def test_slow_answer(self):
        test_set = self._create({'ECF': [make_row('31', 1), make_row('31', 2)]})
        self.dgii.result = fake_dgii.IN_PROCESS
        test_set.action_send()
        self.assertEqual((test_set.state, len(self._sent())), ('sending', 1))
        self.dgii.result = self.dgii.received[0]['result'] = fake_dgii.ACCEPTED
        test_set.next_try = '2020-01-01'
        self._run_cron()
        self.assertEqual((test_set.state, len(self._sent())), ('done', 2))

    def test_lost_answer(self):
        test_set = self._create({'ECF': [make_row('31', 1), make_row('31', 2)]})
        self.dgii.fail('recepcion/api', requests.ReadTimeout(), processed=True)
        test_set.action_send()
        self.assertEqual((test_set.state, test_set.case_ids[0].state), ('stopped', 'unknown'))
        with self.assertRaisesRegex(UserError, "Tell first"):
            test_set.action_send()
        test_set.case_ids[0].action_mark_accepted()
        test_set.action_send()
        self.assertEqual((test_set.state, len(self._sent())), ('done', 2))

    def test_interrupted(self):
        """The server stopped while sending."""
        test_set = self._create({'ECF': [make_row('31')]})
        test_set.write({'state': 'sending', 'next_try': '2020-01-01'})
        test_set.case_ids.state = 'unknown'
        self._run_cron()
        self.assertEqual((test_set.state, self._sent()), ('stopped', []))

    def test_no_connection(self):
        test_set = self._create({'ECF': [make_row('31')]})
        self.dgii.fail('semilla', requests.ConnectionError())
        test_set.action_send()
        self.assertEqual((test_set.state, test_set.case_ids.state), ('sending', 'ready'))
        test_set.action_send()
        self.assertEqual(test_set.state, 'done')

    def test_no_certificate(self):
        test_set = self._create({'ECF': [make_row('31')]})
        self.certificate.active = False
        with self.assertRaises(UserError):
            test_set.action_send()

    def test_approvals(self):
        row = {
            'Version': '1.0', 'RNCEmisor': '131880681', 'eNCF': 'E310000000001', 'FechaEmision': '01-04-2026',
            'MontoTotal': '118.00', 'RNCComprador': RNC, 'Estado': '1',
        }
        rejected = {**row, 'eNCF': 'E310000000002', 'Estado': '2', 'DetalleMotivoRechazo': 'Precio incorrecto'}
        test_set = self._create({'Hoja1': [row, rejected]})
        self.assertEqual(set(test_set.case_ids.mapped('kind')), {'approval'})
        test_set.action_send()
        self.assertEqual(test_set.state, 'done', test_set.error)
        self.assertEqual([name for name, _content in self.dgii.approvals], [
            f'{RNC}E310000000001.xml', f'{RNC}E310000000002.xml'])
        root = etree.fromstring(self.dgii.approvals[1][1])
        self._assert_values(root, {'Estado': '2', 'DetalleMotivoRechazo': 'Precio incorrecto'})
        self.assertNotEqual(root.findtext('.//FechaHoraAprobacionComercial'), '01-01-2026 00:00:00')
        self._create({'Hoja1': [{**row, 'RNCComprador': '101850043'}]}, 'error')

    def test_form(self):
        with Form(self._create(self._full_sheets())) as form:
            self.assertEqual(form.case_count, 11)

    # ---- Simulation and communication ----

    def test_simulation_files(self):
        self._create_note_ranges()
        moves = self._invoice() + self._invoice(l10n_latam_document_type_id=self.doc_32.id)
        other = self._invoice()
        self._generate(other)  # in another environment
        with self.assertRaisesRegex(UserError, "certification environment"):
            (moves + other).action_l10n_do_ecf_direct_download_simulation()
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        for move in moves:
            self._generate(move)
        moves += other
        with patch.object(
            self.env.registry['ir.actions.report'], '_render_qweb_pdf', lambda *args, **kwargs: (b'%PDF', 'pdf')):
            action = moves.action_l10n_do_ecf_direct_download_simulation()
        files = self.env['l10n_do_ecf_direct.files'].browse(action['res_id'])
        with zipfile.ZipFile(io.BytesIO(files.file.content)) as archive:
            self.assertCountEqual(archive.namelist(), [
                f'pdf/{RNC}E310000000001.pdf', f'pdf/{RNC}E320000000001.pdf', f'xml/{RNC}E320000000001.xml'])

    def _post(self, path, content):
        return self.url_open(path, files={'xml': ('x.xml', content, 'text/xml')})

    def _make_received(self, code):
        """An e-CF of the DGII to our company."""
        row = make_row(code, RNCEmisor='131880681')
        if 'RNCComprador' in row:
            row['RNCComprador'] = RNC
        with file_open(f'l10n_do_ecf_direct/data/xsd/ecf_{code}.xsd', 'rb') as schema_file:
            schema = read_schema(etree.parse(schema_file))
        cells = [Cell(str(i), header, value) for i, (header, value) in enumerate(row.items())]
        root, problems = build(Mapper(schema, cells), cells, {'FechaHoraFirma': '01-04-2026 10:00:00'})
        self.assertFalse(problems)
        return self.sign_as_other(root)

    def test_receive_every_type(self):
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        for code in ECF_TYPES:
            response = self._post(RECEPTION, self._make_received(code))
            self.assertEqual(etree.fromstring(response.content).findtext('.//Estado'), '0', code)
        self.assertEqual(self.env['l10n_do_ecf_direct.received'].search_count([]), len(ECF_TYPES))
        received = self.env['l10n_do_ecf_direct.received'].search([('encf', '=', 'E410000000001')])
        with self.assertRaisesRegex(UserError, "issued by the buyer"):
            received.action_create_bill()

    def test_production_refuses_buyer_types(self):
        self.company.l10n_do_ecf_direct_environment = 'ecf'
        for code, state in (('41', '1'), ('47', '1'), ('44', '0'), ('45', '0')):
            response = self._post(RECEPTION, self._make_received(code))
            self.assertEqual(etree.fromstring(response.content).findtext('.//Estado'), state, code)

    def test_bill_of_new_types(self):
        self.company.l10n_do_ecf_direct_environment = 'certecf'
        self.company_data['default_journal_purchase'].l10n_latam_use_documents = True
        for code in ('44', '45'):
            self._post(RECEPTION, self._make_received(code))
            received = self.env['l10n_do_ecf_direct.received'].search([('encf', '=', f'E{code}0000000001')])
            received.action_create_bill()
            self.assertEqual(received.move_id.l10n_latam_document_type_id.code, code)
            self.assertAlmostEqual(received.move_id.amount_total, 118.0)

    @mute_logger('odoo.addons.l10n_do_ecf_direct.models.ecf_document')
    def test_approval_of_unknown_ecf(self):
        def send(environment):
            self.company.l10n_do_ecf_direct_environment = environment
            return self._post(APPROVAL, content).status_code
        now = fields.Datetime.now()
        content = self.sign_as_other(build_approval(RNC, '131880681', 'E310000000001', now.date(), 118, now))
        self.assertEqual(send('certecf'), 200)
        self.assertEqual(send('testecf'), 400)
        self.assertEqual(send('ecf'), 400)
