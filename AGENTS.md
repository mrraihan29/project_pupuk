# SIM-DP — Sistem Informasi Manajemen Distribusi Pupuk

Django monolith (server-rendered) for a fertilizer distributor (CV): penebusan from the factory, warehouse transfer, delivery to kios (Surat Jalan), auto invoicing, payments, operating costs, P&L. Full audit and known bugs: `HANDOVER_AUDIT_REPORT.md`. UI text is Bahasa Indonesia; talk to the user in Bahasa Indonesia.

## Stack
- Python 3.11, Django 5.0, **PostgreSQL only** (no SQLite fallback; settings fail fast without `SECRET_KEY`).
- Function-based views + Django templates, Bootstrap 5.3 (CDN with `static/vendor` fallback), vanilla JS, no build step.
- whitenoise for static, xhtml2pdf for PDFs, optional Cloudflare R2 media (enabled when `R2_ACCESS_KEY_ID` is set).
- Deploy: `Dockerfile` → Coolify on Hostinger VPS; entrypoint runs `migrate` → `collectstatic` → gunicorn.

## Commands (Windows, venv in `.venv/`)
- Run: `.venv\Scripts\python manage.py runserver` (needs `.env` with `SECRET_KEY`, `DEBUG=True`, `DB_*`).
- Check: `.venv\Scripts\python manage.py check`
- Tests (bash, local Postgres via pgpass; never the `.env` host): `DB_HOST=localhost DB_PORT=5432 DB_USER=postgres DB_PASSWORD= DB_NAME=simdp_local .venv/Scripts/python.exe manage.py test` (39 tests: `gudang/tests.py`, `gudang/test_so_lock.py`, `keuangan/tests.py`, `core/test_scope.py`, `core/test_positive.py`).
- NEVER run the root scripts `setup_master_data.py` / `simulation_*.py` against a real DB: they assume `manage.py flush` and create `admin/admin123`.

## Layout
- `sim_dp/` settings + root urls (all app urls mounted at `/`).
- `core/` master data (Kabupaten, Kecamatan, JenisPupuk, FertilizerPrice per kabupaten, Kios, KiosAllocation, Armada, CompanyProfile, UserProfile), dashboard, raport kios, laporan keuangan, setup pages, `utils.py` (scoping + price lookup).
- `gudang/` SalesOrder(+Allocation), WarehouseTransfer, Distribution(+DistributionItem), StockCard ledger, OrderNote(+Item), stock opname, print SJ.
- `keuangan/` Invoice, Payment, BiayaOperasional, kartu kontrol armada, print invoice.
- `templates/<app>/…`, `templates/base.html` (sidebar menu), `static/css/app.css`, `static/js/layout.js`.

## Domain glossary
- **Penebusan / SO** = purchase from the factory (not a customer sales order). Creates **stok VIRTUAL** (owned, still at factory/GPP).
- **Transfer** = pull virtual stock into own warehouse (**stok PHYSICAL**, "Gudang PUD").
- **Distribusi / Surat Jalan (SJ)** = delivery to a kios; each item sources VIRTUAL (direct from GPP) or PHYSICAL, always tied to an SO.
- **Alokasi / kuota** = yearly ton quota per kios × jenis (`KiosAllocation.quota_remaining`, DB check ≥ 0).
- **pkp_date** = tax/admin date; invoice `issue_date` = pkp_date, due = +3 days.
- All quantities are **tons**; prices are **per ton per kabupaten**.

## Invariants (do not break)
- `StockCard` is written only by signals in `gudang/signals.py` (plus `ADJUST` from opname). Reference formats: `SO-{so_id}`, `TRF-{trf_id}-V|P`, `SJ-{dist_id}-{item_id}-V|P-IN|P-OUT`, legacy `SJ-{dist_id}`, `ADJ-{timestamp}`. `_enrich_stock_cards` parses these.
- Kuota is adjusted in DistributionItem signals (`_apply_quota`); `distribution_edit` corrects kuota when kios/year changes.
- Price snapshot (`price_sell_snapshot`/`price_buy_snapshot`) is set on first DistributionItem save; invoices and P&L use it.
- Invoices are upserted in `transaction.on_commit` from Distribution/DistributionItem signals (`keuangan/signals.py`); `Invoice.total_paid` is maintained by Payment signals (APPROVED only).
- SO stock writes lock SOs via `lock_sales_orders` (order SO -> StockCard -> KiosAllocation); the per-SO balance rule (>= 0) lives in `check_so_balance`, both in `gudang/signals.py`.
- Distribution header fields `source_type/jenis_pupuk/tonnage/source_so` mirror the first item (legacy); real data is in items.

## Access control (actual behaviour)
- `get_scope_kabupaten(request)` / `scope_by_kabupaten(qs, user, lookup)` in `core/utils.py`. Superuser: all, optional `?kabupaten=`. Non-superuser: their `UserProfile.kabupaten`; if NULL they get 403 everywhere except `/accounts/` via `core/middleware.py` (helpers also fail closed). `/admin/` is superuser-only.
- Superuser-only: setup pages, all `*_edit` views. `is_staff`: master pupuk/harga, laporan keuangan — but every user created via Setup gets `is_staff=True`. Groups `Admin`/`Staff` exist but are never checked. `@owner_required` checks group `Owner`, which is never created (so superuser-only in practice); Kartu Stok, its physical export and opname use it.

## Conventions
- Views: FBV + `@login_required`, `messages.success/error`, redirect to `<x>_list`; wrap writes in `transaction.atomic()`.
- Forms: ModelForms with Bootstrap classes in `widgets`; inline formsets for parent-child (SO allocations, SJ items, order items, kios allocations).
- Money/qty: `Decimal`, never float. Currency inputs use class `currency-input` (commas stripped on submit in `base.html`).
- Git: commit only when the user asks; never push.
- Never merge, rebase, `reset --hard`, `--amend`, `--no-verify` or delete branches without an explicit instruction.
