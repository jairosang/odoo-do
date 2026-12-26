import io
import zipfile
from datetime import datetime
from decimal import Decimal, InvalidOperation
from time import monotonic, sleep

from lxml import etree

from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import BinaryBytes, file_open

from odoo.addons.l10n_do_ecf_direct.tools.dgii_client import (
    DgiiAccessDenied,
    DgiiError,
    DgiiNotSent,
    DgiiRefused,
    DgiiUnavailable,
)
from odoo.addons.l10n_do_ecf_direct.tools.test_set import (
    Mapper,
    TestSetError,
    build,
    get_kind,
    get_value,
    read_schema,
    read_workbook,
)
from odoo.addons.l10n_do_ecf_direct.tools.xml_signer import NS

from .ecf_document import CONSUMER_THRESHOLD, DGII_TIMEZONE, VALID_STATES
from .queue import get_next_try, process_queue

# The data is invented: it must never reach another environment
ENVIRONMENT = 'certecf'
ECF_TYPES = ('31', '32', '33', '34', '41', '43', '44', '45', '46', '47')
# Seconds sending before leaving the rest to the background job
TIME_LIMIT = 40
SECURITY_CODE = 'CodigoSeguridadeCF'


def _get_schema_file(name):
    with file_open(f'l10n_do_ecf_direct/data/xsd/{name}.xsd', 'rb') as schema_file:
        return etree.parse(schema_file)


