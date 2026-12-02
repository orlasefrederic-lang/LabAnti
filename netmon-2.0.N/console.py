"""Текстовый режим: живая таблица в консоли, отчёт по истории и управление брандмауэром."""

import os
import sys
import time

from firewall import (FirewallError, apply_block, block_plan, check_blockable, clean_path,
                      describe_state, directions_label, entries_plan, entry_key, firewall_program,
                      group_rules, normalize_path, split_services, verify_block, verify_disabled,
                      verify_present, verify_removed, warnings_for)
from model import Model, display_name, group_views
from util import RateTracker, fmt_bytes, fmt_datetime, fmt_rate, fmt_time, ip_category
from version import APP_NAME, __version__


def _cut(text, width):
    text = str(text)
    return text if len(text) <= width else text[:width - 1] + '…'


def _endpoint_label(e):
    if e.inbound:
        text = '← %s на наш порт %d %s' % (e.ip, e.port, e.proto)
    else:
        text = '→ %s:%d %s' % (e.ip, e.port, e.proto)
    return '%s  (%s)' % (text, e.host) if e.host else text


def _top_endpoints(model, uids, count, include_lo):
    eps = [e for e in model.endpoints_view(uids)
           if include_lo or ip_category(e.ip) != 'loopback']
    eps.sort(key=lambda e: e.sent + e.recv, reverse=True)
    return eps[:count]


def run_console(monitor, keep_days=None, interval=2.0, top=25, hide_lo=True):
    """Каждые interval секунд перерисовывает таблицу самых активных процессов."""
    monitor.start(keep_days)
    if os.name == 'nt':
        os.system('')  # включает обработку ANSI-последовательностей в консоли Windows
    rates = RateTracker(interval * 1.5)
    try:
        while True:
            time.sleep(interval)
            now = time.time()
            rows = []
            alive_uids = set()
            for v in monitor.model.view():
                sent = v.sent - v.lo_sent if hide_lo else v.sent
                recv = v.recv - v.lo_recv if hide_lo else v.recv
                if v.ended is None:
                    alive_uids.add(v.uid)
                    up, down = rates.update(v.uid, now, sent, recv)
                else:
                    up, down = 0.0, 0.0
                if sent or recv:
                    rows.append((up + down, sent + recv, v, sent, recv, up, down))
            rates.forget_except(alive_uids)
            rows.sort(key=lambda r: (r[0], r[1]), reverse=True)
            st = monitor.status()
            out = ['\x1b[2J\x1b[H',
                   '%s %s — %s   (Ctrl+C — выход)' % (APP_NAME, __version__,
                                                    time.strftime('%H:%M:%S')),
                   ('ETW: событий %s, потеряно %s' % (st.get('events', 0), st.get('lost', 0)))
                   if st.get('source_ok') else 'ETW не работает: %s' % st.get('source_error'),
                   '',
                   '%-34s %7s %-10s %10s %10s %11s %11s  %s' % (
                       'Программа', 'PID', 'Состояние', '↑ сейчас', '↓ сейчас',
                       'Отправлено', 'Получено', 'Главный адресат')]
            for _a, _t, v, sent, recv, up, down in rows[:top]:
                best = _top_endpoints(monitor.model, [v.uid], 1, not hide_lo)
                out.append('%-34s %7d %-10s %10s %10s %11s %11s  %s' % (
                    _cut(display_name(v.name, v.services), 34), v.pid,
                    'работает' if v.ended is None else 'завершена',
                    fmt_rate(up), fmt_rate(down), fmt_bytes(sent), fmt_bytes(recv),
                    _cut(_endpoint_label(best[0]), 60) if best else ''))
            sys.stdout.write('\n'.join(out) + '\n')
            sys.stdout.flush()
    except KeyboardInterrupt:
        pass
    finally:
        print('\nСохранение истории…')
        monitor.stop()
    return 0


def run_report(storage, days=None, top=30, include_lo=False, destinations=5):
    """Печатает, какие программы работали с сетью, сколько байт и куда."""
    since = time.time() - days * 86400 if days else None
    model = Model()
    model.load_history(storage.load(since))
    storage.close()
    views = []
    for v in model.view():
        if not include_lo:
            v = v._replace(sent=v.sent - v.lo_sent, recv=v.recv - v.lo_recv)
        if v.sent or v.recv:
            views.append(v)
    groups = sorted(group_views(views), key=lambda g: g.sent + g.recv, reverse=True)
    print('%s %s — отчёт по истории' % (APP_NAME, __version__))
    print('История: %s' % storage.path)
    if days:
        print('Программы, активные за последние %g дн. (с %s). Объёмы — за всё время '
              'наблюдения, а не только за этот период.' % (days, fmt_datetime(since)))
    else:
        print('Период: вся история')
    if not groups:
        print('\nДанных нет.')
        return 0
    print('Всего: отправлено %s, получено %s, программ: %d\n' % (
        fmt_bytes(sum(g.sent for g in groups)), fmt_bytes(sum(g.recv for g in groups)),
        len(groups)))
    for n, g in enumerate(groups[:top], 1):
        print('%3d. %s' % (n, display_name(g.name, g.services)))
        if g.path:
            print('     %s' % g.path)
        print('     запусков: %d · отправлено %s · получено %s · активность: %s — %s' % (
            g.count, fmt_bytes(g.sent), fmt_bytes(g.recv), fmt_time(g.first_seen),
            fmt_time(g.last_seen)))
        for e in _top_endpoints(model, g.uids, destinations, include_lo):
            print('       %-70s ↑ %-10s ↓ %s' % (_cut(_endpoint_label(e), 70), fmt_bytes(e.sent),
                                                fmt_bytes(e.recv)))
        print()
    if len(groups) > top:
        print('…и ещё программ: %d (параметр --top)' % (len(groups) - top))
    return 0


