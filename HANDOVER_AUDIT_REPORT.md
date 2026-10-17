# HANDOVER AUDIT REPORT — SIM-DP (Sistem Informasi Manajemen Distribusi Pupuk)

> Tanggal audit: 18 Oktober 2026 · Basis kode: branch `main` @ `6a11ca6` · Sifat: **read-only** (tidak ada kode fungsional yang diubah).
> Cakupan yang dibaca: seluruh `models.py`, `signals.py`, `views.py`, `forms.py`, `urls.py`, `utils.py`, `settings.py`, `Dockerfile`, rantai migrasi, template utama (`base.html`, form distribusi, list), serta dokumen `README.md`, `ROADMAP.md`, `workflow.md`, `review.md`, `PROJECT_DOCUMENTATION.md`, `UI UX DESIGN DRAFT.pdf`.
> Tidak dijalankan: test suite (butuh database PostgreSQL untuk test DB). Lihat bagian 8.

---

## 0. Ringkasan Eksekutif

SIM-DP adalah **monolith Django 5.0 server-rendered** yang cukup matang untuk alur inti distributor pupuk bersubsidi: Penebusan (SO ke pabrik) → stok virtual → Transfer ke gudang → Surat Jalan ke kios (memotong kuota alokasi tahunan) → Invoice otomatis → Pembayaran → Biaya operasional → Laporan Laba Rugi. Ledger stok (`StockCard`) dan sinkronisasi invoice digerakkan oleh **Django signals**.

Kekuatan: model domain jelas (stok dual-layer virtual/fisik), price snapshot pada item distribusi, kuota kios dilindungi `select_for_update` + `CheckConstraint`, multi-kabupaten sudah dirancang, ada test regresi untuk bug ledger.

Kelemahan utama:
1. **Isolasi data antar kabupaten bisa bocor** (helper scoping mengembalikan seluruh data bila user tidak punya kabupaten; beberapa endpoint tanpa cek scope).
2. **Stok SO tidak terlindungi dari race condition** — hanya kuota yang dikunci; dua Surat Jalan bersamaan bisa menjual melebihi sisa SO.
3. **Tidak ada validasi server-side untuk nilai negatif** (pembayaran, tonase transfer, alokasi SO, biaya).
4. **RBAC praktis hanya dua tingkat** (superuser vs semua user lain); role Admin/Staff/Owner tidak ditegakkan.
5. **Dua definisi "stok fisik"** yang tidak konsisten (per-SO vs ledger global), dan stok fisik tidak dipisah per kabupaten/gudang.
6. Banyak kapabilitas IMS standar **belum ada**: supplier master, batch/lot, metode costing (FIFO/average), multi-gudang, konversi satuan (sak/kg), subsidi/non-subsidi, diskon/tier harga, retur, aging piutang, audit trail, hapus/batal transaksi via UI.

---

## 1. Tech Stack & Arsitektur Sistem

### 1.1 Stack
| Lapisan | Teknologi |
|---|---|
| Backend | Python 3.11, Django 5.0, function-based views, Django ORM, Django signals |
| Database | PostgreSQL (wajib; tidak ada fallback SQLite) via `psycopg2-binary` |
| Frontend | Django Templates (SSR), Bootstrap 5.3 (CDN + fallback `static/vendor`), Bootstrap Icons, Google Font Poppins, vanilla JS (tanpa bundler/framework) |
| PDF | `xhtml2pdf` (export kartu stok); surat jalan & invoice dicetak via print browser |
| Static/Media | whitenoise `CompressedManifestStaticFilesStorage`; media lokal atau Cloudflare R2 (`django-storages`, aktif bila `R2_ACCESS_KEY_ID` di-set) |
| Infra | `Dockerfile` (python:3.11-slim) → Coolify di VPS Hostinger; entrypoint `migrate` → `collectstatic` → gunicorn |
| Konfigurasi | `.env` via `python-dotenv` (`SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`, `DB_*`, cookie flags, `R2_*`) |

### 1.2 Pola Arsitektur
- **Monolith SSR**, bukan API-driven/SPA. Satu-satunya endpoint JSON: `api/armada-history/` (dan tidak dipakai template mana pun). Satu fragment HTML via `fetch`: `so/<pk>/tracker/`.
- **3 Django app** berbagi satu `urls` root di prefix `/`:
  - `core` — master data, dashboard, raport kios, laporan keuangan, halaman setup, helper scoping & harga (`core/utils.py`).
  - `gudang` — Penebusan (SO), Transfer, Distribusi/Surat Jalan, Kartu Stok, Stock Opname, Catatan Order.
  - `keuangan` — Invoice, Payment, Biaya Operasional, Kartu Kontrol Armada.