class L10nDoEcfDirectTestSet(models.Model):
    _name = 'l10n_do_ecf_direct.test.set'
    _description = "e-CF Certification Test Set"
    _order = 'id desc'

    name = fields.Char(compute='_compute_name')
    company_id = fields.Many2one(
        'res.company', required=True, default=lambda self: self.env.company, readonly=True, index=True)
    file = fields.Binary("Excel File", required=True, attachment=True)
    filename = fields.Char()
    case_ids = fields.One2many('l10n_do_ecf_direct.test.case', 'set_id', readonly=True)
    problems = fields.Text(readonly=True, help="Problems of the file that are not of a single document")
    state = fields.Selection(
        selection=[
            ('draft', "To Check"),
            ('error', "With Errors"),
            ('ready', "Ready to Send"),
            ('sending', "Sending"),
            ('stopped', "Stopped"),
            ('done', "Accepted"),
        ],
        default='draft',
        required=True,
        readonly=True,
    )
    error = fields.Text(readonly=True)
    accepted_count = fields.Integer(compute='_compute_counts')
    case_count = fields.Integer(compute='_compute_counts')
    is_rejected = fields.Boolean(compute='_compute_counts')
    has_summaries = fields.Boolean(compute='_compute_counts')
    next_try = fields.Datetime(readonly=True, index='btree_not_null')

    @api.depends('filename')
    def _compute_name(self):
        for test_set in self:
            test_set.name = test_set.filename or self.env._("Test Set")

    @api.depends('case_ids.state', 'case_ids.kind')
    def _compute_counts(self):
        for test_set in self:
            test_set.case_count = len(test_set.case_ids)
            test_set.accepted_count = len(test_set.case_ids.filtered(lambda case: case.state in VALID_STATES))
            test_set.is_rejected = 'rejected' in test_set.case_ids.mapped('state')
            test_set.has_summaries = any(case.kind == 'summary' and case.signed_xml for case in test_set.case_ids)

    def write(self, vals):
        if 'file' in vals and any(test_set.state not in ('draft', 'error', 'ready') for test_set in self):
            raise UserError(self.env._("This set was already sent. Create another one for the new file."))
        if 'file' in vals:
            vals = {**vals, 'state': 'draft'}
        return super().write(vals)

    @api.ondelete(at_uninstall=False)
    def _unlink_except_sending(self):
        if any(test_set.state == 'sending' for test_set in self):
            raise UserError(self.env._("Stop the set before deleting it."))

    # -------------------------------------------------------------------------
    # Checking the file
    # -------------------------------------------------------------------------

    def action_check(self):
        """Build every document of the file, without sending anything."""
        self.ensure_one()
        self.check_access('write')
        if self.state not in ('draft', 'error', 'ready'):
            raise UserError(self.env._("This set was already sent."))
        try:
            sheets = read_workbook(self.file.content)
        except TestSetError as error:
            raise UserError(self.env._("The file is not a valid Excel file (.xlsx): %s", error)) from error

        problems, rows = [], {'ecf': [], 'rfce': [], 'approval': []}
        for name, headers, sheet_rows in sheets:
            kind = get_kind(name, headers)
            if not kind:
                if sheet_rows:
                    problems.append(self.env._("The sheet \"%s\" was not recognized.", name))
                continue
            mappers = {}
            for row in sheet_rows:
                rows[kind].append(self._read_row(kind, name, headers, row, mappers))

        summaries = {values['encf']: values for values in rows['rfce']}
        for values in rows['ecf']:
            if values['kind'] != 'summary':
                continue
            summary = summaries.pop(values['encf'], None)
            if summary:
                values['summary_source'] = summary['source']
                values['problems'] = '\n'.join(filter(None, [values['problems'], summary['problems']])) or False
            else:
                values['problems'] = '\n'.join(filter(None, [values['problems'], self.env._(
                    "It is a consumer invoice under RD$250,000, but the file has no summary (RFCE) for it.")]))
        for encf in summaries:
            problems.append(self.env._("The summary of %s has no consumer invoice under RD$250,000.", encf))

        cases = rows['ecf'] + rows['approval']
        numbers = [(values['kind'] == 'approval', values['issuer_rnc'], values['encf']) for values in cases]
        for number in sorted({number for number in numbers if numbers.count(number) > 1}):
            problems.append(self.env._("%s is repeated.", number[2]))
        if not cases:
            problems.append(self.env._("The file has no documents."))
        self.case_ids.unlink()
        self.env['l10n_do_ecf_direct.test.case'].create([
            {**values, 'set_id': self.id, 'state': 'error' if values['problems'] else 'ready'} for values in cases])
        self.write({
            'problems': '\n'.join(problems) or False,
            'state': 'error' if problems or any(values['problems'] for values in cases) else 'ready',
            'error': False,
        })

    def _read_row(self, kind, sheet_name, headers, row, mappers):
        """Values of the case of a row, or of its summary."""
        code = get_value(row, 'TipoeCF')
        problems = []
        values = {
            'kind': kind,
            'encf': get_value(row, 'eNCF') or '?',
            'label': get_value(row, 'CasoPrueba'),
            'issuer_rnc': get_value(row, 'RNCEmisor'),
            'buyer_rnc': get_value(row, 'RNCComprador'),
            'reference': kind == 'ecf' and get_value(row, 'NCFModificado'),
            'source': False,
        }
        schema_name = {'ecf': f'ecf_{code}', 'rfce': 'rfce_32', 'approval': 'acecf'}[kind]
        if kind == 'ecf' and code not in ECF_TYPES:
            values['problems'] = self.env._("Unknown type of e-CF: %s", code)
            return values
        if schema_name not in mappers:
            mappers[schema_name] = Mapper(read_schema(_get_schema_file(schema_name)), headers)

        # Replaced by the real ones when signing
        now = '01-01-2026 00:00:00'
        extra = {'ecf': {'FechaHoraFirma': now}}.get(kind)
        root, not_placed = build(mappers[schema_name], row, extra)
        if kind == 'rfce':
            self._set_security_code(root, 'AAAAAA')
        if kind == 'approval' and root.find('.//FechaHoraAprobacionComercial') is None:
            detail = root.find('DetalleAprobacionComercial')
            if detail is not None:
                etree.SubElement(detail, 'FechaHoraAprobacionComercial').text = now
                values['is_dated_when_signing'] = True
        reasons = {
            'unknown': self.env._("is not a field of this document"),
            'repeated': self.env._("is repeated"),
        }
        for cell, reason in not_placed:
            problems.append(f'{sheet_name}!{cell.column} "{cell.header}" ({cell.value}): {reasons[reason]}')

        content = etree.tostring(root, encoding='UTF-8')
        try:
            check = etree.fromstring(content)
            etree.SubElement(check, f'{{{NS}}}Signature')
            self.env['l10n_do_ecf_direct.document']._check_schema(etree.tostring(check), schema_name)
        except UserError as error:
            problems.append(str(error))
        rnc = self.company_id._l10n_do_ecf_direct_get_rnc()
        if kind != 'approval' and values['issuer_rnc'] != rnc:
            problems.append(self.env._(
                "The issuer is %(issuer)s, but the RNC of your company is %(rnc)s.",
                issuer=values['issuer_rnc'], rnc=rnc or '-'))
        if kind == 'approval' and values['buyer_rnc'] != rnc:
            problems.append(self.env._(
                "The buyer is %(buyer)s, but the RNC of your company is %(rnc)s.",
                buyer=values['buyer_rnc'], rnc=rnc or '-'))
        if kind == 'ecf' and code == '32':
            try:
                total = Decimal(root.findtext('Encabezado/Totales/MontoTotal') or '')
            except InvalidOperation:
                total = None  # already reported
            if total is not None and total < CONSUMER_THRESHOLD:
                values['kind'] = 'summary'
        values.update(source=content.decode(), problems='\n'.join(problems) or False)
        return values

    @api.model
    def _set_security_code(self, root, code):
        header = root.find('Encabezado')
        if header is None:
            return
        node = header.find(SECURITY_CODE)
        if node is None:
            node = etree.SubElement(header, SECURITY_CODE)
        node.text = code

    # -------------------------------------------------------------------------
    # Sending
    # -------------------------------------------------------------------------

    def action_send(self):
        """Send the documents one by one. The background job goes on if there is not enough time."""
        self.ensure_one()
        self.check_access('write')
        self.lock_for_update()
        self.invalidate_recordset()
        if self.state not in ('ready', 'stopped', 'sending'):
            raise UserError(self.env._("Check the file and correct its errors first."))
        if self.case_ids.filtered(lambda case: case.state == 'unknown'):
            raise UserError(self.env._("Tell first whether the document in state \"Sent?\" arrived."))
        if self.case_ids.filtered(lambda case: case.state == 'rejected'):
            raise UserError(self.env._("The DGII rejected a document. Start again before sending."))
        self.company_id._l10n_do_ecf_direct_get_certificate(required=True)
        self.write({'state': 'sending', 'error': False, 'next_try': get_next_try(self, 5, 'l10n_do_ecf_direct.cron_test_set')})
        self._commit()
        self._process()

    def action_stop(self):
        self.check_access('write')
        self.lock_for_update()
        for test_set in self.filtered(lambda s: s.state == 'sending'):
            test_set._stop(self.env._("Stopped by the user."))

    def action_restart(self):
        """The DGII restarts the whole set after a rejection."""
        self.ensure_one()
        self.check_access('write')
        self.lock_for_update()
        if self.state not in ('stopped', 'done'):
            raise UserError(self.env._("Stop the set first."))
        self.case_ids.write({
            'state': 'ready', 'messages': False, 'track_id': False, 'signed_xml': False, 'summary_xml': False,
            'security_code': False,
        })
        self.write({'state': 'ready', 'error': False, 'next_try': False})

    def _stop(self, error):
        self.write({'state': 'stopped', 'error': error, 'next_try': False})

    def _stop_unknown(self, case, error=None):
        self._stop(self.env._(
            "The connection failed while sending %(encf)s (%(error)s), so it may have arrived. Look for it in the "
            "portal of the DGII, and tell Odoo with the buttons of that document.",
            encf=case.encf, error=error or '-'))

    def _commit(self):
        if self.env['account.move']._can_commit():
            self.env.cr.commit()
            self.lock_for_update()
            self.invalidate_recordset()
            self.case_ids.invalidate_recordset()

    @api.model
    def _cron_process(self):
        domain = [('state', '=', 'sending'), ('next_try', '<=', fields.Datetime.now())]

        def postpone(test_set):
            test_set.next_try = get_next_try(test_set, 10, 'l10n_do_ecf_direct.cron_test_set')
        process_queue(self.search(domain, order='next_try'), domain, lambda test_set: test_set._process(), postpone)

    def _process(self):
        """Send each document once the previous one is accepted, stopping at the first problem."""
        self.ensure_one()
        start = monotonic()

        def wait(error, minutes=1):
            self.write({'error': error, 'next_try': get_next_try(self, minutes, 'l10n_do_ecf_direct.cron_test_set')})
        try:
            client = self.company_id._l10n_do_ecf_direct_get_client(ENVIRONMENT)
            while self.state == 'sending' and (case := self._get_next_case()):
                if monotonic() - start > TIME_LIMIT:
                    return wait(False, 0)
                if case.state == 'unknown':  # the server stopped while sending it
                    return self._stop_unknown(case)
                if case.state == 'ready':
                    case._send(client)
                    self._commit()
                for delay in (0.3, 0.7, 2, 4):
                    if case.state != 'in_process':
                        break
                    sleep(delay)
                    case._update_result(client)
                if case.state == 'in_process':
                    return wait(self.env._("The DGII is still validating %s.", case.encf))
                if case.state == 'rejected':
                    return self._stop(self.env._(
                        "The DGII rejected %(encf)s: %(messages)s\nIt restarts the whole set after a rejection. Correct "
                        "the cause, and check in its portal whether it gives you another file.",
                        encf=case.encf, messages=case.messages or '-'))
                self._commit()
        except DgiiNotSent as error:
            return wait(self.env._("The DGII could not be reached (%s).", error), 5)
        except DgiiAccessDenied as error:
            return self._stop(self.env._("The DGII did not authorize the certificate (%s).", error))
        except DgiiUnavailable as error:
            unknown = self.case_ids.filtered(lambda case: case.state == 'unknown')
            if unknown:
                return self._stop_unknown(unknown[0], error)
            return wait(self.env._("The DGII could not be reached (%s).", error), 5)
        except (DgiiError, UserError) as error:
            return self._stop(str(error))
        if self.state == 'sending':
            self.write({'state': 'done', 'error': False, 'next_try': False})
        return None

    def _get_next_case(self):
        """In the order that the DGII asks for: consumer invoices last, and corrected documents before their notes."""
        pending = self.case_ids.filtered(lambda case: case.state not in VALID_STATES)
        in_process = pending.filtered(lambda case: case.state != 'ready')
        if in_process or not pending:
            return in_process[:1]

        def get_rank(case):
            if case.kind in ('summary', 'approval'):
                return 4 if case.kind == 'approval' else 3
            return {'33': 1, '34': 1, '32': 2}.get(case.encf[1:3], 0)
        case = pending.sorted(lambda c: (get_rank(c), c.id))[0]
        seen = case
        while origin := pending.filtered(
            lambda c, case=case: c.kind != 'approval' and case.reference and c.encf == case.reference) - seen:
            case = origin[0]
            seen += case
        return case

    # -------------------------------------------------------------------------
    # Files
    # -------------------------------------------------------------------------

    def action_download_consumer_invoices(self):
        """Whole files of the invoices of which the DGII only received the summary, to upload them to its portal."""
        self.ensure_one()
        self.check_access('read')
        return self.env['l10n_do_ecf_direct.files']._create_zip(self.env._("consumer_invoices.zip"), [
            (f'{case.issuer_rnc}{case.encf}.xml', case.signed_xml.content)
            for case in self.case_ids if case.kind == 'summary' and case.signed_xml
        ])


