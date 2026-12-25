# -*- coding: utf-8 -*-
"""付款閘門回歸測試：待付款的自助訂單沒付足時，不可以解除閘門、送廚房或印廚房單。"""
from unittest.mock import patch

from odoo import Command, fields
from odoo.tests.common import tagged

from .test_security_fixes import SelfOrderSecurityCommon


@tagged('post_install', '-at_install')
class TestPaymentGateKitchen(SelfOrderSecurityCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # KDS 開啟、掛一台廚房印表機：付足時「送廚房、伺服器端印單、通知前端補印」
        # 三條路都會走到，才分得出有沒有被擋下。
        cls.printer = cls.env['pos.printer'].create({
            'name': 'Gate kitchen printer',
            'printer_type': 'network_escpos',
            'escpos_printer_ip': '192.0.2.50',
            'escpos_proxy_url': 'https://example.invalid',
        })
        cls.pos_config.write({
            'kds_enabled': True,
            'printer_ids': [Command.link(cls.printer.id)],
        })

    # ── helpers ──────────────────────────────────────────────

    def _pending_order(self, status='pending_online', **vals):
        """一張總額 10、還沒有任何付款紀錄的待付款自助訂單。"""
        return self._create_draft_order(
            self.table_1, self_order_payment_status=status, **vals,
        )

    def _pay(self, order, amount):
        """由伺服器端保存一筆付款紀錄（等同櫃檯收款或線上付款入帳）。"""
        order.add_payment({
            'pos_order_id': order.id,
            'amount': amount,
            'payment_method_id': self.bank_payment_method.id,
            'payment_date': fields.Datetime.now(),
        })

    def _run(self, func):
        """執行 func，回傳（伺服器端印單的次數, 送給 POS 前端的通知名稱）。"""
        config_model = type(self.env['pos.config'])
        with patch.object(
            type(self.env['pos.order']), '_print_kitchen_ticket_server',
            autospec=True, return_value=[],
        ) as printed, patch.object(config_model, '_notify', autospec=True) as notify:
            func()
        return printed.call_count, [call.args[1] for call in notify.call_args_list]

    def _assert_still_gated(self, order, status, prints, notifications):
        # ORDER_STATE_CHANGED 不在這裡檢查：core 的 pos_self_order 每次
        # sync_from_ui 都會送，只有直接呼叫 _process_saved_order 時才有鑑別力。
        self.assertEqual(order.self_order_payment_status, status)
        self.assertEqual(order.state, 'draft')
        self.assertFalse(order.kds_sent_to_kitchen)
        self.assertEqual(prints, 0)
        self.assertNotIn('AUTO_FIRE_PRINT', notifications)

    def _assert_released(self, order, prints, notifications):
        self.assertEqual(order.self_order_payment_status, 'paid')
        self.assertEqual(order.state, 'paid')
        self.assertTrue(order.kds_sent_to_kitchen)
        self.assertEqual(prints, 1)
        self.assertIn('AUTO_FIRE_PRINT', notifications)

    def _pos_sync_payload(self, order, state, payments=()):
        """POS 前端同步一張既有訂單時送給 sync_from_ui 的資料（只留用得到的欄位）。"""
        return {
            'id': order.id,
            'uuid': order.uuid,
            'access_token': order.access_token,
            'name': order.pos_reference or order.name,
            'session_id': order.session_id.id,
            'state': state,
            'amount_total': order.amount_total,
            'amount_tax': order.amount_tax,
            'amount_paid': sum(payments),
            'amount_return': 0,
            'lines': [],
            'payment_ids': [[Command.CREATE, 0, {
                'amount': amount,
                'payment_method_id': self.bank_payment_method.id,
                'payment_date': '2026-12-25 00:00:00',
                'pos_order_id': order.id,
            }] for amount in payments],
        }

    # ── _process_saved_order：沒付足 ─────────────────────────

    def test_draft_sync_does_not_release_pending_order(self):
        for status in ('pending_online', 'pending_counter'):
            with self.subTest(status=status):
                order = self._pending_order(status)
                prints, notes = self._run(lambda: order._process_saved_order(True))
                self._assert_still_gated(order, status, prints, notes)
                self.assertNotIn('ORDER_STATE_CHANGED', notes)

    def test_paid_state_without_payment_does_not_release(self):
        for status in ('pending_online', 'pending_counter'):
            with self.subTest(status=status):
                order = self._pending_order(status)
                prints, notes = self._run(lambda: order._process_saved_order(False))
                self._assert_still_gated(order, status, prints, notes)
                self.assertNotIn('ORDER_STATE_CHANGED', notes)

    def test_partial_payment_does_not_release(self):
        order = self._pending_order()
        self._pay(order, 4)
        self.assertAlmostEqual(order.amount_paid, 4)
        prints, notes = self._run(lambda: order._process_saved_order(False))
        self._assert_still_gated(order, 'pending_online', prints, notes)
        self.assertNotIn('ORDER_STATE_CHANGED', notes)

    def test_draft_sync_of_covered_order_waits_for_completion(self):
        # 付款紀錄已經付足，但這次同步還是草稿：等 draft=False 的那一次才解除。
        order = self._pending_order('pending_counter')
        self._pay(order, 10)
        prints, notes = self._run(lambda: order._process_saved_order(True))
        self._assert_still_gated(order, 'pending_counter', prints, notes)
        self.assertNotIn('ORDER_STATE_CHANGED', notes)
        prints, notes = self._run(lambda: order._process_saved_order(False))
        self._assert_released(order, prints, notes)

    def test_pos_sync_marked_paid_without_payment_lines(self):
        order = self._pending_order('pending_counter')
        payload = self._pos_sync_payload(order, 'paid')
        prints, notes = self._run(lambda: self.env['pos.order'].sync_from_ui([payload]))
        self.env.invalidate_all()
        self.assertFalse(order.payment_ids)
        self._assert_still_gated(order, 'pending_counter', prints, notes)

    def _resend_pending_order(self, declared_total):
        """顧客對自己還沒付款的訂單加點再送出，回傳（訂單, 印單次數, 通知）。"""
        payload = self._order([self._line(self.product, 1)], amount_total=10)
        result = self._process(payload, self.table_1.identifier)
        order = self.env['pos.order'].browse(result['pos.order'][0]['id'])
        self.assertEqual(order.self_order_payment_status, 'pending_online')

        resend = dict(
            payload, id=order.id, amount_total=declared_total,
            lines=[self._line(self.product, 1)],
        )
        prints, notes = self._run(lambda: self._process(resend, self.table_1.identifier))
        self.env.invalidate_all()
        self.assertEqual(len(order.lines), 2)
        self.assertAlmostEqual(order.amount_total, 20.0)
        self.assertFalse(order.payment_ids)
        return order, prints, notes

    def test_self_order_resend_does_not_release_pending_order(self):
        order, prints, notes = self._resend_pending_order(declared_total=20)
        self._assert_still_gated(order, 'pending_online', prints, notes)

    def test_self_order_resend_declared_total_is_not_trusted(self):
        # payload 的 amount_total 是 client 填的，伺服器同步後才重算；
        # 填 0 也不可以讓「已付 0 == 應付 0」被當成付足。
        order, prints, notes = self._resend_pending_order(declared_total=0)
        self._assert_still_gated(order, 'pending_online', prints, notes)

    def test_second_self_order_on_same_table_does_not_release(self):
        # 桌邊點餐：同一桌已有未付款的草稿訂單時，新送出的訂單會併進去。
        first = self._process(
            self._order([self._line(self.product, 1)], amount_total=10),
            self.table_1.identifier,
        )
        order = self.env['pos.order'].browse(first['pos.order'][0]['id'])
        second = self._order([self._line(self.product, 2)], amount_total=20)
        prints, notes = self._run(lambda: self._process(second, self.table_1.identifier))
        self.env.invalidate_all()
        self.assertEqual(len(self._session_orders()), 1)
        self.assertAlmostEqual(order.amount_total, 30.0)
        self._assert_still_gated(order, 'pending_online', prints, notes)

    # ── _process_saved_order：付足，照原流程 ──────────────────

    def test_full_payment_releases_and_fires_kitchen(self):
        for status in ('pending_online', 'pending_counter'):
            with self.subTest(status=status):
                order = self._pending_order(status)
                self._pay(order, 10)
                prints, notes = self._run(lambda: order._process_saved_order(False))
                self._assert_released(order, prints, notes)
                self.assertIn('ORDER_STATE_CHANGED', notes)

    def test_pos_sync_with_full_payment_releases(self):
        order = self._pending_order('pending_counter')
        payload = self._pos_sync_payload(order, 'paid', payments=(10,))
        prints, notes = self._run(lambda: self.env['pos.order'].sync_from_ui([payload]))
        self.env.invalidate_all()
        self.assertAlmostEqual(order.amount_paid, 10)
        self._assert_released(order, prints, notes)

    def test_partial_then_full_payment_releases_once_covered(self):
        order = self._pending_order()
        self._pay(order, 4)
        prints, notes = self._run(lambda: order._process_saved_order(False))
        self._assert_still_gated(order, 'pending_online', prints, notes)
        self._pay(order, 6)
        prints, notes = self._run(lambda: order._process_saved_order(False))
        self._assert_released(order, prints, notes)

    def test_order_without_gate_is_unaffected(self):
        order = self._create_draft_order(self.table_1)
        self.assertEqual(order.self_order_payment_status, 'none')
        self._pay(order, 10)
        prints, notes = self._run(lambda: order._process_saved_order(False))
        self.assertEqual(order.state, 'paid')
        self.assertEqual(order.self_order_payment_status, 'none')
        self.assertEqual(prints, 0)

    # ── write ────────────────────────────────────────────────

    def test_write_paid_state_without_payment_keeps_gate(self):
        for state in ('paid', 'done', 'invoiced'):
            with self.subTest(state=state):
                order = self._pending_order('pending_counter')
                prints, notes = self._run(lambda: order.write({'state': state}))
                self._assert_still_gated(order, 'pending_counter', prints, notes)

    def test_write_paid_state_with_full_payment_completes_gate(self):
        order = self._pending_order('pending_counter')
        self._pay(order, 10)
        order.write({'state': 'paid'})
        self.assertEqual(order.state, 'paid')
        self.assertEqual(order.self_order_payment_status, 'paid')

    def test_write_mixed_batch_only_holds_back_unpaid_gated_order(self):
        unpaid = self._pending_order('pending_counter')
        paid = self._pending_order('pending_counter')
        self._pay(paid, 10)
        plain = self._create_draft_order(self.table_2)
        (unpaid | paid | plain).write({'state': 'paid', 'general_note': 'batch'})
        self.assertEqual(unpaid.state, 'draft')
        self.assertEqual(unpaid.self_order_payment_status, 'pending_counter')
        self.assertEqual(paid.state, 'paid')
        self.assertEqual(paid.self_order_payment_status, 'paid')
        self.assertEqual(plain.state, 'paid')
        self.assertEqual(plain.self_order_payment_status, 'none')
        self.assertEqual((unpaid | paid | plain).mapped('general_note'), ['batch'] * 3)
