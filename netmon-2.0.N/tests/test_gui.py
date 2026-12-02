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

    def test_block_dialog_allows_kernel_and_whole_svchost_with_warnings(self):
        dlg = BlockDialog(self.root, self.fw, [], None)
        try:
            dlg.var_program.set(r'C:\Windows\System32\ntoskrnl.exe')
            self.assertNotIn('disabled', dlg.ok.state())
            self.assertIn('ядро', dlg.warn.cget('text'))
            self.assertIn('System', dlg.path_label.cget('text'))

            dlg.var_program.set('System')
            self.assertNotIn('disabled', dlg.ok.state())
            self.assertIn('ядро', dlg.warn.cget('text'))

            with mock.patch.dict(os.environ, {'SystemRoot': r'C:\Windows'}):
                dlg.var_program.set(r'%SystemRoot%\System32\svchost.exe')
                self.assertNotIn('disabled', dlg.ok.state())
                self.assertIn('svchost', dlg.warn.cget('text'))
                dlg.var_services.set('wuauserv')
                self.assertNotIn('disabled', dlg.ok.state())

                dlg.var_program.set(r'%SystemRoot%\explorer.exe')
                self.assertNotIn('disabled', dlg.ok.state())

            # Отказ в подтверждении не блокирует ядро и не закрывает окно
            dlg.var_program.set(r'C:\Windows\System32\ntoskrnl.exe')
            with mock.patch('fwgui.messagebox.askyesno', return_value=False) as ask:
                dlg._submit()
                ask.assert_called_once()
                self.assertTrue(dlg.winfo_exists())
                self.assertEqual(self.backend.rules, {})

            # Подтверждение создаёт правило для System и закрывает окно
            with mock.patch('fwgui.messagebox.askyesno', return_value=True) as ask:
                dlg._submit()
                ask.assert_called_once()
            # Дождаться завершения фоновой задачи FirewallManager
            self.fw.refresh().result()
            self.assertEqual({r.program for r in self.backend.rules.values()}, {'System'})
        finally:
            if dlg.winfo_exists():
                dlg.destroy()

    def test_kernel_status_candidates_and_listening_ports_visible(self):
        # По умолчанию localhost не скрывается
        self.assertFalse(self.app.var_hide_lo.get())

        m = self.monitor.model
        m.sync_processes({4: ('System', 0), 777: ('server.exe', 1), 888: ('idle.exe', 1)}, now=10.0)
        m.fill_details(m.by_pid[4].uid, {'path': r'C:\Windows\System32\ntoskrnl.exe', 'started': 1.0})
        m.fill_details(m.by_pid[777].uid, {'path': r'C:\Srv\server.exe', 'started': 5.0})
        m.fill_details(m.by_pid[888].uid, {'path': r'C:\App\idle.exe', 'started': 6.0})
        # server.exe ещё не передал ни байта, но слушает TCP-порты 8080 (0.0.0.0) и 9000 (127.0.0.1)
        m.sync_tcp([(777, 2, '0.0.0.0', 8080, '0.0.0.0', 0),
                    (777, 2, '127.0.0.1', 9000, '0.0.0.0', 0)], 10.0)
        m.on_traffic(4, 'TCP', True, 200, _v4('192.168.1.10'), _port(445),
                     _v4('192.168.1.5'), _port(50000), 10.1)
        m.process_pending()

        # System и даже простаивающий idle.exe доступны в кандидатах на запрет
        cand_paths = {c[1] for c in self.app.block_candidates()}
        self.assertIn('System', cand_paths)
        self.assertIn(r'C:\Srv\server.exe', cand_paths)
        self.assertIn(r'C:\App\idle.exe', cand_paths)

        # Блокировка System видна в статусе для PID 4 и PID 0
        self.fw.block('System').result()
        self.assertEqual(self.app._firewall_status(r'C:\Windows\System32\ntoskrnl.exe', '', 4),
                         ('blocked', 'запрещена'))
        self.assertEqual(self.app._firewall_status('', '', 0), ('blocked', 'запрещена'))

        # server.exe виден в таблице даже без трафика и показывает слушающие порты в подробностях
        self.app.refresh(tick=False)
        srv_iid = 'p%d' % m.by_pid[777].uid
        self.assertIn(srv_iid, self.app.tree.get_children(''))
        status_text = self.app.tree.item(srv_iid, 'values')[2]
        self.assertIn('слушает:', status_text)
        self.app.tree.selection_set(srv_iid)
        self.app._on_select()
        details = self.app.details.get('1.0', 'end')
        self.assertIn('0.0.0.0:8080', details)
        self.assertIn('127.0.0.1:9000', details)

        # С галочкой «Не учитывать localhost» локальный слушающий сокет скрывается
        self.app.var_hide_lo.set(True)
        self.app.refresh(tick=False)
        details = self.app.details.get('1.0', 'end')
        self.assertIn('0.0.0.0:8080', details)
        self.assertNotIn('127.0.0.1:9000', details)

        # Поиск по слушающему порту находит server.exe
        self.app.var_search.set('8080')
        self.app.refresh(tick=False)
        self.assertEqual(self.app.tree.get_children(''), (srv_iid,))

    def test_window_title_has_version_2_0_N(self):
        self.assertIn('Netmon 2.0.N', self.root.title())


if __name__ == '__main__':
    unittest.main()