class L10nDoEcfDirectTestCase(models.Model):
    _name = 'l10n_do_ecf_direct.test.case'
    _description = "Document of an e-CF Certification Test Set"
    _order = 'id'
    _rec_name = 'encf'

    set_id = fields.Many2one('l10n_do_ecf_direct.test.set', required=True, readonly=True, index=True, ondelete='cascade')
    company_id = fields.Many2one(related='set_id.company_id', store=True)
    set_state = fields.Selection(related='set_id.state', string="Set State")
    kind = fields.Selection(
        selection=[('ecf', "e-CF"), ('summary', "Consumer Invoice (Summary)"), ('approval', "Commercial Approval")],
        required=True, readonly=True)
    label = fields.Char("Test Case", readonly=True)
    encf = fields.Char("e-NCF", required=True, readonly=True)
    issuer_rnc = fields.Char(readonly=True)
    buyer_rnc = fields.Char(readonly=True)
    reference = fields.Char("Corrects", readonly=True)
    source = fields.Text(readonly=True, help="XML before signing it")
    summary_source = fields.Text(readonly=True)
    is_dated_when_signing = fields.Boolean(readonly=True)
    problems = fields.Text(readonly=True)
    state = fields.Selection(
        selection=[
            ('error', "Error"),
            ('ready', "Ready"),
            ('unknown', "Sent?"),
            ('in_process', "In Process"),
            ('accepted', "Accepted"),
            ('conditional', "Accepted with Remarks"),
            ('rejected', "Rejected"),
        ],
        required=True, readonly=True)
    messages = fields.Text("Answer of the DGII", readonly=True)
    track_id = fields.Char("Tracking Number", readonly=True)
    signed_xml = fields.Binary("Signed XML", attachment=True, readonly=True)
    filename = fields.Char(compute='_compute_filename')
    summary_xml = fields.Binary("Signed Summary", attachment=True, readonly=True)
    security_code = fields.Char(readonly=True)

    @api.depends('kind', 'issuer_rnc', 'buyer_rnc', 'encf')
    def _compute_filename(self):
        for case in self:
            rnc = case.buyer_rnc if case.kind == 'approval' else case.issuer_rnc
            case.filename = f'{rnc}{case.encf}.xml'

    def _sign(self):
        self.ensure_one()
        Document = self.env['l10n_do_ecf_direct.document']
        certificate = self.company_id._l10n_do_ecf_direct_get_certificate(required=True)
        now = datetime.now(DGII_TIMEZONE).strftime('%d-%m-%Y %H:%M:%S')
        root = etree.fromstring(self.source)
        if self.kind != 'approval':
            root.find('FechaHoraFirma').text = now
        elif self.is_dated_when_signing:
            root.find('.//FechaHoraAprobacionComercial').text = now
        content = Document._sign(root, certificate)
        Document._check_schema(content, 'acecf' if self.kind == 'approval' else f'ecf_{self.encf[1:3]}')
        code = root.findtext(f'.//{{{NS}}}SignatureValue')[:6]
        values = {'signed_xml': BinaryBytes(content, filename=self.filename), 'security_code': code}
        if self.kind == 'summary':
            summary = etree.fromstring(self.summary_source)
            self.set_id._set_security_code(summary, code)
            summary_content = Document._sign(summary, certificate)
            Document._check_schema(summary_content, 'rfce_32')
            values['summary_xml'] = BinaryBytes(summary_content, filename=self.filename)
        self.write(values)

    def _send(self, client):
        client.ensure_login()
        self._sign()
        self.state = 'unknown'  # until there is an answer
        self.set_id._commit()
        try:
            if self.kind == 'approval':
                client.send_approval(self.filename, self.signed_xml.content)
                self.state = 'accepted'
            elif self.kind == 'summary':
                self._set_result(client.send_summary(self.filename, self.summary_xml.content))
            else:
                self.write({
                    'track_id': client.send(self.filename, self.signed_xml.content), 'state': 'in_process'})
        except (DgiiNotSent, DgiiAccessDenied):
            self.state = 'ready'
            raise
        except DgiiRefused as error:
            self.write({'state': 'rejected', 'messages': str(error)})

    def _update_result(self, client):
        result = client.get_result(self.track_id)
        if result.state != 'not_found':
            self._set_result(result)

    def _set_result(self, result):
        self.write({'state': result.state, 'messages': '\n'.join(result.messages) or False})

    def _check_unknown(self):
        self.ensure_one()
        self.check_access('write')
        self.set_id.lock_for_update()
        self.invalidate_recordset()
        if self.state != 'unknown' or self.set_id.state != 'stopped':
            raise UserError(self.env._("It is already known what happened to this document."))

    def action_mark_accepted(self):
        self._check_unknown()
        self.write({'state': 'accepted', 'messages': self.env._("Marked as accepted by %s", self.env.user.name)})

    def action_mark_not_sent(self):
        self._check_unknown()
        self.state = 'ready'


class L10nDoEcfDirectFiles(models.TransientModel):
    _name = 'l10n_do_ecf_direct.files'
    _description = "Files for the Portal of the DGII"

    file = fields.Binary(readonly=True)
    filename = fields.Char(readonly=True)

    @api.model
    def _create_zip(self, filename, files):
        if not files:
            raise UserError(self.env._("There are no files."))
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
            for name, content in files:
                archive.writestr(name, content)
        record = self.create({'file': BinaryBytes(buffer.getvalue(), filename=filename), 'filename': filename})
        return {
            'type': 'ir.actions.act_window',
            'name': self.env._("Files for the Portal of the DGII"),
            'res_model': self._name,
            'res_id': record.id,
            'view_mode': 'form',
            'target': 'new',
        }