- **Business logic tersebar di 3 tempat**: `Model.clean()`, fungsi validasi di view (`validate_distribution_items`, `gudang/views.py:308`), dan **signals** (`gudang/signals.py`, `keuangan/signals.py`). Tidak ada service layer.

### 1.3 Alur Data (DB → Backend → Frontend)
```
Form POST ──► View (FBV) ──► Form/Formset.is_valid() + Model.clean()
                │                └─► validate_distribution_items()  (cek stok SO, kuota, harga)
                ▼
        transaction.atomic(): model.save()
                │
                ├─► post_save signals (gudang/signals.py)
                │     ├─ StockCard upsert (ledger VIRTUAL/PHYSICAL)
                │     ├─ recompute_stock_balance()  (tulis ulang saldo berjalan seluruh ledger per jenis)
                │     ├─ _apply_quota()            (KiosAllocation.quota_remaining, select_for_update)
                │     └─ update_so_closure()        (SalesOrder.is_closed)
                └─► transaction.on_commit → keuangan/signals.py
                      └─ _upsert_invoice()  (total dari price snapshot; error hanya di-log)
                ▼
View GET ──► QuerySet (+ scope kabupaten) ──► agregasi di Python ──► Template Bootstrap
```

---

## 2. Business Flow (Konteks CV Distributor Pupuk)

### 2.1 Glosarium domain (sesuai kode)
| Istilah | Makna di sistem |
|---|---|
| **Penebusan / SO** (`SalesOrder`) | Pembelian/penebusan ke pabrik (bukan SO ke pelanggan). Nomor SO dari pabrik, 1 SO = 1 jenis pupuk, dirinci per kecamatan (`SalesOrderAllocation`). |
| **Stok Virtual** | Barang milik CV yang masih di pabrik/GPP. Masuk saat SO dibuat. |
| **Stok Fisik** | Barang di gudang sendiri ("Gudang PUD"). Masuk via Transfer. |
| **Transfer** (`WarehouseTransfer`) | Tarik stok virtual SO → fisik. |
| **Distribusi / Surat Jalan** (`Distribution` + `DistributionItem`) | Pengiriman ke kios. Tiap item bersumber VIRTUAL (langsung GPP) atau PHYSICAL (gudang), **selalu** terkait SO. |
| **Alokasi / Kuota** (`KiosAllocation`) | Jatah tahunan (ton) per kios × jenis pupuk; dipotong saat distribusi. |
| **Catatan Order** (`OrderNote`) | Pesanan masuk dari kios (opsional), tidak memotong stok; dipakai prefill SJ. |
| **Tanggal PKP** | Tanggal administrasi pajak; menjadi `issue_date` invoice. |

### 2.2 Master Data
| Kebutuhan (prompt) | Kondisi di kode |
|---|---|
| Produk pupuk | `JenisPupuk` (name, code, is_active) — **global** lintas kabupaten. Tidak ada kategori subsidi/non-subsidi, merek, HET. |
| Satuan sak/kg/ton | **Hanya ton** (Decimal 2 digit). Tidak ada konversi satuan. |
| Harga | `FertilizerPrice` per jenis × kabupaten (harga tebus & jual per ton). Tidak ada histori harga, tier, diskon. |
| Supplier/pabrik | **Tidak ada model**. Nomor SO teks bebas. |
| Pelanggan | `Kios` (per kecamatan). Tidak ada kelompok tani, credit limit, termin pembayaran. |
| Wilayah | `Kabupaten` → `Kecamatan` (FK nullable) → `Kios`. |
| Multi-gudang | **Tidak ada model gudang**. Stok fisik = satu kolam global per jenis pupuk. |
| Armada | `Armada` (nopol, supir, foto); snapshot supir/nopol disimpan di SJ. |
| Profil perusahaan | `CompanyProfile` default + opsional per kabupaten (kop SJ/invoice). |

### 2.3 Inbound / Pengadaan
1. Input Penebusan (`so_create`): header SO + alokasi per kecamatan. Signal membuat `StockCard IN_SO` (VIRTUAL) = total alokasi.
2. Transfer (`transfer_create`): validasi `WarehouseTransfer.clean()` (≤ sisa virtual SO) → signal membuat `OUT_TRF` (VIRTUAL) + `IN_TRF` (PHYSICAL).
3. **Tidak ada**: PO terpisah dari penebusan, penerimaan barang parsial dengan selisih (GRN), batch/lot/tanggal kadaluarsa, harga perolehan per penebusan.

