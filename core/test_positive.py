"""Slice C: server-side > 0 validation (model validators + DB CHECK constraints)."""
from datetime import date
from decimal import Decimal
from importlib import import_module

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TestCase
from django.urls import reverse

from core.models import FertilizerPrice, JenisPupuk, Kabupaten, KiosAllocation
from gudang.models import (
    Distribution, DistributionItem, OrderNote, OrderNoteItem,
    SalesOrderAllocation, WarehouseTransfer,
)
from gudang.tests import _BaseTestMixin
from keuangan.forms import PaymentForm
from keuangan.models import BiayaOperasional, Invoice, Payment

MSG = 'Nilai harus lebih dari 0.'
# (app_label.Model, field)
TARGETS = [
    ('core.KiosAllocation', 'quota_original'),
    ('core.FertilizerPrice', 'price_buy'),
    ('core.FertilizerPrice', 'price_sell'),
    ('gudang.SalesOrderAllocation', 'tonnage'),
    ('gudang.WarehouseTransfer', 'tonnage'),
    ('gudang.Distribution', 'tonnage'),
    ('gudang.DistributionItem', 'tonnage'),
    ('gudang.OrderNoteItem', 'tonnage'),
    ('keuangan.Payment', 'amount'),
    ('keuangan.BiayaOperasional', 'nominal'),
]