def _confirm(backend, failure, verify, success_text, keys):
    """Перечитывает правила и сообщает фактический итог команды. Возвращает код выхода."""
    try:
        rules, _profiles = backend.state()
    except FirewallError as exc:
        if failure:
            print('Ошибка брандмауэра: %s' % failure)
        print('Проверить результат не удалось (%s): состояние запрета неизвестно.' % exc)
        return 1
    problem = verify(rules)
    if problem is None:
        print(success_text)
        return 0
    print('Ошибка брандмауэра: %s' % (failure or problem))
    print(describe_state(group_rules(rules), keys))
    return 1


def _find_rules(backend, program_arg, services):
    target = normalize_path(clean_path(program_arg))
    wanted = {s.lower() for s in services}
    rules, _profiles = backend.state()
    return [r for r in rules if normalize_path(r.program) == target
            and (not wanted or r.service.lower() in wanted)]


def run_firewall_cli(backend, args):
    """--blocked / --block / --unblock / --pause / --resume: управление запретами из консоли.

    Логика та же, что в окне: новые правила создаются раньше, чем убираются старые,
    а итог проверяется повторным чтением правил.
    """
    services = [s for item in (args.service or ()) for s in split_services(item)]
    code = 0
    if args.block:
        path = firewall_program(args.block)
        error = check_blockable(path, services)
        if error:
            print(error)
            return 1
        for note in warnings_for(path, services):
            print('Внимание:', note)
        directions = ('out',) if args.outbound_only else ('out', 'in')
        plan, failure = block_plan(path, services, directions), None
        try:
            plan, _stale = apply_block(backend, path, services, directions)
        except FirewallError as exc:
            failure = str(exc)
        code |= _confirm(backend, failure, lambda rules: verify_block(rules, plan),
                         'Запрещено: %s%s — %s' % (path, ' (службы: %s)' % ', '.join(services)
                                                   if services else '', directions_label(directions)),
                         {entry_key(path, s) for s in services or ['']})
    if getattr(args, 'pause', None):
        try:
            found = _find_rules(backend, args.pause, services)
        except FirewallError as exc:
            print('Ошибка брандмауэра: %s' % exc)
            return 1
        if not found:
            print('Для %s запретов в списке нет.' % args.pause)
            return 1
        ids = [r.id for r in found]
        failure = None
        try:
            backend.set_enabled(ids, False)
        except FirewallError as exc:
            failure = str(exc)
        code |= _confirm(backend, failure, lambda rules: verify_disabled(rules, ids),
                         'Временно разрешено: %s (правил выключено: %d)' % (args.pause, len(ids)),
                         {entry_key(r.program, r.service) for r in found})
    if getattr(args, 'resume', None):
        try:
            found = _find_rules(backend, args.resume, services)
        except FirewallError as exc:
            print('Ошибка брандмауэра: %s' % exc)
            return 1
        if not found:
            print('Для %s запретов в списке нет.' % args.resume)
            return 1
        entries = group_rules(found)
        plan = entries_plan(entries)
        failure = None
        try:
            backend.add(plan)
        except FirewallError as exc:
            failure = str(exc)
        code |= _confirm(backend, failure, lambda rules: verify_present(rules, plan),
                         'Снова запрещено: %s (правил включено: %d)' % (args.resume, len(plan)),
                         {e.key for e in entries})
    if args.unblock:
        try:
            found = _find_rules(backend, args.unblock, services)
        except FirewallError as exc:
            print('Ошибка брандмауэра: %s' % exc)
            return 1
        if not found:
            print('Для %s запретов в списке нет.' % args.unblock)
            return 1
        ids = [r.id for r in found]
        failure = None
        try:
            backend.remove(ids)
        except FirewallError as exc:
            failure = str(exc)
        code |= _confirm(backend, failure, lambda rules: verify_removed(rules, ids),
                         'Запрет снят: %s (правил удалено: %d)' % (args.unblock, len(ids)),
                         {entry_key(r.program, r.service) for r in found})
    try:
        rules, profiles = backend.state()
    except FirewallError as exc:
        print('Не удалось прочитать список запретов: %s' % exc)
        return 1
    entries = group_rules(rules)
    print()
    print('Программы, которым запрещён доступ в сеть: %d' % len(entries))
    for e in entries:
        state = {True: 'запрещено', False: 'временно разрешено'}.get(e.enabled, 'частично')
        print('  %s%s — %s, %s' % (e.program, ' [служба %s]' % e.service if e.service else '',
                                  directions_label(e.directions), state))
    off = [name for name, enabled in profiles if not enabled]
    if off:
        print('\nВнимание: брандмауэр Windows выключен для профилей: %s — запреты не действуют.'
              % ', '.join(off))
    return code