### 2.4 Manajemen Inventori
- **Ledger**: `StockCard` (qty_in, qty_out, balance) per jenis × tipe stok; saldo berjalan ditulis ulang oleh `recompute_stock_balance` (`gudang/signals.py:24`).
- **Metode costing**: tidak ada FIFO/FEFO/Average. HPP = `price_buy_snapshot` (harga master saat SJ dibuat). Persediaan di laporan dinilai `stok fisik × harga beli master saat ini`.
- **Mutasi antar gudang**: tidak ada (hanya virtual → fisik).
- **Stock Opname** (`stock_opname`, staff): satu baris `ADJUST` sebesar selisih terhadap saldo ledger global. Tidak ada kategori rusak/susut/hilang, tidak ada approval.
- **Low stock alert**: tidak ada (ROADMAP F2-08).
- **Distribusi VIRTUAL** menulis 3 kartu: `OUT_DIST_V` (virtual), `IN_DIST_P` (fisik, tanggal kirim) dan `OUT_DIST_P` (fisik, tanggal PKP) — "mampir administrasi" ke gudang.

### 2.5 Outbound / Distribusi & Keuangan
1. (Opsional) Catatan Order → tombol buat SJ dengan prefill.
2. Surat Jalan multi-item (`distribution_create`): validasi harga > 0, jenis = jenis SO, sisa stok per SO, kuota kios; nomor `SJ/YYYYMMDD/XXXX`.
3. Invoice otomatis (`_upsert_invoice`): nomor `INV/…` dari nomor SJ, total = Σ tonase × harga jual snapshot (dibulatkan ke rupiah), jatuh tempo **+3 hari** dari tanggal PKP.
4. Pembayaran (`payment_create`): lock invoice, cek ≤ sisa, status default APPROVED; void via `payment_void`. Status invoice UNPAID/PARTIAL/PAID dari `total_paid`.
5. Biaya Operasional: status PROSES → SELESAI/TOLAK oleh `@owner_required`.
6. Laporan Laba Rugi per kabupaten: omzet & HPP dari snapshot item SJ (by `distribution.date`), opex SELESAI, piutang historis per tanggal akhir, arus kas = pembayaran APPROVED − opex, "neraca" ringkas.
7. **Tidak ada**: Delivery Order terpisah dari SJ, konfirmasi terima barang, retur, nota kredit, aging piutang, credit limit, PPN/pajak, kwitansi, statement of account.

---

## 3. User Requirements & RBAC

### 3.1 Role menurut dokumentasi vs realita
| Role (dokumen) | Implementasi nyata |
|---|---|
| Superuser | `is_superuser`. Akses semua kabupaten, satu-satunya yang bisa edit SO/Transfer/SJ/Invoice/Payment/Biaya, setup, approve biaya. |
| Admin Kabupaten | Group `Admin` dibuat, **tidak pernah dicek** di kode. Sama persis dengan Staff. |
| Staff | Group `Staff` dibuat, tidak pernah dicek. Semua user baru dibuat dengan `is_staff=True` (`core/forms.py:221`, `core/forms.py:298`), sehingga gate `is_staff` (opname, master harga, laporan keuangan) **terbuka untuk semua user**. |
| Owner | `@owner_required` (`core/decorators.py:6`) mengecek group `Owner` yang **tidak pernah dibuat** dan tidak bisa dipilih di form user → hanya superuser yang bisa approve/tolak/hapus biaya. |

### 3.2 Matriks akses aktual
| Aksi | Siapa yang bisa |
|---|---|
| Lihat dashboard, list SO/transfer/SJ/order/invoice/biaya | Semua user login (di-scope kabupaten bila profil punya kabupaten) |
| Buat SO, Transfer, SJ, Catatan Order, Pembayaran, Biaya | Semua user login |
| CRUD Kios + alokasi kuota, CRUD Armada | Semua user login (tanpa cek role) |
| Void pembayaran | Semua user login (`keuangan/views.py:132`) |
| Ubah harga, tambah/arsip/hapus Jenis Pupuk (global) | Semua user yang dibuat via Setup (karena `is_staff=True`) |
| Stock opname, Laporan keuangan | Sama seperti di atas |
| Edit SO/Transfer/SJ/Order/Invoice/Payment/Biaya | Superuser |
| Setup kabupaten/kecamatan/user/profil | Superuser |
| Approve/Tolak/Hapus biaya | Superuser (group Owner tidak ada) |

