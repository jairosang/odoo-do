-- a copy of the database must not issue real e-CFs
UPDATE res_company
   SET l10n_do_ecf_direct_environment = 'testecf';

UPDATE l10n_do_ecf_direct_document
   SET environment = 'testecf',
       next_try = NULL
 WHERE state IN ('signed', 'in_process');

UPDATE l10n_do_ecf_direct_document
   SET delivery_next_try = NULL;

UPDATE l10n_do_ecf_direct_received
   SET next_try = NULL,
       environment = 'testecf';

UPDATE l10n_do_ecf_direct_test_set
   SET next_try = NULL,
       state = 'stopped'
 WHERE state = 'sending';