class PositiveValuesTests(_BaseTestMixin, TestCase):
    def setUp(self):
        self._setup_master_data()

    def _invoice(self, tonnage=1):
        dist = Distribution.objects.create(
            date=date(2026, 1, 1), pkp_date=date(2026, 1, 1), kios=self.kios,
            armada=self.armada, source_type='PHYSICAL', jenis_pupuk=self.npk, tonnage=tonnage)
        return Invoice.objects.create(
            distribution=dist, inv_number='INV/POS/0', issue_date=date(2026, 1, 1),
            due_date=date(2026, 1, 4), total_amount=1000, total_paid=0, status='UNPAID')

    def test_model_validators_reject_zero_and_negative(self):
        for label, field in TARGETS:
            model = apps.get_model(label)
            for bad in (Decimal('0'), Decimal('-1')):
                with self.subTest(model=label, field=field, value=bad):
                    with self.assertRaises(ValidationError) as cm:
                        model(**{field: bad}).clean_fields()
                    self.assertIn(MSG, cm.exception.message_dict[field])

        form = PaymentForm(
            data={'date': '2026-01-02', 'amount': '-1', 'method': 'Tunai'}, invoice=self._invoice())
        self.assertFalse(form.is_valid())
        self.assertIn(MSG, form.errors['amount'])

    def _persisted_objects(self):
        so = self._create_so_with_allocation(self.npk, Decimal('100'))
        self._create_kios_allocation(self.npk, Decimal('50'))
        dist = Distribution(
            date=date(2026, 1, 15), pkp_date=date(2026, 1, 15), kios=self.kios, armada=self.armada,
            source_type='VIRTUAL', jenis_pupuk=self.npk, tonnage=Decimal('5'), source_so=so)
        dist.save()
        item = DistributionItem.objects.create(
            distribution=dist, jenis_pupuk=self.npk, source_type='VIRTUAL', source_so=so,
            tonnage=Decimal('5'))
        inv = Invoice.objects.create(
            distribution=dist, inv_number='INV/POS/1', issue_date=date(2026, 1, 15),
            due_date=date(2026, 1, 18), total_amount=1000, total_paid=0, status='UNPAID')
        order = OrderNote.objects.create(date=date(2026, 1, 10), kecamatan=self.kec, kios=self.kios)
        return {
            'core.KiosAllocation': KiosAllocation.objects.first(),
            'core.FertilizerPrice': FertilizerPrice.objects.first(),
            'gudang.SalesOrderAllocation': SalesOrderAllocation.objects.first(),
            'gudang.WarehouseTransfer': WarehouseTransfer.objects.create(
                source_so=so, date=date(2026, 1, 12), tonnage=Decimal('10')),
            'gudang.Distribution': dist,
            'gudang.DistributionItem': item,
            'gudang.OrderNoteItem': OrderNoteItem.objects.create(
                order=order, jenis_pupuk=self.npk, tonnage=Decimal('3')),
            'keuangan.Payment': Payment.objects.create(
                invoice=inv, date=date(2026, 1, 16), amount=Decimal('10')),
            'keuangan.BiayaOperasional': BiayaOperasional.objects.create(
                tanggal=date(2026, 1, 16), kategori_utama='KANTOR', deskripsi='x', nominal=Decimal('10')),
        }

    def test_db_constraints_reject_nonpositive(self):
        objs = self._persisted_objects()
        for label, field in TARGETS:
            obj = objs[label]
            with self.subTest(model=label, field=field):
                with self.assertRaises(IntegrityError), transaction.atomic():
                    type(obj).objects.filter(pk=obj.pk).update(**{field: 0})

    def test_migration_deletes_nonpositive_prices(self):
        mig = import_module('core.migrations.0011_positive_values')
        with connection.cursor() as cur:
            cur.execute('SET CONSTRAINTS ALL IMMEDIATE')
        with connection.schema_editor() as editor:
            for c in FertilizerPrice._meta.constraints:
                editor.remove_constraint(FertilizerPrice, c)
        FertilizerPrice.objects.all().delete()
        bad = JenisPupuk.objects.create(name='Bad', code='BAD')
        good = JenisPupuk.objects.create(name='Good', code='GOOD')
        FertilizerPrice.objects.create(jenis_pupuk=bad, kabupaten=self.kab, price_buy=0, price_sell=5)
        FertilizerPrice.objects.create(jenis_pupuk=good, kabupaten=self.kab, price_buy=5, price_sell=5)
        mig.delete_nonpositive_prices(apps, None)
        self.assertEqual(
            list(FertilizerPrice.objects.values_list('jenis_pupuk__code', flat=True)), ['GOOD'])

    def _login_superuser(self):
        self.client.force_login(get_user_model().objects.create_superuser('root', 'r@x.id', 'pw'))

    def test_master_data_pupuk_get_creates_no_price_rows(self):
        JenisPupuk.objects.create(name='Phonska', code='PHN')
        self._login_superuser()
        before = FertilizerPrice.objects.count()
        resp = self.client.get(reverse('master_data_pupuk'), {'kabupaten': self.kab.pk})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'Phonska')
        self.assertEqual(FertilizerPrice.objects.count(), before)

    def _price_post(self, extra_kab):
        """POST data: existing price rows unchanged + one extra form for the unpriced jenis."""
        rows = list(FertilizerPrice.objects.filter(kabupaten=self.kab).order_by('jenis_pupuk__name'))
        data = {
            'action': 'update_prices', 'kabupaten': self.kab.pk,
            'prices-TOTAL_FORMS': len(rows) + 1, 'prices-INITIAL_FORMS': len(rows),
            'prices-MIN_NUM_FORMS': 0, 'prices-MAX_NUM_FORMS': 1000,
        }
        for i, r in enumerate(rows):
            data.update({f'prices-{i}-id': r.pk, f'prices-{i}-kabupaten': self.kab.pk,
                         f'prices-{i}-price_buy': r.price_buy, f'prices-{i}-price_sell': r.price_sell})
        n = len(rows)
        data.update({f'prices-{n}-kabupaten': extra_kab.pk,
                     f'prices-{n}-price_buy': '7000', f'prices-{n}-price_sell': '8000'})
        return data

    def test_master_data_pupuk_saves_missing_price(self):
        phn = JenisPupuk.objects.create(name='Phonska', code='PHN')
        self._login_superuser()
        resp = self.client.post(reverse('master_data_pupuk'), self._price_post(self.kab))
        self.assertEqual(resp.status_code, 302)
        row = FertilizerPrice.objects.get(jenis_pupuk=phn, kabupaten=self.kab)
        self.assertEqual((row.price_buy, row.price_sell), (Decimal('7000'), Decimal('8000')))

    def test_update_prices_ignores_tampered_kabupaten(self):
        phn = JenisPupuk.objects.create(name='Phonska', code='PHN')
        other = Kabupaten.objects.create(name='Lain', code='LN')
        self._login_superuser()
        self.client.post(reverse('master_data_pupuk'), self._price_post(other))
        self.assertFalse(FertilizerPrice.objects.filter(kabupaten=other).exists())
        self.assertFalse(FertilizerPrice.objects.filter(jenis_pupuk=phn).exists())

    def test_update_prices_stale_form_not_saved(self):
        phn = JenisPupuk.objects.create(name='Phonska', code='PHN')
        self._login_superuser()
        data = self._price_post(self.kab)
        data['prices-INITIAL_FORMS'] = int(data['prices-INITIAL_FORMS']) - 1  # page loaded before a price existed
        resp = self.client.post(reverse('master_data_pupuk'), data)
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(FertilizerPrice.objects.filter(jenis_pupuk=phn).exists())
