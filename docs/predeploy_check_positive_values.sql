-- Read-only pre-deploy checks. Run on prod BEFORE deploying the positive_values migrations.

-- 1. Rows that violate the new CHECK (> 0) constraints.
-- Any non-zero count blocks `migrate`, EXCEPT core_fertilizerprice (rows are deleted by core 0011).
SELECT 'core_kiosallocation.quota_original' AS chk, COUNT(*) FROM core_kiosallocation WHERE quota_original <= 0
UNION ALL SELECT 'core_fertilizerprice.price_buy', COUNT(*) FROM core_fertilizerprice WHERE price_buy <= 0
UNION ALL SELECT 'core_fertilizerprice.price_sell', COUNT(*) FROM core_fertilizerprice WHERE price_sell <= 0
UNION ALL SELECT 'gudang_salesorderallocation.tonnage', COUNT(*) FROM gudang_salesorderallocation WHERE tonnage <= 0
UNION ALL SELECT 'gudang_warehousetransfer.tonnage', COUNT(*) FROM gudang_warehousetransfer WHERE tonnage <= 0
UNION ALL SELECT 'gudang_distribution.tonnage', COUNT(*) FROM gudang_distribution WHERE tonnage <= 0
UNION ALL SELECT 'gudang_distributionitem.tonnage', COUNT(*) FROM gudang_distributionitem WHERE tonnage <= 0
UNION ALL SELECT 'gudang_ordernoteitem.tonnage', COUNT(*) FROM gudang_ordernoteitem WHERE tonnage <= 0
UNION ALL SELECT 'keuangan_payment.amount', COUNT(*) FROM keuangan_payment WHERE amount <= 0
UNION ALL SELECT 'keuangan_biayaoperasional.nominal', COUNT(*) FROM keuangan_biayaoperasional WHERE nominal <= 0;

-- 2. Info (slice B): SOs whose per-SO balance is already negative; they cannot take more consumption after deploy.
-- physical = SUM transfers - SUM PHYSICAL items; virtual = SUM allocations - SUM transfers - SUM VIRTUAL items.
SELECT so.id, so.so_number,
       COALESCE(a.t, 0) - COALESCE(t.t, 0) - COALESCE(i.v, 0) AS virtual_balance,
       COALESCE(t.t, 0) - COALESCE(i.p, 0) AS physical_balance
FROM gudang_salesorder so
LEFT JOIN (SELECT sales_order_id, SUM(tonnage) t FROM gudang_salesorderallocation GROUP BY 1) a ON a.sales_order_id = so.id
LEFT JOIN (SELECT source_so_id, SUM(tonnage) t FROM gudang_warehousetransfer GROUP BY 1) t ON t.source_so_id = so.id
LEFT JOIN (SELECT source_so_id,
                  SUM(tonnage) FILTER (WHERE source_type = 'VIRTUAL') v,
                  SUM(tonnage) FILTER (WHERE source_type = 'PHYSICAL') p
           FROM gudang_distributionitem GROUP BY 1) i ON i.source_so_id = so.id
WHERE COALESCE(a.t, 0) - COALESCE(t.t, 0) - COALESCE(i.v, 0) < 0
   OR COALESCE(t.t, 0) - COALESCE(i.p, 0) < 0;

-- 3. Info (slice A): non-superusers who will be locked out (no kabupaten).
SELECT u.username FROM auth_user u LEFT JOIN core_userprofile p ON p.user_id = u.id
WHERE NOT u.is_superuser AND u.is_active AND p.kabupaten_id IS NULL;