### 3.3 Kebutuhan dari prompt yang belum terpetakan
- Role **Finance/Kasir** terpisah dari Admin Gudang — belum ada.
- Role **Sales/Supir** (mis. konfirmasi terima di lapangan) — belum ada.
- Pemisahan tugas (segregation of duties): pembuat transaksi ≠ pemberi approval — belum ada (pembayaran langsung APPROVED).

---

## 4. Website Flow & UI/UX Journey

### 4.1 Navigasi
Login (`/accounts/login/`) → Dashboard (`/`) → sidebar: **Gudang** (Catatan Order, Penebusan, Transfer, Distribusi) · **Monitoring** (Kartu Stok, Raport Kios) · **Keuangan** (Tagihan & Pembayaran, Biaya Operasional, Kartu Kontrol Armada, Laporan Keuangan) · **Master Data** (Kabupaten*, Kecamatan*, Kios, Armada, Pupuk & Harga) · **Pengaturan*** (Profil Perusahaan, Manajemen User) — *superuser.

Journey transaksi utama: Penebusan → Transfer (opsional) → Distribusi (dari Catatan Order atau baru) → Cetak SJ → Tagihan → Bayar → Cetak Invoice. Alur ini lengkap dan tidak ada halaman yang terputus total.

### 4.2 Temuan UI/UX
| # | Temuan | Lokasi |
|---|---|---|
| U1 | Form Kios & Armada tidak me-render error per field, dan view tidak memberi `messages.error` → submit gagal terlihat "diam" | `templates/core/kios_form.html`, `armada_form.html`, `core/views.py:74-112, 326-349` |
| U2 | Label topbar hard-coded "Owner / Admin"; ikon lonceng dekoratif dengan titik merah permanen | `templates/base.html:203-212` |
| U3 | Tidak ada pagination/pencarian/filter tanggal di semua list kecuali Kartu Stok | list SO, transfer, distribusi, invoice, biaya, kios |
| U4 | Tidak ada tombol hapus/batal SJ, SO, Transfer di UI; koreksi hanya via edit (superuser) atau Django admin | `gudang/urls.py` |
| U5 | Pesan error menyesatkan: tabrakan nomor SJ (`IntegrityError`) ditampilkan "Kuota atau stok tidak mencukupi" | `gudang/views.py:535-536` |
| U6 | Exception mentah ditampilkan ke user (`f"Gagal Simpan: {e}"`, `f"Terjadi kesalahan database: {e}"`) | beberapa view gudang |
| U7 | Laporan Keuangan kosong total bila satu saja jenis pupuk aktif belum punya harga di kabupaten itu | `core/views.py:642-649` |
| U8 | Superuser wajib pilih kabupaten untuk laporan & harga; filter kabupaten tidak sticky antar halaman | `core/views.py:392, 637` |
| U9 | Tidak ada guard double-submit di form besar (SJ, pembayaran) | `templates/gudang/distribution_form.html` |
| U10 | Status pembayaran PENDING didokumentasikan tetapi tidak bisa dipilih (PaymentForm tanpa field status) | `keuangan/forms.py:10` |
| U11 | Endpoint `api/armada-history/` tidak dipakai UI; view redirect stub `master_harga`, `jenis_pupuk_list/edit` + template `jenis_pupuk_*.html` tidak terpakai | `keuangan/urls.py:25`, `core/views.py:367-537` |
| U12 | Branding tidak konsisten: default "CV. BERKAH TANI", CSV "SIM BADA TANI", desain "CV. Sembada Tani" | `core/models.py:8`, `core/views.py:1141` |
| U13 | Favicon terhapus di working tree (belum di-commit) → 404 favicon | `git status` |

Yang sudah baik: loading spinner + error handling pada modal tracker SO, validasi formset SJ menampilkan error per baris, format ribuan pada input uang, sidebar responsif.

### 4.3 Mock / hardcoded data
Tidak ditemukan halaman yang memakai data dummy; semua halaman membaca DB. Hard-code yang ada: label role topbar, jatuh tempo +3 hari, kategori biaya (enum), default jenis kartu stok `NPK`.

---

## 5. Audit Kelemahan Backend & Database

