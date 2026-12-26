{
    'name': 'Dominican Republic - Electronic Invoicing (e-CF)',
    'summary': 'Generate and sign DGII electronic fiscal documents (e-CF)',
    'countries': ['do'],
    'version': '1.0',
    'category': 'Accounting/Localizations/EDI',
    'depends': ['l10n_do', 'certificate'],
    'data': [
        'views/certificate_views.xml',
        'views/res_config_settings_views.xml',
    ],
    'author': 'jairosang',
    'license': 'LGPL-3',
}
