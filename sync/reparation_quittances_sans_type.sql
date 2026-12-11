-- Quittances saved by « Gestion des clients » (new client -> police -> quittance) before the fix of POST /api/polices:
-- stored without type, TC or échéance, so « Saisir les pièces de règlement » (type 'P' only) did not list them.
-- As the legacy data: a police's first quittance is a quittance de prime ('P'), au comptant ('C'), due on the police's
-- date d'effet. Only the app's own numbers (yyyymmdd + 6 digits) are touched; nothing else is changed.

BEGIN;

-- what will be repaired
SELECT q.num_quittance, TRIM(q.code_client) AS code_client, q.type_quittance, q.tc, q.echeance, p.effet
FROM dbo."TQuittance" q LEFT JOIN dbo."TPolice" p ON TRIM(p.num_int) = TRIM(q.num_int)
WHERE COALESCE(TRIM(q.type_quittance), '') = '' AND TRIM(q.num_quittance) ~ '^20[0-9]{12}$'
ORDER BY q.num_quittance;

UPDATE dbo."TQuittance" q
SET type_quittance = 'P',
    tc = COALESCE(NULLIF(TRIM(q.tc), ''), 'C'),
    echeance = COALESCE(q.echeance, (SELECT p.effet FROM dbo."TPolice" p WHERE TRIM(p.num_int) = TRIM(q.num_int) LIMIT 1))
WHERE COALESCE(TRIM(q.type_quittance), '') = '' AND TRIM(q.num_quittance) ~ '^20[0-9]{12}$';

COMMIT;
