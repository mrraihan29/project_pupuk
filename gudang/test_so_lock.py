"""SO stock rule (check_so_balance) and lock-before-validate ordering. Concurrency itself is not covered (one DB session)."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Sum
from django.test import TestCase
from django.urls import reverse

from core.models import Kecamatan, Kios, KiosAllocation
from gudang import signals, views
from gudang.models import Distribution, DistributionItem, SalesOrderAllocation, WarehouseTransfer
from gudang.tests import _BaseTestMixin


class TestSoLock(_BaseTestMixin, TestCase):
    def setUp(self):
        self._setup_master_data()
        self._create_kios_allocation(self.npk, Decimal('100'))
        self._create_kios_allocation(self.urea, Decimal('100'))

    def _transfer(self, so, ton):
        return WarehouseTransfer.objects.create(source_so=so, date=date(2026, 1, 10), tonnage=Decimal(ton))

    def _physical_item(self, so, ton):
        from gudang.models import Distribution
        with transaction.atomic():
            dist = Distribution.objects.create(
                date=date(2026, 1, 15), pkp_date=date(2026, 1, 15), kios=self.kios, armada=self.armada,
                source_type='PHYSICAL', jenis_pupuk=self.npk, tonnage=Decimal(ton), source_so=so,
            )
            return DistributionItem.objects.create(
                distribution=dist, jenis_pupuk=self.npk, source_type='PHYSICAL',
                source_so=so, tonnage=Decimal(ton),
            )

    def test_physical_item_checked_per_so(self):
        so_a = self._create_so_with_allocation(self.npk, Decimal('100'))
        so_b = self._create_so_with_allocation(self.npk, Decimal('100'))
        self._transfer(so_a, '10')
        self._transfer(so_b, '20')  # global physical = 30, SO_a physical = 10
        with self.assertRaises(ValueError):
            self._physical_item(so_a, '15')
        self._physical_item(so_a, '10')
        self.assertEqual(so_a.get_physical_balance(), Decimal('0'))

    def test_transfer_edit_cannot_overdraw(self):
        so = self._create_so_with_allocation(self.npk, Decimal('100'))
        trf = self._transfer(so, '20')
        self._physical_item(so, '15')
        for ton in ('10', '110'):  # physical -5 / virtual -10
            trf.tonnage = Decimal(ton)
            with self.assertRaises(ValueError), transaction.atomic():
                trf.save()
        trf.refresh_from_db()
        self.assertEqual(trf.tonnage, Decimal('20'))
        trf.tonnage = Decimal('25')
        trf.save()
        self.assertEqual(so.get_physical_balance(), Decimal('10'))

    def test_so_total_cannot_drop_below_used(self):
        so = self._create_so_with_allocation(self.npk, Decimal('100'))
        self._transfer(so, '60')
        alloc = SalesOrderAllocation.objects.get(sales_order=so)
        alloc.tonnage = Decimal('50')
        with self.assertRaisesMessage(ValueError, 'Total SO tidak boleh kurang dari yang sudah terpakai.'):
            with transaction.atomic():
                alloc.save()
        alloc.refresh_from_db()
        self.assertEqual(alloc.tonnage, Decimal('100'))
        alloc.tonnage = Decimal('70')
        alloc.save()
        self.assertEqual(so.get_virtual_balance(), Decimal('10'))

    def test_distribution_create_locks_before_validating(self):
        so1 = self._create_so_with_allocation(self.npk, Decimal('100'))
        so2 = self._create_so_with_allocation(self.urea, Decimal('100'))
        user = get_user_model().objects.create_superuser('boss', 'boss@example.com', 'pw')
        self.client.force_login(user)
        data = {
            'date': '2026-01-15', 'pkp_date': '2026-01-15', 'kios': self.kios.pk, 'armada': self.armada.pk,
            'items-TOTAL_FORMS': '2', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-jenis_pupuk': self.npk.pk, 'items-0-source_type': 'VIRTUAL', 'items-0-source_so': so1.pk, 'items-0-tonnage': '5',
            'items-1-jenis_pupuk': self.urea.pk, 'items-1-source_type': 'VIRTUAL', 'items-1-source_so': so2.pk, 'items-1-tonnage': '3',
        }
        manager = mock.Mock()
        with mock.patch.object(views, 'lock_sales_orders', side_effect=signals.lock_sales_orders) as lock, \
                mock.patch.object(views, 'validate_distribution_items', side_effect=views.validate_distribution_items) as validate:
            manager.attach_mock(lock, 'lock')
            manager.attach_mock(validate, 'validate')
            resp = self.client.post(reverse('distribution_create'), data)
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and list(resp.context['messages']))
        self.assertEqual([c[0] for c in manager.mock_calls[:2]], ['lock', 'validate'])
        self.assertEqual(set(manager.mock_calls[0][1][0]), {so1.pk, so2.pk})
        self.assertEqual(DistributionItem.objects.count(), 2)

    def test_so_edit_split_keeps_total(self):
        so = self._create_so_with_allocation(self.npk, Decimal('100'))
        self._transfer(so, '60')
        alloc = SalesOrderAllocation.objects.get(sales_order=so)
        kec2 = Kecamatan.objects.create(name='Kec2', code='K2', kabupaten=self.kab)
        self.client.force_login(get_user_model().objects.create_superuser('boss2', 'b2@example.com', 'pw'))
        resp = self.client.post(reverse('so_edit', args=[so.pk]), {
            'so_number': so.so_number, 'date': '2026-01-01', 'jenis_pupuk': self.npk.pk,
            'allocations-TOTAL_FORMS': '2', 'allocations-INITIAL_FORMS': '1',
            'allocations-MIN_NUM_FORMS': '0', 'allocations-MAX_NUM_FORMS': '1000',
            'allocations-0-id': alloc.pk, 'allocations-0-sales_order': so.pk,
            'allocations-0-kecamatan': alloc.kecamatan_id, 'allocations-0-tonnage': '50',
            'allocations-1-kecamatan': kec2.pk, 'allocations-1-tonnage': '50',
        })
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and list(resp.context['messages']))
        self.assertEqual(so.allocations.aggregate(t=Sum('tonnage'))['t'], Decimal('100'))
        self.assertEqual(so.get_virtual_balance(), Decimal('40'))

    def test_transfer_delete_blocked_and_raise_only_on_legacy_negative(self):
        so = self._create_so_with_allocation(self.npk, Decimal('100'))
        trf = self._transfer(so, '20')
        self._physical_item(so, '15')
        with self.assertRaises(ValueError), transaction.atomic():
            trf.delete()
        self.assertTrue(WarehouseTransfer.objects.filter(pk=trf.pk).exists())
        # legacy -5 per-SO physical balance, bypassing the item signal
        DistributionItem.objects.update(tonnage=Decimal('25'))
        self.assertEqual(so.get_physical_balance(), Decimal('-5'))
        trf.tonnage = Decimal('22')  # raise-only write on a negative SO passes
        trf.save()
        self._transfer(so, '1')
        self.assertEqual(so.get_physical_balance(), Decimal('-2'))


class TestSjEditQuota(_BaseTestMixin, TestCase):
    """SJ edit that changes kios/year must move the kios quota (snapshot taken before the form mutates dist)."""

    def setUp(self):
        self._setup_master_data()
        self.kios2 = Kios.objects.create(name='Toko Dua', pic_name='Pak Dua', kecamatan=self.kec, address='Jl 2', phone='0812')
        self.so = self._create_so_with_allocation(self.npk, Decimal('100'))
        self.a = {}
        for kios in (self.kios, self.kios2):
            for year in (2026, 2027):
                self.a[(kios.pk, year)] = KiosAllocation.objects.create(
                    kios=kios, year=year, jenis_pupuk=self.npk, quota_original=Decimal('100'), quota_remaining=Decimal('100'))
        with transaction.atomic():
            self.dist = Distribution.objects.create(
                date=date(2026, 1, 15), pkp_date=date(2026, 1, 15), kios=self.kios, armada=self.armada,
                source_type='VIRTUAL', jenis_pupuk=self.npk, tonnage=Decimal('5'), source_so=self.so,
            )
            self.item = DistributionItem.objects.create(
                distribution=self.dist, jenis_pupuk=self.npk, source_type='VIRTUAL', source_so=self.so, tonnage=Decimal('5'))
        self.client.force_login(get_user_model().objects.create_superuser('boss3', 'b3@example.com', 'pw'))

    def _edit(self, kios, day, ton='5'):
        resp = self.client.post(reverse('distribution_edit', args=[self.dist.pk]), {
            'date': day, 'pkp_date': day, 'kios': kios.pk, 'armada': self.armada.pk,
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '1', 'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-id': self.item.pk, 'items-0-distribution': self.dist.pk, 'items-0-jenis_pupuk': self.npk.pk,
            'items-0-source_type': 'VIRTUAL', 'items-0-source_so': self.so.pk, 'items-0-tonnage': ton,
        })
        return resp

    def _remaining(self, kios, year):
        self.a[(kios.pk, year)].refresh_from_db()
        return self.a[(kios.pk, year)].quota_remaining

    def test_kios_change(self):
        self.assertEqual(self._remaining(self.kios, 2026), Decimal('95'))
        resp = self._edit(self.kios2, '2026-01-15')
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and list(resp.context['messages']))
        self.assertEqual(self._remaining(self.kios, 2026), Decimal('100'))
        self.assertEqual(self._remaining(self.kios2, 2026), Decimal('95'))

    def test_same_kios_year_tonnage_change(self):
        resp = self._edit(self.kios, '2026-01-15', ton='8')
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and list(resp.context['messages']))
        self.assertEqual(self._remaining(self.kios, 2026), Decimal('92'))

    def test_year_change(self):
        resp = self._edit(self.kios, '2027-01-15')
        self.assertEqual(resp.status_code, 302, getattr(resp, 'context', None) and list(resp.context['messages']))
        self.assertEqual(self._remaining(self.kios, 2026), Decimal('100'))
        self.assertEqual(self._remaining(self.kios, 2027), Decimal('95'))

    def test_kios_change_rejected_when_new_quota_short(self):
        KiosAllocation.objects.filter(kios=self.kios2, year=2026).update(quota_remaining=Decimal('3'))
        resp = self._edit(self.kios2, '2026-01-15')
        self.assertEqual(resp.status_code, 200)
        self.assertIn('tidak cukup', ' '.join(str(m) for m in resp.context['messages']))
        self.assertEqual(self._remaining(self.kios, 2026), Decimal('95'))
        self.assertEqual(self._remaining(self.kios2, 2026), Decimal('3'))

    def test_create_rejected_when_kios_quota_short(self):
        KiosAllocation.objects.filter(kios=self.kios2, year=2026).update(quota_remaining=Decimal('3'))
        resp = self.client.post(reverse('distribution_create'), {
            'date': '2026-01-15', 'pkp_date': '2026-01-15', 'kios': self.kios2.pk, 'armada': self.armada.pk,
            'items-TOTAL_FORMS': '1', 'items-INITIAL_FORMS': '0', 'items-MIN_NUM_FORMS': '0', 'items-MAX_NUM_FORMS': '1000',
            'items-0-jenis_pupuk': self.npk.pk, 'items-0-source_type': 'VIRTUAL', 'items-0-source_so': self.so.pk, 'items-0-tonnage': '5',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertIn('tidak cukup', ' '.join(str(m) for m in resp.context['messages']))
        self.assertEqual(Distribution.objects.count(), 1)
        self.assertEqual(self._remaining(self.kios2, 2026), Decimal('3'))