### 5.1 Keamanan & Otorisasi
| ID | Temuan | Dampak | Lokasi |
|---|---|---|---|
| S1 | `scope_by_kabupaten` / `get_scope_kabupaten` mengembalikan **semua data** bila user non-superuser tidak punya kabupaten (UserProfile dibuat otomatis dengan kabupaten NULL, mis. user dibuat via Django admin/`createsuperuser` lalu diturunkan). Semua guard `if kab:` ikut terlewati. | Kebocoran data lintas kabupaten | `core/utils.py:19-50`, `core/signals.py:10-15` |
| S2 | Endpoint tanpa cek scope: `so_tracker`, `stock_card_list`, `stock_card_export_physical`, `get_armada_history`, `kartu_kontrol_armada`, `ops_approve/reject/delete`; `transfer_edit`/`so_edit` tidak memeriksa kabupaten (superuser saja, aman) | IDOR lintas kabupaten (baca) | `gudang/views.py:160, 711, 936`, `keuangan/views.py:294-378` |
| S3 | Cek scope pembayaran/invoice dilewati bila `kab` None (`if kab and inv_kab and …`) | Sama dengan S1 | `keuangan/views.py:103-108, 140-145, 387-391` |
| S4 | RBAC lemah (lihat 3.2): user biasa bisa void pembayaran, ubah harga, arsip jenis pupuk global, CRUD kuota kios | Fraud/kesalahan operasional | `core/forms.py:221,298`, `core/decorators.py` |
| S5 | Skrip root `setup_master_data.py` membuat `admin/admin123` dan skrip simulasi mengasumsikan `flush`; ikut ter-copy ke image Docker | Risiko kredensial lemah / data terhapus bila dijalankan di prod | root `*.py`, `Dockerfile` (`COPY . .`) |
| S6 | Tidak ada rate limiting login, tidak ada audit trail | Brute force, tidak ada jejak siapa mengubah apa | — |
| S7 | Container berjalan sebagai root; `DEBUG` default aman (False), cookie secure default True, CSRF aktif — baik | — | `Dockerfile`, `sim_dp/settings.py` |

### 5.2 Race Condition & Integritas Transaksi
| ID | Temuan | Lokasi |
|---|---|---|
| R1 | **Stok SO tidak dikunci.** `validate_distribution_items` dan "safety net" di signal membaca saldo via agregasi tanpa lock (`get_virtual_balance`, `get_physical_balance`, `_get_stock_balance`). Di READ COMMITTED, dua SJ/transfer simultan dari SO yang sama sama-sama lolos → stok SO negatif. Lock `select_for_update` di `recompute_stock_balance`/`update_so_closure` terjadi **setelah** pengecekan. Klaim ROADMAP "race condition guard" hanya benar untuk kuota. | `gudang/views.py:308-411`, `gudang/signals.py:42-55, 398-417`, `gudang/models.py:50-78, 127-148` |
| R2 | `WarehouseTransfer`: validasi di `clean()` tanpa lock; safety net di signal hanya untuk `created`, edit tidak dicek | `gudang/models.py:127`, `gudang/signals.py:129-134` |
| R3 | Pembayaran: `payment_create` sudah lock invoice (baik); `payment_edit` dan `payment_void` tidak lock | `keuangan/views.py:132-205` |
| R4 | Invoice dibuat di `on_commit` dan exception **hanya di-log** → SJ bisa tersimpan tanpa invoice (piutang hilang tanpa notifikasi) | `keuangan/signals.py:67-75, 137-162` |
| R5 | Restore kuota saat hapus item SJ menelan exception (mis. alokasi sudah dihapus) → kuota tidak kembali, hanya log | `gudang/signals.py:512-525` |

### 5.3 Validasi Input
| ID | Temuan | Lokasi |
|---|---|---|
| V1 | Tidak ada `MinValueValidator` server-side: `Payment.amount` negatif lolos (cek hanya `> sisa`) → `total_paid` berkurang; `WarehouseTransfer.tonnage` negatif menambah stok virtual; `SalesOrderAllocation.tonnage` negatif/0; `BiayaOperasional.nominal` negatif; `KiosAllocation.quota_original` negatif (tertahan constraint hanya di remaining) | `keuangan/models.py:101, 33`, `gudang/models.py:93, 114`, `gudang/forms.py:42-46` |
| V2 | `laporan_keuangan` meneruskan `start`/`end` string mentah ke ORM → tanggal tidak valid = HTTP 500 | `core/views.py:601-602` |
| V3 | `stock_card_list` menerima `stock` bebas (bukan PHYSICAL/VIRTUAL) → hasil kosong tanpa pesan | `gudang/views.py:724` |
| V4 | Mengubah `quota_original` alokasi yang sudah ada **tidak** menyesuaikan `quota_remaining` → kuota drift; alokasi yang sudah terpakai bisa dihapus | `core/views.py:133-144` |
| V5 | `master_data_pupuk`: request GET membuat baris harga 0 (side effect); user non-superuser tanpa kabupaten → `IntegrityError` 500 (kabupaten NOT NULL) | `core/views.py:409-415` |
| V6 | `Payment.clean()` dan `PaymentForm.clean_amount()` tidak memperhitungkan pembayaran PENDING | `keuangan/models.py:111-132`, `keuangan/forms.py:30-42` |

