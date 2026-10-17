from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.test import RequestFactory, TestCase
from django.urls import reverse

from core.models import Armada, JenisPupuk, Kabupaten, Kecamatan, Kios
from core.utils import NO_KABUPATEN_MESSAGE, get_scope_kabupaten, scope_by_kabupaten
from gudang.models import Distribution, OrderNote, SalesOrder, SalesOrderAllocation
from keuangan.models import BiayaOperasional, Invoice, Payment


class ScopeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.kab_a = Kabupaten.objects.create(name='A', code='KA')
        cls.kab_b = Kabupaten.objects.create(name='B', code='KB')
        cls.kec_a = Kecamatan.objects.create(name='KecA', code='CA', kabupaten=cls.kab_a)
        cls.kec_b = Kecamatan.objects.create(name='KecB', code='CB', kabupaten=cls.kab_b)
        cls.kios_a = Kios.objects.create(name='KiosA', pic_name='x', kecamatan=cls.kec_a, address='a', phone='1')
        cls.kios_b = Kios.objects.create(name='KiosB', pic_name='x', kecamatan=cls.kec_b, address='b', phone='2')
        cls.jenis = JenisPupuk.objects.create(name='NPK', code='NPK')
        cls.armada = Armada.objects.create(plate_number='H-1', vehicle_type='E', driver_name='d')

        cls.user_a = cls._user(User, 'user_a', cls.kab_a)
        cls.no_kab = cls._user(User, 'nokab', None)
        cls.owner = User.objects.create_superuser('owner', 'o@example.com', 'pw')

        cls.so_b = SalesOrder.objects.create(so_number='SO-B', date=date(2026, 4, 1), jenis_pupuk=cls.jenis)
        SalesOrderAllocation.objects.create(sales_order=cls.so_b, kecamatan=cls.kec_b, tonnage=Decimal('10'))

        dist = Distribution.objects.create(
            date=date(2026, 4, 1), pkp_date=date(2026, 4, 1), kios=cls.kios_b, armada=cls.armada,
            source_type='PHYSICAL', jenis_pupuk=cls.jenis, tonnage=1,
        )
        cls.invoice_b = Invoice.objects.create(
            distribution=dist, inv_number='INV/B/1', issue_date=date(2026, 4, 1),
            due_date=date(2026, 4, 30), total_amount=1000000, total_paid=0, status='UNPAID',
        )

    @staticmethod
    def _user(User, name, kab):
        user = User.objects.create_user(name, password='pw', is_staff=True)
        user.profile.kabupaten = kab
        user.profile.save()
        return user

    def test_no_kab_user_denied_except_accounts(self):
        self.client.force_login(self.no_kab)
        for url in ('/', reverse('so_list'), reverse('invoice_list'), reverse('kios_list'), '/admin/'):
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 403, url)
            self.assertContains(resp, NO_KABUPATEN_MESSAGE, status_code=403)
        self.assertEqual(self.client.get(reverse('password_change')).status_code, 200)

    def test_kab_user_denied_django_admin(self):
        self.client.force_login(self.user_a)
        self.assertEqual(self.client.get('/admin/').status_code, 403)

    def test_scope_helpers_fail_closed(self):
        self.assertFalse(scope_by_kabupaten(Kios.objects.all(), self.no_kab, 'kecamatan__kabupaten').exists())
        request = RequestFactory().get('/')
        request.user = self.no_kab
        with self.assertRaises(PermissionDenied):
            get_scope_kabupaten(request)

    def test_kab_user_blocked_from_other_kab_objects(self):
        self.client.force_login(self.user_a)
        self.assertEqual(self.client.get(reverse('so_tracker', args=[self.so_b.pk])).status_code, 403)
        for name in ('print_invoice', 'payment_create'):
            resp = self.client.get(reverse(name, args=[self.invoice_b.pk]))
            self.assertRedirects(resp, reverse('invoice_list'), fetch_redirect_response=False)

    def test_payment_void_and_print_blocked_out_of_scope(self):
        kec_null = Kecamatan.objects.create(name='KecN', code='CN', kabupaten=None)
        kios_null = Kios.objects.create(name='KiosN', pic_name='x', kecamatan=kec_null, address='n', phone='3')
        dist = Distribution.objects.create(
            date=date(2026, 4, 1), pkp_date=date(2026, 4, 1), kios=kios_null, armada=self.armada,
            source_type='PHYSICAL', jenis_pupuk=self.jenis, tonnage=1,
        )
        invoice_null = Invoice.objects.create(
            distribution=dist, inv_number='INV/N/1', issue_date=date(2026, 4, 1),
            due_date=date(2026, 4, 30), total_amount=1000000, total_paid=0, status='UNPAID',
        )
        self.client.force_login(self.user_a)
        for invoice in (self.invoice_b, invoice_null):
            payment = Payment.objects.create(invoice=invoice, amount=1000, status='APPROVED')
            resp = self.client.post(reverse('payment_void', args=[payment.pk]))
            self.assertRedirects(resp, reverse('invoice_list'), fetch_redirect_response=False)
            payment.refresh_from_db()
            self.assertEqual(payment.status, 'APPROVED')
        resp = self.client.get(reverse('print_invoice', args=[invoice_null.pk]))
        self.assertRedirects(resp, reverse('invoice_list'), fetch_redirect_response=False)

    def test_stock_pages_owner_only(self):
        self.client.force_login(self.user_a)
        for name in ('stock_card_list', 'stock_card_export_physical', 'stock_opname'):
            self.assertRedirects(self.client.get(reverse(name)), reverse('dashboard'), fetch_redirect_response=False)
        resp = self.client.get(reverse('dashboard'))
        self.assertNotContains(resp, 'STOK VIRTUAL')
        self.assertNotContains(resp, reverse('stock_card_list'))
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(reverse('stock_card_list')).status_code, 200)

    def test_order_note_create_rejects_other_kab_kios(self):
        self.client.force_login(self.user_a)
        resp = self.client.post(reverse('order_note_create'), {
            'date': '2026-04-01', 'kecamatan': self.kec_b.pk, 'kios': self.kios_b.pk, 'notes': '',
            'items-TOTAL_FORMS': 1, 'items-INITIAL_FORMS': 0,
            'items-0-jenis_pupuk': self.jenis.pk, 'items-0-tonnage': '5',
        })
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(OrderNote.objects.exists())
        self.assertTrue(resp.context['form'].errors)

    def test_armada_history_scoped(self):
        for kab, nominal in ((self.kab_a, 111), (self.kab_b, 222)):
            BiayaOperasional.objects.create(
                kategori_utama='ARMADA', status='SELESAI', armada=self.armada,
                kabupaten=kab, deskripsi='x', nominal=nominal,
            )
        self.client.force_login(self.user_a)
        data = self.client.get(reverse('api_armada_history'), {'armada_id': self.armada.pk}).json()
        self.assertEqual([h['nominal'] for h in data['history']], [111.0])
