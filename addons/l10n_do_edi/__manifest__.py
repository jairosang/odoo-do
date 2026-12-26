{
    'name': 'Dominican Republic - Electronic Invoicing (e-CF)',
    'summary': 'Generate and sign DGII electronic fiscal documents (e-CF)',
    'countries': ['do'],
    'version': '1.0',
    'category': 'Accounting/Localizations/EDI',
    'depends': ['l10n_do', 'certificate'],
    'data': [
        'security/ir.access.csv',
        'data/ecf_templates.xml',
        'views/certificate_views.xml',
        'views/ncf_range_views.xml',
        'views/account_move_views.xml',
        'views/res_config_settings_views.xml',
        'wizard/account_move_reversal_views.xml',
    ],
    'author': 'jairosang',
    'license': 'LGPL-3',
}
