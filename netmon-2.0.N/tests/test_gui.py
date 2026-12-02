"""Тесты интерфейса (tkinter): таблицы, фильтры, вкладка «Брандмауэр», диалог запрета."""

import os
import socket
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tkinter as tk  # noqa: E402

import firewall  # noqa: E402
from demo import DemoSysInfo  # noqa: E402
from firewall import DemoFirewall, FirewallError, FirewallManager  # noqa: E402
from fwgui import BlockDialog  # noqa: E402
from gui import App  # noqa: E402
from monitor import Monitor  # noqa: E402


def _tk_available():
    if sys.platform != 'win32' and not os.environ.get('DISPLAY'):
        return False
    try:
        r = tk.Tk()
        r.withdraw()
        r.destroy()
        return True
    except tk.TclError:
        return False


def _v4(ip):
    return socket.inet_aton(ip)


def _port(n):
    return n.to_bytes(2, 'big')


@unittest.skipUnless(_tk_available(), 'графический дисплей (Tk) недоступен')
class GuiTest(unittest.TestCase):
    def setUp(self):
        firewall.log.disabled = True
        self.addCleanup(setattr, firewall.log, 'disabled', False)
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = tk.Tk()
        self.root.withdraw()
        self.sysinfo = DemoSysInfo()
        self.backend = DemoFirewall(delay=0)
        self.fw = FirewallManager(self.backend)
        self.monitor = Monitor(self.sysinfo, storage=None, source_factory=None, rdns=False)
        self.app = App(self.root, self.monitor, demo=True,
                       settings_path=os.path.join(self.dir.name, 'settings.json'),
                       firewall=self.fw)

    def tearDown(self):
        try:
            self.app.close()
        except tk.TclError:
            pass

    def test_search_respects_hide_localhost(self):
        m = self.monitor.model
        m.on_process_start(100, 10.0, r'C:\App\browser.exe')
        m.on_traffic(100, 'TCP', True, 500, _v4('127.0.0.1'), _port(9150),
                     _v4('127.0.0.1'), _port(50000), 10.1)
        m.on_traffic(100, 'TCP', True, 100, _v4('8.8.8.8'), _port(443),
                     _v4('192.168.1.5'), _port(50001), 10.2)
        m.process_pending()

        self.app.var_hide_lo.set(True)
        self.app.var_search.set('127.0.0.1')
        self.app.refresh(tick=False)
        self.assertEqual(self.app.tree.get_children(''), ())

        self.app.var_hide_lo.set(False)
        self.app.refresh(tick=False)
        self.assertEqual(len(self.app.tree.get_children('')), 1)

    def test_group_endpoints_cache_invalidates_when_uids_change(self):
        m = self.monitor.model
        # Три процесса одной программы:
        # p1 -> 1.1.1.1 (1 адрес), p2 -> 1.1.1.1 (1 адрес), p3 -> 2.2.2.2 (1 адрес)
        m.on_process_start(10, 10.0, r'C:\App\app.exe')
        m.on_traffic(10, 'TCP', True, 10, _v4('1.1.1.1'), _port(443), _v4('192.168.1.5'), _port(50001), 10.1)
        m.on_process_stop(10, 11.0)
        m.on_process_start(11, 20.0, r'C:\App\app.exe')
        m.on_traffic(11, 'TCP', True, 10, _v4('1.1.1.1'), _port(443), _v4('192.168.1.5'), _port(50002), 20.1)
        m.on_process_stop(11, 21.0)
        m.on_process_start(12, 30.0, r'C:\App\app.exe')
        m.on_traffic(12, 'TCP', True, 10, _v4('2.2.2.2'), _port(443), _v4('192.168.1.5'), _port(50003), 30.1)
        m.process_pending()

        self.app.var_group.set(True)
        # Первый раз: p1 и p2 (sum n_eps == 2, уникальных == 1)
        g1 = mock.Mock(key=('c:\\app\\app.exe', ''), count=2, n_eps=2, uids=[1, 2])
        self.assertEqual(self.app._group_endpoints(g1, True), 1)
        # Второй раз: p1 и p3 (sum n_eps всё ещё 2, но уникальных уже 2!)
        g2 = mock.Mock(key=('c:\\app\\app.exe', ''), count=2, n_eps=2, uids=[1, 3])
        self.assertEqual(self.app._group_endpoints(g2, True), 2)

    def test_firewall_tab_badge_sorting_and_unknown_buttons(self):
        self.fw.block(r'C:\App\beta.exe').result()
        self.fw.block(r'C:\App\alpha.exe').result()
        self.app.refresh(tick=False)
        tab_text = self.app.notebook.tab(self.app.fw_tab.frame, 'text')
        self.assertIn('(2)', tab_text)

        # Сортировка по имени по возрастанию и убыванию
        children = self.app.fw_tab.tree.get_children('')
        names = [self.app.fw_tab.tree.item(i, 'values')[0] for i in children]
        self.assertEqual(names, ['alpha.exe', 'beta.exe'])
        self.app.fw_tab._sort_by('name')
        children = self.app.fw_tab.tree.get_children('')
        names = [self.app.fw_tab.tree.item(i, 'values')[0] for i in children]
        self.assertEqual(names, ['beta.exe', 'alpha.exe'])

        # При state_known == False обе кнопки (пауза и возобновление) должны быть активны
        self.app.fw_tab.tree.selection_set(children[0])
        self.fw.state_known = False
        self.app.fw_tab._update_buttons()
        self.assertNotIn('disabled', self.app.fw_tab.btn_pause.state())
        self.assertNotIn('disabled', self.app.fw_tab.btn_resume.state())

    def test_block_dialog_rejects_kernel_and_handles_env_vars(self):
        dlg = BlockDialog(self.root, self.fw, [], None)
        try:
            dlg.var_program.set(r'C:\Windows\System32\ntoskrnl.exe')
            self.assertIn('disabled', dlg.ok.state())
            self.assertIn('ядро', dlg.warn.cget('text'))

            with mock.patch.dict(os.environ, {'SystemRoot': r'C:\Windows'}):
                dlg.var_program.set(r'%SystemRoot%\System32\svchost.exe')
                self.assertIn('disabled', dlg.ok.state())
                dlg.var_services.set('wuauserv')
                self.assertNotIn('disabled', dlg.ok.state())

                dlg.var_program.set(r'%SystemRoot%\explorer.exe')
                self.assertNotIn('disabled', dlg.ok.state())
        finally:
            dlg.destroy()

    def test_window_title_has_version_2_0_N(self):
        self.assertIn('Netmon 2.0.N', self.root.title())


if __name__ == '__main__':
    unittest.main()