### 5.4 Kalkulasi Stok & Keuangan
| ID | Temuan | Lokasi |
|---|---|---|
| K1 | **Dua definisi stok fisik**: validasi SJ memakai saldo fisik per SO (transfer − item PHYSICAL), sedangkan dashboard/ledger/opname/safety-net memakai saldo ledger global per jenis. Opname `ADJUST` tidak pernah memengaruhi saldo per SO → hasil opname diabaikan validasi SJ. | `gudang/models.py:65-78`, `gudang/views.py:387-399`, `gudang/signals.py:411-417`, `gudang/views.py:1011-1067` |
| K2 | Stok fisik **tidak punya dimensi kabupaten/gudang**; laporan per kabupaten menilai persediaan global × harga beli kabupaten itu → total persediaan antar kabupaten terhitung ganda | `core/views.py:694-705` |
| K3 | Distribusi VIRTUAL mencatat `IN_DIST_P` pada tanggal kirim dan `OUT_DIST_P` pada tanggal PKP → stok fisik "hantu" di antara dua tanggal | `gudang/signals.py:437-463` |
| K4 | Edit header SJ (tanggal/kios) tanpa mengubah item tidak memperbarui tanggal/deskripsi StockCard; price snapshot tidak dihitung ulang bila kios pindah kabupaten | `gudang/signals.py:192-208`, `gudang/views.py:571-706` |
| K5 | Omzet diakui pada `distribution.date`, piutang pada `invoice.issue_date` (= PKP) → periode laporan bisa tidak sinkron | `core/views.py:661-665, 754-756` |
| K6 | Invoice dibulatkan ke rupiah penuh (`quantize(Decimal('1'))`) sedangkan laporan tidak → selisih kecil omzet vs tagihan | `keuangan/signals.py:33` |
| K7 | Nomor SJ `SJ/YYYYMMDD/<4 hex>` (65.536 kombinasi/hari) bisa bertabrakan; nomor invoice diturunkan dari nomor SJ | `gudang/models.py:196-199` |
| K8 | `KiosAllocation.year` default dievaluasi saat import (`timezone.now().year`) → tahun default salah setelah pergantian tahun tanpa restart | `core/models.py:115` |

### 5.5 Skema & Normalisasi
- `Distribution` menyimpan `source_type/jenis_pupuk/tonnage/source_so` duplikat dari item pertama (legacy) dan masih punya handler signal legacy aktif (`gudang/signals.py:192-330`).
- `Kecamatan.name` unik global (nama kecamatan sama di kabupaten berbeda tidak bisa) dan `kabupaten` nullable.
- `OrderNoteItem.linked_sales_order` / `linked_distribution` tidak pernah dipakai.
- `OrderNote.mark_done()` menyetel `is_deleted=True` — status "selesai" dan "hapus" bercampur.
- `StockCard.reference_number` tidak unik & tidak di-index; relasi ke dokumen hanya via parsing string.
- Gap penomoran migrasi (gudang 0002–0006, keuangan 0002 tidak ada di repo). Pastikan tabel `django_migrations` produksi konsisten sebelum membuat migrasi baru.

### 5.6 Performa (N+1 & skala)
| ID | Temuan | Lokasi |
|---|---|---|
| P1 | `recompute_stock_balance` mengunci & menulis ulang **seluruh** ledger satu jenis pupuk pada setiap transaksi (O(n) dan serialisasi semua transaksi per jenis) | `gudang/signals.py:24-39` |
| P2 | `stock_card_list` memuat seluruh ledger ke memori Python lalu paginate | `gudang/views.py:746-790` |
| P3 | `so_list`: 2 query per SO; `distribution_create`: `so_data_map` untuk **semua** SO (termasuk closed) × 4 query | `gudang/views.py:46-47, 555-561` |
| P4 | `raport_kios`: kios × jenis × 2 query | `core/views.py:290-306` |
| P5 | Tidak ada pagination di list transaksi → halaman makin berat seiring data | semua list |

---

## 6. Audit Kelemahan Frontend & Integrasi

- **Struktur**: konsisten — semua halaman extend `base.html`, Bootstrap utility, JS inline per template. Tidak ada state management (tidak perlu untuk SSR). `distribution_form.html` (947 baris) mencampur CSS, HTML dan JS besar dalam satu file — kandidat dipecah.
- **Integrasi backend**: form POST klasik; data SO untuk JS dikirim sebagai JSON di template (`so_data_json`) — snapshot saat halaman dimuat, bisa basi bila pengguna lain bertransaksi (validasi server tetap jalan).
- **Penanganan error**: form gudang & keuangan menampilkan error dengan baik; form master (kios, armada, profil) tidak (U1). Exception teknis bocor ke pesan user (U6).
- **Operasional harian yang kaku**: tidak ada pencarian/pagination (U3); tidak ada pembatalan transaksi (U4); filter kabupaten superuser harus dipilih ulang tiap halaman (U8); tidak ada shortcut dashboard (ROADMAP F2-02); tidak ada cetak massal SJ.
- **Aset**: Bootstrap dari CDN dengan fallback lokal (baik); font Google eksternal; favicon hilang (U13).

---

## 7. Gap Analysis

### 7.1 Dokumentasi vs Kode
| Dokumen menyatakan | Realita kode |
|---|---|
| README: omzet "prefer Invoice, fallback distribusi × harga master" | Omzet dari `DistributionItem.price_sell_snapshot` berdasar `distribution.date` |
| workflow.md: "HPP dari penebusan ke pabrik" | HPP = `price_buy_snapshot` (harga master saat SJ) |
| workflow.md: user memilih status pembayaran APPROVED/PENDING/VOID | Form tanpa field status; selalu APPROVED; VOID via tombol |
| PROJECT_DOCUMENTATION §13.3: "Hanya staff akses Setup pages" | Setup hanya superuser |
| PROJECT_DOCUMENTATION §1.3: role Admin Kabupaten, Staff, Owner | Group Admin/Staff tidak dicek; Owner tidak ada |
| README: "akses master & laporan keuangan dibatasi is_staff" | Semua user dari Setup otomatis `is_staff=True` |
| ROADMAP: "Proteksi race condition" ✅ | Hanya kuota; stok SO tidak (R1) |
| ROADMAP F3-12: jatuh tempo hard-code 7 hari | Kode: 3 hari (`keuangan/signals.py:45`) |
| ROADMAP: 11 unit test aktif | Benar (9 di `gudang/tests.py`, 2 di `keuangan/tests.py`); `core/tests.py` kosong |
| review.md: "StockCard remains global pending design decision" | Masih global, keputusan belum diambil |
| UI UX DESIGN DRAFT.pdf | Desain **website company profile** (CV. Sembada Tani: home, katalog, blog, kontak) — tidak ada di repo ini |
| KEUANGAN_APP_ANALYSIS.md | File kosong (0 byte) |

### 7.2 Requirement (prompt handover) vs Kode
| Requirement | Status |
|---|---|
| Master produk, wilayah, kios, armada, harga per kabupaten | ✅ Ada |
| Satuan sak/kg/ton + konversi | ❌ Hanya ton |
| Kategori subsidi/non-subsidi | ❌ |
| Supplier/pabrik master | ❌ |
| Multi-gudang | ❌ (satu kolam fisik global) |
| PO + penerimaan barang (GRN) | ⚠️ Penebusan + Transfer saja, tanpa GRN/selisih |
| Batch/lot, FEFO | ❌ |
| Costing FIFO/Average | ❌ (harga master snapshot) |
| Mutasi antar gudang | ❌ |
| Stock opname | ⚠️ Ada, tanpa kategori rusak/susut & tanpa approval |
| Low stock alert | ❌ |
| SO pelanggan / DO / Surat Jalan | ⚠️ SJ langsung (tanpa SO pelanggan/DO terpisah); Catatan Order sebagai pengganti SO pelanggan |
| Pricing tier / diskon | ❌ |
| Invoice + status bayar + piutang | ✅ Ada (tanpa aging, credit limit, termin per kios) |
| Laporan operasional | ⚠️ L/R, raport kios, kartu stok; belum ada laporan distribusi per periode, aging |
| RBAC multi-role | ⚠️ Hanya superuser vs user |
| Audit trail | ❌ |

### 7.3 Fitur belum selesai (dari ROADMAP, terverifikasi)
Hapus/batal SO, SJ, Transfer (F1-02/04/06) · pagination & pencarian (F1-08..11) · pemisahan role (F1-16/17) · alert dashboard (F2-06..10) · aging report & credit limit (F2-11..16) · PDF server-side SJ/Invoice (F3-01/02) · retur (F3-09) · termin per kios (F3-12) · riwayat harga (F3-19) · audit trail (F4-08) · nomor SJ sekuensial (F4-14) · default tahun alokasi (F4-15).

### 7.4 Technical Debt
- Business logic di signals tanpa service layer → sulit dilacak, efek samping tersembunyi, dan ganda (legacy + per-item).
- Ledger running balance ditulis ulang penuh setiap transaksi.
- Relasi StockCard ↔ dokumen via parsing string.
- Header `Distribution` denormalisasi.
- Test hanya untuk ledger/kuota/invoice; tidak ada test RBAC/scope, laporan, pembayaran negatif, race.
- Test & app hanya jalan di PostgreSQL (tidak ada settings test terpisah).
- `requirements.txt` ber-encoding UTF-16; `LOGIN_URL` didefinisikan dua kali; dependensi tak terpakai (mis. `pyHanko`).
- Skrip simulasi/seed di root repo & ikut image produksi; file sampah `commit_diff.txt` (untracked).

---

## 8. Prioritas Perbaikan

| Prioritas | ID | Item | Usaha |
|---|---|---|---|
| **Critical** | S1–S3 | Tutup kebocoran scope: user non-superuser tanpa kabupaten harus ditolak (bukan unscoped); tambah cek scope di endpoint S2 | S |
| **Critical** | R1–R2 | Kunci baris `SalesOrder` (`select_for_update`) sebelum menghitung saldo di create/edit SJ & transfer, di dalam transaksi yang sama | M |
| **Critical** | V1 | Validator min > 0 di model/form untuk amount, tonase, nominal, kuota | S |
| **High** | S4 | Matriks role nyata (Owner/Admin/Gudang/Finance) + decorator; hentikan `is_staff=True` otomatis | M |
| **High** | R4 | Invoice dibuat di transaksi yang sama atau gagal-keras + rekonsiliasi SJ tanpa invoice | S |
| **High** | K1–K2 | Satu definisi stok fisik; putuskan dimensi gudang/kabupaten untuk stok | L |
| **High** | V4–V5 | Sinkron `quota_remaining` saat edit alokasi; larang hapus alokasi terpakai; hilangkan side effect GET di master harga | S |
| **High** | K7 | Nomor SJ/Invoice sekuensial per hari/tahun dengan constraint | S |
| **High** | U4 | Batal/void SJ (restore stok, kuota, void invoice) dengan approval | M |
| **Medium** | P1–P5 | Optimasi ledger & N+1, pagination list | M |
| **Medium** | V2, V3, U1, U5, U6 | Validasi parameter, tampilkan error form, pesan error yang benar | S |
| **Medium** | K3–K6, K8 | Konsistensi tanggal ledger/omzet, pembulatan, default tahun | S–M |
| **Medium** | — | Test untuk scope, RBAC, nilai negatif, laporan | M |
| **Low** | U2, U11–U13, 7.4 | Label role, bersihkan kode/endpoint mati, branding, favicon, encoding requirements, keluarkan skrip dev dari image | S |

---

## 9. Pertanyaan Klarifikasi (perlu keputusan bisnis)
1. **Gudang**: berapa gudang fisik yang ada, dan apakah stok fisik harus dipisah per kabupaten/gudang?
2. **Subsidi**: apakah perlu membedakan pupuk subsidi vs non-subsidi (aturan HET, kuota RDKK, pelaporan ke dinas)?
3. **Satuan**: apakah transaksi lapangan dalam sak (50 kg)/kg dan perlu konversi otomatis ke ton?
4. **Role**: siapa saja pengguna nyata (Owner, Admin Kabupaten, Admin Gudang, Finance/Kasir, Supir) dan apa yang boleh/tidak boleh tiap role?
5. **Pembayaran**: apakah pembayaran perlu tahap verifikasi (PENDING → APPROVED oleh Finance/Owner)?
6. **Costing**: HPP cukup harga tebus master saat SJ, atau perlu harga tebus aktual per SO (FIFO per SO)?
7. **Jatuh tempo**: 3 hari, 7 hari, atau per kios?
8. **Transaksi salah**: bagaimana prosedur pembatalan SJ/SO yang sudah tercetak (void dengan nomor tetap, atau hapus)?
9. **Desain UI/UX draft**: apakah website company profile CV. Sembada Tani termasuk lingkup proyek ini?
10. **Produksi**: apakah ada data produksi aktif? Perlu dicek konsistensi `django_migrations` dan apakah ada user non-superuser tanpa kabupaten.

---

## 10. Verifikasi Audit Ini
- Semua temuan di atas berasal dari pembacaan kode langsung (referensi `file:baris`).
- `python manage.py check` (via `.venv`): **"System check identified no issues (0 silenced)."**
- Test suite **tidak** dijalankan (butuh PostgreSQL untuk test DB); race condition R1 dianalisis dari kode, belum direproduksi.
